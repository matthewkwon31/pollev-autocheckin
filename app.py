#!/usr/bin/env python3
"""Local web UI for PollEv check-in. Serves http://localhost:8765 (127.0.0.1 only)."""

from __future__ import annotations

import json
import logging
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path

from flask import Flask, Response, abort, jsonify, request, send_file

from pollev.config import (
    ConfigError,
    STATE_FILE,
    build_config,
    env_settings,
    save_env,
    validate_duration,
    validate_end_time,
    validate_host,
)
from pollev.runner import run_checkin

HOST = "127.0.0.1"
PORT = 8765
ALLOWED_HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
ALLOWED_ORIGINS = {f"http://{h}" for h in ALLOWED_HOSTS}
INDEX = Path(__file__).resolve().parent / "web" / "index.html"

app = Flask(__name__)
log = logging.getLogger("pollev.app")


# --- Event hub: log lines + status, fanned out to SSE clients ----------------

class Hub:
    def __init__(self, maxlen: int = 1000):
        self._events: deque[tuple[int, str, dict]] = deque(maxlen=maxlen)
        self._seq = 0
        self._cond = threading.Condition()

    def publish(self, kind: str, data: dict) -> None:
        with self._cond:
            self._seq += 1
            self._events.append((self._seq, kind, data))
            self._cond.notify_all()

    def since(self, seq: int, timeout: float) -> list[tuple[int, str, dict]]:
        with self._cond:
            if not self._events or self._events[-1][0] <= seq:
                self._cond.wait(timeout)
            return [e for e in self._events if e[0] > seq]


hub = Hub()


class HubHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            hub.publish("log", {
                "time": datetime.fromtimestamp(record.created).strftime("%H:%M:%S"),
                "level": record.levelname,
                "msg": record.getMessage(),
            })
        except Exception:
            self.handleError(record)


# --- Run state -----------------------------------------------------------------

class RunState:
    def __init__(self):
        self.lock = threading.Lock()
        self.thread: threading.Thread | None = None
        self.stop = threading.Event()
        self.status = "idle"
        self.detail = ""
        self.mode: str | None = None   # "run" | "login"
        self.dry_run = False
        self.updated = time.time()

    @property
    def active(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def snapshot(self) -> dict:
        return {
            "status": self.status,
            "detail": self.detail,
            "active": self.active,
            "mode": self.mode,
            "dry_run": self.dry_run,
            "signed_in_before": STATE_FILE.exists(),
        }

    def set_status(self, status: str, detail: str = "") -> None:
        self.status, self.detail, self.updated = status, detail, time.time()
        hub.publish("status", self.snapshot())


state = RunState()


def _start_thread(cfg, login_only: bool) -> None:
    state.stop = threading.Event()
    state.mode = "login" if login_only else "run"
    state.dry_run = cfg.dry_run

    def target():
        try:
            run_checkin(cfg, stop=state.stop, on_status=state.set_status, login_only=login_only)
        finally:
            # Thread is about to exit; publish so the UI re-enables buttons.
            threading.Timer(0.2, lambda: hub.publish("status", state.snapshot())).start()

    state.thread = threading.Thread(target=target, name="checkin", daemon=True)
    state.thread.start()


# --- Request guards (localhost only, no cross-site requests) --------------------

@app.before_request
def guard():
    if request.host not in ALLOWED_HOSTS:
        abort(403)
    if request.method != "GET":
        origin = request.headers.get("Origin")
        if origin and origin not in ALLOWED_ORIGINS:
            abort(403)
        if not request.is_json:
            abort(415)


def _error(msg: str, code: int = 400):
    return jsonify({"error": msg}), code


# --- Routes ----------------------------------------------------------------------

@app.get("/")
def index():
    return send_file(INDEX)


@app.get("/api/settings")
def get_settings():
    env = env_settings()
    return jsonify({
        "host": env.get("POLLEV_HOST") if (env.get("POLLEV_HOST") or "").lower() != "yourclubname" else "",
        "end_time": env.get("END_TIME") or "",
        "duration": env.get("POLL_TIMEOUT_MIN") or "120",
        "free_text": env.get("FREE_TEXT_ANSWER") or "here",
    })


def _settings_from_body(body: dict, partial: bool) -> dict[str, str]:
    """Validate UI fields and map them to .env keys."""
    updates: dict[str, str] = {}
    if "host" in body or not partial:
        updates["POLLEV_HOST"] = validate_host(body.get("host"))
    if "free_text" in body or not partial:
        text = str(body.get("free_text") or "").strip()[:200]
        updates["FREE_TEXT_ANSWER"] = text or "here"
    if "end_time" in body:
        end = str(body.get("end_time") or "").strip()
        updates["END_TIME"] = validate_end_time(end) if end else ""
    if "duration" in body and str(body.get("duration") or "").strip():
        minutes = validate_duration(body.get("duration"))
        updates["POLL_TIMEOUT_MIN"] = f"{minutes:g}"
    return updates


@app.post("/api/settings")
def post_settings():
    try:
        updates = _settings_from_body(request.get_json(silent=True) or {}, partial=True)
    except ConfigError as exc:
        return _error(str(exc))
    if updates:
        save_env(updates)
    return jsonify({"ok": True})


@app.post("/api/start")
def start():
    body = request.get_json(silent=True) or {}
    use_end_time = body.get("mode") == "end_time"
    if use_end_time:
        body["duration"] = body.get("duration") or ""
    else:
        body["end_time"] = ""  # duration mode clears END_TIME in .env
    try:
        updates = _settings_from_body(body, partial=False)
        cfg = build_config(
            host=updates["POLLEV_HOST"],
            free_text=updates["FREE_TEXT_ANSWER"],
            end_time=updates.get("END_TIME") or None if use_end_time else None,
            duration=None if use_end_time else validate_duration(body.get("duration") or 120),
            dry_run=bool(body.get("dry_run")),
            headed=bool(body.get("headed")),
        )
        if use_end_time and not updates.get("END_TIME"):
            raise ConfigError("Enter an end time, or switch to duration.")
    except ConfigError as exc:
        return _error(str(exc))

    with state.lock:
        if state.active:
            return _error("A run is already in progress.", 409)
        save_env(updates)
        log.info("Starting %s for pollev.com/%s until %s.",
                 "dry run" if cfg.dry_run else "check-in", cfg.host, cfg.deadline.strftime("%H:%M"))
        _start_thread(cfg, login_only=False)
    return jsonify({"ok": True})


@app.post("/api/login")
def login():
    env = env_settings()
    with state.lock:
        if state.active:
            return _error("Stop the current run before signing in.", 409)
        try:
            cfg = build_config(
                host=(request.get_json(silent=True) or {}).get("host") or env.get("POLLEV_HOST") or "home",
                login_interactive=True,
                need_deadline=False,
            )
        except ConfigError as exc:
            return _error(str(exc))
        log.info("Opening a browser window for sign-in (SSO/Duo). You have 5 minutes.")
        _start_thread(cfg, login_only=True)
    return jsonify({"ok": True})


@app.post("/api/stop")
def stop():
    if not state.active:
        return jsonify({"ok": True, "note": "Nothing running."})
    state.stop.set()
    state.set_status("stopping", "Finishing the current check…")
    return jsonify({"ok": True})


@app.get("/api/events")
def events():
    try:
        last = int(request.headers.get("Last-Event-ID", "0"))
    except ValueError:
        last = 0

    def stream():
        yield "retry: 2000\n\n"
        yield f"event: status\ndata: {json.dumps(state.snapshot())}\n\n"
        seq = last
        while True:
            batch = hub.since(seq, timeout=15)
            if not batch:
                yield ": ping\n\n"
                continue
            for s, kind, data in batch:
                seq = s
                if kind == "status" and s <= last:
                    continue
                yield f"id: {s}\nevent: {kind}\ndata: {json.dumps(data)}\n\n"

    return Response(stream(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def main() -> None:
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S")
    console = logging.StreamHandler()
    console.setFormatter(fmt)
    root.addHandler(console)
    root.addHandler(HubHandler())
    for noisy in ("werkzeug", "asyncio"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    print(f"PollEv Check-in running at http://localhost:{PORT}  (Ctrl+C to quit)")
    app.run(host=HOST, port=PORT, threaded=True, debug=False, use_reloader=False)


if __name__ == "__main__":
    main()
