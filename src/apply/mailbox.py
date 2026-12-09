"""The agent's own Gmail, read over IMAP with an app password (APPLY_IMAP_USER / APPLY_IMAP_PASSWORD in src/apply/.env).
Read-only use: find one-time codes and "application received" mail. The agent never sends mail; a Gmail filter
forwards recruiter replies to the user's main inbox."""
import email
import imaplib
import re
from email.header import decode_header, make_header
from email.utils import parsedate_to_datetime

import config

CODE_RE = re.compile(r"\b(?:code|otp|verification)\b[^0-9]{0,40}(\d{4,8})\b", re.I)
RECEIVED_RE = re.compile(r"thank you for (applying|your application)|application (was |has been )?(received|submitted)|"
                         r"we('ve| have) received your application", re.I)


def configured():
    return bool(config.IMAP_USER and config.IMAP_PASSWORD)


def _text(msg):
    parts = []
    for part in msg.walk() if msg.is_multipart() else [msg]:
        if part.get_content_type() in {"text/plain", "text/html"}:
            try:
                payload = part.get_payload(decode=True) or b""
                parts.append(payload.decode(part.get_content_charset() or "utf-8", "replace"))
            except Exception:  # noqa: BLE001
                continue
    return re.sub(r"<[^>]+>", " ", " ".join(parts))


def recent(since_days=3, limit=200):
    if not configured():
        return []
    box = imaplib.IMAP4_SSL(config.IMAP_HOST)
    try:
        box.login(config.IMAP_USER, config.IMAP_PASSWORD)
        box.select("INBOX", readonly=True)
        from datetime import date, timedelta
        since = (date.today() - timedelta(days=since_days)).strftime("%d-%b-%Y")
        _, ids = box.search(None, f'(SINCE "{since}")')
        out = []
        for mid in ids[0].split()[-limit:]:
            _, data = box.fetch(mid, "(RFC822)")
            msg = email.message_from_bytes(data[0][1])
            out.append({"from": str(make_header(decode_header(msg.get("From", "")))),
                        "subject": str(make_header(decode_header(msg.get("Subject", "")))),
                        "date": parsedate_to_datetime(msg["Date"]).isoformat() if msg.get("Date") else "",
                        "text": _text(msg)[:20000]})
        return out
    finally:
        try:
            box.logout()
        except Exception:  # noqa: BLE001
            pass


def find_code(sender_hint, since_days=1):
    for m in reversed(recent(since_days)):
        if sender_hint.lower() in (m["from"] + m["subject"]).lower():
            hit = CODE_RE.search(m["subject"] + " " + m["text"])
            if hit:
                return hit.group(1)
    return None


def confirmations(companies, since_days=7):
    """company → True when an 'application received' mail mentions it."""
    msgs = recent(since_days)
    out = {}
    for c in companies:
        cl = c.lower()
        out[c] = any(cl in (m["from"] + m["subject"] + m["text"][:3000]).lower()
                     and RECEIVED_RE.search(m["subject"] + " " + m["text"]) for m in msgs)
    return out
