"""Notifications: Discord, ntfy or email, when a conversion needs your review, fails, finishes, or the queue
is done. A watcher looks at finished jobs every few seconds, so every way a job can end (on the NAS, on a
worker, cancelled, taken back) is covered in one place."""
from __future__ import annotations

import logging
import smtplib
import threading
import time
from email.message import EmailMessage
from typing import Any
from urllib.parse import urlparse

import httpx

from . import config, db

log = logging.getLogger("nativarr.notify")
CHECK_EVERY = 15

_state: dict[str, Any] = {"since": None, "sent": set(), "batch": {"done": 0, "saved": 0, "review": 0, "failed": 0},
                          "thread": None, "last_error": ""}


def channels(s: config.Settings) -> list[str]:
    out = []
    if s.notify_discord.strip():
        out.append("Discord")
    if s.notify_ntfy.strip():
        out.append("ntfy")
    if s.notify_email_to.strip() and s.smtp_host.strip():
        out.append("email")
    return out


def send(title: str, text: str, s: config.Settings | None = None) -> list[str]:
    """Send to every channel that's set up. Returns the errors (empty if all went through)."""
    s = s or config.load()
    errors = []
    if s.notify_discord.strip():
        try:
            r = httpx.post(s.notify_discord.strip(), timeout=20,
                           json={"username": "Nativarr", "content": f"**{title}**\n{text}"[:1900]})
            r.raise_for_status()
        except httpx.HTTPError as e:
            errors.append(f"Discord: {e}")
    if s.notify_ntfy.strip():
        try:
            u = urlparse(s.notify_ntfy.strip())
            topic = u.path.strip("/").split("/")[-1]
            if not (u.scheme and u.netloc and topic):
                raise ValueError("the ntfy address should look like https://ntfy.sh/your-topic")
            r = httpx.post(f"{u.scheme}://{u.netloc}/", timeout=20,
                           json={"topic": topic, "title": title, "message": text, "tags": ["clapper"]})
            r.raise_for_status()
        except (httpx.HTTPError, ValueError) as e:
            errors.append(f"ntfy: {e}")
    if s.notify_email_to.strip() and s.smtp_host.strip():
        try:
            msg = EmailMessage()
            msg["Subject"] = f"Nativarr: {title}"
            msg["From"] = s.smtp_from.strip() or s.smtp_user.strip() or "nativarr@localhost"
            msg["To"] = s.notify_email_to.strip()
            msg.set_content(text)
            smtp_cls = smtplib.SMTP_SSL if int(s.smtp_port) == 465 else smtplib.SMTP
            with smtp_cls(s.smtp_host.strip(), int(s.smtp_port), timeout=30) as smtp:
                if smtp_cls is smtplib.SMTP and int(s.smtp_port) != 25:
                    smtp.starttls()
                if s.smtp_user.strip():
                    smtp.login(s.smtp_user.strip(), s.smtp_password)
                smtp.send_message(msg)
        except (OSError, smtplib.SMTPException) as e:
            errors.append(f"email: {e}")
    if errors:
        _state["last_error"] = "; ".join(errors)
        log.warning("Notification failed: %s", _state["last_error"])
    return errors


def _gb(n: float) -> str:
    return f"{n / 1e9:.1f} GB"


def check(now: float | None = None) -> list[tuple[str, str]]:
    """Send notifications for jobs that ended since the last look. Returns what was sent (for tests)."""
    from . import review
    import os
    now = now or time.time()
    s = config.load()
    if _state["since"] is None:  # first look after starting: don't announce old jobs
        _state["since"] = now
        return []
    rows = db.rows("SELECT id, status, message, path, old_size, new_size, kind, finished_at FROM jobs "
                   "WHERE finished_at >= ? AND status IN ('done','failed','skipped') ORDER BY finished_at",
                   (_state["since"] - 1,))
    pending = {j["id"] for j in review.pending_jobs()}
    out: list[tuple[str, str]] = []
    b = _state["batch"]
    for r in rows:
        if r["id"] in _state["sent"]:
            continue
        _state["sent"].add(r["id"])
        _state["since"] = max(_state["since"], r["finished_at"] or 0)
        name = os.path.basename(r["path"] or "")
        if r["id"] in pending:
            b["review"] += 1
            if s.notify_on_review:
                out.append((f"Needs your review: {name}", (r["message"] or "") +
                            "\n\nOpen the Review page in Nativarr to see the grades and screenshots, watch it in VLC, "
                            "and decide."))
        elif r["status"] == "failed":
            b["failed"] += 1
            if s.notify_on_failed:
                out.append((f"Conversion failed: {name}", r["message"] or "No error message"))
        elif r["status"] == "done" and r["kind"] != "repair":
            b["done"] += 1
            saved = max(0, (r["old_size"] or 0) - (r["new_size"] or 0))
            b["saved"] += saved
            if s.notify_on_done:
                out.append((f"Converted: {name}", f"{_gb(r['old_size'] or 0)} → {_gb(r['new_size'] or 0)}, "
                                                  f"saved {_gb(saved)}"))
    busy = db.one("SELECT COUNT(*) AS n FROM jobs WHERE status IN ('queued','running')")["n"]
    if not busy and any(b.values()):
        if s.notify_on_queue_empty:
            parts = [f"{b['done']} converted (saved {_gb(b['saved'])})"]
            if b["review"]:
                parts.append(f"{b['review']} need{'s' if b['review'] == 1 else ''} your review")
            if b["failed"]:
                parts.append(f"{b['failed']} failed")
            out.append(("The queue is done", ", ".join(parts) + "."))
        _state["batch"] = {"done": 0, "saved": 0, "review": 0, "failed": 0}
    if out and channels(s):
        for title, text in out:
            send(title, text, s)
    if len(_state["sent"]) > 5000:
        _state["sent"] = set(sorted(_state["sent"])[-1000:])
    return out


def start() -> None:
    if _state["thread"]:
        return

    def loop() -> None:
        while True:
            try:
                check()
            except Exception:  # never let notifications take anything else down
                log.exception("Notification check failed")
            time.sleep(CHECK_EVERY)
    _state["thread"] = threading.Thread(target=loop, daemon=True, name="notify")
    _state["thread"].start()
