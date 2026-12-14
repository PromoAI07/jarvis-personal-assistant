"""
Session conversation history — persistent across JARVIS restarts.

Accumulates conversation exchanges during each session, summarizes them
when the session ends (Gemini with automatic local fallback), and stores
summaries in the Obsidian vault. On startup, recent summaries are loaded
into the system prompt so JARVIS remembers past conversations naturally.
"""

import threading
from datetime import datetime
from pathlib import Path

_lock = threading.Lock()

# ── Paths ────────────────────────────────────────────────────────
from vault_path import vault_dir
VAULT_HISTORY = vault_dir() / "JARVIS" / "conversation-history.md"

MAX_SUMMARIES     = 12     # keep last N session summaries in vault
MAX_PROMPT_CHARS  = 3000   # max chars loaded into system prompt
MIN_EXCHANGES     = 3      # don't summarize tiny sessions (< 3 exchanges)


# ── In-memory session log ────────────────────────────────────────

_session_log: list[dict] = []   # [{"user": ..., "jarvis": ...}]


def log_exchange(user_text: str, jarvis_text: str, tools: list[str] = None):
    """Record one conversational exchange (called on turn_complete)."""
    user_text   = (user_text or "").strip()
    jarvis_text = (jarvis_text or "").strip()
    if not user_text and not jarvis_text:
        return
    entry = {"user": user_text, "jarvis": jarvis_text}
    if tools:
        entry["tools"] = tools
    with _lock:
        _session_log.append(entry)


def get_session_log() -> list[dict]:
    with _lock:
        return list(_session_log)


def clear_session_log():
    with _lock:
        _session_log.clear()


# ── Summarize + save ─────────────────────────────────────────────

def summarize_and_save():
    """Summarize the current session and append to vault history.

    Called on session end / shutdown. Uses Gemini (with automatic
    Ollama fallback via gemini_client). Runs synchronously — caller
    should run in a thread if needed.
    """
    log = get_session_log()
    if len(log) < MIN_EXCHANGES:
        print(f"[SessionHistory] Skipping — only {len(log)} exchanges (min {MIN_EXCHANGES})")
        return

    convo_lines = []
    for ex in log[-30:]:  # cap at last 30 exchanges to avoid token overflow
        if ex.get("user"):
            convo_lines.append(f"User: {ex['user']}")
        if ex.get("jarvis"):
            convo_lines.append(f"JARVIS: {ex['jarvis']}")
        if ex.get("tools"):
            convo_lines.append(f"  [Tools used: {', '.join(ex['tools'])}]")
    convo_text = "\n".join(convo_lines)

    try:
        from gemini_client import GenModel
        model = GenModel(
            "gemini-2.5-flash-lite",
            system_instruction=(
                "You are a conversation summarizer. Return ONLY bullet points "
                "(lines starting with '- '). No headers, no extra text."
            ),
        )
        response = model.generate_content(
            "Summarize this JARVIS conversation session in 3-6 bullet points.\n"
            "Focus on: what the user asked for, what was accomplished, "
            "any problems encountered, important decisions made, "
            "and anything JARVIS should remember for next time.\n"
            "Be concise — each bullet should be one short sentence.\n"
            "Do NOT include greetings or filler.\n\n"
            f"Conversation:\n{convo_text}"
        )
        summary = (response.text or "").strip()
        if not summary:
            raise ValueError("empty summary")
    except Exception as e:
        print(f"[SessionHistory] Summarization failed: {e}")
        # Fallback: save raw exchange topics
        topics = []
        for ex in log:
            if ex.get("user") and len(ex["user"]) > 5:
                topics.append(ex["user"][:80])
        summary = "- " + "\n- ".join(topics[:6]) if topics else "- (summary unavailable)"

    now = datetime.now()
    timestamp = now.strftime("%Y-%m-%d %H:%M")
    date_label = now.strftime("%A, %B %d %Y")
    n_exchanges = len(log)

    entry = (
        f"\n## {timestamp} — {date_label}\n"
        f"*{n_exchanges} exchanges*\n\n"
        f"{summary.strip()}\n"
    )

    try:
        _append_to_vault(entry)
        print(f"[SessionHistory] Saved session summary ({n_exchanges} exchanges)")
    except Exception as e:
        print(f"[SessionHistory] Vault save failed: {e}")


def _append_to_vault(new_entry: str):
    """Append summary to vault file, trimming old entries if over MAX_SUMMARIES.

    Uses atomic write (temp file → rename) with retry/backoff to avoid
    Obsidian file-watcher lock conflicts on Windows.
    """
    import os
    import tempfile
    import time

    VAULT_HISTORY.parent.mkdir(parents=True, exist_ok=True)

    header = "# Conversation History\n\n"

    content = header
    if VAULT_HISTORY.exists():
        for attempt in range(5):
            try:
                content = VAULT_HISTORY.read_text(encoding="utf-8")
                break
            except PermissionError:
                if attempt < 4:
                    time.sleep(0.3 * (2 ** attempt))
                else:
                    print("[SessionHistory] Vault file locked for read — using header only")

    parts = content.split("\n## ")
    if parts[0].startswith("# "):
        preamble = parts[0]
        entries = parts[1:]
    else:
        preamble = header
        entries = parts

    entries.append(new_entry.lstrip("\n").removeprefix("## "))

    if len(entries) > MAX_SUMMARIES:
        entries = entries[-MAX_SUMMARIES:]

    body = "\n## ".join(entries)
    final = preamble.rstrip("\n") + "\n\n## " + body if not body.startswith("## ") else preamble.rstrip("\n") + "\n\n" + body

    with _lock:
        for attempt in range(5):
            try:
                fd, tmp_path = tempfile.mkstemp(
                    suffix=".tmp", dir=str(VAULT_HISTORY.parent)
                )
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as f:
                        f.write(final)
                    os.replace(tmp_path, str(VAULT_HISTORY))
                except Exception:
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass
                    raise
                return
            except PermissionError:
                if attempt < 4:
                    time.sleep(0.3 * (2 ** attempt))
                else:
                    print("[SessionHistory] Vault file locked for write — skipping save")


# ── Load for system prompt ───────────────────────────────────────

def load_history_for_prompt() -> str:
    """Load recent conversation summaries for the system prompt."""
    if not VAULT_HISTORY.exists():
        return ""

    import time as _t
    content = ""
    for attempt in range(4):
        try:
            content = VAULT_HISTORY.read_text(encoding="utf-8").strip()
            break
        except PermissionError:
            if attempt < 3:
                _t.sleep(0.2 * (2 ** attempt))
            else:
                return ""
        except Exception:
            return ""

    if not content or len(content) < 20:
        return ""

    parts = content.split("\n## ")
    entries = [p.strip() for p in parts[1:] if p.strip()]

    if not entries:
        return ""

    selected = []
    total = 0
    for entry in reversed(entries):
        entry_text = "## " + entry
        if total + len(entry_text) > MAX_PROMPT_CHARS:
            break
        selected.insert(0, entry_text)
        total += len(entry_text)

    if not selected:
        return ""

    return (
        "\n[CONVERSATION HISTORY — What happened in recent sessions]\n"
        "Use this to remember past interactions naturally. "
        "Reference them when relevant (\"As I recall from yesterday...\").\n\n"
        + "\n\n".join(selected)
        + "\n"
    )
