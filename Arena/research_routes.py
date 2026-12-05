"""Mahadev Scanner and Backtest routes, adapted from web/server.py for Arena.
No broker, trade execution, or automatic trading routes are registered here.
"""
import os, time, queue, threading, json, tempfile, hashlib, math, copy
from datetime import datetime, timezone
from pathlib import Path
import pandas as pd
import pytz
from flask import Blueprint, jsonify, request, render_template
from research_data import download, download_batch, get_live_ltp, get_live_quote
from indicators import list_all, get as get_indicator
from indicators.common import candles_to_df, heikin_ashi, apply_fno_filter
import sheets
import research_backtest as backtest
from research_continuation import (
    ContinuationEngine, ContinuationError, ContinuationPersistenceError,
    continuation_view, context_key, ltp_supported,
)
import research_batch as batch_backtest
import research_autotest as autotest

research_bp = Blueprint('research', __name__)
IST = pytz.timezone('Asia/Kolkata')
LAST_SCAN_CACHE = {"rows": [], "meta": None, "ts": 0}
LAST_BACKTEST_CACHE = {"data": None, "ts": 0}
# Yahoo work is serialized, but Stop never waits for that lock. The state lock
# and epoch make every delayed scan/quote commit conditional on not being stopped.
CONTINUATION_FETCH_LOCK = threading.Lock()
CONTINUATION_STATE_LOCK = threading.RLock()
CONTINUATION_STOP_EPOCH = 0
CONTINUATION_ACTIVE = None  # Legacy one-symbol API: {epoch, key, symbol}.
CONTINUATION_ACTIVE_MANY = {}  # Portfolio API: independent key -> active context.
# Live progress for a running portfolio scan. The scan owns a Yahoo fetch per
# symbol and can take minutes, so the page polls this instead of showing a
# spinner with no evidence of movement.
CONTINUATION_PORTFOLIO_PROGRESS = {}
SCANNER_JOBS = {}
DATA_DIR = Path(__file__).resolve().parent / 'data' / 'research'
DATA_DIR.mkdir(parents=True, exist_ok=True)
STATE_FILE = DATA_DIR / 'trigger_state.json'
IN_PROCESS_SNAPSHOT_FILE = DATA_DIR / 'in_process_snapshot.json'
PROCESSED_ORDERS_FILE = DATA_DIR / 'processed_order_list.json'
PROCESSED_ORDERS_LOCK = threading.Lock()
PREVIEW_ORDERS_FILE = DATA_DIR / 'order_preview_messages.json'
PREVIEW_ORDERS_LOCK = threading.Lock()
PAPER_PREVIEW_FILE = DATA_DIR / 'continuation_paper_preview.json'
PAPER_PREVIEW_LOCK = threading.Lock()
CONTINUATION_SYMBOLS_FILE = DATA_DIR / 'continuation_symbols.json'
CONTINUATION_SYMBOLS_LOCK = threading.Lock()
CONTINUATION_ENGINE = ContinuationEngine(DATA_DIR / 'continuation_ledger.json')
FNO_SYMBOLS_FALLBACK = ["HAL.NS", "WIPRO.NS", "RELIANCE.NS", "TCS.NS", "INFY.NS", "SBIN.NS", "TATAMOTORS.NS", "VOLTAS.NS", "HDFCBANK.NS", "ICICIBANK.NS"]

def _load_trigger_state():
    if not STATE_FILE.exists():
        return {}
    try:
        with open(STATE_FILE) as f:
            data = json.load(f)
        print(f"📂 Loaded {len(data)} trigger-state entries from {STATE_FILE.name}")
        return data
    except Exception as e:
        print(f"⚠️ Could not load trigger state ({e}); starting fresh")
        return {}


def _save_trigger_state(state):
    """Atomic write: temp file then rename, so a crash mid-write can't corrupt."""
    try:
        tmp = STATE_FILE.with_suffix(".tmp")
        with open(tmp, "w") as f:
            json.dump(state, f, indent=2)
        tmp.replace(STATE_FILE)
        return True
    except Exception as e:
        print(f"⚠️ Could not save trigger state: {e}")
        return False


TRIGGER_STATE = _load_trigger_state()


def _ui_build_stamp():
    """Identify the UI actually being served.

    Repeated "the setting is missing" reports turned out to be a stale server
    running an older build. Showing a content hash of the page template makes
    that visible instead of a guessing game.
    """
    import hashlib, pathlib
    try:
        page = pathlib.Path(__file__).resolve().parent / "templates" / "research_backtest.html"
        digest = hashlib.sha256(page.read_bytes()).hexdigest()[:8]
        return "%s-%s" % (digest, time.strftime("%Y-%m-%d %H:%M"))
    except OSError:
        return "unknown"


UI_BUILD_STAMP = _ui_build_stamp()

@research_bp.route('/scanner')
def scanner_page():
    return render_template('research_scanner.html', active='scanner', build_stamp=UI_BUILD_STAMP)

@research_bp.route('/backtest')
def backtest_page():
    return render_template('research_backtest.html', active='backtest', build_stamp=UI_BUILD_STAMP)

@research_bp.route('/continuation')
def continuation_page():
    return render_template('research_backtest.html', active='continuation', continuation=True,
                           build_stamp=UI_BUILD_STAMP)

@research_bp.route("/api/sheets/tabs")
def api_sheets_tabs():
    book = request.args.get("book") or ""
    if not book:
        return jsonify({"ok": False, "tabs": []})
    return jsonify({"ok": True, "book": book, "tabs": sheets.list_tabs(book)})


@research_bp.route("/api/sheets/service_account")
def api_service_account():
    return jsonify({"email": sheets.service_account_email()})


@research_bp.route("/api/sheets/symbols")
def api_sheets_symbols():
    book = request.args.get("book") or ""
    tab = request.args.get("tab") or ""
    if not book or not tab:
        return jsonify({"ok": False, "symbols": []})
    syms = sheets.read_symbols(book, tab)
    return jsonify({"ok": True, "symbols": syms})


@research_bp.route("/api/indicators")
def api_indicators():
    return jsonify(list_all())


def _from_watchlist():
    path = str(DATA_DIR / "watchlist.json")
    if not os.path.exists(path):
        return []
    try:
        with open(path) as f:
            arr = json.load(f)
        return [str(s).strip().upper() for s in arr if str(s).strip()]
    except Exception as e:
        print(f"⚠️ watchlist read failed: {e}")
        return []


def _resolve_symbols(body):
    source = (body.get("source") or "").lower()

    if source == "manual":
        raw = (body.get("manual_symbols") or "").strip()
        if not raw:
            return []
        manual_is_us = bool(body.get("manual_us"))
        seen, out = set(), []
        for token in raw.replace(";", ",").replace("\n", ",").split(","):
            s = token.strip().upper()
            if not s:
                continue
            if s.startswith("^") or "." in s or "=" in s:
                sym = s
            elif manual_is_us:
                sym = s
            else:
                sym = s + ".NS"
            if sym not in seen:
                seen.add(sym)
                out.append(sym)
        print(f"📋 Manual symbols: {out}")
        return out

    book = body.get("sheet_name") or "Stock Price Scraper"
    tab  = body.get("input_sheet") or "F&O"

    from_sheet = []
    if source in ("sheet", "both"):
        from_sheet = sheets.read_symbols(book, tab)
        if not from_sheet:
            print("⚠️ Sheet read returned 0 — using hardcoded fallback")
            from_sheet = FNO_SYMBOLS_FALLBACK

    from_watch = _from_watchlist() if source in ("watchlist", "both") else []

    merged, seen = [], set()
    for s in (from_sheet + from_watch):
        if s not in seen:
            seen.add(s)
            merged.append(s)
    return merged


def _params_for(ind_key, body):
    if ind_key == "t3":
        return {"length":  int(body.get("t3_len", 8)),
                "vfactor": float(body.get("t3_vfactor", 0.7))}
    if ind_key == "wt":
        return {"n1": int(body.get("wt_n1", 15)),
                "n2": int(body.get("wt_n2", 27))}
    if ind_key == "st":
        return {"left":  int(body.get("st_left",  15)),
                "right": int(body.get("st_right", 15)),
                "mode":  body.get("st_mode", "strict")}
    if ind_key == "ce":
        return {"length":    int(body.get("ce_len", 22)),
                "mult":      float(body.get("ce_mult", 3.0)),
                "use_close": bool(body.get("ce_close", True))}
    return {}


@research_bp.route("/api/scanner/run", methods=["POST"])
def api_scanner_run():
    body = request.get_json(silent=True) or {}
    job_id = body.get("job_id") or f"scan_{int(time.time()*1000)}"

    tf          = body.get("tf", "1h")
    indicators  = body.get("indicators", {"t3": True, "wt": True, "ce": False})
    use_ha      = bool(body.get("heikin_ashi", True))
    fno_mode    = body.get("fno_mode", "none")
    fno_list    = set(sheets.read_symbols(body.get("sheet_name", "Stock Price Scraper"), body.get("fno_sheet", "F&O_input"))) if fno_mode == "sheet" else None

    picked = [k for k, v in indicators.items() if v]
    if not picked:
        return jsonify({"ok": False, "error": "no indicators selected"})

    symbols = _resolve_symbols(body)
    if not symbols:
        return jsonify({"ok": False, "error": "no symbols to scan"})

    q = queue.Queue()
    SCANNER_JOBS[job_id] = {
        "q": q, "stop": False, "results": [],
        "total": len(symbols), "done": False
    }

    def worker():
        from settings import YF_CONFIG
        period = YF_CONFIG.get(tf, {}).get("default_period", "60d")
        t0 = time.time()
        print(f"⏳ [job {job_id}] Downloading {len(symbols)} symbols @ {tf} / {period} for {picked}…")

        try:
            force = bool(body.get("force_refresh", False))
            data = download_batch(symbols, interval=tf, period=period, force_refresh=force)
        except Exception as e:
            q.put({"type": "error", "msg": f"download failed: {e}"})
            SCANNER_JOBS[job_id]["done"] = True
            return

        try:
            live_ltp = get_live_ltp(symbols)
        except Exception:
            live_ltp = {}

        stopped_early = False
        for idx, sym in enumerate(symbols):
            if SCANNER_JOBS[job_id]["stop"]:
                stopped_early = True
                break

            sym_rows = data.get(sym, [])
            if not sym_rows or len(sym_rows) < 40:
                continue

            df_real = candles_to_df(sym_rows)
            if fno_mode == "all" or (fno_mode == "sheet" and fno_list and sym in fno_list):
                df_real = apply_fno_filter(df_real, timeframe=tf)
            if len(df_real) < 30:
                continue
            df_ha = heikin_ashi(df_real) if use_ha else df_real

            s0 = time.time()
            live_px = live_ltp.get(sym)
            display_ltp = live_px if live_px is not None else round(float(df_real["Close"].iloc[-2]), 2)

            row = {
                "symbol": sym.replace(".NS", ""),
                "ltp":    round(display_ltp, 2),
                "is_new": False,
                "ms":     0,
            }
            for k in ("t3_trend","t3_value","t3_action","t3_colour",
                      "t3_valid_open","t3_valid_high","t3_valid_low","t3_valid_close",
                      "t3_valid_dt","t3_valid_t3","t3_trigger_status","t3_trigger_dt",
                      "t3_trigger_candle_date","t3_trigger_candle_time",
                      "t3_ltp","t3_diff","t3_diff_pct","t3_profit",
                      "t3_booking_status","t3_max_profit_pct","t3_max_profit_value",
                      "wt1","wt2","wt_diff","wt_cross","wt_trend",
                      "wt_valid_open","wt_valid_high","wt_valid_low","wt_valid_close",
                      "wt_valid_dt","wt_valid_diff","wt_valid_wt_value","wt_perfect",
                      "wt_trigger_status","wt_trigger_dt",
                      "wt_trigger_candle_date","wt_trigger_candle_time",
                      "wt_ltp","wt_trigger_diff","wt_diff_pct","wt_profit",
                      "wt_booking_status","wt_max_profit_pct","wt_max_profit_value",
                      "ce_dir","ce_valid_open","ce_valid_high","ce_valid_low","ce_valid_close",
                      "ce_valid_dt","ce_valid_stop","ce_perfect",
                      "ce_trigger_status","ce_trigger_dt",
                      "ce_trigger_candle_date","ce_trigger_candle_time",
                      "ce_ltp","ce_trigger_diff","ce_diff_pct","ce_profit",
                      "ce_booking_status","ce_max_profit_pct","ce_max_profit_value",
                      "st_resistance","st_support","st_trend","st_valid_open","st_valid_high",
                      "st_valid_low","st_valid_close","st_valid_dt","st_valid_resistance",
                      "st_prev_close","st_r_change_dt","st_s_change_dt","st_dist_to_res_pct",
                      "st_dist_to_sup_pct","st_rsi","st_rsi_dir","st_perfect",
                      "st_trigger_status","st_trigger_dt","st_action","st_trigger_candle_date",
                      "st_trigger_candle_time","st_ltp","st_trigger_diff","st_diff_pct",
                      "st_profit","st_booking_status","st_max_profit_pct","st_max_profit_value"):
                row.setdefault(k, "")

            for key in picked:
                mod = get_indicator(key)
                if mod is None: continue
                try:
                    params = _params_for(key, body)
                    params["investment"]        = float(body.get("invest", 5000))
                    params["profit_target_pct"] = float(body.get("target_pct", 5))
                    params["live_ltp"]          = live_px

                    mem_key    = f"{sym}|{key}"
                    last_state = TRIGGER_STATE.get(mem_key)
                    df_for_ind = df_real if key == "st" else df_ha

                    computed = mod.compute(df_for_ind, params)
                    try:
                        sig = mod.signals(df_for_ind, params, computed, state=last_state)
                    except TypeError:
                        sig = mod.signals(df_for_ind, params, computed)

                    new_state = sig.pop("_new_state", None)
                    if new_state is not None:
                        TRIGGER_STATE[mem_key] = new_state
                    sig.pop(f"{key}_details", None)
                    row.update(sig)
                    if sig.get(f"{key}_triggered"):
                        row["is_new"] = True
                except Exception as e:
                    print(f"⚠️ {key} on {sym}: {e}")

            row["ms"] = int((time.time() - s0) * 1000)

            SCANNER_JOBS[job_id]["results"].append(row)
            q.put({"type": "row", "row": row, "current": idx + 1, "total": len(symbols)})

        total_ms = int((time.time() - t0) * 1000)

        # Optional: write to sheet
        sheet_written = False
        output_sheet = body.get("output_sheet") or ""
        write_back = bool(body.get("write_to_sheet", False))
        book_name = body.get("sheet_name") or "Stock Price Scraper"

        if write_back and output_sheet and SCANNER_JOBS[job_id]["results"]:
            headers = ["Symbol", "LTP"]
            for key in picked:
                mod = get_indicator(key)
                if mod and "columns" in mod.META:
                    for col in mod.META["columns"]:
                        headers.append(col["label"])
            headers += ["New", "Time(ms)"]

            data_rows = []
            for r in SCANNER_JOBS[job_id]["results"]:
                line = [r.get("symbol", ""), r.get("ltp", "")]
                for key in picked:
                    mod = get_indicator(key)
                    if mod and "columns" in mod.META:
                        for col in mod.META["columns"]:
                            line.append(r.get(col["key"], ""))
                line.append("Y" if r.get("is_new") else "")
                line.append(r.get("ms", ""))
                data_rows.append(line)

            try:
                sheet_written = sheets.write_results(book_name, output_sheet, headers, data_rows)
            except Exception as e:
                print(f"❌ Sheet write-back failed: {e}")

        _save_trigger_state(TRIGGER_STATE)
        LAST_SCAN_CACHE.update({"rows": list(SCANNER_JOBS[job_id]["results"]),
                                "meta": {"tf": tf, "total_ms": total_ms}, "ts": time.time()})

        SCANNER_JOBS[job_id]["done"] = True
        q.put({
            "type": "done",
            "count": len(SCANNER_JOBS[job_id]["results"]),
            "stopped_early": stopped_early,
            "total_ms": total_ms,
            "sheet_written": sheet_written,
            "output_sheet": output_sheet
        })

    threading.Thread(target=worker, daemon=True).start()

    return jsonify({"ok": True, "job_id": job_id, "count": len(symbols)})


@research_bp.route("/api/scanner/stream")
def api_scanner_stream():
    import json as _json
    from flask import Response
    job_id = request.args.get("job")
    if not job_id or job_id not in SCANNER_JOBS:
        return jsonify({"ok": False, "error": "unknown job"})

    def gen():
        job = SCANNER_JOBS[job_id]
        q = job["q"]

        # 1. Replay history
        for i, row in enumerate(job["results"]):
            item = {"type": "row", "row": row, "current": i+1, "total": job["total"]}
            yield f"data: {_json.dumps(item)}\n\n"

        if job["done"]:
            yield f"data: {_json.dumps({'type': 'done', 'count': len(job['results'])})}\n\n"
            return

        # 2. Stream new items
        while True:
            try:
                item = q.get(timeout=30)
            except queue.Empty:
                yield ": keep-alive\n\n"
                continue
            yield f"data: {_json.dumps(item)}\n\n"
            if item.get("type") in ("done", "stopped"):
                break

    return Response(gen(), mimetype="text/event-stream")


@research_bp.route("/api/scanner/last")
def api_scanner_last():
    age = time.time() - LAST_SCAN_CACHE["ts"]
    if not LAST_SCAN_CACHE["rows"] or age > 1800:
        return jsonify({"ok": False, "error": "no recent scan"})
    return jsonify({"ok": True, "rows": LAST_SCAN_CACHE["rows"],
                    "meta": LAST_SCAN_CACHE["meta"], "age": int(age)})


@research_bp.route("/api/scanner/load_saved")
def api_scanner_load_saved():
    """Read a previously-written scanner output tab from Google Sheets and
    return rows in the same shape the scanner table expects (dict keyed by
    column key like wt1, wt2, t3_trend, etc.)."""
    book = request.args.get("book") or ""
    tab  = (request.args.get("tab") or "").strip()
    if not book:
        return jsonify({"ok": False, "error": "no book specified"})
    if not tab:
        return jsonify({"ok": False, "error": "no tab specified"})

    raw = sheets.read_results(book, tab)
    if not raw:
        return jsonify({"ok": False,
                        "error": f"no rows found in {book}::{tab}"})

    label_to_key = {}
    for ind_key in list_all().keys():
        mod = get_indicator(ind_key)
        if mod and "columns" in mod.META:
            for col in mod.META["columns"]:
                label_to_key[col["label"].strip().lower()] = col["key"]

    fixed_map = {
        "symbol":   "symbol",
        "ltp":      "ltp",
        "new":      "is_new",
        "time(ms)": "ms",
    }

    rows = []
    for r in raw:
        out = {}
        for header, value in r.items():
            h = str(header).strip().lower()
            if h in fixed_map:
                k = fixed_map[h]
            elif h in label_to_key:
                k = label_to_key[h]
            else:
                k = h
            if k == "is_new":
                out["is_new"] = str(value).strip().upper() in ("Y", "YES", "TRUE", "1")
            elif k == "ms":
                try:
                    out["ms"] = int(float(str(value).replace(",", "")))
                except (ValueError, TypeError):
                    out["ms"] = 0
            else:
                out[k] = value
        if out.get("symbol"):
            rows.append(out)

    print(f"📥 Loaded {len(rows)} scanner rows from {book}::{tab}")
    return jsonify({"ok": True, "rows": rows, "count": len(rows),
                    "book": book, "tab": tab})


@research_bp.route("/api/backtest/last")
def api_backtest_last():
    age = time.time() - LAST_BACKTEST_CACHE["ts"]
    if not LAST_BACKTEST_CACHE["data"] or age > 1800:
        return jsonify({"ok": False, "error": "no recent backtest"})
    d = dict(LAST_BACKTEST_CACHE["data"])
    d["age"] = int(age)
    return jsonify(d)


@research_bp.route("/api/trigger_state")
def api_trigger_state():
    return jsonify({
        "ok": True,
        "file": str(STATE_FILE),
        "count": len(TRIGGER_STATE),
        "state": TRIGGER_STATE,
    })


@research_bp.route("/api/trigger_state/clear", methods=["POST"])
def api_trigger_state_clear():
    global TRIGGER_STATE
    TRIGGER_STATE = {}
    _save_trigger_state(TRIGGER_STATE)
    print("🧹 Trigger state cleared")
    return jsonify({"ok": True})


@research_bp.route("/api/backtest/sr_segments")
def api_backtest_sr_segments():
    """Diagnostic: return S/R segments (which bars a level held for) with no
    order simulation. Used to verify pivot detection against TradingView."""
    import research_backtest as bt
    symbol   = request.args.get("symbol", "HAL.NS")
    interval = request.args.get("interval", "1h")
    period   = request.args.get("period", "6mo")
    left     = int(request.args.get("left",  "15"))
    right    = int(request.args.get("right", "15"))
    try:
        res = bt.run_sr_diagnostic(symbol, interval=interval, period=period,
                                    left=left, right=right)
    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({"ok": False, "error": str(e)})
    return jsonify(res)


@research_bp.route("/api/backtest/events")
def api_backtest_events():
    import research_backtest as bt
    from research_data import download as dl
    from indicators.common import candles_to_df, heikin_ashi, apply_fno_filter
    from settings import IST

    symbol     = request.args.get("symbol", "HAL.NS")
    interval   = request.args.get("interval", "1h")
    period     = request.args.get("period", "6mo")
    buffer_pts = float(request.args.get("buffer", "1"))
    use_ha     = request.args.get("ha", "1") == "1"
    use_fno    = request.args.get("fno", "1") == "1"

    rows = dl(symbol, interval, period)
    if not rows:
        return jsonify({"ok": False, "error": f"no data for {symbol}"})
    df = candles_to_df(rows)
    if df.index.tz is None:
        df.index = df.index.tz_localize("UTC").tz_convert(IST)
    else:
        df.index = df.index.tz_convert(IST)
    if use_fno and interval in ("5m","15m","30m","1h"):
        df = apply_fno_filter(df, interval)
    if use_ha:
        df = heikin_ashi(df)

    try:
        events = bt.detect_wt_events(df, {}, buffer_pts)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})

    out = []
    for e in events:
        vc = df.iloc[e["valid_i"]]
        out.append({
            "cross_time":    str(df.index[e["valid_i"]]),
            "cross_type":    e["cross"],
            "direction":     e["direction"],
            "perfect":       e["perfect"],
            "valid_open":    round(float(vc["Open"]), 2),
            "valid_high":    round(float(vc["High"]), 2),
            "valid_low":     round(float(vc["Low"]), 2),
            "valid_close":   round(float(vc["Close"]), 2),
            "trigger_time":  str(df.index[e["trigger_i"]]),
            "trigger_level": e["trigger_level"],
            "entry_px":      round(e["trigger_level"] + (buffer_pts if e["direction"]=="buy" else -buffer_pts), 2),
        })
    return jsonify({
        "ok": True,
        "symbol": symbol, "interval": interval, "period": period,
        "buffer": buffer_pts, "heikin_ashi": use_ha, "fno_filter": use_fno,
        "bars": len(df), "events_count": len(out), "events": out,
    })


def _continuation_quote(symbol, volume_start=None):
    """Fetch a display quote and independently determine whether it is tradable."""
    from research_data import _SYMBOL_MAP
    symbol = str(symbol or "").strip().upper()
    if not symbol or len(symbol) > 100:
        return {"ltp": None, "ltp_status": "invalid_symbol", "ltp_symbol": symbol}
    if symbol.endswith(".NS") and symbol[:-3] in _SYMBOL_MAP:
        symbol = symbol[:-3]
    quote_symbol = _SYMBOL_MAP.get(symbol, symbol)
    if not quote_symbol:
        return {"ltp": None, "ltp_status": "invalid_symbol", "ltp_symbol": symbol}
    try:
        raw = get_live_quote(quote_symbol, volume_start=volume_start, preserve_precision=True)
    except Exception as exc:
        print("⚠️ Continuation quote failed for %s: %s" % (quote_symbol, exc))
        raw = {"ltp": None, "quote_time": None, "quote_source": "error"}
    return _continuation_quote_validate(symbol, raw)


def _continuation_quote_from_raw(symbol, raw):
    """Same validation as _continuation_quote, for a batched quote."""
    from research_data import _SYMBOL_MAP
    symbol = str(symbol or "").strip().upper()
    if not symbol or len(symbol) > 100:
        return {"ltp": None, "ltp_status": "invalid_symbol", "ltp_symbol": symbol}
    if symbol.endswith(".NS") and symbol[:-3] in _SYMBOL_MAP:
        symbol = symbol[:-3]
    return _continuation_quote_validate(symbol, raw)


def _continuation_quote_validate(symbol, raw):
    """Turn one raw 1m quote into the tradable/displayable quote contract."""
    from research_data import _SYMBOL_MAP
    quote_symbol = _SYMBOL_MAP.get(symbol, symbol)
    received_epoch = time.time()
    received_at = datetime.fromtimestamp(received_epoch, timezone.utc).isoformat()
    base = {
        "ltp": None, "ltp_symbol": quote_symbol, "quote_received_at": received_at,
        "quote_max_age_seconds": 180, "bar_volume": None, "volume_complete": False,
    }
    try:
        # Separate the actual response time from the legacy quote_received_at
        # request-start value used by fills; diagnostics must not alter fills.
        quote_response_at = datetime.now(timezone.utc).isoformat()
        raw = raw or {}
        price = raw.get("ltp")
        price = float(price) if price is not None and math.isfinite(float(price)) and float(price) > 0 else None
        quote_time = raw.get("quote_time")
        quote_epoch = None
        if quote_time:
            try:
                parsed = pd.Timestamp(quote_time)
                if parsed.tzinfo is None:
                    parsed = parsed.tz_localize("UTC")
                quote_epoch = parsed.timestamp()
            except (TypeError, ValueError, OverflowError):
                quote_epoch = None
        age = received_epoch - quote_epoch if quote_epoch is not None else None
        if price is None:
            status = "unavailable"
        elif quote_epoch is None:
            status = "unknown_time"
        elif age < -30:
            status = "invalid_time"
        elif age > 180:
            status = "stale"
        else:
            status = "ok"
        return {
            **base, **raw, "ltp": price, "ltp_status": status,
            "ltp_symbol": quote_symbol, "quote_received_at": received_at,
            "quote_response_at_utc": quote_response_at,
            "quote_age_seconds": round(age, 3) if age is not None else None,
            "quote_max_age_seconds": 180,
        }
    except Exception as exc:
        print("⚠️ Continuation quote failed for %s: %s" % (quote_symbol, exc))
        return {**base, "ltp_status": "error", "quote_time": None,
                "quote_age_seconds": None, "quote_source": "error"}


def _continuation_active_matches(active):
    current = (CONTINUATION_ACTIVE_MANY.get(active.get("key")) if active.get("portfolio")
               else CONTINUATION_ACTIVE)
    return (current is not None and
            current.get("epoch") == active.get("epoch") == CONTINUATION_STOP_EPOCH and
            current.get("key") == active.get("key"))


def _clear_continuation_active(active):
    global CONTINUATION_ACTIVE
    if active.get("portfolio"):
        if _continuation_active_matches(active):
            CONTINUATION_ACTIVE_MANY.pop(active.get("key"), None)
    elif _continuation_active_matches(active):
        CONTINUATION_ACTIVE = None


def _continuation_row_exchange(row, symbol):
    """Display/save metadata only; never append a suffix to a Yahoo ^index."""
    if "exchange" in row and row.get("exchange") is not None:
        exchange = row.get("exchange")
        if not isinstance(exchange, str) or exchange not in {"", ".NS", ".BO", "_FX"}:
            raise ContinuationError("Unsupported watchlist exchange for %s." % symbol)
        return exchange
    value = str(symbol or "").upper()
    if value.endswith(".NS") or value in {"^NSEI", "^NSEBANK"} or value.startswith("^CNX"):
        return ".NS"
    if value.endswith(".BO") or value == "^BSESNX":
        return ".BO"
    if value.endswith("=X"):
        return "_FX"
    return ""


# Settings a single symbol row may override without touching any other symbol.
# Identity fields (symbol/interval) are always taken from the row itself.
CONTINUATION_OVERRIDE_KEYS = frozenset({
    "capital", "position_pct", "position_amount", "fixed_qty", "sizing_mode",
    "commission_pct", "slippage_pct", "buffer_pts", "wait_bars",
    "profit_target_mode", "profit_target_value", "profit_target_pct", "stop_loss_pct",
    "exit_on_opposite", "side_mode", "strategy_mode", "multiplier_type", "base_qty",
    "max_levels", "trailing_enabled", "trailing_start_pct", "trailing_step_pct",
    "trailing_tighten_enabled", "trailing_tighten_at", "trailing_tighten_step",
    "allow_already_triggered", "already_triggered_max_pct",
    "recovery_enabled", "recovery_cumulative", "recovery_buffer_amount",
    "recovery_trail_enabled", "recovery_trail_premium", "recovery_trail_step",
    "vol_filter_enabled", "vol_mult", "vol_lookback",
    "wt_filter_enabled", "wt_buy_max", "wt_sell_min",
    "htf_filter_enabled", "rsi_filter_enabled", "rsi_period",
    "indicators", "params", "wt_pending_rule", "heikin_ashi",
})


def _continuation_portfolio_configs(body):
    """Validate shared strategy settings plus independent symbol/timeframe rows."""
    rows = body.get("symbols")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 50:
        raise ContinuationError("Choose between 1 and 50 symbol/timeframe rows.")
    shared = {k: copy.deepcopy(v) for k, v in body.items() if k not in
              ("symbols", "resync_persistent", "resync_reason", "stop_epoch")}
    configs, identities = [], set()
    allowed_intervals = {"1m", "2m", "5m", "15m", "30m", "60m", "90m", "1h",
                         "4h", "1d", "5d", "1wk", "1mo", "3mo"}
    for row in rows:
        if not isinstance(row, dict):
            raise ContinuationError("Every portfolio row must contain symbol and interval.")
        symbol = str(row.get("symbol") or "").strip().upper()
        interval = str(row.get("interval") or row.get("tf") or "").strip()
        if not symbol or len(symbol) > 100 or any(ch.isspace() for ch in symbol):
            raise ContinuationError("Every portfolio row needs a valid symbol.")
        _continuation_row_exchange(row, symbol)  # Optional UI metadata; excluded from strategy config.
        if interval not in allowed_intervals:
            raise ContinuationError("Unsupported timeframe for %s: %s" % (symbol, interval or "missing"))
        if symbol in identities:
            raise ContinuationError("Duplicate symbol row: %s. Use one timeframe per symbol." % symbol)
        identities.add(symbol)
        cfg = copy.deepcopy(shared)
        # Optional per-symbol overrides. They are merged under the same
        # validation as shared settings, so a row can change its own quantity or
        # exits without affecting any other symbol. Arbitrary keys are rejected.
        overrides = row.get("overrides")
        if overrides is not None:
            if not isinstance(overrides, dict) or len(overrides) > 80:
                raise ContinuationError("Per-symbol settings for %s must be an object." % symbol)
            unknown = sorted(key for key in overrides
                             if key not in CONTINUATION_OVERRIDE_KEYS)
            if unknown:
                raise ContinuationError("Unsupported per-symbol setting(s) for %s: %s"
                                        % (symbol, ", ".join(unknown[:5])))
            for key, value in overrides.items():
                if isinstance(value, dict):
                    merged = dict(cfg.get(key) or {}) if isinstance(cfg.get(key), dict) else {}
                    merged.update(copy.deepcopy(value))
                    cfg[key] = merged
                else:
                    cfg[key] = copy.deepcopy(value)
        cfg.update(symbol=symbol, interval=interval)
        configs.append(cfg)
    return configs


def _continuation_symbols_document(rows):
    return {"version": 1, "purpose": "continuation_saved_symbol_timeframe_rows",
            "saved_at_utc": datetime.now(timezone.utc).isoformat(), "rows": rows}


def _continuation_symbols_save(rows):
    contents = json.dumps(_continuation_symbols_document(rows), ensure_ascii=False,
                          indent=2, allow_nan=False)
    temp_name = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8",
                                         dir=CONTINUATION_SYMBOLS_FILE.parent,
                                         prefix=".continuation_symbols_", suffix=".tmp",
                                         delete=False) as handle:
            temp_name = handle.name
            handle.write(contents + "\n")
        os.replace(temp_name, CONTINUATION_SYMBOLS_FILE)
    finally:
        if temp_name:
            try: os.unlink(temp_name)
            except OSError: pass


@research_bp.route("/api/continuation/symbols", methods=["GET", "POST"])
def api_continuation_symbols():
    """Saved Continuation watchlist; separate from Paper Trading allocations."""
    with CONTINUATION_SYMBOLS_LOCK:
        if request.method == "GET":
            try:
                with CONTINUATION_SYMBOLS_FILE.open(encoding="utf-8") as handle:
                    document = json.load(handle)
                if not isinstance(document, dict) or not isinstance(document.get("rows"), list):
                    raise ValueError("invalid Continuation symbol file")
                return jsonify({"ok": True, "rows": document["rows"],
                                "saved_at_utc": document.get("saved_at_utc")})
            except FileNotFoundError:
                return jsonify({"ok": True, "rows": [], "saved_at_utc": None})
            except (OSError, UnicodeError, ValueError) as exc:
                return jsonify({"ok": False, "error": str(exc)}), 500
        body = request.get_json(silent=True) or {}
        rows = body.get("rows")
        if not isinstance(rows, list) or len(rows) > 50:
            return jsonify({"ok": False, "error": "Locked rows must be a list of at most 50 rows."}), 400
        try:
            configs = _continuation_portfolio_configs({"symbols": rows}) if rows else []
            saved = []
            for cfg, row in zip(configs, rows):
                entry = {"symbol": cfg["symbol"], "interval": cfg["interval"], "locked": True,
                         "exchange": _continuation_row_exchange(row, cfg["symbol"])}
                # Per-symbol overrides are saved with their row so a re-scan or a
                # browser reset restores the same quantity/exits for that symbol.
                overrides = row.get("overrides")
                if isinstance(overrides, dict) and overrides:
                    entry["overrides"] = copy.deepcopy(overrides)
                saved.append(entry)
            _continuation_symbols_save(saved)
            return jsonify({"ok": True, "rows": saved, "count": len(saved)})
        except (ContinuationError, OSError, TypeError, ValueError) as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400


@research_bp.route("/api/continuation/stop", methods=["POST"])
def api_continuation_stop():
    """Invalidate in-flight work immediately; never wait for Yahoo or a scan."""
    global CONTINUATION_STOP_EPOCH, CONTINUATION_ACTIVE
    with CONTINUATION_STATE_LOCK:
        CONTINUATION_STOP_EPOCH += 1
        CONTINUATION_ACTIVE = None
        CONTINUATION_ACTIVE_MANY.clear()
        epoch = CONTINUATION_STOP_EPOCH
    return jsonify({"ok": True, "stopped": True, "epoch": epoch})


@research_bp.route("/api/continuation/reset", methods=["POST"])
def api_continuation_reset():
    """Stop and atomically clear one context or an explicit Select-all set."""
    global CONTINUATION_STOP_EPOCH, CONTINUATION_ACTIVE
    body = request.get_json(silent=True) or {}
    reset_all = body.get("reset_all") is True
    try:
        # Serialize with scan/LTP commit gates. If their commit wins the lock,
        # reset removes it afterwards; otherwise their epoch check fails closed.
        with CONTINUATION_STATE_LOCK:
            CONTINUATION_STOP_EPOCH += 1
            CONTINUATION_ACTIVE = None
            CONTINUATION_ACTIVE_MANY.clear()
            epoch = CONTINUATION_STOP_EPOCH
            outcome = (CONTINUATION_ENGINE.reset_contexts(body.get("contexts")) if reset_all
                       else CONTINUATION_ENGINE.reset_context(body))
        return jsonify({"ok": True, "reset": True, "reset_all": reset_all, "epoch": epoch,
                        "symbol": str(body.get("symbol") or "").strip().upper(), **outcome})
    except ContinuationError as exc:
        return jsonify({"ok": False, "error": str(exc),
                        "persistence_error": isinstance(exc, ContinuationPersistenceError)}), 500


@research_bp.route("/api/continuation/restore", methods=["POST"])
def api_continuation_restore():
    body = request.get_json(silent=True) or {}
    try:
        result = CONTINUATION_ENGINE.restore(body)
        if result is None:
            return jsonify({"ok": False, "error": "No persisted ledger for these signal settings."})
        result["continuation"]["server_active"] = CONTINUATION_ACTIVE is not None
        response = jsonify({"ok": True, "result": result})
        response.headers["Cache-Control"] = "no-store"
        return response
    except ContinuationError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@research_bp.route("/api/continuation/logic-health", methods=["POST"])
def api_continuation_logic_health():
    body = request.get_json(silent=True) or {}
    return jsonify({"ok": not CONTINUATION_ENGINE.persistence_error,
                    "issues": CONTINUATION_ENGINE.logic_health(context_key(body)),
                    "persistence_error": CONTINUATION_ENGINE.persistence_error})


@research_bp.route("/api/continuation/ltp", methods=["POST"])
def api_continuation_ltp():
    global CONTINUATION_ACTIVE
    # Skip rather than queue a poll while a scan or another quote is active.
    if not CONTINUATION_FETCH_LOCK.acquire(blocking=False):
        return jsonify({"ok": False, "busy": True})
    try:
        body = request.get_json(silent=True) or {}
        with CONTINUATION_STATE_LOCK:
            active = copy.deepcopy(CONTINUATION_ACTIVE) if CONTINUATION_ACTIVE else None
            if active is None or not _continuation_active_matches(active):
                return jsonify({"ok": False, "stopped": True,
                                "error": "Continuation is stopped; run a full scan before LTP trade processing."}), 409
            requested = str(body.get("symbol") or "").strip().upper()
            if requested != active.get("symbol"):
                return jsonify({"ok": False, "error": "LTP symbol differs from the active full-scan symbol."}), 409
            requirements = CONTINUATION_ENGINE.quote_requirements(active["key"])
        if not requirements:
            return jsonify({"ok": False, "error": "No persisted full-scan state; run a full scan first."}), 409
        quote = _continuation_quote(requirements["symbol"], requirements.get("volume_start"))
        with CONTINUATION_STATE_LOCK:
            if not _continuation_active_matches(active):
                return jsonify({"ok": True, **quote, "processed": False, "stopped": True,
                                "changed": False, "reason": "stopped"})
            try:
                outcome = CONTINUATION_ENGINE.tick(active["key"], quote)
            except ContinuationPersistenceError as exc:
                CONTINUATION_ACTIVE = None
                return jsonify({"ok": False, **quote, "error": str(exc), "persistence_error": True}), 500
            except ContinuationError as exc:
                return jsonify({"ok": False, **quote, "error": str(exc)}), 409
            return jsonify({"ok": True, **quote, **outcome})
    finally:
        CONTINUATION_FETCH_LOCK.release()


def _save_in_process_snapshot(result, config):
    """Replace the latest scan snapshot; never an execution queue or broker order."""
    monitor = result.get('in_process') or {'status': 'unavailable', 'signals': []}
    continuation = result.get('continuation') or {}
    snapshot = {
        'schema_version': 1,
        'purpose': 'simulation_snapshot_only_not_for_order_execution',
        'saved_at_utc': datetime.now(timezone.utc).isoformat(),
        'symbol': result.get('symbol') or config.get('symbol'),
        'interval': result.get('interval') or config.get('interval'),
        'period': result.get('period') or config.get('period'),
        'strategy_mode': config.get('strategy_mode', 'simple'),
        'scan_from': result.get('from'), 'scan_to': result.get('to'),
        'in_process': monitor,
        'quote': {'ltp': continuation.get('ltp'), 'symbol': continuation.get('ltp_symbol'),
                  'status': continuation.get('ltp_status'), 'quote_time': None},
        'simulated_open_positions': [
            {k: t.get(k) for k in ('side', 'entry_t', 'entry_px', 'total_qty', 'key', 'reason')}
            for t in result.get('trades', []) if t.get('reason') == 'open (estimate)'
        ],
        'warning': 'Latest scan only; quote time unknown and may be delayed. Not a broker order, fill, position or execution instruction.',
    }
    temp_name = None
    try:
        # Serialize before replacing the prior file; reject non-standard NaN/Infinity.
        contents = json.dumps(snapshot, indent=2, allow_nan=False, ensure_ascii=False)
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=IN_PROCESS_SNAPSHOT_FILE.parent,
                                         prefix='.in_process_', suffix='.tmp', delete=False) as f:
            temp_name = f.name
            f.write(contents + '\n')
        os.replace(temp_name, IN_PROCESS_SNAPSHOT_FILE)
        return {'ok': True, 'path': 'data/research/in_process_snapshot.json',
                'saved_at_utc': snapshot['saved_at_utc'], 'monitor_status': monitor.get('status')}
    except (OSError, TypeError, ValueError) as exc:
        if temp_name:
            try: os.unlink(temp_name)
            except OSError: pass
        print('⚠️ In Process JSON snapshot failed:', exc)
        return {'ok': False, 'error': 'Could not save JSON snapshot; previous file may be stale. Check server terminal.'}


@research_bp.route("/api/continuation/in-process/snapshot", methods=["GET", "DELETE"])
def api_continuation_in_process_snapshot():
    """Read or clear only the non-executable In Process snapshot."""
    if request.method == 'DELETE':
        # Do not clear concurrently with a full scan (which would immediately rewrite it).
        if not CONTINUATION_FETCH_LOCK.acquire(blocking=False):
            return jsonify({'ok': False, 'error': 'A scan or quote request is running; try again when it finishes.'}), 409
        try:
            try:
                IN_PROCESS_SNAPSHOT_FILE.unlink(missing_ok=True)
            except OSError as exc:
                print('⚠️ Could not reset In Process snapshot:', exc)
                return jsonify({'ok': False, 'error': 'Could not reset snapshot; check server terminal.'}), 500
            return jsonify({'ok': True, 'message': 'Snapshot cleared. The next successful full scan will create it again.'})
        finally:
            CONTINUATION_FETCH_LOCK.release()
    try:
        with IN_PROCESS_SNAPSHOT_FILE.open(encoding='utf-8') as f:
            snapshot = json.load(f)
        response = jsonify({'ok': True, 'exists': True, 'snapshot': snapshot})
    except FileNotFoundError:
        response = jsonify({'ok': True, 'exists': False, 'snapshot': None})
    except (OSError, UnicodeError, ValueError) as exc:
        print('⚠️ Could not read In Process snapshot:', exc)
        return jsonify({'ok': False, 'error': 'Could not read JSON snapshot; check server terminal.'}), 500
    response.headers['Cache-Control'] = 'no-store'
    return response


@research_bp.route("/api/continuation/order-preview", methods=["GET", "POST", "DELETE"])
def api_continuation_order_preview():
    """Persistent simulation previews only. This is not an executable broker queue."""
    # Reset also updates paper message history. Always take locks in the same
    # paper -> pending order as the processing tick to avoid a reset/tick race.
    with PAPER_PREVIEW_LOCK, PREVIEW_ORDERS_LOCK:
        try:
            try:
                with PREVIEW_ORDERS_FILE.open(encoding='utf-8') as f:
                    state = json.load(f)
                if not isinstance(state, dict) or state.get('version') != 1 or not isinstance(state.get('messages'), list) or not isinstance(state.get('baselines'), dict):
                    raise ValueError('unexpected preview file format')
            except FileNotFoundError:
                state = {'version': 1, 'messages': [], 'baselines': {}, 'message_order': 'newest_first'}
            # Older files were appended oldest-first. Reverse exactly once in memory;
            # the next successful save atomically persists the migrated ordering.
            if 'message_order' not in state:
                state['messages'].reverse()
                state['message_order'] = 'newest_first'
            elif state['message_order'] != 'newest_first':
                raise ValueError('unknown preview message ordering')
            if request.method == 'GET':
                response = jsonify({'ok': True, 'messages': state['messages'], 'trade_preview_version': 1})
                response.headers['Cache-Control'] = 'no-store'
                return response
            if request.method == 'DELETE':
                # Clear pending AND processed message JSON, audits and dedup IDs.
                # Keep actual paper positions/orders/closed P&L and the enabled
                # preference intact; incrementing generation prevents old
                # processed records from being merged back after this reset.
                paper_state = _paper_preview_load()
                state = {'version': 1, 'messages': [], 'baselines': {},
                         'message_order': 'newest_first'}
                _paper_preview_pending_save(state)
                paper_state['generation'] = int(paper_state.get('generation') or 0) + 1
                for field in ('seen', 'ignored_ids', 'processed_ids', 'processed_messages', 'audit'):
                    paper_state[field] = []
                paper_state['last_tick_processed'] = 0
                _paper_preview_save(paper_state)
                with PROCESSED_ORDERS_LOCK:
                    _processed_orders_save([])
                _paper_preview_summary(paper_state)
                return jsonify({'ok': True, 'processed_reset': True,
                                'paper_state': paper_state})
            body = request.get_json(silent=True) or {}
            context, symbol = body.get('context'), body.get('symbol')
            candidates, open_trades, closed_trades = body.get('candidates'), body.get('open_trades'), body.get('closed_trades')
            if not isinstance(context, str) or not context or len(context) > 50000 or not isinstance(symbol, str) or not symbol or any(not isinstance(v, list) for v in (candidates, open_trades, closed_trades)) or any(len(v) > 10000 for v in (candidates, open_trades, closed_trades)):
                return jsonify({'ok': False, 'error': 'Invalid preview data.'}), 400
            if any(not isinstance(v, dict) for v in candidates + open_trades + closed_trades):
                return jsonify({'ok': False, 'error': 'Invalid preview entries.'}), 400
            process_enabled = body.get('process_enabled') is True
            trades_enabled = body.get('trades_enabled') is True
            trade_session = body.get('trade_session')
            if trades_enabled and (not isinstance(trade_session, str) or not trade_session or len(trade_session) > 200):
                return jsonify({'ok': False, 'error': 'Invalid trades preview session.'}), 400
            reset_trades_baseline = body.get('reset_trades_baseline') is True
            context = hashlib.sha256(context.encode('utf-8')).hexdigest()
            def trade_key(t):
                return json.dumps([symbol, t.get('key'), t.get('side'), t.get('entry_t')], ensure_ascii=False, separators=(',', ':'))
            seen = {m.get('id') for m in state['messages'] if isinstance(m, dict)}
            def add(kind, identity, side, quantity, trigger=None, limit=None, event_time=None,
                    source='process', simulated_price=None, valid=True, invalid_reason=None,
                    entry_kind=None):
                digest = hashlib.sha256(json.dumps([context, kind, identity, trigger, limit, quantity], ensure_ascii=False, sort_keys=True, allow_nan=False).encode()).hexdigest()
                if digest not in seen:
                    state['messages'].insert(0, {
                        'id': digest, 'symbol': symbol, 'action': kind, 'side': side,
                        'quantity': quantity, 'trigger_price': trigger, 'limit_price': limit,
                        'signal_or_exit_time': event_time, 'source': source,
                        'simulated_price': simulated_price, 'simulation_only': True,
                        'valid': bool(valid), 'validity': 'valid' if valid else 'invalid',
                        'invalid_reason': invalid_reason, 'entry_kind': entry_kind,
                    })
                    seen.add(digest)
            for c in candidates if process_enabled else []:
                if c.get('action') not in ('BUY STOP-LIMIT','SELL STOP-LIMIT','BUY MARKET','SELL MARKET') or not c.get('signal_time'):
                    continue
                side = c['action'].split()[0]
                add(c['action'], [symbol, c['signal_time'], side], side, c.get('quantity'), c.get('trigger_price'), None, c['signal_time'])
            if trades_enabled:
                previous_state = state['baselines'].get(context)
                session_changed = isinstance(previous_state, dict) and previous_state.get('session') != trade_session
                # A reload creates a new browser session but must not erase the
                # durable comparison baseline. Only an explicit enable/reset
                # transition requests a fresh first-scan baseline.
                previous = None if reset_trades_baseline else (
                    previous_state.get('open', []) if isinstance(previous_state, dict) else None)
                old = {trade_key(t): t for t in previous if isinstance(t, dict) and t.get('entry_t') and t.get('side')} if isinstance(previous, list) else {}
                current = {trade_key(t): t for t in open_trades if t.get('entry_t') and t.get('side') in ('long', 'short')}
                if isinstance(previous, list):
                    # On reversal, record the observed exit before the new open.
                    # Newest-first storage consequently displays the open above it.
                    for t in closed_trades:
                        key = trade_key(t)
                        if key in old and t.get('exit_t') and t.get('side') in ('long', 'short'):
                            original = old[key]
                            side = 'SELL' if t['side'] == 'long' else 'BUY'
                            entry_kind = original.get('entry_kind') or t.get('entry_kind')
                            baseline = entry_kind == 'backtest_open'
                            add('SIMULATED EXIT', [key, t.get('exit_t')], side, original.get('quantity'),
                                event_time=t.get('exit_t'), source='trades', simulated_price=t.get('exit_px'),
                                valid=not baseline,
                                invalid_reason='adopted Backtest baseline has no JSON-paper entry' if baseline else None,
                                entry_kind=entry_kind)
                    for key, t in current.items():
                        if key not in old:
                            side = 'BUY' if t['side'] == 'long' else 'SELL'
                            entry_kind = t.get('entry_kind')
                            baseline = entry_kind == 'backtest_open'
                            add('SIMULATED OPEN', key, side, t.get('quantity'),
                                event_time=t.get('entry_t'), source='trades', simulated_price=t.get('entry_px'),
                                valid=not baseline,
                                invalid_reason='adopted Backtest baseline is not a new JSON-paper entry' if baseline else None,
                                entry_kind=entry_kind)
                if session_changed and not reset_trades_baseline:
                    # Older browser sessions could overwrite the baseline during
                    # their first scan and miss a genuine flip. Recover only the
                    # transition belonging to the actual Paper position; never
                    # replay unrelated closed history.
                    paper_state = _paper_preview_load()
                    if paper_state.get('enabled'):
                        paper_position = _paper_preview_position(paper_state, symbol)
                        current_trade = next(iter(current.values()), None)
                        paper_order = None
                        if paper_position:
                            paper_order = next((o for o in paper_state.get('orders', [])
                                                if o.get('id') == paper_position.get('entry_order_id') or
                                                o.get('message_id') == paper_position.get('entry_message_id')), None)
                        paper_entry_t = paper_order.get('signal_or_exit_time') if paper_order else None
                        paper_ledger_side = ('long' if paper_position.get('side') == 'BUY' else 'short') if paper_position else None
                        aligned = ((current_trade is None) if not paper_position else
                                   bool(current_trade and current_trade.get('entry_t') == paper_entry_t and
                                        current_trade.get('side') == paper_ledger_side))
                        if not aligned:
                            matched_exit = None
                            exit_allows_open = not paper_position
                            if paper_position and paper_entry_t:
                                matched_exit = next((t for t in closed_trades
                                                     if t.get('entry_t') == paper_entry_t and
                                                     t.get('side') == paper_ledger_side and t.get('exit_t')), None)
                            if matched_exit is not None:
                                key = trade_key(matched_exit)
                                side = 'SELL' if paper_ledger_side == 'long' else 'BUY'
                                entry_kind = matched_exit.get('entry_kind') or (paper_order or {}).get('entry_kind')
                                baseline = entry_kind == 'backtest_open'
                                add('SIMULATED EXIT', [key, matched_exit.get('exit_t')], side,
                                    paper_position.get('quantity'), event_time=matched_exit.get('exit_t'),
                                    source='trades', simulated_price=matched_exit.get('exit_px'),
                                    valid=not baseline,
                                    invalid_reason='adopted Backtest baseline has no JSON-paper entry' if baseline else None,
                                    entry_kind=entry_kind)
                                exit_allows_open = not baseline
                            if current_trade is not None and exit_allows_open:
                                key = trade_key(current_trade)
                                side = 'BUY' if current_trade['side'] == 'long' else 'SELL'
                                entry_kind = current_trade.get('entry_kind')
                                baseline = entry_kind == 'backtest_open'
                                add('SIMULATED OPEN', key, side, current_trade.get('quantity'),
                                    event_time=current_trade.get('entry_t'), source='trades',
                                    simulated_price=current_trade.get('entry_px'), valid=not baseline,
                                    invalid_reason='adopted Backtest baseline is not a new JSON-paper entry' if baseline else None,
                                    entry_kind=entry_kind)
                state['baselines'][context] = {'session': trade_session, 'open': open_trades}
            contents = json.dumps(state, ensure_ascii=False, indent=2, allow_nan=False)
            temp_name = None
            try:
                with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=PREVIEW_ORDERS_FILE.parent, prefix='.preview_', suffix='.tmp', delete=False) as f:
                    temp_name = f.name
                    f.write(contents + '\n')
                os.replace(temp_name, PREVIEW_ORDERS_FILE)
                temp_name = None
            finally:
                if temp_name:
                    try: os.unlink(temp_name)
                    except OSError: pass
            return jsonify({'ok': True, 'count': len(state['messages']),
                            'saved_at_utc': datetime.now(timezone.utc).isoformat()})
        except (OSError, UnicodeError, ValueError, TypeError) as exc:
            print('⚠️ Order preview file error:', exc)
            return jsonify({'ok': False, 'error': 'Preview file could not be read or saved; previous contents were not cleared. Check server terminal.'}), 500


def _paper_preview_empty():
    return {
        'version': 3, 'generation': 0, 'enabled': False, 'symbol': None, 'start_mode': 'new_only',
        'seen': [], 'ignored_ids': [], 'processed_ids': [], 'processed_messages': [],
        'positions': {}, 'position': None, 'orders': [], 'closed': [], 'audit': [],
        'quotes': {}, 'last_ltp': None, 'last_quote_time': None, 'last_quote_received_at': None,
        'last_tick_processed': 0,
    }


def _paper_preview_sync_legacy_position(state):
    """Keep the old single-position response field for saved UI/API compatibility."""
    positions = state.get('positions') or {}
    preferred = positions.get(state.get('symbol'))
    state['position'] = preferred or (next(iter(positions.values())) if len(positions) == 1 else None)
    return state


def _paper_preview_position(state, symbol):
    positions = state.get('positions')
    if isinstance(positions, dict):
        return positions.get(symbol)
    legacy = state.get('position')
    return legacy if legacy and str(legacy.get('symbol') or state.get('symbol')).upper() == symbol else None


def _paper_preview_load():
    try:
        with PAPER_PREVIEW_FILE.open(encoding='utf-8') as f:
            state = json.load(f)
    except FileNotFoundError:
        return _paper_preview_empty()
    if (not isinstance(state, dict) or state.get('version') not in (1, 2, 3) or
            not isinstance(state.get('seen'), list) or not isinstance(state.get('closed'), list) or
            not isinstance(state.get('audit'), list)):
        raise ValueError('invalid paper state')
    # v1 kept every consumed ID in seen and recorded outcomes in audit. Preserve
    # those processed IDs, while allowing an explicit process-existing start to
    # reconsider messages that were merely part of a start-up baseline.
    audit_ids = [a.get('id') for a in state['audit'] if isinstance(a, dict) and a.get('id')]
    processed = list(dict.fromkeys(state.get('processed_ids') or audit_ids))
    processed_messages = state.get('processed_messages') or []
    processed.extend(r.get('id') for r in processed_messages if isinstance(r, dict) and r.get('id'))
    processed = list(dict.fromkeys(processed))
    ignored = state.get('ignored_ids')
    if not isinstance(ignored, list):
        ignored = [mid for mid in state['seen'] if mid not in set(processed)]
    positions = state.get('positions') if isinstance(state.get('positions'), dict) else {}
    if not positions and isinstance(state.get('position'), dict):
        legacy = state['position']
        symbol = str(legacy.get('symbol') or state.get('symbol') or '').strip().upper()
        if symbol:
            positions = {symbol: legacy}
    state.update({
        'version': 3, 'generation': int(state.get('generation') or 0),
        'processed_ids': processed, 'ignored_ids': list(dict.fromkeys(ignored)),
        'processed_messages': processed_messages,
        'orders': state.get('orders') if isinstance(state.get('orders'), list) else [],
        'start_mode': state.get('start_mode') or 'new_only',
        'positions': positions,
        'quotes': state.get('quotes') if isinstance(state.get('quotes'), dict) else {},
        'last_ltp': state.get('last_ltp'), 'last_quote_time': state.get('last_quote_time'),
        'last_quote_received_at': state.get('last_quote_received_at'),
        'last_tick_processed': int(state.get('last_tick_processed') or 0),
    })
    state['seen'] = list(dict.fromkeys(list(state['seen']) + processed + state['ignored_ids']))
    return _paper_preview_sync_legacy_position(state)


def _paper_preview_pending_load():
    try:
        with PREVIEW_ORDERS_FILE.open(encoding='utf-8') as f:
            data = json.load(f)
    except FileNotFoundError:
        return {'version': 1, 'messages': [], 'baselines': {}, 'message_order': 'newest_first'}
    if (not isinstance(data, dict) or data.get('version') != 1 or
            not isinstance(data.get('messages'), list) or not isinstance(data.get('baselines'), dict)):
        raise ValueError('invalid preview messages')
    if 'message_order' not in data:
        data['messages'].reverse()
        data['message_order'] = 'newest_first'
    elif data['message_order'] != 'newest_first':
        raise ValueError('unknown message order')
    return data


def _paper_preview_messages():
    data = _paper_preview_pending_load()
    # Processing is oldest-first; storage and the JSON viewer are newest-first.
    return list(reversed(data['messages']))


def _paper_atomic_json_save(path, payload, prefix):
    contents = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False)
    name = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                         prefix=prefix, suffix='.tmp', delete=False) as f:
            name = f.name
            f.write(contents + '\n')
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, path)
        name = None
    finally:
        if name:
            try: os.unlink(name)
            except OSError: pass


def _paper_preview_save(state):
    _paper_atomic_json_save(PAPER_PREVIEW_FILE, state, '.paper_preview_')


def _paper_preview_pending_save(state):
    _paper_atomic_json_save(PREVIEW_ORDERS_FILE, state, '.preview_')


def _processed_orders_load():
    try:
        with PROCESSED_ORDERS_FILE.open(encoding='utf-8') as f:
            data = json.load(f)
    except FileNotFoundError:
        return {'schema_version': 2, 'orders': []}
    if not isinstance(data, dict) or not isinstance(data.get('orders'), list):
        raise ValueError('invalid processed order list')
    return data


def _processed_orders_save(records):
    payload = {
        'schema_version': 2,
        'purpose': 'continuation_json_paper_processed_messages',
        'simulation_only': True,
        'updated_at_utc': datetime.now(timezone.utc).isoformat(),
        'orders': records,
        'warning': 'Paper-only JSON consumer results. Not broker orders, confirmations or positions.',
    }
    _paper_atomic_json_save(PROCESSED_ORDERS_FILE, payload, '.processed_orders_')


def _paper_preview_merge_processed(state):
    """Merge the processed file so recovery never relies on only one JSON file."""
    with PROCESSED_ORDERS_LOCK:
        document = _processed_orders_load()
    records = list(state['processed_messages'])
    known = {r.get('id') for r in records if isinstance(r, dict)}
    generation = int(state.get('generation') or 0)
    for record in document['orders']:
        # A reset starts a new generation. If clearing the second file was
        # interrupted, old processed records must never resurrect cleared state.
        if not isinstance(record, dict) or int(record.get('generation') or 0) != generation:
            continue
        if record.get('id') and record['id'] not in known:
            records.append(copy.deepcopy(record))
            known.add(record['id'])
    records.sort(key=lambda r: str(r.get('processed_at_utc') or ''), reverse=True)
    state['processed_messages'] = records
    state['processed_ids'] = list(dict.fromkeys(list(state['processed_ids']) + list(known)))
    state['seen'] = list(dict.fromkeys(list(state['seen']) + list(known)))


def _paper_preview_summary(state):
    unrealized = 0.0
    for symbol, position in (state.get('positions') or {}).items():
        quote = (state.get('quotes') or {}).get(symbol) or {}
        ltp = quote.get('ltp', position.get('ltp'))
        if isinstance(ltp, (int, float)) and math.isfinite(ltp) and ltp > 0:
            position['ltp'] = ltp
            direction = 1 if position['side'] == 'BUY' else -1
            pnl = (ltp - position['entry_price']) * position['quantity'] * direction
            unrealized += pnl
            position['unrealized_pnl'] = round(pnl, 4)
            notional = position['entry_price'] * position['quantity']
            position['unrealized_pct'] = round(pnl / notional * 100, 6) if notional else 0.0
        else:
            position['unrealized_pnl'] = None
            position['unrealized_pct'] = None
    realized = sum(float(t.get('pnl') or 0) for t in state['closed'])
    orders = state['orders']
    state['summary'] = {
        'open_positions': len(state.get('positions') or {}),
        'unrealized_pnl': round(unrealized, 4),
        'realized_pnl': round(realized, 4),
        'filled_orders': sum(1 for o in orders if o.get('status') == 'FILLED'),
        'open_orders': sum(1 for o in orders if o.get('status') == 'OPEN'),
        'processed_messages': len(state['processed_messages']),
    }
    return _paper_preview_sync_legacy_position(state)


def _paper_preview_process_message(state, message, price, now, quote_time):
    """Consume exactly one same-symbol message at this tick's LTP."""
    mid = message['id']
    if message.get('valid') is False or message.get('validity') == 'invalid':
        # Invalid baseline metadata is an audit record, never a paper order.
        # Do not inspect or mutate the position and never invent a zero-P&L close.
        reason = message.get('invalid_reason') or 'message marked invalid by its producer'
        outcome = 'skipped: invalid JSON message; no paper position or order processed · ' + str(reason)
        state['processed_ids'] = list(dict.fromkeys(list(state['processed_ids']) + [mid]))
        state['seen'] = list(dict.fromkeys(list(state['seen']) + [mid]))
        state['processed_messages'].insert(0, {
            **copy.deepcopy(message), 'processed_at_utc': now, 'outcome': outcome,
            'generation': state.get('generation', 0), 'order_id': None,
            'order_status': 'SKIPPED', 'fill_price': None, 'fill_time_utc': None,
            'fill_quote_time': None,
        })
        state['audit'].insert(0, {'id': mid, 'outcome': outcome,
                                  'processed_at_utc': now, 'order_id': None})
        return
    action, side = message.get('action'), message.get('side')
    symbol = str(message.get('symbol') or '').strip().upper()
    qty = message.get('quantity')
    order = {
        'id': 'JP' + mid[:20].upper(), 'message_id': mid, 'symbol': symbol,
        'action': action, 'side': side, 'quantity': qty, 'signal_quantity': qty,
        'order_type': 'MARKET', 'status': 'REJECTED', 'fill_price': None, 'ltp': price,
        'signal_or_exit_time': message.get('signal_or_exit_time'),
        'signal_simulated_price': message.get('simulated_price'),
        'created_at_utc': now, 'fill_time_utc': None, 'fill_quote_time': quote_time,
    }
    outcome = 'rejected: unsupported preview message'
    valid_qty = (not isinstance(qty, bool) and isinstance(qty, (int, float)) and
                 math.isfinite(qty) and qty > 0)
    if not symbol:
        outcome = 'rejected: message symbol is missing'
    elif message.get('source') != 'trades' or message.get('simulation_only') is not True:
        outcome = 'rejected: not a simulated Trades preview'
    elif action == 'SIMULATED OPEN':
        if _paper_preview_position(state, symbol):
            outcome = 'rejected: position already open for ' + symbol
        elif side not in ('BUY', 'SELL') or not valid_qty:
            outcome = 'rejected: invalid side or quantity'
        else:
            order.update(status='FILLED', fill_price=price, fill_time_utc=now)
            state['positions'][symbol] = {
                'symbol': symbol, 'side': side, 'quantity': qty,
                'entry_price': price, 'entry_time_utc': now, 'entry_quote_time': quote_time,
                'entry_message_id': mid, 'entry_order_id': order['id'], 'ltp': price,
            }
            _paper_preview_sync_legacy_position(state)
            outcome = 'filled: paper position opened'
    elif action == 'SIMULATED EXIT':
        position = _paper_preview_position(state, symbol)
        if not position:
            outcome = 'rejected: no paper position'
        elif side != ('SELL' if position['side'] == 'BUY' else 'BUY'):
            outcome = 'rejected: exit side does not match position'
        else:
            # An exit closes the whole actual preview position, not a partial or
            # newly recalculated quantity from a later Backtest.
            order['quantity'] = position['quantity']
            order.update(status='FILLED', fill_price=price, fill_time_utc=now)
            pnl = (price - position['entry_price']) * position['quantity'] * (1 if position['side'] == 'BUY' else -1)
            state['closed'].insert(0, {
                **position, 'exit_price': price, 'exit_time_utc': now,
                'exit_quote_time': quote_time, 'exit_message_id': mid,
                'exit_order_id': order['id'], 'pnl': round(pnl, 4),
            })
            state['positions'].pop(symbol, None)
            _paper_preview_sync_legacy_position(state)
            outcome = 'filled: paper position closed'
    order['outcome'] = outcome
    state['orders'].insert(0, order)
    state['closed'] = state['closed']
    state['processed_ids'].append(mid)
    state['processed_ids'] = list(dict.fromkeys(state['processed_ids']))
    state['seen'] = list(dict.fromkeys(list(state['seen']) + [mid]))
    record = {
        **copy.deepcopy(message), 'processed_at_utc': now, 'outcome': outcome,
        'generation': state.get('generation', 0),
        'order_id': order['id'], 'order_status': order['status'],
        'fill_price': order['fill_price'], 'fill_time_utc': order['fill_time_utc'],
        'fill_quote_time': quote_time,
    }
    state['processed_messages'].insert(0, record)
    state['audit'].insert(0, {'id': mid, 'outcome': outcome, 'processed_at_utc': now,
                              'order_id': order['id']})


@research_bp.route('/api/continuation/paper-preview', methods=['GET', 'POST'])
def api_continuation_paper_preview():
    """Independent JSON-to-paper consumer. Never performs broker operations."""
    with PAPER_PREVIEW_LOCK:
        try:
            state = _paper_preview_load()
            if request.method == 'GET':
                _paper_preview_summary(state)
                r = jsonify({'ok': True, 'state': state}); r.headers['Cache-Control'] = 'no-store'; return r
            body = request.get_json(silent=True) or {}
            operation = body.get('operation')
            tick_timing = None  # Response-only stage timing; never persisted as a fill.
            if operation == 'reset':
                # Clear only this JSON-paper simulation. Pending preview messages,
                # the persistent LTP ledger and Paper Trading are separate files.
                previous_generation = int(state.get('generation') or 0)
                state = _paper_preview_empty()
                state['generation'] = previous_generation + 1
                _paper_preview_save(state)
                with PROCESSED_ORDERS_LOCK:
                    _processed_orders_save([])
            elif operation == 'stop':
                state['enabled'] = False
                state['last_tick_processed'] = 0
                _paper_preview_save(state)
            elif operation == 'start':
                raw_symbol = body.get('symbol')
                symbol = str(raw_symbol or state.get('symbol') or '').strip().upper()
                if len(symbol) > 100 or any(ch.isspace() for ch in symbol):
                    return jsonify({'ok': False, 'error': 'Invalid optional primary symbol.'}), 400
                start_mode = body.get('start_mode', 'new_only')
                if start_mode not in ('new_only', 'process_existing'):
                    return jsonify({'ok': False, 'error': 'Choose Only new signals or Process existing signals.'}), 400
                if state.get('enabled'):
                    return jsonify({'ok': False, 'error': 'Paper preview is already running; stop it before restarting.'}), 409
                _paper_preview_merge_processed(state)
                with PREVIEW_ORDERS_LOCK:
                    messages = _paper_preview_messages()
                if any(not isinstance(m, dict) or not isinstance(m.get('id'), str) or not m['id'] for m in messages):
                    raise ValueError('preview message missing an ID')
                ignored = set() if start_mode == 'process_existing' else set(state['ignored_ids'])
                if start_mode == 'new_only':
                    ignored.update(m['id'] for m in messages)
                state.update(enabled=True, symbol=symbol or None, start_mode=start_mode,
                             ignored_ids=list(ignored), last_tick_processed=0)
                state['seen'] = list(dict.fromkeys(list(state['seen']) + list(ignored) + list(state['processed_ids'])))
                _paper_preview_save(state)
            elif operation == 'tick':
                processed_this_tick = []
                if not state.get('enabled'):
                    return jsonify({'ok': False, 'error': 'Paper preview is stopped.'}), 409
                raw_quotes = body.get('quotes')
                if raw_quotes is None:
                    raw_quotes = {str(body.get('symbol') or state.get('symbol') or '').strip().upper(): {
                        'ltp': body.get('ltp'), 'quote_time': body.get('quote_time'),
                        'quote_received_at': body.get('quote_received_at'),
                    }}
                if not isinstance(raw_quotes, dict):
                    return jsonify({'ok': False, 'error': 'Quotes must be keyed by symbol; no messages were consumed.'}), 400
                now = datetime.now(timezone.utc).isoformat()
                valid_quotes = {}
                for raw_symbol, raw_quote in raw_quotes.items():
                    symbol = str(raw_symbol or '').strip().upper()
                    quote = raw_quote if isinstance(raw_quote, dict) else {'ltp': raw_quote}
                    price = quote.get('ltp')
                    if (not symbol or quote.get('ltp_status') not in (None, 'ok') or
                            isinstance(price, bool) or not isinstance(price, (int, float)) or
                            not math.isfinite(price) or price <= 0):
                        continue  # Never fill this symbol at another symbol's price.
                    valid_quotes[symbol] = {
                        **copy.deepcopy(quote), 'ltp': price,
                        'quote_time': quote.get('quote_time') if isinstance(quote.get('quote_time'), str) else None,
                        'quote_received_at': quote.get('quote_received_at') if isinstance(quote.get('quote_received_at'), str) else now,
                    }
                if not valid_quotes:
                    return jsonify({'ok': False, 'error': 'A positive same-symbol quote is required; no messages were consumed.'}), 400
                primary = valid_quotes.get(state.get('symbol')) or next(iter(valid_quotes.values()))
                state.update(last_ltp=primary['ltp'], last_quote_time=primary['quote_time'],
                             last_quote_received_at=primary['quote_received_at'], last_tick_processed=0)
                state['quotes'].update(valid_quotes)
                for symbol, position in state['positions'].items():
                    if symbol in valid_quotes:
                        position['ltp'] = valid_quotes[symbol]['ltp']
                _paper_preview_merge_processed(state)
                audit_by_id = {a.get('id'): a for a in state['audit'] if isinstance(a, dict)}
                orders_by_message = {o.get('message_id'): o for o in state['orders'] if isinstance(o, dict)}
                with PREVIEW_ORDERS_LOCK:
                    pending = _paper_preview_pending_load()
                    messages = list(reversed(pending['messages']))
                    if any(not isinstance(m, dict) or not isinstance(m.get('id'), str) or not m['id'] for m in messages):
                        raise ValueError('preview message missing an ID')
                    ignored = set(state['ignored_ids'])
                    processed = set(state['processed_ids'])
                    recorded = {r.get('id') for r in state['processed_messages'] if isinstance(r, dict)}
                    for message in messages:
                        mid = message['id']
                        if mid in processed:
                            # Recover an interrupted queue move without filling again.
                            if mid not in recorded:
                                audit = audit_by_id.get(mid) or {}
                                order = orders_by_message.get(mid) or {}
                                state['processed_messages'].insert(0, {
                                    **copy.deepcopy(message),
                                    'generation': state.get('generation', 0),
                                    'processed_at_utc': audit.get('processed_at_utc') or now,
                                    'outcome': (audit.get('outcome') or 'previously processed') + ' · queue move recovered',
                                    'order_id': audit.get('order_id') or order.get('id'),
                                    'order_status': order.get('status'),
                                    'fill_price': order.get('fill_price'),
                                    'fill_time_utc': order.get('fill_time_utc'),
                                    'fill_quote_time': order.get('fill_quote_time'),
                                })
                                recorded.add(mid)
                            state['last_tick_processed'] += 1
                            continue
                        symbol = str(message.get('symbol') or '').strip().upper()
                        quote = valid_quotes.get(symbol)
                        if mid in ignored or quote is None:
                            continue  # Backlog or a symbol without a fresh same-symbol quote.
                        _paper_preview_process_message(state, message, quote['ltp'], now,
                                                       quote['quote_time'])
                        processed_this_tick.append(copy.deepcopy(state['processed_messages'][0]))
                        processed.add(mid)
                        recorded.add(mid)
                        state['last_tick_processed'] += 1
                    _paper_preview_summary(state)
                    # Save IDs and outcomes first. If either later write fails, the
                    # next tick finishes the move but cannot duplicate a fill.
                    _paper_preview_save(state)
                    with PROCESSED_ORDERS_LOCK:
                        _processed_orders_save(state['processed_messages'])
                    pending['messages'] = [m for m in pending['messages']
                                           if isinstance(m, dict) and m.get('id') not in recorded]
                    _paper_preview_pending_save(pending)
                    processed_times = [r.get('processed_at_utc') for r in processed_this_tick if r.get('processed_at_utc')]
                    fill_times = [r.get('fill_time_utc') for r in processed_this_tick if r.get('fill_time_utc')]
                    tick_timing = {
                        'processed_count': len(processed_this_tick),
                        'filled_count': len(fill_times),
                        'processed_at_utc': max(processed_times) if processed_times else None,
                        'fill_time_utc': max(fill_times) if fill_times else None,
                        'message_ids': [r.get('id') for r in processed_this_tick if r.get('id')],
                    }
            else:
                return jsonify({'ok': False, 'error': 'Unknown operation.'}), 400
            _paper_preview_summary(state)
            return jsonify({'ok': True, 'state': state, 'tick_timing': tick_timing})
        except (OSError, ValueError, TypeError, KeyError) as exc:
            print('⚠️ Continuation paper preview error:', exc)
            return jsonify({'ok': False, 'error': 'Paper preview persistence failed; simulated state may have been saved. Retry the tick to recover the queue; IDs prevent duplicate fills. No broker action occurred.'}), 500


@research_bp.route("/api/continuation/processed-orders", methods=["GET"])
def api_continuation_processed_orders():
    """Read processed JSON-paper messages; these are not broker confirmations."""
    try:
        with PROCESSED_ORDERS_LOCK:
            document = _processed_orders_load()
            if not PROCESSED_ORDERS_FILE.exists():
                _processed_orders_save(document['orders'])
                document = _processed_orders_load()
        response = jsonify({'ok': True, 'data': document})
        response.headers['Cache-Control'] = 'no-store'
        return response
    except (OSError, UnicodeError, ValueError) as exc:
        print('⚠️ Could not initialize/read processed order list:', exc)
        return jsonify({'ok': False, 'error': 'Could not initialize or read processed order list; check server terminal.'}), 500


@research_bp.route("/api/backtest/run", methods=["POST"])
@research_bp.route("/api/continuation/run", methods=["POST"])
def api_backtest_run():
    global CONTINUATION_ACTIVE
    if request.path.endswith("/continuation/run"):
        request_body = request.get_json(silent=True) or {}
        # One-shot workflow commands are not strategy settings. Keep them out of
        # the durable context/config so applied-settings comparisons remain stable.
        body = {k: v for k, v in request_body.items()
                if k not in ("resync_persistent", "resync_reason")}
        key = context_key(body)
        with CONTINUATION_FETCH_LOCK:
            with CONTINUATION_STATE_LOCK:
                active = {"epoch": CONTINUATION_STOP_EPOCH, "key": key,
                          "symbol": str(body.get("symbol") or "").strip().upper(),
                          "resync": request_body.get("resync_persistent") is True,
                          "resync_reason": request_body.get("resync_reason")}
                CONTINUATION_ACTIVE = dict(active)
            return _api_backtest_run_impl(body, active)
    return _api_backtest_run_impl()


# ── One-pass quote prefetch for portfolio scans ────────────────────────────
# Candles were batched first; the scan still spent a second sequential pass on
# quotes (one 1m download per symbol). This collects the same timestamped 1m
# quotes in one request and keeps the single-symbol path for anything missing.


def _continuation_prefetch_quotes(configs, requirements):
    """Batch the scan's own quote fetch; returns {symbol: raw quote dict}."""
    symbols, volume_starts = [], {}
    for cfg in configs:
        symbol = str(cfg.get("symbol") or "")
        if not symbol or symbol in symbols:
            continue
        symbols.append(symbol)
        start = (requirements.get(symbol) or {}).get("volume_start")
        if start:
            volume_starts[symbol] = start
    if not symbols:
        return {}
    from research_data import get_live_quotes
    try:
        return get_live_quotes(symbols, volume_starts=volume_starts, preserve_precision=True) or {}
    except Exception as exc:
        print(f"⚠️ batched quote prefetch failed: {exc}")
        return {}


# ── Shared one-pass candle prefetch for portfolio scans ────────────────────
# A portfolio scan used to fetch one symbol at a time: 31 symbols meant 31
# sequential Yahoo round trips (~8 minutes for 1m/5d). Yahoo accepts a single
# multi-symbol request, so the scan now fetches every active symbol in one call
# and hands each backtest a DataFrame. Nothing is skipped: any symbol that the
# batch could not satisfy is retried individually below before the run starts.
_CANDLE_CACHE = {}          # (symbol, interval, period) -> (fetched_at, rows)
_CANDLE_CACHE_TTL = 45      # fresh enough for a 5-minute scan, stale enough to avoid refetching in one pass
_CANDLE_CACHE_MAX = 400


def _candle_cache_get(symbol, interval, period):
    entry = _CANDLE_CACHE.get((symbol, interval, period))
    if not entry:
        return None
    fetched_at, rows = entry
    if time.time() - fetched_at > _CANDLE_CACHE_TTL:
        _CANDLE_CACHE.pop((symbol, interval, period), None)
        return None
    return rows


def _candle_cache_put(symbol, interval, period, rows):
    if len(_CANDLE_CACHE) >= _CANDLE_CACHE_MAX:
        oldest = min(_CANDLE_CACHE.items(), key=lambda kv: kv[1][0])
        _CANDLE_CACHE.pop(oldest[0], None)
    _CANDLE_CACHE[(symbol, interval, period)] = (time.time(), rows)


def _continuation_prefetch_candles(rows):
    """Fetch candle history for every symbol once, grouped by interval+period.

    Returns ({(symbol, interval): DataFrame}, report). The report is surfaced in
    the scan response and the progress route so a symbol that could only be
    fetched individually, or not at all, is visible instead of silent.
    """
    import math
    groups = {}
    for row in rows:
        symbol = str(row.get("symbol") or "")
        interval = str(row.get("interval") or "1h")
        period = str(row.get("period") or "")
        if not symbol:
            continue
        groups.setdefault((interval, period), []).append(symbol)
    frames, report = {}, {"batch": 0, "retry": 0, "cache": 0, "missing": []}
    for (interval, period), symbols in groups.items():
        remaining = []
        for symbol in symbols:
            cached = _candle_cache_get(symbol, interval, period)
            if cached:
                frames[(symbol, interval)] = cached
                report["cache"] += 1
            else:
                remaining.append(symbol)
        if not remaining:
            continue
        fetched = {}
        if len(remaining) > 1:
            try:
                batch = download_batch(remaining, interval=interval, period=period)
                fetched.update({symbol: value for symbol, value in (batch or {}).items()
                                if value and len(value) >= 40})
                report["batch"] += len(fetched)
            except Exception as exc:
                print(f"⚠️ basket download failed for {len(remaining)} symbol(s): {exc}")
        for symbol in remaining:
            data = fetched.get(symbol)
            if not data:
                # Never drop a symbol: retry it on its own and let the run report it.
                try:
                    data = download(symbol, interval=interval, period=period)
                except Exception as exc:
                    print(f"⚠️ download({symbol}) failed: {exc}")
                    data = []
                if data and len(data) >= 40:
                    report["retry"] += 1
            if data and len(data) >= 40:
                frames[(symbol, interval)] = data
                _candle_cache_put(symbol, interval, period, data)
            else:
                report["missing"].append(symbol)
    converted = {}
    for (symbol, interval), candles in list(frames.items()):
        try:
            converted[(symbol, interval)] = backtest._to_ist(candles_to_df(candles))
        except Exception as exc:
            print(f"⚠️ candle frame for {symbol} {interval} failed: {exc}")
            report["missing"].append(symbol)
    return converted, report


def _api_backtest_run_impl(body=None, continuation_active=None, df_override=None, raw_quote=None):
    global CONTINUATION_ACTIVE
    continuation_request = continuation_active is not None
    body = body if body is not None else (request.get_json(silent=True) or {})
    try:
        res = backtest.run(
            symbol            = body.get("symbol", "HAL.NS"),
            interval          = body.get("interval", "1h"),
            period            = body.get("period", "6mo"),
            df_override       = df_override,
            indicators        = body.get("indicators", {"wt": True}),
            params            = body.get("params", {}),
            capital           = float(body.get("capital", 100000)),
            position_pct      = float(body.get("position_pct", 100)),
            position_amount   = float(body.get("position_amount", 5000)),
            fixed_qty         = int(body.get("fixed_qty", 1)),
            sizing_mode       = body.get("sizing_mode", "fixed"),
            commission_pct    = float(body.get("commission_pct", 0.05)),
            slippage_pct      = float(body.get("slippage_pct", 0.02)),
            buffer_pts        = float(body.get("buffer_pts", 0.01)),
            wait_bars         = int(body.get("wait_bars", 20)),
            profit_target_pct = float(body.get("profit_target_pct", 5)),
            profit_target_mode = body.get("profit_target_mode", "pct"),
            profit_target_value = float(body.get("profit_target_value",
                                                  body.get("profit_target_pct", 1))),
            stop_loss_pct     = float(body.get("stop_loss_pct", 2)),
            exit_on_opposite  = bool(body.get("exit_on_opposite", True)),
            side_mode         = body.get("side_mode", "both"),
            logic             = body.get("logic", "any"),
            match_window      = int(body.get("match_window", 5)),
            st_entry_mode     = body.get("st_entry_mode", "strict"),
            st_exit_mode      = body.get("st_exit_mode",  "strict"),
            st_reentry_mode   = body.get("st_reentry_mode", "standard"),
            wt_pending_rule   = body.get("wt_pending_rule", "every"),
            fno_mode          = body.get("fno_mode", "none"),
            fno_list          = set(sheets.read_symbols(body.get("sheet_name", "Stock Price Scraper"), body.get("fno_sheet", "F&O_input"))) if body.get("fno_mode") == "sheet" else None,
            strategy_mode     = body.get("strategy_mode", "simple"),
            multiplier_type   = body.get("multiplier_type", "martingale"),
            base_qty          = int(body.get("base_qty", 1)),
            max_levels        = int(body.get("max_levels", 5)),
            recovery_enabled         = bool(body.get("recovery_enabled", False)),
            recovery_cumulative      = bool(body.get("recovery_cumulative", False)),
            recovery_buffer_amount   = float(body.get("recovery_buffer_amount", 20.0)),
            recovery_trail_enabled   = bool(body.get("recovery_trail_enabled", False)),
            recovery_trail_premium   = float(body.get("recovery_trail_premium", 40.0)),
            recovery_trail_step      = float(body.get("recovery_trail_step", 5.0)),
            trailing_enabled         = bool(body.get("trailing_enabled", False)),
            trailing_start_pct       = float(body.get("trailing_start_pct", 3.0)),
            trailing_step_pct        = float(body.get("trailing_step_pct", 2.0)),
            trailing_tighten_enabled = bool(body.get("trailing_tighten_enabled", False)),
            trailing_tighten_at      = float(body.get("trailing_tighten_at", 9.0)),
            trailing_tighten_step    = float(body.get("trailing_tighten_step", 1.0)),
            wt_filter_enabled = bool(body.get("wt_filter_enabled", False)),
            wt_buy_max        = float(body.get("wt_buy_max", -40.0)),
            wt_sell_min       = float(body.get("wt_sell_min", 40.0)),
            htf_filter_enabled = bool(body.get("htf_filter_enabled", False)),
            rsi_filter_enabled = bool(body.get("rsi_filter_enabled", False)),
            rsi_period         = int(body.get("rsi_period", 14)),
            vol_filter_enabled = bool(body.get("vol_filter_enabled", False)),
            vol_mult           = float(body.get("vol_mult", 1.5)),
            vol_lookback       = int(body.get("vol_lookback", 20)),
            include_in_process = continuation_request,
        )
        if res.get("ok"):
            if continuation_request:
                monitor = res.get("in_process") or {}
                volume_start = monitor.get("forming_bar_t") if body.get("vol_filter_enabled") else None
                # Do not start another Yahoo request after Stop while a scan was
                # returning. All remaining network work also precedes the commit gate.
                with CONTINUATION_STATE_LOCK:
                    if continuation_active is None or not _continuation_active_matches(continuation_active):
                        return jsonify({"ok": False, "stopped": True,
                                        "error": "Scan stopped; its recalculated result was not committed."}), 409
                quote = (_continuation_quote_from_raw(body.get("symbol", "HAL.NS"), raw_quote)
                         if raw_quote else _continuation_quote(body.get("symbol", "HAL.NS"), volume_start))
                with CONTINUATION_STATE_LOCK:
                    if continuation_active is None or not _continuation_active_matches(continuation_active):
                        return jsonify({"ok": False, "stopped": True,
                                        "error": "Scan stopped; its recalculated result was not committed."}), 409
                    try:
                        res = CONTINUATION_ENGINE.reconcile(
                            res, body,
                            resync=bool((continuation_active or {}).get("resync")),
                            resync_reason=(continuation_active or {}).get("resync_reason") or "manual")
                        # The scan's own fresh quote is a processing tick too.
                        # Do not merely display an already-crossed level and then
                        # let the monitor expire before the first browser poll.
                        if ltp_supported(body):
                            scan_tick = CONTINUATION_ENGINE.tick(continuation_active["key"], quote)
                            res = scan_tick["data"]
                            res["continuation"]["scan_tick"] = {
                                key: scan_tick.get(key) for key in
                                ("processed", "changed", "duplicate", "reason", "monitor_stale")
                                if key in scan_tick
                            }
                    except ContinuationPersistenceError as exc:
                        _clear_continuation_active(continuation_active)
                        return jsonify({"ok": False, "error": str(exc), "persistence_error": True}), 500
                    res["continuation"].update(quote)
                    res["continuation"]["server_active"] = True
                    res["continuation"]["stop_epoch"] = continuation_active["epoch"]
                    res["continuation"]["in_process_json"] = _save_in_process_snapshot(res, body)
            else:
                LAST_BACKTEST_CACHE.update({"data": res, "ts": time.time()})
        elif continuation_request:
            with CONTINUATION_STATE_LOCK:
                if continuation_active is not None and _continuation_active_matches(continuation_active):
                    _clear_continuation_active(continuation_active)
        return jsonify(res)
    except Exception as e:
        if continuation_request:
            with CONTINUATION_STATE_LOCK:
                if continuation_active is not None and _continuation_active_matches(continuation_active):
                    _clear_continuation_active(continuation_active)
        import traceback; traceback.print_exc()
        return jsonify({"ok": False, "error": str(e)})


@research_bp.route("/api/continuation/portfolio/restore", methods=["POST"])
def api_continuation_portfolio_restore():
    body = request.get_json(silent=True) or {}
    try:
        configs = _continuation_portfolio_configs(body)
        results = []
        with CONTINUATION_STATE_LOCK:
            for cfg in configs:
                key = context_key(cfg)
                data = CONTINUATION_ENGINE.restore(cfg)
                active = CONTINUATION_ACTIVE_MANY.get(key)
                if data:
                    data["continuation"]["server_active"] = bool(
                        active and active.get("epoch") == CONTINUATION_STOP_EPOCH)
                results.append({"key": key, "symbol": cfg["symbol"],
                                "interval": cfg["interval"], "ok": data is not None,
                                "data": data,
                                "error": None if data else "No persisted ledger for this symbol/timeframe."})
        response = jsonify({"ok": True, "results": results})
        response.headers["Cache-Control"] = "no-store"
        return response
    except ContinuationError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@research_bp.route("/api/continuation/portfolio/run", methods=["POST"])
def api_continuation_portfolio_run():
    """Run independent symbol+TF ledgers sequentially with shared strategy rules."""
    body = request.get_json(silent=True) or {}
    try:
        configs = _continuation_portfolio_configs(body)
    except ContinuationError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    results = []
    started = time.time()
    # One multi-symbol fetch instead of one request per symbol. This is the
    # difference between ~8 minutes and well under a minute for 31 1m symbols.
    frames, prefetch = _continuation_prefetch_candles(configs)
    # Same idea for the scan's own quote: one multi-symbol 1m request instead of
    # one per symbol. Symbols the batch could not quote fall back individually.
    requirements, quote_frames = {}, {}
    for cfg in configs:
        try:
            requirements[cfg["symbol"]] = CONTINUATION_ENGINE.quote_requirements(
                context_key(cfg)) or {}
        except Exception:
            requirements[cfg["symbol"]] = {}
    if requirements:
        quote_frames = _continuation_prefetch_quotes(configs, requirements)
    prefetch = dict(prefetch)
    prefetch["quotes"] = len(quote_frames)
    with CONTINUATION_STATE_LOCK:
        CONTINUATION_PORTFOLIO_PROGRESS.clear()
        CONTINUATION_PORTFOLIO_PROGRESS.update({
            "busy": True, "started": started, "requested": len(configs),
            "done": 0, "failed": 0, "current": None, "current_symbol": None,
            "resync": body.get("resync_persistent") is True,
            "total_seconds": None, "last_seconds": None,
            "prefetch": prefetch,
        })
    with CONTINUATION_FETCH_LOCK:
        with CONTINUATION_STATE_LOCK:
            start_epoch = CONTINUATION_STOP_EPOCH
        for position, cfg in enumerate(configs, start=1):
            with CONTINUATION_STATE_LOCK:
                CONTINUATION_PORTFOLIO_PROGRESS.update({
                    "current": position, "current_symbol": cfg["symbol"],
                    "current_interval": cfg["interval"], "elapsed": time.time() - started,
                })
            key = context_key(cfg)
            with CONTINUATION_STATE_LOCK:
                if start_epoch != CONTINUATION_STOP_EPOCH:
                    results.append({"key": key, "symbol": cfg["symbol"],
                                    "interval": cfg["interval"], "ok": False,
                                    "stopped": True, "error": "Stopped before this symbol ran."})
                    continue
                active = {"epoch": start_epoch, "key": key,
                          "symbol": cfg["symbol"], "interval": cfg["interval"],
                          "portfolio": True,
                          "resync": body.get("resync_persistent") is True,
                          "resync_reason": body.get("resync_reason")}
                CONTINUATION_ACTIVE_MANY[key] = dict(active)
            response = _api_backtest_run_impl(
                cfg, active, df_override=frames.get((cfg["symbol"], cfg["interval"])),
                raw_quote=quote_frames.get(cfg["symbol"]))
            payload = response.get_json()
            item = {"key": key, "symbol": cfg["symbol"], "interval": cfg["interval"],
                    "ok": bool(payload and payload.get("ok")), "data": payload,
                    "stopped": bool(payload and payload.get("stopped")),
                    "error": None if payload and payload.get("ok") else (payload or {}).get("error")}
            results.append(item)
            with CONTINUATION_STATE_LOCK:
                CONTINUATION_PORTFOLIO_PROGRESS.update({
                    "done": position,
                    "failed": sum(1 for entry in results if not entry.get("ok")),
                    "elapsed": time.time() - started,
                })
    finished = time.time()
    seconds = round(finished - started, 2)
    with CONTINUATION_STATE_LOCK:
        CONTINUATION_PORTFOLIO_PROGRESS.update({
            "busy": False, "done": len(results), "current": None, "current_symbol": None,
            "finished": finished, "total_seconds": seconds, "last_seconds": seconds,
            "failed": sum(1 for item in results if not item.get("ok")),
            "prefetch": prefetch,
        })
    return jsonify({"ok": any(item["ok"] for item in results), "results": results,
                    "completed": sum(1 for item in results if item.get("data") is not None),
                    "requested": len(configs), "seconds": seconds,
                    "prefetch": prefetch})


@research_bp.route("/api/continuation/portfolio/progress", methods=["GET"])
def api_continuation_portfolio_progress():
    """Progress and timing for the running or most recent portfolio scan."""
    with CONTINUATION_STATE_LOCK:
        payload = dict(CONTINUATION_PORTFOLIO_PROGRESS)
    if payload.get("finished"):
        payload["finished_at"] = datetime.fromtimestamp(
            payload["finished"], tz=timezone.utc).isoformat()
    for key in ("started", "finished"):
        if payload.get(key):
            payload[key] = datetime.fromtimestamp(payload[key], tz=timezone.utc).isoformat()
    if payload.get("busy"):
        payload["elapsed"] = round(payload.get("elapsed") or 0, 1)
    return jsonify(payload)


@research_bp.route("/api/continuation/portfolio/ltp", methods=["POST"])
def api_continuation_portfolio_ltp():
    """Fetch and commit one independent quote for every requested active context."""
    if not CONTINUATION_FETCH_LOCK.acquire(blocking=False):
        return jsonify({"ok": False, "busy": True})
    try:
        body = request.get_json(silent=True) or {}
        requested = set(body.get("keys") or [])
        with CONTINUATION_STATE_LOCK:
            epoch = CONTINUATION_STOP_EPOCH
            active_items = [copy.deepcopy(active) for key, active in CONTINUATION_ACTIVE_MANY.items()
                            if not requested or key in requested]
        results = []
        for active in active_items:
            key = active["key"]
            if active.get("epoch") != epoch:
                continue
            requirements = CONTINUATION_ENGINE.quote_requirements(key)
            if not requirements:
                with CONTINUATION_STATE_LOCK:
                    _clear_continuation_active(active)
                results.append({"key": key, "symbol": active["symbol"],
                                "interval": active.get("interval"), "ok": False,
                                "error": "No persisted full-scan state; run this symbol first."})
                continue
            quote = _continuation_quote(requirements["symbol"], requirements.get("volume_start"))
            with CONTINUATION_STATE_LOCK:
                if not _continuation_active_matches(active):
                    results.append({"key": key, "symbol": active["symbol"],
                                    "interval": active.get("interval"), "ok": True,
                                    **quote, "processed": False, "changed": False,
                                    "stopped": True, "reason": "stopped"})
                    continue
                try:
                    outcome = CONTINUATION_ENGINE.tick(key, quote)
                    results.append({"key": key, "symbol": active["symbol"],
                                    "interval": active.get("interval"), "ok": True,
                                    **quote, **outcome})
                except ContinuationPersistenceError as exc:
                    _clear_continuation_active(active)
                    results.append({"key": key, "symbol": active["symbol"],
                                    "interval": active.get("interval"), "ok": False,
                                    **quote, "error": str(exc), "persistence_error": True})
                except ContinuationError as exc:
                    results.append({"key": key, "symbol": active["symbol"],
                                    "interval": active.get("interval"), "ok": False,
                                    **quote, "error": str(exc)})
        return jsonify({"ok": True, "results": results,
                        "stopped": not CONTINUATION_ACTIVE_MANY and not results})
    finally:
        CONTINUATION_FETCH_LOCK.release()


@research_bp.route("/api/continuation/in-process/write-sheet", methods=["POST"])
def api_continuation_in_process_write_sheet():
    """Write the current In Process rows to a Google Sheet tab.

    Dry-run only: this never places broker orders (Arena has no broker).
    The tab is cleared and rewritten with the latest scan, exactly like
    the existing Batch write (sheets.write_results creates the tab if
    it does not exist yet).
    """
    body = request.get_json(silent=True) or {}
    book = (body.get("book") or "").strip()
    tab = (body.get("tab") or "").strip()
    if not book or not tab:
        return jsonify({"ok": False, "error": "pick a book and a tab first"})
    rows = body.get("rows")
    if rows is None:
        rows = []
    if not isinstance(rows, list):
        return jsonify({"ok": False, "error": "rows must be a list"})
    scanned_at = (body.get("scanned_at") or "").strip() or time.strftime("%Y-%m-%d %H:%M:%S")
    headers = ["Symbol", "TF", "Signal", "Level", "Valid candle", "LTP",
               "Potential order", "Status", "Live trade", "Scanned at"]
    data_rows = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        data_rows.append([
            r.get("symbol", ""),
            r.get("tf", ""),
            r.get("signal", ""),
            r.get("level", ""),
            r.get("valid_t", ""),
            r.get("ltp", ""),
            r.get("potential_order", ""),
            r.get("status", ""),
            r.get("live_trade", ""),
            r.get("scanned_at", scanned_at),
        ])
    if not data_rows:
        data_rows = [["—", "", "", "", "", "", "No pending WT signal",
                      body.get("live_trade", ""), scanned_at]]
    try:
        ok = sheets.write_results(
            book, tab, headers, data_rows,
            summary=f"In Process · Live trade (dry-run) · {scanned_at}")
        if not ok:
            return jsonify({"ok": False, "error": "sheet write failed — check the book/tab name and share the sheet with the service account (Editor)"})
        print(f"📄 In Process wrote {len(data_rows)} rows to {book}::{tab}")
        return jsonify({"ok": True, "book": book, "tab": tab,
                        "output_sheet": tab, "count": len(data_rows)})
    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({"ok": False, "error": str(e)})


@research_bp.route("/api/backtest/autotest/start", methods=["POST"])
def api_autotest_start():
    body = request.get_json(silent=True) or {}
    cfg = body.get("config", {})
    vary = body.get("vary", [])

    job_id = f"at_{int(time.time()*1000)}_{os.urandom(3).hex()}"

    if cfg.get("fno_mode") == "sheet":
        cfg["fno_list"] = set(sheets.read_symbols(cfg.get("sheet_name", "Stock Price Scraper"), cfg.get("fno_sheet", "F&O_input")))

    autotest.start_job(job_id, cfg, vary)
    return jsonify({"ok": True, "job_id": job_id})


@research_bp.route("/api/backtest/autotest/stream")
def api_autotest_stream():
    import json as _json
    from flask import Response
    job_id = request.args.get("job")
    if not job_id or job_id not in autotest.JOBS:
        return jsonify({"ok": False, "error": "unknown job"})

    def gen():
        job = autotest.JOBS[job_id]
        q = job["q"]

        history = job.get("results", [])
        total = job.get("total", 1)
        for i, row in enumerate(history):
            item = {"type": "row", "row": row, "current": i+1, "total": total}
            yield f"data: {_json.dumps(item)}\n\n"

        if job.get("done"):
            yield f"data: {_json.dumps({'type': 'done', 'count': len(history)})}\n\n"
            return

        while True:
            try:
                item = q.get(timeout=30)
            except queue.Empty:
                yield ": keep-alive\n\n"
                continue
            yield f"data: {_json.dumps(item)}\n\n"
            if item.get("type") in ("done", "stopped"):
                job["done"] = True
                break

    return Response(gen(), mimetype="text/event-stream")


@research_bp.route("/api/backtest/autotest/stop", methods=["POST"])
def api_autotest_stop():
    body = request.get_json(silent=True) or {}
    jid = body.get("job_id")
    if not jid: return jsonify({"ok": False, "error": "no job_id"})
    autotest.stop_job(jid)
    return jsonify({"ok": True})


@research_bp.route("/api/backtest/batch/start", methods=["POST"])
def api_backtest_batch_start():
    body = request.get_json(silent=True) or {}
    source       = body.get("source", "sheet")
    book         = body.get("sheet_name") or "Backtest scanner"
    tab          = body.get("input_sheet") or "zero_input"
    manual       = body.get("manual_symbols") or ""
    settings     = body.get("settings") or {}

    symbols = []
    if source == "manual":
        for token in manual.replace(";", ",").replace("\n", ",").split(","):
            s = token.strip().upper()
            if not s: continue
            if not s.startswith("^") and "." not in s and not s.endswith("=X") and "=" not in s:
                s += ".NS"
            symbols.append(s)
    else:
        raw = sheets.read_symbols(book, tab)
        symbols = raw or []

    if not symbols:
        return jsonify({"ok": False, "error": "no symbols resolved"})

    job_id = f"bt_{int(time.time()*1000)}_{os.urandom(3).hex()}"

    kwargs = {
        "interval":          settings.get("interval", "1h"),
        "period":            settings.get("period", "6mo"),
        "indicators":        settings.get("indicators", {"wt": True}),
        "params":            settings.get("params", {}),
        "capital":           float(settings.get("capital", 100000)),
        "position_pct":      float(settings.get("position_pct", 100)),
        "position_amount":   float(settings.get("position_amount", 5000)),
        "fixed_qty":         int(settings.get("fixed_qty", 1)),
        "sizing_mode":       settings.get("sizing_mode", "fixed"),
        "commission_pct":    float(settings.get("commission_pct", 0.05)),
        "slippage_pct":      float(settings.get("slippage_pct", 0.02)),
        "buffer_pts":        float(settings.get("buffer_pts", 1)),
        "wait_bars":         int(settings.get("wait_bars", 20)),
        "profit_target_mode":  settings.get("profit_target_mode", "pct"),
        "profit_target_value": float(settings.get("profit_target_value", 1)),
        "profit_target_pct":   float(settings.get("profit_target_pct", 1)),
        "stop_loss_pct":       float(settings.get("stop_loss_pct", 3)),
        "exit_on_opposite":    bool(settings.get("exit_on_opposite", True)),
        "side_mode":           settings.get("side_mode", "both"),
        "st_entry_mode":       settings.get("st_entry_mode", "strict"),
        "st_exit_mode":        settings.get("st_exit_mode",  "strict"),
        "st_reentry_mode":     settings.get("st_reentry_mode", "standard"),
        "wt_pending_rule":     settings.get("wt_pending_rule", "every"),
        "fno_mode":            settings.get("fno_mode", "none"),
        "fno_list":            set(sheets.read_symbols(settings.get("sheet_name", "Stock Price Scraper"), settings.get("fno_sheet", "F&O_input"))) if settings.get("fno_mode") == "sheet" else None,
        "strategy_mode":       settings.get("strategy_mode", "simple"),
        "multiplier_type":     settings.get("multiplier_type", "martingale"),
        "base_qty":            int(settings.get("base_qty", 1)),
        "max_levels":          int(settings.get("max_levels", 5)),
        "recovery_enabled":       bool(settings.get("recovery_enabled", False)),
        "recovery_cumulative":    bool(settings.get("recovery_cumulative", False)),
        "recovery_buffer_amount": float(settings.get("recovery_buffer_amount", 20.0)),
        "recovery_trail_enabled": bool(settings.get("recovery_trail_enabled", False)),
        "recovery_trail_premium": float(settings.get("recovery_trail_premium", 40.0)),
        "recovery_trail_step":    float(settings.get("recovery_trail_step", 5.0)),
        "trailing_enabled":         bool(settings.get("trailing_enabled", False)),
        "trailing_start_pct":       float(settings.get("trailing_start_pct", 3)),
        "trailing_step_pct":        float(settings.get("trailing_step_pct", 2)),
        "trailing_tighten_enabled": bool(settings.get("trailing_tighten_enabled", False)),
        "trailing_tighten_at":      float(settings.get("trailing_tighten_at", 9)),
        "trailing_tighten_step":    float(settings.get("trailing_tighten_step", 1)),
        "wt_filter_enabled":  bool(settings.get("wt_filter_enabled", False)),
        "wt_buy_max":         float(settings.get("wt_buy_max", -40.0)),
        "wt_sell_min":        float(settings.get("wt_sell_min", 40.0)),
        "htf_filter_enabled": bool(settings.get("htf_filter_enabled", False)),
        "rsi_filter_enabled": bool(settings.get("rsi_filter_enabled", False)),
        "rsi_period":         int(settings.get("rsi_period", 14)),
        "vol_filter_enabled": bool(settings.get("vol_filter_enabled", False)),
        "vol_mult":           float(settings.get("vol_mult", 1.5)),
        "vol_lookback":       int(settings.get("vol_lookback", 20)),
    }

    batch_backtest.start_job(job_id, symbols, kwargs)
    batch_backtest.JOBS[job_id]["total"] = len(symbols)
    print(f"🚀 Batch {job_id}: {len(symbols)} symbols from {book}::{tab}")
    return jsonify({"ok": True, "job_id": job_id, "count": len(symbols)})


@research_bp.route("/api/backtest/batch/stream")
def api_backtest_batch_stream():
    import json as _json
    from flask import Response
    job_id = request.args.get("job")
    if not job_id or job_id not in batch_backtest.JOBS:
        return jsonify({"ok": False, "error": "unknown job"})

    def gen():
        job = batch_backtest.JOBS[job_id]
        q = job["q"]

        history = job.get("results", [])
        total = job.get("total", len(history))
        for i, row in enumerate(history):
            item = {"type": "row", "row": row, "current": i+1, "total": total}
            yield f"data: {_json.dumps(item)}\n\n"

        if job.get("done"):
            yield f"data: {_json.dumps({'type': 'done', 'count': len(history)})}\n\n"
            return

        while True:
            try:
                item = q.get(timeout=30)
            except queue.Empty:
                yield ": keep-alive\n\n"
                continue
            yield f"data: {_json.dumps(item)}\n\n"
            if item.get("type") in ("done", "stopped"):
                job["done"] = True
                break

    return Response(gen(), mimetype="text/event-stream")


@research_bp.route("/api/backtest/batch/stop", methods=["POST"])
def api_backtest_batch_stop():
    body = request.get_json(silent=True) or {}
    jid = body.get("job_id")
    if not jid: return jsonify({"ok": False, "error": "no job_id"})
    ok = batch_backtest.stop_job(jid)
    return jsonify({"ok": ok})


@research_bp.route("/api/backtest/batch/write", methods=["POST"])
def api_backtest_batch_write():
    body      = request.get_json(silent=True) or {}
    book      = body.get("sheet_name") or "Backtest scanner"
    rows      = body.get("rows") or []
    in_tab    = body.get("input_sheet") or "zero_input"
    tf        = body.get("tf") or "1h"
    picked    = body.get("indicators") or {"wt": True}
    if not rows:
        return jsonify({"ok": False, "error": "no rows"})

    custom = (body.get("output_tab") or "").strip()
    if custom:
        out_tab = custom
    else:
        prefix = (in_tab.split("_")[0] or "ind").replace("&", "").replace(" ", "")
        mid = "_".join(k.upper() for k, v in picked.items() if v) or "scan"
        out_tab = f"{prefix}_{mid}_{tf}"

    headers = [
        "Symbol", "Return %", "Buy&Hold %", "Trades", "Win %", "PF",
        "Max DD %", "Net ₹", "Max win ₹", "Max loss ₹", "Sharpe",
        "Final equity", "Capital", "Best trade side", "Best trade ₹",
        "Worst trade side", "Worst trade ₹", "Time (ms)",
    ]
    data_rows = []
    for r in rows:
        best  = r.get("best_trade")  or {}
        worst = r.get("worst_trade") or {}
        data_rows.append([
            r.get("symbol", ""),
            r.get("return_pct", 0),
            r.get("buy_hold_pct", 0),
            r.get("trades", 0),
            r.get("win_rate", 0),
            r.get("profit_factor", 0),
            r.get("max_dd_pct", 0),
            r.get("net_pnl", 0),
            r.get("max_win", 0),
            r.get("max_loss", 0),
            r.get("sharpe", 0),
            r.get("final_equity", 0),
            r.get("capital", 0),
            best.get("side", ""),
            best.get("pnl", ""),
            worst.get("side", ""),
            worst.get("pnl", ""),
            r.get("ms", 0),
        ])

    try:
        ok = sheets.write_results(book, out_tab, headers, data_rows,
                                  summary=f"Batch backtest · {len(data_rows)} symbols")
        print(f"📄 Batch wrote {len(data_rows)} rows to {book}::{out_tab}")
        return jsonify({"ok": ok, "output_sheet": out_tab, "count": len(data_rows)})
    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({"ok": False, "error": str(e)})


@research_bp.route("/api/backtest/batch/results")
def api_backtest_batch_results():
    jid = request.args.get("job")
    if not jid or jid not in batch_backtest.JOBS:
        return jsonify({"ok": False, "error": "unknown job"})
    return jsonify({"ok": True, "results": batch_backtest.JOBS[jid]["results"]})


@research_bp.route("/api/backtest/batch/load")
def api_backtest_batch_load():
    book = request.args.get("book") or "Backtest scanner"
    tab  = (request.args.get("tab") or "").strip()
    if not tab:
        return jsonify({"ok": False, "error": "no tab specified"})

    raw = sheets.read_results(book, tab)
    if not raw:
        return jsonify({"ok": False,
                        "error": f"no rows found in {book}::{tab}"})

    def _f(v, default=0.0):
        try:
            if v == "" or v is None:
                return default
            s = str(v).replace(",", "").replace("₹", "").replace("$", "").strip()
            return float(s)
        except (TypeError, ValueError):
            return default

    def _i(v, default=0):
        try:
            if v == "" or v is None:
                return default
            s = str(v).replace(",", "").strip()
            return int(float(s))
        except (TypeError, ValueError):
            return default

    rows = []
    for r in raw:
        symbol = (r.get("Symbol") or "").strip()
        if not symbol:
            continue
        rows.append({
            "ok":            True,
            "symbol":        symbol,
            "return_pct":    _f(r.get("Return %")),
            "buy_hold_pct":  _f(r.get("Buy&Hold %")),
            "trades":        _i(r.get("Trades")),
            "win_rate":      _f(r.get("Win %")),
            "profit_factor": _f(r.get("PF")),
            "max_dd_pct":    _f(r.get("Max DD %")),
            "net_pnl":       _f(r.get("Net ₹")),
            "max_win":       _f(r.get("Max win ₹")),
            "max_loss":      _f(r.get("Max loss ₹")),
            "sharpe":        _f(r.get("Sharpe")),
            "ms":            _i(r.get("Time (ms)")),
        })

    print(f"📥 Loaded {len(rows)} rows from {book}::{tab}")
    return jsonify({"ok": True, "rows": rows,
                    "count": len(rows), "book": book, "tab": tab})


@research_bp.route("/api/scanner/stop", methods=["POST"])
def api_scanner_stop():
    body = request.get_json(silent=True) or {}
    jid = body.get("job_id")
    if not jid: return jsonify({"ok": False, "error": "no job_id"})
    if jid in SCANNER_JOBS:
        SCANNER_JOBS[jid]["stop"] = True
    return jsonify({"ok": True})


@research_bp.route("/api/test/indicators")
def api_test_indicators():
    symbol   = request.args.get("symbol", "HAL.NS")
    interval = request.args.get("interval", "1h")
    period   = request.args.get("period", "1mo")
    rows = download(symbol, interval, period)
    if not rows:
        return jsonify({"ok": False, "error": f"no data for {symbol}"})
    df = candles_to_df(rows)
    df = heikin_ashi(df)
    out = {}
    for key in list_all().keys():
        mod = get_indicator(key)
        try:
            comp = mod.compute(df, {})
            sig  = mod.signals(df, {}, comp)
            out[key] = {k: v for k, v in sig.items() if not k.endswith("_details")}
        except Exception as e:
            out[key] = {"error": str(e)}
    return jsonify({"ok": True, "symbol": symbol, "bars": len(df), "indicators": out})