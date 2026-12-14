# actions/obsidian_vault.py
# MARK XXXIX - Obsidian Vault Integration
#
# Gives JARVIS read/write/search access to the user's Obsidian vault.
# Can read project status, update notes, search for content, list tasks,
# and provide proactive suggestions based on vault contents.
#
# NOTE: Obsidian keeps the vault open and may briefly lock files during
# auto-save / sync. All file I/O uses _safe_read / _safe_write with
# retry logic to handle transient PermissionErrors.

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from datetime import datetime


def _get_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


def _load_vault_path() -> Path:
    """Load vault path from config, falling back to hardcoded default."""
    config_path = _get_base_dir() / "config" / "api_keys.json"
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        vault = cfg.get("obsidian_vault_path", "")
        if vault:
            p = Path(vault)
            if p.exists():
                return p
    except Exception:
        pass
    # Default: a 'vault' folder next to JARVIS (set obsidian_vault_path to use Obsidian)
    from vault_path import vault_dir
    return vault_dir()


VAULT_PATH = _load_vault_path()


# ── Safe I/O helpers (handle Obsidian file locks) ────────────────

def _win_cmd_read(path: Path) -> str | None:
    """Fallback: read file via Windows cmd /c type — bypasses Python file locks."""
    if sys.platform != "win32":
        return None
    try:
        r = subprocess.run(
            ["cmd", "/c", "type", str(path)],
            capture_output=True, timeout=5
        )
        if r.returncode == 0 and r.stdout:
            # cmd /c type returns bytes in the console codepage;
            # try UTF-8 first, then fall back to cp1252
            for enc in ("utf-8", "cp1252", "latin-1"):
                try:
                    return r.stdout.decode(enc)
                except UnicodeDecodeError:
                    continue
    except Exception:
        pass
    return None


def _safe_read(path: Path, max_chars: int = 4000, retries: int = 10) -> str:
    """Read a file with retry on PermissionError (Obsidian lock).

    Uses exponential backoff: 0.15s → 0.3s → 0.6s → 1.2s → ...
    Total max wait: ~15s.  After Python retries are exhausted, falls back
    to Windows 'cmd /c type' which can sometimes bypass file locks.
    """
    last_err = None
    for attempt in range(retries):
        try:
            content = path.read_text(encoding="utf-8")
            if max_chars and len(content) > max_chars:
                return content[:max_chars] + f"\n\n... [truncated, {len(content)} total chars]"
            return content
        except PermissionError as e:
            last_err = e
            if attempt < retries - 1:
                time.sleep(0.15 * (2 ** min(attempt, 5)))  # caps at ~4.8s per sleep
            # On the last attempt, fall through to the Windows fallback below
        except Exception as e:
            return f"Error reading {path.name}: {e}"

    # All Python retries failed — try Windows subprocess fallback
    fallback = _win_cmd_read(path)
    if fallback is not None:
        if max_chars and len(fallback) > max_chars:
            return fallback[:max_chars] + f"\n\n... [truncated, {len(fallback)} total chars]"
        return fallback

    return f"File locked by Obsidian: {path.name} — try again in a moment."


def _safe_write(path: Path, content: str, retries: int = 10) -> str:
    """Write a file with retry + atomic write to avoid Obsidian lock conflicts.

    Strategy: write to a temp file in the same directory, then rename.
    os.replace() is atomic on Windows NTFS — Obsidian never sees a half-written file.
    Falls back to PowerShell Set-Content if Python write is blocked.
    """
    import tempfile

    path.parent.mkdir(parents=True, exist_ok=True)

    for attempt in range(retries):
        try:
            # Atomic write: temp file → rename
            fd, tmp_path = tempfile.mkstemp(
                suffix=".tmp", dir=str(path.parent)
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(content)
                os.replace(tmp_path, str(path))
            except Exception:
                # Clean up temp file on failure
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
                raise  # re-raise to hit the PermissionError handler

            rel = path.relative_to(VAULT_PATH) if str(path).startswith(str(VAULT_PATH)) else path
            return f"Updated {rel} successfully."
        except PermissionError:
            if attempt < retries - 1:
                time.sleep(0.15 * (2 ** min(attempt, 5)))  # caps at ~4.8s per sleep
            # On last attempt, fall through to PowerShell fallback
        except Exception as e:
            return f"Error writing {path.name}: {e}"

    # All Python retries failed — try PowerShell fallback on Windows
    if sys.platform == "win32":
        try:
            # Write content to a temp file first, then move via PowerShell
            fd2, tmp2 = tempfile.mkstemp(suffix=".tmp", dir=str(path.parent))
            with os.fdopen(fd2, "w", encoding="utf-8") as f2:
                f2.write(content)
            r = subprocess.run(
                ["powershell", "-Command",
                 f'Move-Item -Path "{tmp2}" -Destination "{path}" -Force'],
                capture_output=True, text=True, timeout=8
            )
            if r.returncode == 0:
                rel = path.relative_to(VAULT_PATH) if str(path).startswith(str(VAULT_PATH)) else path
                return f"Updated {rel} successfully (via fallback)."
            # Clean up if move failed
            try:
                os.unlink(tmp2)
            except OSError:
                pass
        except Exception:
            pass

    return f"File locked by Obsidian: {path.name} — try again in a moment."


def _safe_rglob(base: Path, pattern: str = "*.md"):
    """Walk vault safely — skips .obsidian and catches PermissionError."""
    try:
        for item in base.iterdir():
            if item.name.startswith("."):
                continue
            if item.is_dir():
                try:
                    yield from _safe_rglob(item, pattern)
                except PermissionError:
                    continue
            elif item.is_file():
                from fnmatch import fnmatch
                if fnmatch(item.name, pattern):
                    yield item
    except PermissionError:
        pass

# ── Business folders ──────────────────────────────────────────────
# Short spoken names for vault folders, e.g. {"work": "01 - Work"}.
# Optional: put your own in config/vault_shortcuts.json.
def _load_shortcuts() -> dict:
    try:
        p = Path(__file__).resolve().parent.parent / "config" / "vault_shortcuts.json"
        return {k.lower(): v for k, v in json.loads(p.read_text(encoding="utf-8")).items()}
    except Exception:
        return {}


BUSINESSES = {"jarvis": "JARVIS", **_load_shortcuts()}


def _resolve_path(path_hint: str) -> Path:
    """Resolve a user-friendly path to an actual vault path."""
    hint = path_hint.strip().strip("/").strip("\\")

    # Direct absolute path
    if os.path.isabs(hint):
        return Path(hint)

    # Business alias
    hint_lower = hint.lower()
    for alias, folder in BUSINESSES.items():
        if alias in hint_lower:
            remainder = hint_lower.replace(alias, "").strip(" /\\")
            base = VAULT_PATH / folder
            if remainder:
                # Try to find matching file/folder
                match = _fuzzy_find(base, remainder)
                if match:
                    return match
            return base

    # Try direct path under vault
    direct = VAULT_PATH / hint
    if direct.exists():
        return direct

    # Try adding .md extension
    if not hint.endswith(".md"):
        md_path = VAULT_PATH / (hint + ".md")
        if md_path.exists():
            return md_path

    # Fuzzy search across vault
    match = _fuzzy_find(VAULT_PATH, hint)
    if match:
        return match

    return VAULT_PATH / hint


def _fuzzy_find(base: Path, query: str) -> Path | None:
    """Find a file/folder matching query under base directory."""
    query_lower = query.lower().replace(" ", "").replace("-", "").replace("_", "")

    best_match = None
    best_score = 0

    for item in _safe_rglob(base, "*"):
        if item.name.startswith("."):
            continue
        name_clean = item.name.lower().replace(" ", "").replace("-", "").replace("_", "")
        stem_clean = item.stem.lower().replace(" ", "").replace("-", "").replace("_", "")

        if query_lower == stem_clean or query_lower == name_clean:
            return item  # exact match

        # Partial match scoring
        score = 0
        if query_lower in name_clean:
            score = len(query_lower) / len(name_clean)
        elif query_lower in stem_clean:
            score = len(query_lower) / len(stem_clean)

        # Boost .md files
        if item.suffix == ".md":
            score += 0.1

        if score > best_score:
            best_score = score
            best_match = item

    return best_match if best_score > 0.3 else None


def _read_file(path: Path, max_chars: int = 4000) -> str:
    """Read a markdown file with retry on Obsidian locks."""
    return _safe_read(path, max_chars)


def _list_dir(path: Path, depth: int = 1) -> str:
    """List contents of a vault directory."""
    if not path.exists():
        return f"Path not found: {path}"
    if path.is_file():
        return f"{path.name} (file, {path.stat().st_size} bytes)"

    lines = [f"Contents of {path.relative_to(VAULT_PATH)}:"]
    try:
        items = sorted(path.iterdir(), key=lambda p: (p.is_file(), p.name.lower()))
    except PermissionError:
        return f"Folder locked by Obsidian: {path.name} — try again in a moment."

    for item in items:
        if item.name.startswith("."):
            continue
        if item.is_dir():
            sub_count = sum(1 for _ in _safe_rglob(item))
            lines.append(f"  [folder] {item.name}/ ({sub_count} notes)")
        else:
            try:
                size = item.stat().st_size
            except PermissionError:
                size = 0
            lines.append(f"  {item.name} ({size} bytes)")

    return "\n".join(lines) if lines else "Empty directory."


def _search_vault(query: str, max_results: int = 8) -> str:
    """Search vault files by content and title."""
    query_lower = query.lower()
    results = []

    for md_file in _safe_rglob(VAULT_PATH):
        content = _safe_read(md_file, max_chars=0)
        if content.startswith("File locked") or content.startswith("Error reading"):
            continue

        # Score by matches
        title_match = query_lower in md_file.stem.lower()
        content_matches = content.lower().count(query_lower)

        if title_match or content_matches > 0:
            score = (10 if title_match else 0) + content_matches
            # Get context snippet
            idx = content.lower().find(query_lower)
            snippet = ""
            if idx >= 0:
                start = max(0, idx - 50)
                end = min(len(content), idx + len(query) + 100)
                snippet = content[start:end].replace("\n", " ").strip()

            rel_path = md_file.relative_to(VAULT_PATH)
            results.append((score, str(rel_path), snippet))

    results.sort(key=lambda x: x[0], reverse=True)
    results = results[:max_results]

    if not results:
        return f"No results found for '{query}' in the vault."

    lines = [f"Found {len(results)} results for '{query}':"]
    for score, path, snippet in results:
        lines.append(f"\n  {path}")
        if snippet:
            lines.append(f"    ...{snippet[:120]}...")

    return "\n".join(lines)


def _extract_tasks(path: Path) -> str:
    """Extract unchecked tasks (- [ ]) from a file or directory."""
    tasks = []

    files = [path] if path.is_file() else list(_safe_rglob(path))

    for md_file in files:
        content = _safe_read(md_file, max_chars=0)
        if content.startswith("File locked") or content.startswith("Error reading"):
            continue

        for line in content.splitlines():
            stripped = line.strip()
            if stripped.startswith("- [ ]"):
                task_text = stripped[5:].strip()
                if task_text:
                    rel = md_file.relative_to(VAULT_PATH)
                    tasks.append((str(rel), task_text))

    if not tasks:
        return "No open tasks found."

    lines = [f"Open tasks ({len(tasks)}):"]
    current_file = ""
    for file_path, task in tasks[:25]:
        if file_path != current_file:
            current_file = file_path
            lines.append(f"\n  {file_path}:")
        lines.append(f"    - {task}")

    return "\n".join(lines)


def _write_file(path: Path, content: str, append: bool = False) -> str:
    """Write or append to a vault file with retry on Obsidian locks."""
    if append and path.exists():
        existing = _safe_read(path, max_chars=0)
        if existing.startswith("File locked") or existing.startswith("Error reading"):
            return existing
        content = existing.rstrip() + "\n\n" + content
    return _safe_write(path, content)


def _complete_task(path: Path, task_text: str) -> str:
    """Mark a task as complete in a file (with retry on Obsidian locks)."""
    content = _safe_read(path, max_chars=0)
    if content.startswith("File locked") or content.startswith("Error reading"):
        return content

    task_lower = task_text.lower().strip()
    lines = content.splitlines()
    found = False
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("- [ ]"):
            line_task = stripped[5:].strip().lower()
            # Remove bold markers for matching
            clean_task = line_task.replace("**", "").strip()
            if task_lower in clean_task or clean_task in task_lower:
                lines[i] = line.replace("- [ ]", "- [x]")
                found = True
                break

    if not found:
        return f"Task not found: '{task_text}'"

    return _safe_write(path, "\n".join(lines))


# ── Editing toolkit: safety first ────────────────────────────────
# Every change JARVIS makes is (1) confined to the vault, (2) backed up first
# to <vault>/.jarvis-backups so "undo" can put it back, and (3) reported with
# the exact note path so a misheard name is caught immediately. Deleting
# moves the note to <vault>/.trash (Obsidian's own trash folder), never a
# hard delete, and needs confirmed=yes after the Architect agrees.

BACKUP_DIR = VAULT_PATH / ".jarvis-backups"
TRASH_DIR = VAULT_PATH / ".trash"
UNDO_LOG = BACKUP_DIR / "undo-log.json"


def _rel(p: Path) -> str:
    try:
        return str(p.resolve().relative_to(VAULT_PATH.resolve())).replace("\\", "/")
    except Exception:
        return str(p)


def _inside_vault(p: Path) -> bool:
    try:
        rp = p.resolve()
        vp = VAULT_PATH.resolve()
        if rp == vp or not rp.is_relative_to(vp):
            return False
        rel_parts = rp.relative_to(vp).parts
        return not any(part.startswith(".") for part in rel_parts)   # never .obsidian, .trash, backups
    except Exception:
        return False


def _norm(s: str) -> str:
    return re.sub(r"[\s\-_]+", "", s.lower().removesuffix(".md"))


def _find_note(hint: str) -> tuple[Path | None, str]:
    """Strict lookup for notes that will be CHANGED. Returns (path, '') or
    (None, reason). Exact relative path first, then a unique exact title,
    then the fuzzy matcher; ambiguous titles are refused with the options."""
    hint = (hint or "").strip().strip("/\\")
    if not hint:
        return None, "No note given."
    for cand in (VAULT_PATH / hint, VAULT_PATH / (hint + ".md")):
        if cand.is_file() and _inside_vault(cand):
            return cand, ""
    target = _norm(Path(hint).name)
    same = [p for p in _safe_rglob(VAULT_PATH) if _norm(p.stem) == target]
    if len(same) == 1:
        return same[0], ""
    if len(same) > 1:
        opts = "; ".join(_rel(p) for p in same[:6])
        return None, f"Several notes are called '{Path(hint).name}': {opts}. Say which one (use its folder)."
    p = _resolve_path(hint)
    if p.is_file() and p.suffix == ".md" and _inside_vault(p):
        return p, ""
    return None, f"Note not found: '{hint}'. Use action=search to find it."


def _new_note_path(hint: str) -> Path:
    """Where a NEW note goes. 'Work ideas' -> Work/ideas.md,
    'Folder/Sub/name' -> that path. Always ends in .md, always in the vault."""
    hint = (hint or "").strip().strip("/\\").replace("\\", "/")
    if "/" in hint:
        p = VAULT_PATH / hint
    else:
        low = hint.lower()
        p = None
        for alias, folder in BUSINESSES.items():
            if low.startswith(alias + " ") or low == alias:
                rest = hint[len(alias):].strip() or "Untitled"
                p = VAULT_PATH / folder / rest
                break
        if p is None:
            p = VAULT_PATH / hint
    if p.suffix.lower() != ".md":
        p = p.with_name(p.name + ".md")
    return p


def _backup(p: Path, op: str, extra: dict | None = None) -> None:
    """Copy the note's current text to .jarvis-backups and log it for undo."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    entry = {"at": datetime.now().isoformat(timespec="seconds"), "op": op, "path": _rel(p)}
    if p.exists():
        dst = BACKUP_DIR / stamp / _rel(p)
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(_safe_read(p, max_chars=0), encoding="utf-8")
        entry["backup"] = _rel(dst)
    if extra:
        entry.update(extra)
    log = []
    try:
        log = json.loads(UNDO_LOG.read_text(encoding="utf-8"))
    except Exception:
        pass
    log.append(entry)
    UNDO_LOG.parent.mkdir(parents=True, exist_ok=True)
    UNDO_LOG.write_text(json.dumps(log[-200:], indent=1), encoding="utf-8")


def _read_text_or_error(p: Path) -> tuple[str | None, str]:
    text = _safe_read(p, max_chars=0)
    if text.startswith("File locked") or text.startswith("Error reading"):
        return None, text
    return text, ""


def _read_full(p: Path, section: str = "", start: int = 0) -> str:
    """Read a note; with section, just that heading's part; long notes come in
    12k pages (start=next offset)."""
    text, err = _read_text_or_error(p)
    if text is None:
        return err
    if section:
        rng = _section_range(text, section)
        if not rng:
            heads = ", ".join(h for _, _, h in _headings(text)[:15]) or "none"
            return f"No heading '{section}' in {_rel(p)}. Headings: {heads}"
        a, b, _ = rng
        text = text[a:b]
    page = 12000
    body = text[start:start + page]
    more = f"\n\n[... {len(text) - start - page} more characters, read again with start={start + page}]" \
        if len(text) > start + page else ""
    return f"[{_rel(p)}]\n{body}{more}"


def _headings(text: str):
    out = []
    for m in re.finditer(r"^(#{1,6})\s+(.+?)\s*#*\s*$", text, re.M):
        out.append((m.start(), len(m.group(1)), m.group(2).strip()))
    return out


def _section_range(text: str, section: str):
    """(body_start, body_end, heading) for the section under a heading:
    from the line after the heading to the next heading of the same or
    higher level. Matches exact title first, then contains."""
    hs = _headings(text)
    want = section.strip().lstrip("#").strip().lower()
    pick = next((h for h in hs if h[2].lower() == want), None) or \
        next((h for h in hs if want in h[2].lower()), None)
    if not pick:
        return None
    pos, level, title = pick
    body_start = text.find("\n", pos)
    body_start = len(text) if body_start < 0 else body_start + 1
    end = len(text)
    for p2, l2, _ in hs:
        if p2 > pos and l2 <= level:
            end = p2
            break
    return body_start, end, title


def _write_backed_up(p: Path, new_text: str, op: str, summary: str) -> str:
    if not _inside_vault(p):
        return "Refused: that path is outside the vault."
    _backup(p, op)
    r = _safe_write(p, new_text)
    if not r.startswith("Updated"):
        return r
    return f"{summary} ({_rel(p)}). Say 'undo that' to revert."


def vault_create(path_hint: str, content: str) -> str:
    p = _new_note_path(path_hint)
    if not _inside_vault(p):
        return "Refused: that path is outside the vault."
    if p.exists():
        return f"A note already exists at {_rel(p)}. Use edit/append/replace to change it, or pick another name."
    return _write_backed_up(p, content or f"# {p.stem}\n", "create", "Created the note")


def vault_overwrite(path_hint: str, content: str) -> str:
    p, err = _find_note(path_hint)
    if not p:
        return vault_create(path_hint, content) if "not found" in err else err
    return _write_backed_up(p, content, "overwrite", "Rewrote the whole note")


def vault_replace(path_hint: str, find: str, replace: str, replace_all: bool = False) -> str:
    p, err = _find_note(path_hint)
    if not p:
        return err
    text, err = _read_text_or_error(p)
    if text is None:
        return err
    if not find:
        return "Say what text to find."
    n = text.count(find)
    if n == 0:   # tolerate case/space differences when there is exactly one such match
        rx = re.compile(r"\s+".join(map(re.escape, find.split())), re.I)
        hits = list(rx.finditer(text))
        if len(hits) == 1:
            m = hits[0]
            return _write_backed_up(p, text[:m.start()] + replace + text[m.end():], "replace",
                                    f"Replaced 1 match of '{find[:40]}'")
        return f"'{find[:60]}' was not found in {_rel(p)}. Read the note first to copy the exact text."
    if n > 1 and not replace_all:
        return f"'{find[:60]}' appears {n} times in {_rel(p)}. Give more surrounding text, or set replace_all=yes."
    new = text.replace(find, replace) if replace_all else text.replace(find, replace, 1)
    return _write_backed_up(p, new, "replace", f"Replaced {n if replace_all else 1} match(es)")


def vault_edit_section(path_hint: str, section: str, content: str, mode: str = "replace") -> str:
    """mode: replace (swap the section's body), append (add to its end),
    prepend (add right under the heading). Creates the heading if missing."""
    p, err = _find_note(path_hint)
    if not p:
        return err
    text, err = _read_text_or_error(p)
    if text is None:
        return err
    body = content.rstrip() + "\n"
    rng = _section_range(text, section)
    if not rng:
        new = text.rstrip() + f"\n\n## {section.strip().lstrip('#').strip()}\n{body}"
        return _write_backed_up(p, new, "section", f"Added a new section '{section}'")
    a, b, title = rng
    old = text[a:b]
    if mode == "append":
        mid = old.rstrip() + ("\n" if old.strip() else "") + body + "\n"
    elif mode == "prepend":
        mid = body + old
    else:
        mid = body + "\n"
    return _write_backed_up(p, text[:a] + mid + text[b:].lstrip("\n"), "section",
                            f"Updated the '{title}' section ({mode})")


def vault_add_task(path_hint: str, task: str, section: str = "") -> str:
    task = task.strip().removeprefix("- [ ]").strip()
    if not task:
        return "Say what the task is."
    line = f"- [ ] {task}"
    if section:
        return vault_edit_section(path_hint, section, line, mode="append")
    p, err = _find_note(path_hint)
    if not p:
        return err
    text, err = _read_text_or_error(p)
    if text is None:
        return err
    return _write_backed_up(p, text.rstrip() + "\n" + line + "\n", "add_task", f"Added the task '{task[:60]}'")


def vault_delete(path_hint: str, confirmed: bool) -> str:
    p, err = _find_note(path_hint)
    if not p:
        return err
    if not confirmed:
        size = p.stat().st_size
        return (f"About to delete {_rel(p)} ({size} bytes). It goes to the vault's .trash folder and "
                f"can be undone. Ask the Architect to confirm, then call again with confirmed=yes.")
    dst = TRASH_DIR / _rel(p)
    if dst.exists():
        dst = dst.with_name(f"{dst.stem} ({datetime.now():%Y%m%d-%H%M%S}){dst.suffix}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    _backup(p, "delete", {"trash": _rel(dst)})
    try:
        os.replace(p, dst)
    except Exception as e:
        return f"Could not delete {_rel(p)}: {e}"
    return f"Deleted {_rel(p)} (moved to the vault trash). Say 'undo that' to bring it back."


def vault_move(path_hint: str, new_path: str) -> str:
    """Rename or move a note. new_path may be just a new name (same folder)
    or Folder/Name. Wiki-links elsewhere are NOT rewritten, so say so."""
    p, err = _find_note(path_hint)
    if not p:
        return err
    new_path = (new_path or "").strip().strip("/\\").replace("\\", "/")
    if not new_path:
        return "Say the new name or folder."
    dst = (p.parent / new_path) if "/" not in new_path else (VAULT_PATH / new_path)
    if dst.suffix.lower() != ".md":
        dst = dst.with_name(dst.name + ".md")
    if not _inside_vault(dst):
        return "Refused: the destination is outside the vault."
    if dst.exists():
        return f"There is already a note at {_rel(dst)}."
    dst.parent.mkdir(parents=True, exist_ok=True)
    _backup(p, "move", {"moved_to": _rel(dst)})
    try:
        os.replace(p, dst)
    except Exception as e:
        return f"Could not move it: {e}"
    links = sum(1 for f in _safe_rglob(VAULT_PATH) if f"[[{p.stem}" in _safe_read(f, max_chars=0))
    note = f" {links} other note(s) link to the old name; Obsidian only updates links for moves made inside the app." if links else ""
    return f"Moved {_rel(p)} to {_rel(dst)}.{note}"


def vault_make_folder(path_hint: str) -> str:
    d = VAULT_PATH / (path_hint or "").strip().strip("/\\")
    if not _inside_vault(d):
        return "Refused: that path is outside the vault."
    if d.exists():
        return f"The folder {_rel(d)} already exists."
    d.mkdir(parents=True)
    return f"Created the folder {_rel(d)}."


def vault_undo() -> str:
    """Revert JARVIS's most recent vault change."""
    try:
        log = json.loads(UNDO_LOG.read_text(encoding="utf-8"))
    except Exception:
        log = []
    if not log:
        return "There is nothing of mine to undo in the vault."
    e = log.pop()
    path = VAULT_PATH / e["path"]
    try:
        if e["op"] == "delete":
            src = VAULT_PATH / e["trash"]
            path.parent.mkdir(parents=True, exist_ok=True)
            os.replace(src, path)
            msg = f"Restored {e['path']} from the trash."
        elif e["op"] == "move":
            os.replace(VAULT_PATH / e["moved_to"], path)
            msg = f"Moved it back to {e['path']}."
        elif e["op"] == "create" and not e.get("backup"):
            if path.exists():
                dst = TRASH_DIR / e["path"]
                dst.parent.mkdir(parents=True, exist_ok=True)
                os.replace(path, dst)
            msg = f"Removed the note I created ({e['path']}, kept in the vault trash)."
        else:
            old = (VAULT_PATH / e["backup"]).read_text(encoding="utf-8")
            r = _safe_write(path, old)
            if not r.startswith("Updated"):
                return r
            msg = f"Restored {e['path']} to how it was before my {e['op']}."
    except Exception as ex:
        return f"Undo failed: {ex}"
    UNDO_LOG.write_text(json.dumps(log, indent=1), encoding="utf-8")
    return msg


def vault_history(n: int = 8) -> str:
    try:
        log = json.loads(UNDO_LOG.read_text(encoding="utf-8"))
    except Exception:
        log = []
    if not log:
        return "I haven't changed anything in the vault yet."
    lines = [f"My last {min(n, len(log))} vault changes (newest first):"]
    for e in reversed(log[-n:]):
        lines.append(f"  {e['at']}  {e['op']}  {e['path']}")
    return "\n".join(lines)


def _project_folders() -> list[tuple[str, str]]:
    """The vault's top-level folders are the projects."""
    if not VAULT_PATH.exists():
        return []
    return [(d.name, d.name) for d in sorted(VAULT_PATH.iterdir())
            if d.is_dir() and not d.name.startswith(".") and d.name != "JARVIS"][:8]


def _get_daily_briefing() -> str:
    """Generate a project status briefing from the vault."""
    lines = ["=== DAILY BRIEFING ===", f"Date: {datetime.now().strftime('%A, %B %d, %Y')}", ""]

    # Check each business for open tasks and recent updates
    for biz_name, folder in _project_folders():
        biz_path = VAULT_PATH / folder
        if not biz_path.exists():
            continue

        # Count open tasks
        task_count = 0
        for md in _safe_rglob(biz_path):
            text = _safe_read(md, max_chars=0)
            if not text.startswith("File locked") and not text.startswith("Error reading"):
                task_count += text.count("- [ ]")

        # Find recently modified files
        recent = []
        for md in _safe_rglob(biz_path):
            try:
                mtime = md.stat().st_mtime
                age_hours = (datetime.now().timestamp() - mtime) / 3600
                if age_hours < 72:  # last 3 days
                    recent.append((age_hours, md.relative_to(VAULT_PATH)))
            except Exception:
                pass

        recent.sort()
        lines.append(f"--- {biz_name} ---")
        lines.append(f"  Open tasks: {task_count}")
        if recent:
            lines.append(f"  Recently updated:")
            for hours, rel in recent[:3]:
                if hours < 1:
                    age = f"{int(hours*60)} min ago"
                elif hours < 24:
                    age = f"{int(hours)} hours ago"
                else:
                    age = f"{int(hours/24)} days ago"
                lines.append(f"    {rel.name} ({age})")
        lines.append("")

    # Check roadmap tasks
    roadmap = VAULT_PATH / "Roadmap.md"
    if roadmap.exists():
        text = _safe_read(roadmap, max_chars=0)
        if not text.startswith("File locked") and not text.startswith("Error reading"):
            open_tasks = text.count("- [ ]")
            done_tasks = text.count("- [x]")
            total = open_tasks + done_tasks
            pct = int(done_tasks / total * 100) if total > 0 else 0
            lines.append(f"--- Q2 Roadmap ---")
            lines.append(f"  Progress: {done_tasks}/{total} tasks ({pct}%)")
            lines.append(f"  Remaining: {open_tasks} tasks")

    return "\n".join(lines)


# ── Main entry point ─────────────────────────────────────────────

def obsidian_vault(
    parameters=None,
    response=None,
    player=None,
    session_memory=None,
) -> str:
    params = parameters or {}
    action = params.get("action", "").lower().strip().replace(" ", "_").replace("-", "_")
    path_hint = params.get("path", "")
    query = params.get("query", "")
    content = params.get("content", "")
    task_text = params.get("task_text", "")
    section = str(params.get("section", "") or "").strip()
    yes = lambda k: str(params.get(k, "")).strip().lower() in ("yes", "true", "1", "confirm", "confirmed")

    if player:
        player.write_log(f"[vault] {action}")

    try:
        if action in ("read", "open", "show"):
            if not path_hint:
                return "Please specify which note to read."
            path = _resolve_path(path_hint)
            if not path.exists():
                return f"Note not found: {path_hint}. Try searching with action=search."
            if not _inside_vault(path) and path.resolve() != VAULT_PATH.resolve():
                return "Refused: that path is outside the vault."
            if path.is_dir():
                return _list_dir(path)
            try:
                start = int(params.get("start", 0) or 0)
            except ValueError:
                start = 0
            return _read_full(path, section=section, start=start)

        # ── editing ──
        elif action in ("create", "new", "new_note", "create_note"):
            return vault_create(path_hint, content)

        elif action in ("replace", "find_replace", "edit_text"):
            return vault_replace(path_hint, str(params.get("find", "")),
                                 str(params.get("replace", content if content else "")), yes("replace_all"))

        elif action in ("edit_section", "section", "update_section"):
            if not section:
                return "Say which heading (section) to edit."
            return vault_edit_section(path_hint, section, content, str(params.get("mode", "replace")).lower())

        elif action in ("add_task", "new_task", "todo"):
            return vault_add_task(path_hint, task_text or content, section)

        elif action in ("delete", "remove", "trash"):
            return vault_delete(path_hint, yes("confirmed"))

        elif action in ("move", "rename"):
            return vault_move(path_hint, str(params.get("new_path", "") or content))

        elif action in ("make_folder", "create_folder", "mkdir", "new_folder"):
            return vault_make_folder(path_hint)

        elif action in ("undo", "revert"):
            return vault_undo()

        elif action in ("history", "changes", "recent_changes"):
            return vault_history()

        elif action in ("headings", "outline", "structure"):
            p, err = _find_note(path_hint)
            if not p:
                return err
            text, err = _read_text_or_error(p)
            if text is None:
                return err
            hs = _headings(text)
            return f"{_rel(p)} headings:\n" + ("\n".join("  " * (l - 1) + t for _, l, t in hs) or "  (none)")

        elif action == "list":
            path = _resolve_path(path_hint) if path_hint else VAULT_PATH
            return _list_dir(path)

        elif action == "search":
            if not query:
                return "Please specify what to search for."
            return _search_vault(query)

        elif action == "tasks":
            path = _resolve_path(path_hint) if path_hint else VAULT_PATH
            return _extract_tasks(path)

        elif action == "complete_task":
            if not path_hint or not task_text:
                return "Need both path and task_text to complete a task."
            path, err = _find_note(path_hint)
            if not path:
                return err
            _backup(path, "complete_task")
            r = _complete_task(path, task_text)
            return r + (f" ({_rel(path)}). Say 'undo that' to revert." if r.startswith("Updated") else "")

        elif action in ("write", "overwrite", "rewrite"):
            if not path_hint or not content:
                return "Need both path and content to write."
            return vault_overwrite(path_hint, content)

        elif action == "append":
            if not path_hint or not content:
                return "Need both path and content to append."
            if section:
                return vault_edit_section(path_hint, section, content, mode="append")
            path, err = _find_note(path_hint)
            if not path:
                return vault_create(path_hint, content) if "not found" in err else err
            text, err = _read_text_or_error(path)
            if text is None:
                return err
            return _write_backed_up(path, text.rstrip() + "\n\n" + content, "append", "Added to the end of the note")

        elif action == "briefing":
            return _get_daily_briefing()

        elif action == "projects":
            # Quick overview of all businesses
            lines = ["=== YOUR PROJECTS ==="]
            for label, folder in _project_folders():
                biz_path = VAULT_PATH / folder
                if biz_path.exists():
                    note_count = sum(1 for _ in _safe_rglob(biz_path))
                    task_count = 0
                    for md in _safe_rglob(biz_path):
                        text = _safe_read(md, max_chars=0)
                        if not text.startswith("File locked") and not text.startswith("Error reading"):
                            task_count += text.count("- [ ]")
                    lines.append(f"\n  {label}")
                    lines.append(f"    Notes: {note_count} | Open tasks: {task_count}")
            return "\n".join(lines)

        else:
            return (
                f"Unknown vault action: '{action}'. "
                f"Available: read, list, search, headings, tasks, briefing, projects, create, append, "
                f"replace, edit_section, add_task, complete_task, write, move, delete, make_folder, undo, history"
            )

    except Exception as e:
        return f"Vault error: {e}"
