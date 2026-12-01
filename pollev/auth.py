"""Login, session persistence, and browser recovery."""

from __future__ import annotations

import logging
import time

from playwright.sync_api import Browser, BrowserContext, Page, Playwright
from playwright.sync_api import TimeoutError as PWTimeout

from .config import AUTH_DIR, STATE_FILE, Config

log = logging.getLogger(__name__)

LOGIN_URL = "https://id.polleverywhere.com/login"
HOME_URL = "https://pollev.com/home"
INTERACTIVE_LOGIN_TIMEOUT_MS = 5 * 60 * 1000
LOGIN_CHECK_INTERVAL_S = 10 * 60


class SessionExpired(Exception):
    """The saved session no longer works and we can't sign in unattended."""


def _looks_logged_out(url: str) -> bool:
    url = url.lower()
    return "login" in url or "sign_in" in url


def save_session(context: BrowserContext) -> None:
    AUTH_DIR.mkdir(exist_ok=True)
    context.storage_state(path=str(STATE_FILE))
    try:
        STATE_FILE.chmod(0o600)
    except OSError:
        pass
    log.debug("Session saved to %s", STATE_FILE)


def is_logged_in(context: BrowserContext) -> bool:
    """Check for a signed-in session in a throwaway tab, so the poll page stays put."""
    tab = context.new_page()
    try:
        tab.goto(HOME_URL, wait_until="domcontentloaded", timeout=30_000)
        try:
            tab.wait_for_load_state("networkidle", timeout=10_000)
        except PWTimeout:
            pass
        return not _looks_logged_out(tab.url)
    finally:
        tab.close()


def login_with_password(page: Page, cfg: Config) -> None:
    if not cfg.email or not cfg.password or cfg.email == "you@example.edu":
        raise SessionExpired(
            "Not signed in and no POLLEV_EMAIL / POLLEV_PASSWORD in .env. "
            "Run once with --login-interactive."
        )
    log.info("Signing in with password as %s", cfg.email)
    page.goto(LOGIN_URL, wait_until="domcontentloaded")

    email = page.locator("input[type='email'], input[name*='email' i], input[name*='login' i]").first
    email.fill(cfg.email)

    # PollEv sometimes asks for the email first, then shows the password field.
    password = page.locator("input[type='password']").first
    if not password.is_visible():
        page.get_by_role("button", name="Next").or_(
            page.get_by_role("button", name="Continue")
        ).first.click()
    try:
        password.wait_for(state="visible", timeout=15_000)
    except PWTimeout:
        raise SessionExpired(
            "Password field never appeared. Your account probably uses SSO; "
            "run with --login-interactive."
        )
    password.fill(cfg.password)
    password.press("Enter")

    try:
        page.wait_for_url(lambda u: not _looks_logged_out(u), timeout=30_000)
    except PWTimeout:
        raise SessionExpired("Password login did not complete. Check credentials or use --login-interactive.")


def login_interactive(page: Page) -> None:
    log.info("A browser window is open. Sign in by hand (SSO/Duo); waiting up to 5 minutes...")
    page.goto(LOGIN_URL, wait_until="domcontentloaded")
    try:
        page.wait_for_url(
            lambda u: "pollev.com" in u.lower() and not _looks_logged_out(u),
            timeout=INTERACTIVE_LOGIN_TIMEOUT_MS,
        )
    except PWTimeout:
        raise SessionExpired("Timed out waiting for interactive sign-in.")


class Session:
    """Owns the browser, context and poll page, and can rebuild them after failures."""

    def __init__(self, pw: Playwright, cfg: Config):
        self.pw = pw
        self.cfg = cfg
        self.browser: Browser | None = None
        self.context: BrowserContext | None = None
        self.page: Page | None = None
        self._last_login_check = 0.0
        self._interactive_pending = cfg.login_interactive

    # -- lifecycle ----------------------------------------------------------

    def start(self, open_poll: bool = True) -> None:
        if self.browser is None or not self.browser.is_connected():
            self.browser = self.pw.chromium.launch(headless=not self.cfg.headed)
        self._new_context()
        self._ensure_logged_in()
        if open_poll:
            self.open_poll()

    def close(self) -> None:
        for closer in (self.context, self.browser):
            try:
                if closer is not None:
                    closer.close()
            except Exception:
                pass
        self.context = self.browser = self.page = None

    def _new_context(self) -> None:
        if self.context is not None:
            try:
                self.context.close()
            except Exception:
                pass
        if STATE_FILE.exists():
            log.info("Loading saved session from %s", STATE_FILE)
            self.context = self.browser.new_context(storage_state=str(STATE_FILE))
        else:
            self.context = self.browser.new_context()
        self.page = self.context.new_page()

    # -- login --------------------------------------------------------------

    def _ensure_logged_in(self) -> None:
        if self._interactive_pending:
            login_interactive(self.page)
            self._interactive_pending = False
            save_session(self.context)
            log.info("Signed in; session saved to %s", STATE_FILE)
        elif not is_logged_in(self.context):
            log.warning("Saved session is not signed in; trying password login.")
            login_with_password(self.page, self.cfg)
            save_session(self.context)
            log.info("Signed in; session saved.")
        else:
            log.info("Signed in.")
        self._last_login_check = time.monotonic()

    def relogin(self) -> None:
        """Reload cookies from the saved session; fall back to password login."""
        log.warning("Session looks expired; reloading from saved session.")
        self._new_context()
        self._ensure_logged_in()
        self.open_poll()

    def check_login_periodically(self) -> None:
        if time.monotonic() - self._last_login_check < LOGIN_CHECK_INTERVAL_S:
            return
        self._last_login_check = time.monotonic()
        if is_logged_in(self.context):
            log.debug("Login check OK.")
            save_session(self.context)  # keep refreshed cookies on disk
        else:
            self.relogin()

    # -- poll page ----------------------------------------------------------

    def open_poll(self) -> None:
        log.info("Opening %s", self.cfg.poll_url)
        self.page.goto(self.cfg.poll_url, wait_until="domcontentloaded", timeout=30_000)
        if _looks_logged_out(self.page.url):
            self.relogin()

    def recover(self) -> None:
        """Reload the poll page; if that fails, rebuild the browser from scratch."""
        try:
            if self.page is None or self.page.is_closed():
                raise RuntimeError("page closed")
            self.page.reload(wait_until="domcontentloaded", timeout=30_000)
            if _looks_logged_out(self.page.url):
                self.relogin()
            else:
                log.info("Reloaded poll page.")
        except SessionExpired:
            raise
        except Exception as exc:
            log.warning("Reload failed (%s); restarting browser.", _short(exc))
            self.close()
            self.start()


def _short(exc: BaseException) -> str:
    return str(exc).splitlines()[0][:200] if str(exc) else type(exc).__name__
