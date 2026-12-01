"""Wait for the first open question, answer it once, and confirm it was recorded.

PollEv's markup changes from time to time. If check-ins stop working,
update the selectors below; run with --dry-run --headed to inspect the page.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime

from playwright.sync_api import Locator, Page

from .auth import Session, SessionExpired, _short
from .config import Config

log = logging.getLogger(__name__)

# --- Selectors -------------------------------------------------------------
# Multiple-choice option buttons for the current question.
OPTION_SELECTORS = [
    "[class*='component-response-multiple-choice__option'] button",
    "[class*='multiple-choice'] button",
    "button[class*='option']",
    "li[class*='option'] button",
]
# Text box for open-ended questions.
TEXT_INPUT_SELECTORS = [
    "[class*='open-ended'] textarea",
    "[class*='open-ended'] input[type='text']",
    "[class*='free-text'] textarea",
    "textarea[placeholder*='respon' i]",
    "input[placeholder*='respon' i]",
    "textarea",
]
# Question heading.
TITLE_SELECTORS = [
    "[class*='component-response-header__title']",
    "[class*='question-title']",
    "[class*='poll-title']",
    "main h1",
    "h1",
]
# Shown after a response is recorded.
RESPONDED_TEXT = ("response recorded", "you responded", "clear response", "thanks for responding", "response received")
# Shown when the question no longer accepts responses.
LOCKED_TEXT = ("locked", "responses are closed", "not accepting responses", "no longer accepting")
# Some question types need an explicit submit after selecting/typing.
SUBMIT_BUTTON_NAMES = ("Submit", "Send", "Respond")

CHECK_INTERVAL_S = 3
HEARTBEAT_S = 60
CONFIRM_TIMEOUT_S = 10
MAX_ATTEMPTS_PER_QUESTION = 2


@dataclass
class Question:
    kind: str  # "choice" or "text"
    title: str
    option_texts: list[str] = field(default_factory=list)
    options: list[Locator] = field(default_factory=list)
    text_input: Locator | None = None
    locked: bool = False
    responded: bool = False

    @property
    def key(self) -> str:
        """Identify the question by its text, since the page doesn't expose an ID reliably."""
        return f"{self.kind}:{self.title}|{'|'.join(self.option_texts)}"

    def describe(self) -> str:
        t = self.title or "(untitled)"
        if self.kind == "choice":
            return f"multiple choice {t!r} options={self.option_texts}"
        return f"open-ended {t!r}"


# --- Page inspection -------------------------------------------------------

def _clean(text: str) -> str:
    return " ".join(text.split())


def _first_visible(page: Page, selectors: list[str]) -> Locator | None:
    for sel in selectors:
        loc = page.locator(sel)
        for i in range(loc.count()):
            item = loc.nth(i)
            if item.is_visible():
                return item
    return None


def _visible_options(page: Page) -> list[Locator]:
    for sel in OPTION_SELECTORS:
        loc = page.locator(sel)
        items = [loc.nth(i) for i in range(loc.count())]
        items = [i for i in items if i.is_visible()]
        if items:
            return items
    return []


def detect_question(page: Page) -> Question | None:
    body = page.locator("body").inner_text(timeout=10_000).lower()
    title_el = _first_visible(page, TITLE_SELECTORS)
    title = _clean(title_el.inner_text()) if title_el else ""

    options = _visible_options(page)
    if options:
        q = Question("choice", title, [_clean(o.inner_text()) for o in options], options)
        all_disabled = all(not o.is_enabled() for o in options)
    else:
        text_input = _first_visible(page, TEXT_INPUT_SELECTORS)
        if text_input is None:
            return None
        q = Question("text", title, text_input=text_input)
        all_disabled = not text_input.is_editable()

    q.responded = any(t in body for t in RESPONDED_TEXT)
    q.locked = not q.responded and (all_disabled or any(t in body for t in LOCKED_TEXT))
    return q


# --- Answering -------------------------------------------------------------

def _pick_option(q: Question) -> tuple[Locator, str]:
    """Multiple choice always gets the first available option."""
    for opt, text in zip(q.options, q.option_texts):
        if opt.is_enabled():
            return opt, text
    return q.options[0], q.option_texts[0]


def _click_submit_if_present(page: Page) -> bool:
    for name in SUBMIT_BUTTON_NAMES:
        btn = page.get_by_role("button", name=name, exact=True)
        if btn.count() and btn.first.is_visible() and btn.first.is_enabled():
            btn.first.click()
            return True
    return False


def _submit(page: Page, q: Question, cfg: Config) -> str:
    if q.kind == "choice":
        opt, text = _pick_option(q)
        opt.click()
        _click_submit_if_present(page)
        return text
    text = cfg.free_text_answer
    q.text_input.fill(text)
    if not _click_submit_if_present(page):
        q.text_input.press("Enter")
    return text


def _planned_answer(q: Question, cfg: Config) -> str:
    if q.kind == "choice":
        return _pick_option(q)[1]
    return cfg.free_text_answer


def _wait_for_confirmation(page: Page) -> bool:
    end = time.monotonic() + CONFIRM_TIMEOUT_S
    while time.monotonic() < end:
        body = page.locator("body").inner_text(timeout=5_000).lower()
        if any(t in body for t in RESPONDED_TEXT):
            return True
        time.sleep(0.5)
    return False


# --- Main loop -------------------------------------------------------------

def run(session: Session, cfg: Config, stop: threading.Event | None = None, on_status=None) -> tuple[str, str]:
    """Wait for and answer the first open question.

    Returns (outcome, detail): outcome is "answered", "found" (dry run),
    "timed_out" or "stopped".
    """
    stop = stop or threading.Event()
    status = on_status or (lambda s, d="": None)
    status("waiting", f"until {cfg.deadline:%H:%M}")
    log.info(
        "Waiting for an open question until %s (checking every %ds%s)",
        cfg.deadline.strftime("%H:%M"),
        CHECK_INTERVAL_S,
        ", dry run" if cfg.dry_run else "",
    )
    skipped: set[str] = set()
    attempts: dict[str, int] = {}
    checks = 0
    errors_in_a_row = 0
    last_heartbeat = time.monotonic()

    while datetime.now() < cfg.deadline and not stop.is_set():
        checks += 1
        try:
            session.check_login_periodically()
            q = detect_question(session.page)
            errors_in_a_row = 0

            if q is None:
                log.debug("Check #%d: no active question.", checks)
            elif q.responded:
                log.info("Question already shows a recorded response: %s", q.describe())
                return "answered", f"Already answered: {q.title or 'question'}"
            elif q.locked:
                if q.key not in skipped:
                    log.info("Skipping locked question: %s", q.describe())
                    skipped.add(q.key)
            elif q.key in skipped:
                log.debug("Check #%d: question already given up on.", checks)
            else:
                log.info("Question open: %s", q.describe())
                status("question", q.title or "")
                if cfg.dry_run:
                    planned = _planned_answer(q, cfg)
                    log.info("[dry-run] Would submit %r. Not submitting.", planned)
                    return "found", f"Would submit {planned!r} to {q.title or 'question'}"

                attempts[q.key] = attempts.get(q.key, 0) + 1
                answer = _submit(session.page, q, cfg)
                log.info("Submitted %r (attempt %d).", answer, attempts[q.key])
                if _wait_for_confirmation(session.page):
                    log.info("Confirmed: PollEv shows the response as recorded.")
                    return "answered", f"Submitted {answer!r} to {q.title or 'question'}"

                log.warning("Couldn't confirm the response was recorded; reloading to re-check.")
                if attempts[q.key] >= MAX_ATTEMPTS_PER_QUESTION:
                    log.error("Giving up on this question after %d attempts.", attempts[q.key])
                    skipped.add(q.key)
                session.recover()
                status("waiting", f"until {cfg.deadline:%H:%M}")

            if time.monotonic() - last_heartbeat >= HEARTBEAT_S:
                log.info("Still waiting (%d checks so far).", checks)
                last_heartbeat = time.monotonic()

        except SessionExpired:
            raise
        except Exception as exc:
            errors_in_a_row += 1
            log.error("Error on check #%d: %s", checks, _short(exc))
            backoff = min(60, CHECK_INTERVAL_S * 2 ** min(errors_in_a_row, 5))
            if stop.wait(backoff):
                break
            try:
                session.recover()
            except SessionExpired:
                raise
            except Exception as rexc:
                log.error("Recovery failed: %s (will retry)", _short(rexc))
            continue

        stop.wait(CHECK_INTERVAL_S)

    if stop.is_set():
        log.info("Stopped before any question was answered.")
        return "stopped", ""
    log.warning("Time ran out at %s with no question answered.", cfg.deadline.strftime("%H:%M"))
    return "timed_out", f"No question answered by {cfg.deadline:%H:%M}"
