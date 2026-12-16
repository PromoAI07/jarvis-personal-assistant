#web_search.py
import json
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from itertools import zip_longest
from pathlib import Path
from urllib.parse import quote_plus

import requests

def _get_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


BASE_DIR        = _get_base_dir()
API_CONFIG_PATH = BASE_DIR / "config" / "api_keys.json"


def _get_api_key() -> str:
    with open(API_CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)["gemini_api_key"]


# Google search through Gemini has its own small free quota PER MODEL. Try the
# models in turn and let one that is out of quota rest for an hour, so a used-up
# model costs no time on the next searches.
_SEARCH_MODELS = ("gemini-2.5-flash-lite", "gemini-2.5-flash")
_resting: dict[str, float] = {}


def _gemini_search(query: str) -> str:
    models = [m for m in _SEARCH_MODELS if _resting.get(m, 0) < time.time()]
    if not models:
        raise RuntimeError("Gemini search quota is used up for now")

    from google import genai
    from gemini_usage import tracked_generate

    client = genai.Client(api_key=_get_api_key(), http_options={"timeout": 20000})
    last = None
    for model in models:
        try:
            response = tracked_generate(
                client,
                model=model,
                contents=query,
                config={"tools": [{"google_search": {}}]},
            )
            parts = response.candidates[0].content.parts or []
            text = "".join(p.text for p in parts if getattr(p, "text", None)).strip()
            if text:
                return text
            last = ValueError("Gemini returned an empty response.")
        except Exception as e:
            last = e
            if "429" in str(e) or "RESOURCE_EXHAUSTED" in str(e):
                _resting[model] = time.time() + 3600
                print(f"[WebSearch] {model}: free search quota used up, resting it for 1 hour")
            else:
                print(f"[WebSearch] {model}: {str(e)[:100]}")
    raise last


# ── News: public RSS feeds. No key, no quota, always today's headlines ──

_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                     "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
       "Accept-Language": "en-US,en;q=0.9"}
_GNEWS = "https://news.google.com/rss"
_GLANG = "hl=en-US&gl=US&ceid=US:en"
_BBC   = "https://feeds.bbci.co.uk/news"
_SECTIONS = {                       # word -> (Google News section, BBC feed)
    "technology": ("TECHNOLOGY", "technology"), "tech": ("TECHNOLOGY", "technology"),
    "business": ("BUSINESS", "business"), "finance": ("BUSINESS", "business"),
    "economy": ("BUSINESS", "business"), "science": ("SCIENCE", "science_and_environment"),
    "health": ("HEALTH", "health"), "entertainment": ("ENTERTAINMENT", "entertainment_and_arts"),
    "sports": ("SPORTS", ""), "sport": ("SPORTS", ""),
}
_OUTLETS = {"reuters": "reuters.com", "bbc": "bbc.com", "cnn": "cnn.com", "ap": "apnews.com",
            "guardian": "theguardian.com", "bloomberg": "bloomberg.com", "jazeera": "aljazeera.com"}
_FILLER = set("""a about all and any are around at biggest breaking current currently daily day
    for from general give global going happening headline headlines in international is latest major
    me morning most new news now of on recent right stories story tell the this today todays tonight
    top update updates us week what whats with world worldwide yesterday al read important""".split())


def _is_news(query: str) -> bool:
    q = query.lower()
    return bool(re.search(r"\b(news|headlines?)\b", q)) and "hacker news" not in q


def _feed(url: str, source: str = "") -> list[dict]:
    r = requests.get(url, headers=_UA, timeout=8)
    r.raise_for_status()
    out = []
    for it in ET.fromstring(r.content).iter("item"):
        title = (it.findtext("title") or "").strip()
        src = source or (it.findtext("source") or "").strip()
        if not source and src and title.endswith(" - " + src):
            title = title[: -len(src) - 3]
        try:
            when = parsedate_to_datetime(it.findtext("pubDate") or "")
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
        except Exception:
            when = None
        if title:
            # Google's description only repeats the title; BBC's is a real summary
            summary = re.sub(r"<[^>]+>", "", it.findtext("description") or "").strip() if source else ""
            out.append({"title": title, "source": src, "when": when, "summary": summary})
    return out


def _news(query: str, limit: int = 10) -> str:
    """Headlines for a news question, or "" when every feed is down."""
    words = [w.removesuffix("'s") for w in re.findall(r"[\w'-]+", query.lower())]
    outlet = next((_OUTLETS[w] for w in words if w in _OUTLETS), "")
    topic = [w for w in words if w not in _FILLER and w not in _OUTLETS]
    max_days = 3
    if outlet and not topic:
        urls, about = [(f"{_GNEWS}/search?q={quote_plus(f'site:{outlet} when:2d')}&{_GLANG}", "")], outlet
    elif len(topic) == 1 and topic[0] in _SECTIONS:
        section, bbc = _SECTIONS[topic[0]]
        about = topic[0]
        urls = [(f"{_GNEWS}/headlines/section/topic/{section}?{_GLANG}", "")]
        if bbc:
            urls.insert(0, (f"{_BBC}/{bbc}/rss.xml", "BBC News"))
    elif topic:
        about, max_days = " ".join(topic), 7
        find = about + (f" site:{outlet}" if outlet else "")
        urls = [(f"{_GNEWS}/search?q={quote_plus(f'{find} when:{d}d')}&{_GLANG}", "") for d in (2, 7)]
    else:
        about = "the world"
        urls = [(f"{_BBC}/world/rss.xml", "BBC News"),
                (f"{_GNEWS}/headlines/section/topic/WORLD?{_GLANG}", ""),
                ("https://www.aljazeera.com/xml/rss/all.xml", "Al Jazeera")]

    now, feeds = datetime.now(timezone.utc), []
    for url, source in urls:
        if topic and feeds and len(feeds[0]) >= 5:
            break                       # enough fresh stories already
        try:
            feeds.append([i for i in _feed(url, source)
                          if i["when"] is None or now - i["when"] < timedelta(days=max_days)])
        except Exception as e:
            print(f"[WebSearch] news feed down ({url.split('/')[2]}): {str(e)[:80]}")

    # Take turns between the outlets, skipping a story that is already in
    picked, seen = [], []
    for row in zip_longest(*feeds):
        for i in row:
            if not i or len(picked) >= limit:
                continue
            key = {w for w in re.findall(r"\w+", i["title"].lower()) if len(w) > 3}
            if any(len(key & s) >= max(3, 0.6 * min(len(key), len(s))) for s in seen):
                continue
            seen.append(key)
            picked.append(i)
    if not picked:
        return ""
    lines = [f"Latest news about {about} ({datetime.now():%A %d %B %Y}). "
             "Sum up the main stories in a few spoken sentences:"]
    for n, i in enumerate(picked, 1):
        age = ""
        if i["when"]:
            h = max(0, int((now - i["when"]).total_seconds() // 3600))
            age = ", just now" if h < 1 else f", {h}h ago" if h < 48 else f", {h // 24} days ago"
        lines.append(f"{n}. {i['title']} ({i['source'] or 'news'}{age})")
        if i["summary"]:
            lines.append(f"   {i['summary'][:220]}")
    return "\n".join(lines)


# ── Normal search: Exa (free, no key), then Gemini, then Wikipedia ─────
# The old DuckDuckGo package is gone on purpose: its last version silently
# sends everything to Bing, which answers it with random unrelated pages.

def _exa_search(query: str, results: int = 5, retry: bool = True) -> str:
    r = requests.post(
        "https://mcp.exa.ai/mcp", timeout=12,
        headers={"Accept": "application/json, text/event-stream"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "web_search_exa", "arguments": {"query": query, "numResults": results}}})
    r.raise_for_status()
    body = r.content.decode("utf-8", errors="replace")
    m = re.search(r"^data: (.*)$", body, re.M)
    data = json.loads(m.group(1) if m else body)
    res = data.get("result") or {}
    text = "\n".join(c.get("text", "") for c in res.get("content") or [])
    if retry and (res.get("_meta") or {}).get("ai.exa/rateLimited"):
        time.sleep(2)               # the free tier only refuses quick bursts
        return _exa_search(query, results, retry=False)
    if data.get("error") or res.get("isError") or "Title:" not in text:
        raise RuntimeError(str(data.get("error") or text or "no results")[:150])

    lines = [f"Search results for: {query}"]
    for n, block in enumerate(re.split(r"\n(?=Title: )", text), 1):
        def field(name):
            f = re.search(rf"^{name}: (.*)$", block, re.M)
            return f.group(1).strip() if f and f.group(1).strip() != "N/A" else ""
        body = re.sub(r"\s+", " ", re.sub(r"[#*|]+", " ", block.split("Highlights:", 1)[-1])).strip(" -")
        date = field("Published")[:10]
        lines.append(f"{n}. {field('Title')}" + (f" ({date})" if date else ""))
        lines.append(f"   {body[:600]}")
        lines.append(f"   {field('URL')}")
    return "\n".join(lines)


def _wikipedia_search(query: str) -> str:
    r = requests.get(
        "https://en.wikipedia.org/w/api.php", timeout=10,
        headers={"User-Agent": "jarvis-desktop-assistant/1.0"},
        params={"action": "query", "format": "json", "generator": "search", "gsrsearch": query,
                "gsrlimit": 2, "prop": "extracts", "exintro": 1, "explaintext": 1, "exchars": 1200})
    r.raise_for_status()
    pages = sorted(((r.json().get("query") or {}).get("pages") or {}).values(),
                   key=lambda x: x.get("index", 9))
    if not pages:
        raise RuntimeError("nothing found on Wikipedia")
    return "\n".join([f"From Wikipedia, about: {query}"]
                     + [f"{n}. {x['title']}: {x.get('extract', '').strip()}" for n, x in enumerate(pages, 1)])


def _find(query: str) -> str:
    """The first free source that answers."""
    last = None
    for name, source in (("Exa", _exa_search), ("Gemini", _gemini_search), ("Wikipedia", _wikipedia_search)):
        try:
            result = source(query)
            print(f"[WebSearch] ✅ {name} OK.")
            return result
        except Exception as e:
            last = e
            print(f"[WebSearch] ⚠️ {name} unavailable ({str(e)[:90]}), trying the next source...")
    raise last


def _compare(items: list[str], aspect: str) -> str:
    return _find(f"{' vs '.join(items)} comparison {aspect}: specific facts and numbers")


def web_search(
    parameters:     dict,
    response=None,
    player=None,
    session_memory=None,
) -> str:
    params = parameters or {}
    query  = params.get("query", "").strip()
    mode   = params.get("mode",  "search").lower().strip()
    items  = params.get("items", [])
    aspect = params.get("aspect", "general").strip() or "general"

    if not query and not items:
        return "Please provide a search query, sir."

    if items and mode != "compare":
        mode = "compare"

    if player:
        player.write_log(f"[Search] {query or ', '.join(items)}")

    print(f"[WebSearch] 🔍 Query: {query!r}  Mode: {mode}")

    try:
        if mode == "compare" and items:
            print(f"[WebSearch] 📊 Comparing: {items}")
            result = _compare(items, aspect)
            print("[WebSearch] ✅ Compare done.")
            return result

        if mode == "news" or _is_news(query):
            result = _news(query)
            if result:
                print(f"[WebSearch] ✅ News feeds OK ({result.count(chr(10))} lines).")
                return result
            print("[WebSearch] ⚠️ No news from the feeds, trying a normal search...")

        return _find(query)

    except Exception as e:
        print(f"[WebSearch] ❌ All backends failed: {e}")
        return f"Search failed, sir: {e}"