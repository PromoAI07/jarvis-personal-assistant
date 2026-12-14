"""
AI brain router for JARVIS: every "thinking" call (agent planning, tools,
summaries, vision) can run on any LLM the Architect has a key for, and the
router swaps between them so JARVIS is never out of quota.

Providers
  gemini       Google Gemini (key in config/api_keys.json, same as the voice)
  anthropic    Claude API (official anthropic SDK)
  claude_code  Claude Code CLI (`claude -p`, uses the Claude subscription)
  ollama       local model, always the last safety net
  everything else speaks the OpenAI chat protocol (official openai SDK with
  a base_url): Groq, Cerebras, OpenRouter, Mistral, GitHub Models, NVIDIA,
  SambaNova, Together, DeepSeek, xAI, OpenAI, plus custom slots.

Modes (config/llm_providers.json, editable from the dashboard)
  auto     best answer for the speed: quality minus a latency penalty, using
           the real measured speed of each brain on this PC
  best     highest quality first
  fastest  lowest measured latency first
  single   one chosen brain; with "backup" on, the rest take over if it fails

Paid providers (Claude API, OpenAI, xAI, DeepSeek, Together) follow the
"paid" policy: never | last_resort (default) | normal.

A brain that runs out of quota is benched for a while (until its daily
reset when the error says so), a bad key is benched until the key changes,
and a slow or broken one simply loses its place in the ranking.

Nothing in here may crash a caller: route() either returns text or raises
the last provider error, exactly like the old Gemini-only path did.
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path


def _base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent


BASE_DIR    = _base_dir()
CONFIG_PATH = BASE_DIR / "config" / "llm_providers.json"
KEYS_PATH   = BASE_DIR / "config" / "api_keys.json"
STATS_PATH  = BASE_DIR / "memory" / "llm_router_stats.json"

MODES  = ("auto", "best", "fastest", "single")
PAID   = ("never", "last_resort", "normal")

# ── Provider presets ───────────────────────────────────────────────────
# quality: rough answer quality 1-10 for (smart, fast) tiers.
# lat:     typical seconds per call before JARVIS has measured it here.
# Model names are editable in the dashboard; "Test" lists what the key can use.
PRESETS: dict[str, dict] = {
    "gemini": {
        "label": "Google Gemini", "kind": "gemini", "free": True,
        "smart": "gemini-3-flash-preview", "fast": "gemini-3.1-flash-lite",
        "vision": True, "audio": True, "quality": (8.5, 6.5), "lat": (2.5, 1.2),
        "signup": "https://aistudio.google.com/apikey",
        "note": "Same key as the voice. Free tier.",
    },
    "groq": {
        "label": "Groq", "kind": "openai", "free": True,
        "base_url": "https://api.groq.com/openai/v1",
        "smart": "openai/gpt-oss-120b", "fast": "openai/gpt-oss-20b",
        "quality": (7.5, 6.0), "lat": (0.9, 0.5),
        "signup": "https://console.groq.com/keys", "note": "Free, extremely fast.",
    },
    "cerebras": {
        "label": "Cerebras", "kind": "openai", "free": True,
        "base_url": "https://api.cerebras.ai/v1",
        "smart": "gpt-oss-120b", "fast": "llama3.1-8b",
        "quality": (7.5, 5.0), "lat": (0.7, 0.4),
        "signup": "https://cloud.cerebras.ai/", "note": "Free, the fastest there is.",
    },
    "openrouter": {
        "label": "OpenRouter (free models)", "kind": "openai", "free": True,
        "base_url": "https://openrouter.ai/api/v1",
        "smart": "meta-llama/llama-3.3-70b-instruct:free",
        "fast": "meta-llama/llama-3.3-70b-instruct:free",
        "quality": (7.0, 6.0), "lat": (3.0, 3.0), "free_only": True,
        "signup": "https://openrouter.ai/keys",
        "note": "Hundreds of models; Test picks free ones (names ending :free).",
    },
    "mistral": {
        "label": "Mistral", "kind": "openai", "free": True,
        "base_url": "https://api.mistral.ai/v1",
        "smart": "mistral-medium-latest", "fast": "mistral-small-latest",
        "vision_model": "mistral-small-latest",
        "quality": (7.5, 6.0), "lat": (2.0, 1.0),
        "signup": "https://console.mistral.ai/api-keys", "note": "Free Experiment plan.",
    },
    "github": {
        "label": "GitHub Models", "kind": "openai", "free": True,
        "base_url": "https://models.github.ai/inference",
        "smart": "openai/gpt-4.1", "fast": "openai/gpt-4.1-mini",
        "vision_model": "openai/gpt-4.1-mini",
        "quality": (8.0, 6.5), "lat": (2.5, 1.5),
        "signup": "https://github.com/settings/personal-access-tokens",
        "note": "Free with a GitHub token (Models: read). Small daily limits.",
    },
    "nvidia": {
        "label": "NVIDIA NIM", "kind": "openai", "free": True,
        "base_url": "https://integrate.api.nvidia.com/v1",
        "smart": "meta/llama-3.3-70b-instruct", "fast": "meta/llama-3.1-8b-instruct",
        "quality": (6.5, 4.5), "lat": (2.5, 1.0),
        "signup": "https://build.nvidia.com/", "note": "Free developer credits.",
    },
    "sambanova": {
        "label": "SambaNova", "kind": "openai", "free": True,
        "base_url": "https://api.sambanova.ai/v1",
        "smart": "Meta-Llama-3.3-70B-Instruct", "fast": "Meta-Llama-3.1-8B-Instruct",
        "quality": (6.5, 4.5), "lat": (1.2, 0.6),
        "signup": "https://cloud.sambanova.ai/apis", "note": "Free tier, very fast.",
    },
    "anthropic": {
        "label": "Claude API", "kind": "anthropic", "free": False,
        "smart": "claude-opus-5-5", "fast": "claude-haiku-5-5",
        "vision": True, "quality": (9.5, 7.5), "lat": (4.0, 1.5),
        "signup": "https://platform.claude.com/settings/keys",
        "note": "Paid per use. Smartest answers.",
    },
    "claude_code": {
        "label": "Claude Code (subscription)", "kind": "claude_code", "free": True,
        "smart": "sonnet", "fast": "haiku", "keyless": True,
        "quality": (9.0, 7.0), "lat": (12.0, 8.0),
        "signup": "", "note": "No key: uses your Claude Code sign-in. Slow (5-15 s), so it is a backup.",
    },
    "openai": {
        "label": "OpenAI", "kind": "openai", "free": False,
        "base_url": "https://api.openai.com/v1",
        "smart": "gpt-4.1", "fast": "gpt-4.1-mini", "vision_model": "gpt-4.1-mini",
        "quality": (8.5, 6.5), "lat": (2.5, 1.2),
        "signup": "https://platform.openai.com/api-keys", "note": "Paid per use.",
    },
    "xai": {
        "label": "xAI Grok", "kind": "openai", "free": False,
        "base_url": "https://api.x.ai/v1",
        "smart": "grok-4", "fast": "grok-3-mini",
        "quality": (8.5, 6.5), "lat": (4.0, 2.0),
        "signup": "https://console.x.ai/", "note": "Paid per use.",
    },
    "deepseek": {
        "label": "DeepSeek", "kind": "openai", "free": False,
        "base_url": "https://api.deepseek.com",
        "smart": "deepseek-chat", "fast": "deepseek-chat",
        "quality": (8.0, 7.0), "lat": (4.0, 4.0),
        "signup": "https://platform.deepseek.com/api_keys", "note": "Paid, very cheap.",
    },
    "together": {
        "label": "Together AI", "kind": "openai", "free": False,
        "base_url": "https://api.together.xyz/v1",
        "smart": "meta-llama/Llama-3.3-70B-Instruct-Turbo",
        "fast": "meta-llama/Meta-Llama-3.1-8B-Instruct-Turbo",
        "quality": (6.5, 4.5), "lat": (1.5, 0.8),
        "signup": "https://api.together.ai/settings/api-keys", "note": "Paid per use.",
    },
    "custom1": {
        "label": "Custom 1", "kind": "openai", "free": True, "custom": True,
        "base_url": "", "smart": "", "fast": "",
        "quality": (7.0, 5.0), "lat": (2.0, 1.0), "signup": "",
        "note": "Any OpenAI-compatible service: set its address and model names.",
    },
    "custom2": {
        "label": "Custom 2", "kind": "openai", "free": True, "custom": True,
        "base_url": "", "smart": "", "fast": "",
        "quality": (7.0, 5.0), "lat": (2.0, 1.0), "signup": "",
        "note": "Any OpenAI-compatible service: set its address and model names.",
    },
    "ollama": {
        "label": "Local (Ollama)", "kind": "openai", "free": True, "keyless": True,
        "base_url": "http://localhost:11434/v1",
        "smart": os.environ.get("JARVIS_LOCAL_MODEL", "llama3.2:3b"),
        "fast": os.environ.get("JARVIS_LOCAL_MODEL", "llama3.2:3b"),
        "quality": (3.0, 3.0), "lat": (8.0, 6.0), "local": True,
        "signup": "", "note": "Runs on this laptop, works offline. Always the last resort.",
    },
}

EDITABLE = ("enabled", "key", "smart", "fast", "vision", "base_url", "label", "quality_smart", "quality_fast")
DEFAULT_CONFIG = {
    "mode": "auto",
    "single": "gemini",
    "backup": True,
    "paid": "last_resort",
    "providers": {"gemini": {"enabled": True}, "ollama": {"enabled": True}},
}


class ProviderError(Exception):
    """kind: quota | auth | model | busy | refused | input"""
    def __init__(self, kind: str, msg: str, retry_after: float | None = None):
        super().__init__(msg)
        self.kind = kind
        self.retry_after = retry_after


# ── Config / stats persistence ─────────────────────────────────────────

_lock = threading.RLock()
_cfg_cache: dict = {"mtime": None, "cfg": None}
_stats: dict | None = None
_stats_dirty_at = 0.0
_bench: dict[str, dict] = {}       # provider -> {"until": t, "why": str, "key": fingerprint}
_last: dict = {}
_no_image: set[str] = set()        # Gemini models that refused a picture


def _read_json(p: Path, default):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write_json(p: Path, data) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)


def load_config() -> dict:
    with _lock:
        try:
            mt = CONFIG_PATH.stat().st_mtime
        except OSError:
            mt = None
        if _cfg_cache["cfg"] is not None and _cfg_cache["mtime"] == mt:
            return _cfg_cache["cfg"]
        cfg = json.loads(json.dumps(DEFAULT_CONFIG))
        disk = _read_json(CONFIG_PATH, {}) if mt else {}
        for k in ("mode", "single", "backup", "paid"):
            if k in disk:
                cfg[k] = disk[k]
        for name, p in (disk.get("providers") or {}).items():
            if name in PRESETS and isinstance(p, dict):
                cfg["providers"].setdefault(name, {}).update(p)
        # A key already in api_keys.json counts (OpenRouter was there before)
        keys = _read_json(KEYS_PATH, {})
        ork = str(keys.get("openrouter_api_key") or "")
        if ork and not ork.startswith("OPTIONAL") and not cfg["providers"].get("openrouter", {}).get("key"):
            cfg["providers"].setdefault("openrouter", {}).setdefault("key", ork)
        _cfg_cache.update(mtime=mt, cfg=cfg)
        return cfg


def save_config(update: dict) -> dict:
    """Merge a dashboard edit into config/llm_providers.json. Empty key = keep old key;
    key "-" = remove it."""
    with _lock:
        disk = _read_json(CONFIG_PATH, {}) or {}
        disk.setdefault("providers", {})
        if update.get("mode") in MODES:
            disk["mode"] = update["mode"]
        if update.get("single") in PRESETS:
            disk["single"] = update["single"]
        if "backup" in update:
            disk["backup"] = bool(update["backup"])
        if update.get("paid") in PAID:
            disk["paid"] = update["paid"]
        for name, p in (update.get("providers") or {}).items():
            if name not in PRESETS or not isinstance(p, dict):
                continue
            cur = disk["providers"].setdefault(name, {})
            for k, v in p.items():
                if k not in EDITABLE:
                    continue
                if k == "key":
                    v = str(v or "").strip()
                    if not v:
                        continue                  # blank box = keep the saved key
                    if v == "-":
                        cur.pop("key", None)
                        _unbench(name)
                        continue
                    _unbench(name)               # a new key gets a fresh chance
                elif k == "enabled":
                    v = bool(v)
                elif k.startswith("quality"):
                    try:
                        v = max(1.0, min(10.0, float(v)))
                    except Exception:
                        continue
                else:
                    v = str(v or "").strip()
                    _unbench(name)               # new model / address: try again
                cur[k] = v
        _write_json(CONFIG_PATH, disk)
        _cfg_cache["cfg"] = None
        return load_config()


def _stats_get() -> dict:
    global _stats
    if _stats is None:
        _stats = _read_json(STATS_PATH, {}) or {}
    return _stats


def _stats_save(force: bool = False) -> None:
    global _stats_dirty_at
    now = time.time()
    if not force and now - _stats_dirty_at < 20:
        return
    _stats_dirty_at = now
    try:
        _write_json(STATS_PATH, _stats_get())
    except Exception:
        pass


def _today() -> str:
    return time.strftime("%Y-%m-%d")


def _record(name: str, tier: str, ok: bool, secs: float, why: str = "") -> None:
    with _lock:
        s = _stats_get().setdefault(name, {})
        day = s.setdefault("days", {}).setdefault(_today(), {"ok": 0, "fail": 0})
        day["ok" if ok else "fail"] += 1
        if len(s["days"]) > 14:
            for d in sorted(s["days"])[:-14]:
                s["days"].pop(d, None)
        if ok:
            key = f"lat_{tier}"
            prev = s.get(key)
            s[key] = round(secs if prev is None else prev * 0.7 + secs * 0.3, 3)
            s["last_ok"] = time.time()
        else:
            s["last_error"] = why[:200]
            s["last_error_at"] = time.time()
        _stats_save()


# ── Provider settings helpers ──────────────────────────────────────────

def _pcfg(name: str, cfg: dict | None = None) -> dict:
    cfg = cfg or load_config()
    merged = dict(PRESETS[name])
    user = cfg["providers"].get(name, {})
    for k in ("smart", "fast", "base_url", "label"):
        if user.get(k):
            merged[k] = user[k]
    if "vision" in user:                       # "" = this brain gets no pictures
        merged["vision_model"] = user["vision"]
    q = list(merged["quality"])
    if user.get("quality_smart"):
        q[0] = float(user["quality_smart"])
    if user.get("quality_fast"):
        q[1] = float(user["quality_fast"])
    merged["quality"] = tuple(q)
    merged["enabled"] = bool(user.get("enabled", False))
    merged["key"] = _key_for(name, user)
    return merged


def _key_for(name: str, user: dict) -> str:
    if name == "gemini":
        k = str(_read_json(KEYS_PATH, {}).get("gemini_api_key") or "")
        return "" if k.startswith("YOUR_") else k
    return str(user.get("key") or "")


def _fingerprint(p: dict) -> str:
    return f'{p.get("key", "")[-6:]}|{p.get("base_url")}'


def _usable(name: str, p: dict) -> str:
    """'' if the brain can be tried now, else why not."""
    if not p["enabled"]:
        return "off"
    if p.get("custom") and not (p.get("base_url") and p.get("smart")):
        return "not set up"
    if not p.get("keyless") and not p["key"]:
        return "no key"
    if p.get("local"):
        try:
            import local_client               # cached 30 s, so this is cheap
            if not local_client.is_available() and not ensure_ollama():
                return "not running"
        except Exception:
            pass
    b = _bench.get(name)
    if b:
        if b.get("fp") != _fingerprint(p):
            _bench.pop(name, None)
        elif b["until"] > time.time():
            return b["why"]
        else:
            _bench.pop(name, None)
    return ""


_ollama_try = {"at": 0.0}


def ensure_ollama(wait: float = 8.0) -> bool:
    """Start the local Ollama server (hidden) when it isn't running, so the
    free offline brain is always the last link in the chain. Tries at most
    once every 5 minutes; True when it answers."""
    import local_client
    if local_client.is_available():
        return True
    if time.time() - _ollama_try["at"] < 300:
        return False
    _ollama_try["at"] = time.time()
    exe = next((p for p in (
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Ollama" / "ollama.exe",
        Path(r"C:\Program Files\Ollama\ollama.exe")) if p.exists()), None)
    if exe is None:
        return False
    try:
        env = dict(os.environ)
        env.setdefault("OLLAMA_CONTEXT_LENGTH", "8192")   # room for JARVIS's tools
        subprocess.Popen([str(exe), "serve"], env=env,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        print("[Brain] starting the local Ollama brain...")
    except Exception as e:
        print(f"[Brain] could not start Ollama: {e}")
        return False
    t0 = time.time()
    while time.time() - t0 < wait:
        time.sleep(0.5)
        local_client._avail_cache["t"] = 0.0        # force a fresh check
        if local_client.is_available():
            return True
    return False


def _unbench(name: str) -> None:
    for k in [k for k in _bench if k == name or k.startswith(name + "|")]:
        _bench.pop(k, None)


def _model_ok(name: str, p: dict, model: str) -> bool:
    """False only for a model this brain said does not exist (other models still work)."""
    b = _bench.get(f"{name}|{model}")
    if not b:
        return True
    if b.get("fp") != _fingerprint(p):
        _bench.pop(f"{name}|{model}", None)
        return True
    return False


def missing_models(name: str) -> list[str]:
    return [k.split("|", 1)[1] for k in _bench if k.startswith(name + "|")]


def _bench_for(name: str, p: dict, err: ProviderError, model: str = "") -> None:
    now = time.time()
    prev = _bench.get(name, {})
    if err.kind == "model":
        # only THIS model is gone; the brain keeps working with its others
        _bench[f"{name}|{model}"] = {"until": now + 10 ** 9, "why": "model not found",
                                     "secs": 10 ** 9, "fp": _fingerprint(p)}
        return
    if err.kind == "auth":
        secs, why = 10 ** 9, "bad key"
    elif err.kind == "quota":
        msg = str(err).lower()
        if any(w in msg for w in ("per day", "perday", "daily", "per_day", "rpd")):
            secs, why = 3600, "daily limit reached"
        else:
            secs = err.retry_after or min(900, max(60, prev.get("secs", 30) * 2))
            why = "rate limited"
    elif err.kind == "busy":
        secs, why = 20, "busy"
    else:
        return
    _bench[name] = {"until": now + secs, "why": why, "secs": secs, "fp": _fingerprint(p)}


# ── Turning caller contents into chat parts ────────────────────────────

def _parts(contents):
    """-> (list of ("text", str) / ("image", mime, b64) / ("audio", ...), native_only)."""
    out, native = [], False
    items = contents if isinstance(contents, (list, tuple)) else [contents]
    for c in items:
        if isinstance(c, str):
            out.append(("text", c))
        elif isinstance(c, dict) and "mime_type" in c:
            mime = str(c["mime_type"])
            data = c.get("data") or b""
            if isinstance(data, str):
                b64 = data
            else:
                b64 = base64.b64encode(data).decode()
            out.append(("image" if mime.startswith("image/") else "audio", mime, b64))
            if not mime.startswith("image/"):
                native = True
        elif hasattr(c, "save") and hasattr(c, "mode"):        # PIL image
            buf = io.BytesIO()
            img = c.convert("RGB") if c.mode not in ("RGB", "L") else c
            img.save(buf, format="JPEG", quality=88)
            out.append(("image", "image/jpeg", base64.b64encode(buf.getvalue()).decode()))
        else:
            native = True                                       # google types.Part etc.
            out.append(("text", ""))
    return out, native


def _needs(parts) -> set:
    return {p[0] for p in parts if p[0] in ("image", "audio")}


# ── Calling each kind of provider ──────────────────────────────────────

def _openai_call(p: dict, model: str, system: str | None, parts, timeout: float) -> str:
    import openai
    client = openai.OpenAI(api_key=p["key"] or "none", base_url=p["base_url"],
                           timeout=timeout, max_retries=0)
    content = []
    for part in parts:
        if part[0] == "text" and part[1]:
            content.append({"type": "text", "text": part[1]})
        elif part[0] == "image":
            content.append({"type": "image_url",
                            "image_url": {"url": f"data:{part[1]};base64,{part[2]}"}})
    if all(c["type"] == "text" for c in content):
        content = "\n\n".join(c["text"] for c in content)
    msgs = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": content}]
    try:
        r = client.chat.completions.create(model=model, messages=msgs)
    except openai.AuthenticationError as e:
        raise ProviderError("auth", str(e))
    except openai.PermissionDeniedError as e:
        raise ProviderError("auth", str(e))
    except openai.NotFoundError as e:
        raise ProviderError("model", str(e))
    except openai.RateLimitError as e:
        raise ProviderError("quota", str(e), _retry_after(getattr(e, "response", None)))
    except openai.BadRequestError as e:
        msg = str(e).lower()
        if "model" in msg and any(w in msg for w in ("not found", "does not exist", "unknown", "invalid model", "decommissioned")):
            raise ProviderError("model", str(e))
        raise ProviderError("input", str(e))
    except openai.APIStatusError as e:
        if e.status_code == 402:
            raise ProviderError("quota", "out of credits: " + str(e), 3600)
        raise ProviderError("busy", str(e))
    except (openai.APITimeoutError, openai.APIConnectionError) as e:
        raise ProviderError("busy", f"{type(e).__name__}: {e}")
    text = (r.choices[0].message.content or "").strip() if r.choices else ""
    if not text:
        raise ProviderError("busy", "empty answer")
    return text


def _anthropic_call(p: dict, model: str, system: str | None, parts, timeout: float) -> str:
    import anthropic
    client = anthropic.Anthropic(api_key=p["key"], timeout=timeout, max_retries=0)
    content = []
    for part in parts:
        if part[0] == "image":
            content.append({"type": "image",
                            "source": {"type": "base64", "media_type": part[1], "data": part[2]}})
    for part in parts:
        if part[0] == "text" and part[1]:
            content.append({"type": "text", "text": part[1]})
    kwargs = dict(model=model, max_tokens=16000,
                  messages=[{"role": "user", "content": content}],
                  output_config={"effort": "low"})      # JARVIS wants quick replies
    if system:
        kwargs["system"] = system
    try:
        r = client.messages.create(**kwargs)
    except anthropic.AuthenticationError as e:
        raise ProviderError("auth", str(e))
    except anthropic.PermissionDeniedError as e:
        raise ProviderError("auth", str(e))
    except anthropic.NotFoundError as e:
        raise ProviderError("model", str(e))
    except anthropic.RateLimitError as e:
        raise ProviderError("quota", str(e), _retry_after(getattr(e, "response", None)))
    except anthropic.BadRequestError as e:
        msg = str(e).lower()
        if "credit balance" in msg:
            raise ProviderError("quota", "out of credits: " + str(e), 3600)
        raise ProviderError("input", str(e))
    except anthropic.APIStatusError as e:
        raise ProviderError("busy", str(e))
    except anthropic.APIConnectionError as e:          # includes timeouts
        raise ProviderError("busy", f"{type(e).__name__}: {e}")
    if r.stop_reason == "refusal":
        raise ProviderError("refused", "Claude declined this request")
    text = "".join(b.text for b in r.content if b.type == "text").strip()
    if not text:
        raise ProviderError("busy", "empty answer")
    return text


def _claude_code_call(p: dict, model: str, system: str | None, parts, timeout: float) -> str:
    exe = None
    for cand in ("claude.cmd", "claude"):
        from shutil import which
        exe = which(cand)
        if exe:
            break
    if not exe:
        raise ProviderError("auth", "Claude Code is not installed")
    prompt = "\n\n".join(x[1] for x in parts if x[0] == "text" and x[1])
    args = [exe, "-p", "--model", model, "--output-format", "text"]
    if system:
        args += ["--append-system-prompt", system]
    try:
        r = subprocess.run(args, input=prompt, capture_output=True, text=True, encoding="utf-8",
                           timeout=timeout, cwd=tempfile.gettempdir(),
                           creationflags=0x08000000 if os.name == "nt" else 0)
    except subprocess.TimeoutExpired:
        raise ProviderError("busy", "Claude Code took too long")
    out = (r.stdout or "").strip()
    err = ((r.stderr or "") + " " + out).lower()
    if r.returncode != 0 or not out:
        if any(w in err for w in ("log in", "login", "not logged", "authenticate", "/login")):
            raise ProviderError("auth", "Claude Code is signed out (run `claude` and log in)")
        if any(w in err for w in ("usage limit", "limit reached", "rate limit")):
            raise ProviderError("quota", "Claude Code usage limit reached", 1800)
        raise ProviderError("busy", (r.stderr or out or "no answer")[:200])
    return out


def _gemini_call(p: dict, model: str, system: str | None, contents, timeout: float):
    """Uses the shared google-genai client; returns the real Gemini response."""
    from gemini_client import get_client, _convert_contents, _meter
    from google.genai import types
    if model.startswith("gemma") and system:
        # Gemma on the Gemini API takes no system instruction: put it in front.
        items = list(contents) if isinstance(contents, (list, tuple)) else [contents]
        contents, system = [system + "\n\n"] + items, None
    config = types.GenerateContentConfig(
        system_instruction=system or None,
        http_options=types.HttpOptions(timeout=int(timeout * 1000)),
    )
    try:
        resp = get_client().models.generate_content(
            model=model, contents=_convert_contents(contents), config=config)
    except Exception as e:
        _meter("record_error", model, e)
        raise _gemini_err(e)
    _meter("record", model, resp)
    try:
        if not (resp.text or "").strip():
            raise ProviderError("busy", "empty answer")
    except ValueError:
        raise ProviderError("refused", "Gemini blocked the answer")
    return resp


def _gemini_err(e: Exception) -> ProviderError:
    msg = str(e)
    low = msg.lower()
    if "429" in low or "resource_exhausted" in low or "quota" in low:
        m = re.search(r"retry in ([\d.]+)s", low)
        return ProviderError("quota", msg, float(m.group(1)) if m else None)
    if "api key not valid" in low or "permission_denied" in low or "401" in low:
        return ProviderError("auth", msg)
    if "404" in low and "model" in low:
        return ProviderError("model", msg)
    if "400" in low and "invalid_argument" in low:
        return ProviderError("input", msg)
    return ProviderError("busy", msg)


def _openai_err(e: Exception) -> ProviderError:
    import openai
    if isinstance(e, (openai.AuthenticationError, openai.PermissionDeniedError)):
        return ProviderError("auth", str(e))
    if isinstance(e, openai.NotFoundError):
        return ProviderError("model", str(e))
    if isinstance(e, openai.RateLimitError):
        return ProviderError("quota", str(e), _retry_after(getattr(e, "response", None)))
    if isinstance(e, openai.BadRequestError):
        msg = str(e).lower()
        if "model" in msg and any(w in msg for w in ("not found", "does not exist", "unknown",
                                                    "invalid model", "decommissioned")):
            return ProviderError("model", str(e))
        if any(w in msg for w in ("too large", "context length", "maximum context", "tokens per minute", "rate_limit")):
            return ProviderError("quota", str(e), 60)
        return ProviderError("input", str(e))
    if isinstance(e, openai.APIStatusError):
        if e.status_code == 402:
            return ProviderError("quota", "out of credits: " + str(e), 3600)
        if e.status_code == 413:
            return ProviderError("quota", "request too large: " + str(e), 60)
        return ProviderError("busy", str(e))
    if isinstance(e, (openai.APITimeoutError, openai.APIConnectionError)):
        return ProviderError("busy", f"{type(e).__name__}: {e}")
    return ProviderError("busy", f"{type(e).__name__}: {e}")


def _retry_after(response) -> float | None:
    try:
        v = response.headers.get("retry-after")
        return float(v) if v else None
    except Exception:
        return None


# ── Ranking ─────────────────────────────────────────────────────────────

def _latency(name: str, p: dict, tier: str) -> float:
    s = _stats_get().get(name, {})
    v = s.get(f"lat_{tier}")
    return float(v) if v is not None else float(p["lat"][0 if tier == "smart" else 1])


def _score(name: str, p: dict, tier: str, mode: str) -> float:
    q = p["quality"][0 if tier == "smart" else 1]
    lat = _latency(name, p, tier)
    if mode == "best":
        return q * 100 - lat
    if mode == "fastest":
        return -lat
    # auto: quality, minus a speed penalty that matters more for quick ("fast") calls
    return q - (0.6 if tier == "smart" else 1.5) * lat


def ranking(tier: str = "smart", need: set | frozenset = frozenset(), native: bool = False,
            cfg: dict | None = None) -> list[tuple[str, dict, str]]:
    """Ordered list of (provider, settings, model) to try for one call."""
    cfg = cfg or load_config()
    mode = cfg.get("mode", "auto") if cfg.get("mode") in MODES else "auto"
    paid = cfg.get("paid", "last_resort")
    force_local = os.environ.get("JARVIS_FORCE_LOCAL", "").strip() in ("1", "true", "yes")
    main, paid_tail, resting, local_tail = [], [], [], []
    for name in PRESETS:
        p = _pcfg(name, cfg)
        why = _usable(name, p)
        if why in ("off", "no key", "not set up", "bad key", "model not found", "not running"):
            continue
        tired = bool(why)         # rate limited / busy: only tried when nothing fresh is left
        if native and p["kind"] != "gemini":
            continue
        if "audio" in need and p["kind"] != "gemini":
            continue
        if "image" in need and p["kind"] not in ("gemini", "anthropic"):
            choices = [p.get("vision_model") or ""]           # pictures need the picture model
        else:
            # the model for this job first, the brain's other model if that one is gone
            choices = [p["fast"], p["smart"]] if tier == "fast" else [p["smart"], p["fast"]]
        if "image" in need and p["kind"] == "gemini":
            choices = [m for m in choices + list(_GEMINI_SPARES) if m not in _no_image]
        model = next((m for m in choices if m and _model_ok(name, p, m)), "")
        if not model:
            continue
        entry = (name, p, model)
        if not p["free"] and paid == "never":
            continue
        if p.get("local"):
            local_tail.append(entry)
        elif tired:
            resting.append(entry)
        elif not p["free"] and paid == "last_resort":
            paid_tail.append(entry)
        else:
            main.append(entry)
    key = lambda e: -_score(e[0], e[1], tier, mode)
    main.sort(key=key)
    paid_tail.sort(key=key)
    resting.sort(key=lambda e: _bench.get(e[0], {}).get("until", 0))   # soonest back first
    order = main + paid_tail + resting + local_tail
    pick = "ollama" if force_local else (cfg.get("single") if mode == "single" else None)
    if pick:
        first = [e for e in order if e[0] == pick]
        rest = [e for e in order if e[0] != pick]
        # chosen brain resting/missing: backups only if allowed
        order = first + (rest if (cfg.get("backup", True) or force_local) else [])
    return order


# ── The one entry point the rest of JARVIS uses ────────────────────────

def tier_for(model_name: str) -> str:
    words = set(re.split(r"[^a-z0-9]+", (model_name or "").lower()))   # "gemini" must not match "mini"
    return "fast" if words & {"lite", "8b", "mini", "nano", "haiku", "instant"} else "smart"


class _Answer:
    """Same .text interface as a Gemini response."""
    def __init__(self, text: str, provider: str, model: str):
        self.text = text
        self.provider = provider
        self.model = model


# Stable Gemini models tried when the configured ones are overloaded (503).
# Each has its OWN free quota on the same key (all answered 2026-12-03).
_GEMINI_SPARES = ("gemini-2.5-flash", "gemini-3.5-flash", "gemini-flash-latest",
                  "gemini-3.5-flash-lite", "gemini-flash-lite-latest", "gemini-2.5-flash-lite",
                  "gemma-4-26b-a4b-it", "gemma-4-31b-it")


def route(contents, system: str | None = None, tier: str = "smart",
          gemini_model: str | None = None):
    parts, native = _parts(contents)
    need = _needs(parts)
    cfg = load_config()
    order = ranking(tier, need, native, cfg)
    if not order:
        raise RuntimeError("No AI brain is available for this right now (check AI BRAINS on the dashboard).")
    last_err: Exception | None = None
    tried: set = set()
    i = -1
    while i + 1 < len(order):
        i += 1
        name, p, model = order[i]
        if (p["kind"] == "gemini" and gemini_model and tier_for(gemini_model) == tier
                and (name, gemini_model) not in tried and _model_ok(name, p, gemini_model)):
            model = gemini_model
        # Strict time limit only while another online brain can take over;
        # the last one gets all the time it needs (slow beats no answer).
        backup_left = any(not q.get("local") for _, q, _ in order[i + 1:])
        if p.get("local"):
            timeout = 120.0
        elif p["kind"] == "claude_code":
            timeout = 90.0 if backup_left else 180.0
        elif backup_left:
            timeout = 30.0 if tier == "smart" else 15.0
        else:
            timeout = 120.0
        t0 = time.time()
        try:
            if p["kind"] == "gemini":
                resp = _gemini_call(p, model, system, contents, timeout)
                text = resp.text
            elif p["kind"] == "anthropic":
                resp = None
                text = _anthropic_call(p, model, system, parts, timeout)
            elif p["kind"] == "claude_code":
                resp = None
                text = _claude_code_call(p, model, system, parts, timeout)
            else:
                resp = None
                text = _openai_call(p, model, system, parts, timeout)
        except ProviderError as e:
            secs = time.time() - t0
            with _lock:
                _bench_for(name, p, e, model)
            _record(name, tier, False, secs, f"{e.kind}: {model}: {e}")
            print(f"[Brain] {p['label']} ({model}) failed: {e.kind} {str(e)[:90]}")
            last_err = e
            tried.add((name, model))
            if e.kind == "model" and ("image" not in need or p["kind"] == "gemini"):
                # that model is gone: same brain, its other model, right away
                alt = next((m for m in (p["smart"], p["fast"])
                            if m and (name, m) not in tried and _model_ok(name, p, m)), "")
                if alt:
                    order.insert(i + 1, (name, p, alt))
            elif p["kind"] == "gemini" and (e.kind in ("busy", "quota")
                                             or (e.kind == "input" and "image" in need)):
                if e.kind == "input":
                    _no_image.add(model)        # e.g. a text-only preview model
                # Google limits and overloads are per MODEL: a "high demand" 503
                # on flash-lite says nothing about flash. Try its siblings now
                # (all of them read pictures) instead of failing the job.
                alt = next((m for m in (p["fast"], p["smart"], *_GEMINI_SPARES)
                            if m and (name, m) not in tried and _model_ok(name, p, m)), "")
                if alt:
                    order.insert(i + 1, (name, p, alt))
            if e.kind == "input" and len(order) == 1:
                break
            continue
        except Exception as e:                      # unknown failure: try the next brain
            _record(name, tier, False, time.time() - t0, f"error: {e}")
            print(f"[Brain] {p['label']} ({model}) error: {type(e).__name__} {str(e)[:90]}")
            last_err = e
            continue
        secs = time.time() - t0
        _record(name, tier, True, secs)
        with _lock:
            _bench.pop(name, None)            # it answered, so it is fresh again
            _last.update(provider=name, label=p["label"], model=model, tier=tier,
                         secs=round(secs, 2), at=time.time())
            if name == "ollama":
                _meter_local(gemini_model or model)
        return resp if resp is not None else _Answer(text, name, model)
    raise last_err or RuntimeError("every AI brain failed")


def _meter_local(model: str) -> None:
    try:
        import gemini_usage
        gemini_usage.USAGE.record_local(model)
    except Exception:
        pass


# ── Test button / model list ───────────────────────────────────────────

def list_models(name: str) -> list[str]:
    p = _pcfg(name)
    try:
        if p["kind"] == "openai":
            import openai
            c = openai.OpenAI(api_key=p["key"] or "none", base_url=p["base_url"], timeout=15, max_retries=0)
            items = list(c.models.list())
            ids = []
            for m in items:
                mid = getattr(m, "id", "")
                if p.get("free_only"):
                    pricing = getattr(m, "pricing", None) or (m.model_extra or {}).get("pricing") or {}
                    if not (mid.endswith(":free") or str((pricing or {}).get("prompt", "1")) in ("0", "0.0")):
                        continue
                ids.append(mid)
            return sorted(ids)
        if p["kind"] == "anthropic":
            import anthropic
            c = anthropic.Anthropic(api_key=p["key"], timeout=15, max_retries=0)
            return [m.id for m in c.models.list()]
        if p["kind"] == "claude_code":
            return ["haiku", "sonnet", "opus"]
        if p["kind"] == "gemini":
            from gemini_client import get_client
            return sorted(m.name.replace("models/", "") for m in get_client().models.list()
                          if "generateContent" in (getattr(m, "supported_actions", None) or ["generateContent"]))
    except Exception:
        return []
    return []


def test(name: str) -> dict:
    """Ask one brain a tiny question with both its models. Used by the dashboard."""
    if name not in PRESETS:
        return {"ok": False, "error": "unknown brain"}
    p = _pcfg(name)
    why = "" if p.get("keyless") or p["key"] else "no key"
    if p.get("custom") and not p.get("base_url"):
        why = "set its address first"
    if why:
        return {"ok": False, "error": why}
    _unbench(name)                           # a test is a fresh start for every model
    results = {}
    jobs = [("fast", p["fast"]), ("smart", p["smart"])]
    if p["kind"] == "openai" and p.get("vision_model"):
        jobs.append(("vision", p["vision_model"]))
    for tier, model in jobs:
        if not model:
            continue
        t0 = time.time()
        q = [("text", "Reply with just: OK")]
        if tier == "vision":
            q = [("image", "image/png", _TEST_PNG), ("text", "What colour is this picture? One word.")]
        try:
            if p["kind"] == "gemini":
                text = _gemini_call(p, model, None, "Reply with just: OK", 30).text
            elif p["kind"] == "anthropic":
                text = _anthropic_call(p, model, None, q, 60)
            elif p["kind"] == "claude_code":
                text = _claude_code_call(p, model, None, q, 90)
            else:
                text = _openai_call(p, model, None, q, 60)
            secs = time.time() - t0
            _record(name, "smart" if tier == "vision" else tier, True, secs)
            results[tier] = {"ok": True, "model": model, "secs": round(secs, 2), "reply": text[:40]}
        except ProviderError as e:
            _bench_for(name, p, e, model)
            _record(name, "smart" if tier == "vision" else tier, False, time.time() - t0, f"{e.kind}: {model}: {e}")
            results[tier] = {"ok": False, "model": model, "kind": e.kind, "error": _short(str(e))}
        except Exception as e:
            results[tier] = {"ok": False, "model": model, "kind": "error", "error": _short(str(e))}
    out = {"ok": bool(results) and all(r["ok"] for r in results.values()), "results": results}
    _stats_save(force=True)
    return out


# 8x8 solid red PNG for the picture-model test
_TEST_PNG = ("iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAIAAABLbSncAAAAEklEQVR4nGP4z8CAFWEXHbQSACj/"
             "P8Fu7N9hAAAAAElFTkSuQmCC")


def _short(msg: str) -> str:
    msg = re.sub(r"\s+", " ", msg)
    m = re.search(r"'message':\s*'([^']+)'", msg) or re.search(r'"message":\s*"([^"]+)"', msg)
    return (m.group(1) if m else msg)[:180]


# ── Dashboard / voice status ───────────────────────────────────────────

def snapshot() -> dict:
    cfg = load_config()
    stats = _stats_get()
    rows = []
    for name in PRESETS:
        p = _pcfg(name, cfg)
        s = stats.get(name, {})
        why = _usable(name, p)
        b = _bench.get(name)
        state = "ready" if not why else why
        if b and why == b["why"] and b["secs"] < 10 ** 8:      # timed rest: show minutes left
            state = f'{b["why"]} ({int(max(0, b["until"] - time.time()) // 60) + 1} min)'
        day = s.get("days", {}).get(_today(), {"ok": 0, "fail": 0})
        key = p["key"]
        rows.append({
            "name": name, "label": p["label"], "free": p["free"], "kind": p["kind"],
            "enabled": p["enabled"], "state": state, "ready": not why,
            "has_key": bool(key) or bool(p.get("keyless")), "keyless": bool(p.get("keyless")),
            "key_hint": ("…" + key[-4:]) if len(key) > 8 else "",
            "key_fixed": name == "gemini",
            "smart": p["smart"], "fast": p["fast"], "base_url": p.get("base_url", ""),
            "vision": p.get("vision_model", "") if p["kind"] == "openai" else None,
            "missing": missing_models(name),
            "custom": bool(p.get("custom")), "local": bool(p.get("local")),
            "quality_smart": p["quality"][0], "quality_fast": p["quality"][1],
            "lat_smart": s.get("lat_smart"), "lat_fast": s.get("lat_fast"),
            "today_ok": day["ok"], "today_fail": day["fail"],
            "last_error": s.get("last_error", ""), "signup": p.get("signup", ""),
            "note": p.get("note", ""),
        })
    order_smart = [e[0] for e in ranking("smart", cfg=cfg)]
    order_fast = [e[0] for e in ranking("fast", cfg=cfg)]
    return {
        "mode": cfg.get("mode", "auto"), "single": cfg.get("single", "gemini"),
        "backup": cfg.get("backup", True), "paid": cfg.get("paid", "last_resort"),
        "providers": rows, "order_smart": order_smart, "order_fast": order_fast,
        "last": dict(_last),
    }


def describe() -> str:
    """One spoken sentence about the current brain setup."""
    snap = snapshot()
    labels = {r["name"]: r["label"] for r in snap["providers"]}
    ready = [labels[n] for n in snap["order_smart"]]
    mode = {"auto": "automatic (best answer for the speed)", "best": "best answer first",
            "fastest": "fastest first", "single": f"only {labels.get(snap['single'], snap['single'])}"
            + (" with backups" if snap["backup"] else "")}[snap["mode"]]
    s = f"Brain mode is {mode}. "
    s += ("Ready, in order: " + ", ".join(ready[:6]) + ".") if ready else "No brain is ready, add a key in the dashboard."
    if snap["last"]:
        s += f" Last answer came from {snap['last']['label']} in {snap['last']['secs']} seconds."
    benched = [f"{r['label']} ({r['state']})" for r in snap["providers"]
               if r["enabled"] and r["has_key"] and not r["ready"]]
    if benched:
        s += " Resting: " + ", ".join(benched[:4]) + "."
    return s


def voice_command(parameters: dict | None = None, player=None, **_) -> str:
    """The ai_brains tool: status / mode / use <brain> / backup on|off."""
    p = parameters or {}
    action = str(p.get("action", "status")).lower().strip()
    value = str(p.get("value") or p.get("brain") or "").strip()
    try:
        if action in ("mode", "auto", "best", "fastest", "fast"):
            m = (value or action).lower()
            m = {"fast": "fastest", "quickest": "fastest", "smartest": "best", "automatic": "auto"}.get(m, m)
            if m not in ("auto", "best", "fastest"):
                return "Brain modes are auto, best or fastest."
            save_config({"mode": m})
            return describe()
        if action in ("use", "single", "switch", "only"):
            name = find_provider(value)
            if not name:
                return f"I don't know a brain called {value}. " + describe()
            pc = _pcfg(name)
            if not pc.get("keyless") and not pc["key"]:
                return f"{pc['label']} has no key yet. Add it in the dashboard under AI brains."
            save_config({"mode": "single", "single": name, "providers": {name: {"enabled": True}}})
            return describe()
        if action == "backup":
            on = value.lower() not in ("off", "no", "false", "0")
            save_config({"backup": on})
            return describe()
        if action in ("enable", "disable"):
            name = find_provider(value)
            if not name:
                return f"I don't know a brain called {value}."
            save_config({"providers": {name: {"enabled": action == "enable"}}})
            return describe()
        if action == "test":
            name = find_provider(value)
            if not name:
                return "Which brain should I test?"
            r = test(name)
            if r.get("error"):
                return f"{PRESETS[name]['label']}: {r['error']}."
            return f"{PRESETS[name]['label']}: " + "; ".join(
                f"{'quick' if t == 'fast' else 'big'} model {x['model']} "
                + (f"answered in {x['secs']} seconds" if x["ok"] else f"failed ({x['error'][:80]})")
                for t, x in r["results"].items()) + "."
        return describe()
    except Exception as e:
        return f"Couldn't change the brain settings: {e}"


def find_provider(words: str) -> str | None:
    w = (words or "").lower().replace(" ", "")
    aliases = {"claude": "anthropic", "claudeapi": "anthropic", "anthropic": "anthropic",
               "claudecode": "claude_code", "gemini": "gemini", "google": "gemini",
               "groq": "groq", "grok": "xai", "xai": "xai", "cerebras": "cerebras",
               "openrouter": "openrouter", "mistral": "mistral", "github": "github",
               "gpt": "openai", "chatgpt": "openai", "openai": "openai", "deepseek": "deepseek",
               "nvidia": "nvidia", "sambanova": "sambanova", "together": "together",
               "local": "ollama", "ollama": "ollama", "offline": "ollama", "llama": "ollama"}
    for k in sorted(aliases, key=len, reverse=True):
        if k in w:
            return aliases[k]
    return w if w in PRESETS else None


# ── Tool-calling turn (the free backup voice uses this) ─────────────────
# History is provider-neutral so a turn can start on one brain and finish on
# another when the first runs out mid-conversation:
#   {"role": "user", "text": str}
#   {"role": "assistant", "text": str, "calls": [{"id","name","args"}], "_g": gemini Content}
#   {"role": "tool", "id": str, "name": str, "result": str}

LOCAL_TOOLS = ("open_app", "web_search", "weather_report", "map_window", "computer_settings",
               "reminder", "youtube_video", "dashboard_control", "camera_control",
               "shutdown_jarvis", "save_memory", "browser_control", "ai_brains")


def _schema(s):
    if isinstance(s, dict):
        out = {}
        for k, v in s.items():
            if k == "type" and isinstance(v, str):
                out[k] = v.lower()
            elif k == "description" and isinstance(v, str):
                out[k] = v[:160]
            else:
                out[k] = _schema(v)
        return out
    if isinstance(s, list):
        return [_schema(x) for x in s]
    return s


def slim_tools(decls: list[dict], desc_len: int = 260) -> list[dict]:
    """Shorter descriptions: the free brains have small per-minute token limits."""
    out = []
    for d in decls:
        x = {"name": d["name"], "description": (d.get("description") or "")[:desc_len]}
        if d.get("parameters"):
            x["parameters"] = d["parameters"]
        out.append(x)
    return out


def _to_openai(history, system):
    msgs = [{"role": "system", "content": system}] if system else []
    for h in history:
        if h["role"] == "user":
            msgs.append({"role": "user", "content": h["text"]})
        elif h["role"] == "assistant":
            m = {"role": "assistant", "content": h.get("text") or ""}
            if h.get("calls"):
                m["tool_calls"] = [{"id": c["id"], "type": "function",
                                    "function": {"name": c["name"], "arguments": json.dumps(c["args"])}}
                                   for c in h["calls"]]
            msgs.append(m)
        elif h["role"] == "tool":
            msgs.append({"role": "tool", "tool_call_id": h["id"], "content": str(h["result"])[:3000]})
    return msgs


def _to_gemini(history):
    from google.genai import types
    out = []
    gem_call_ids = set()
    for h in history:
        if h["role"] == "user":
            out.append(types.Content(role="user", parts=[types.Part(text=h["text"])]))
        elif h["role"] == "assistant":
            if h.get("_g") is not None:            # Gemini's own turn: keep its signatures
                out.append(h["_g"])
                gem_call_ids.update(c["id"] for c in h.get("calls") or [])
            else:
                txt = h.get("text") or ""
                for c in h.get("calls") or []:
                    txt += f"\n[I used the tool {c['name']} with {json.dumps(c['args'])}]"
                out.append(types.Content(role="model", parts=[types.Part(text=txt.strip() or "...")]))
        elif h["role"] == "tool":
            if h["id"] in gem_call_ids:
                out.append(types.Content(role="user", parts=[types.Part(function_response=types.FunctionResponse(
                    name=h["name"], response={"result": str(h["result"])[:3000]}))]))
            else:
                out.append(types.Content(role="user", parts=[types.Part(
                    text=f"[Result of {h['name']}: {str(h['result'])[:3000]}]")]))
    return out


def agent_step(history: list[dict], system: str, decls: list[dict]) -> dict:
    """One thinking step over the whole free chain. Returns
    {"text", "calls", "provider", "model", "_g"}. Tools are used only by brains
    that support them; the rest answer in words. Raises the last error when
    every brain failed."""
    cfg = load_config()
    order = [e for e in ranking("smart", cfg=cfg) if e[1]["kind"] in ("openai", "gemini")]
    if not order:
        raise RuntimeError("No AI brain is available right now.")
    tried: set = set()
    last_err: Exception | None = None
    i = -1
    while i + 1 < len(order):
        i += 1
        name, p, model = order[i]
        tried.add((name, model))
        local = bool(p.get("local"))
        tools = [d for d in decls if d["name"] in LOCAL_TOOLS] if local else decls
        backup_left = any(not q.get("local") for _, q, _ in order[i + 1:])
        timeout = 120.0 if local else (25.0 if backup_left else 90.0)
        t0 = time.time()
        try:
            if p["kind"] == "gemini":
                res = _gemini_agent(p, model, system, history, tools, timeout)
            else:
                res = _openai_agent(p, model, system, history, tools, timeout)
        except ProviderError as e:
            with _lock:
                _bench_for(name, p, e, model)
            _record(name, "smart", False, time.time() - t0, f"{e.kind}: {model}: {e}")
            print(f"[Brain] {p['label']} ({model}) failed: {e.kind} {str(e)[:90]}")
            last_err = e
            if p["kind"] == "gemini" and e.kind in ("busy", "quota", "model", "input"):
                alt = next((m for m in (p["smart"], p["fast"], *_GEMINI_SPARES)
                            if m and not m.startswith("gemma") and (name, m) not in tried
                            and _model_ok(name, p, m)), "")
                if alt:
                    order.insert(i + 1, (name, p, alt))
            elif e.kind == "model":
                alt = next((m for m in (p["smart"], p["fast"]) if m and (name, m) not in tried), "")
                if alt:
                    order.insert(i + 1, (name, p, alt))
            continue
        except Exception as e:
            _record(name, "smart", False, time.time() - t0, f"error: {e}")
            print(f"[Brain] {p['label']} ({model}) error: {type(e).__name__} {str(e)[:90]}")
            last_err = e
            continue
        secs = time.time() - t0
        _record(name, "smart", True, secs)
        with _lock:
            _bench.pop(name, None)
            _last.update(provider=name, label=p["label"], model=model, tier="smart",
                         secs=round(secs, 2), at=time.time())
        res.update(provider=name, model=model, label=p["label"])
        return res
    raise last_err or RuntimeError("every AI brain failed")


def _openai_agent(p, model, system, history, decls, timeout) -> dict:
    import openai
    client = openai.OpenAI(api_key=p["key"] or "none", base_url=p["base_url"],
                           timeout=timeout, max_retries=0)
    tools = [{"type": "function", "function": {
        "name": d["name"], "description": d.get("description", ""),
        "parameters": _schema(d.get("parameters") or {"type": "OBJECT", "properties": {}})}}
        for d in decls]
    kw = {"model": model, "messages": _to_openai(history, system)}
    if tools:
        kw.update(tools=tools, tool_choice="auto")
    try:
        r = client.chat.completions.create(**kw)
    except Exception as e:
        raise _openai_err(e)
    msg = r.choices[0].message if r.choices else None
    if msg is None:
        raise ProviderError("busy", "empty answer")
    calls = []
    for tc in msg.tool_calls or []:
        try:
            args = json.loads(tc.function.arguments or "{}")
        except Exception:
            args = {}
        calls.append({"id": tc.id or f"call_{len(calls)}", "name": tc.function.name,
                      "args": args if isinstance(args, dict) else {}})
    text = (msg.content or "").strip()
    if not text and not calls:
        raise ProviderError("busy", "empty answer")
    return {"text": text, "calls": calls, "_g": None}


def _gemini_agent(p, model, system, history, decls, timeout) -> dict:
    from google.genai import types
    from gemini_client import get_client, _meter
    cfg = types.GenerateContentConfig(
        system_instruction=system or None,
        tools=[types.Tool(function_declarations=decls)] if decls else None,
        http_options=types.HttpOptions(timeout=int(timeout * 1000)),
    )
    try:
        resp = get_client().models.generate_content(model=model, contents=_to_gemini(history), config=cfg)
    except Exception as e:
        _meter("record_error", model, e)
        raise _gemini_err(e)
    _meter("record", model, resp)
    try:
        content = resp.candidates[0].content
    except Exception:
        raise ProviderError("refused", "Gemini gave no answer")
    calls, text = [], ""
    for part in (content.parts or []) if content else []:
        if getattr(part, "function_call", None):
            fc = part.function_call
            calls.append({"id": fc.id or f"g_{len(calls)}_{int(time.time() * 1000)}",
                          "name": fc.name, "args": dict(fc.args or {})})
        elif getattr(part, "text", None) and not getattr(part, "thought", False):
            text += part.text
    text = text.strip()
    if not text and not calls:
        raise ProviderError("busy", "empty answer")
    return {"text": text, "calls": calls, "_g": content}