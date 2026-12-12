"""Guard the Continuation Trades / All signals history view.

Two regressions are covered here:

1. The expanded (per-symbol) branch of ``renderContinuationPortfolio`` used to
   fill In Process and Trades and then ``return`` without calling
   ``renderEvents``, so "All signals" stayed empty under a "full history"
   header. The entry is rendered again on every scan, which is why the block
   looked permanently blank.
2. The compact one-row-per-symbol reduction had no visible control, so there
   was no way to ask for the complete history. ``#continuationHistoryScope``
   must exist, offer a full option, and be read by the aggregate render.

These are source-level assertions because the behaviour lives in the inline
script of the template; the page itself is rendered through the real app so a
template that fails to compile is still caught.
"""
import re
import unittest
from pathlib import Path

import app

TEMPLATE = Path(__file__).resolve().parent / 'templates' / 'research_backtest.html'


def continuation_html():
    client = app.app.test_client()
    response = client.get('/research/continuation')
    assert response.status_code == 200, response.status_code
    return response.get_data(as_text=True)


class HistoryViewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = continuation_html()
        cls.source = TEMPLATE.read_text(encoding='utf-8')

    def test_expanded_symbol_renders_its_full_signal_history(self):
        # The expanded branch must draw the signal table before returning.
        expanded = self.source.split("if (expanded && expanded.data) {", 1)[1]
        branch = expanded.split("\n  continuationPortfolioAggregate = true;", 1)[0]
        self.assertIn('renderEvents(expandedEvents)', branch)
        self.assertIn('continuationPortfolioDecorateEvents', branch)
        # and must not ship a bare return that skips it
        self.assertNotIn('\n    return;\n  }\n  continuationPortfolioAggregate = true;',
                         branch.replace('renderEvents(expandedEvents);', ''))

    def test_history_scope_control_is_present_and_offers_full_history(self):
        self.assertIn('id="continuationHistoryScope"', self.html)
        control = self.html.split('id="continuationHistoryScope"', 1)[1].split('</select>', 1)[0]
        self.assertIn('value="latest"', control)
        self.assertIn('value="full"', control)
        self.assertIn('Every trade + signal for every symbol (full history)', control)

    def test_history_scope_control_is_not_hidden_behind_expansion(self):
        # The picker may stay bound to expansion; the scope control may not.
        marker = self.html.split('id="continuationHistoryScope"', 1)[0].rsplit('<div', 1)[1]
        self.assertNotIn('hidden', marker)

    def test_history_scope_control_sits_outside_the_collapsible_trades_box(self):
        # It used to live inside <details id="continuationTradesDisclosure">,
        # so with Trades collapsed the setting was invisible on screen.
        bar = self.html.index('id="continuationHistoryScopeBar"')
        trades = self.html.index('id="continuationTradesDisclosure"')
        select = self.html.index('id="continuationHistoryScope"')
        self.assertLess(bar, trades)
        self.assertLess(select, trades)
        self.assertEqual(self.html.count('id="continuationHistoryScope"'), 1)

    def test_full_scope_expands_both_tables(self):
        self.assertIn("if (continuationHistoryScope === 'full') {", self.source)
        block = self.source.split("if (continuationHistoryScope === 'full') {", 1)[1].split('}', 1)[0]
        self.assertIn("$('continuationTradesDisclosure').open = true;", block)
        self.assertIn("$('continuationSignalsDisclosure').open = true;", block)

    def test_aggregate_render_reads_the_scope(self):
        self.assertIn("continuationHistoryScope === 'full'", self.source)
        # full scope keeps every row instead of collapsing per symbol
        self.assertRegex(self.source, r'fullScope\s*\n?\s*\? allTrades')
        self.assertIn('continuationRenderHistoryScope();', self.source)

    def test_scope_is_remembered(self):
        self.assertIn('CONTINUATION_HISTORY_SCOPE_KEY', self.source)
        self.assertIn("localStorage.setItem(CONTINUATION_HISTORY_SCOPE_KEY", self.source)

    def test_signal_table_only_has_one_live_container(self):
        # A second id="eventsWrap" would make renderEvents write to a dead node.
        self.assertEqual(self.html.count('id="eventsWrap"'), 1)


if __name__ == '__main__':
    unittest.main()


class TradesSizingExplanationTests(unittest.TestCase):
    """A long signal list with an empty trade list used to look like a UI bug.

    With Fixed quantity larger than the account can afford, every entry was
    refused by ``_qty_for`` and the simulation returned no trades and no
    explanation. ``sizing_notes`` now says why.
    """

    @staticmethod
    def _frame(price=25802.0):
        from datetime import datetime, timedelta, timezone
        from math import sin
        from indicators.common import candles_to_df
        start = datetime(2025, 1, 1, tzinfo=timezone(timedelta(hours=5, minutes=30)))
        rows = []
        for i in range(2000):
            p = price + 400 * sin(i / 9)
            rows.append({'t': (start + timedelta(hours=i)).isoformat(),
                         'o': p, 'h': p + 5, 'l': p - 5, 'c': p + 1, 'v': 1000})
        return candles_to_df(rows)

    def _run(self, **overrides):
        import research_backtest
        args = dict(symbol='NSEI', interval='1h', period='6mo', df_override=self._frame(),
                    indicators={'wt': True}, params={}, capital=1000000, position_pct=100,
                    position_amount=5000, commission_pct=0, slippage_pct=0, buffer_pts=0,
                    wait_bars=20, profit_target_pct=1, stop_loss_pct=0,
                    exit_on_opposite=True, side_mode='both', include_in_process=True)
        args.update(overrides)
        return research_backtest.run(**args)

    def test_unaffordable_quantity_reports_why_instead_of_silently_trading_nothing(self):
        result = self._run(fixed_qty=1150, sizing_mode='qty')
        self.assertTrue(result['ok'])
        self.assertGreater(len(result['events']), 0)
        self.assertEqual(result['trades'], [])
        notes = result['sizing_notes']
        self.assertTrue(notes, 'an empty trade list must explain itself')
        # Exactly one sentence for the whole run, not one per refused signal.
        self.assertEqual(len(notes), 1)
        self.assertIn('Fixed quantity 1150', notes[0])
        self.assertIn('available capital', notes[0])

    def test_affordable_quantity_trades_and_reports_nothing(self):
        result = self._run(fixed_qty=30, sizing_mode='qty')
        self.assertGreater(len(result['trades']), 0)
        self.assertEqual(result['sizing_notes'], [])

    def test_ui_displays_the_engine_note(self):
        html = continuation_html()
        self.assertIn('function continuationTradesExplanationText(trades, ctx, notes)', html)
        self.assertIn('const unique = [...new Set((notes || []).filter(Boolean))];', html)
        self.assertIn('else if (!count) return `No trades${where}. ${unique[0]}', html)
        self.assertIn('data.sizing_notes', html)


class ServedBuildTests(unittest.TestCase):
    """The page must be able to say it is stale.

    Repeated "the setting is not showing" reports were a server still serving
    an older template: the fix existed but was never delivered to the browser.
    The page now renders a build stamp and checks its own DOM for the controls
    this build must contain.
    """

    @classmethod
    def setUpClass(cls):
        cls.html = continuation_html()

    def test_build_stamp_is_rendered(self):
        self.assertIn('id="appBuildStamp"', self.html)
        match = re.search(r'id="appBuildStamp"[^>]*>([^<]*)<', self.html)
        self.assertIsNotNone(match)
        self.assertRegex(match.group(1).strip(), r'^build [0-9a-f]{8}-')

    def test_missing_control_produces_a_visible_explanation(self):
        self.assertIn('id="continuationBuildNotice"', self.html)
        self.assertIn('function continuationVerifyBuild()', self.html)
        for control in ('continuationHistoryScopeBar', 'continuationHistoryScope',
                        'continuationHistorySource', 'continuationTradesExplanation'):
            self.assertIn(control, self.html)
        self.assertIn('The server is serving templates that predate this fix', self.html)
        self.assertIn('continuationVerifyBuild();', self.html)


class DefaultsAndResetTests(unittest.TestCase):
    """The complete history must be reachable without hunting, even on a stale save."""

    @classmethod
    def setUpClass(cls):
        cls.html = continuation_html()

    def test_full_history_is_the_default_scope(self):
        self.assertIn("let continuationHistoryScope = 'full';", self.html)

    def test_backtest_source_is_the_default(self):
        self.assertIn("let continuationTradeHistoryMode = 'backtest';", self.html)

    def test_reset_view_defaults_button_restores_everything(self):
        self.assertIn('id="continuationHistoryReset"', self.html)
        self.assertIn("continuationHistoryScope = 'full';", self.html)
        self.assertIn("continuationTradeHistoryMode = 'backtest';", self.html)
        self.assertIn("localStorage.removeItem(CONTINUATION_HISTORY_SCOPE_KEY);", self.html)
        self.assertIn("localStorage.removeItem(CONTINUATION_TRADE_SOURCE_KEY);", self.html)
        # and it must open both tables without resurrecting a removed helper
        block = self.html.split("$('continuationHistoryReset').addEventListener('click', () => {", 1)[1].split('});', 1)[0]
        self.assertIn("$('continuationTradesDisclosure').open = true;", block)
        self.assertIn("$('continuationSignalsDisclosure').open = true;", block)
        self.assertNotIn('continuationApplyTableSort', block)
