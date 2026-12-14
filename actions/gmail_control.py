"""Gmail for JARVIS — read, search and send mail by voice, plus a cached
inbox feed for the dashboard.

Uses plain IMAP/SMTP with a Gmail App Password (no Google Cloud project, no
OAuth dance). One-time setup:
  1. Google Account → Security → 2-Step Verification (must be ON)
  2. Google Account → Security → App passwords → create one for "Mail"
  3. Add to config/api_keys.json:
       "gmail_address":      "you@gmail.com",
       "gmail_app_password": "xxxx xxxx xxxx xxxx"
"""

import email
import imaplib
import json
import re
import smtplib
import sys
import threading
import time
from email.header import decode_header, make_header
from email.mime.text import MIMEText
from email.utils import parseaddr, parsedate_to_datetime
from pathlib import Path

IMAP_HOST = "imap.gmail.com"
SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 465

_BASE_DIR = Path(getattr(sys, "frozen", False) and Path(sys.executable).parent
                 or Path(__file__).resolve().parent.parent)
_CONFIG_PATH = _BASE_DIR / "config" / "api_keys.json"

SETUP_MESSAGE = (
    "Gmail isn't configured yet, sir. You need to add 'gmail_address' and "
    "'gmail_app_password' to my config file. Create an App Password at "
    "myaccount.google.com under Security, App passwords — it takes about a minute."
)

# Last fetched list so "read email 2" works by index, and the dashboard
# can show the inbox without re-hitting IMAP.
_lock = threading.Lock()
_last_listing: list[dict] = []
_cache: dict = {"emails": [], "fetched_at": 0.0, "error": ""}


def _load_credentials() -> tuple[str, str]:
    try:
        with open(_CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        addr = (cfg.get("gmail_address") or "").strip()
        pwd = (cfg.get("gmail_app_password") or "").replace(" ", "").strip()
        return addr, pwd
    except Exception:
        return "", ""


def gmail_configured() -> bool:
    addr, pwd = _load_credentials()
    return bool(addr and pwd)


def _decode(value: str) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return value


def _body_snippet(msg, limit: int = 400) -> str:
    """First text/plain part, collapsed whitespace, truncated."""
    text = ""
    try:
        if msg.is_multipart():
            for part in msg.walk():
                ctype = part.get_content_type()
                disp = str(part.get("Content-Disposition") or "")
                if ctype == "text/plain" and "attachment" not in disp:
                    payload = part.get_payload(decode=True)
                    if payload:
                        charset = part.get_content_charset() or "utf-8"
                        text = payload.decode(charset, errors="replace")
                        break
        else:
            payload = msg.get_payload(decode=True)
            if payload:
                charset = msg.get_content_charset() or "utf-8"
                text = payload.decode(charset, errors="replace")
    except Exception:
        pass
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def _connect_imap() -> imaplib.IMAP4_SSL:
    addr, pwd = _load_credentials()
    imap = imaplib.IMAP4_SSL(IMAP_HOST)
    imap.login(addr, pwd)
    return imap


def _fetch(criteria: str = "ALL", n: int = 10, full_body: bool = False) -> list[dict]:
    imap = _connect_imap()
    try:
        imap.select("INBOX", readonly=True)
        # X-GM-RAW lets us pass native Gmail search syntax straight through.
        status, data = imap.search(None, criteria)
        if status != "OK" or not data or not data[0]:
            return []
        ids = data[0].split()[-n:][::-1]  # newest first
        out = []
        for mid in ids:
            status, msg_data = imap.fetch(mid, "(RFC822)")
            if status != "OK" or not msg_data or msg_data[0] is None:
                continue
            msg = email.message_from_bytes(msg_data[0][1])
            sender_name, sender_addr = parseaddr(_decode(msg.get("From", "")))
            try:
                date_str = parsedate_to_datetime(msg.get("Date", "")).strftime("%a %d %b, %H:%M")
            except Exception:
                date_str = msg.get("Date", "")[:22]
            out.append({
                "uid": mid.decode(),
                "from_name": sender_name or sender_addr,
                "from_addr": sender_addr,
                "subject": _decode(msg.get("Subject", "")) or "(no subject)",
                "date": date_str,
                "snippet": _body_snippet(msg, 2000 if full_body else 220),
            })
        return out
    finally:
        try:
            imap.logout()
        except Exception:
            pass


def _fetch_one_full(seqno: str) -> str:
    """Full body of one message by sequence number (no search — avoids
    imaplib's ASCII-only SEARCH, which chokes on Hebrew/emoji subjects)."""
    imap = _connect_imap()
    try:
        imap.select("INBOX", readonly=True)
        status, msg_data = imap.fetch(seqno.encode(), "(RFC822)")
        if status != "OK" or not msg_data or msg_data[0] is None:
            return ""
        return _body_snippet(email.message_from_bytes(msg_data[0][1]), 2000)
    finally:
        try:
            imap.logout()
        except Exception:
            pass


def get_cached_inbox(max_age: float = 120.0) -> dict:
    """Dashboard feed — refreshes at most every `max_age` seconds."""
    with _lock:
        fresh = time.time() - _cache["fetched_at"] < max_age
    if fresh or not gmail_configured():
        return dict(_cache)
    try:
        emails = _fetch("ALL", n=12)
        with _lock:
            _cache.update(emails=emails, fetched_at=time.time(), error="")
    except Exception as e:
        with _lock:
            _cache.update(fetched_at=time.time(), error=str(e)[:140])
    return dict(_cache)


def _speak_listing(emails: list[dict], label: str) -> str:
    if not emails:
        return f"No {label} found, sir."
    lines = [f"You have {len(emails)} {label}:"]
    for i, m in enumerate(emails, 1):
        lines.append(f"{i}. From {m['from_name']}: {m['subject']}")
    lines.append("Say 'read email' and the number for the full message.")
    return " ".join(lines)


def gmail_control(parameters: dict, player=None) -> str:
    """Tool entry point. Actions: inbox | unread | search | read | send"""
    global _last_listing
    if not gmail_configured():
        return SETUP_MESSAGE

    action = (parameters.get("action") or "inbox").lower().strip()
    try:
        if action in ("inbox", "list"):
            emails = _fetch("ALL", n=int(parameters.get("count") or 5))
            with _lock:
                _last_listing = emails
                _cache.update(emails=emails, fetched_at=time.time(), error="")
            return _speak_listing(emails, "recent emails")

        if action == "unread":
            emails = _fetch("UNSEEN", n=int(parameters.get("count") or 5))
            with _lock:
                _last_listing = emails
            return _speak_listing(emails, "unread emails")

        if action == "search":
            query = (parameters.get("query") or "").strip()
            if not query:
                return "What shall I search your mail for, sir?"
            emails = _fetch(f'(X-GM-RAW "{query}")', n=int(parameters.get("count") or 5))
            with _lock:
                _last_listing = emails
            return _speak_listing(emails, f"emails matching '{query}'")

        if action == "read":
            idx = int(parameters.get("index") or 1)
            with _lock:
                listing = list(_last_listing)
            if not listing:
                return "I haven't listed any emails yet, sir — ask for your inbox or unread mail first."
            if not 1 <= idx <= len(listing):
                return f"There are only {len(listing)} emails in the last listing, sir."
            target = listing[idx - 1]
            try:
                body = _fetch_one_full(target["uid"]) or target["snippet"]
            except Exception:
                body = target["snippet"]
            return (f"Email {idx}, from {target['from_name']}, subject: {target['subject']}, "
                    f"received {target['date']}. Message reads: {body}")

        if action == "send":
            to = (parameters.get("to") or "").strip()
            subject = (parameters.get("subject") or "").strip()
            body = (parameters.get("body") or "").strip()
            if not to or "@" not in to:
                return "I need the recipient's email address, sir."
            if not body:
                return "What should the message say, sir?"
            addr, pwd = _load_credentials()
            msg = MIMEText(body, "plain", "utf-8")
            msg["From"] = addr
            msg["To"] = to
            msg["Subject"] = subject or "(no subject)"
            with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=30) as smtp:
                smtp.login(addr, pwd)
                smtp.sendmail(addr, [to], msg.as_string())
            return f"Email sent to {to}, sir."

        return f"Unknown gmail action '{action}'. I can do: inbox, unread, search, read, send."

    except imaplib.IMAP4.error as e:
        return ("Gmail rejected the login, sir. The app password may be wrong or revoked. "
                f"Details: {str(e)[:100]}")
    except Exception as e:
        return f"Gmail operation failed, sir: {str(e)[:140]}"
