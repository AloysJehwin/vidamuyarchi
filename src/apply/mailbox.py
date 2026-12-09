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


def _utc(date_header):
    """Mail dates as UTC ISO strings, so they compare with state.now()."""
    from datetime import timezone
    if not date_header:
        return ""
    try:
        return parsedate_to_datetime(date_header).astimezone(timezone.utc).replace(microsecond=0).isoformat()
    except (TypeError, ValueError):
        return ""


def _html(msg):
    for part in msg.walk() if msg.is_multipart() else [msg]:
        if part.get_content_type() == "text/html":
            try:
                return (part.get_payload(decode=True) or b"").decode(part.get_content_charset() or "utf-8", "replace")
            except Exception:  # noqa: BLE001
                return ""
    return ""


def recent(since_days=3, limit=200, raw_html=False):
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
                        "date": _utc(msg.get("Date")),
                        "text": _text(msg)[:20000],
                        **({"html": _html(msg)[:200000]} if raw_html else {})})
        return out
    finally:
        try:
            box.logout()
        except Exception:  # noqa: BLE001
            pass


LINK_RE = re.compile(r"https://[^\s\"'<>]+", re.I)
VERIFY_WORDS = re.compile(r"verif|confirm|activat|validate", re.I)


def _from_site(m, sender_hint, since_iso):
    if since_iso and m["date"] and m["date"] < since_iso:
        return False
    return sender_hint.lower() in (m["from"] + " " + m["subject"]).lower()


def find_code(sender_hint, since_iso=None, since_days=1):
    """Newest one-time code from a mail whose sender or subject names the site, sent after since_iso."""
    for m in reversed(recent(since_days, limit=40)):
        if _from_site(m, sender_hint, since_iso):
            hit = CODE_RE.search(m["subject"] + " " + m["text"])
            if hit:
                return hit.group(1)
    return None


def find_link(sender_hint, host_ok, since_iso=None, since_days=1):
    """Newest verify/confirm link on one of the company's own hosts (host_ok) from a mail sent after since_iso."""
    from urllib.parse import urlparse
    for m in reversed(recent(since_days, limit=40, raw_html=True)):
        if not _from_site(m, sender_hint, since_iso):
            continue
        for url in LINK_RE.findall(m.get("html", "") + " " + m["text"]):
            url = url.replace("&amp;", "&").rstrip(".,)")
            host = (urlparse(url).hostname or "").lower()
            if host_ok(host) and VERIFY_WORDS.search(url):
                return url
    return None


def wait_for(fn, seconds, every=10):
    import time
    end = time.time() + seconds
    while True:
        out = fn()
        if out or time.time() >= end:
            return out
        time.sleep(every)


def confirmations(companies, since_days=7):
    """company → True when an 'application received' mail mentions it."""
    msgs = recent(since_days)
    out = {}
    for c in companies:
        cl = c.lower()
        out[c] = any(cl in (m["from"] + m["subject"] + m["text"][:3000]).lower()
                     and RECEIVED_RE.search(m["subject"] + " " + m["text"]) for m in msgs)
    return out
