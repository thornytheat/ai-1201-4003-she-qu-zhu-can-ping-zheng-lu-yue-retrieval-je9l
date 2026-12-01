"""Reservation board service: request parsing and frame integration."""

from ..domain import InputError, integer, object_value, wording
from .contracts import BookingConflict, SoldOut, booking_terms
from .store import ReservationStore


def stalls_from_frame(frame):
    """Derive seedable stalls from a counter-feed frame's records."""
    stalls = []
    for record in frame.data.get('records', ()):
        meta = record.get('meta', {}) if isinstance(record, dict) else {}
        capacity = integer(meta.get('capacity', 0), 'capacity', 0)
        reserved = integer(meta.get('reserved', 0), 'reserved', 0)
        buffer = integer(meta.get('buffer', 0), 'buffer', 0)
        stock = max(capacity - reserved - buffer, 0)
        if stock > 0:
            stalls.append({'id': record.get('id'), 'label': record.get('label', record.get('id')),
                           'stock': stock})
    return stalls


class ReservationService:
    def __init__(self, store: ReservationStore, clock):
        self.store = store
        self.clock = clock

    def seed_from_frame(self, frame, at=None):
        return self.store.seed_stalls(stalls_from_frame(frame), self.clock() if at is None else at)

    def search(self):
        return self.store.available_stalls(self.clock())

    def book(self, actor, raw):
        stall_id, order_key, portions = booking_terms(raw)
        return self.store.book(actor.key, stall_id, order_key, portions, self.clock())

    def cut(self, raw):
        data = object_value(raw, 'stock cut')
        stall_id = wording(data.get('stall_id', ''), 'stall_id', 80)
        if not stall_id:
            raise InputError('stall_id required')
        new_stock = integer(data.get('new_stock', data.get('remaining', 0)), 'new_stock', 0)
        reason = wording(data.get('reason', 'stock-cut'), 'reason', 200)
        at = integer(data.get('at', self.clock()), 'at')
        return self.store.cut_stock(stall_id, new_stock, at, reason)

    def mark_transit(self, raw):
        data = object_value(raw, 'transit update')
        receipt_id = wording(data.get('receipt_id', ''), 'receipt_id', 120)
        if not receipt_id:
            raise InputError('receipt_id required')
        return self.store.mark_transit(receipt_id, self.clock())

    def redeem(self, raw):
        data = object_value(raw, 'redemption')
        receipt_id = wording(data.get('receipt_id', ''), 'receipt_id', 120)
        if not receipt_id:
            raise InputError('receipt_id required')
        return self.store.redeem(receipt_id, self.clock())

    def lookup(self, receipt_id):
        return self.store.lookup(receipt_id)


__all__ = ['ReservationService', 'BookingConflict', 'SoldOut', 'stalls_from_frame']
