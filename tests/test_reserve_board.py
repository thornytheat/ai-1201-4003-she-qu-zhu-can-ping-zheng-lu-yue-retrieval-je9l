"""Reservation board tests: idempotency, races, stock cuts and rebooking policy."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from mealrelay.domain import VoucherClerk
from mealrelay.reserve_board.contracts import (BookingConflict, DISPLACED, IN_TRANSIT,
                                               ISSUED, REDEEMED, Receipt, SoldOut)
from mealrelay.reserve_board.policy import choose_displacements, keep_rank
from mealrelay.reserve_board.store import ReservationStore

ACTOR = VoucherClerk('desk-01', frozenset({'meal-admin'}), True)
T0 = 10_000


class BoardCase(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.store = ReservationStore(Path(scratch.name) / 'board.sqlite')
        self.store.seed_stalls([
            {'id': 'stall-a', 'label': 'Noodle window', 'stock': 5},
            {'id': 'stall-b', 'label': 'Rice window', 'stock': 1},
            {'id': 'stall-c', 'label': 'Empty shelf', 'stock': 1},
        ], T0)
        # Drain stall-c so it has no bookable portion and must vanish from search.
        self.store.book(ACTOR.key, 'stall-c', 'drain', 1, T0)

    def book(self, stall, order, portions=1, at=T0, viewer=None):
        return self.store.book(viewer or ACTOR.key, stall, order, portions, at)

    # FR1 --------------------------------------------------------------- search
    def test_search_returns_only_bookable_stalls(self):
        board = self.store.available_stalls(T0)
        ids = {row['stall_id'] for row in board['stalls']}
        self.assertEqual(ids, {'stall-a', 'stall-b'})
        self.assertNotIn('stall-c', ids)
        self.assertEqual(board['returned'], 2)
        for row in board['stalls']:
            self.assertGreater(row['bookable'], 0)

    # FR2 ------------------------------------------------- receipt lifecycle
    def test_receipt_is_redeemable_through_lifecycle(self):
        booking = self.book('stall-a', 'order-1', 2)
        self.assertEqual(booking['status'], ISSUED)
        self.assertFalse(booking['idempotent_replay'])
        receipt_id = booking['receipt_id']
        transit = self.store.mark_transit(receipt_id, T0 + 10)
        self.assertEqual(transit['status'], IN_TRANSIT)
        redeemed = self.store.redeem(receipt_id, T0 + 20)
        self.assertEqual(redeemed['status'], REDEEMED)
        # Redeemed portions leave the board balance.
        board = {row['stall_id']: row for row in self.store.available_stalls(T0)['stalls']}
        self.assertEqual(board['stall-a']['bookable'], 3)
        self.assertEqual(board['stall-a']['redeemed'], 2)

    # FR3 ---------------------------------------------------------- race for one
    def test_concurrent_bookings_for_last_portion_exactly_one_wins(self):
        def attempt(key):
            try:
                return ('ok', self.store.book(ACTOR.key, 'stall-b', key, 1, T0))
            except SoldOut as exc:
                return ('sold-out', str(exc))

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(attempt, ['race-1', 'race-2']))
        statuses = sorted(status for status, _ in outcomes)
        self.assertEqual(statuses, ['ok', 'sold-out'])
        winner = next(payload for status, payload in outcomes if status == 'ok')
        self.assertEqual(winner['board']['bookable_after'], 0)
        # The stall now has zero bookable portions, so it leaves search results.
        self.assertNotIn('stall-b', {r['stall_id'] for r in self.store.available_stalls(T0)['stalls']})

    # FR4 --------------------------------------------------------- idempotency
    def test_same_order_retry_does_not_occupy_twice(self):
        first = self.book('stall-a', 'dup-order', 2)
        second = self.book('stall-a', 'dup-order', 2, at=T0 + 5)
        self.assertEqual(first['receipt_id'], second['receipt_id'])
        self.assertTrue(second['idempotent_replay'])
        board = {row['stall_id']: row for row in self.store.available_stalls(T0)['stalls']}
        self.assertEqual(board['stall-a']['promised'], 2)
        self.assertEqual(board['stall-a']['bookable'], 3)

    def test_reused_order_key_with_other_terms_is_conflict(self):
        self.book('stall-a', 'keyed', 1)
        with self.assertRaises(BookingConflict):
            self.book('stall-a', 'keyed', 2)
        with self.assertRaises(BookingConflict):
            self.book('stall-b', 'keyed', 1)
        # Nothing extra was occupied.
        board = {row['stall_id']: row for row in self.store.available_stalls(T0)['stalls']}
        self.assertEqual(board['stall-a']['promised'], 1)

    def test_sold_out_booking_occupies_nothing_and_can_retry_elsewhere(self):
        with self.assertRaises(SoldOut):
            self.book('stall-b', 'too-big', 2)
        # Same key remains usable on a stall that can cover it.
        booking = self.book('stall-a', 'too-big', 2)
        self.assertEqual(booking['status'], ISSUED)

    # FR5 --------------------------------------------- cut keeps the invariant
    def test_cut_below_outstanding_promises_displaces_excess(self):
        self.book('stall-a', 'p1', 2)
        self.book('stall-a', 'p2', 2)
        cut = self.store.cut_stock('stall-a', 3, T0 + 30, 'late-withdrawal')
        board = {row['stall_id']: row for row in self.store.available_stalls(T0)['stalls']}
        # Redeemed(0) + outstanding kept(2) <= actual stock 3; only one margin remains.
        self.assertEqual(board['stall-a']['promised'], 2)
        self.assertEqual(board['stall-a']['bookable'], 1)
        self.assertEqual(len(cut['displaced_receipts']), 1)
        self.assertEqual(len(cut['kept_receipts']), 1)

    def test_cut_cannot_go_below_already_redeemed_portions(self):
        booking = self.book('stall-a', 'redeem-me', 2)
        self.store.redeem(booking['receipt_id'], T0 + 5)
        with self.assertRaisesRegex(ValueError, 'already redeemed'):
            self.store.cut_stock('stall-a', 1, T0 + 6, 'illegal-cut')

    def test_new_booking_plus_old_receipts_never_exceed_actual_stock(self):
        self.book('stall-a', 'old', 3)
        self.store.cut_stock('stall-a', 3, T0 + 10, 'trim')
        with self.assertRaises(SoldOut):
            self.book('stall-a', 'new', 1)
        # A cut that frees room allows new bookings again, still bounded by actual stock.
        self.store.cut_stock('stall-a', 4, T0 + 20, 'restock')
        booking = self.book('stall-a', 'new', 1, at=T0 + 21)
        self.assertEqual(booking['portions'], 1)

    # FR6 --------------------------------------------- rebooking visibility
    def test_displaced_receipt_reports_rebooking_state(self):
        booking = self.book('stall-a', 'victim', 2)
        self.store.cut_stock('stall-a', 1, T0 + 8, 'equipment-failure')
        view = self.store.lookup(booking['receipt_id'])
        self.assertEqual(view['status'], DISPLACED)
        self.assertEqual(view['rebooking']['state'], 'needs-rebook')
        self.assertEqual(view['rebooking']['cut_reason'], 'equipment-failure')
        self.assertIn('rebook', view['rebooking']['guidance'])
        self.assertTrue(view['rank_basis'])
        with self.assertRaisesRegex(ValueError, 'rebooked before transit'):
            self.store.mark_transit(booking['receipt_id'], T0 + 9)
        with self.assertRaisesRegex(ValueError, 'cannot be redeemed'):
            self.store.redeem(booking['receipt_id'], T0 + 9)

    def test_live_receipt_reports_no_rebooking_required(self):
        booking = self.book('stall-a', 'alive', 1)
        view = self.store.lookup(booking['receipt_id'])
        self.assertEqual(view['status'], ISSUED)
        self.assertEqual(view['rebooking'], {'state': 'not-required'})

    # FR7/8 ------------------------------------------------------ policy
    def _receipt(self, rid, portions, signed, status=ISSUED):
        return Receipt(rid, 'order-' + rid, ACTOR.key, 'stall-a', portions, status,
                       signed, signed)

    def test_policy_protects_in_transit_before_queued_receipts(self):
        queued = self._receipt('r1', 3, T0)
        moving = self._receipt('r2', 2, T0 + 10, IN_TRANSIT)
        kept, displaced, evidence = choose_displacements([queued, moving], 2, 0)
        self.assertEqual([r.receipt_id for r in kept], ['r2'])
        self.assertEqual([r.receipt_id for r in displaced], ['r1'])
        self.assertTrue(evidence[0]['in_transit_protected'])

    def test_policy_prefers_more_small_households_over_one_large_order(self):
        smalls = [self._receipt(f's{i}', 1, T0 + i) for i in range(4)]
        big = self._receipt('big', 3, T0 - 5)
        # Stock 4 can either cover four small households (4 families) or the big one
        # plus one small (2 families). The policy maximizes served households.
        kept, displaced, evidence = choose_displacements([*smalls, big], 4, 0)
        self.assertEqual(len(kept), 4)
        self.assertTrue(all(r.portions == 1 for r in kept))
        self.assertEqual([r.receipt_id for r in displaced], ['big'])
        decisions = {item['receipt_id']: item['decision'] for item in evidence}
        self.assertEqual(decisions['big'], 'displaced')

    def test_policy_tie_break_is_earliest_signature_then_id(self):
        a = self._receipt('a', 2, T0 + 100)
        b = self._receipt('b', 2, T0 + 50)
        c = self._receipt('c', 2, T0 + 50)
        from mealrelay.reserve_board.policy import rank_receipts
        ranking, evidence = rank_receipts([a, b, c])
        self.assertEqual([r.receipt_id for r in ranking], ['b', 'c', 'a'])
        kept, displaced, _ = choose_displacements([a, b, c], 2, 0)
        self.assertEqual([r.receipt_id for r in kept], ['b'])

    def test_policy_is_deterministic_across_runs(self):
        receipts = [self._receipt(f'r{i:02d}', (i % 3) + 1, T0 + i) for i in range(12)]
        first = choose_displacements(receipts, 7, 1)
        second = choose_displacements(list(reversed(receipts)), 7, 1)
        self.assertEqual([r.receipt_id for r in first[0]], [r.receipt_id for r in second[0]])
        self.assertEqual([r.receipt_id for r in first[1]], [r.receipt_id for r in second[1]])
        # Invariant: redeemed(1) + kept portions <= actual(7).
        self.assertLessEqual(1 + sum(r.portions for r in first[0]), 7)

    def test_keep_rank_total_ordering(self):
        moving = self._receipt('m', 2, T0, IN_TRANSIT)
        small_late = self._receipt('s', 1, T0 + 99)
        big_early = self._receipt('b', 4, T0 + 1)
        order = sorted([big_early, small_late, moving], key=keep_rank)
        self.assertEqual([r.receipt_id for r in order], ['m', 's', 'b'])

    def test_early_large_in_transit_order_may_lose_to_more_households(self):
        # FR7 end-to-end: an early, in-transit big order is displaced when the cut
        # leaves room for only two single-portion households. Greedy packing skips an
        # item that does not fit the remaining budget instead of backtracking.
        self.store.cut_stock('stall-a', 7, T0 + 1, 'open-window')
        smalls = [self.book('stall-a', f'hh-{i}', 1, at=T0 + 10 + i) for i in range(4)]
        big = self.book('stall-a', 'bulk', 3, at=T0)
        self.store.mark_transit(big['receipt_id'], T0 + 5)
        cut = self.store.cut_stock('stall-a', 2, T0 + 40, 'capacity-fault')
        # The in-transit big order ranks first but cannot fit the 2-portion budget, so
        # the first two small households are kept instead (two families served).
        self.assertEqual(cut['kept_receipts'], [smalls[0]['receipt_id'], smalls[1]['receipt_id']])
        self.assertIn(big['receipt_id'], cut['displaced_receipts'])
        # The in-transit big receipt is first in the ranking evidence and auditable.
        self.assertTrue(cut['ranking_evidence'][0]['in_transit_protected'])
        self.assertEqual(cut['ranking_evidence'][0]['decision'], 'displaced')
        view = self.store.lookup(big['receipt_id'])
        self.assertEqual(view['status'], DISPLACED)
        self.assertEqual(view['rebooking']['state'], 'needs-rebook')
        # Invariant: redeemed(0) + kept portions(2) <= actual stock(2).
        self.assertEqual(cut['board']['redeemed'] + cut['board']['promised'], 2)

    def test_in_transit_receipt_that_fits_is_protected(self):
        # When the in-transit receipt itself fits the cut budget it is always kept,
        # even against earlier-queued small receipts.
        self.store.cut_stock('stall-a', 6, T0 + 1, 'open-window')
        queued = self.book('stall-a', 'queued-1', 1, at=T0 + 20)
        moving = self.book('stall-a', 'moving-1', 2, at=T0 + 30)
        self.store.mark_transit(moving['receipt_id'], T0 + 31)
        cut = self.store.cut_stock('stall-a', 2, T0 + 40, 'trim')
        self.assertEqual(cut['kept_receipts'], [moving['receipt_id']])
        self.assertEqual(cut['displaced_receipts'], [queued['receipt_id']])


if __name__ == '__main__':
    unittest.main()
