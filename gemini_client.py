"""
Shared Gemini client for MARK XXXIX — replaces the deprecated
`google.generativeai` package with the new `google-genai` SDK.

Old pattern (dead SDK, support ended):
    import google.generativeai as genai
    genai.configure(api_key=KEY)
    model = genai.GenerativeModel(model_name="gemini-2.5-flash", system_instruction=SYS)
    response = model.generate_content(prompt)

New pattern (drop-in, call sites unchanged):
    from gemini_client import GenModel
    model = GenModel("gemini-2.5-flash", system_instruction=SYS)
    response = model.generate_content(prompt)   # same call
    text = response.text                         # same attribute
"""

import json
import os
import sys
import threading
from pathlib import Path


def _get_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent


_API_CONFIG_PATH = _get_base_dir() / "config" / "api_keys.json"

_client = None

# ── Local fallback (Ollama) ──────────────────────────────────
# When Gemini rate-limits or errors, text-only calls retry on the local
# model via local_client.py. JARVIS_FORCE_LOCAL=1 skips Gemini entirely.
_FORCE_LOCAL = os.environ.get("JARVIS_FORCE_LOCAL", "").strip() in ("1", "true", "yes")

# Error patterns that justify a local retry (quota / transient / outage)
_FALLBACK_PATTERNS = (
    "429", "resource_exhausted", "quota", "rate limit",
    "500", "503", "unavailable", "deadline", "timeout",
    "connection", "getaddrinfo", "ssl",
)

# NOTE: no startup warmup. The local model loads ONLY when a fallback
# actually fires, and unloads ~2 minutes later (keep_alive in local_client).
# This keeps Ollama at zero RAM cost while Gemini is healthy.


class _LocalResponse:
    """Minimal shim matching the .text interface of GenerateContentResponse."""
    def __init__(self, text: str):
        self.text = text


def _meter(method: str, *args):
    """Feed the dashboard's Gemini usage meter. Metering never breaks a call."""
    try:
        import gemini_usage
        getattr(gemini_usage.USAGE, method)(*args)
    except Exception:
        pass


def _get_api_key() -> str:
    with open(_API_CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)["gemini_api_key"]


def get_client():
    """Lazy singleton google.genai Client — created once, reused by all tools."""
    global _client
    if _client is None:
        from google import genai
        _client = genai.Client(api_key=_get_api_key())
    return _client


def _convert_contents(contents):
    """Convert old-SDK content shapes to new-SDK equivalents.

    The old SDK accepted raw-bytes dicts like {"mime_type": ..., "data": ...}
    (used for audio transcription). The new SDK wants types.Part.from_bytes.
    Strings and PIL Images pass through — the new SDK accepts both natively.
    """
    if isinstance(contents, dict) and "mime_type" in contents:
        from google.genai import types
        return types.Part.from_bytes(
            data=contents["data"], mime_type=contents["mime_type"]
        )
    if isinstance(contents, (list, tuple)):
        return [_convert_contents(c) for c in contents]
    return contents


class GenModel:
    """Drop-in replacement for the deprecated genai.GenerativeModel.

    Cloud-first with automatic local fallback: if Gemini fails with a
    quota/transient error and the contents are pure text, the call retries
    on the local Ollama model and returns a shim with the same .text API.
    """

    # ── Central model upgrade (2026-06-12) ────────────────────────────
    # Every call site still names the 2.x models; this single mapping
    # promotes them to the Gemini 3 generation (all free-tier, verified
    # available on this key via models.list). Rollback for everything:
    # set JARVIS_LEGACY_MODELS=1.
    _MODEL_UPGRADES = {
        "gemini-2.5-flash":      "gemini-3-flash-preview",
        "gemini-2.5-flash-lite": "gemini-3.1-flash-lite",
        "gemini-2.0-flash":      "gemini-3.1-flash-lite",
    }

    def __init__(self, model_name: str = "gemini-2.5-flash",
                 system_instruction: str | None = None):
        if os.environ.get("JARVIS_LEGACY_MODELS", "").strip() not in ("1", "true"):
            model_name = self._MODEL_UPGRADES.get(model_name, model_name)
        self.model_name = model_name
        self.system_instruction = system_instruction

    def _try_local(self, contents):
        """Attempt local generation. Returns _LocalResponse or None."""
        try:
            import local_client
            if not local_client.is_available():
                return None
            text = local_client.local_generate(
                contents, system=self.system_instruction
            )
            return _LocalResponse(text) if text else None
        except Exception:
            return None

    def generate_content(self, contents):
        # Multi-brain router (llm_router.py): picks Gemini, Groq, Claude, ...
        # per call and swaps on quota. JARVIS_ROUTER=0 restores the old path.
        if os.environ.get("JARVIS_ROUTER", "1").strip() not in ("0", "false", "no"):
            import llm_router
            return llm_router.route(contents, system=self.system_instruction,
                                    tier=llm_router.tier_for(self.model_name),
                                    gemini_model=self.model_name)
        return self._generate_gemini_only(contents)

    def _generate_gemini_only(self, contents):
        if _FORCE_LOCAL:
            local = self._try_local(contents)
            if local is not None:
                _meter("record_local", self.model_name)
                return local
            print("[LLM] JARVIS_FORCE_LOCAL set but local model unavailable — using Gemini")

        try:
            client = get_client()
            config = None
            if self.system_instruction:
                from google.genai import types
                config = types.GenerateContentConfig(
                    system_instruction=self.system_instruction
                )
            response = client.models.generate_content(
                model=self.model_name,
                contents=_convert_contents(contents),
                config=config,
            )
        except Exception as e:
            _meter("record_error", self.model_name, e)
            err = str(e).lower()
            if any(p in err for p in _FALLBACK_PATTERNS):
                local = self._try_local(contents)
                if local is not None:
                    _meter("record_local", self.model_name)
                    print(f"[LLM] Gemini failed ({str(e)[:60]}) -> local fallback")
                    return local
            raise
        _meter("record", self.model_name, response)
        return response
