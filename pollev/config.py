"""Load settings from .env, command-line flags, or the web UI."""

from __future__ import annotations

import argparse
import os
import re
import shutil
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from dotenv import dotenv_values, set_key

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = PROJECT_ROOT / ".env"
ENV_EXAMPLE = PROJECT_ROOT / ".env.example"
AUTH_DIR = PROJECT_ROOT / ".auth"
STATE_FILE = AUTH_DIR / "state.json"

DEFAULT_DURATION_MIN = 120
DEFAULT_FREE_TEXT = "here"

HOST_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
TIME_RE = re.compile(r"^([01]?\d|2[0-3]):[0-5]\d$")


class ConfigError(ValueError):
    """A setting is missing or invalid."""


@dataclass
class Config:
    email: str | None
    password: str | None
    host: str
    free_text_answer: str
    deadline: datetime
    login_interactive: bool
    headed: bool
    dry_run: bool
    verbose: bool

    @property
    def poll_url(self) -> str:
        return f"https://pollev.com/{self.host}"


# --- .env access -----------------------------------------------------------

def _clean(value: str | None) -> str | None:
    if value is None:
        return None
    # Strip inline comments / whitespace in case the dotenv parser kept them.
    value = value.split(" #", 1)[0].strip()
    return value or None


def env_settings() -> dict[str, str | None]:
    """Read .env fresh from disk (falling back to the process environment)."""
    file_values = dotenv_values(ENV_FILE) if ENV_FILE.exists() else {}
    keys = set(file_values) | {
        "POLLEV_EMAIL", "POLLEV_PASSWORD", "POLLEV_HOST",
        "FREE_TEXT_ANSWER", "END_TIME", "POLL_TIMEOUT_MIN",
    }
    out: dict[str, str | None] = {}
    for k in keys:
        v = file_values.get(k)
        out[k] = _clean(v if v is not None else os.getenv(k))
    return out


def save_env(updates: dict[str, str]) -> None:
    """Write settings back to .env, creating it from .env.example if needed."""
    if not ENV_FILE.exists():
        if ENV_EXAMPLE.exists():
            shutil.copy(ENV_EXAMPLE, ENV_FILE)
        else:
            ENV_FILE.touch()
    for key, value in updates.items():
        value = value.replace("\n", " ").replace("\r", " ").strip()
        set_key(str(ENV_FILE), key, value, quote_mode="auto")
    try:
        ENV_FILE.chmod(0o600)
    except OSError:
        pass


# --- Validation --------------------------------------------------------------

def validate_host(host: str | None) -> str:
    host = (host or "").strip().strip("/")
    if host.lower().startswith(("https://", "http://")) or "pollev.com/" in host.lower():
        host = host.rstrip("/").rsplit("/", 1)[-1]
    if not host:
        raise ConfigError("No PollEv host set. Enter the part after pollev.com/.")
    if host.lower() == "yourclubname":
        raise ConfigError("POLLEV_HOST is still the example value 'yourclubname'.")
    if not HOST_RE.match(host):
        raise ConfigError(f"{host!r} doesn't look like a PollEv host (letters, numbers, - _ . only).")
    return host


def validate_end_time(value: str) -> str:
    value = value.strip()
    if not TIME_RE.match(value):
        raise ConfigError(f"End time must be HH:MM in 24-hour time (e.g. 21:00), got {value!r}.")
    return value


def validate_duration(value) -> float:
    try:
        minutes = float(value)
    except (TypeError, ValueError):
        raise ConfigError(f"Duration must be a number of minutes, got {value!r}.")
    if minutes <= 0 or minutes > 24 * 60:
        raise ConfigError("Duration must be between 0 and 1440 minutes.")
    return minutes


def resolve_deadline(end_time: str | None, duration: float | None) -> datetime:
    if end_time:
        t = datetime.strptime(validate_end_time(end_time), "%H:%M").time()
        deadline = datetime.combine(datetime.now().date(), t)
        if deadline <= datetime.now():
            raise ConfigError(f"End time {end_time} is already in the past today.")
        return deadline
    return datetime.now() + timedelta(minutes=validate_duration(duration))


def build_config(
    *,
    host: str | None,
    free_text: str | None = None,
    end_time: str | None = None,
    duration: float | None = None,
    dry_run: bool = False,
    headed: bool = False,
    login_interactive: bool = False,
    verbose: bool = False,
    need_deadline: bool = True,
) -> Config:
    env = env_settings()
    if need_deadline:
        deadline = resolve_deadline(end_time, duration if duration is not None else DEFAULT_DURATION_MIN)
    else:
        deadline = datetime.now() + timedelta(minutes=10)
    return Config(
        email=env.get("POLLEV_EMAIL"),
        password=env.get("POLLEV_PASSWORD"),
        host=validate_host(host),
        free_text_answer=(free_text or "").strip() or DEFAULT_FREE_TEXT,
        deadline=deadline,
        login_interactive=login_interactive,
        headed=headed or login_interactive,
        dry_run=dry_run,
        verbose=verbose,
    )


# --- CLI ---------------------------------------------------------------------

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Wait for the first open PollEv question, answer it with your own account, and exit."
    )
    p.add_argument("--host", help="Override POLLEV_HOST (the part after pollev.com/)")
    p.add_argument("--free-text", help="Override FREE_TEXT_ANSWER (reply for open-ended questions)")
    stop = p.add_mutually_exclusive_group()
    stop.add_argument("--until", metavar="HH:MM", help="Stop waiting at this time today (overrides END_TIME)")
    stop.add_argument("--duration", type=float, metavar="MIN", help="Stop waiting after this many minutes")
    p.add_argument(
        "--login-interactive",
        action="store_true",
        help="Open a visible browser so you can sign in by hand (SSO/Duo)",
    )
    p.add_argument("--headed", action="store_true", help="Show the browser window for debugging")
    p.add_argument("--dry-run", action="store_true", help="Find the question and the answer, but don't submit")
    p.add_argument("-v", "--verbose", action="store_true", help="Log every 3-second check, not just a per-minute summary")
    return p.parse_args(argv)


def load_config(argv: list[str] | None = None) -> Config:
    """CLI entry: flags override .env. Deadline: --until > --duration > END_TIME > POLL_TIMEOUT_MIN."""
    args = parse_args(argv)
    env = env_settings()

    end_time = args.until
    duration = args.duration
    if end_time is None and duration is None:
        end_time = env.get("END_TIME")
        if not end_time:
            duration = env.get("POLL_TIMEOUT_MIN") or DEFAULT_DURATION_MIN

    try:
        return build_config(
            host=args.host or env.get("POLLEV_HOST"),
            free_text=args.free_text or env.get("FREE_TEXT_ANSWER"),
            end_time=end_time,
            duration=duration,
            dry_run=args.dry_run,
            headed=args.headed,
            login_interactive=args.login_interactive,
            verbose=args.verbose,
        )
    except ConfigError as exc:
        raise SystemExit(str(exc))
