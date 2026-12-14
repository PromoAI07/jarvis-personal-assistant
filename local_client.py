"""
Local LLM client for MARK XXXIX — Ollama fallback layer.

When Gemini is rate-limited or down, gemini_client.GenModel falls back here.
Ollama runs as a Windows service on localhost:11434 (installed via winget).

Model: llama3.2:3b by default (~2.5GB RAM, ~12-20 tok/s on the i7-1280P).
Override with env var JARVIS_LOCAL_MODEL.
"""

import os
import time

import requests

OLLAMA_URL    = "http://localhost:11434"
DEFAULT_MODEL = os.environ.get("JARVIS_LOCAL_MODEL", "llama3.2:3b")

# How long the model stays loaded in RAM after a call.
#   "2m"  (default)  → hybrid/fallback mode: releases RAM quickly when idle.
#   "30m" (set by run-local.bat) → local-primary mode: stays responsive.
KEEP_ALIVE = os.environ.get("JARVIS_LOCAL_KEEPALIVE", "2m")

# Availability check cache — don't hammer a dead server on every call
_avail_cache: dict = {"t": 0.0, "ok": False}
_AVAIL_TTL = 30.0   # seconds


def is_available() -> bool:
    """True if the Ollama server is reachable. Cached for 30s."""
    now = time.time()
    if now - _avail_cache["t"] < _AVAIL_TTL:
        return _avail_cache["ok"]
    try:
        r = requests.get(f"{OLLAMA_URL}/api/tags", timeout=1)
        ok = r.status_code == 200
    except Exception:
        ok = False
    _avail_cache["t"] = now
    _avail_cache["ok"] = ok
    return ok


def _contents_to_text(contents) -> str | None:
    """Flatten text-only contents to a single prompt string.
    Returns None if contents contain non-text parts (images, audio)."""
    if isinstance(contents, str):
        return contents
    if isinstance(contents, (list, tuple)):
        parts = []
        for c in contents:
            if isinstance(c, str):
                parts.append(c)
            else:
                return None   # PIL image / Part / anything non-text
        return "\n\n".join(parts)
    return None


def local_generate(contents, system: str | None = None,
                   model: str = DEFAULT_MODEL,
                   timeout: float = 120.0) -> str | None:
    """Generate a reply from the local Ollama model.

    Returns the reply text, or None on any failure (caller decides what next).
    Only handles text contents — multimodal returns None immediately.
    """
    prompt = _contents_to_text(contents)
    if prompt is None:
        return None

    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})

    try:
        r = requests.post(
            f"{OLLAMA_URL}/api/chat",
            json={
                "model": model,
                "messages": messages,
                "stream": False,
                # KEEP_ALIVE controls how long the model stays in RAM (2m
                # hybrid / 30m local-primary). Unloads after, freeing RAM.
                "keep_alive": KEEP_ALIVE,
                # Cap context: Ollama 0.30 defaults to 262k tokens, which
                # allocates a multi-GB KV cache. 8k is plenty for tool calls.
                "options": {"num_ctx": 8192},
            },
            timeout=timeout,
        )
        if r.status_code != 200:
            print(f"[LocalLLM] HTTP {r.status_code}: {r.text[:120]}")
            return None
        text = (r.json().get("message", {}).get("content") or "").strip()
        return text or None
    except Exception as e:
        print(f"[LocalLLM] {type(e).__name__}: {str(e)[:120]}")
        return None


def warm_up():
    """Optional manual warmup (NOT called automatically — costs ~3GB RAM
    while loaded). Use only before a known offline/quota stretch."""
    if not is_available():
        return
    try:
        requests.post(
            f"{OLLAMA_URL}/api/generate",
            json={"model": DEFAULT_MODEL, "prompt": "hi",
                  "stream": False, "keep_alive": KEEP_ALIVE,
                  "options": {"num_predict": 1, "num_ctx": 8192}},
            timeout=60,
        )
        print(f"[LocalLLM] Warmed up: {DEFAULT_MODEL}")
    except Exception:
        pass
