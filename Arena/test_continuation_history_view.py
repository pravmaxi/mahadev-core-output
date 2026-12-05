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
