"""
Lessons learned — JARVIS records its mistakes and never repeats them.

The human-like loop:
  1. During a session, the Architect corrects JARVIS ("no, use X not Y").
  2. At session end, the conversation is scanned and each correction/
     preference/mistake becomes ONE concise imperative rule.
  3. Rules are saved to the vault (JARVIS/lessons-learned.md).
  4. On the NEXT startup they are injected into the system prompt, so
     JARVIS's behaviour actually changes over time.
"""

import re
import threading
from datetime import datetime
from pathlib import Path

_lock = threading.Lock()

from vault_path import vault_dir
LESSONS_FILE = vault_dir() / "JARVIS" / "lessons-learned.md"

MAX_LESSONS      = 40     # keep the most recent N lessons in the file
MAX_PROMPT_CHARS = 2500   # cap how much we inject into the system prompt

# Phrases that signal the Architect is correcting JARVIS' behaviour.
_CORRECTION_PATTERNS = re.compile(
    r"\b(no,? that's wrong|that's not|that is wrong|that's wrong|not like that|"
    r"i (told|said|asked) you|stop doing|don't do that|do not do that|you keep|"
    r"you always|i meant|not what i|that's incorrect|it's incorrect|why did you|"
    r"you were supposed to|never do that again|how many times|wrong again)\b",
    re.IGNORECASE,
)

_pending_corrections: list[str] = []


def looks_like_correction(user_text: str) -> bool:
    """True if the Architect's words look like he's correcting JARVIS."""
    return bool(_CORRECTION_PATTERNS.search(user_text or ""))


def note_possible_correction(user_text: str):
    """Record a likely correction so end-of-session extraction prioritises it."""
    t = (user_text or "").strip()
    if t:
        with _lock:
            _pending_corrections.append(t[:200])


# ── File helpers ──────────────────────────────────────────────────

def _header() -> str:
    return ("# Lessons Learned\n"
            "> Corrections JARVIS extracted from past sessions. Auto-loaded into "
            "the system prompt so the same mistakes are never repeated.\n")


def _read() -> str:
    try:
        return LESSONS_FILE.read_text(encoding="utf-8")
    except Exception:
        return ""


def _existing_lessons(content: str) -> list[str]:
    return [ln.strip() for ln in content.splitlines() if ln.strip().startswith("- ")]


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", s.lower()).strip()


# ── Load into the system prompt ───────────────────────────────────

def load_lessons_for_prompt() -> str:
    lessons = _existing_lessons(_read())
    if not lessons:
        return ""
    selected, total = [], 0
    for ln in reversed(lessons):          # most recent first
        if total + len(ln) > MAX_PROMPT_CHARS:
            break
        selected.insert(0, ln)
        total += len(ln)
    if not selected:
        return ""
    return ("\n[LESSONS LEARNED — you got these wrong before; NEVER repeat them]\n"
            + "\n".join(selected) + "\n")


# ── Extract at session end ────────────────────────────────────────

def extract_and_save_lessons():
    """Scan the just-finished session for durable lessons and append new ones.
    Runs synchronously — caller may run it in a thread."""
    try:
        from memory.session_history import get_session_log
        log = get_session_log()
    except Exception:
        log = []

    with _lock:
        corrections = list(_pending_corrections)

    if len(log) < 2 and not corrections:
        return

    convo = []
    for ex in log[-30:]:
        if ex.get("user"):
            convo.append(f"Architect: {ex['user']}")
        if ex.get("jarvis"):
            convo.append(f"JARVIS: {ex['jarvis']}")
    convo_text = "\n".join(convo)
    corr_text = ""
    if corrections:
        corr_text = ("\n\nThe Architect appeared to CORRECT JARVIS at these moments:\n- "
                     + "\n- ".join(corrections))

    try:
        from gemini_client import GenModel
        model = GenModel(
            "gemini-2.5-flash-lite",
            system_instruction=(
                "You extract durable behaviour lessons for an AI assistant named "
                "JARVIS from a session transcript. Output ONLY concise imperative "
                "rules, each on its own line starting with '- ', describing how JARVIS "
                "should behave NEXT time. Capture: mistakes the Architect corrected, "
                "preferences he stated, and pitfalls to avoid. Be specific and reusable "
                "(e.g. '- To open YouTube, use the youtube_video tool, never open_app'). "
                "Ignore one-off chit-chat. If there are NO real lessons, output exactly: NONE"
            ),
        )
        resp = model.generate_content(
            f"Session transcript:\n{convo_text}{corr_text}\n\nExtract the lessons (or NONE):"
        )
        raw = (resp.text or "").strip()
    except Exception as e:
        print(f"[Lessons] extraction failed: {e}")
        return

    with _lock:
        _pending_corrections.clear()

    if not raw or raw.strip().upper() == "NONE":
        return

    new = [ln.strip() for ln in raw.splitlines() if ln.strip().startswith("- ")]
    if new:
        _append_lessons(new)


def _append_lessons(new_lessons: list[str]):
    import os
    import tempfile
    import time

    LESSONS_FILE.parent.mkdir(parents=True, exist_ok=True)
    existing = _existing_lessons(_read())
    existing_norm = {_norm(x[2:]) for x in existing}

    today = datetime.now().strftime("%Y-%m-%d")
    added = []
    for ln in new_lessons:
        body = ln[2:].strip()
        n = _norm(body)
        if not n or n in existing_norm:
            continue
        # skip near-duplicates (one contains the other)
        if any((n in e or e in n) for e in existing_norm if len(e) > 12):
            continue
        existing_norm.add(n)
        added.append(f"- [{today}] {body}")

    if not added:
        return

    all_lessons = existing + added
    if len(all_lessons) > MAX_LESSONS:
        all_lessons = all_lessons[-MAX_LESSONS:]

    final = _header() + "\n" + "\n".join(all_lessons) + "\n"

    with _lock:
        for attempt in range(5):
            try:
                fd, tmp = tempfile.mkstemp(suffix=".tmp", dir=str(LESSONS_FILE.parent))
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as f:
                        f.write(final)
                    os.replace(tmp, str(LESSONS_FILE))
                except Exception:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
                    raise
                print(f"[Lessons] saved {len(added)} new lesson(s)")
                return
            except PermissionError:
                if attempt < 4:
                    time.sleep(0.3 * (2 ** attempt))
                else:
                    print("[Lessons] vault locked — skipped save")
