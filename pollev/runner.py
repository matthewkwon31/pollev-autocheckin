"""Run one check-in end to end. Shared by the CLI (checkin.py) and the web UI (app.py)."""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import subprocess
import sys
import threading
from datetime import datetime
from typing import Callable

from playwright.sync_api import sync_playwright

from . import poll
from .auth import Session, SessionExpired, _short
from .config import Config

log = logging.getLogger(__name__)

StatusCallback = Callable[[str, str], None]

# Outcomes / statuses
ANSWERED = "answered"
FOUND = "found"            # dry run found a question
SIGNED_IN = "signed_in"
TIMED_OUT = "timed_out"
STOPPED = "stopped"
ERROR = "error"

SUCCESS = {ANSWERED, FOUND, SIGNED_IN}


def notify(title: str, message: str) -> None:
    """Show a macOS notification (no-op elsewhere)."""
    if sys.platform != "darwin" or not shutil.which("osascript"):
        return
    script = (
        "on run argv\n"
        "display notification (item 2 of argv) with title (item 1 of argv) sound name \"Glass\"\n"
        "end run"
    )
    try:
        subprocess.run(["osascript", "-e", script, title, message], timeout=10, check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as exc:
        log.debug("Notification failed: %s", exc)


@contextlib.contextmanager
def keep_awake():
    """Prevent idle sleep for the duration of the block (macOS `caffeinate -i`)."""
    proc = None
    if sys.platform == "darwin" and shutil.which("caffeinate"):
        # -w ties it to this process, so it also ends if we crash.
        proc = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
        log.info("Keeping the Mac awake while this run is active.")
    try:
        yield
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
            log.info("Released keep-awake.")


def run_checkin(
    cfg: Config,
    stop: threading.Event | None = None,
    on_status: StatusCallback | None = None,
    login_only: bool = False,
) -> str:
    """Sign in, then (unless login_only) wait for and answer the first open question.

    Returns one of ANSWERED, FOUND, SIGNED_IN, TIMED_OUT, STOPPED, ERROR.
    """
    stop = stop or threading.Event()
    status = on_status or (lambda s, d="": None)
    outcome, detail = ERROR, ""

    awake = contextlib.nullcontext() if login_only else keep_awake()
    try:
        with awake, sync_playwright() as pw:
            session = Session(pw, cfg)
            try:
                status("signing_in", "")
                # Startup can fail on a flaky network; retry until the deadline.
                while True:
                    try:
                        session.start(open_poll=not login_only)
                        break
                    except SessionExpired:
                        raise
                    except Exception as exc:
                        if login_only or cfg.login_interactive:
                            raise
                        log.error("Startup failed: %s (retrying in 15s)", _short(exc))
                        session.close()
                        if datetime.now() >= cfg.deadline:
                            outcome, detail = TIMED_OUT, "Couldn't reach PollEv before the end time."
                            return outcome
                        if stop.wait(15):
                            outcome = STOPPED
                            return outcome

                if stop.is_set():
                    outcome = STOPPED
                    return outcome
                status(SIGNED_IN, "")
                if login_only:
                    outcome = SIGNED_IN
                    return outcome

                outcome, detail = poll.run(session, cfg, stop=stop, on_status=status)
            finally:
                session.close()
    except SessionExpired as exc:
        log.error("%s", exc)
        outcome, detail = ERROR, str(exc)
    except Exception as exc:
        log.exception("Unexpected error")
        outcome, detail = ERROR, _short(exc)
    finally:
        status(outcome, detail)
        _notify_outcome(outcome, detail, cfg)
    return outcome


def _notify_outcome(outcome: str, detail: str, cfg: Config) -> None:
    if outcome == ANSWERED:
        notify("PollEv check-in ✓", detail or "Answer submitted and recorded.")
    elif outcome == FOUND:
        notify("PollEv dry run", detail or "Found an open question (not submitted).")
    elif outcome == TIMED_OUT:
        notify("PollEv check-in timed out", f"No question answered by {cfg.deadline:%H:%M}.")
    elif outcome == ERROR:
        notify("PollEv check-in failed", detail or "See the log for details.")
