"""
yfinance wrapper — OHLC cached, LTP always fresh.
Handles MultiIndex columns from yfinance robustly.
"""
import time
import threading
import math
import yfinance as yf
import pandas as pd


# Arena shares this lock with both Paper/Live engines. Each Yahoo request is
# serialized, not the entire scan or retry loop.
YAHOO_LOCK = threading.Lock()
def _yf_download(*args, **kwargs):
    with YAHOO_LOCK:
        return yf.download(*args, **kwargs)


_BATCH_CACHE = {}
_CACHE_TTL   = 300
_MIN_BARS    = 20

_FIELD_NAMES = {"Open", "High", "Low", "Close", "Volume", "Adj Close"}


def _ck(symbols, interval, period):
    return (tuple(sorted(symbols)), interval, period)


def _get(symbols, interval, period):
    hit = _BATCH_CACHE.get(_ck(symbols, interval, period))
    if not hit:
        return None
    ts, data = hit
    if time.time() - ts > _CACHE_TTL:
        del _BATCH_CACHE[_ck(symbols, interval, period)]
        return None
    if any(len(data.get(s, [])) < _MIN_BARS for s in symbols):
        print(f"⚠️ Cached batch has short/missing data — ignoring & re-downloading")
        del _BATCH_CACHE[_ck(symbols, interval, period)]
        return None
    print(f"💾 Cache HIT ({int(time.time()-ts)}s old, {len(symbols)} symbols)")
    return data


def _put(symbols, interval, period, data):
    if any(len(data.get(s, [])) < _MIN_BARS for s in symbols):
        short = [s for s in symbols if len(data.get(s, [])) < _MIN_BARS]
        print(f"⚠️ Not caching — short/missing data for: {short}")
        return
    _BATCH_CACHE[_ck(symbols, interval, period)] = (time.time(), data)
    if len(_BATCH_CACHE) > 20:
        oldest = min(_BATCH_CACHE.items(), key=lambda kv: kv[1][0])
        del _BATCH_CACHE[oldest[0]]


def clear_cache():
    _BATCH_CACHE.clear()


# ── Smart flatten ──────────────────────────────────────────────────────────
def _flatten(df):
    """
    yfinance sometimes returns flat columns and sometimes MultiIndex.
    Detect where the OHLCV field names live and pick that level.

    Examples:
      flat columns            → unchanged
      MultiIndex (Ticker, Field) → take Level 1 (field)
      MultiIndex (Field, Ticker) → take Level 0 (field)
    """
    if df is None:
        return None
    if not hasattr(df.columns, "levels"):
        # ✅ FIX: Drop duplicates even if it's already flat
        return df.loc[:, ~df.columns.duplicated()]  # already flat

    lvl0 = set(str(x) for x in df.columns.get_level_values(0))
    lvl1 = set(str(x) for x in df.columns.get_level_values(1))

    if lvl1 & _FIELD_NAMES:
        df.columns = df.columns.get_level_values(1)
    elif lvl0 & _FIELD_NAMES:
        df.columns = df.columns.get_level_values(0)
    else:
        # last resort: take level 0
        df.columns = df.columns.get_level_values(0)
        
    # ✅ FIX: Drop duplicate columns (e.g., if a batch download left us with 14 'Close' columns)
    df = df.loc[:, ~df.columns.duplicated()]
    return df


# ── Rows converter ─────────────────────────────────────────────────────────
def _rows(df):
    out = []
    if df is None:
        return out
    for idx, r in df.iterrows():
        try:
            # ✅ FIX: If a column accidentally returns a Series (duplicate columns), take the first value
            def _val(col):
                v = r[col]
                if isinstance(v, pd.Series):
                    return float(v.iloc[0])
                if isinstance(v, pd.DataFrame):
                    return float(v.iloc[0, 0])
                return float(v)
                
            out.append({
                "t": idx.isoformat(),
                "o": _val("Open"),  "h": _val("High"),
                "l": _val("Low"),   "c": _val("Close"),
                "v": _val("Volume") if "Volume" in r else 0.0,
            })
        except Exception as e:
            # print once so we know if columns are misaligned
            if len(out) == 0 and not getattr(_rows, "_warned", False):
                print(f"  ⚠️ _rows: could not read OHLC — columns={list(df.columns)} err={e}")
                _rows._warned = True
            continue
    return out


_TF_PERIODS = {
    "1m":  ["1d","5d"],
    "2m":  ["1d","5d","1mo"],
    "5m":  ["1d","5d","1mo","60d"],
    "15m": ["1d","5d","1mo","60d"],
    "30m": ["1d","5d","1mo","60d"],
    "60m": ["1d","5d","1mo","3mo","6mo","1y","2y"],
    "90m": ["1d","5d","1mo","3mo","6mo","1y","2y"],
    "1h":  ["5d","1mo","3mo","6mo","1y","2y"],
    "4h":  ["1mo","3mo","6mo","1y","2y"],
    "1d":  ["1mo","3mo","6mo","1y","2y","5y","10y"],
    "5d":  ["1mo","3mo","6mo","1y","2y","5y","10y"],
    "1wk": ["1mo","3mo","6mo","1y","2y","5y","10y"],
    "1mo": ["1y","2y","5y","10y"],
    "3mo": ["2y","5y","10y"],
}


# ── Public download ────────────────────────────────────────────────────────
_SYMBOL_MAP = {
    "XAUUSD": "GC=F", "XAUUSD=X": "GC=F",
    "XAGUSD": "SI=F", "XAGUSD=X": "SI=F",
    "EURUSD": "EURUSD=X", "GBPUSD": "GBPUSD=X",
    "USDJPY": "USDJPY=X", "AUDUSD": "AUDUSD=X",
    "USDCAD": "USDCAD=X", "USDCHF": "USDCHF=X",
    "NZDUSD": "NZDUSD=X"
}

def download(symbol, interval="1h", period="1mo"):
    # Translate common metal/forex symbols to their Yahoo Finance equivalents
    sym_upper = symbol.upper().strip()
    
    # If the Google Sheet appended .NS to a forex ticker, strip it
    if sym_upper.endswith(".NS") and sym_upper[:-3] in _SYMBOL_MAP:
        sym_upper = sym_upper[:-3]
        
    symbol = _SYMBOL_MAP.get(sym_upper, symbol)
    allowed = _TF_PERIODS.get(interval)
    if allowed and period not in allowed:
        period = allowed[-1]
    
    # Create a fallback list of periods (e.g., if '2y' fails, try '1y', '6mo', '3mo')
    periods_to_try = [period]
    if allowed:
        for p in reversed(allowed):
            if p not in periods_to_try:
                periods_to_try.append(p)
                
    for p in periods_to_try:
        for attempt in range(2):
            try:
                df = _yf_download(symbol, interval=interval, period=p,
                                 progress=False, auto_adjust=False, timeout=15)
                if df is not None and not df.empty:
                    df = _flatten(df).dropna()
                    rows = _rows(df)
                    if len(rows) >= 40:
                        return rows
            except Exception as e:
                print(f"⚠️ yf.download({symbol}) attempt {attempt+1} ({p}) raised: {e}")
            
            time.sleep(0.5)

    print(f"❌ {symbol}: still no data after trying all periods.")
    return []


def download_batch(symbols, interval="1h", period="1mo", force_refresh=False):
    if not symbols:
        return {}

    # ✅ FIX: Auto-correct invalid periods before calling Yahoo Finance
    allowed = _TF_PERIODS.get(interval)
    if allowed and period not in allowed:
        period = allowed[-1] # Defaults to the max allowed period (e.g., 60d for 5m)

    # ── single symbol: batch API is unreliable for length-1 lists ──
    if len(symbols) == 1:
        s = symbols[0]
        if not force_refresh:
            hit = _get(symbols, interval, period)
            if hit is not None:
                return hit
        rows = download(s, interval=interval, period=period)
        out = {s: rows}
        if len(rows) >= _MIN_BARS:
            _put(symbols, interval, period, out)
        else:
            print(f"  ❌ {s}: single-symbol download returned {len(rows)} bars")
        return out

    # ── multiple symbols: use the batch API ──
    if not force_refresh:
        hit = _get(symbols, interval, period)
        if hit is not None:
            return hit

    df = None
    try:
        df = _yf_download(symbols, interval=interval, period=period,
                         group_by="ticker", progress=False,
                         auto_adjust=False, threads=True, timeout=15)
    except Exception as e:
        print(f"⚠️ Batch download failed entirely: {e}")

    out = {}
    for s in symbols:
        sub = None
        if df is not None and not df.empty:
            try:
                if hasattr(df.columns, "levels"):
                    lvl0 = list(df.columns.get_level_values(0))
                    for cand in (s, s.replace(".NS", "").replace(".BO", ""), s.upper()):
                        if cand in lvl0:
                            sub = _flatten(df[cand].copy())
                            break
            except Exception as e:
                print(f"  ⚠️ {s}: batch slice failed ({e})")

        good = (sub is not None and not sub.empty and len(sub.dropna()) >= _MIN_BARS)
        if good:
            out[s] = _rows(sub.dropna())
        else:
            single = download(s, interval=interval, period=period)
            out[s] = single
            if len(single) >= _MIN_BARS:
                print(f"  ↻ {s}: batch missing/short → single gave {len(single)} bars")
            else:
                print(f"  ❌ {s}: single download also returned {len(single)} bars")

    _put(symbols, interval, period, out)
    return out


# ── LTP ─────────────────────────────────────────────────────────────────────
def get_live_ltp(symbols, preserve_precision=False):
    """1m bars → 5d daily close → fast_info; optionally retain source precision."""
    def quote_value(value):
        price = float(value)
        return price if preserve_precision else round(price, 2)
    if not symbols:
        return {}
    out = {}

    # 1) try 1m bars
    df = None
    try:
        df = _yf_download(symbols, period="1d", interval="1m",
                         group_by="ticker", progress=False,
                         auto_adjust=False, threads=True)
    except Exception as e:
        print(f"⚠️ 1m LTP batch failed: {e}")

    if df is not None and not df.empty:
        if len(symbols) == 1:
            s = symbols[0]
            flat = _flatten(df.copy())
            if "Close" in flat.columns:
                last = flat["Close"].dropna()
                out[s] = quote_value(last.iloc[-1]) if len(last) else None
        else:
            for s in symbols:
                try:
                    sub = _flatten(df[s].copy())
                    if "Close" in sub.columns:
                        close = sub["Close"].dropna()
                        out[s] = quote_value(close.iloc[-1]) if len(close) else None
                except Exception:
                    out[s] = None

    # 2) daily close fallback
    missing = [s for s in symbols if out.get(s) is None]
    if missing:
        try:
            df2 = _yf_download(missing, period="5d", interval="1d",
                              group_by="ticker", progress=False,
                              auto_adjust=False, threads=True)
            if df2 is not None and not df2.empty:
                if len(missing) == 1:
                    s = missing[0]
                    flat = _flatten(df2.copy())
                    if "Close" in flat.columns:
                        close = flat["Close"].dropna()
                        if len(close):
                            out[s] = quote_value(close.iloc[-1])
                else:
                    for s in missing:
                        try:
                            sub = _flatten(df2[s].copy())
                            if "Close" in sub.columns:
                                close = sub["Close"].dropna()
                                if len(close):
                                    out[s] = quote_value(close.iloc[-1])
                        except Exception:
                            pass
        except Exception as e:
            print(f"⚠️ Daily-close LTP fallback failed: {e}")

    # 3) fast_info fallback
    still = [s for s in symbols if out.get(s) is None]
    if still:
        from concurrent.futures import ThreadPoolExecutor
        def _one(sym):
            try:
                with YAHOO_LOCK:
                    t = yf.Ticker(sym)
                    px = (getattr(t.fast_info, "last_price", None)
                          or getattr(t.fast_info, "previous_close", None))
                if px is not None:
                    return sym, quote_value(px)
            except Exception:
                pass
            return sym, None
        with ThreadPoolExecutor(max_workers=16) as pool:
            for sym, px in pool.map(_one, still):
                out[sym] = px

    got = sum(1 for v in out.values() if v is not None)
    print(f"💡 LTP resolved {got}/{len(symbols)}")
    return out


def get_live_quotes(symbols, volume_starts=None, preserve_precision=False):
    """Timestamped 1m quotes for many symbols from one Yahoo request.

    ``get_live_quote`` issues one ``_yf_download`` per symbol, so a 31-symbol
    scan spent another ~7 minutes fetching quotes sequentially after already
    paying for candles. The semantics here are identical - the last usable 1m
    close, its timestamp, the forming-bar volume and ``volume_complete`` - but
    every symbol is served from a single multi-symbol download. Each symbol is
    validated exactly as the single-symbol path does; a symbol without a usable
    1m series simply has no entry, and the caller falls back for it alone.
    """
    symbols = [str(symbol or "").strip() for symbol in (symbols or [])]
    symbols = [symbol for symbol in symbols if symbol]
    if not symbols:
        return {}
    volume_starts = volume_starts or {}
    needs_volume = any(volume_starts.get(symbol) for symbol in symbols)
    # Forming-bar volume needs the wider 5d window, exactly like the single path.
    period = "5d" if needs_volume else "1d"
    out = {}
    try:
        frames = _yf_download(symbols, period=period, interval="1m", group_by="ticker",
                              progress=False, auto_adjust=False, threads=True, timeout=20)
    except Exception as exc:
        print("⚠️ batched 1m quote failed for %d symbol(s): %s" % (len(symbols), exc))
        return out
    if frames is None or frames.empty:
        return out
    for symbol in symbols:
        try:
            if len(symbols) == 1:
                sub = frames
            elif hasattr(frames.columns, "levels") and symbol in frames.columns.get_level_values(0):
                sub = frames[symbol]
            else:
                continue
            flat = _flatten(sub.copy())
            if "Close" not in flat.columns:
                continue
            valid = flat.loc[flat["Close"].notna()]
            if valid.empty:
                continue
            index = valid.index
            last_t = index[-1]
            price = float(valid["Close"].iloc[-1])
            if not math.isfinite(price) or price <= 0:
                continue
            result = {
                "ltp": price if preserve_precision else round(price, 2),
                "quote_time": last_t.isoformat(),
                "quote_source": "1m",
                "bar_volume": None,
                "volume_complete": None,
            }
            volume_start = volume_starts.get(symbol)
            if volume_start:
                start = pd.Timestamp(volume_start)
                end = pd.Timestamp(last_t)
                if start.tzinfo is None and end.tzinfo is not None:
                    start = start.tz_localize(end.tzinfo)
                elif start.tzinfo is not None and end.tzinfo is None:
                    start = start.tz_convert(None)
                else:
                    start = start.tz_convert(end.tzinfo) if end.tzinfo is not None else start
                selected = valid.loc[(index >= start) & (index <= end)]
                complete = bool(len(selected) and any(
                    abs((pd.Timestamp(stamp) - start).total_seconds()) < 1 for stamp in selected.index))
                if "Volume" in selected.columns and len(selected) and not selected["Volume"].isna().any():
                    result["bar_volume"] = float(selected["Volume"].sum())
                result["volume_complete"] = complete
            out[symbol] = result
        except Exception as exc:
            print("⚠️ batched quote for %s skipped: %s" % (symbol, exc))
    return out


def get_live_quote(symbol, volume_start=None, preserve_precision=False):
    """Return a timestamped 1m quote, optionally with forming-bar volume.

    ``get_live_ltp`` intentionally remains unchanged for Paper/Live. This
    Continuation-only wrapper never presents an untimestamped fallback as a
    tradable tick: the caller can display it, but must fail closed. When
    ``volume_start`` is supplied, ``volume_complete`` says whether the 1m data
    actually covers the whole forming strategy bar; partial volume is not
    silently accepted for the volume confirmation filter.
    """
    try:
        df = _yf_download(symbol, period="5d" if volume_start else "1d", interval="1m",
                          progress=False, auto_adjust=False, threads=False, timeout=15)
        if df is None or df.empty:
            raise ValueError("empty 1m frame")
        flat = _flatten(df.copy())
        if "Close" not in flat.columns:
            raise ValueError("1m frame has no Close")
        valid = flat.loc[flat["Close"].notna()].copy()
        if valid.empty:
            raise ValueError("1m frame has no usable close")
        index = valid.index
        last_t = index[-1]
        price = float(valid["Close"].iloc[-1])
        if not math.isfinite(price) or price <= 0:
            raise ValueError("invalid 1m close")
        result = {
            "ltp": price if preserve_precision else round(price, 2),
            "quote_time": last_t.isoformat(),
            "quote_source": "1m",
            "bar_volume": None,
            "volume_complete": None,
        }
        if volume_start:
            start = pd.Timestamp(volume_start)
            end = pd.Timestamp(last_t)
            if start.tzinfo is None and end.tzinfo is not None:
                start = start.tz_localize(end.tzinfo)
            elif start.tzinfo is not None and end.tzinfo is None:
                start = start.tz_convert(None)
            else:
                start = start.tz_convert(end.tzinfo) if end.tzinfo is not None else start
            selected = valid.loc[(index >= start) & (index <= end)]
            # A bar beginning exactly at the strategy bar's start proves that
            # this is complete aggregate volume, not just the latest 1m slice.
            complete = bool(len(selected) and any(abs((pd.Timestamp(t) - start).total_seconds()) < 1 for t in selected.index))
            if "Volume" in selected.columns and len(selected) and not selected["Volume"].isna().any():
                result["bar_volume"] = float(selected["Volume"].sum())
            result["volume_complete"] = complete
        return result
    except Exception as exc:
        print("⚠️ Continuation timestamped quote failed for %s: %s" % (symbol, exc))

    # Display-only fallback. Its source timestamp is deliberately unknown.
    try:
        raw = get_live_ltp([symbol], preserve_precision=preserve_precision).get(symbol)
        return {"ltp": raw, "quote_time": None, "quote_source": "fallback_unknown_time",
                "bar_volume": None, "volume_complete": False}
    except Exception as exc:
        print("⚠️ Continuation fallback quote failed for %s: %s" % (symbol, exc))
        return {"ltp": None, "quote_time": None, "quote_source": "unavailable",
                "bar_volume": None, "volume_complete": False}


# ── self-test ──────────────────────────────────────────────────────────────
if __name__ == "__main__":
    print("\n🧪 data.py self-test\n" + "─" * 60)
    import yfinance as yf
    print(f"yfinance version: {yf.__version__}\n")

    for sym in ("HAL.NS", "IRFC.NS", "AAPL", "AMD"):
        rows = download(sym, "1h", "6mo")
        last = rows[-1]["c"] if rows else None
        print(f"download {sym:12s} → {len(rows):>4} bars   last_close={last}")

    print("\nbatch:")
    batch = download_batch(["HAL.NS", "IRFC.NS"], "1h", "6mo")
    for s, rows in batch.items():
        print(f"  {s:12s} {len(rows)} bars")

    print("\nLTP:")
    ltp = get_live_ltp(["HAL.NS", "IRFC.NS", "AAPL"])
    for s, p in ltp.items():
        print(f"  {s:12s} {p}")

    print("\n✅ data.py loaded.\n")