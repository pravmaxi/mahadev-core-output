"""End-to-end tests for the persistent Simple/WaveTrend Continuation ledger."""
import copy
import json
import re
import time
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd
import app
import research_backtest
import research_data
import research_routes as routes
from research_continuation import (
    ContinuationEngine, ContinuationError, ContinuationPersistenceError, ENTRY_KINDS, EXIT_REASONS,
    LOGIC_FUNCS, SETTINGS_KNOWN, context_key, logic_fingerprints, _price_out,
)


NOW = datetime.now(timezone.utc).replace(microsecond=0)


def at(seconds):
    return (NOW + timedelta(seconds=seconds)).isoformat()


def config(**changes):
    cfg = {
        "symbol": "TEST.NS", "interval": "1h", "period": "6mo",
        "strategy_mode": "simple", "indicators": {"wt": True, "ce": False, "st": False},
        "params": {"wt": {"n1": 15, "n2": 27}}, "wt_pending_rule": "every",
        "capital": 100000, "position_pct": 100, "position_amount": 5000,
        "fixed_qty": 1, "sizing_mode": "fixed", "commission_pct": 0.05,
        "slippage_pct": 0.02, "buffer_pts": 1.0, "wait_bars": 20,
        "profit_target_mode": "pct", "profit_target_value": 5,
        "stop_loss_pct": 2, "exit_on_opposite": True, "side_mode": "both",
        "recovery_enabled": False, "trailing_enabled": False,
        "allow_already_triggered": False, "already_triggered_max_pct": 1,
        "vol_filter_enabled": False,
    }
    cfg.update(changes)
    return cfg


def pending(direction="buy", level=100, valid_i=20, valid_t=None, **changes):
    valid_t = valid_t or at(-7200)
    signal = {
        "kind": "pending", "dir": direction, "level": level, "valid_i": valid_i,
        "valid_t": valid_t, "signal_id": "wt|%s|%s" % (direction, valid_t),
        "filtered": False, "filter_reasons": [], "perfect": "Imperfect", "wt_val": -50,
    }
    signal.update(changes)
    return signal


def raw_result(signals=None, open_position=False):
    trades = []
    exact = None
    if open_position:
        valid_t = at(-9000)
        entry_id = "wt|buy|" + valid_t
        exact = {
            "sign": 1, "qty": 2, "entry": 100.01, "entry_t": at(-4000), "entry_i": 20,
            "entry_comm": 0.1, "best": 101.0, "source": "wt", "perfect": "Perfect",
            "wt_val": -51, "valid_t": valid_t, "signal_id": entry_id,
            "level": 99, "buffer": 1,
        }
        trades.append({
            "reason": "eod", "side": "long", "entry_t": exact["entry_t"], "entry_px": 100.01,
            "exit_t": at(-100), "exit_px": 101, "entry_i": 20, "exit_i": 39,
            "total_qty": 2, "pnl": 1.8, "pnl_pct": 0.9, "key": "wt", "bars": 19,
            "perfect": "Perfect", "capital_used": 200.02, "signal_id": entry_id,
            "valid_t": valid_t, "entries_detail": [{"t": exact["entry_t"], "px": 100.01, "qty": 2}],
        })
    return {
        "ok": True, "symbol": "TEST.NS", "interval": "1h", "period": "6mo",
        "bars": 40, "from": at(-40000), "to": at(-60),
        "candles": [{"t": at(-60), "o": 100, "h": 102, "l": 99, "c": 101}],
        "events": [], "equity": [100000], "metrics": {"capital": 100000},
        "trades": trades,
        "continuation_state": {"cash": 90000 if open_position else 100000,
                               "recovery_pending": 0, "position": exact},
        "in_process": {
            "status": "ok", "last_closed_t": at(-3600), "forming_bar_t": at(-60),
            "quote_expires_at": at(3600), "buffer": 1, "rule": "every",
            "signals": copy.deepcopy(signals if signals is not None else [pending()]),
        },
        "ms": 1,
    }


def quote(price=102, seconds=0, status="ok", **changes):
    value = {
        "ltp": price, "ltp_status": status, "ltp_symbol": "TEST.NS",
        "quote_time": at(seconds) if seconds is not None else None,
        "quote_received_at": at(seconds if seconds is not None else 0),
        "quote_source": "1m", "quote_age_seconds": 0,
        "bar_volume": None, "volume_complete": None,
    }
    value.update(changes)
    return value


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "continuation.json"
        self.engine = ContinuationEngine(self.path)

    def tearDown(self):
        self.temp.cleanup()

    def test_initial_open_position_is_adopted_without_eod_exit(self):
        result = self.engine.reconcile(raw_result(open_position=True), config())
        self.assertEqual(result["continuation"]["ledger"]["cash"], 90000)
        self.assertEqual(result["continuation"]["open_positions"], 1)
        self.assertEqual(result["trades"][0]["entry_px"], 100.01)
        self.assertEqual(result["trades"][0]["exit_t"], "")
        again = self.engine.reconcile(raw_result(open_position=True), config())
        self.assertEqual(again["continuation"]["reconciliation"], [])

    def test_strict_cross_entry_sizing_duplicate_and_restart(self):
        self.engine.reconcile(raw_result(), config())
        key = context_key(config())
        at_level = self.engine.tick(key, quote(101, 0))
        self.assertIsNone(self.engine._state["sessions"][key]["position"])
        entered = self.engine.tick(key, quote(101.01, 1))
        self.assertTrue(entered["changed"])
        self.assertIsNotNone(datetime.fromisoformat(entered["committed_at_utc"]))
        position = self.engine._state["sessions"][key]["position"]
        self.assertEqual(position["entry_kind"], "ltp_break")
        self.assertEqual(position["qty"], 49)
        self.assertAlmostEqual(position["entry"], 101.0202)
        revision = self.engine._state["sessions"][key]["revision"]
        duplicate = self.engine.tick(key, quote(101.01, 1))
        self.assertTrue(duplicate["duplicate"])
        self.assertNotIn("committed_at_utc", duplicate)
        self.assertNotIn("committed_at_utc", self.engine._state["sessions"][key])
        self.assertEqual(self.engine._state["sessions"][key]["revision"], revision)
        restarted = ContinuationEngine(self.path)
        restored = restarted.restore(config())
        self.assertEqual(restored["trades"][0]["entry_kind"], "ltp_break")
        self.assertEqual(len(restarted._state["sessions"][key]["trades"]), 0)
        self.assertIsNotNone(restarted._state["sessions"][key]["position"])

    def test_displayed_signals_publish_the_engine_signal_state(self):
        """In Process must show the ledger verdict, not only a local guess."""
        cfg = config(buffer_pts=0, slippage_pct=0, commission_pct=0,
                     stop_loss_pct=0, profit_target_value=0)
        first = pending("buy", 100, valid_t=at(-7200))
        second = dict(pending("buy", 100.5, valid_t=at(-7100)),
                      signal_id="wt|buy|" + at(-7100))
        self.engine.reconcile(raw_result([first, second]), cfg)
        key = context_key(cfg)
        outcome = self.engine.tick(key, quote(102, 0))
        self.assertIn("entry", [o["type"] for o in outcome["outcomes"]])
        states = {s["signal_id"]: s.get("signal_state")
                  for s in outcome["data"]["in_process"]["signals"]}
        # The selected signal opened the position; the other crossing was
        # consumed without a duplicate entry. Both must be visible as such.
        self.assertEqual(states[first["signal_id"]], "open")
        self.assertEqual(states[second["signal_id"]], "consumed")
        for signal in outcome["data"]["in_process"]["signals"]:
            self.assertIn("signal_state_at", signal)

    def test_displayed_signal_state_covers_filtered_and_pending(self):
        cfg = config(stop_loss_pct=0, profit_target_value=0)
        filtered = dict(pending("buy", 100, valid_t=at(-7200)), filtered=True,
                        filter_reasons=["RSI"])
        self.engine.reconcile(raw_result([filtered]), cfg)
        key = context_key(cfg)
        outcome = self.engine.tick(key, quote(102, 0))
        self.assertEqual(outcome["outcomes"][0]["type"], "filtered")
        monitor = outcome["data"]["in_process"]
        self.assertEqual(monitor["signals"][0]["signal_state"], "filtered")
        # An untouched pending signal advertises no state, so the UI can still
        # show its ordinary waiting/crossed text.
        fresh = ContinuationEngine(Path(self.temp.name) / "fresh.json")
        fresh.reconcile(raw_result([pending("buy", 105, valid_t=at(-600))]), cfg)
        untouched = fresh.restore(cfg)["in_process"]["signals"][0]
        self.assertNotIn("signal_state", untouched)

    def test_forex_fill_prices_keep_quote_precision(self):
        # Forex levels need six decimals: rounding a fill to 2 loses the price.
        self.assertEqual(_price_out(1.079914), 1.079914)
        self.assertEqual(_price_out(161.128998), 161.13)
        self.assertEqual(_price_out(0.854184), 0.854184)
        self.assertEqual(_price_out(25580.15), 25580.15)
        self.assertIsNone(_price_out(None))
        self.assertEqual(_price_out(""), "")
        # The closed/open ledger trades must carry the same precision as In Process.
        cfg = config(buffer_pts=0, slippage_pct=0, commission_pct=0)
        raw = raw_result([pending("buy", 100.5)], open_position=True)
        exact = raw["continuation_state"]["position"]
        exact.update({"entry": 1.079914, "entry_comm": 0, "qty": 150})
        raw["trades"][0].update({"entry_px": 1.079914, "total_qty": 150})
        self.engine.reconcile(raw, cfg)
        restored = self.engine.restore(cfg)
        self.assertGreater(len(str(restored["trades"][0]["entry_px"]).split(".")[1]), 2)
        outcome = self.engine.tick(context_key(cfg), quote(100.05, 0))
        opened = [t for t in outcome["data"]["trades"] if t["reason"] == "open (estimate)"] or \
                 [t for t in outcome["data"]["trades"]]
        self.assertTrue(opened)
        for trade in outcome["data"]["trades"]:
            if trade.get("entry_px") not in (None, ""):
                text = str(trade["entry_px"])
                self.assertGreater(len(text.split(".")[1]) if "." in text else 0, 1, text)

    def test_price_exit_then_opposite_flip_uses_same_level(self):
        cfg = config(stop_loss_pct=0, profit_target_value=0)
        self.engine.reconcile(raw_result([pending("sell", 105, valid_t=at(-7000))], open_position=True), cfg)
        outcome = self.engine.tick(context_key(cfg), quote(103, 0))
        kinds = [(item["type"], item.get("reason"), item.get("kind")) for item in outcome["outcomes"]]
        self.assertIn(("exit", "opp_signal", None), kinds)
        self.assertIn(("entry", None, "ltp_flip"), kinds)
        position = self.engine._state["sessions"][context_key(cfg)]["position"]
        self.assertEqual(position["sign"], -1)
        self.assertAlmostEqual(position["entry_rule_price"], 104)
        closed = self.engine._state["sessions"][context_key(cfg)]["trades"][-1]
        self.assertEqual(closed["reason"], "opp_signal")
        self.assertAlmostEqual(closed["exit_rule_price"], 104)

    def test_pnl_by_entry_origin_reconciles_realized_and_open_totals(self):
        cfg = config(allow_already_triggered=True, already_triggered_max_pct=2,
                     buffer_pts=0, slippage_pct=0, commission_pct=0,
                     stop_loss_pct=0, profit_target_value=0)
        historical = pending("sell", 100, kind="historical_break", trigger_t=at(-3000))
        self.engine.reconcile(raw_result([historical], open_position=True), cfg)
        key = context_key(cfg)
        flipped = self.engine.tick(key, quote(100.5, 0))
        self.assertEqual([o["type"] for o in flipped["outcomes"]], ["exit", "entry"])
        marked = self.engine.tick(key, quote(101.5, 1))
        c = marked["data"]["continuation"]
        self.assertEqual((c["realized_pnl"], c["estimated_open_pnl"]), (0.88, -49.0))
        self.assertEqual(c["pnl_by_entry_origin"], {
            "backtest": {"realized_pnl": 0.88, "estimated_open_pnl": 0.0, "total_pnl": 0.88},
            "continuation": {"realized_pnl": 0.0, "estimated_open_pnl": -49.0, "total_pnl": -49.0},
        })
        self.assertEqual(
            round(sum(v["total_pnl"] for v in c["pnl_by_entry_origin"].values()), 2),
            round(c["realized_pnl"] + c["estimated_open_pnl"], 2),
        )

    def test_expired_monitor_opposite_ltp_cross_still_exits_and_flips(self):
        cfg = config(stop_loss_pct=0, profit_target_value=0)
        raw = raw_result([pending("sell", 105, valid_t=at(-7000))], open_position=True)
        raw["in_process"]["quote_expires_at"] = at(-1)
        self.engine.reconcile(raw, cfg)
        outcome = self.engine.tick(context_key(cfg), quote(103, 0))
        self.assertTrue(outcome["monitor_stale"])
        kinds = {(item["type"], item.get("kind")) for item in outcome["outcomes"]}
        self.assertIn(("exit", None), kinds)
        self.assertIn(("entry", "ltp_flip"), kinds)
        self.assertEqual(self.engine._state["sessions"][context_key(cfg)]["position"]["sign"], -1)
        self.assertEqual(outcome["data"]["trades"][-1]["reason"], "open (estimate)")
        self.assertEqual(outcome["data"]["trades"][-1]["side"], "short")

    def test_stop_target_and_trailing_exit_order(self):
        for reason, cfg, price in [
            ("stop", config(stop_loss_pct=2, profit_target_value=50), 90),
            ("target", config(stop_loss_pct=0, profit_target_value=1), 110),
            ("trail_stop", config(stop_loss_pct=0, profit_target_value=0,
                                  trailing_enabled=True, trailing_start_pct=0.5,
                                  trailing_step_pct=0.5), 100),
        ]:
            with self.subTest(reason=reason):
                engine = ContinuationEngine(Path(self.temp.name) / (reason + ".json"))
                engine.reconcile(raw_result([], open_position=True), cfg)
                result = engine.tick(context_key(cfg), quote(price, 0))
                self.assertEqual(result["outcomes"][0]["reason"], reason)
                self.assertIsNone(engine._state["sessions"][context_key(cfg)]["position"])
                self.assertEqual(engine.logic_health(context_key(cfg)), [])

    def test_already_triggered_off_limit_and_market_fill(self):
        historical = pending(kind="historical_break", trigger_t=at(-3000))
        off = config()
        self.engine.reconcile(raw_result([historical]), off)
        blocked = self.engine.tick(context_key(off), quote(100.5, 0))
        self.assertEqual(blocked["outcomes"][0]["type"], "already_triggered_off")
        outside_cfg = config(allow_already_triggered=True, already_triggered_max_pct=1)
        outside = ContinuationEngine(Path(self.temp.name) / "outside.json")
        outside.reconcile(raw_result([historical]), outside_cfg)
        blocked = outside.tick(context_key(outside_cfg), quote(103, 0))
        self.assertEqual(blocked["outcomes"][0]["type"], "already_triggered_limit")
        allowed = self.engine.reconcile(raw_result([historical]), outside_cfg)
        entered = self.engine.tick(context_key(outside_cfg), quote(100.5, 1))
        position = self.engine._state["sessions"][context_key(outside_cfg)]["position"]
        self.assertEqual(position["entry_kind"], "already_triggered")
        self.assertAlmostEqual(position["entry_rule_price"], 100.5)
        self.assertAlmostEqual(position["entry"], 100.5201)

    def test_historical_opposite_break_exits_and_flips_at_current_ltp(self):
        cfg = config(allow_already_triggered=True, already_triggered_max_pct=1,
                     buffer_pts=0, stop_loss_pct=0, profit_target_value=0)
        historical = pending("sell", 100, kind="historical_break", trigger_t=at(-3000))
        self.engine.reconcile(raw_result([historical], open_position=True), cfg)
        key = context_key(cfg)
        # Price returned slightly ABOVE the SELL level. The explicitly enabled
        # already-triggered market rule still applies because distance is < 1%.
        result = self.engine.tick(key, quote(100.0005, 0))
        self.assertEqual([o["type"] for o in result["outcomes"]], ["exit", "entry"])
        self.assertEqual(result["outcomes"][0]["reason"], "opp_signal")
        self.assertEqual(result["outcomes"][1]["kind"], "already_triggered_flip")
        session = self.engine._state["sessions"][key]
        self.assertEqual(session["position"]["side_mode"], "both")
        self.assertEqual(session["position"]["sign"], -1)
        self.assertEqual(session["position"]["entry_kind"], "already_triggered_flip")
        self.assertEqual(session["position"]["entry_rule_price"], 100.0005)
        self.assertAlmostEqual(session["position"]["entry"], 99.9804999)
        self.assertEqual(result["data"]["trades"][-1]["reason"], "open (estimate)")
        self.assertEqual(result["data"]["trades"][-1]["side"], "short")
        self.assertEqual(self.engine.logic_health(key), [])

        duplicate = self.engine.tick(key, quote(100.0005, 0))
        self.assertTrue(duplicate["duplicate"])
        repeated = self.engine.tick(key, quote(100.0006, 1))
        self.assertFalse(repeated["changed"])
        self.assertEqual(repeated["outcomes"], [])
        self.assertEqual(session["signal_states"][historical["signal_id"]]["status"], "open")

        # Side mode blocks only the reverse entry, never the allowed opposite exit.
        long_cfg = config(allow_already_triggered=True, buffer_pts=0, stop_loss_pct=0,
                          profit_target_value=0, side_mode="long")
        long_only = ContinuationEngine(Path(self.temp.name) / "historical-long-only.json")
        long_only.reconcile(raw_result([historical], open_position=True), long_cfg)
        blocked = long_only.tick(context_key(long_cfg), quote(100.0005, 0))
        self.assertEqual([o["type"] for o in blocked["outcomes"]], ["exit", "side_block"])
        self.assertIsNone(long_only._state["sessions"][context_key(long_cfg)]["position"])

    def test_new_monitor_processes_same_quote_once_without_repeating_fill(self):
        cfg = config(allow_already_triggered=True, already_triggered_max_pct=1,
                     buffer_pts=0, stop_loss_pct=0, profit_target_value=0)
        self.engine.reconcile(raw_result([pending("buy", 99)]), cfg)
        key = context_key(cfg)
        entered = self.engine.tick(key, quote(100, 0))
        self.assertTrue(entered["changed"])
        self.assertEqual(self.engine._state["sessions"][key]["position"]["sign"], 1)

        historical = pending("sell", 100, valid_t=at(-3600), kind="historical_break",
                             trigger_t=at(-1800))
        # Reconciliation installs the new triggered SELL but the scan's own quote
        # is exactly the quote already applied to the previous monitor.
        self.engine.reconcile(raw_result([historical]), cfg)
        flipped = self.engine.tick(key, quote(100, 0))
        self.assertFalse(flipped.get("duplicate", False))
        self.assertEqual([o["type"] for o in flipped["outcomes"]], ["exit", "entry"])
        self.assertEqual(flipped["outcomes"][1]["kind"], "already_triggered_flip")
        session = self.engine._state["sessions"][key]
        self.assertEqual(session["position"]["sign"], -1)
        trade_count = len(session["trades"])
        revision = session["revision"]

        duplicate = self.engine.tick(key, quote(100, 0))
        self.assertTrue(duplicate["duplicate"])
        self.assertEqual(len(session["trades"]), trade_count)
        self.assertEqual(session["revision"], revision)

    def test_bad_quotes_fail_closed_but_expired_monitor_does_not_block_ltp_cross(self):
        self.engine.reconcile(raw_result(), config())
        key = context_key(config())
        revision = self.engine._state["sessions"][key]["revision"]
        for bad in (quote(102, 0, "stale"), quote(None, 1, "unavailable"),
                    quote(102, None, "unknown_time")):
            outcome = self.engine.tick(key, bad)
            self.assertFalse(outcome["processed"])
            self.assertEqual(self.engine._state["sessions"][key]["revision"], revision)
        self.engine.tick(key, quote(102, 10))
        old = self.engine.tick(key, quote(103, 9))
        self.assertEqual(old["reason"], "out_of_order_quote")
        stale_monitor = raw_result()
        stale_monitor["in_process"]["quote_expires_at"] = at(-1)
        other = ContinuationEngine(Path(self.temp.name) / "monitor.json")
        other.reconcile(stale_monitor, config())
        outcome = other.tick(context_key(config()), quote(102, 0))
        self.assertTrue(outcome["monitor_stale"])
        self.assertTrue(outcome["changed"])
        self.assertIn("monitor_refresh_required", {item["type"] for item in outcome["outcomes"]})
        self.assertIn("entry", {item["type"] for item in outcome["outcomes"]})
        self.assertEqual(other._state["sessions"][context_key(config())]["position"]["entry_kind"], "ltp_break")

    def test_volume_filter_waits_for_complete_data_and_uses_rolling_formula(self):
        cfg = config(vol_filter_enabled=True, vol_lookback=3, vol_mult=1.5)
        raw = raw_result()
        raw["in_process"]["volume_filter"] = {"lookback": 3, "mult": 1.5,
                                               "seed": [100, 100], "seed_complete": True}
        self.engine.reconcile(raw, cfg)
        key = context_key(cfg)
        waiting = self.engine.tick(key, quote(102, 0, bar_volume=1000, volume_complete=False))
        self.assertEqual(waiting["outcomes"][0]["type"], "volume_unavailable")
        self.assertIsNone(self.engine._state["sessions"][key]["position"])
        # current=100, rolling mean=(100+100+100)/3; 100 < 1.5*100.
        filtered = self.engine.tick(key, quote(102, 1, bar_volume=100, volume_complete=True))
        self.assertEqual(filtered["outcomes"][0]["type"], "filtered")
        other = ContinuationEngine(Path(self.temp.name) / "volume-pass.json")
        other.reconcile(raw, cfg)
        passed = other.tick(context_key(cfg), quote(102, 0, bar_volume=300, volume_complete=True))
        self.assertEqual(passed["outcomes"][0]["type"], "entry")

    def test_reconciliation_flags_and_preserves_ltp_trade(self):
        self.engine.reconcile(raw_result(), config())
        key = context_key(config())
        entered = self.engine.tick(key, quote(102, 0))
        entry_id = entered["outcomes"][0]["entry_id"]
        recalculated = raw_result()
        recalculated["to"] = at(-30)
        recalculated["trades"] = [{
            "reason": "target", "side": "long", "entry_t": at(-3500), "entry_px": 101.02,
            "exit_t": at(-40), "exit_px": 110, "total_qty": 49, "key": "wt", "pnl": 100,
            "signal_id": entry_id, "valid_t": at(-7200), "entries_detail": [],
        }]
        recalculated["continuation_state"] = {"cash": 100100, "recovery_pending": 0, "position": None}
        result = self.engine.reconcile(recalculated, config())
        codes = {item["code"] for item in result["continuation"]["reconciliation"]}
        self.assertIn("recalculated_exit_while_open", codes)
        self.assertEqual(result["continuation"]["open_positions"], 1)
        self.assertEqual(result["trades"][-1]["entry_id"], entry_id)
        self.assertEqual(result["trades"][-1]["reason"], "open (estimate)")
        # The complete recalculated sequence remains available for read-only
        # display even though the actual persistent LTP position is preserved.
        self.assertEqual(result["backtest_trades"], recalculated["trades"])
        self.assertIsNot(result["backtest_trades"], result["trades"])
        ledger_before = copy.deepcopy(self.engine._state["sessions"][key])
        result["backtest_trades"].clear()
        result["backtest_trades"].append({"side": "short", "reason": "display-only"})
        self.assertEqual(self.engine._state["sessions"][key], ledger_before)
        self.assertNotIn("backtest_trades", ledger_before)
        self.assertEqual(result["trades"][-1]["entry_id"], entry_id)

    def test_nsei_recalculated_history_is_read_only_and_keeps_ltp_ledger(self):
        cfg = config(symbol="^NSEI", interval="1m", stop_loss_pct=0,
                     profit_target_value=0)
        initial = raw_result([pending("sell", 25700, valid_t=at(-7000))], open_position=True)
        initial["symbol"] = "^NSEI"
        self.engine.reconcile(initial, cfg)
        key = context_key(cfg)
        flipped = self.engine.tick(key, quote(25690, 0))
        self.assertIn("ltp_flip", {item.get("kind") for item in flipped["outcomes"]})
        session = self.engine._state["sessions"][key]
        ledger_trades = copy.deepcopy(session["trades"])
        ledger_position = copy.deepcopy(session["position"])

        recalculated = raw_result()
        recalculated["symbol"] = "^NSEI"
        recalculated["trades"] = [
            {"side": "long", "reason": "target", "entry_t": at(-9000),
             "exit_t": at(-8000), "entry_px": 25580.15, "exit_px": 25600,
             "total_qty": 65, "key": "wt", "pnl": 10, "entries_detail": []},
            {"side": "short", "reason": "target", "entry_t": at(-7000),
             "exit_t": at(-6000), "entry_px": 25650, "exit_px": 25620,
             "total_qty": 60, "key": "wt", "pnl": 20, "entries_detail": []},
            {"side": "long", "reason": "eod", "entry_t": at(-5000),
             "exit_t": at(-4000), "entry_px": 25610, "exit_px": 25690,
             "total_qty": 65, "key": "wt", "pnl": 30, "entries_detail": []},
        ]
        result = self.engine.reconcile(recalculated, cfg)
        self.assertEqual(len(result["backtest_trades"]), 3)
        self.assertEqual(result["backtest_trades"][1]["side"], "short")
        self.assertEqual(result["backtest_trades"][1]["entry_px"], 25650)
        self.assertEqual(result["trades"][-1]["entry_kind"], "ltp_flip")
        self.assertEqual(session["trades"], ledger_trades)
        self.assertEqual(session["position"], ledger_position)

    def test_resync_replaces_only_requested_symbol_and_supports_flat_manual_reset(self):
        cfg = config()
        other_cfg = config(symbol="OTHER.NS")
        other_raw = raw_result()
        other_raw["symbol"] = "OTHER.NS"
        self.engine.reconcile(other_raw, other_cfg)
        self.engine.reconcile(raw_result(), cfg)
        self.engine.tick(context_key(cfg), quote(102, 0))
        old_position = copy.deepcopy(self.engine._state["sessions"][context_key(cfg)]["position"])
        other_before = copy.deepcopy(self.engine._state["sessions"][context_key(other_cfg)])

        latest = raw_result(open_position=True)
        latest["to"] = at(-30)
        result = self.engine.reconcile(latest, cfg, resync=True, resync_reason="manual")
        current = self.engine._state["sessions"][context_key(cfg)]
        self.assertEqual(current["position"]["entry_kind"], "backtest_open")
        self.assertNotEqual(current["position"]["entry_id"], old_position["entry_id"])
        self.assertEqual(result["continuation"]["reconciliation"], [])
        resync = result["continuation"]["last_resync"]
        self.assertEqual(resync["reason"], "manual")
        self.assertEqual(resync["discarded_position"]["entry_id"], old_position["entry_id"])
        self.assertEqual(resync["discarded_position"]["quantity"], old_position["qty"])
        self.assertEqual(self.engine._state["sessions"][context_key(other_cfg)], other_before)

        # An ordinary same-symbol scan keeps the newly adopted ledger and only
        # retains the resync audit; it does not reset again.
        adopted_id = current["position"]["entry_id"]
        again = self.engine.reconcile(latest, cfg)
        self.assertEqual(again["continuation"]["open_positions"], 1)
        self.assertEqual(self.engine._state["sessions"][context_key(cfg)]["position"]["entry_id"], adopted_id)
        self.assertEqual(again["continuation"]["last_resync"], resync)

        flat = ContinuationEngine(Path(self.temp.name) / "flat-manual.json")
        flat.reconcile(raw_result(), cfg)
        flat_result = flat.reconcile(raw_result(), cfg, resync=True, resync_reason="manual")
        self.assertEqual(flat_result["continuation"]["last_resync"]["reason"], "manual")
        self.assertIsNone(flat._state["sessions"][context_key(cfg)]["position"])

    def test_reset_context_atomically_empties_only_current_symbol(self):
        cfg, other_cfg = config(), config(symbol="OTHER.NS")
        other_raw = raw_result(); other_raw["symbol"] = "OTHER.NS"
        self.engine.reconcile(raw_result(), cfg)
        self.engine.reconcile(other_raw, other_cfg)
        self.engine.tick(context_key(cfg), quote(102, 0))
        other_before = copy.deepcopy(self.engine._state["sessions"][context_key(other_cfg)])
        before_file = self.path.read_bytes()
        with patch("research_continuation.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(ContinuationPersistenceError):
                self.engine.reset_context(cfg)
        self.assertEqual(self.path.read_bytes(), before_file)
        self.assertIn(context_key(cfg), self.engine._state["sessions"])

        # Reload the intact durable state after the simulated storage failure.
        # The successful reset must remain empty across another restart.
        self.engine = ContinuationEngine(self.path)
        outcome = self.engine.reset_context(cfg)
        self.assertTrue(outcome["removed"])
        self.assertTrue(outcome["had_open_position"])
        self.assertNotIn(context_key(cfg), self.engine._state["sessions"])
        self.assertEqual(self.engine._state["sessions"][context_key(other_cfg)], other_before)
        restarted = ContinuationEngine(self.path)
        self.assertIsNone(restarted.restore(cfg))
        self.assertIsNotNone(restarted.restore(other_cfg))
        unchanged = self.path.read_bytes()
        self.assertFalse(restarted.reset_context(cfg)["removed"])
        self.assertEqual(self.path.read_bytes(), unchanged)

    def test_select_all_reset_is_atomic_and_limited_to_explicit_contexts(self):
        selected = [config(symbol="HAL.NS", interval="1m"),
                    config(symbol="^NSEI", interval="1m")]
        unrelated = config(symbol="OTHER.NS", interval="1m")
        for cfg in selected + [unrelated]:
            raw = raw_result(); raw["symbol"] = cfg["symbol"]
            self.engine.reconcile(raw, cfg)
        unrelated_before = copy.deepcopy(self.engine._state["sessions"][context_key(unrelated)])
        before_file = self.path.read_bytes()
        with patch("research_continuation.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(ContinuationPersistenceError):
                self.engine.reset_contexts(selected)
        self.assertEqual(self.path.read_bytes(), before_file)
        self.assertIn(context_key(selected[0]), self.engine._state["sessions"])
        self.assertIn(context_key(selected[1]), self.engine._state["sessions"])

        # Reload after the intentional failed write, then verify one successful
        # commit removes both requested contexts and only those contexts.
        self.engine = ContinuationEngine(self.path)
        outcome = self.engine.reset_contexts(selected)
        self.assertTrue(outcome["removed"])
        self.assertEqual(outcome["requested_count"], 2)
        self.assertEqual(outcome["removed_count"], 2)
        self.assertEqual([(r["symbol"], r["interval"]) for r in outcome["results"]],
                         [("HAL.NS", "1m"), ("^NSEI", "1m")])
        for cfg in selected:
            self.assertNotIn(context_key(cfg), self.engine._state["sessions"])
        self.assertEqual(self.engine._state["sessions"][context_key(unrelated)], unrelated_before)
        restarted = ContinuationEngine(self.path)
        self.assertTrue(all(restarted.restore(cfg) is None for cfg in selected))
        self.assertIsNotNone(restarted.restore(unrelated))
        unchanged = self.path.read_bytes()
        noop = restarted.reset_contexts(selected)
        self.assertFalse(noop["removed"])
        self.assertEqual(noop["removed_count"], 0)
        self.assertEqual(self.path.read_bytes(), unchanged)
        for invalid in ([], [{}], selected + selected, selected * 26):
            with self.subTest(invalid_count=len(invalid)):
                with self.assertRaises(ContinuationError):
                    restarted.reset_contexts(invalid)

    def test_save_failure_rolls_back_memory_and_keeps_previous_file(self):
        self.engine.reconcile(raw_result(), config())
        key = context_key(config())
        before = self.path.read_bytes()
        revision = self.engine._state["sessions"][key]["revision"]
        with patch("research_continuation.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(ContinuationPersistenceError):
                self.engine.tick(key, quote(102, 0))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.engine._state["sessions"][key]["revision"], revision)
        self.assertIsNone(self.engine._state["sessions"][key]["position"])

        self.engine = ContinuationEngine(self.path)
        entered = self.engine.tick(key, quote(102, 0))
        old_entry_id = entered["outcomes"][0]["entry_id"]
        before_resync = self.path.read_bytes()
        with patch("research_continuation.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(ContinuationPersistenceError):
                self.engine.reconcile(raw_result(open_position=True), config(),
                                      resync=True, resync_reason="manual")
        self.assertEqual(self.path.read_bytes(), before_resync)
        self.assertEqual(self.engine._state["sessions"][key]["position"]["entry_id"], old_entry_id)
        self.assertNotIn("last_resync", self.engine._state["sessions"][key])

    def test_serialization_and_structural_corruption_fail_closed(self):
        bad = raw_result()
        bad["metrics"]["not_finite"] = float("nan")
        with self.assertRaises(ContinuationPersistenceError):
            self.engine.reconcile(bad, config())
        self.assertEqual(self.engine._state["sessions"], {})
        self.path.write_text(json.dumps({"version": 1, "sessions": {"broken": {"trades": []}}}))
        corrupted = ContinuationEngine(self.path)
        self.assertTrue(corrupted.persistence_error)
        with self.assertRaises(ContinuationPersistenceError):
            corrupted.restore(config())

    def test_logic_contract_is_reviewed_and_complete(self):
        self.assertEqual(set(logic_fingerprints()), set(LOGIC_FUNCS))
        self.assertTrue(all(logic_fingerprints().values()))
        self.assertEqual(self.engine.logic_health(context_key(config())), [])
        for setting in ("allow_already_triggered", "already_triggered_max_pct", "vol_filter_enabled",
                        "exit_on_opposite", "sizing_mode", "stop_loss_pct"):
            self.assertIn(setting, SETTINGS_KNOWN)
        self.assertIn("already_triggered", ENTRY_KINDS)
        self.assertIn("already_triggered_flip", ENTRY_KINDS)
        self.assertIn("opp_signal", EXIT_REASONS)


class QuoteAndPendingTests(unittest.TestCase):
    def test_quote_age_classification_preserves_price_precision(self):
        base = {"quote_time": at(-10), "quote_source": "1m", "bar_volume": None,
                "volume_complete": None}
        with patch.object(routes.time, "time", return_value=NOW.timestamp()), \
             patch.object(routes, "get_live_quote", return_value={**base, "ltp": 100.123456}) as fetch:
            result = routes._continuation_quote("TEST.NS")
            self.assertEqual(result["ltp_status"], "ok")
            self.assertEqual(result["ltp"], 100.123456)
            self.assertIsNotNone(datetime.fromisoformat(result["quote_response_at_utc"]))
            self.assertTrue(fetch.call_args.kwargs["preserve_precision"])
        for quote_time, expected in [(at(-181), "stale"), (at(31), "invalid_time"), (None, "unknown_time")]:
            with self.subTest(expected=expected), \
                 patch.object(routes.time, "time", return_value=NOW.timestamp()), \
                 patch.object(routes, "get_live_quote", return_value={**base, "ltp": 102, "quote_time": quote_time}):
                self.assertEqual(routes._continuation_quote("TEST.NS")["ltp_status"], expected)

    def test_timestamped_quote_aggregates_only_complete_forming_bar_volume(self):
        index = pd.date_range(NOW - timedelta(minutes=2), periods=3, freq="1min")
        frame = pd.DataFrame({"Close": [100, 101, 102], "Volume": [10, 20, 30]}, index=index)
        with patch.object(research_data, "_yf_download", return_value=frame):
            result = research_data.get_live_quote("TEST.NS", volume_start=index[0].isoformat(), preserve_precision=True)
        self.assertEqual(result["quote_source"], "1m")
        self.assertEqual(result["bar_volume"], 60)
        self.assertTrue(result["volume_complete"])
        with patch.object(research_data, "_yf_download", return_value=frame):
            partial = research_data.get_live_quote("TEST.NS", volume_start=(index[0] - timedelta(minutes=1)).isoformat())
        self.assertFalse(partial["volume_complete"])

    def test_ledger_disclosure_markup_and_persistent_wiring(self):
        with app.app.test_client() as client:
            html = client.get("/research/continuation").get_data(as_text=True)
        self.assertIn('<details id="continuationLedgerDisclosure" open>', html)
        self.assertIn('Persistent simulation ledger · show / hide', html)
        self.assertIn('id="continuationLedgerSummary"', html)
        self.assertIn("const CONTINUATION_LEDGER_DISCLOSURE_KEY = 'continuation_ledger_disclosure_v1'", html)
        self.assertIn("panel.addEventListener('toggle'", html)
        self.assertIn("localStorage.getItem(CONTINUATION_LEDGER_DISCLOSURE_KEY) !== 'closed'", html)
        self.assertIn('initContinuationLedgerDisclosure();', html)
        self.assertIn("summaryState.textContent = '· direct LTP signal processing'", html)
        self.assertIn('id="continuationResync"', html)
        self.assertIn("continuationResyncRequest = {symbol, interval, reason:'manual'}", html)
        self.assertIn('resync_persistent:true', html)
        self.assertIn('const resync = c.last_resync;', html)
        self.assertNotIn('id="continuationAutoResync"', html)
        self.assertNotIn('id="continuationReconciliation"', html)
        self.assertNotIn('reconciliationNote', html)
        self.assertNotIn('signals wait for full scan', html)

    def test_ltp_poll_checkbox_is_independent_of_continuous_full_scans(self):
        with app.app.test_client() as client:
            html = client.get("/research/continuation").get_data(as_text=True)
        self.assertIn("LTP polling is independent of continuous recalculation", html)
        self.assertIn("setContinuationState('LTP ONLY'", html)
        self.assertIn("if (($('continuationAuto').checked || $('continuationLtpPoll').checked) && !resetHeld) runBacktest();", html)
        self.assertIn("if (!$('continuationAuto').checked && !$('run').disabled) runBacktest();", html)
        self.assertIn("$('continuationLtpPoll').checked = false;", html)
        self.assertNotIn("LTP poll waiting: continuous recalculation is off.", html)
        self.assertNotIn("if (!CONTINUATION || !$('continuationAuto').checked || !$('continuationLtpPoll').checked)", html)
        self.assertNotIn("(!manual && (!$('continuationAuto').checked || !$('continuationLtpPoll').checked))", html)
        self.assertIn("shouldContinuationRefreshMonitor(quote)", html)
        self.assertIn("quote.data?.in_process?.quote_expires_at", html)
        self.assertIn("New strategy bar reached; refreshing closed-bar WT signals", html)
        self.assertNotIn("Closed-bar refresh required · crossed old signal not applied", html)

    def test_trade_times_use_instant_aware_ist_formatting(self):
        with app.app.test_client() as client:
            html = client.get("/research/continuation").get_data(as_text=True)
        self.assertIn('function tradeTimeMs(value)', html)
        self.assertIn('function fmtTradeTime(value)', html)
        self.assertIn("iso : iso + '+05:30'", html)
        self.assertIn('milliseconds + 5.5 * 60 * 60 * 1000', html)
        self.assertIn('<td>${fmtTradeTime(t.entry_t)}</td>', html)
        self.assertIn('<td>${fmtTradeTime(t.exit_t)}</td>', html)
        self.assertIn("${fmtTradeTime(e.t)}", html)
        self.assertIn("${fmtTradeTime(e.t_out)}", html)
        self.assertIn("th('entry_t', 'Entry time (IST)')", html)
        self.assertIn("th('exit_t', 'Exit time (IST)')", html)
        self.assertIn("TIME_SORT_KEYS.has(key) ? tradeTimeMs", html)

    def test_common_reset_and_newest_first_display_wiring(self):
        with app.app.test_client() as client:
            html = client.get("/research/continuation").get_data(as_text=True)
        self.assertEqual(html.count('id="continuationResync"'), 1)
        self.assertEqual(html.count('id="continuationCommonReset"'), 1)
        self.assertIn('Common reset · clear current symbol', html)
        self.assertIn('Resync from Backtest · repopulates blocks', html)
        self.assertIn('empties Trades + All signals + In Process', html)
        self.assertIn("fetch('/research/api/continuation/reset'", html)
        self.assertIn('sessionStorage.removeItem(BT_RESULT_KEY)', html)
        self.assertIn("renderTrades([], 'simple');", html)
        self.assertIn('renderEvents([]);', html)
        self.assertIn("$('inProcessBody').replaceChildren();", html)
        self.assertIn('haltContinuationBrowserWorkflows(', html)
        self.assertIn('const workflowPreferences = {', html)
        self.assertIn("paperPreview: $('continuationPaperPreview').checked,", html)
        self.assertIn("$('continuationPaperPreview').checked = workflowPreferences.paperPreview;", html)
        self.assertIn('await loadPaperPreview();', html)
        self.assertIn('setContinuationResetHold(actionCfg);', html)
        self.assertIn('resetEntry.data = null;', html)
        self.assertIn('RESET EMPTY · ${String(resetEntry.symbol).toUpperCase()} · ${resetEntry.interval} ledger removed', html)
        self.assertIn("const CONTINUATION_RESET_ALL_KEY = '__ALL_CONTEXTS__';", html)
        self.assertIn('all.textContent = `Select all · ${entries.length} symbol+TF contexts`;', html)
        self.assertIn('function continuationActionTargets()', html)
        self.assertIn('body:JSON.stringify(resetAll ? {reset_all:true, contexts:targets} : actionCfg)', html)
        self.assertIn('This is ONE atomic request: either every selected ledger is removed or none is.', html)
        self.assertIn('data.removed_count || 0', html)
        self.assertIn("$('continuationResync').disabled = resetAll;", html)
        self.assertIn('continuationUpdateActionTarget();', html)
        self.assertIn('id="continuationActionSymbol"', html)
        self.assertIn('Reset / Resync target', html)
        self.assertIn('let continuationActionTargetKey = null;', html)
        self.assertIn('return targetEntry ? continuationEntryActionConfig(targetEntry)', html)
        self.assertIn('return {...base, symbol:entry?.symbol, interval:entry?.interval};', html)
        self.assertIn("$('continuationActionSymbol').addEventListener('change'", html)
        self.assertIn("continuationResyncRequest = {symbol, interval, reason:'manual'};", html)
        self.assertIn("continuationResyncRequest?.symbol === targetSymbol && continuationResyncRequest?.interval === cfg.interval", html)
        self.assertIn('row.symbol === resyncRequest.symbol && row.interval === resyncRequest.interval', html)
        # The trade source is now a permanent, visible control (it used to be
        # hidden until a symbol was expanded, which read as "Trades is broken").
        self.assertIn('id="continuationHistorySource"', html)
        self.assertIn('LTP ledger · only real simulated fills', html)
        self.assertIn('Backtest history · every simulated trade', html)
        self.assertIn('? (data.backtest_trades || []) : (data.trades || [])', html)
        self.assertIn('BACKTEST HISTORY · read only', html)
        self.assertIn('Not LTP fills and never written to the ledger', html)
        self.assertIn("$('continuationHistorySource').addEventListener('change'", html)
        self.assertIn('function continuationResetHeld(cfg)', html)
        self.assertIn("$('run').addEventListener('click', () => { clearContinuationResetHold(); runBacktest(); });", html)
        self.assertIn('Enabled preferences retained; press Scan now to resume.', html)
        self.assertIn('Reset hold blocks automatic recalculation.', html)
        self.assertIn('indexed.slice().sort(continuationTradeNewestFirst)', html)
        self.assertNotIn('indexed.slice().reverse()', html)
        self.assertIn('.sort(continuationSignalNewestFirst)', html)
        self.assertIn('TRADES_SORT.length = 0; EVENTS_SORT.length = 0; expandedTradeSigs.clear();', html)
        self.assertIn('Older opposite pending · kept by Same-Direction rule', html)
        self.assertIn('const quoteTradable = !quoteStatus || quoteStatus === \'ok\';', html)
        self.assertIn('`Quote ${quoteStatus} · ${crossed ? \'level crossed but not tradable\' : \'waiting for a fresh quote\'}`', html)
        self.assertIn("simpleStatus = 'Market now · within Max difference ' + Number(cfg.already_triggered_max_pct) + '%';", html)
        self.assertIn('const engineNotes = {', html)
        self.assertIn("consumed: 'Already consumed · no duplicate entry',", html)
        self.assertIn('const engineFinal = !!engineNotes[q.signal_state];', html)
        self.assertIn("if (engineFinal) { simpleStatus = engineNotes[q.signal_state]; simpleOrder = '—'; }", html)
        self.assertIn("if (liveTradeOn && !engineFinal && simpleOrder.endsWith(' MARKET'))", html)
        self.assertIn("const strategyMode = cfg.strategy_mode || data.strategy_mode || 'simple';", html)
        self.assertNotIn("simpleStatus = validQuote ? (crossed ? 'Level crossed' : 'Waiting for breakout') : 'Waiting for quote';", html)
        self.assertIn('pending JSON queue and Paper Trading are not changed', html)

    def test_verbose_explanations_use_clickable_info_popovers(self):
        with app.app.test_client() as client:
            html = client.get("/research/continuation").get_data(as_text=True)
        self.assertGreaterEqual(html.count('class="infoHelp"'), 12)
        self.assertIn('.infoHelpBody{position:fixed', html)
        self.assertIn('function positionInfoPopover(details)', html)
        self.assertIn('function initInfoPopovers()', html)
        self.assertIn('initInfoPopovers();', html)
        self.assertIn("event.key === 'Escape'", html)
        self.assertIn("document.addEventListener('scroll'", html)
        self.assertIn('aria-label="About scanning and LTP polling"', html)
        self.assertIn('aria-label="About In Process and Common reset"', html)
        self.assertIn('aria-label="About JSON Paper Preview"', html)
        self.assertIn('aria-label="About recovery cycle"', html)
        self.assertIn('aria-label="About pending candle rules"', html)
        self.assertEqual(html.count('id="inProcessNote"'), 1)
        self.assertEqual(html.count('id="paperPreviewStartModeHelp"'), 1)
        self.assertIn('id="paperPreviewStartModeHelp" class="infoHelpBody"', html)
        self.assertIn('!details.contains(event.target)', html)
        self.assertNotIn('<p class="mut">Independent JSON-to-paper simulation', html)
        self.assertNotIn('<p class="mut">Select one or both files.', html)
        self.assertNotIn('<p id="inProcessNote"', html)

    def test_primary_block_order_and_collapsible_json_viewers(self):
        with app.app.test_client() as client:
            html = client.get("/research/continuation").get_data(as_text=True)
        block_ids = [
            'inProcessBody', 'continuationTradesDisclosure',
            'continuationSignalsDisclosure', 'continuationPaperPreviewDisclosure',
            'snapshotViewerSection', 'wtAnalyticsWrap', 'continuationLedgerDisclosure',
            'orderActionsDisclosure',
        ]
        positions = [html.index(f'id="{block_id}"') for block_id in block_ids]
        self.assertEqual(positions, sorted(positions))
        json_opening_tag = html.split('<details id="snapshotViewerSection"', 1)[1].split('>', 1)[0]
        self.assertNotIn(' open', json_opening_tag)
        self.assertIn('JSON viewers · show / hide', html)
        self.assertIn('id="showPendingJson"', html)
        self.assertIn('id="showProcessedJson"', html)
        self.assertIn('id="snapshotRefresh"', html)
        self.assertIn('id="snapshotReset"', html)
        self.assertNotIn('{% if continuation %}<div><details class="infoHelp"', html)
        self.assertNotIn('snapshotSection', html)
        self.assertNotIn("$('wtFinalVerdict').after", html)
        self.assertIn('Analytics rebuilds stay inside their own container', html)

    def test_pnl_origin_tile_labels_scope_and_uses_ledger_breakdown(self):
        with app.app.test_client() as client:
            html = client.get("/research/continuation").get_data(as_text=True)
        self.assertIn('function continuationPnlOriginSummary(c, trades)', html)
        self.assertIn('function continuationPnlOriginCard(c, trades, fmt)', html)
        self.assertIn('P&amp;L by entry origin', html)
        self.assertIn('Realised + estimated open', html)
        self.assertIn("row('Backtest', 'backtest')", html)
        self.assertIn("row('Continuation', 'continuation')", html)
        self.assertIn('c.pnl_by_entry_origin', html)
        self.assertIn("trade.origin === 'ltp' ? 'continuation' : 'backtest'", html)
        self.assertIn('Attributed by position entry origin.', html)
        self.assertIn('continuationPnlOriginCard(c, data.trades, fmt)', html)

    def test_multi_symbol_watchlist_summaries_and_history_controls(self):
        with app.app.test_client() as client:
            html = client.get("/research/continuation").get_data(as_text=True)
        for text in (
            'id="continuationAddSymbol"', 'id="continuationSheetLoad"',
            'id="continuationLockAll"', 'id="continuationUnlockAll"',
            'id="continuationRemoveUnlocked"', 'id="continuationSaveSymbols"',
            'id="continuationCommonExchange"', 'id="continuationCommonTF"',
            'id="continuationApplyCommon"', 'continuationChangeRowExchange',
            'id="continuationToggleSymbols"', 'id="continuationSymbolWorkspace"',
            'id="continuationSymbolVisibility"', 'continuationToggleSymbolWorkspace',
            '▼ Open symbol manager (${count})', 'collapsed',
            'id="continuationSaveFeedback"', '⏳ Saving…', '✓ Saved ${data.count}',
            'continuationSetSymbolWorkspaceCollapsed', 'continuationInProcessSignalDisplay',
            '⏳ Scanning…', '✓ Scan complete', '▶ Retry scan',
            "continuationSetScanButton('idle');",
            'continuationSetScanButton(generation === continuationScanGeneration ? scanOutcome : \'idle\')',
            'display.simpleOrder', 'Same-side position open · waiting for exit',
            "const exchange = document.createElement('select')",
            'continuationApplyCommonToAll', 'US / Index / Crypto (no suffix)',
            '＋ Add symbol', '⬇ Add from GSheet', '💾 Save locked rows',
            '/research/api/continuation/symbols', '/research/api/continuation/portfolio/run',
            '/research/api/continuation/portfolio/ltp', '/research/api/continuation/portfolio/restore',
            "th('symbol', 'Symbol') + th('tf', 'TF')",
            'latest open or closed trade per symbol', 'continuationLatestBySymbol',
            '← All symbols', 'full history', 'Object.values(continuationPortfolioResults)',
            "'No pending order'", 'renderContinuationPortfolioInProcess(entries);',
            'if (Object.keys(quotes).length) await paperPreviewTick',
            'initContinuationSymbolControls();', 'await restoreContinuationPortfolio();',
        ):
            self.assertIn(text, html)
        self.assertIn('<th>Symbol</th><th>TF</th><th>Signal</th>', html)
        self.assertIn('locked rows are the active set', html.lower())
        self.assertIn('Separate from Paper Trading allocations', html)
        self.assertNotIn('Historical break · review current-LTP rule', html)

    def test_paper_tables_hide_and_open_independently(self):
        with app.app.test_client() as client:
            html = client.get("/research/continuation").get_data(as_text=True)
        for section in ('paperPositionsDisclosure', 'paperOrdersDisclosure', 'paperClosedDisclosure'):
            self.assertEqual(html.count(f'id="{section}"'), 1, section)
            self.assertIn(f'<details class="paperSection" id="{section}" open', html, section)
        # Each table owns its own disclosure instead of sharing one panel.
        pos = html.split('id="paperPositionsDisclosure"', 1)[1].split('</details>', 1)[0]
        self.assertIn('paperPreviewPositionsBody', pos)
        self.assertNotIn('paperPreviewOrdersBody', pos)
        self.assertNotIn('paperPreviewClosedBody', pos)
        orders = html.split('id="paperOrdersDisclosure"', 1)[1].split('</details>', 1)[0]
        self.assertIn('paperPreviewOrdersBody', orders)
        self.assertNotIn('paperPreviewClosedBody', orders)
        closed = html.split('id="paperClosedDisclosure"', 1)[1].split('</details>', 1)[0]
        self.assertIn('paperPreviewClosedBody', closed)
        self.assertNotIn('paperPreviewOrdersBody', closed)
        for count_id in ('paperPositionsCount', 'paperOrdersCount', 'paperClosedCount'):
            self.assertIn(f'id="{count_id}"', html, count_id)
        self.assertIn('const PAPER_SECTION_KEYS = {', html)
        self.assertIn("paperPositionsDisclosure: 'paper_positions',", html)
        self.assertIn("paperSectionKey(id){ return 'continuation_paper_section_' +", html)
        self.assertIn('function initPaperSectionDisclosures()', html)
        self.assertIn('initPaperSectionDisclosures();', html)
        self.assertIn("if (saved === '0') section.open = false;", html)
        self.assertIn('localStorage.setItem(paperSectionKey(id), section.open ? \'1\' : \'0\');', html)

    def test_removed_symbols_leave_the_aggregate_views(self):
        with app.app.test_client() as client:
            html = client.get("/research/continuation").get_data(as_text=True)
        # The panel is the source of truth: a removed row cannot keep showing a
        # persisted ledger in In Process, Trades or the cards.
        self.assertIn('function continuationPanelKeys(){', html)
        self.assertIn('function continuationPrunePortfolioResults(){', html)
        self.assertIn('function continuationSymbolsChanged(){', html)
        self.assertIn('return entries.filter(entry => keys.has(continuationPanelPair(entry)));', html)
        self.assertIn("remove.addEventListener('click', () => { continuationSymbolRows.splice(index, 1); continuationSaveSymbolDraft(); continuationSymbolsChanged(); });", html)
        for action in ('continuationLockAll', 'continuationUnlockAll', 'continuationRemoveUnlocked'):
            self.assertIn(f"$('{action}').addEventListener('click', () =>", html)
        self.assertIn('continuationSaveSymbolDraft(); continuationSymbolsChanged();', html)
        self.assertIn('continuationPrunePortfolioResults();', html.split('async function runContinuationPortfolio', 1)[1].split('async function refreshContinuationQuotes', 1)[0])
        self.assertIn('continuationPrunePortfolioResults();', html.split('async function restoreContinuationPortfolio()', 1)[1].split("/* ═══════════════ BOOT", 1)[0])
        # An empty panel must not fall back to "show everything".
        panel = html.split('function continuationPortfolioEntries(){', 1)[1].split('function continuationPrunePortfolioResults()', 1)[0]
        self.assertIn('if (!keys) return entries;', panel)
        self.assertNotIn('keys === null ? entries : []', panel)

    def test_symbol_manager_collapses_to_a_single_summary_line(self):
        with app.app.test_client() as client:
            html = client.get("/research/continuation").get_data(as_text=True)
        # The summary line stays outside the hidden workspace, so collapsing
        # never hides the active-set state, the scan button or progress.
        summary = html.index('id="continuationSymbolSummaryLine"')
        workspace = html.index('id="continuationSymbolWorkspace"')
        self.assertLess(summary, workspace)
        controls = html.split('id="continuationSymbolWorkspace"', 1)[1]
        for control in ('continuationLockAll', 'continuationUnlockAll',
                        'continuationRemoveUnlocked', 'continuationSaveSymbols',
                        'continuationCommonExchange', 'continuationApplyCommon',
                        'continuationSheetLoad'):
            self.assertIn(f'id="{control}"', controls, control)
        head = html.split('id="continuationSymbolSummaryLine"', 1)[1].split('id="continuationSymbolWorkspace"', 1)[0]
        for outside in ('continuationLockAll', 'continuationSaveSymbols',
                        'continuationCommonExchange', 'continuationSheetLoad'):
            self.assertNotIn(f'id="{outside}"', head, outside)
        self.assertIn('button.textContent = collapsed ? `▼ Open symbol manager (${count})` : \'▲ Hide symbol manager\';', html)
        self.assertIn("unsaved ? '● unsaved edits — press Save locked rows' : ''", html)
        # Only the user's own button may collapse the manager. A scan that
        # finishes while settings are being edited must leave it open.
        self.assertNotIn('continuationSetSymbolWorkspaceCollapsed(true);', html)
        # The user's own toggle is the only caller that flips the workspace.
        toggle = html.split('function continuationToggleSymbolWorkspace(){', 1)[1].split('async function continuationSaveLockedSymbols', 1)[0]
        self.assertIn('continuationSetSymbolWorkspaceCollapsed(!$(', toggle)
        for name, end in (('async function runContinuationPortfolio', 'async function refreshContinuationQuotes'),
                          ('async function restoreContinuationPortfolio()', '/* ═══════════════ BOOT'),
                          ('function continuationApplyToSymbol()', 'function continuationCloseSymbolPanel')):
            body = html.split(name, 1)[1].split(end, 1)[0]
            self.assertNotIn('continuationSetSymbolWorkspaceCollapsed', body, name)
        self.assertIn('continuationLastSavedSignature = continuationSymbolSignature();', html)

    def test_scan_answers_with_a_live_quote_refresh(self):
        with app.app.test_client() as client:
            html = client.get("/research/continuation").get_data(as_text=True)
        # A recycled scan quote must not leave the LTP column stale until the
        # next timer poll, which is what made metals look frozen.
        self.assertIn('async function refreshContinuationQuotes(entries)', html)
        self.assertIn('await refreshContinuationQuotes(successful)', html)
        refresh = html.split('async function refreshContinuationQuotes(entries)', 1)[1].split('async function pollContinuationPortfolio', 1)[0]
        self.assertIn("'/research/api/continuation/portfolio/ltp'", refresh)
        self.assertIn('renderContinuationPortfolio();', refresh)
        self.assertIn('Live LTP refreshed for', refresh)
        self.assertNotIn('continuationPortfolioProcessJsonAndPaper', refresh)
        # The refresh must stay read-only for JSON/Paper: no second fill path.
        scan = html.split('async function runContinuationPortfolio', 1)[1].split('async function pollContinuationPortfolio', 1)[0]
        self.assertIn('await refreshContinuationQuotes(successful)', scan)

    def test_closed_paper_positions_render_as_a_column_table(self):
        with app.app.test_client() as client:
            html = client.get("/research/continuation").get_data(as_text=True)
        self.assertIn('id="paperPreviewClosedBody"', html)
        self.assertIn('<th>Exit time (IST)</th><th>Symbol</th><th>Side</th><th>Qty</th>', html)
        self.assertIn('Closed paper detail · show / hide', html)
        self.assertNotIn('<summary>Closed paper positions · show / hide</summary>', html)
        self.assertIn("paperPreviewTableRows($('paperPreviewClosedBody'), closedTrades.map(t => {", html)
        self.assertIn("'No closed paper positions.', 10);", html)
        closed = html.split("paperPreviewTableRows($('paperPreviewClosedBody')", 1)[1].split("const closed = $('paperPreviewClosed');", 1)[0]
        for column in ('fmtTradeTime(t.exit_time_utc)', 'paperPreviewNumber(t.entry_price, 6)',
                       'fmtTradeTime(t.entry_time_utc)', 'paperPreviewNumber(t.exit_price, 6)',
                       'paperPreviewNumber(t.pnl)', 'pct'):
            self.assertIn(column, closed, column)

    def test_fast_ltp_and_scan_interval_options_preserve_safe_scheduling(self):
        with app.app.test_client() as client:
            html = client.get("/research/continuation").get_data(as_text=True)
        scan_options = html.split('<select id="continuationInterval"', 1)[1].split('</select>', 1)[0]
        ltp_options = html.split('<select id="continuationLtpInterval"', 1)[1].split('</select>', 1)[0]
        self.assertIn('<option value="15">15 sec</option>', scan_options)
        self.assertIn('<option value="30">30 sec</option>', scan_options)
        self.assertIn('<option value="240" selected>4 min</option>', scan_options)
        self.assertIn('<option value="5">5 sec</option>', ltp_options)
        self.assertIn('<option value="10">10 sec</option>', ltp_options)
        self.assertIn('<option value="15" selected>15 sec</option>', ltp_options)
        self.assertIn("const seconds = Number($('continuationInterval').value);", html)
        self.assertIn("const seconds = Number($('continuationLtpInterval').value);", html)
        self.assertIn('if (btn.disabled) return;', html)
        self.assertIn('if (continuationLtpAbort) {', html)
        self.assertIn("$('continuationLtpInterval').addEventListener('change'", html)
        self.assertIn("$('continuationInterval').addEventListener('change', scheduleContinuation)", html)
        self.assertIn('id="continuationPollingNotice"', html)
        self.assertIn('Full scans pause LTP polls. Yahoo/network delay and rate limits apply; returning to this tab triggers an enabled poll.', html)
        self.assertIn('same LTP processing cycle', html)
        self.assertIn('cannot force Yahoo to provide a newer quote or guarantee equal Trades/Paper fills', html)

    def test_timing_diagnostics_and_visible_tab_resume_are_wired(self):
        with app.app.test_client() as client:
            html = client.get("/research/continuation").get_data(as_text=True)
        for text in (
            'id="continuationTimingSummary"', 'id="continuationTimingDisclosure"',
            'id="continuationTimingBody"', 'Yahoo source quote',
            'Ledger committed', 'JSON preview written', 'Paper processed', 'Paper fill',
            'function renderContinuationTiming(quote, jsonResult, paperResult)',
            'quote.quote_response_at_utc || quote.quote_received_at',
            'quote.committed_at_utc', 'jsonResult.saved_at_utc',
            'tick.processed_at_utc', 'tick.fill_time_utc',
            'renderContinuationTiming(quote, previewResult, paperResult)',
            "document.addEventListener('visibilitychange'",
            "document.visibilityState !== 'visible'",
            'continuationResetHeld(continuationApplied)',
            'if (continuationLtpAbort) {',
            'pollContinuationLtp();',
            'return {ok:true, state:data.state, tickTiming:data.tick_timing || {}}',
        ):
            self.assertIn(text, html)

    def test_closed_frame_uses_bar_end_not_whether_next_row_arrived(self):
        index = pd.date_range("2026-12-02 17:16", periods=45, freq="1min",
                              tz="Asia/Kolkata")  # last row is 18:00
        frame = pd.DataFrame({"Close": [100] * 45}, index=index)
        at_1801 = pd.Timestamp("2026-12-02 18:01:05", tz="Asia/Kolkata")
        closed, forming, expiry = research_backtest._continuation_closed_frame(
            frame, "1m", now=at_1801)
        self.assertEqual(closed.index[-1], pd.Timestamp("2026-12-02 18:00", tz="Asia/Kolkata"))
        self.assertEqual(forming, pd.Timestamp("2026-12-02 18:01", tz="Asia/Kolkata"))
        self.assertEqual(expiry, pd.Timestamp("2026-12-02 18:02", tz="Asia/Kolkata"))

        extended = frame.copy()
        extended.loc[pd.Timestamp("2026-12-02 18:01", tz="Asia/Kolkata")] = [101]
        closed_with_next, forming_next, expiry_next = research_backtest._continuation_closed_frame(
            extended, "1m", now=at_1801)
        self.assertTrue(closed.equals(closed_with_next))
        self.assertEqual(forming, forming_next)
        self.assertEqual(expiry, expiry_next)

        before_close, _, _ = research_backtest._continuation_closed_frame(
            frame, "1m", now=pd.Timestamp("2026-12-02 18:00:59", tz="Asia/Kolkata"))
        self.assertEqual(before_close.index[-1], pd.Timestamp("2026-12-02 17:59", tz="Asia/Kolkata"))

    def test_1800_wt_signal_is_visible_at_1801_with_or_without_1801_row(self):
        signal_time = pd.Timestamp("2026-12-02 18:00", tz="Asia/Kolkata")
        index = pd.date_range("2026-12-02 17:16", periods=45, freq="1min",
                              tz="Asia/Kolkata")
        frame = pd.DataFrame({"Open": [100.0] * 45, "High": [100.5] * 45,
                              "Low": [99.0] * 45, "Close": [100.0] * 45,
                              "Volume": list(range(45))}, index=index)

        def computed(closed, _params):
            cross = pd.Series(None, index=closed.index, dtype=object)
            if signal_time in closed.index:
                cross.loc[signal_time] = "Bull Cross"
            return {"cross": cross, "wt1": pd.Series(-50.0, index=closed.index),
                    "wt2": pd.Series(-51.0, index=closed.index)}

        def monitor(data):
            return research_backtest._continuation_monitor(
                data, {}, 1.0, 20, "every", {"wt": True, "ce": False, "st": False},
                {"interval": "1m", "vol_filter_enabled": True, "vol_lookback": 20,
                 "vol_mult": 1.5, "wt_filter_enabled": False, "htf_filter_enabled": False,
                 "rsi_filter_enabled": False}, None, data["Volume"], [],
                now=pd.Timestamp("2026-12-02 18:01:05", tz="Asia/Kolkata"))

        with patch.object(research_backtest, "get_indicator") as get:
            get.return_value.compute.side_effect = computed
            without_next = monitor(frame)
            extended = frame.copy()
            extended.loc[pd.Timestamp("2026-12-02 18:01", tz="Asia/Kolkata")] = [100, 100.5, 99, 100, 45]
            with_next = monitor(extended)
            before_close = research_backtest._continuation_monitor(
                frame, {}, 1.0, 20, "every", {"wt": True, "ce": False, "st": False},
                {"interval": "1m", "vol_filter_enabled": False, "wt_filter_enabled": False,
                 "htf_filter_enabled": False, "rsi_filter_enabled": False}, None, frame["Volume"], [],
                now=pd.Timestamp("2026-12-02 18:00:59", tz="Asia/Kolkata"))

        for result in (without_next, with_next):
            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["last_closed_t"], str(signal_time))
            self.assertEqual(result["forming_bar_t"], str(signal_time + pd.Timedelta(minutes=1)))
            self.assertEqual(result["quote_expires_at"], str(signal_time + pd.Timedelta(minutes=2)))
            self.assertEqual(len(result["signals"]), 1, result)
            self.assertEqual(result["signals"][0]["valid_t"], str(signal_time))
            self.assertEqual(result["signals"][0]["level"], 100.5)
            self.assertEqual(result["volume_filter"]["seed"], list(frame["Volume"].iloc[-19:]))
        self.assertEqual(before_close["signals"], [])

    def test_same_direction_keeps_older_opposite_but_any_direction_replaces_it(self):
        index = pd.date_range("2026-12-03 00:40", periods=7, freq="1min", tz="Asia/Kolkata")
        frame = pd.DataFrame({
            "Open": [465.0] * 7, "High": [465.0, 465.58, 465.0, 465.0, 465.0, 465.0, 465.0],
            "Low": [464.9, 464.9, 464.9, 464.85, 464.9, 464.9, 464.9],
            "Close": [465.0] * 7,
        }, index=index)
        cross = pd.Series([None, "Bull Cross", None, "Bear Cross", None, None, None], index=index)
        computed = {"cross": cross, "wt1": pd.Series([-50.0] * 7, index=index),
                    "wt2": pd.Series([50.0] * 7, index=index)}
        same = research_backtest._continuation_pending_book(frame, {}, 0, 20, "same_dir", computed)
        any_dir = research_backtest._continuation_pending_book(frame, {}, 0, 20, "any_dir", computed)
        self.assertEqual([(q["dir"], q["valid_i"]) for q in same], [("buy", 1), ("sell", 3)])
        self.assertEqual(same[0]["level"], 465.58)
        self.assertEqual(same[1]["level"], 464.85)
        self.assertEqual([(q["dir"], q["valid_i"]) for q in any_dir], [("sell", 3)])

    def test_every_pending_rule_retains_all_unbroken_crosses(self):
        index = pd.date_range(NOW - timedelta(hours=4), periods=5, freq="h")
        frame = pd.DataFrame({
            "Open": [100] * 5, "High": [100, 100, 100.5, 100.5, 100.5],
            "Low": [99] * 5, "Close": [100] * 5,
        }, index=index)
        computed = {"cross": pd.Series([None, "Bull Cross", None, "Bull Cross", None], index=index),
                    "wt1": pd.Series([-50] * 5, index=index), "wt2": pd.Series([-51] * 5, index=index)}
        with patch.object(research_backtest, "get_indicator") as get:
            get.return_value.compute.return_value = computed
            every = research_backtest._continuation_pending_book(frame, {}, 1, 20, "every", computed)
            same = research_backtest._continuation_pending_book(frame, {}, 1, 20, "same_dir", computed)
        self.assertEqual([q["valid_i"] for q in every], [1, 3])
        self.assertEqual([q["valid_i"] for q in same], [3])
        self.assertTrue(all("_raw_level" not in q for q in every))


class PerSymbolSettingsTests(unittest.TestCase):
    """A row may override its own quantity/exits without touching other symbols."""

    def payload(self, **overrides):
        body = config()
        body["symbols"] = [
            {"symbol": "EURUSD=X", "interval": "1m"},
            {"symbol": "GBPUSD=X", "interval": "1m", "overrides": dict(overrides)},
        ]
        return body

    def test_overrides_apply_to_one_symbol_only(self):
        configs = routes._continuation_portfolio_configs(self.payload(fixed_qty=25, stop_loss_pct=1))
        by_symbol = {cfg["symbol"]: cfg for cfg in configs}
        self.assertEqual(by_symbol["EURUSD=X"]["fixed_qty"], config()["fixed_qty"])
        self.assertEqual(by_symbol["EURUSD=X"]["stop_loss_pct"], config()["stop_loss_pct"])
        self.assertEqual(by_symbol["GBPUSD=X"]["fixed_qty"], 25)
        self.assertEqual(by_symbol["GBPUSD=X"]["stop_loss_pct"], 1)
        # Untouched shared values still flow through.
        self.assertEqual(by_symbol["GBPUSD=X"]["commission_pct"], config()["commission_pct"])
        self.assertEqual(by_symbol["GBPUSD=X"]["interval"], "1m")

    def test_override_cannot_change_identity(self):
        # Identity keys are not part of the override surface, so a row can never
        # redirect another symbol/timeframe. The browser strips them as well.
        with self.assertRaises(ContinuationError):
            routes._continuation_portfolio_configs(self.payload(symbol="HAL.NS"))
        with self.assertRaises(ContinuationError):
            routes._continuation_portfolio_configs(self.payload(interval="1h"))
        configs = routes._continuation_portfolio_configs(self.payload(fixed_qty=25))
        self.assertEqual([cfg["symbol"] for cfg in configs], ["EURUSD=X", "GBPUSD=X"])
        self.assertEqual({cfg["interval"] for cfg in configs}, {"1m"})

    def test_unknown_override_is_rejected(self):
        with self.assertRaises(ContinuationError):
            routes._continuation_portfolio_configs(self.payload(delete_everything=True))
        with self.assertRaises(ContinuationError):
            routes._continuation_portfolio_configs({**config(), "symbols": [
                {"symbol": "EURUSD=X", "interval": "1m", "overrides": ["not", "a", "dict"]}]})

    def test_saved_rows_keep_their_overrides(self):
        import json
        temp = tempfile.TemporaryDirectory()
        old_file = routes.CONTINUATION_SYMBOLS_FILE
        routes.CONTINUATION_SYMBOLS_FILE = Path(temp.name) / "symbols.json"
        try:
            client = app.app.test_client()
            response = client.post("/research/api/continuation/symbols", json={"rows": [
                {"symbol": "EURUSD=X", "interval": "1m", "exchange": "_FX", "locked": True},
                {"symbol": "GBPUSD=X", "interval": "1m", "exchange": "_FX", "locked": True,
                 "overrides": {"fixed_qty": 25, "profit_target_value": 2}},
            ]})
            self.assertEqual(response.status_code, 200, response.get_json())
            stored = json.loads(routes.CONTINUATION_SYMBOLS_FILE.read_text())
            rows = {row["symbol"]: row for row in stored["rows"]}
            self.assertNotIn("overrides", rows["EURUSD=X"])
            self.assertEqual(rows["GBPUSD=X"]["overrides"],
                             {"fixed_qty": 25, "profit_target_value": 2})
        finally:
            routes.CONTINUATION_SYMBOLS_FILE = old_file
            temp.cleanup()


class PerSymbolSettingsUiTests(unittest.TestCase):
    def test_symbol_editing_reuses_the_left_settings_panel(self):
        with app.app.test_client() as client:
            html = client.get("/research/continuation").get_data(as_text=True)
        # No duplicate form: the real panel is the editor.
        self.assertNotIn('id="continuationSymbolSettings"', html)
        self.assertNotIn('symOverride_fixed_qty', html)
        self.assertNotIn('Apply to this symbol', html)
        for control in ('continuationSymbolEditing', 'continuationSymbolEditingDone',
                        'continuationSymbolEditingName'):
            self.assertIn(f'id="{control}"', html)
        self.assertIn('>Own settings</th>', html)
        self.assertIn('function continuationOpenSymbolInPanel(symbol, options = {})', html)
        self.assertIn('function continuationLoadConfigIntoPanel(cfg)', html)
        self.assertIn('function continuationPanelDiffOverrides(cfg)', html)
        self.assertIn('function continuationApplyToSymbol()', html)
        self.assertIn("continuationOpenSymbolInPanel(row.symbol, {scroll:true})", html)
        self.assertIn('function continuationOpenSettingsFromTrade(row)', html)
        # The panel's own Apply is per-symbol while a symbol is selected.
        self.assertIn("if (continuationSettingsSymbol) { if (continuationApplyToSymbol()) saveBtState(); return; }", html)
        self.assertIn("if (CONTINUATION && continuationSettingsSymbol) return continuationApplyToSymbol();", html)
        # Only differences from the shared config become overrides.
        diff = html.split('function continuationPanelDiffOverrides(cfg)', 1)[1].split('function continuationSettingsTargetRow()', 1)[0]
        self.assertIn('if (JSON.stringify(cfg[key]) === JSON.stringify(shared[key])) continue;', diff)
        self.assertIn('CONTINUATION_ROW_OVERRIDE_KEYS', diff)
        # Leaving per-symbol mode restores the shared values in the panel.
        close = html.split('function continuationCloseSymbolPanel(restoreShared = true)', 1)[1].split('function continuationUpdateSettingsBanner()', 1)[0]
        self.assertIn('continuationLoadConfigIntoPanel(continuationApplied);', close)
        # Applying must never trigger a scan on its own.
        apply_fn = html.split('function continuationApplyToSymbol()', 1)[1].split('function continuationOpenSettingsFromTrade', 1)[0]
        self.assertNotIn('runContinuationPortfolio(', apply_fn)
        self.assertNotIn('runBacktest(', apply_fn)

    def test_sizing_controls_match_the_mode_in_force(self):
        with app.app.test_client() as client:
            html = client.get("/research/continuation").get_data(as_text=True)
        # 'fixed' sizing always meant a rupee amount per trade, so the Quantity
        # box must stay available instead of being disabled by the default mode.
        self.assertIn('id="cfg_qty_row"', html)
        self.assertIn('id="cfg_amount_row"', html)
        self.assertIn('id="cfg_position_row"', html)
        self.assertIn('id="cfg_qty_effective"', html)
        self.assertIn('function continuationSyncSizingInputs()', html)
        sync = html.split('function continuationSyncSizingInputs()', 1)[1].split('function continuationReconcileQtyOverrides', 1)[0]
        self.assertIn("dim('cfg_qty_row', mode === 'qty')", sync)
        self.assertIn("dim('cfg_amount_row', mode === 'fixed')", sync)
        self.assertIn('is ignored', sync)
        self.assertIn("for (const id of ['cfg_qty', 'cfg_amount', 'cfg_position'])", html)
        # Opening a symbol must not silently drop the quantity it just loaded.
        self.assertIn("setRadio('pos_mode', cfg.sizing_mode);", html)
        self.assertIn('continuationSyncSizingInputs(); updateAppliedStatus();', html)

    def test_quantity_edit_is_honoured_or_reported_never_silently_ignored(self):
        with app.app.test_client() as client:
            html = client.get("/research/continuation").get_data(as_text=True)
        self.assertIn('function continuationReconcileQtyOverrides(overrides, cfg)', html)
        apply_fn = html.split('function continuationApplyToSymbol()', 1)[1].split('function continuationOpenSettingsFromTrade', 1)[0]
        self.assertIn('continuationReconcileQtyOverrides(overrides, cfg)', apply_fn)
        self.assertIn('✓ Saved to ${row.symbol} only', apply_fn)
        self.assertIn('continuationSyncSizingInputs();', apply_fn)
        reconcile = html.split('function continuationReconcileQtyOverrides(overrides, cfg)', 1)[1].split('function continuationOpenSettingsFromTrade', 1)[0]
        # A lone quantity edit switches the symbol to quantity sizing instead of
        # storing a value the run ignores.
        self.assertIn("overrides.sizing_mode = 'qty';", reconcile)
        self.assertIn('switched to Fixed quantity so the quantity is used', reconcile)
        # A quantity must never be dropped just because another setting changed.
        self.assertNotIn('delete overrides[key]', reconcile)

    def test_per_symbol_apply_result_is_not_overwritten_by_the_shared_status(self):
        with app.app.test_client() as client:
            html = client.get("/research/continuation").get_data(as_text=True)
        # updateAppliedStatus compares the whole panel with the shared config and
        # used to replace a successful per-symbol apply with "Changes not applied".
        status = html.split('function updateAppliedStatus()', 1)[1].split('function clearContinuationBlocks', 1)[0]
        self.assertIn('if (continuationSettingsSymbol) {', status)
        self.assertIn('continuationSettingsBanner', status)
        self.assertIn('return;', status)
        self.assertIn('let continuationSettingsBanner = null;', html)
        self.assertIn('continuationSettingsBanner = null;', html.split('function continuationCloseSymbolPanel', 1)[1].split('function continuationUpdateSettingsBanner', 1)[0])
        # The editing line offers a way back to the panel, which sits below the table.
        self.assertIn('id="continuationPanelJump"', html)
        self.assertIn("$('continuationPanelJump').addEventListener('click', () => {", html)

    def test_client_override_keys_cover_every_server_accepted_key(self):
        with app.app.test_client() as client:
            html = client.get("/research/continuation").get_data(as_text=True)
        block = html.split('const CONTINUATION_ROW_OVERRIDE_KEYS = [', 1)[1].split('];', 1)[0]
        keys = set(re.findall(r"'([a-z_0-9]+)'", block))
        # Recovery/trailing/filter edits used to be dropped because the diff
        # never carried a key the server was willing to accept.
        required = {'fixed_qty', 'base_qty', 'sizing_mode', 'position_amount', 'position_pct',
                    'stop_loss_pct', 'profit_target_mode', 'profit_target_value',
                    'recovery_enabled', 'recovery_cumulative', 'recovery_buffer_amount',
                    'recovery_trail_enabled', 'recovery_trail_premium', 'recovery_trail_step',
                    'trailing_enabled', 'trailing_start_pct', 'trailing_step_pct',
                    'vol_filter_enabled', 'rsi_filter_enabled', 'rsi_period',
                    'htf_filter_enabled', 'indicators', 'params', 'wt_pending_rule', 'heikin_ashi'}
        self.assertEqual(required - keys, set(), 'client is missing server-accepted override keys')
        allowed = routes.CONTINUATION_OVERRIDE_KEYS
        self.assertEqual(keys - set(allowed), set(), 'client offers keys the server rejects')

    def test_panel_loads_recovery_and_warns_before_rebuilding_history(self):
        with app.app.test_client() as client:
            html = client.get("/research/continuation").get_data(as_text=True)
        loader = html.split('function continuationLoadConfigIntoPanel(cfg)', 1)[1].split('function continuationPanelDiffOverrides', 1)[0]
        # Recovery is a select that encodes two booleans; a missing load made an
        # edited recovery rule look like it had been applied when it was not.
        self.assertIn("setVal('cfg_rec_mode', cfg.recovery_enabled ?", loader)
        self.assertIn("setVal('cfg_rec_buffer', cfg.recovery_buffer_amount);", loader)
        self.assertIn("setChk('cfg_rec_trail', cfg.recovery_trail_enabled);", loader)
        apply_fn = html.split('function continuationApplyToSymbol()', 1)[1].split('function continuationOpenSettingsFromTrade', 1)[0]
        self.assertIn('signal settings changed, rescan this symbol to rebuild its history', apply_fn)

    def test_new_symbols_join_the_next_scan_and_are_reported_while_waiting(self):
        with app.app.test_client() as client:
            html = client.get("/research/continuation").get_data(as_text=True)
        # Rows added after a scan started must be picked up by the next one.
        self.assertIn('function continuationRowsForRun()', html)
        self.assertIn('function continuationReportPendingSymbols()', html)
        changed = html.split('function continuationSymbolsChanged(){', 1)[1].split('function continuationReportPendingSymbols', 1)[0]
        self.assertIn('continuationReportPendingSymbols();', changed)
        report = html.split('function continuationReportPendingSymbols()', 1)[1].split('function ', 1)[0]
        self.assertIn('have no result yet and will run on', report)
        # The aggregate blocks only render answered symbols, so the card must
        # admit how many scheduled symbols have not been scanned yet.
        self.assertIn('scanned)', html)
        self.assertIn('Active symbols (${scheduled - pending}/${scheduled} scanned)', html)

    def test_background_scan_never_applies_the_panel_being_edited(self):
        with app.app.test_client() as client:
            html = client.get("/research/continuation").get_data(as_text=True)
        scan = html.split('async function runContinuationPortfolio(refreshRows = null, refreshing = false)', 1)[1].split('async function refreshContinuationQuotes', 1)[0]
        # The old code called applyContinuationSettings(false) on every scan,
        # which committed (or erased) the edited symbol's overrides.
        self.assertIn('if (!refreshing && !continuationSettingsSymbol) {', scan)
        self.assertIn('continuationSettingsSymbol = null;          // apply the shared config, not the row', scan)
        self.assertIn('continuationUpdateSettingsBanner();', scan)
        # A spot re-quote must leave the pending full-scan timer alone.
        self.assertIn('if (refreshing) { /* keep the pending full-scan timer untouched */ }', scan)
        self.assertNotIn('continuationApplyToSymbol(', scan)

    def test_apply_button_names_the_symbol_and_stays_usable_during_a_scan(self):
        with app.app.test_client() as client:
            html = client.get("/research/continuation").get_data(as_text=True)
        # A 31-symbol portfolio pass used to disable the only control that saves
        # an edit, leaving a greyed-out "Apply changed settings" with no target.
        scan = html.split('async function runContinuationPortfolio(refreshRows = null, refreshing = false)', 1)[1].split('async function refreshContinuationQuotes', 1)[0]
        self.assertNotIn("continuationSetScanButton('scanning'); $('applyContinuation').disabled = true;", scan)
        self.assertIn("continuationSetScanButton('scanning');", scan)
        self.assertIn('Apply stays usable during a portfolio scan', scan)
        banner = html.split('function continuationUpdateSettingsBanner()', 1)[1].split('function continuationApplyToSymbol()', 1)[0]
        self.assertIn('applyBtn.textContent = `✓ Apply to ${continuationSettingsSymbol} only`;', banner)
        self.assertIn('applyBtn.disabled = false;', banner)
        close = html.split('function continuationCloseSymbolPanel', 1)[1].split('function continuationUpdateSettingsBanner', 1)[0]
        self.assertIn("applyBtn.textContent = '✓ Apply changed settings';", close)

    def test_scan_progress_and_last_scan_timing_are_exposed(self):
        with app.app.test_client() as client:
            html = client.get("/research/continuation").get_data(as_text=True)
        # The scan is one long request, so the page polls real per-symbol progress
        # rather than showing a spinner that cannot be distinguished from a hang.
        self.assertIn('id="continuationScanProgress"', html)
        self.assertIn('id="continuationScanProgressDetail"', html)
        self.assertIn('/research/api/continuation/portfolio/progress', html)
        self.assertIn('function continuationStartProgressPoll()', html)
        self.assertIn('function continuationStopProgressPoll()', html)
        self.assertIn('continuationStartProgressPoll();', html)
        self.assertIn('function continuationRenderScanProgress(progress)', html)
        progress = html.split('function continuationRenderScanProgress(progress)', 1)[1].split('// While a portfolio scan runs', 1)[0]
        self.assertIn('elapsed', progress)
        self.assertIn('per symbol', progress)
        # Last scan time and how long it took are both shown, not just a timestamp.
        self.assertIn('id="continuationLastScan"', html)
        self.assertIn('id="continuationSchedule"', html)
        self.assertIn('function continuationRenderLastScan()', html)
        self.assertIn('took:', html)
        self.assertIn('function continuationDuration(seconds)', html)
        self.assertIn('continuationRenderLastScan();', html)

    def test_progress_route_reports_running_scan_and_final_duration(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_engine = routes.CONTINUATION_ENGINE
            old_file = routes.CONTINUATION_SYMBOLS_FILE
            routes.CONTINUATION_ENGINE = ContinuationEngine(Path(tmp) / "ledger.json")
            routes.CONTINUATION_SYMBOLS_FILE = Path(tmp) / "symbols.json"
            routes.CONTINUATION_ACTIVE = None
            routes.CONTINUATION_ACTIVE_MANY.clear()
            routes.CONTINUATION_STOP_EPOCH = 0
            routes.CONTINUATION_FETCH_LOCK = threading.Lock()
            routes.CONTINUATION_PORTFOLIO_PROGRESS.clear()
            body = {**config(), "stop_epoch": 0, "symbols": [
                {"symbol": "AMD", "interval": "1m"},
                {"symbol": "CTSH", "interval": "1m"},
                {"symbol": "AAPL", "interval": "1m"},
            ]}

            def fake_impl(cfg, active, df_override=None, raw_quote=None):
                time.sleep(0.05)
                class Response:
                    def get_json(self):
                        return {"ok": True, "continuation": {"applied_cfg": cfg}}
                return Response()

            seen = []
            try:
                with patch.object(routes, "_api_backtest_run_impl", fake_impl), \
                     patch.object(routes, "_continuation_prefetch_candles",
                                  lambda rows: ({}, {"batch": 0, "retry": 0, "cache": 0, "missing": []})):
                    client = app.app.test_client()
                    def watch():
                        for _ in range(3):
                            time.sleep(0.04)
                            seen.append(client.get("/research/api/continuation/portfolio/progress").get_json())
                    watcher = threading.Thread(target=watch)
                    watcher.start()
                    run = client.post(
                        "/research/api/continuation/portfolio/run", json=body).get_json()
                    watcher.join()
                self.assertEqual(run["requested"], 3)
                self.assertIsInstance(run["seconds"], float)
                busy = [entry for entry in seen if entry.get("busy")]
                self.assertTrue(busy, "progress should report a running scan")
                self.assertLessEqual(max(entry["done"] for entry in busy), 3)
                final = client.get("/research/api/continuation/portfolio/progress").get_json()
                self.assertFalse(final["busy"])
                self.assertEqual(final["done"], 3)
                self.assertEqual(final["requested"], 3)
                self.assertGreaterEqual(final["total_seconds"], 0.1)
                self.assertEqual(final["last_seconds"], final["total_seconds"])
                self.assertIn("finished_at", final)
            finally:
                routes.CONTINUATION_ENGINE = old_engine
                routes.CONTINUATION_SYMBOLS_FILE = old_file
                routes.CONTINUATION_PORTFOLIO_PROGRESS.clear()

    def test_portfolio_scan_prefetches_candles_once_and_never_drops_a_symbol(self):
        from unittest.mock import patch as _patch
        with tempfile.TemporaryDirectory() as tmp:
            old_engine, old_file = routes.CONTINUATION_ENGINE, routes.CONTINUATION_SYMBOLS_FILE
            routes.CONTINUATION_ENGINE = ContinuationEngine(Path(tmp) / "ledger.json")
            routes.CONTINUATION_SYMBOLS_FILE = Path(tmp) / "symbols.json"
            routes.CONTINUATION_ACTIVE = None
            routes.CONTINUATION_ACTIVE_MANY.clear()
            routes.CONTINUATION_STOP_EPOCH = 0
            routes.CONTINUATION_FETCH_LOCK = threading.Lock()
            routes._CANDLE_CACHE.clear()
            calls = {"batch": 0, "single": 0, "sizes": []}

            def candles(count=600):
                index = pd.date_range("2026-11-20", periods=count, freq="1min", tz="UTC")
                rng = np.random.default_rng(3)
                close = 100 + np.cumsum(rng.normal(0, 0.05, count))
                return [{"t": stamp.isoformat(), "o": value - 0.02, "h": value + 0.05,
                         "l": value - 0.05, "c": value, "v": 1000}
                        for stamp, value in zip(index, close)]

            def fake_batch(symbols, interval="1h", period="1mo", force_refresh=False):
                calls["batch"] += 1
                calls["sizes"].append(len(symbols))
                data = {symbol: candles() for symbol in symbols}
                if len(symbols) > 5:
                    data.pop(sorted(symbols)[3], None)      # one symbol missing from the basket
                return data

            def fake_single(symbol, interval="1h", period="1mo"):
                calls["single"] += 1
                return candles()

            symbols = [f"SYM{index}" for index in range(31)]
            body = {**config(), "stop_epoch": 0,
                    "symbols": [{"symbol": symbol, "interval": "1m"} for symbol in symbols]}
            client = app.app.test_client()
            try:
                with _patch.object(routes, "download_batch", fake_batch), \
                     _patch.object(routes, "download", fake_single), \
                     _patch.object(routes, "_continuation_prefetch_quotes", lambda configs, reqs: {}):
                    first = client.post("/research/api/continuation/portfolio/run", json=body).get_json()
                # One multi-symbol request, not one request per symbol.
                self.assertEqual(calls["batch"], 1)
                self.assertEqual(calls["sizes"], [31])
                self.assertEqual(first["requested"], 31)
                self.assertEqual(len(first["results"]), 31)
                report = first["prefetch"]
                self.assertEqual(report["batch"], 30)
                self.assertEqual(report["retry"], 1, "the symbol missing from the basket is retried alone")
                self.assertEqual(report["missing"], [])
                # A second pass inside the cache window must not hit the network at all.
                calls.update(batch=0, single=0, sizes=[])
                with _patch.object(routes, "download_batch", fake_batch), \
                     _patch.object(routes, "download", fake_single):
                    second = client.post("/research/api/continuation/portfolio/run", json=body).get_json()
                self.assertEqual(calls["batch"], 0)
                self.assertEqual(calls["single"], 0)
                self.assertEqual(second["prefetch"]["cache"], 31)
                self.assertEqual(len(second["results"]), 31)
            finally:
                routes.CONTINUATION_ENGINE, routes.CONTINUATION_SYMBOLS_FILE = old_engine, old_file
                routes._CANDLE_CACHE.clear()

    def test_prefetch_failure_falls_back_and_reports_every_symbol(self):
        from unittest.mock import patch as _patch
        with tempfile.TemporaryDirectory() as tmp:
            old_engine, old_file = routes.CONTINUATION_ENGINE, routes.CONTINUATION_SYMBOLS_FILE
            routes.CONTINUATION_ENGINE = ContinuationEngine(Path(tmp) / "ledger.json")
            routes.CONTINUATION_SYMBOLS_FILE = Path(tmp) / "symbols.json"
            routes.CONTINUATION_ACTIVE = None
            routes.CONTINUATION_ACTIVE_MANY.clear()
            routes.CONTINUATION_STOP_EPOCH = 0
            routes.CONTINUATION_FETCH_LOCK = threading.Lock()
            routes._CANDLE_CACHE.clear()
            body = {**config(), "stop_epoch": 0, "symbols": [
                {"symbol": "AAA", "interval": "1m"},
                {"symbol": "BBB", "interval": "1m"}]}
            client = app.app.test_client()

            def no_basket(*args, **kwargs):
                raise RuntimeError("Yahoo basket down")

            def no_data(*args, **kwargs):
                return []

            try:
                with _patch.object(routes, "download_batch", no_basket), \
                     _patch.object(routes, "download", no_data):
                    payload = client.post("/research/api/continuation/portfolio/run", json=body).get_json()
                # Nothing is silently skipped: both symbols come back, named, with errors.
                self.assertEqual(payload["requested"], 2)
                self.assertEqual(len(payload["results"]), 2)
                self.assertEqual(payload["prefetch"]["missing"], ["AAA", "BBB"])
                for item in payload["results"]:
                    self.assertFalse(item["ok"])
                    self.assertTrue(item["error"])
            finally:
                routes.CONTINUATION_ENGINE, routes.CONTINUATION_SYMBOLS_FILE = old_engine, old_file
                routes._CANDLE_CACHE.clear()

    def test_spot_requote_cannot_starve_the_full_scan_timer(self):
        with app.app.test_client() as client:
            html = client.get("/research/continuation").get_data(as_text=True)
        self.assertIn('let continuationNextFullScanAt = 0;', html)
        sched = html.split('function scheduleContinuation(){', 1)[1].split('function pauseContinuationLtp', 1)[0]
        self.assertIn('continuationNextFullScanAt > Date.now()', sched)
        self.assertIn('continuationNextFullScanAt = deadline;', sched)
        self.assertIn('Math.max(0, deadline - Date.now())', sched)
        self.assertIn('continuationNextFullScanAt = 0;   // a full scan restarts the interval', sched)

    def test_scan_no_longer_collapses_the_symbol_manager(self):
        with app.app.test_client() as client:
            html = client.get("/research/continuation").get_data(as_text=True)
        scan = html.split('async function runContinuationPortfolio(refreshRows = null, refreshing = false)', 1)[1].split('async function refreshContinuationQuotes', 1)[0]
        self.assertNotIn('continuationSetSymbolWorkspaceCollapsed(true)', scan)
        self.assertNotIn('Collapse the manager before a scan', html)
        # Collapsing remains a manual choice.
        self.assertIn('function continuationToggleSymbolWorkspace()', html)

class RouteWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "route-ledger.json"
        self.old_engine = routes.CONTINUATION_ENGINE
        routes.CONTINUATION_ENGINE = ContinuationEngine(self.path)
        routes.CONTINUATION_ACTIVE = None
        routes.CONTINUATION_ACTIVE_MANY.clear()
        routes.CONTINUATION_STOP_EPOCH = 0
        routes.CONTINUATION_FETCH_LOCK = threading.Lock()
        self.old_symbols_file = routes.CONTINUATION_SYMBOLS_FILE
        routes.CONTINUATION_SYMBOLS_FILE = Path(self.temp.name) / "symbols.json"
        self.app = app.app
        self.app.config.update(TESTING=True)

    def tearDown(self):
        routes.CONTINUATION_ACTIVE = None
        routes.CONTINUATION_ACTIVE_MANY.clear()
        routes.CONTINUATION_SYMBOLS_FILE = self.old_symbols_file
        routes.CONTINUATION_ENGINE = self.old_engine
        self.temp.cleanup()

    def test_saved_portfolio_rows_are_separate_and_validate_one_tf_per_symbol(self):
        client = self.app.test_client()
        rows = [{"symbol": "TEST.NS", "interval": "1h", "locked": True},
                {"symbol": "OTHER.NS", "interval": "15m", "locked": True}]
        saved = client.post("/research/api/continuation/symbols", json={"rows": rows})
        self.assertEqual(saved.status_code, 200, saved.get_json())
        self.assertEqual(saved.get_json()["count"], 2)
        restored = client.get("/research/api/continuation/symbols").get_json()
        self.assertEqual([(r["symbol"], r["interval"]) for r in restored["rows"]],
                         [("TEST.NS", "1h"), ("OTHER.NS", "15m")])
        duplicate = client.post("/research/api/continuation/symbols", json={"rows": [
            rows[0], {"symbol": "TEST.NS", "interval": "15m", "locked": True}]})
        self.assertEqual(duplicate.status_code, 400)
        self.assertIn("one timeframe per symbol", duplicate.get_json()["error"])

    def test_saved_index_exchange_metadata_survives_without_changing_yahoo_symbol(self):
        client = self.app.test_client()
        rows = [{"symbol": "^NSEI", "interval": "1m", "exchange": ".NS", "locked": True},
                {"symbol": "^GSPC", "interval": "5m", "exchange": "", "locked": True}]
        saved = client.post("/research/api/continuation/symbols", json={"rows": rows})
        self.assertEqual(saved.status_code, 200, saved.get_json())
        self.assertEqual([(r["symbol"], r["exchange"]) for r in saved.get_json()["rows"]],
                         [("^NSEI", ".NS"), ("^GSPC", "")])
        restored = client.get("/research/api/continuation/symbols").get_json()
        self.assertEqual([(r["symbol"], r["exchange"]) for r in restored["rows"]],
                         [("^NSEI", ".NS"), ("^GSPC", "")])
        legacy = client.post("/research/api/continuation/symbols", json={"rows": [
            {"symbol": "^NSEI", "interval": "1m", "locked": True}]})
        self.assertEqual(legacy.get_json()["rows"][0]["exchange"], ".NS")
        invalid = client.post("/research/api/continuation/symbols", json={"rows": [
            {"symbol": "^NSEI", "interval": "1m", "exchange": ".INVALID"}]})
        self.assertEqual(invalid.status_code, 400)
        self.assertIn("Unsupported watchlist exchange", invalid.get_json()["error"])

    def test_portfolio_scan_poll_restore_and_stop_keep_symbols_independent(self):
        shared = config()
        body = {**shared, "stop_epoch": 0, "symbols": [
            {"symbol": "TEST.NS", "interval": "1h"},
            {"symbol": "OTHER.NS", "interval": "15m"},
        ]}
        def raw_for_symbol(symbol, **kwargs):
            raw = raw_result(); raw["symbol"] = symbol
            return raw
        def quote_for_symbol(symbol, volume_start=None):
            return quote(102, 0, ltp_symbol=symbol)
        client = self.app.test_client()
        with patch.object(routes.backtest, "run", side_effect=raw_for_symbol), \
             patch.object(routes, "_continuation_quote", side_effect=quote_for_symbol):
            scanned = client.post("/research/api/continuation/portfolio/run", json=body).get_json()
            self.assertTrue(scanned["ok"], scanned)
            self.assertEqual(scanned["completed"], 2)
            self.assertEqual(len(routes.CONTINUATION_ACTIVE_MANY), 2)
            self.assertEqual({r["data"]["symbol"] for r in scanned["results"]},
                             {"TEST.NS", "OTHER.NS"})
            self.assertTrue(all(r["data"]["trades"][0]["entry_kind"] == "ltp_break"
                                for r in scanned["results"]))
            first_key = scanned["results"][0]["key"]
            second_key = scanned["results"][1]["key"]
            self.assertNotEqual(first_key, second_key)
            polled = client.post("/research/api/continuation/portfolio/ltp", json={}).get_json()
            self.assertTrue(polled["ok"], polled)
            self.assertEqual({r["symbol"] for r in polled["results"]}, {"TEST.NS", "OTHER.NS"})
            self.assertTrue(all(r["duplicate"] for r in polled["results"]))
        routes.CONTINUATION_ACTIVE_MANY.clear()  # Process restart clears active polling.
        routes.CONTINUATION_ENGINE = ContinuationEngine(self.path)
        restored = client.post("/research/api/continuation/portfolio/restore", json=body).get_json()
        self.assertTrue(all(r["ok"] for r in restored["results"]), restored)
        self.assertTrue(all(not r["data"]["continuation"]["server_active"]
                            for r in restored["results"]))
        stopped = client.post("/research/api/continuation/stop", json={}).get_json()
        self.assertTrue(stopped["stopped"])
        self.assertEqual(routes.CONTINUATION_ACTIVE_MANY, {})

    def test_scan_poll_stop_and_restart_restore(self):
        cfg = config()
        with patch.object(routes.backtest, "run", return_value=raw_result()), \
             patch.object(routes, "_continuation_quote", side_effect=[quote(100, 0), quote(102, 0), quote(102, 0)]):
            response = self.app.test_client().post("/research/api/continuation/run", json=cfg)
            self.assertTrue(response.get_json()["ok"], response.get_json())
            entered = self.app.test_client().post("/research/api/continuation/ltp", json={"symbol": "TEST.NS"}).get_json()
            self.assertTrue(entered["changed"], entered)
            self.assertEqual(entered["data"]["trades"][0]["entry_kind"], "ltp_break")
            duplicate = self.app.test_client().post("/research/api/continuation/ltp", json={"symbol": "TEST.NS"}).get_json()
            self.assertTrue(duplicate["duplicate"])
            stopped = self.app.test_client().post("/research/api/continuation/stop", json={}).get_json()
            self.assertTrue(stopped["stopped"])
            blocked = self.app.test_client().post("/research/api/continuation/ltp", json={"symbol": "TEST.NS"})
            self.assertEqual(blocked.status_code, 409)
            self.assertTrue(blocked.get_json()["stopped"])
            routes.CONTINUATION_ENGINE = ContinuationEngine(self.path)  # process restart
            restored = self.app.test_client().post("/research/api/continuation/restore", json=cfg).get_json()
            self.assertTrue(restored["ok"], restored)
            self.assertEqual(restored["result"]["trades"][0]["entry_kind"], "ltp_break")

    def test_full_scan_new_monitor_is_not_blocked_by_duplicate_quote(self):
        cfg = config(allow_already_triggered=True, already_triggered_max_pct=1,
                     buffer_pts=0, stop_loss_pct=0, profit_target_value=0)
        historical = pending("sell", 100, valid_t=at(-3600), kind="historical_break",
                             trigger_t=at(-1800))
        results = [raw_result([pending("buy", 99)]), raw_result([historical]), raw_result([historical])]
        with patch.object(routes.backtest, "run", side_effect=results), \
             patch.object(routes, "_continuation_quote", return_value=quote(100, 0)):
            first = self.app.test_client().post("/research/api/continuation/run", json=cfg).get_json()
            self.assertTrue(first["ok"], first)
            self.assertEqual(first["trades"][-1]["side"], "long")
            flipped = self.app.test_client().post("/research/api/continuation/run", json=cfg).get_json()
            self.assertTrue(flipped["ok"], flipped)
            self.assertTrue(flipped["continuation"]["scan_tick"]["changed"], flipped["continuation"])
            open_positions = [t for t in flipped["trades"] if t["reason"] == "open (estimate)"]
            self.assertEqual(len(open_positions), 1)
            self.assertEqual(open_positions[0]["side"], "short")
            self.assertEqual(open_positions[0]["entry_kind"], "already_triggered_flip")
            trade_count = len(flipped["trades"])
            duplicate = self.app.test_client().post("/research/api/continuation/run", json=cfg).get_json()
            self.assertTrue(duplicate["continuation"]["scan_tick"]["duplicate"], duplicate["continuation"])
            self.assertEqual(len(duplicate["trades"]), trade_count)

    def test_full_scan_fresh_quote_commits_already_crossed_signal_immediately(self):
        cfg = config()
        with patch.object(routes.backtest, "run", return_value=raw_result()), \
             patch.object(routes, "_continuation_quote", return_value=quote(102, 0)):
            response = self.app.test_client().post("/research/api/continuation/run", json=cfg)
        result = response.get_json()
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["continuation"]["scan_tick"]["changed"], result["continuation"])
        self.assertTrue(result["continuation"]["scan_tick"]["processed"])
        self.assertEqual(result["continuation"]["open_positions"], 1)
        self.assertEqual(result["trades"][0]["entry_kind"], "ltp_break")
        self.assertEqual(result["trades"][0]["entry_px"], 101.02)
        self.assertEqual(result["continuation"]["last_tick"]["outcomes"][0]["type"], "entry")

    def test_scan_own_quote_applies_historical_opposite_flip_immediately(self):
        cfg = config(allow_already_triggered=True, buffer_pts=0,
                     stop_loss_pct=0, profit_target_value=0)
        historical = pending("sell", 100, kind="historical_break", trigger_t=at(-3000))
        raw = raw_result([historical], open_position=True)
        with patch.object(routes.backtest, "run", return_value=raw), \
             patch.object(routes, "_continuation_quote", return_value=quote(100.0005, 0)):
            response = self.app.test_client().post("/research/api/continuation/run", json=cfg)
        result = response.get_json()
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["continuation"]["scan_tick"]["changed"], result["continuation"])
        self.assertEqual(result["trades"][-1]["entry_kind"], "already_triggered_flip")
        self.assertEqual(result["trades"][-1]["side"], "short")
        outcomes = result["continuation"]["last_tick"]["outcomes"]
        self.assertEqual([o["type"] for o in outcomes], ["exit", "entry"])

    def test_resync_command_is_one_shot_and_not_saved_as_applied_settings(self):
        cfg = config()
        with patch.object(routes.backtest, "run", return_value=raw_result()), \
             patch.object(routes, "_continuation_quote", side_effect=[quote(100, 0), quote(102, 0)]):
            client = self.app.test_client()
            self.assertTrue(client.post("/research/api/continuation/run", json=cfg).get_json()["ok"])
            self.assertTrue(client.post("/research/api/continuation/ltp", json={"symbol": "TEST.NS"}).get_json()["changed"])
        latest = raw_result(open_position=True)
        with patch.object(routes.backtest, "run", return_value=latest), \
             patch.object(routes, "_continuation_quote", return_value=quote(102, 1)):
            response = client.post("/research/api/continuation/run", json={
                **cfg, "resync_persistent": True, "resync_reason": "manual",
            })
            result = response.get_json()
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["continuation"]["last_resync"]["reason"], "manual")
            self.assertNotIn("resync_persistent", result["continuation"]["applied_cfg"])
            self.assertNotIn("resync_reason", result["continuation"]["applied_cfg"])
            session = routes.CONTINUATION_ENGINE._state["sessions"][context_key(cfg)]
            self.assertNotIn("resync_persistent", session["config"])
            self.assertNotIn("resync_reason", session["config"])

    def test_common_reset_route_clears_saved_context_and_blocks_restore_and_poll(self):
        cfg, other_cfg = config(), config(symbol="OTHER.NS")
        other_raw = raw_result(); other_raw["symbol"] = "OTHER.NS"
        with patch.object(routes.backtest, "run", return_value=raw_result()), \
             patch.object(routes, "_continuation_quote", return_value=quote(100, 0)):
            self.assertTrue(self.app.test_client().post("/research/api/continuation/run", json=cfg).get_json()["ok"])
        routes.CONTINUATION_ENGINE.reconcile(other_raw, other_cfg)
        other_before = copy.deepcopy(routes.CONTINUATION_ENGINE._state["sessions"][context_key(other_cfg)])
        response = self.app.test_client().post("/research/api/continuation/reset", json=cfg)
        result = response.get_json()
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["removed"])
        self.assertIsNone(routes.CONTINUATION_ACTIVE)
        self.assertNotIn(context_key(cfg), routes.CONTINUATION_ENGINE._state["sessions"])
        self.assertEqual(routes.CONTINUATION_ENGINE._state["sessions"][context_key(other_cfg)], other_before)
        blocked = self.app.test_client().post("/research/api/continuation/ltp", json={"symbol": "TEST.NS"})
        self.assertEqual(blocked.status_code, 409)
        self.assertTrue(blocked.get_json()["stopped"])
        restored = self.app.test_client().post("/research/api/continuation/restore", json=cfg).get_json()
        self.assertFalse(restored["ok"])
        routes.CONTINUATION_ENGINE = ContinuationEngine(self.path)
        self.assertIsNone(routes.CONTINUATION_ENGINE.restore(cfg))
        self.assertIsNotNone(routes.CONTINUATION_ENGINE.restore(other_cfg))

    def test_select_all_reset_route_clears_explicit_contexts_in_one_request(self):
        selected = [config(symbol="HAL.NS", interval="1m"),
                    config(symbol="^NSEI", interval="1m")]
        unrelated = config(symbol="OTHER.NS", interval="1m")
        for cfg in selected + [unrelated]:
            raw = raw_result(); raw["symbol"] = cfg["symbol"]
            routes.CONTINUATION_ENGINE.reconcile(raw, cfg)
        unrelated_before = copy.deepcopy(routes.CONTINUATION_ENGINE._state["sessions"][context_key(unrelated)])
        response = self.app.test_client().post("/research/api/continuation/reset", json={
            "reset_all": True, "contexts": selected,
        })
        result = response.get_json()
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["reset_all"])
        self.assertEqual(result["requested_count"], 2)
        self.assertEqual(result["removed_count"], 2)
        self.assertIsNone(routes.CONTINUATION_ACTIVE)
        self.assertEqual(routes.CONTINUATION_ACTIVE_MANY, {})
        for cfg in selected:
            self.assertNotIn(context_key(cfg), routes.CONTINUATION_ENGINE._state["sessions"])
            restored = self.app.test_client().post("/research/api/continuation/restore", json=cfg).get_json()
            self.assertFalse(restored["ok"])
        self.assertEqual(routes.CONTINUATION_ENGINE._state["sessions"][context_key(unrelated)], unrelated_before)
        self.assertIsNotNone(routes.CONTINUATION_ENGINE.restore(unrelated))

    def test_inflight_ltp_cannot_recreate_context_after_common_reset(self):
        cfg = config()
        with patch.object(routes.backtest, "run", return_value=raw_result()), \
             patch.object(routes, "_continuation_quote", return_value=quote(100, 0)):
            self.assertTrue(self.app.test_client().post("/research/api/continuation/run", json=cfg).get_json()["ok"])
        entered_quote, release_quote = threading.Event(), threading.Event()
        def delayed(*args, **kwargs):
            entered_quote.set()
            self.assertTrue(release_quote.wait(3))
            return quote(102, 1)
        result = {}
        def poll():
            result["response"] = self.app.test_client().post("/research/api/continuation/ltp", json={"symbol": "TEST.NS"})
        with patch.object(routes, "_continuation_quote", side_effect=delayed):
            thread = threading.Thread(target=poll)
            thread.start()
            self.assertTrue(entered_quote.wait(2))
            reset = self.app.test_client().post("/research/api/continuation/reset", json=cfg)
            self.assertTrue(reset.get_json()["ok"])
            release_quote.set()
            thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertTrue(result["response"].get_json()["stopped"])
        self.assertNotIn(context_key(cfg), routes.CONTINUATION_ENGINE._state["sessions"])

    def test_inflight_ltp_cannot_commit_after_stop(self):
        cfg = config()
        with patch.object(routes.backtest, "run", return_value=raw_result()), \
             patch.object(routes, "_continuation_quote", return_value=quote(100, 0)):
            self.assertTrue(self.app.test_client().post("/research/api/continuation/run", json=cfg).get_json()["ok"])
        key = context_key(cfg)
        revision = routes.CONTINUATION_ENGINE._state["sessions"][key]["revision"]
        entered_quote = threading.Event()
        release_quote = threading.Event()

        def delayed(*args, **kwargs):
            entered_quote.set()
            self.assertTrue(release_quote.wait(3))
            return quote(102, 1)

        result = {}
        def poll():
            result["response"] = self.app.test_client().post("/research/api/continuation/ltp", json={"symbol": "TEST.NS"})
        with patch.object(routes, "_continuation_quote", side_effect=delayed):
            thread = threading.Thread(target=poll)
            thread.start()
            self.assertTrue(entered_quote.wait(2))
            stopped = self.app.test_client().post("/research/api/continuation/stop", json={})
            self.assertTrue(stopped.get_json()["ok"])
            release_quote.set()
            thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertTrue(result["response"].get_json()["stopped"])
        self.assertEqual(routes.CONTINUATION_ENGINE._state["sessions"][key]["revision"], revision)
        self.assertIsNone(routes.CONTINUATION_ENGINE._state["sessions"][key]["position"])

    def test_inflight_full_scan_cannot_commit_after_stop(self):
        entered_scan = threading.Event()
        release_scan = threading.Event()
        def delayed(*args, **kwargs):
            entered_scan.set()
            self.assertTrue(release_scan.wait(3))
            return raw_result()
        result = {}
        def scan():
            result["response"] = self.app.test_client().post("/research/api/continuation/run", json=config())
        with patch.object(routes.backtest, "run", side_effect=delayed):
            thread = threading.Thread(target=scan)
            thread.start()
            self.assertTrue(entered_scan.wait(2))
            self.app.test_client().post("/research/api/continuation/stop", json={})
            release_scan.set()
            thread.join(3)
        self.assertEqual(result["response"].status_code, 409)
        self.assertTrue(result["response"].get_json()["stopped"])
        self.assertEqual(routes.CONTINUATION_ENGINE._state["sessions"], {})


if __name__ == "__main__":
    unittest.main()
