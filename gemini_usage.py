"""
Gemini usage meter (feeds the dashboard's GEMINI FREE TIER panel).

Google does not let an API key ask "how much quota is left", so JARVIS keeps
its own books. Every Gemini call is counted here per model per day, with the
token counts Google sends back in usage_metadata:
  * text / vision tools: gemini_client.GenModel and tracked_generate()
  * the live voice session: main.py (tokens per turn, turns, sessions)

The day is the PACIFIC day, because Google resets requests-per-day quotas at
midnight Pacific time.

Limits, best source first:
  1. Google itself. A refused call (429 RESOURCE_EXHAUSTED) names the exact
     quota and its value; JARVIS stores it and uses it from then on.
  2. config/gemini_limits.json, filled in from aistudio.google.com/rate-limit.
     A file edited AFTER Google's last refusal wins (limits do change).
Anything else shows as "?" on the dashboard.

Nothing in here may ever break a Gemini call: every public method swallows
its own errors.
"""

import json
import os
import re
import sys
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path


def _base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent


BASE_DIR    = _base_dir()
USAGE_PATH  = BASE_DIR / "memory" / "gemini_usage.json"
LIMITS_PATH = BASE_DIR / "config" / "gemini_limits.json"

AI_STUDIO_USAGE  = "https://aistudio.google.com/usage"
AI_STUDIO_LIMITS = "https://aistudio.google.com/rate-limit"

HISTORY_DAYS = 30
DEFAULT_LIVE = "gemini-3.1-flash-live-preview"
# Always shown on the panel, even before their first call today.
CORE_MODELS  = ("gemini-3-flash-preview", "gemini-3.1-flash-lite")

_LABELS = {
    "gemini-3.1-flash-live-preview":        "3.1 Flash Live",
    "gemini-2.5-flash-native-audio-latest": "2.5 Native Audio",
    "gemini-3-flash-preview":               "3 Flash",
    "gemini-3.1-flash-lite":                "3.1 Flash-Lite",
    "gemini-3.1-flash-lite-preview":        "3.1 Flash-Lite",
    "gemini-2.5-flash":                     "2.5 Flash",
    "gemini-2.5-flash-lite":                "2.5 Flash-Lite",
}

_ZERO = {"requests": 0, "in": 0, "out": 0, "tokens": 0,
         "blocked": 0, "local": 0, "sessions": 0, "last": 0}

try:
    from zoneinfo import ZoneInfo
    _PACIFIC = ZoneInfo("America/Los_Angeles")
except Exception:            # no tz database: assume standard time
    _PACIFIC = None


# ── time helpers ──────────────────────────────────────────────────────

def _pacific(ts: float | None = None) -> datetime:
    ts = time.time() if ts is None else ts
    if _PACIFIC is not None:
        return datetime.fromtimestamp(ts, _PACIFIC)
    return datetime.fromtimestamp(ts, timezone(timedelta(hours=-8)))


def pacific_day(ts: float | None = None) -> str:
    return _pacific(ts).date().isoformat()


def next_reset(ts: float | None = None) -> float:
    """Epoch seconds of the next midnight Pacific (the daily quota reset)."""
    p = _pacific(ts)
    d = p.date() + timedelta(days=1)
    return datetime(d.year, d.month, d.day, tzinfo=p.tzinfo).timestamp()


# ── model helpers ─────────────────────────────────────────────────────

def norm_model(model) -> str:
    m = str(model or "").strip()
    if m.startswith("models/"):
        m = m[len("models/"):]
    return m or "unknown"


def is_live(model) -> bool:
    m = norm_model(model)
    return "live" in m or "native-audio" in m


def label(model) -> str:
    m = norm_model(model)
    return _LABELS.get(m) or m.replace("gemini-", "", 1)


def _tokens(um):
    """(input, output, total) from either SDK usage type, or None."""
    if um is None:
        return None

    def g(*names):
        for n in names:
            v = um.get(n) if isinstance(um, dict) else getattr(um, n, None)
            if v:
                try:
                    return int(v)
                except (TypeError, ValueError):
                    pass
        return 0

    tin   = g("prompt_token_count") + g("tool_use_prompt_token_count")
    tout  = g("candidates_token_count", "response_token_count") + g("thoughts_token_count")
    total = g("total_token_count") or (tin + tout)
    if not (tin or tout or total):
        return None
    return tin, tout, total


# ── 429 parsing ───────────────────────────────────────────────────────

def _kind(quota_id: str, metric: str = "") -> str | None:
    """Map Google's quota id/metric to rpm / rpd / tpm / tpd / sessions."""
    s = re.sub(r"[^a-z]", "", f"{quota_id} {metric}".lower())
    if "token" in s:
        return "tpd" if "perday" in s else "tpm"
    if "concurrent" in s or "session" in s:
        return "sessions"
    if "perday" in s:
        return "rpd"
    if "perminute" in s:
        return "rpm"
    return None


def _violations(exc) -> list[dict]:
    """Every QuotaFailure violation in a google-genai error, best effort."""
    found: list[dict] = []

    def walk(o):
        if isinstance(o, dict):
            if "quotaId" in o or "quotaMetric" in o:
                dims = o.get("quotaDimensions") or {}
                try:
                    val = int(str(o.get("quotaValue", "0")).strip() or 0)
                except ValueError:
                    val = 0
                found.append({
                    "id": str(o.get("quotaId", "")),
                    "metric": str(o.get("quotaMetric", "")),
                    "model": str(dims.get("model", "")) if isinstance(dims, dict) else "",
                    "value": val,
                })
            for v in o.values():
                walk(v)
        elif isinstance(o, (list, tuple)):
            for v in o:
                walk(v)

    for attr in ("details", "response_json"):
        d = getattr(exc, attr, None)
        if isinstance(d, (dict, list)):
            walk(d)
    if found:
        return found

    # Fall back to the error text (the SDK embeds the JSON as a dict repr).
    text = str(exc)
    for m in re.finditer(r"quotaId['\"]?\s*:\s*['\"]([^'\"]+)['\"]", text):
        ahead = text[m.end(): m.end() + 400]
        back  = text[max(0, m.start() - 250): m.start()]
        val   = re.search(r"quotaValue['\"]?\s*:\s*['\"]?(\d+)", ahead)
        mod   = re.search(r"['\"]model['\"]\s*:\s*['\"]([^'\"]+)['\"]", ahead)
        met   = re.findall(r"quotaMetric['\"]?\s*:\s*['\"]([^'\"]+)['\"]", back)
        found.append({
            "id": m.group(1),
            "metric": met[-1] if met else "",
            "model": mod.group(1) if mod else "",
            "value": int(val.group(1)) if val else 0,
        })
    return found


def _retry_seconds(text: str) -> float | None:
    m = (re.search(r"retryDelay['\"]?\s*:\s*['\"]?(\d+(?:\.\d+)?)s", text)
         or re.search(r"retry in (\d+(?:\.\d+)?)\s*s", text, re.I))
    return float(m.group(1)) if m else None


def _is_quota_error(text: str) -> bool:
    low = text.lower()
    return "429" in low or "resource_exhausted" in low or "quota" in low


def _flatten(exc):
    """Leaf exceptions of an ExceptionGroup (the live session's TaskGroup
    wraps the real error), or the exception itself."""
    subs = getattr(exc, "exceptions", None)
    if subs:
        for s in subs:
            yield from _flatten(s)
    else:
        yield exc


# ── the meter ─────────────────────────────────────────────────────────

class UsageMeter:
    SAVE_EVERY    = 2.0   # seconds between disk writes while busy
    PUBLISH_EVERY = 1.0   # seconds between dashboard pushes while busy

    def __init__(self, usage_path=USAGE_PATH, limits_path=LIMITS_PATH,
                 publish: bool = True):
        self.usage_path  = Path(usage_path)
        self.limits_path = Path(limits_path)
        self.publish_enabled = publish
        self.live_model = DEFAULT_LIVE
        self._lock = threading.RLock()
        self._save_lock = threading.Lock()
        self._minute: deque = deque()   # (ts, model, requests, input_tokens)
        self._timers: dict[str, threading.Timer] = {}
        self._last_save = 0.0
        self._last_publish = 0.0
        self._limits: dict = {}
        self._limits_mtime: float | None = None
        self._data = self._load()

    # ── persistence ──
    @staticmethod
    def _fresh() -> dict:
        day = pacific_day()
        return {"version": 1, "since": day,
                "today": {"day": day, "models": {}},
                "history": [], "learned": {}, "last_block": None}

    def _load(self) -> dict:
        data = self._fresh()
        try:
            saved = json.loads(self.usage_path.read_text(encoding="utf-8"))
            if isinstance(saved, dict) and isinstance(saved.get("today"), dict):
                data.update(saved)
        except Exception:
            pass
        return data

    def _save(self):
        try:
            with self._save_lock:
                with self._lock:
                    self._last_save = time.time()
                    payload = json.dumps(self._data, indent=1)
                self.usage_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.usage_path.with_suffix(".tmp")
                tmp.write_text(payload, encoding="utf-8")
                os.replace(tmp, self.usage_path)
        except Exception:
            pass

    def flush(self):
        self._save()

    # ── bookkeeping ──
    def _rollover(self, now: float | None = None):
        day = pacific_day(now)
        today = self._data["today"]
        if today.get("day") == day:
            return
        models = today.get("models") or {}
        if models:
            entry = {
                "day": today.get("day"),
                "requests": sum(e.get("requests", 0) for e in models.values()),
                "tokens":   sum(e.get("tokens", 0) for e in models.values()),
                "in":       sum(e.get("in", 0) for e in models.values()),
                "out":      sum(e.get("out", 0) for e in models.values()),
                "models": {m: {"requests": e.get("requests", 0),
                               "tokens": e.get("tokens", 0)}
                           for m, e in models.items()},
            }
            hist = [h for h in self._data.get("history", [])
                    if h.get("day") != entry["day"]]
            hist.append(entry)
            self._data["history"] = hist[-HISTORY_DAYS:]
        self._data["today"] = {"day": day, "models": {}}

    def _entry(self, model: str) -> dict:
        models = self._data["today"]["models"]
        e = models.get(model)
        if e is None:
            e = models[model] = dict(_ZERO)
        else:
            for k, v in _ZERO.items():
                e.setdefault(k, v)
        return e

    def _changed(self, force: bool = False):
        now = time.time()
        if force or now - self._last_save >= self.SAVE_EVERY:
            self._save()
        else:
            self._later("save", self.SAVE_EVERY, self._save)
        if force or now - self._last_publish >= self.PUBLISH_EVERY:
            self.publish()
        else:
            self._later("publish", self.PUBLISH_EVERY, self.publish)

    def _later(self, key: str, delay: float, fn):
        with self._lock:
            t = self._timers.get(key)
            if t is not None and t.is_alive():
                return
            t = threading.Timer(delay, fn)
            t.daemon = True
            self._timers[key] = t
        t.start()

    def publish(self):
        """Push a fresh snapshot to the dashboard (no-op without one)."""
        self._last_publish = time.time()
        if not self.publish_enabled:
            return
        try:
            from dashboard.bridge import bus
            bus.publish("usage", self.snapshot())
        except Exception:
            pass

    # ── public recording API ──
    def record(self, model, response=None, usage=None, count: bool = True):
        """One finished call. count=False adds tokens without a request
        (the live session reports tokens and turns separately)."""
        try:
            um = usage if usage is not None else getattr(response, "usage_metadata", None)
            tk = _tokens(um)
            if not count and not tk:
                return
            m, now = norm_model(model), time.time()
            with self._lock:
                self._rollover(now)
                e = self._entry(m)
                if count:
                    e["requests"] += 1
                if tk:
                    e["in"] += tk[0]
                    e["out"] += tk[1]
                    e["tokens"] += tk[2]
                e["last"] = now
                self._minute.append((now, m, 1 if count else 0, tk[0] if tk else 0))
            self._changed()
        except Exception:
            pass

    def record_local(self, model):
        """Gemini was skipped or refused and the local model answered."""
        try:
            with self._lock:
                self._rollover()
                self._entry(norm_model(model))["local"] += 1
            self._changed()
        except Exception:
            pass

    def live_session(self, model):
        """A live voice session connected."""
        try:
            m = norm_model(model)
            with self._lock:
                self.live_model = m
                self._rollover()
                e = self._entry(m)
                e["sessions"] += 1
                e["last"] = time.time()
            self._changed()
        except Exception:
            pass

    def record_error(self, model, exc) -> bool:
        """Count a quota refusal and learn the limit Google names.
        Returns True if it was a quota error."""
        try:
            for leaf in _flatten(exc):
                if _is_quota_error(str(leaf)):
                    exc = leaf
                    break
            else:
                return False
            text = str(exc)
            m, now = norm_model(model), time.time()
            viols = _violations(exc)
            with self._lock:
                self._rollover(now)
                e = self._entry(m)
                e["blocked"] += 1
                e["last"] = now
                block = {"model": m, "at": now, "retry_s": _retry_seconds(text),
                         "kind": None, "value": None}
                for v in viols:
                    kind = _kind(v["id"], v["metric"])
                    if not kind or not v["value"]:
                        continue
                    vm = norm_model(v["model"] or m)
                    self._data["learned"].setdefault(vm, {})[kind] = {
                        "value": v["value"], "at": now,
                        "quota": v["id"] or v["metric"],
                    }
                    if block["kind"] is None:
                        block.update(kind=kind, value=v["value"], model=vm)
                self._data["last_block"] = block
            self._changed(force=True)
            return True
        except Exception:
            return False

    # ── limits ──
    def _config_limits(self) -> dict:
        try:
            mt = self.limits_path.stat().st_mtime
        except OSError:
            self._limits, self._limits_mtime = {}, None
            return self._limits
        if mt != self._limits_mtime:
            try:
                raw = json.loads(self.limits_path.read_text(encoding="utf-8"))
                models = raw.get("models", raw) if isinstance(raw, dict) else {}
                clean = {}
                for name, lim in models.items():
                    if str(name).startswith("_") or not isinstance(lim, dict):
                        continue
                    clean[norm_model(name)] = {
                        k: int(v) for k, v in lim.items()
                        if k in ("rpm", "tpm", "rpd")
                        and isinstance(v, (int, float)) and v > 0
                    }
                self._limits = clean
            except Exception:
                pass   # half-saved file: keep the last good copy
            self._limits_mtime = mt
        return self._limits

    def limits_for(self, model) -> dict:
        m = norm_model(model)
        cfg = self._config_limits().get(m, {})
        cfg_at = self._limits_mtime or 0
        learned = self._data.get("learned", {}).get(m, {})
        out = {}
        for k in ("rpm", "tpm", "rpd"):
            lv, cv = learned.get(k), cfg.get(k)
            if lv and lv.get("value") and (not cv or lv.get("at", 0) >= cfg_at):
                out[k] = {"value": int(lv["value"]), "source": "google"}
            elif cv:
                out[k] = {"value": int(cv), "source": "config"}
        return out

    # ── snapshot for the dashboard ──
    def snapshot(self) -> dict:
        try:
            with self._lock:
                now = time.time()
                self._rollover(now)
                while self._minute and now - self._minute[0][0] > 60:
                    self._minute.popleft()
                minute: dict[str, list[int]] = {}
                for _, m, r, t in self._minute:
                    a = minute.setdefault(m, [0, 0])
                    a[0] += r
                    a[1] += t

                today = self._data["today"]["models"]
                names = list(today.keys())
                for core in (self.live_model, *CORE_MODELS):
                    if core not in names:
                        names.append(core)

                rows = []
                for m in names:
                    e = dict(_ZERO)
                    e.update(today.get(m) or {})
                    mr, mt = minute.get(m, [0, 0])
                    rows.append({
                        "model": m, "label": label(m), "live": is_live(m),
                        "requests": e["requests"], "in": e["in"], "out": e["out"],
                        "tokens": e["tokens"], "blocked": e["blocked"],
                        "local": e["local"], "sessions": e["sessions"],
                        "last": e["last"],
                        "minute_requests": mr, "minute_tokens": mt,
                        "limits": self.limits_for(m),
                    })
                rows.sort(key=lambda r: (not r["live"], -r["requests"], r["label"]))

                totals = {k: sum(r[k] for r in rows)
                          for k in ("requests", "tokens", "in", "out", "blocked", "local")}

                hist = {h.get("day"): h for h in self._data.get("history", [])}
                day = self._data["today"]["day"]
                hist[day] = totals
                d0 = _pacific(now).date()
                week = []
                for i in range(6, -1, -1):
                    d = (d0 - timedelta(days=i)).isoformat()
                    h = hist.get(d) or {}
                    week.append({"day": d, "requests": h.get("requests", 0),
                                 "tokens": h.get("tokens", 0)})

                return {
                    "day": day,
                    "since": self._data.get("since", day),
                    "reset_at": next_reset(now),
                    "now": now,
                    "models": rows,
                    "totals": totals,
                    "week": week,
                    "last_block": self._data.get("last_block"),
                    "links": {"usage": AI_STUDIO_USAGE, "limits": AI_STUDIO_LIMITS},
                }
        except Exception as e:
            return {"error": str(e)[:200], "models": [], "totals": {}, "week": [],
                    "reset_at": next_reset(), "now": time.time(),
                    "links": {"usage": AI_STUDIO_USAGE, "limits": AI_STUDIO_LIMITS}}


USAGE = UsageMeter()


def tracked_generate(client, **kwargs):
    """client.models.generate_content(**kwargs), counted on the meter.
    For the few call sites that use a raw google-genai client."""
    model = kwargs.get("model")
    try:
        response = client.models.generate_content(**kwargs)
    except Exception as e:
        USAGE.record_error(model, e)
        raise
    USAGE.record(model, response)
    return response


def snapshot() -> dict:
    return USAGE.snapshot()
