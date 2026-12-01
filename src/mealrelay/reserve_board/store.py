"""SQLite-backed reservation ledger.

The ledger owns stalls, receipts and stock-cut events. Every mutating operation
runs in a single ``BEGIN IMMEDIATE`` transaction so concurrent bookings for the
last portion are serialized: exactly one transaction commits.
"""

from contextlib import contextmanager
from pathlib import Path
import json
import sqlite3

from ..domain import InputError, canonical, integer, wording
from .contracts import (BookingConflict, DISPLACED, ISSUED, IN_TRANSIT, REDEEMED,
                        Receipt, SoldOut, cut_identity, receipt_identity)
from .policy import choose_displacements


class ReservationStore:
    def __init__(self, path):
        self.database = Path(path)
        self.database.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute('PRAGMA journal_mode = WAL')
            db.executescript('''
                CREATE TABLE IF NOT EXISTS rb_stalls(
                    stall_id TEXT PRIMARY KEY, label TEXT NOT NULL,
                    stock_actual INTEGER NOT NULL, version INTEGER NOT NULL, updated_at INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS rb_receipts(
                    receipt_id TEXT PRIMARY KEY, order_key TEXT NOT NULL, viewer TEXT NOT NULL,
                    stall_id TEXT NOT NULL, portions INTEGER NOT NULL, status TEXT NOT NULL,
                    signed_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
                    reason TEXT NOT NULL DEFAULT '', cut_id TEXT NOT NULL DEFAULT '',
                    rank_basis TEXT NOT NULL DEFAULT '{}',
                    UNIQUE(viewer, order_key));
                CREATE TABLE IF NOT EXISTS rb_cuts(
                    cut_id TEXT PRIMARY KEY, stall_id TEXT NOT NULL,
                    old_stock INTEGER NOT NULL, new_stock INTEGER NOT NULL,
                    at INTEGER NOT NULL, reason TEXT NOT NULL, displaced TEXT NOT NULL,
                    evidence TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS rb_receipt_stall ON rb_receipts(stall_id,status);
            ''')

    @contextmanager
    def connect(self):
        handle = sqlite3.connect(self.database, isolation_level=None, timeout=8)
        handle.execute('PRAGMA foreign_keys = ON')
        try:
            yield handle
        finally:
            handle.close()

    @contextmanager
    def txn(self):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            try:
                yield db
            except BaseException:
                db.rollback()
                raise
            else:
                db.commit()

    # ------------------------------------------------------------------ stalls
    def seed_stalls(self, stalls, at):
        seeded = []
        with self.txn() as db:
            for raw in stalls:
                stall_id = wording(raw.get('id', ''), 'stall id', 80)
                label = wording(raw.get('label', stall_id), 'stall label', 200)
                stock = integer(raw.get('stock', 0), 'stall stock', 0)
                if not stall_id:
                    raise InputError('stall id required')
                existing = db.execute('SELECT 1 FROM rb_stalls WHERE stall_id=?', (stall_id,)).fetchone()
                if existing:
                    continue
                db.execute('INSERT INTO rb_stalls VALUES (?,?,?,?,?)',
                           (stall_id, label, stock, 1, at))
                seeded.append(stall_id)
        return {'seeded': seeded, 'at': at}

    def _stall(self, db, stall_id):
        row = db.execute('SELECT stall_id,label,stock_actual,version,updated_at FROM rb_stalls WHERE stall_id=?',
                         (stall_id,)).fetchone()
        if row is None:
            raise InputError(f'unknown stall: {stall_id}')
        return row

    def _outstanding(self, db, stall_id):
        rows = db.execute(
            "SELECT receipt_id,order_key,viewer,stall_id,portions,status,signed_at,updated_at,reason,cut_id,rank_basis "
            "FROM rb_receipts WHERE stall_id=? AND status IN (?,?) ORDER BY signed_at,receipt_id",
            (stall_id, ISSUED, IN_TRANSIT)).fetchall()
        return [Receipt.from_row(r) for r in rows]

    def _redeemed(self, db, stall_id):
        row = db.execute('SELECT COALESCE(SUM(portions),0) FROM rb_receipts WHERE stall_id=? AND status=?',
                         (stall_id, REDEEMED)).fetchone()
        return row[0]

    def _board_balance(self, db, stall_row):
        stall_id, _, stock, _, _ = stall_row
        promised = sum(r.portions for r in self._outstanding(db, stall_id))
        redeemed = self._redeemed(db, stall_id)
        return stock - redeemed - promised, stock, redeemed, promised

    # ---------------------------------------------------------------- booking
    def book(self, viewer, stall_id, order_key, portions, at):
        """Idempotent booking. Retries with the same key never occupy twice."""
        rid = receipt_identity(viewer, order_key)
        with self.txn() as db:
            prior = db.execute('SELECT receipt_id,order_key,viewer,stall_id,portions,status,signed_at,updated_at,'
                               'reason,cut_id,rank_basis FROM rb_receipts WHERE receipt_id=?', (rid,)).fetchone()
            if prior is not None:
                existing = Receipt.from_row(prior)
                if existing.stall_id != stall_id or existing.portions != portions:
                    raise BookingConflict('order_key already signed with different stall or portions')
                return existing.to_dict() | {'idempotent_replay': True}
            stall = self._stall(db, stall_id)
            balance, stock, redeemed, promised = self._board_balance(db, stall)
            if balance < portions:
                raise SoldOut(f'stall {stall_id} has {balance} bookable portion(s), requested {portions}')
            db.execute('INSERT INTO rb_receipts VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                       (rid, order_key, viewer, stall_id, portions, ISSUED, at, at, '', '', '{}'))
            receipt = Receipt(rid, order_key, viewer, stall_id, portions, ISSUED, at, at)
            return receipt.to_dict() | {'idempotent_replay': False,
                                        'board': {'stock_actual': stock, 'redeemed': redeemed,
                                                  'promised': promised + portions,
                                                  'bookable_after': balance - portions}}

    # --------------------------------------------------------------- stock cut
    def cut_stock(self, stall_id, new_stock, at, reason):
        reason = wording(reason, 'cut reason', 200)
        new_stock = integer(new_stock, 'new stock', 0)
        with self.txn() as db:
            stall = self._stall(db, stall_id)
            _, label, old_stock, version, _ = stall
            redeemed = self._redeemed(db, stall_id)
            if new_stock < redeemed:
                raise InputError(
                    f'cut to {new_stock} cannot cover {redeemed} already redeemed portion(s)')
            outstanding = self._outstanding(db, stall_id)
            kept, displaced, evidence = choose_displacements(outstanding, new_stock, redeemed)
            cid = cut_identity(stall_id, new_stock, at, reason)
            db.execute('UPDATE rb_stalls SET stock_actual=?, version=?, updated_at=? WHERE stall_id=?',
                       (new_stock, version + 1, at, stall_id))
            displaced_ids = []
            for receipt in displaced:
                displaced_ids.append(receipt.receipt_id)
                basis = next((item for item in evidence if item['receipt_id'] == receipt.receipt_id), {})
                db.execute('UPDATE rb_receipts SET status=?, updated_at=?, reason=?, cut_id=?, rank_basis=? '
                           'WHERE receipt_id=?',
                           (DISPLACED, at, reason or 'stock-cut', cid, canonical(basis), receipt.receipt_id))
            for receipt in kept:
                basis = next((item for item in evidence if item['receipt_id'] == receipt.receipt_id), {})
                db.execute('UPDATE rb_receipts SET updated_at=?, rank_basis=? WHERE receipt_id=?',
                           (at, canonical(basis), receipt.receipt_id))
            db.execute('INSERT INTO rb_cuts VALUES (?,?,?,?,?,?,?,?)',
                       (cid, stall_id, old_stock, new_stock, at, reason,
                        canonical(displaced_ids), canonical(evidence)))
            # Re-read and verify the invariant inside the same transaction.
            balance, stock_after, redeemed_after, promised_after = self._board_balance(
                db, (stall_id, label, new_stock, version + 1, at))
            if redeemed_after + promised_after > stock_after:
                raise InputError('post-cut invariant violated')
            return {'cut_id': cid, 'stall_id': stall_id, 'old_stock': old_stock,
                    'new_stock': new_stock, 'at': at, 'reason': reason,
                    'displaced_receipts': displaced_ids,
                    'kept_receipts': [r.receipt_id for r in kept],
                    'ranking_evidence': evidence,
                    'board': {'stock_actual': stock_after, 'redeemed': redeemed_after,
                              'promised': promised_after, 'bookable': balance}}

    # --------------------------------------------------------- receipt lifecycle
    def _get(self, db, receipt_id):
        row = db.execute('SELECT receipt_id,order_key,viewer,stall_id,portions,status,signed_at,updated_at,'
                         'reason,cut_id,rank_basis FROM rb_receipts WHERE receipt_id=?',
                         (receipt_id,)).fetchone()
        if row is None:
            raise InputError(f'unknown receipt: {receipt_id}')
        return Receipt.from_row(row)

    def mark_transit(self, receipt_id, at):
        with self.txn() as db:
            receipt = self._get(db, receipt_id)
            if receipt.status == DISPLACED:
                raise InputError('displaced receipt must be rebooked before transit')
            if receipt.status == REDEEMED:
                raise InputError('receipt already redeemed')
            if receipt.status == IN_TRANSIT:
                return receipt.to_dict() | {'idempotent_replay': True}
            db.execute('UPDATE rb_receipts SET status=?, updated_at=? WHERE receipt_id=?',
                       (IN_TRANSIT, at, receipt_id))
            return self._get(db, receipt_id).to_dict()

    def redeem(self, receipt_id, at):
        with self.txn() as db:
            receipt = self._get(db, receipt_id)
            if receipt.status == REDEEMED:
                return receipt.to_dict() | {'idempotent_replay': True}
            if receipt.status == DISPLACED:
                raise InputError('displaced receipt cannot be redeemed; rebook instead')
            stall = self._stall(db, receipt.stall_id)
            actual_stock = stall[2]
            redeemed_total = self._redeemed(db, receipt.stall_id)
            balance, stock, redeemed, promised = self._board_balance(db, stall)
            # This receipt's own portions are already counted as promised; only the
            # redeemed meals permanently consume actual stock.
            if actual_stock - redeemed_total < receipt.portions:
                raise SoldOut('stall stock no longer covers this receipt')
            db.execute('UPDATE rb_receipts SET status=?, updated_at=? WHERE receipt_id=?',
                       (REDEEMED, at, receipt_id))
            return self._get(db, receipt_id).to_dict() | {
                'board': {'stock_actual': stock, 'redeemed': redeemed + receipt.portions,
                          'promised': promised - receipt.portions,
                          'bookable_after': balance}}

    def lookup(self, receipt_id):
        with self.connect() as db:
            db.execute('BEGIN DEFERRED')
            receipt = self._get(db, receipt_id)
            payload = receipt.to_dict()
            if receipt.status == DISPLACED:
                cut = db.execute('SELECT at,reason,new_stock FROM rb_cuts WHERE cut_id=?',
                                 (receipt.cut_id,)).fetchone()
                payload['rebooking'] = {
                    'state': 'needs-rebook',
                    'cut_id': receipt.cut_id,
                    'cut_at': cut[0] if cut else None,
                    'cut_reason': cut[1] if cut else receipt.reason,
                    'remaining_stock': cut[2] if cut else None,
                    'guidance': 'please rebook at another stall or a later shift; this receipt no longer occupies portions'}
            else:
                payload['rebooking'] = {'state': 'not-required'}
            return payload

    # ----------------------------------------------------------------- queries
    def available_stalls(self, at):
        """Only stalls that still have bookable portions are returned."""
        with self.connect() as db:
            db.execute('BEGIN DEFERRED')
            rows = db.execute('SELECT stall_id,label,stock_actual,version,updated_at FROM rb_stalls ORDER BY stall_id')
            result = []
            for stall in rows:
                balance, stock, redeemed, promised = self._board_balance(db, stall)
                if balance > 0:
                    result.append({'stall_id': stall[0], 'label': stall[1],
                                   'stock_actual': stock, 'redeemed': redeemed,
                                   'promised': promised, 'bookable': balance,
                                   'version': stall[3], 'updated_at': stall[4]})
            return {'at': at, 'stalls': result, 'returned': len(result)}
