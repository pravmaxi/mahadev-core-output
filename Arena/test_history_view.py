"""History view: every trade and every detected signal must be listable.

Built on top of `main` (16c2599) for branch arena-4a.

The failures this guards against, all observed in the live app:

1. The Trades block always read ``data.trades`` (the persistent LTP ledger, which
   only holds real fills and is therefore empty until a level is crossed) while
   the complete simulation sat unused in ``data.backtest_trades``. An empty
   Trades block looked like a broken table.
2. Both tables were collapsed to ``continuationLatestBySymbol`` — one row per
   symbol — with no visible control to get the full list back, so
   "All signals detected (1)" was shown for a context with hundreds of signals.
"""
import re
import unittest
from pathlib import Path

import app

TEMPLATE = Path(__file__).resolve().parent / 'templates' / 'research_backtest.html'


def continuation_html():
    response = app.app.test_client().get('/research/continuation')
    assert response.status_code == 200, response.status_code
    return response.get_data(as_text=True)


class HistoryViewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = continuation_html()
        cls.source = TEMPLATE.read_text(encoding='utf-8')

    # ── the controls exist and are visible without expanding a symbol ──
    def test_history_bar_sits_above_trades_and_outside_every_collapsible_box(self):
        bar = self.html.index('id="continuationHistoryScopeBar"')
        trades = self.html.index('id="continuationTradesDisclosure"')
        self.assertLess(bar, trades, 'the bar must come before the Trades box')
        before = self.html[:self.html.index('id="continuationHistoryScope"')]
        open_details = before.count('<details')
        close_details = before.count('</details>')
        self.assertEqual(open_details, close_details, 'the bar must not be inside a <details>')

    def test_both_controls_and_a_reset_exist(self):
        for ident in ('continuationHistoryScope', 'continuationHistorySource',
                      'continuationHistoryReset', 'continuationTradesExplanation'):
            self.assertIn('id="%s"' % ident, self.html)
        self.assertNotIn('id="continuationTradeHistoryPicker"', self.html,
                         'the old hidden picker must be gone')

    def test_full_history_and_backtest_source_are_the_defaults(self):
        self.assertIn("let continuationHistoryScope = 'full';", self.html)
        self.assertIn("let continuationTradeHistoryMode = 'backtest';", self.html)

    # ── the data selection actually honours both controls ──
    def test_trade_source_selects_the_right_payload_list(self):
        self.assertIn('function continuationPortfolioDecorateTrades(entry, source)', self.html)
        self.assertIn('? (data.backtest_trades || [])', self.html)
        self.assertIn(': (data.trades || []);', self.html)
        self.assertIn('continuationPortfolioDecorateTrades(entry, continuationTradeHistoryMode)', self.html)

    def test_full_scope_keeps_every_row_instead_of_collapsing(self):
        self.assertIn("const fullScope = continuationHistoryScope === 'full';", self.html)
        self.assertIn('const latestTrades = fullScope ? allTrades.slice().sort(continuationTradeNewestFirst)', self.html)
        self.assertIn('const latestEvents = fullScope ? allEvents.slice().sort(', self.html)
        # the collapsed path must still exist for the compact choice
        self.assertIn('continuationLatestBySymbol(allTrades, continuationTradeNewestFirst)', self.html)
        self.assertIn('continuationLatestBySymbol(allEvents,', self.html)

    def test_expanded_symbol_shows_its_complete_signal_list(self):
        self.assertIn('renderEvents(expandedEvents)', self.source)
        self.assertIn('continuationPortfolioDecorateEvents', self.source)
        self.assertEqual(self.html.count('id="eventsWrap"'), 1,
                         'a duplicate #eventsWrap would make renderEvents write to a dead node')

    # ── an empty trade list explains itself instead of just saying "No trades." ──
    def test_empty_trade_list_is_explained(self):
        self.assertIn('function continuationTradesExplanationText(trades, ctx, notes)', self.html)
        self.assertIn('The LTP ledger only records real entries and exits', self.html)
        self.assertIn('data.sizing_notes', self.source)
        self.assertIn('sizing_notes', self.html)

    def test_headers_report_the_active_view(self):
        self.assertIn("'all symbols · full history'", self.html)
        self.assertIn("'BACKTEST HISTORY · read only'", self.html)
        self.assertIn('Trades · ${scopeLabel} · ${sourceLabel} · show / hide', self.html)

    def test_choices_are_remembered(self):
        self.assertIn("localStorage.setItem(CONTINUATION_TRADE_SOURCE_KEY", self.html)
        self.assertIn("localStorage.setItem(CONTINUATION_HISTORY_SCOPE_KEY", self.html)


if __name__ == '__main__':
    unittest.main()
