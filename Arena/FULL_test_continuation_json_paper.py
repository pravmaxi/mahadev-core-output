"""JSON-preview paper orders/positions and processed-queue workflow tests."""
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import app
import research_routes as routes


class JsonPaperWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.pending_path = root / 'pending.json'
        self.state_path = root / 'paper.json'
        self.processed_path = root / 'processed.json'
        self.old_paths = (routes.PREVIEW_ORDERS_FILE, routes.PAPER_PREVIEW_FILE,
                          routes.PROCESSED_ORDERS_FILE)
        routes.PREVIEW_ORDERS_FILE = self.pending_path
        routes.PAPER_PREVIEW_FILE = self.state_path
        routes.PROCESSED_ORDERS_FILE = self.processed_path
        routes.PAPER_PREVIEW_LOCK = threading.Lock()
        routes.PREVIEW_ORDERS_LOCK = threading.Lock()
        routes.PROCESSED_ORDERS_LOCK = threading.Lock()
        app.app.config.update(TESTING=True)
        self.client = app.app.test_client()

    def tearDown(self):
        (routes.PREVIEW_ORDERS_FILE, routes.PAPER_PREVIEW_FILE,
         routes.PROCESSED_ORDERS_FILE) = self.old_paths
        self.temp.cleanup()

    def message(self, mid, action='SIMULATED OPEN', side='BUY', symbol='AMD',
                quantity=2, simulated_price=90):
        return {
            'id': mid, 'symbol': symbol, 'action': action, 'side': side,
            'quantity': quantity, 'trigger_price': None, 'limit_price': None,
            'signal_or_exit_time': '2026-12-02T15:01:31+00:00',
            'source': 'trades', 'simulated_price': simulated_price,
            'simulation_only': True,
        }

    def write_pending(self, messages):
        # Input is chronological; the application file is newest-first.
        self.pending_path.write_text(json.dumps({
            'version': 1, 'messages': list(reversed(messages)), 'baselines': {},
            'message_order': 'newest_first',
        }))

    def pending(self):
        return json.loads(self.pending_path.read_text())['messages'] if self.pending_path.exists() else []

    def processed(self):
        return json.loads(self.processed_path.read_text())['orders'] if self.processed_path.exists() else []

    def request(self, operation, **changes):
        body = {'operation': operation, 'symbol': 'AMD'}
        body.update(changes)
        return self.client.post('/research/api/continuation/paper-preview', json=body)

    def start(self, mode='process_existing'):
        response = self.request('start', start_mode=mode)
        self.assertEqual(response.status_code, 200, response.get_json())
        return response.get_json()['state']

    def tick(self, price):
        response = self.request('tick', ltp=price,
                                quote_time='2026-12-02T15:02:00+00:00',
                                quote_received_at='2026-12-02T15:02:01+00:00')
        self.assertEqual(response.status_code, 200, response.get_json())
        return response.get_json()['state']

    def test_existing_entry_exit_use_tick_ltp_and_move_to_processed(self):
        self.write_pending([self.message('open-1', simulated_price=90)])
        self.start('process_existing')
        entered = self.tick(100)
        position = entered['position']
        self.assertEqual(position['entry_price'], 100)  # not JSON's simulated 90
        self.assertEqual(position['entry_quote_time'], '2026-12-02T15:02:00+00:00')
        self.assertEqual(position['quantity'], 2)
        self.assertEqual(entered['orders'][0]['status'], 'FILLED')
        self.assertEqual(entered['orders'][0]['fill_price'], 100)
        self.assertEqual(self.pending(), [])
        self.assertEqual(len(self.processed()), 1)
        self.assertEqual(self.processed()[0]['fill_price'], 100)
        self.assertEqual(self.processed()[0]['order_status'], 'FILLED')

        # A fresh quote updates open P&L even without another message.
        valued = self.tick(105)
        self.assertEqual(valued['position']['unrealized_pnl'], 10)
        self.assertEqual(len(valued['orders']), 1)

        self.write_pending([self.message('exit-1', action='SIMULATED EXIT', side='SELL',
                                         simulated_price=91)])
        exited = self.tick(107)
        self.assertIsNone(exited['position'])
        self.assertEqual(exited['closed'][0]['entry_price'], 100)
        self.assertEqual(exited['closed'][0]['exit_price'], 107)
        self.assertEqual(exited['closed'][0]['pnl'], 14)
        self.assertEqual(exited['summary']['realized_pnl'], 14)
        self.assertEqual(exited['summary']['filled_orders'], 2)
        self.assertEqual(len(exited['orders']), 2)
        self.assertEqual(exited['orders'][0]['fill_price'], 107)
        self.assertEqual(self.pending(), [])
        self.assertEqual(len(self.processed()), 2)

        # A restart/read and repeated ticks cannot duplicate fills or messages.
        restored = self.client.get('/research/api/continuation/paper-preview').get_json()['state']
        self.assertEqual(len(restored['orders']), 2)
        self.assertEqual(len(restored['closed']), 1)
        self.assertEqual(len(self.tick(108)['orders']), 2)
        self.assertEqual(len(self.processed()), 2)

    def test_new_only_ignores_backlog_and_other_symbols_stay_pending(self):
        old = self.message('old-open')
        self.write_pending([old])
        self.start('new_only')
        ignored = self.tick(100)
        self.assertIsNone(ignored['position'])
        self.assertEqual([m['id'] for m in self.pending()], ['old-open'])
        self.assertEqual(self.processed(), [])

        new = self.message('new-open')
        other = self.message('other-open', symbol='TCS')
        self.write_pending([old, new, other])
        entered = self.tick(102)
        self.assertEqual(entered['position']['entry_price'], 102)
        self.assertEqual([m['id'] for m in self.processed()], ['new-open'])
        self.assertEqual({m['id'] for m in self.pending()}, {'old-open', 'other-open'})

    def test_multiple_json_symbols_open_value_and_close_independently(self):
        self.write_pending([
            self.message('open-amd', symbol='AMD', quantity=2),
            self.message('open-tcs', symbol='TCS', side='SELL', quantity=3),
        ])
        started = self.client.post('/research/api/continuation/paper-preview', json={
            'operation': 'start', 'start_mode': 'process_existing'}).get_json()['state']
        self.assertIsNone(started['symbol'])
        response = self.request('tick', quotes={
            'AMD': {'ltp': 100, 'quote_time': '2026-12-02T15:02:00+00:00'},
            'TCS': {'ltp': 200, 'quote_time': '2026-12-02T15:02:00+00:00'},
        })
        self.assertEqual(response.status_code, 200, response.get_json())
        entered = response.get_json()['state']
        self.assertEqual(set(entered['positions']), {'AMD', 'TCS'})
        self.assertEqual(entered['positions']['AMD']['entry_price'], 100)
        self.assertEqual(entered['positions']['TCS']['entry_price'], 200)
        self.assertEqual(entered['summary']['open_positions'], 2)
        self.assertIsNone(entered['position'])  # No ambiguous legacy single position.

        self.write_pending([self.message('exit-amd', symbol='AMD', action='SIMULATED EXIT', side='SELL')])
        exited = self.request('tick', quotes={
            'AMD': {'ltp': 110, 'quote_time': '2026-12-02T15:03:00+00:00'},
            'TCS': {'ltp': 190, 'quote_time': '2026-12-02T15:03:00+00:00'},
        }).get_json()['state']
        self.assertEqual(set(exited['positions']), {'TCS'})
        self.assertEqual(exited['position']['symbol'], 'TCS')
        self.assertEqual(exited['closed'][0]['symbol'], 'AMD')
        self.assertEqual(exited['closed'][0]['pnl'], 20)
        self.assertEqual(exited['positions']['TCS']['unrealized_pnl'], 30)
        self.assertEqual(exited['summary']['unrealized_pnl'], 30)
        self.assertEqual(exited['summary']['realized_pnl'], 20)

    def test_missing_symbol_quote_leaves_only_that_json_message_pending(self):
        self.write_pending([self.message('open-amd'), self.message('open-tcs', symbol='TCS')])
        self.start('process_existing')
        state = self.tick(100)
        self.assertEqual(set(state['positions']), {'AMD'})
        self.assertEqual([m['id'] for m in self.pending()], ['open-tcs'])
        other = self.request('tick', quotes={'TCS': {'ltp': 200}}).get_json()['state']
        self.assertEqual(set(other['positions']), {'AMD', 'TCS'})
        self.assertEqual(other['positions']['TCS']['entry_price'], 200)
        self.assertEqual(self.pending(), [])

    def test_rejected_exit_is_recorded_once_and_moved(self):
        self.start('process_existing')
        self.write_pending([self.message('exit-no-position', action='SIMULATED EXIT', side='SELL')])
        state = self.tick(100)
        self.assertIsNone(state['position'])
        self.assertEqual(state['closed'], [])
        self.assertEqual(state['orders'][0]['status'], 'REJECTED')
        self.assertIsNone(state['orders'][0]['fill_price'])
        self.assertIn('no paper position', state['orders'][0]['outcome'])
        self.assertEqual(self.pending(), [])
        self.assertEqual(len(self.processed()), 1)
        self.assertEqual(self.processed()[0]['order_status'], 'REJECTED')

    def test_interrupted_processed_write_recovers_without_duplicate_fill(self):
        self.write_pending([self.message('recover-open')])
        self.start('process_existing')
        with patch.object(routes, '_processed_orders_save', side_effect=OSError('disk full')):
            failed = self.request('tick', ltp=100)
            self.assertEqual(failed.status_code, 500)
        # State/IDs were saved first; the pending move is still outstanding.
        saved = json.loads(self.state_path.read_text())
        self.assertEqual(saved['position']['entry_price'], 100)
        self.assertEqual(len(saved['orders']), 1)
        self.assertEqual(len(self.pending()), 1)
        recovered_payload = self.request('tick', ltp=101).get_json()
        recovered = recovered_payload['state']
        self.assertEqual(recovered_payload['tick_timing']['processed_count'], 0)
        self.assertIsNone(recovered_payload['tick_timing']['fill_time_utc'])
        self.assertEqual(recovered['position']['entry_price'], 100)
        self.assertEqual(len(recovered['orders']), 1)
        self.assertEqual(len(self.processed()), 1)
        self.assertEqual(self.processed()[0]['fill_price'], 100)
        self.assertEqual(self.processed()[0]['order_status'], 'FILLED')
        self.assertTrue(self.processed()[0]['fill_time_utc'])
        self.assertEqual(self.pending(), [])

    def test_first_state_save_failure_does_not_consume_message(self):
        self.write_pending([self.message('save-failure-open')])
        self.start('process_existing')
        with patch.object(routes, '_paper_preview_save', side_effect=OSError('disk full')):
            failed = self.request('tick', ltp=100)
            self.assertEqual(failed.status_code, 500)
        self.assertEqual(len(self.pending()), 1)
        self.assertEqual(self.processed(), [])
        saved = json.loads(self.state_path.read_text())
        self.assertIsNone(saved['position'])
        self.assertEqual(saved['orders'], [])

    def test_invalid_ltp_never_consumes_or_invents_a_fill(self):
        self.write_pending([self.message('invalid-ltp-open')])
        self.start('process_existing')
        for invalid in (None, 0, -1, '100', True):
            response = self.request('tick', ltp=invalid)
            self.assertEqual(response.status_code, 400)
            self.assertEqual([m['id'] for m in self.pending()], ['invalid-ltp-open'])
            self.assertEqual(self.processed(), [])
        saved = json.loads(self.state_path.read_text())
        self.assertIsNone(saved['position'])
        self.assertEqual(saved['orders'], [])

    def test_version_one_state_migrates_without_losing_ignored_or_processed_ids(self):
        self.state_path.write_text(json.dumps({
            'version': 1, 'enabled': False, 'symbol': 'AMD',
            'seen': ['baseline-id', 'processed-id'], 'position': None,
            'closed': [], 'audit': [{'id': 'processed-id', 'outcome': 'filled'}],
        }))
        migrated = self.client.get('/research/api/continuation/paper-preview').get_json()['state']
        self.assertEqual(migrated['version'], 3)
        self.assertEqual(migrated['positions'], {})
        self.assertEqual(migrated['processed_ids'], ['processed-id'])
        self.assertEqual(migrated['ignored_ids'], ['baseline-id'])
        self.assertEqual(migrated['start_mode'], 'new_only')
        self.assertEqual(migrated['summary']['open_positions'], 0)

    def save_trades(self, open_trades, closed_trades, session='ltp-poll-test', reset=False):
        response = self.client.post('/research/api/continuation/order-preview', json={
            'context': '{"symbol":"AMD","strategy_mode":"simple"}',
            'symbol': 'AMD', 'process_enabled': False, 'trades_enabled': True,
            'trade_session': session, 'reset_trades_baseline': reset, 'candidates': [],
            'open_trades': open_trades, 'closed_trades': closed_trades,
        })
        self.assertEqual(response.status_code, 200, response.get_json())
        return response.get_json()

    def trade_row(self, entry_t, side='long', exit_t=None, quantity=2, entry_kind=None):
        row = {
            'key': 'wt', 'side': side, 'entry_t': entry_t,
            'entry_px': 90, 'exit_t': exit_t, 'exit_px': 105 if exit_t else None,
            'total_qty': quantity, 'quantity': quantity,
            'reason': 'opp_signal' if exit_t else 'open (estimate)',
        }
        if entry_kind is not None:
            row['entry_kind'] = entry_kind
        return row

    def test_json_and_paper_tick_return_current_stage_timing(self):
        baseline = self.save_trades([], [])
        self.assertIn('saved_at_utc', baseline)
        saved = self.save_trades([
            self.trade_row('2026-12-03T03:50:00+00:00', entry_kind='ltp_break')
        ], [])
        self.assertIn('saved_at_utc', saved)
        self.start('process_existing')
        response = self.request('tick', ltp=100)
        self.assertEqual(response.status_code, 200, response.get_json())
        payload = response.get_json()
        timing = payload['tick_timing']
        record = payload['state']['processed_messages'][0]
        self.assertEqual(timing['processed_count'], 1)
        self.assertEqual(timing['filled_count'], 1)
        self.assertEqual(timing['message_ids'], [record['id']])
        self.assertEqual(timing['processed_at_utc'], record['processed_at_utc'])
        self.assertEqual(timing['fill_time_utc'], record['fill_time_utc'])
        self.assertEqual(timing['fill_time_utc'], payload['state']['orders'][0]['fill_time_utc'])

        idle = self.request('tick', ltp=101).get_json()['tick_timing']
        self.assertEqual(idle['processed_count'], 0)
        self.assertEqual(idle['filled_count'], 0)
        self.assertIsNone(idle['processed_at_utc'])
        self.assertIsNone(idle['fill_time_utc'])
        self.assertEqual(idle['message_ids'], [])

    def test_committed_ltp_entry_and_flip_feed_json_without_scan_or_duplicates(self):
        # First scan establishes an empty baseline. The next states are the
        # persistent trade rows returned by LTP polls, not a recalculated scan.
        self.save_trades([], [])
        self.start('new_only')

        old_open = self.trade_row('2026-12-02T15:01:00+00:00')
        self.save_trades([old_open], [])
        self.assertEqual(len(self.pending()), 1)
        entered = self.tick(100)
        self.assertEqual(entered['position']['side'], 'BUY')
        self.assertEqual(entered['position']['entry_price'], 100)
        self.assertEqual(self.pending(), [])

        old_closed = self.trade_row('2026-12-02T15:01:00+00:00',
                                    exit_t='2026-12-02T15:03:00+00:00')
        new_open = self.trade_row('2026-12-02T15:03:00+00:00', side='short')
        self.save_trades([new_open], [old_closed], session='browser-reload')
        self.assertEqual([m['action'] for m in reversed(self.pending())],
                         ['SIMULATED EXIT', 'SIMULATED OPEN'])
        flipped = self.tick(110)
        self.assertEqual(flipped['closed'][0]['pnl'], 20)
        self.assertEqual(flipped['position']['side'], 'SELL')
        self.assertEqual(flipped['position']['entry_price'], 110)
        self.assertEqual(len(flipped['orders']), 3)
        self.assertEqual(self.pending(), [])

        # Repeating the same poll rows, or seeing them on the next scan, is a
        # baseline comparison only: no second exit/open pair is generated.
        self.save_trades([new_open], [old_closed])
        repeated = self.tick(120)
        self.assertEqual(len(repeated['orders']), 3)
        self.assertEqual(len(repeated['processed_messages']), 3)
        self.assertEqual(repeated['position']['unrealized_pnl'], -20)
        self.assertEqual(self.pending(), [])

    def test_reload_recovers_flip_already_hidden_by_old_baseline_reset(self):
        self.save_trades([], [])
        self.start('new_only')
        old_open = self.trade_row('2026-12-02T15:01:00+00:00', entry_kind='ltp_flip')
        self.save_trades([old_open], [])
        entered = self.tick(100)
        self.assertEqual(entered['position']['side'], 'BUY')

        old_closed = self.trade_row('2026-12-02T15:01:00+00:00',
                                    exit_t='2026-12-02T15:03:00+00:00', entry_kind='ltp_flip')
        new_open = self.trade_row('2026-12-02T15:03:00+00:00', side='short',
                                  entry_kind='already_triggered_flip')
        # Reproduce the old bug's durable result: its first reload scan silently
        # replaced the LONG baseline with SHORT and emitted no messages.
        document = json.loads(self.pending_path.read_text())
        context = next(iter(document['baselines']))
        document['baselines'][context] = {'session': 'old-browser', 'open': [new_open]}
        document['messages'] = []
        self.pending_path.write_text(json.dumps(document))

        self.save_trades([new_open], [old_closed], session='new-browser')
        chronological = list(reversed(self.pending()))
        self.assertEqual([m['action'] for m in chronological], ['SIMULATED EXIT', 'SIMULATED OPEN'])
        self.assertTrue(all(m['valid'] for m in chronological))
        flipped = self.tick(110)
        self.assertEqual(flipped['position']['side'], 'SELL')
        self.assertEqual(flipped['position']['entry_price'], 110)
        self.assertEqual(flipped['closed'][0]['pnl'], 20)
        self.assertEqual(len(flipped['orders']), 3)
        self.assertEqual(self.pending(), [])

        # An aligned later reload and an unchanged session emit nothing.
        self.save_trades([new_open], [old_closed], session='another-reload')
        self.assertEqual(self.pending(), [])
        self.assertEqual(len(self.tick(120)['orders']), 3)

        # An explicit enable/disable baseline reset retains first-scan semantics.
        later_exit = self.trade_row('2026-12-02T15:03:00+00:00', side='short',
                                    exit_t='2026-12-02T15:05:00+00:00', entry_kind='already_triggered_flip')
        later_open = self.trade_row('2026-12-02T15:05:00+00:00', entry_kind='ltp_flip')
        self.save_trades([later_open], [later_exit], session='explicit-reset', reset=True)
        self.assertEqual(self.pending(), [])

    def test_backtest_baseline_exit_is_invalid_and_skipped_but_ltp_flip_is_valid(self):
        adopted = self.trade_row('2026-12-02T15:01:00+00:00', entry_kind='backtest_open')
        self.save_trades([adopted], [])  # first scan: baseline only, no messages
        self.start('new_only')

        adopted_exit = self.trade_row('2026-12-02T15:01:00+00:00',
                                      exit_t='2026-12-02T15:03:00+00:00', entry_kind='backtest_open')
        ltp_short = self.trade_row('2026-12-02T15:03:00+00:00', side='short', entry_kind='ltp_flip')
        self.save_trades([ltp_short], [adopted_exit])
        chronological = list(reversed(self.pending()))
        self.assertEqual([m['action'] for m in chronological], ['SIMULATED EXIT', 'SIMULATED OPEN'])
        self.assertEqual([m['validity'] for m in chronological], ['invalid', 'valid'])
        self.assertIs(chronological[0]['valid'], False)
        self.assertIs(chronological[1]['valid'], True)
        self.assertEqual(chronological[0]['entry_kind'], 'backtest_open')
        self.assertIn('no JSON-paper entry', chronological[0]['invalid_reason'])
        invalid_id = chronological[0]['id']

        entered = self.tick(100)
        self.assertEqual(entered['position']['side'], 'SELL')
        self.assertEqual(entered['position']['entry_price'], 100)
        self.assertEqual(len(entered['orders']), 1)  # valid LTP open only
        self.assertEqual(entered['closed'], [])       # no invented zero-P&L close
        self.assertEqual(entered['summary']['filled_orders'], 1)
        self.assertEqual(self.pending(), [])
        skipped = next(r for r in self.processed() if r['id'] == invalid_id)
        self.assertEqual(skipped['order_status'], 'SKIPPED')
        self.assertIn('no paper position or order processed', skipped['outcome'])
        self.assertFalse(any(o.get('message_id') == invalid_id for o in entered['orders']))

        # The later genuine LTP exit remains valid and closes the actual paper position.
        ltp_short_exit = self.trade_row('2026-12-02T15:03:00+00:00', side='short',
                                        exit_t='2026-12-02T15:05:00+00:00', entry_kind='ltp_flip')
        ltp_long = self.trade_row('2026-12-02T15:05:00+00:00', entry_kind='already_triggered_flip')
        self.save_trades([ltp_long], [ltp_short_exit])
        self.assertTrue(all(m['valid'] for m in self.pending()))
        flipped = self.tick(110)
        self.assertEqual(flipped['position']['side'], 'BUY')
        self.assertEqual(flipped['closed'][0]['pnl'], -20)
        self.assertEqual(len(flipped['orders']), 3)
        self.assertEqual(len(flipped['closed']), 1)
        self.assertEqual(self.pending(), [])

    def test_preview_message_reset_clears_pending_and_processed_but_preserves_positions_orders(self):
        self.write_pending([self.message('open-before-message-reset')])
        self.start('process_existing')
        entered = self.tick(100)
        self.assertEqual(entered['position']['entry_price'], 100)
        old_processed = self.processed()
        self.write_pending([self.message('pending-before-message-reset')])

        response = self.client.delete('/research/api/continuation/order-preview')
        result = response.get_json()
        self.assertTrue(result['ok'], result)
        self.assertTrue(result['processed_reset'])
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.processed(), [])
        state = result['paper_state']
        self.assertTrue(state['enabled'])
        self.assertEqual(state['position']['entry_price'], 100)
        self.assertEqual(len(state['orders']), 1)
        for field in ('seen', 'ignored_ids', 'processed_ids', 'processed_messages', 'audit'):
            self.assertEqual(state[field], [], field)

        # Even if the old processed file survives externally, its prior-generation
        # records cannot repopulate the cleared message history.
        self.processed_path.write_text(json.dumps({'schema_version': 2, 'orders': old_processed}))
        restored = self.client.get('/research/api/continuation/paper-preview').get_json()['state']
        self.assertEqual(restored['processed_messages'], [])
        self.assertEqual(len(restored['orders']), 1)

        # The still-enabled consumer can process a new valid exit against the
        # preserved position; only this new message enters processed JSON.
        self.write_pending([self.message('exit-after-message-reset', action='SIMULATED EXIT', side='SELL')])
        exited = self.tick(110)
        self.assertIsNone(exited['position'])
        self.assertEqual(exited['closed'][0]['pnl'], 20)
        self.assertEqual(len(exited['orders']), 2)
        self.assertEqual([r['id'] for r in self.processed()], ['exit-after-message-reset'])

    def test_reset_clears_every_paper_record_without_touching_pending_or_resurrecting(self):
        self.write_pending([
            self.message('reset-open-1'),
            self.message('reset-exit-1', action='SIMULATED EXIT', side='SELL'),
        ])
        self.start('process_existing')
        self.tick(100)
        self.write_pending([
            self.message('reset-open-2'),
            self.message('reset-other', symbol='TCS'),
        ])
        before = self.tick(110)
        self.assertIsNotNone(before['position'])
        self.assertEqual(len(before['closed']), 1)
        self.assertEqual(len(before['orders']), 3)
        old_processed = self.processed()
        pending_before = self.pending()

        response = self.request('reset')
        self.assertEqual(response.status_code, 200, response.get_json())
        state = response.get_json()['state']
        self.assertFalse(state['enabled'])
        self.assertIsNone(state['position'])
        self.assertIsNone(state['symbol'])
        self.assertIsNone(state['last_ltp'])
        self.assertIsNone(state['last_quote_time'])
        for key in ('orders', 'closed', 'audit', 'processed_messages',
                    'processed_ids', 'ignored_ids', 'seen'):
            self.assertEqual(state[key], [], key)
        self.assertEqual(state['summary'], {
            'open_positions': 0, 'unrealized_pnl': 0.0, 'realized_pnl': 0.0,
            'filled_orders': 0, 'open_orders': 0, 'processed_messages': 0,
        })
        self.assertEqual(self.processed(), [])
        self.assertEqual(self.pending(), pending_before)

        # Simulate a stale processed file surviving an interrupted reset. Its
        # previous-generation records must not repopulate the cleared state.
        self.processed_path.write_text(json.dumps({'schema_version': 2, 'orders': old_processed}))
        self.start('process_existing')
        restarted = self.tick(120)
        self.assertIsNone(restarted['position'])
        self.assertEqual(restarted['orders'], [])
        self.assertEqual(restarted['closed'], [])
        self.assertEqual(restarted['processed_messages'], [])
        self.assertEqual(self.processed(), [])
        self.assertEqual(self.pending(), pending_before)

    def test_ltp_render_does_not_reset_selected_start_mode(self):
        html = self.client.get('/research/continuation').get_data(as_text=True)
        self.assertIn('function renderPaperPreview(state, syncStartMode = false)', html)
        self.assertIn('if (syncStartMode) {', html)
        self.assertIn('id="paperPreviewStartModeStatus"', html)
        self.assertIn('function updatePaperPreviewStartModeStatus()', html)
        self.assertIn('renderPaperPreview(data.state, enabled);', html)
        tick = html.split('async function paperPreviewTick(symbol, ltp, quote = {}, quotes = null)', 1)[1]
        tick = tick.split('if (CONTINUATION) {', 1)[0]
        self.assertIn('renderPaperPreview(data.state);', tick)
        self.assertNotIn('renderPaperPreview(data.state, true);', tick)
        self.assertIn('Stop / Start to apply.', html)
        listeners = html.split("$('paperPreviewStartModeNew').addEventListener", 1)[1]
        self.assertIn('updatePaperPreviewStartModeStatus();', listeners)

    def test_paper_page_renders_symbol_keyed_positions_and_quote_map(self):
        html = self.client.get('/research/continuation').get_data(as_text=True)
        self.assertIn('Object.values(state.positions)', html)
        self.assertIn('positions.map(p => [', html)
        self.assertIn('async function paperPreviewTick(symbol, ltp, quote = {}, quotes = null)', html)
        self.assertIn('quotes:quotes || undefined', html)
        self.assertIn('JSON symbols with fresh same-symbol quotes', html)
        self.assertIn('missing quotes leave only those messages pending', html)
        self.assertNotIn('Other symbols always remain pending', html)

    def test_paper_preview_defaults_on_after_refresh_and_resets_but_respects_manual_stop(self):
        html = self.client.get('/research/continuation').get_data(as_text=True)
        self.assertIn('id="continuationPaperPreview" checked', html)
        self.assertIn("const CONTINUATION_PAPER_PREVIEW_OPT_OUT_KEY = 'continuation_paper_preview_opt_out_v1';", html)
        self.assertIn('async function setPaperPreview(enabled, automatic = false)', html)
        self.assertIn("const startMode = automatic ? 'new_only'", html)
        self.assertIn('await setPaperPreview(true, true);', html)
        self.assertIn('if (enabled && automatic && paperPreviewOptedOut()) return;', html)
        self.assertIn('rememberPaperPreviewPreference(enabled);', html)
        self.assertNotIn("$('continuationPaperPreview').checked = false;\n  loadPaperPreview();", html)
        boot = html.split('initContinuationSymbolControls();', 1)[1]
        self.assertLess(boot.index('continuationApplied = JSON.parse'), boot.index('loadPaperPreview();'))
        reset = html.split('async function resetPaperPreview()', 1)[1].split('async function paperPreviewTick', 1)[0]
        self.assertIn('await loadPaperPreview();', reset)
        self.assertIn('default new-only Paper preview is RUNNING', reset)
        snapshot_reset = html.split('async function resetInProcessSnapshot()', 1)[1].split('async function refreshInProcessSnapshotAfterResetError', 1)[0]
        self.assertIn('await loadPaperPreview();', snapshot_reset)

    def test_page_has_reference_style_tables_and_both_start_modes(self):
        html = self.client.get('/research/continuation').get_data(as_text=True)
        for text in (
            'Only new signals', 'Process existing signals', 'Paper positions',
            'Paper orders', 'paperPreviewPositionsBody', 'paperPreviewOrdersBody',
            'paperPreviewUnrealized', 'paperPreviewRealized', 'Entry time (IST)',
            'Processed JSON paper signals', 'start_mode:startMode',
            'paperPreviewReset', 'Reset paper preview', "operation:'reset'",
            'yet-to-process JSON queue, persistent Continuation ledger and Paper Trading tab are NOT changed',
            'continuationPaperPreviewDisclosure', 'Paper Positions / Paper Orders · show / hide',
            'initContinuationPaperPreviewDisclosure();',
            'saveOrderPreview(lastMonitorData, lastMonitorCfg, false)',
            'continuationPortfolioEntries().some(entry => entry.data)',
            'continuationPortfolioProcessJsonAndPaper(successful)',
            'context:continuationConfigString(cfg)',
            "PREVIEW_TRADE_SESSION_KEY = 'continuation_preview_trade_session_v1'",
            'localStorage.getItem(PREVIEW_TRADE_SESSION_KEY)',
            'localStorage.setItem(PREVIEW_TRADE_SESSION_KEY, previewTradeSession)',
            'reset_trades_baseline:previewTradeBaselineReset',
            'previewTradeBaselineReset = false',
            'entry_kind:t.entry_kind ?? null',
            'valid: false / invalid',
            'valid: true / valid',
            'Pending and processed JSON messages cleared',
            'renderPaperPreview(data.paper_state)',
        ):
            self.assertIn(text, html)
        self.assertIn('quote.ltp_status !== \'ok\'', html)
        self.assertNotIn("JSON.stringify(lastMonitorCfg) !== JSON.stringify(continuationApplied)", html)
        self.assertNotIn('LTP-only polls do not save messages.', html)


if __name__ == '__main__':
    unittest.main()
