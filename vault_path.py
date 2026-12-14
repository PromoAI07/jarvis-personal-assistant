"""Where JARVIS keeps notes: your Obsidian vault if you set one, else ./vault."""
import json
from pathlib import Path

_BASE = Path(__file__).resolve().parent


def vault_dir() -> Path:
    try:
        cfg = json.loads((_BASE / "config" / "api_keys.json").read_text(encoding="utf-8"))
        v = str(cfg.get("obsidian_vault_path") or "")
        if v and not v.startswith("C:\\Path") and Path(v).exists():
            return Path(v)
    except Exception:
        pass
    d = _BASE / "vault"
    (d / "JARVIS").mkdir(parents=True, exist_ok=True)
    return d
