"""Backtest presentation and the persistent Continuation simulation ledger.

The ordinary Backtest remains a recalculation. Continuation Simple/WT adds a
separate, atomic JSON ledger so timestamped LTP crossings can manage a simulated
position between scans. No broker or Paper Trading engine is called here.

Logic-health contract: ENTRY_KINDS, EXIT_REASONS, SETTINGS_KNOWN and
HEALTH_CODES describe every action this module can take. LOGIC_FUNCS fingerprints
must be reviewed and restamped after changing trading logic. The accompanying
CONTINUATION_LOGIC.md explains the rules and the review procedure.
"""
import copy
import hashlib
import inspect
import json
import math
import os
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path

import research_backtest as backtest
import research_data as quote_data


LOGIC_VERSION = "continuation-v1"
ENTRY_KINDS = {
    "backtest_history": "closed historical trade retained from a recalculated backtest",
    "backtest_open": "open position adopted from the initial recalculated backtest",
    "full_scan": "new non-conflicting history or open position adopted after a full scan",
    "ltp_break": "fresh timestamped LTP broke a pending WT trigger level",
    "ltp_flip": "opposite WT level broke; exit and reverse on the same LTP tick",
    "already_triggered": "latest historical break within Max difference %; market-now simulated entry",
    "already_triggered_flip": "eligible historical opposite break; current-LTP exit and market-now reverse",
}
EXIT_REASONS = {
    "stop": "fixed stop loss, checked first",
    "trail_stop": "trailing stop after updating the position's best price",
    "target": "normal or recovery target, checked after stops",
    "opp_signal": "opposite eligible WT trigger level",
}
SETTINGS_KNOWN = {
    "symbol": "ledger identity and quote symbol",
    "interval": "ledger identity, forming-bar expiry and volume aggregation",
    "period": "recalculated history only; does not create a new ledger",
    "indicators": "Simple with WT only is eligible for LTP trading",
    "strategy_mode": "Simple only is eligible for LTP trading",
    "params.wt": "WT cross and valid-candle identity",
    "wt_pending_rule": "every, same_dir and any_dir pending lifetime",
    "buffer_pts": "strict trigger crossing and rule-price calculation",
    "wait_bars": "pending expiry on closed bars",
    "side_mode": "entry/flip side gate; an opposite exit is still allowed",
    "sizing_mode": "shared backtest integer quantity helper",
    "position_amount": "shared backtest integer quantity helper",
    "fixed_qty": "shared backtest integer quantity helper",
    "position_pct": "shared backtest integer quantity helper",
    "capital": "initial ledger cash only",
    "commission_pct": "entry, exit and estimated-open costs",
    "slippage_pct": "entry and exit fills, never the estimated-open mark",
    "profit_target_mode": "shared target helper",
    "profit_target_value": "shared target helper",
    "stop_loss_pct": "fixed stop, first exit check",
    "exit_on_opposite": "opposite WT exit/flip gate",
    "recovery_enabled": "shared recovery pending/target helpers",
    "recovery_cumulative": "shared recovery pending helper",
    "recovery_buffer_amount": "shared recovery target helper",
    "trailing_enabled": "shared trailing-stop helper",
    "trailing_start_pct": "shared trailing-stop helper",
    "trailing_step_pct": "shared trailing-stop helper",
    "trailing_tighten_enabled": "shared trailing-stop helper",
    "trailing_tighten_at": "shared trailing-stop helper",
    "trailing_tighten_step": "shared trailing-stop helper",
    "wt_filter_enabled": "valid-candle filter; filtered events cannot enter or exit",
    "wt_buy_max": "valid-candle WT extreme filter",
    "wt_sell_min": "valid-candle WT extreme filter",
    "htf_filter_enabled": "valid-candle HTF filter from the latest full scan",
    "rsi_filter_enabled": "valid-candle RSI filter from the latest full scan",
    "rsi_period": "valid-candle RSI filter from the latest full scan",
    "vol_filter_enabled": "complete forming-bar 1m volume is required; otherwise no signal action",
    "vol_mult": "forming-bar volume threshold, using the backtest rolling-average formula",
    "vol_lookback": "closed-bar seed plus current forming-bar volume",
    "allow_already_triggered": "latest historical break may enter or opposite-exit/flip at current LTP",
    "already_triggered_max_pct": "absolute LTP distance from the valid-candle level",
    "heikin_ashi": "signal-candle identity; changing it selects another ledger",
    "fno_mode": "signal-candle identity; changing it selects another ledger",
}
HEALTH_CODES = {
    "persistence": "ledger could not be loaded or atomically saved; trading must stop",
    "stale_quote": "quote is old, unavailable, or has no trustworthy source time",
    "duplicate_quote": "exact quote and unchanged monitor already applied; no state transition repeated",
    "out_of_order_quote": "quote predates the last applied quote",
    "monitor_stale": "a newer strategy bar started; existing levels still process and a closed-bar refresh is requested",
    "volume_unavailable": "complete forming-bar volume is unavailable; signal is not consumed",
    "repeat_signal": "a signal identity was entered more than once",
    "side_violation": "an entry violated the configured Side setting",
    "pnl_math": "stored entry/exit costs and P&L do not reconcile",
    "unknown_entry": "entry kind is absent from ENTRY_KINDS",
    "unknown_exit": "exit reason is absent from EXIT_REASONS",
    "reconciliation": "recalculated backtest disagrees with the persistent ledger",
    "logic_changed": "a trading function differs from its reviewed fingerprint",
}
LOGIC_FUNCS = (
    "context_key", "ltp_supported", "_config_for", "_trade_id", "_price_out",
    "_adopt_initial", "_enter", "_close_position", "_check_price_exit",
    "_volume_allows", "_open_trade", "_entry_mismatch", "_exit_mismatch",
    "_reconcile_existing", "_combined",
    "ContinuationEngine._load", "ContinuationEngine._commit",
    "ContinuationEngine.reconcile", "ContinuationEngine.tick", "ContinuationEngine.reset_context",
    "ContinuationEngine.reset_contexts",
    "backtest._qty_for", "backtest._target_px", "backtest._recovery_target_px",
    "backtest._update_pending", "backtest._trailing_sl_price",
    "backtest._continuation_pending_book", "backtest._continuation_bar_end",
    "backtest._continuation_quote_expiry", "backtest._continuation_closed_frame",
    "backtest._continuation_monitor", "quote_data.get_live_quote",
)
# Restamp only after CONTINUATION_LOGIC.md and the tests cover the change.
# Reviewed against CONTINUATION_LOGIC.md on 2026-12-02. Re-run the full suite,
# quote/route Stop races and old-engine comparison before changing any digest.
HEALTH_REVIEWED = {
    'context_key': 'ee8060c4fcbe',
    'ltp_supported': '484f12986a5f',
    '_config_for': 'a590e7afe360',
    '_trade_id': '52afec7472b6',
    '_price_out': '257c94520353',
    '_adopt_initial': '97f128532e0f',
    '_enter': '0af98c0dd4a6',
    '_close_position': 'd21f3c6f4731',
    '_check_price_exit': 'b91520f789d6',
    '_volume_allows': 'fc606cc12b42',
    '_open_trade': 'c090df5e43f7',
    '_entry_mismatch': '491e1b8f7a62',
    '_exit_mismatch': '3170bece02e3',
    '_reconcile_existing': 'ea2661e84b7c',
    '_combined': 'e25ca9cc55ae',
    'ContinuationEngine._load': 'ed8470059295',
    'ContinuationEngine._commit': 'bdf7f64c3236',
    'ContinuationEngine.reconcile': 'a0b8b08f55cc',
    'ContinuationEngine.tick': 'fd527ae64468',
    'ContinuationEngine.reset_context': '02c662fd3917',
    'ContinuationEngine.reset_contexts': '98473ac7731e',
    'backtest._qty_for': '9ef3aba343e7',
    'backtest._target_px': 'c994cdc3a3c9',
    'backtest._recovery_target_px': '5170ce406409',
    'backtest._update_pending': '01076eb86a0a',
    'backtest._trailing_sl_price': '49aa10853b55',
    'backtest._continuation_pending_book': 'a43ac794b189',
    'backtest._continuation_bar_end': '34bec510e483',
    'backtest._continuation_quote_expiry': 'd9e0ca3f4e8b',
    'backtest._continuation_closed_frame': '34ec2b95db54',
    'backtest._continuation_monitor': '2fc01e6b6f84',
    'quote_data.get_live_quote': 'c883a97d60ae',
}


class ContinuationError(RuntimeError):
    """A safe, user-visible Continuation failure."""


class ContinuationPersistenceError(ContinuationError):
    """The prior durable ledger is intact but the requested commit failed."""


def _now():
    return datetime.now(timezone.utc).isoformat()


def _parse_time(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed
    except (TypeError, ValueError, OverflowError):
        return None


def _timestamp(value):
    parsed = _parse_time(value)
    return parsed.timestamp() if parsed is not None else None


def _finite(value, default=0.0):
    try:
        number = float(value)
        return number if math.isfinite(number) else float(default)
    except (TypeError, ValueError, OverflowError):
        return float(default)


def _config_for(config):
    """Defaults mirror research_backtest.run for every Simple/WT live rule."""
    return {
        "capital": _finite(config.get("capital"), 100000),
        "position_pct": _finite(config.get("position_pct"), 100),
        "position_amount": _finite(config.get("position_amount"), 5000),
        "fixed_qty": int(_finite(config.get("fixed_qty"), 1)),
        "sizing_mode": config.get("sizing_mode", "fixed"),
        "commission_pct": _finite(config.get("commission_pct"), 0.05),
        "slippage_pct": _finite(config.get("slippage_pct"), 0.02),
        "buffer_pts": _finite(config.get("buffer_pts"), 0.01),
        "profit_target_mode": config.get("profit_target_mode", "pct"),
        "profit_target_value": _finite(config.get("profit_target_value", config.get("profit_target_pct")), 5),
        "stop_loss_pct": _finite(config.get("stop_loss_pct"), 2),
        "exit_on_opposite": bool(config.get("exit_on_opposite", True)),
        "side_mode": config.get("side_mode", "both"),
        "recovery_enabled": bool(config.get("recovery_enabled", False)),
        "recovery_cumulative": bool(config.get("recovery_cumulative", False)),
        "recovery_buffer_amount": _finite(config.get("recovery_buffer_amount"), 20),
        "trailing_enabled": bool(config.get("trailing_enabled", False)),
        "trailing_start_pct": _finite(config.get("trailing_start_pct"), 3),
        "trailing_step_pct": _finite(config.get("trailing_step_pct"), 2),
        "trailing_tighten_enabled": bool(config.get("trailing_tighten_enabled", False)),
        "trailing_tighten_at": _finite(config.get("trailing_tighten_at"), 9),
        "trailing_tighten_step": _finite(config.get("trailing_tighten_step"), 1),
        "vol_filter_enabled": bool(config.get("vol_filter_enabled", False)),
        "vol_mult": _finite(config.get("vol_mult"), 1.5),
        "vol_lookback": int(_finite(config.get("vol_lookback"), 20)),
        "allow_already_triggered": bool(config.get("allow_already_triggered", False)),
        "already_triggered_max_pct": _finite(config.get("already_triggered_max_pct"), 1),
    }


def ltp_supported(config):
    indicators = config.get("indicators") or {}
    return (config.get("strategy_mode", "simple") == "simple" and
            bool(indicators.get("wt")) and not indicators.get("ce") and not indicators.get("st"))


def context_key(config):
    """Identify signal semantics, not rolling period or mutable risk settings."""
    indicators = config.get("indicators") or {}
    identity = {
        "symbol": str(config.get("symbol") or "").upper(),
        "interval": config.get("interval", "1h"),
        "strategy_mode": config.get("strategy_mode", "simple"),
        "indicators": {k: bool(indicators.get(k)) for k in ("wt", "ce", "st")},
        "wt": (config.get("params") or {}).get("wt") or {},
        "wt_pending_rule": config.get("wt_pending_rule", "every"),
        "buffer_pts": _finite(config.get("buffer_pts"), 0.01),
        "wait_bars": int(_finite(config.get("wait_bars"), 20)),
        "heikin_ashi": bool(config.get("heikin_ashi", config.get("heikin_ashi_flag", True))),
        "fno_mode": config.get("fno_mode", "none"),
        "fno_sheet": config.get("fno_sheet", "F&O_input"),
        "sheet_name": config.get("sheet_name", ""),
    }
    encoded = json.dumps(identity, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:24]


def _trade_id(trade):
    if trade.get("entry_id"):
        return str(trade["entry_id"])
    if trade.get("signal_id"):
        return str(trade["signal_id"])
    direction = "buy" if trade.get("side") == "long" else "sell"
    return "%s|%s|%s" % (trade.get("key", "wt"), direction, trade.get("entry_t", ""))


def _signal_state(session, signal_id):
    return (session.get("signal_states") or {}).get(signal_id) or {}


def _new_session(key, config):
    return {
        "context_key": key,
        "symbol": str(config.get("symbol") or "").upper(),
        "interval": config.get("interval", "1h"),
        "created_at": _now(),
        "updated_at": _now(),
        "config": copy.deepcopy(config),
        "base_result": None,
        "cash": _finite(config.get("capital"), 100000),
        "recovery_pending": 0.0,
        "position": None,
        "trades": [],
        "signal_states": {},
        "reconciliation": [],
        "reconciliation_history": [],
        "last_tick": None,
        "last_scan_at": None,
        "revision": 0,
        "sequence": 0,
    }


def _adopt_initial(session, raw):
    state = raw.get("continuation_state")
    if not isinstance(state, dict):
        raise ContinuationError("Updated research_backtest.py is required: exact pre-EOD state is missing.")
    session["cash"] = _finite(state.get("cash"), session["cash"])
    session["recovery_pending"] = _finite(state.get("recovery_pending"), 0)
    for original in raw.get("trades", []):
        entry_id = _trade_id(original)
        session["signal_states"][entry_id] = {
            "status": "open" if original.get("reason") == "eod" else "closed",
            "updated_at": session["created_at"], "origin": "backtest",
        }
        if original.get("reason") == "eod":
            continue
        trade = copy.deepcopy(original)
        trade.update(entry_id=entry_id, origin="backtest", entry_kind="backtest_history")
        session["sequence"] += 1
        trade["_seq"] = session["sequence"]
        session["trades"].append(trade)
    source = state.get("position")
    if source:
        entry_id = _trade_id(source)
        session["position"] = {
            **copy.deepcopy(source),
            "entry_id": entry_id,
            "origin": "backtest",
            "entry_kind": "backtest_open",
            "side_mode": (session["config"].get("side_mode") or "both"),
        }
        session["signal_states"][entry_id] = {
            "status": "open", "updated_at": session["created_at"], "origin": "backtest",
        }


def _enter(session, candidate, kind, rule_price, config, quote=None,
           fill=None, entry_t=None, best=None):
    """Open using the same quantity/cost rules as _simulate_simple."""
    C = _config_for(config)
    sign = 1 if candidate.get("dir") == "buy" else -1
    rule_price = float(rule_price)
    fill = rule_price * (1 + sign * C["slippage_pct"] / 100) if fill is None else float(fill)
    qty = backtest._qty_for(C, fill, session["cash"])
    if qty <= 0:
        return None
    notional = qty * fill
    commission = notional * C["commission_pct"] / 100
    session["cash"] += -sign * notional - commission
    signal_id = candidate.get("signal_id") or "wt|%s|%s" % (candidate.get("dir"), candidate.get("valid_t", ""))
    now = entry_t or (quote or {}).get("quote_received_at") or _now()
    base = session.get("base_result") or {}
    session["position"] = {
        "entry_id": signal_id,
        "signal_id": signal_id,
        "valid_t": candidate.get("valid_t", ""),
        "sign": sign,
        "qty": int(qty),
        "entry": fill,
        "entry_t": now,
        "entry_i": (base.get("bars", 1) - 1) if kind != "full_scan" else candidate.get("entry_i"),
        "entry_comm": commission,
        "best": float(best if best is not None else fill),
        "source": "wt",
        "perfect": candidate.get("perfect"),
        "wt_val": candidate.get("wt_val"),
        "level": _finite(candidate.get("level"), rule_price),
        "buffer": C["buffer_pts"],
        "origin": "backtest" if kind in ("backtest_open", "full_scan") else "ltp",
        "entry_kind": kind,
        "entry_rule_price": rule_price,
        "ltp_at_entry": _finite((quote or {}).get("ltp"), fill),
        "quote_time": (quote or {}).get("quote_time"),
        "side_mode": C["side_mode"],
    }
    session["signal_states"][signal_id] = {
        "status": "open", "updated_at": now, "origin": session["position"]["origin"],
    }
    return session["position"]


def _close_position(session, rule_price, reason, quote, config, exit_t=None):
    """Close with slippage/costs and retain exact values for logic-health math."""
    position = session.get("position")
    if not position:
        return None
    C = _config_for(config)
    sign = int(position["sign"])
    qty = int(position["qty"])
    rule_price = float(rule_price)
    fill = rule_price * (1 - sign * C["slippage_pct"] / 100)
    exit_comm = abs(qty * fill) * C["commission_pct"] / 100
    session["cash"] += sign * qty * fill - exit_comm
    net = (fill - position["entry"]) * sign * qty - exit_comm - position["entry_comm"]
    session["recovery_pending"] = backtest._update_pending(C, session["recovery_pending"], net)
    exit_time = exit_t or quote.get("quote_received_at") or _now()
    base = session.get("base_result") or {}
    exit_i = max(0, int(base.get("bars", 1)) - 1)
    entry_i = position.get("entry_i")
    session["sequence"] += 1
    trade = {
        "entry_id": position["entry_id"],
        "signal_id": position["entry_id"],
        "valid_t": position.get("valid_t", ""),
        "entry_i": entry_i,
        "exit_i": exit_i,
        "entry_t": position["entry_t"],
        "exit_t": exit_time,
        "entry_px": _price_out(position["entry"]),
        "exit_px": _price_out(fill),
        "side": "long" if sign > 0 else "short",
        "key": "wt",
        "total_qty": qty,
        "pnl": round(net, 2),
        "pnl_pct": round(net / abs(position["entry"] * qty) * 100, 2) if position["entry"] and qty else 0,
        "reason": reason,
        "bars": max(0, exit_i - int(entry_i)) if entry_i is not None else 0,
        "perfect": position.get("perfect"),
        "capital_used": round(abs(position["entry"] * qty), 2),
        "wt_val": position.get("wt_val"),
        "pending_after": round(session["recovery_pending"], 2),
        "entries_detail": [{"t": position["entry_t"], "px": _price_out(position["entry"]), "qty": qty}],
        "trigger_level": position.get("level"),
        "signal_buffer": position.get("buffer"),
        "origin": position.get("origin", "ltp"),
        "exit_origin": "ltp",
        "entry_kind": position.get("entry_kind"),
        "entry_rule_price": position.get("entry_rule_price"),
        "exit_rule_price": rule_price,
        "ltp_at_entry": position.get("ltp_at_entry"),
        "ltp_at_exit": _finite(quote.get("ltp"), fill),
        "quote_time": quote.get("quote_time"),
        "cash_delta": net,
        "entry_exact": position["entry"],
        "exit_exact": fill,
        "entry_comm": position["entry_comm"],
        "exit_comm": exit_comm,
        "side_mode": position.get("side_mode", C["side_mode"]),
        "_seq": session["sequence"],
    }
    session["trades"].append(trade)
    session["position"] = None
    session["signal_states"][position["entry_id"]] = {
        "status": "closed", "updated_at": exit_time, "origin": "ltp_exit",
    }
    return trade


def _price_out(value):
    """Presentation precision for a fill price.

    Forex quotes carry six decimals (1.079914); rounding a fill to 2 decimals
    loses the level entirely (1.08). Keep six significant decimals for small
    prices, two for ordinary ones, and never invent precision that the source
    did not have. The exact value stays in ``entry_exact``/``exit_exact``.
    """
    try:
        number = float(value)
    except (TypeError, ValueError):
        return value
    if not math.isfinite(number):
        return value
    return round(number, 6) if abs(number) < 100 else round(number, 2)


def _check_price_exit(session, quote, config):
    """stop -> trailing -> target, with best-price update before the checks."""
    position = session.get("position")
    if not position:
        return None
    C = _config_for(config)
    ltp = float(quote["ltp"])
    sign = int(position["sign"])
    position["best"] = max(position["best"], ltp) if sign > 0 else min(position["best"], ltp)
    if C["stop_loss_pct"] > 0:
        stop = position["entry"] * (1 - sign * C["stop_loss_pct"] / 100)
        if (sign > 0 and ltp <= stop) or (sign < 0 and ltp >= stop):
            return _close_position(session, stop, "stop", quote, config)
    trailing = backtest._trailing_sl_price(C, position["entry"], position["best"], sign)
    if trailing is not None and ((sign > 0 and ltp <= trailing) or (sign < 0 and ltp >= trailing)):
        return _close_position(session, trailing, "trail_stop", quote, config)
    target = backtest._recovery_target_px(
        C, position["entry"], int(position["qty"]), sign, session["recovery_pending"])
    if target is not None and ((sign > 0 and ltp >= target) or (sign < 0 and ltp <= target)):
        return _close_position(session, target, "target", quote, config)
    return None


def _volume_allows(monitor, quote, config):
    """None means unknown; otherwise return the backtest volume-filter verdict."""
    C = _config_for(config)
    if not C["vol_filter_enabled"]:
        return True
    volume = monitor.get("volume_filter") or {}
    seed = volume.get("seed")
    lookback = int(volume.get("lookback", C["vol_lookback"]))
    if (not volume.get("seed_complete") or not isinstance(seed, list) or
            len(seed) < max(0, lookback - 1) or any(not isinstance(v, (int, float)) or not math.isfinite(v) for v in seed) or
            quote.get("volume_complete") is not True or
            not isinstance(quote.get("bar_volume"), (int, float)) or not math.isfinite(quote["bar_volume"])):
        return None
    current = float(quote["bar_volume"])
    average = (sum(float(v) for v in seed) + current) / lookback if lookback > 0 else None
    if average is None or not math.isfinite(average) or average <= 0:
        return False
    return current >= float(volume.get("mult", C["vol_mult"])) * average


def _open_trade(session, config, valuation=None):
    position = session.get("position")
    if not position:
        return None, 0.0, None, None
    base = session.get("base_result") or {}
    continuation = continuation_view(base, "simple").get("continuation", {}) if base else {}
    valuation = valuation or session.get("last_tick") or {}
    price = valuation.get("ltp")
    if not isinstance(price, (int, float)) or not math.isfinite(price) or price <= 0:
        price = continuation.get("valuation_price")
    if not isinstance(price, (int, float)) or not math.isfinite(price) or price <= 0:
        price = position["entry"]
    C = _config_for(config)
    sign, qty = int(position["sign"]), int(position["qty"])
    exit_comm = abs(qty * price) * C["commission_pct"] / 100
    net = (price - position["entry"]) * sign * qty - exit_comm - position["entry_comm"]
    exit_i = max(0, int(base.get("bars", 1)) - 1)
    entry_i = position.get("entry_i")
    trade = {
        "entry_id": position["entry_id"], "signal_id": position["entry_id"],
        "valid_t": position.get("valid_t", ""), "entry_i": entry_i, "exit_i": exit_i,
        "entry_t": position["entry_t"], "exit_t": "", "entry_px": _price_out(position["entry"]),
        "exit_px": "", "side": "long" if sign > 0 else "short", "key": "wt",
        "total_qty": qty, "pnl": round(net, 2),
        "pnl_pct": round(net / abs(position["entry"] * qty) * 100, 2) if position["entry"] and qty else 0,
        "reason": "open (estimate)",
        "bars": max(0, exit_i - int(entry_i)) if entry_i is not None else 0,
        "perfect": position.get("perfect"), "capital_used": round(abs(position["entry"] * qty), 2),
        "wt_val": position.get("wt_val"), "pending_after": round(session["recovery_pending"], 2),
        "entries_detail": [{"t": position["entry_t"], "px": _price_out(position["entry"]), "qty": qty}],
        "origin": position.get("origin"), "entry_kind": position.get("entry_kind"),
        "entry_rule_price": position.get("entry_rule_price"), "ltp_at_entry": position.get("ltp_at_entry"),
        "trigger_level": position.get("level"), "signal_buffer": position.get("buffer"),
    }
    valuation_time = valuation.get("quote_time") or continuation.get("valuation_time")
    return trade, net, valuation_time, price


def _entry_mismatch(left, right):
    left_side = left.get("side") or ("long" if int(left.get("sign", 1)) > 0 else "short")
    right_side = right.get("side") or ("long" if int(right.get("sign", 1)) > 0 else "short")
    return (left_side != right_side or
            str(left.get("entry_t") or "") != str(right.get("entry_t") or "") or
            int(_finite(left.get("total_qty", left.get("qty")), 0)) != int(_finite(right.get("total_qty", right.get("qty")), 0)) or
            abs(_finite(left.get("entry_px", left.get("entry")), 0) - _finite(right.get("entry_px", right.get("entry")), 0)) > 0.011)


def _exit_mismatch(left, right):
    return (left.get("reason") != right.get("reason") or
            str(left.get("exit_t") or "") != str(right.get("exit_t") or "") or
            abs(_finite(left.get("exit_px"), 0) - _finite(right.get("exit_px"), 0)) > 0.011)


def _issue(issues, code, entry_id, message, severity="warning"):
    issues.append({
        "issue_id": "%s|%s|%s" % (code, entry_id, message),
        "code": code, "entry_id": entry_id, "message": message,
        "severity": severity, "active": True,
    })


def _update_issues(session, issues):
    previous = {item.get("issue_id"): item for item in session.get("reconciliation", [])}
    active_ids = {item["issue_id"] for item in issues}
    now = _now()
    for old in session.get("reconciliation", []):
        if old.get("issue_id") not in active_ids:
            resolved = copy.deepcopy(old)
            resolved.update(active=False, resolved_at=now)
            session["reconciliation_history"].insert(0, resolved)
    for item in issues:
        old = previous.get(item["issue_id"])
        item["first_seen_at"] = (old or {}).get("first_seen_at", now)
        item["last_seen_at"] = now
        item["scan_count"] = int((old or {}).get("scan_count", 0)) + 1
    session["reconciliation"] = issues[-100:]
    session["reconciliation_history"] = session["reconciliation_history"][:100]


def _reconcile_existing(session, raw):
    previous_base = session.get("base_result") or {}
    previous_to = previous_base.get("to")
    current_from = raw.get("from")
    issues = []
    known = {_trade_id(t): t for t in session.get("trades", [])}
    if session.get("position"):
        known[_trade_id(session["position"])] = session["position"]
    seen = set()

    for original in raw.get("trades", []):
        entry_id = _trade_id(original)
        seen.add(entry_id)
        existing = known.get(entry_id)
        if existing is not None:
            if _entry_mismatch(existing, original):
                _issue(issues, "entry_disagreement", entry_id,
                       "Recalculated entry differs; the persistent entry was kept.")
            existing_open = session.get("position") is not None and _trade_id(session["position"]) == entry_id
            recalculated_open = original.get("reason") == "eod"
            if existing_open and not recalculated_open:
                _issue(issues, "recalculated_exit_while_open", entry_id,
                       "Backtest closed this position at %s (%s), but no matching eligible LTP exit was applied; the persistent position remains open." %
                       (original.get("exit_t"), original.get("reason")))
            elif not existing_open and recalculated_open:
                _issue(issues, "recalculated_open_after_close", entry_id,
                       "Backtest reopened a trade that the persistent LTP ledger closed; the persistent close was kept.")
            elif not existing_open and not recalculated_open and _exit_mismatch(existing, original):
                _issue(issues, "exit_disagreement", entry_id,
                       "Recalculated exit differs from the persistent exit; the persistent exit was kept.")
            continue

        prior_state = _signal_state(session, entry_id)
        if prior_state:
            _issue(issues, "consumed_signal_reappeared", entry_id,
                   "Recalculation contains a signal already consumed by the persistent ledger; it was not entered again.")
            continue
        if previous_to and str(original.get("entry_t") or "") <= str(previous_to):
            _issue(issues, "history_revision", entry_id,
                   "A new trade appeared inside previously scanned history; it was flagged, not silently adopted.")
            continue
        if session.get("position"):
            _issue(issues, "overlapping_recalculated_trade", entry_id,
                   "Recalculation produced another trade while a persistent position is open; it was not adopted.")
            continue

        if original.get("reason") == "eod":
            source = (raw.get("continuation_state") or {}).get("position")
            if not source or _trade_id(source) != entry_id:
                _issue(issues, "open_state_unavailable", entry_id,
                       "The recalculated open trade has no matching exact pre-EOD state; it was not adopted.")
                continue
            candidate = {
                "dir": "buy" if int(source["sign"]) > 0 else "sell",
                "valid_t": source.get("valid_t"), "signal_id": entry_id,
                "level": source.get("level"), "perfect": source.get("perfect"),
                "wt_val": source.get("wt_val"), "entry_i": source.get("entry_i"),
            }
            position = _enter(session, candidate, "full_scan", source["entry"], session["config"],
                              fill=source["entry"], entry_t=source["entry_t"], best=source.get("best"))
            if position is None:
                session["signal_states"][entry_id] = {"status": "no_cash", "updated_at": _now()}
                _issue(issues, "no_cash", entry_id,
                       "The new recalculated open position was not adopted because persistent cash cannot fund the configured size.")
            continue

        trade = copy.deepcopy(original)
        trade.update(entry_id=entry_id, origin="backtest", entry_kind="full_scan")
        session["sequence"] += 1
        trade["_seq"] = session["sequence"]
        session["trades"].append(trade)
        session["cash"] += _finite(trade.get("cash_delta"), _finite(trade.get("pnl"), 0))
        session["recovery_pending"] = _finite(trade.get("pending_after"), session["recovery_pending"])
        session["signal_states"][entry_id] = {"status": "closed", "updated_at": _now(), "origin": "backtest"}

    for entry_id, existing in known.items():
        if entry_id in seen:
            continue
        entry_t = str(existing.get("entry_t") or "")
        if current_from and entry_t and entry_t < str(current_from):
            continue  # rolling history fell out of range; the ledger still retains it
        if existing.get("origin") == "ltp" or existing.get("exit_origin") == "ltp":
            _issue(issues, "ltp_trade_not_confirmed", entry_id,
                   "The recalculated backtest has not confirmed this LTP-derived trade; the persistent trade was kept.", "info")
        elif previous_to and entry_t and entry_t <= str(previous_to):
            _issue(issues, "backtest_trade_removed", entry_id,
                   "A previously adopted backtest trade disappeared or was revised; the persistent trade was kept.")
    _update_issues(session, issues)


def _pnl_by_entry_origin(closed, open_trade, estimated):
    """Split the displayed ledger P&L by entry origin, including its open mark."""
    summary = {
        origin: {"realized_pnl": 0.0, "estimated_open_pnl": 0.0, "total_pnl": 0.0}
        for origin in ("backtest", "continuation")
    }
    for trade in closed:
        # Legacy LTP entries always persisted origin="ltp". An unknown origin
        # can only be an older adopted Backtest record, not a new LTP trade.
        origin = "continuation" if trade.get("origin") == "ltp" else "backtest"
        summary[origin]["realized_pnl"] += _finite(trade.get("pnl"), 0)
    if open_trade:
        origin = "continuation" if open_trade.get("origin") == "ltp" else "backtest"
        summary[origin]["estimated_open_pnl"] = estimated
    for values in summary.values():
        values["realized_pnl"] = round(values["realized_pnl"], 2)
        values["estimated_open_pnl"] = round(values["estimated_open_pnl"], 2)
        values["total_pnl"] = round(values["realized_pnl"] + values["estimated_open_pnl"], 2)
    return summary


def _combined(session, quote=None):
    raw = copy.deepcopy(session.get("base_result") or {})
    if not raw:
        return None
    result = continuation_view(raw, "simple")
    result.pop("continuation_state", None)
    # Read-only recalculated Backtest history for comparison with the persistent
    # ledger. It is presentation data only and never drives entries or exits.
    result["backtest_trades"] = copy.deepcopy(result.get("trades", []))
    closed = copy.deepcopy(session.get("trades", []))
    open_trade, estimated, valuation_time, valuation_price = _open_trade(session, session["config"])
    trades = closed + ([open_trade] if open_trade else [])
    trades.sort(key=lambda t: (str(t.get("entry_t") or ""), int(t.get("_seq", 0))))
    result["trades"] = trades
    result["strategy_mode"] = "simple"
    c = result.get("continuation") or {}
    c.update({
        "completed_trades": len(closed),
        "open_positions": 1 if open_trade else 0,
        "realized_pnl": round(sum(_finite(t.get("pnl"), 0) for t in closed), 2),
        "estimated_open_pnl": round(estimated, 2),
        "pnl_by_entry_origin": _pnl_by_entry_origin(closed, open_trade, estimated),
        "valuation_time": valuation_time,
        "valuation_price": valuation_price,
        "applied_cfg": copy.deepcopy(session["config"]),
        "last_scan_at": session.get("last_scan_at"),
        "ltp_supported": True,
        "ledger": {
            "context_key": session["context_key"], "revision": session.get("revision", 0),
            "cash": round(session["cash"], 6), "recovery_pending": round(session["recovery_pending"], 6),
            "active_reconciliation": len(session.get("reconciliation", [])),
            "persistent": True, "simulation_only": True,
        },
        "reconciliation": copy.deepcopy(session.get("reconciliation", [])),
        "reconciliation_history": copy.deepcopy(session.get("reconciliation_history", [])[:20]),
        "last_tick": copy.deepcopy(session.get("last_tick")),
        "last_resync": copy.deepcopy(session.get("last_resync")),
    })
    # Publish the persistent ledger's own decision for each displayed signal.
    # Without this the browser can only guess, and a signal the engine already
    # consumed (or filtered) looks like a fresh crossed level that never fills.
    monitor = result.get("in_process")
    if isinstance(monitor, dict):
        for signal in monitor.get("signals") or []:
            if not isinstance(signal, dict):
                continue
            signal_id = signal.get("signal_id")
            state = _signal_state(session, signal_id) if signal_id else {}
            if state.get("status"):
                signal["signal_state"] = state["status"]
                if state.get("updated_at"):
                    signal["signal_state_at"] = state["updated_at"]
    quote = quote or session.get("last_tick") or {}
    if quote:
        c.update({
            "ltp": quote.get("ltp"), "ltp_symbol": quote.get("ltp_symbol", session["symbol"]),
            "ltp_status": quote.get("ltp_status", "restored"),
            "quote_time": quote.get("quote_time"), "quote_age_seconds": quote.get("quote_age_seconds"),
            "quote_source": quote.get("quote_source"),
        })
    result["continuation"] = c
    return result


class ContinuationEngine:
    """Single-process, multi-context durable ledger with fail-closed commits."""

    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.RLock()
        self.persistence_error = ""
        self._state = {"version": 1, "sessions": {}}
        self._load()

    def _load(self):
        try:
            with self.path.open(encoding="utf-8") as handle:
                state = json.load(handle)
            if (not isinstance(state, dict) or state.get("version") != 1 or
                    not isinstance(state.get("sessions"), dict)):
                raise ValueError("unexpected Continuation ledger format")
            for key, session in state["sessions"].items():
                if (not isinstance(key, str) or not isinstance(session, dict) or
                        not isinstance(session.get("trades"), list) or
                        not isinstance(session.get("signal_states"), dict) or
                        not isinstance(session.get("config"), dict) or
                        not isinstance(session.get("base_result"), (dict, type(None)))):
                    raise ValueError("corrupt Continuation session: " + key)
            self._state = state
        except FileNotFoundError:
            return
        except (OSError, UnicodeError, ValueError, TypeError) as exc:
            self.persistence_error = "Continuation ledger load failed: %s" % exc
            print("⚠️", self.persistence_error)

    def _require_storage(self):
        if self.persistence_error:
            raise ContinuationPersistenceError(self.persistence_error)

    def _commit(self, working):
        temp_name = None
        try:
            contents = json.dumps(working, ensure_ascii=False, indent=2, allow_nan=False)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent,
                                             prefix=".continuation_", suffix=".tmp", delete=False) as handle:
                temp_name = handle.name
                handle.write(contents + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, self.path)
            temp_name = None
            self._state = working
            self.persistence_error = ""
        except (OSError, TypeError, ValueError) as exc:
            self.persistence_error = "Continuation ledger save failed: %s" % exc
            raise ContinuationPersistenceError(self.persistence_error) from exc
        finally:
            if temp_name:
                try:
                    os.unlink(temp_name)
                except OSError:
                    pass

    def restore(self, config, quote=None):
        key = context_key(config)
        with self.lock:
            self._require_storage()
            session = self._state["sessions"].get(key)
            if not session:
                return None
            return _combined(session, quote)

    def quote_requirements(self, key):
        with self.lock:
            session = self._state["sessions"].get(key)
            if not session:
                return None
            monitor = (session.get("base_result") or {}).get("in_process") or {}
            return {
                "symbol": session["symbol"],
                "volume_start": monitor.get("forming_bar_t") if (session["config"].get("vol_filter_enabled")) else None,
            }

    def reset_context(self, config):
        """Atomically remove exactly one context; all unrelated ledgers survive."""
        key = context_key(config)
        with self.lock:
            self._require_storage()
            working = copy.deepcopy(self._state)
            previous = working["sessions"].pop(key, None)
            if previous is None:
                return {"removed": False, "previous_closed_trades": 0, "had_open_position": False}
            self._commit(working)
            return {
                "removed": True,
                "previous_closed_trades": len(previous.get("trades", [])),
                "had_open_position": previous.get("position") is not None,
            }

    def reset_contexts(self, configs):
        """Atomically remove an explicit set of contexts; never clear unrelated stores."""
        if not isinstance(configs, list) or not 1 <= len(configs) <= 50:
            raise ContinuationError("Select between 1 and 50 symbol+TF contexts for Common reset.")
        targets = []
        seen = set()
        for config in configs:
            if not isinstance(config, dict):
                raise ContinuationError("Every Common reset target must be a symbol+TF config object.")
            symbol = str(config.get("symbol") or "").strip().upper()
            interval = str(config.get("interval") or "").strip()
            if not symbol or not interval:
                raise ContinuationError("Every Common reset target requires an exact symbol and timeframe.")
            key = context_key(config)
            if key in seen:
                raise ContinuationError("Duplicate symbol+TF contexts are not allowed in Select all reset: %s · %s" % (symbol, interval))
            seen.add(key)
            targets.append((key, symbol, interval))
        with self.lock:
            self._require_storage()
            working = copy.deepcopy(self._state)
            results = []
            removed_count = 0
            for key, symbol, interval in targets:
                previous = working["sessions"].pop(key, None)
                removed = previous is not None
                removed_count += int(removed)
                results.append({
                    "symbol": symbol, "interval": interval, "removed": removed,
                    "previous_closed_trades": len(previous.get("trades", [])) if previous else 0,
                    "had_open_position": previous.get("position") is not None if previous else False,
                })
            # A no-op reset is also a no-write operation, preserving the file bytes.
            if removed_count:
                self._commit(working)
            return {"removed": removed_count > 0, "requested_count": len(targets),
                    "removed_count": removed_count, "results": results}

    def reconcile(self, raw, config, resync=False, resync_reason="manual"):
        if not ltp_supported(config):
            result = continuation_view(raw, config.get("strategy_mode", "simple"))
            result["continuation"].update({
                "ltp_supported": False,
                "ltp_unsupported_reason": "LTP simulated trading currently requires Simple strategy with WaveTrend only.",
                "applied_cfg": copy.deepcopy(config),
                "ledger": {"persistent": False, "simulation_only": True},
            })
            return result
        key = context_key(config)
        with self.lock:
            self._require_storage()
            working = copy.deepcopy(self._state)
            session = working["sessions"].get(key)
            if session is None:
                session = _new_session(key, config)
                working["sessions"][key] = session
                _adopt_initial(session, raw)
            else:
                # Resync is now manual-only. Automatic symbol-switch resetting
                # and its UI setting have been removed from the workflow.
                reason = "manual"
                should_resync = bool(resync)
                if should_resync:
                    previous = session
                    previous_position = previous.get("position")
                    session = _new_session(key, config)
                    session["revision"] = int(previous.get("revision", 0))
                    session["last_resync"] = {
                        "at": _now(), "reason": reason, "symbol": previous.get("symbol"),
                        "previous_revision": int(previous.get("revision", 0)),
                        "previous_closed_trades": len(previous.get("trades", [])),
                        "discarded_position": ({
                            "entry_id": previous_position.get("entry_id"),
                            "side": "LONG" if int(previous_position.get("sign", 0)) > 0 else "SHORT",
                            "quantity": previous_position.get("qty"),
                            "entry_price": previous_position.get("entry"),
                            "entry_time": previous_position.get("entry_t"),
                            "entry_kind": previous_position.get("entry_kind"),
                        } if previous_position else None),
                    }
                    working["sessions"][key] = session
                    _adopt_initial(session, raw)
                else:
                    _reconcile_existing(session, raw)
            session["base_result"] = copy.deepcopy(raw)
            session["config"] = copy.deepcopy(config)
            session["last_scan_at"] = _now()
            session["updated_at"] = session["last_scan_at"]
            session["revision"] = int(session.get("revision", 0)) + 1
            self._commit(working)
            return _combined(session)

    def tick(self, key, quote):
        """Apply one fresh quote atomically; callers enforce Stop and identity."""
        with self.lock:
            self._require_storage()
            current = self._state["sessions"].get(key)
            if not current:
                raise ContinuationError("No successful Simple/WT scan exists for this Continuation context.")
            if quote.get("ltp_status") != "ok" or not isinstance(quote.get("ltp"), (int, float)) or quote["ltp"] <= 0:
                return {"processed": False, "changed": False, "reason": "stale_quote",
                        "data": _combined(current, quote), "outcomes": []}
            signature = "%s|%s" % (quote.get("quote_time"), repr(float(quote["ltp"])))
            last = current.get("last_tick") or {}
            monitor = (current.get("base_result") or {}).get("in_process") or {}
            monitor_signature = hashlib.sha256(json.dumps(
                monitor, sort_keys=True, ensure_ascii=False, allow_nan=False,
                separators=(",", ":")).encode("utf-8")).hexdigest()
            # A full scan may install new triggered levels using the exact quote
            # already applied to the old monitor. Evaluate that new monitor once;
            # only an unchanged monitor + quote is a true duplicate tick.
            if last.get("signature") == signature and last.get("monitor_signature") == monitor_signature:
                return {"processed": False, "changed": False, "duplicate": True, "reason": "duplicate_quote",
                        "data": _combined(current, quote), "outcomes": []}
            quote_epoch = _timestamp(quote.get("quote_time"))
            if quote_epoch is None:
                return {"processed": False, "changed": False, "reason": "stale_quote",
                        "data": _combined(current, quote), "outcomes": []}
            if last.get("quote_epoch") is not None and quote_epoch < float(last["quote_epoch"]):
                return {"processed": False, "changed": False, "reason": "out_of_order_quote",
                        "data": _combined(current, quote), "outcomes": []}

            working = copy.deepcopy(self._state)
            session = working["sessions"][key]
            config = session["config"]
            C = _config_for(config)
            outcomes = []
            changed_before = (len(session["trades"]), copy.deepcopy(session.get("position")))
            price_exit = _check_price_exit(session, quote, config)
            if price_exit:
                outcomes.append({"type": "exit", "entry_id": price_exit["entry_id"],
                                 "reason": price_exit["reason"], "trade": copy.deepcopy(price_exit)})

            monitor = (session.get("base_result") or {}).get("in_process") or {}
            quote_expiry = _timestamp(monitor.get("quote_expires_at"))
            monitor_stale = monitor.get("status") != "ok" or quote_expiry is None or quote_epoch >= quote_expiry
            signal_action = False
            if monitor.get("status") != "ok":
                outcomes.append({"type": "monitor_unavailable",
                                 "message": "No usable signal book; price exits remain active."})
            else:
                if quote_expiry is None or quote_epoch >= quote_expiry:
                    # Refresh newer candles in the background, but never suppress
                    # a level that is already present and crossed on this LTP tick.
                    outcomes.append({"type": "monitor_refresh_required",
                                     "message": "Newer candles requested; latest available LTP signals remain active."})
                pending = []
                for candidate in monitor.get("signals", []):
                    if candidate.get("kind") != "pending":
                        continue
                    signal_id = candidate.get("signal_id") or "wt|%s|%s" % (candidate.get("dir"), candidate.get("valid_t"))
                    candidate = dict(candidate, signal_id=signal_id)
                    state = _signal_state(session, signal_id)
                    if state:
                        outcomes.append({"type": "duplicate_signal", "signal_id": signal_id,
                                         "status": state.get("status")})
                        continue
                    level = _finite(candidate.get("level"), -1)
                    threshold = level + C["buffer_pts"] if candidate.get("dir") == "buy" else level - C["buffer_pts"]
                    crossed = ((candidate.get("dir") == "buy" and quote["ltp"] > threshold) or
                               (candidate.get("dir") == "sell" and quote["ltp"] < threshold)) if level > 0 and threshold > 0 else False
                    if not crossed:
                        continue
                    if candidate.get("filtered"):
                        session["signal_states"][signal_id] = {"status": "filtered", "updated_at": _now()}
                        outcomes.append({"type": "filtered", "signal_id": signal_id,
                                         "reasons": candidate.get("filter_reasons", [])})
                        continue
                    volume_ok = _volume_allows(monitor, quote, config)
                    if volume_ok is None:
                        outcomes.append({"type": "volume_unavailable", "signal_id": signal_id,
                                         "message": "Signal not consumed; complete forming-bar volume is required."})
                        continue
                    if not volume_ok:
                        session["signal_states"][signal_id] = {"status": "filtered_volume", "updated_at": _now()}
                        outcomes.append({"type": "filtered", "signal_id": signal_id, "reasons": ["Vol low"]})
                        continue
                    pending.append(candidate)

                pending.sort(key=lambda q: int(q.get("valid_i", 10 ** 9)))
                if pending:
                    # Every crossed, eligible pending signal is consumed on this
                    # tick, just as a backtest trigger bar consumes its events.
                    selected = None
                    position = session.get("position")
                    if position and C["exit_on_opposite"]:
                        wanted = "sell" if int(position["sign"]) > 0 else "buy"
                        selected = next((q for q in pending if q.get("dir") == wanted), None)
                    elif not position:
                        selected = pending[0]
                    for candidate in pending:
                        signal_id = candidate["signal_id"]
                        session["signal_states"][signal_id] = {"status": "consumed", "updated_at": _now()}
                        if candidate is not selected:
                            outcomes.append({"type": "consumed", "signal_id": signal_id})
                    if selected is not None:
                        signal_action = True
                        sign = 1 if selected["dir"] == "buy" else -1
                        threshold = float(selected["level"]) + sign * C["buffer_pts"]
                        position = session.get("position")
                        if position and int(position["sign"]) != sign and C["exit_on_opposite"]:
                            closed = _close_position(session, threshold, "opp_signal", quote, config)
                            outcomes.append({"type": "exit", "entry_id": closed["entry_id"],
                                             "reason": "opp_signal", "trade": copy.deepcopy(closed)})
                            side_ok = not ((C["side_mode"] == "long" and sign < 0) or
                                           (C["side_mode"] == "short" and sign > 0))
                            if side_ok:
                                opened = _enter(session, selected, "ltp_flip", threshold, config, quote)
                                if opened:
                                    outcomes.append({"type": "entry", "entry_id": opened["entry_id"],
                                                     "kind": "ltp_flip", "position": copy.deepcopy(opened)})
                                else:
                                    outcomes.append({"type": "no_cash", "signal_id": selected["signal_id"]})
                            else:
                                outcomes.append({"type": "side_block", "signal_id": selected["signal_id"]})
                        elif position:
                            outcomes.append({"type": "position_block", "signal_id": selected["signal_id"]})
                        else:
                            side_ok = not ((C["side_mode"] == "long" and sign < 0) or
                                           (C["side_mode"] == "short" and sign > 0))
                            if side_ok:
                                opened = _enter(session, selected, "ltp_break", threshold, config, quote)
                                if opened:
                                    outcomes.append({"type": "entry", "entry_id": opened["entry_id"],
                                                     "kind": "ltp_break", "position": copy.deepcopy(opened)})
                                else:
                                    outcomes.append({"type": "no_cash", "signal_id": selected["signal_id"]})
                            else:
                                outcomes.append({"type": "side_block", "signal_id": selected["signal_id"]})

                # A historical break can use the explicitly enabled market-now
                # rule. For an open opposite position it must exit/flip too;
                # restricting it to flat entries made Trades wait for Backtest.
                # Never backdate the fill: both legs use this tick's current LTP.
                historical = None if price_exit or signal_action else next(
                    (q for q in monitor.get("signals", []) if q.get("kind") == "historical_break"), None)
                historical_position = session.get("position")
                historical_sign = (1 if historical.get("dir") == "buy" else -1) if historical else 0
                historical_opposite = bool(
                    historical and historical_position and C["exit_on_opposite"] and
                    int(historical_position["sign"]) != historical_sign)
                if historical and (not historical_position or historical_opposite):
                    signal_id = historical.get("signal_id") or "wt|%s|%s" % (historical.get("dir"), historical.get("valid_t"))
                    state = _signal_state(session, signal_id)
                    level = _finite(historical.get("level"), 0)
                    distance = abs(float(quote["ltp"]) - level) / level * 100 if level > 0 else float("inf")
                    if state:
                        outcomes.append({"type": "duplicate_signal", "signal_id": signal_id, "status": state.get("status")})
                    elif historical.get("filtered"):
                        outcomes.append({"type": "filtered", "signal_id": signal_id,
                                         "reasons": historical.get("filter_reasons", [])})
                    elif not C["allow_already_triggered"]:
                        outcomes.append({"type": "already_triggered_off", "signal_id": signal_id})
                    elif distance > C["already_triggered_max_pct"]:
                        outcomes.append({"type": "already_triggered_limit", "signal_id": signal_id,
                                         "distance_pct": distance, "max_pct": C["already_triggered_max_pct"]})
                    else:
                        session["signal_states"][signal_id] = {"status": "consumed", "updated_at": _now()}
                        side_ok = not ((C["side_mode"] == "long" and historical_sign < 0) or
                                       (C["side_mode"] == "short" and historical_sign > 0))
                        if historical_opposite:
                            closed = _close_position(session, float(quote["ltp"]), "opp_signal", quote, config)
                            outcomes.append({"type": "exit", "entry_id": closed["entry_id"],
                                             "signal_id": signal_id, "reason": "opp_signal",
                                             "trade": copy.deepcopy(closed)})
                        if side_ok:
                            kind = "already_triggered_flip" if historical_opposite else "already_triggered"
                            opened = _enter(session, dict(historical, signal_id=signal_id),
                                            kind, float(quote["ltp"]), config, quote)
                            if opened:
                                outcomes.append({"type": "entry", "entry_id": opened["entry_id"],
                                                 "kind": kind, "distance_pct": distance,
                                                 "position": copy.deepcopy(opened)})
                            else:
                                outcomes.append({"type": "no_cash", "signal_id": signal_id})
                        else:
                            outcomes.append({"type": "side_block", "signal_id": signal_id})

            received = quote.get("quote_received_at") or _now()
            session["last_tick"] = {
                **copy.deepcopy(quote), "signature": signature, "quote_epoch": quote_epoch,
                "monitor_signature": monitor_signature,
                "quote_received_at": received, "outcomes": copy.deepcopy(outcomes),
                "monitor_stale": monitor_stale,
            }
            session["updated_at"] = received
            session["revision"] = int(session.get("revision", 0)) + 1
            self._commit(working)
            committed_at = _now()  # Response-only diagnostics; not a fill timestamp.
            changed_after = (len(session["trades"]), session.get("position"))
            return {
                "processed": True, "changed": changed_before != changed_after,
                "committed_at_utc": committed_at,
                "reason": "ok", "outcomes": outcomes,
                "monitor_stale": monitor_stale, "data": _combined(session, quote),
            }

    def logic_health(self, key):
        """Independent checks over persisted actions and the logic contract."""
        with self.lock:
            issues = []
            if self.persistence_error:
                issues.append({"code": "persistence", "message": self.persistence_error})
            changed = sorted(name for name in LOGIC_FUNCS if logic_fingerprints().get(name) != HEALTH_REVIEWED.get(name))
            if changed:
                issues.append({"code": "logic_changed", "functions": changed})
            session = self._state["sessions"].get(key)
            if not session:
                return issues
            for item in session.get("reconciliation", []):
                issues.append({"code": "reconciliation", **copy.deepcopy(item)})
            counts = {}
            for trade in session.get("trades", []):
                entry_id = _trade_id(trade)
                counts[entry_id] = counts.get(entry_id, 0) + 1
                if trade.get("entry_kind") not in ENTRY_KINDS:
                    issues.append({"code": "unknown_entry", "entry_id": entry_id})
                if trade.get("reason") not in EXIT_REASONS:
                    issues.append({"code": "unknown_exit", "entry_id": entry_id})
                side = trade.get("side_mode", "both")
                if ((side == "long" and trade.get("side") != "long") or
                        (side == "short" and trade.get("side") != "short")):
                    issues.append({"code": "side_violation", "entry_id": entry_id})
                if all(isinstance(trade.get(k), (int, float)) for k in ("entry_exact", "exit_exact", "entry_comm", "exit_comm")):
                    sign = 1 if trade.get("side") == "long" else -1
                    expected = ((trade["exit_exact"] - trade["entry_exact"]) * sign * trade["total_qty"]
                                - trade["entry_comm"] - trade["exit_comm"])
                    if abs(expected - _finite(trade.get("cash_delta"), expected)) > 0.0001:
                        issues.append({"code": "pnl_math", "entry_id": entry_id})
            for entry_id, count in counts.items():
                if count > 1:
                    issues.append({"code": "repeat_signal", "entry_id": entry_id})
            position = session.get("position")
            if position and counts.get(_trade_id(position)):
                issues.append({"code": "repeat_signal", "entry_id": _trade_id(position)})
            return issues


def logic_fingerprints():
    """Short source fingerprints for the functions that decide simulated fills."""
    fingerprints = {}
    for name in LOGIC_FUNCS:
        parts = name.split(".")
        target = {"backtest": backtest, "quote_data": quote_data}.get(parts[0], globals().get(parts[0]))
        if target is None:
            raise KeyError("Unknown logic-health root: " + parts[0])
        for part in parts[1:]:
            target = getattr(target, part)
        source = inspect.getsource(target)
        fingerprints[name] = hashlib.sha256(source.encode("utf-8")).hexdigest()[:12]
    return fingerprints


def continuation_view(result, strategy_mode):
    """Presentation of a recalculated backtest, not a completed EOD ledger exit.

    The engine's eod close is hypothetical. Keep its valuation (including its
    assumed closing costs) but do not report it as a completed trade.
    """
    result = copy.deepcopy(result)
    trades = result.get("trades", [])
    closed = [t for t in trades if t.get("reason") != "eod"]
    opened = [t for t in trades if t.get("reason") == "eod"]
    closed_pnl = sum(float(t.get("pnl") or 0) for t in closed)
    open_leg_realized = 0.0
    estimated_open = 0.0
    for trade in opened:
        details = trade.get("entries_detail") or []
        if strategy_mode == "alternate" and details:
            # Earlier flips are real simulated closes; only the final eod leg
            # is hypothetical. Its pnl includes simulated exit costs.
            open_leg_realized += sum(float(leg.get("leg_pnl") or 0) for leg in details[:-1])
        estimated_open += float(trade.get("pnl") or 0)
        if strategy_mode == "alternate" and details:
            last = details[-1]
            trade["side"] = "long" if last.get("sign") == 1 else "short"
            trade["entry_t"] = last.get("t", trade["entry_t"])
            trade["entry_px"] = last.get("px", trade["entry_px"])
            trade["total_qty"] = last.get("qty", trade.get("total_qty"))
            last["t_out"] = ""
            last["px_out"] = ""
            last["leg_pnl"] = None
            last["reason"] = "open (estimated)"
        trade["exit_t"] = ""
        trade["exit_px"] = ""
        trade["reason"] = "open (estimate)"
        # For an alternate cycle the engine pnl includes realised earlier legs.
        trade["pnl"] = round(float(trade.get("pnl") or 0) - (sum(float(x.get("leg_pnl") or 0) for x in details[:-1]) if strategy_mode == "alternate" else 0), 2)
        # Cycle return is not the current leg return; suppress it.
        if strategy_mode == "alternate":
            trade["pnl_pct"] = None
    result["continuation"] = {
        "completed_trades": len(closed),
        "open_positions": len(opened),
        "realized_pnl": round(closed_pnl + open_leg_realized, 2),
        "estimated_open_pnl": round(estimated_open - open_leg_realized, 2),
        "valuation_time": result.get("to"),
        "valuation_price": result.get("candles", [{}])[-1].get("c") if result.get("candles") else None,
    }
    return result
