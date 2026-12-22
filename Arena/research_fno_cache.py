"""Daily local cache for the Backtest/Continuation F&O symbol sheet."""
import json
import threading
import time
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent / "data" / "research"
CACHE_FILE = DATA_DIR / "fno_symbols_daily.json"
_LOCK = threading.Lock()
_TTL_SECONDS = 24 * 60 * 60


def get_symbols(book, tab, loader):
    """Return normalized symbols; refresh from Sheets at most once per 24h per book/tab."""
    key = "%s::%s" % (str(book or "").strip(), str(tab or "").strip())
    now = time.time()
    with _LOCK:
        try:
            doc = json.loads(CACHE_FILE.read_text(encoding="utf-8")) if CACHE_FILE.exists() else {}
        except Exception:
            doc = {}
        entry = doc.get(key) if isinstance(doc, dict) else None
        if isinstance(entry, dict) and now - float(entry.get("fetched_at", 0)) < _TTL_SECONDS:
            return set(str(s).strip().upper() for s in entry.get("symbols", []) if str(s).strip())
        # Preserve a usable stale cache if Sheets is temporarily unreachable.
        stale = entry.get("symbols", []) if isinstance(entry, dict) else []
        try:
            symbols = loader(book, tab) or []
            symbols = sorted(set(str(s).strip().upper() for s in symbols if str(s).strip()))
            if not symbols and stale:
                return set(stale)
        except Exception:
            if stale:
                return set(stale)
            raise
        doc = doc if isinstance(doc, dict) else {}
        doc[key] = {"fetched_at": now, "symbols": symbols}
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = CACHE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(CACHE_FILE)
        return set(symbols)