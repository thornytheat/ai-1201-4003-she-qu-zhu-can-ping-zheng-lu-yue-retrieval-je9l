from dataclasses import dataclass

from ..domain import InputError, fingerprint, integer, object_value, wording

ISSUED = 'issued'
IN_TRANSIT = 'in-transit'
REDEEMED = 'redeemed'
DISPLACED = 'displaced'

# Receipts that still occupy a portion and can be exchanged for a meal.
OUTSTANDING = (ISSUED, IN_TRANSIT)
TERMINAL = (REDEEMED, DISPLACED)


class SoldOut(InputError):
    """The stall cannot cover the requested portions right now."""


class BookingConflict(InputError):
    """An idempotency key was reused with different booking terms."""


@dataclass(frozen=True)
class Stall:
    stall_id: str
    label: str
    stock_actual: int
    redeemed: int
    version: int
    updated_at: int

    @classmethod
    def parse(cls, raw):
        data = object_value(raw, 'stall')
        stall_id = wording(data.get('id', ''), 'stall id', 80)
        label = wording(data.get('label', stall_id), 'stall label', 200)
        if not stall_id:
            raise InputError('stall id required')
        stock = integer(data.get('stock', data.get('stock_actual', 0)), 'stall stock', 0)
        return cls(stall_id, label, stock, 0, 1, integer(data.get('updated_at', 0), 'updated_at'))


@dataclass(frozen=True)
class Receipt:
    receipt_id: str
    order_key: str
    viewer: str
    stall_id: str
    portions: int
    status: str
    signed_at: int
    updated_at: int
    reason: str = ''
    cut_id: str = ''
    rank_basis: dict = None

    @property
    def outstanding(self):
        return self.status in OUTSTANDING

    @classmethod
    def from_row(cls, row):
        import json
        return cls(row[0], row[1], row[2], row[3], row[4], row[5], row[6], row[7],
                   row[8], row[9], json.loads(row[10] or '{}'))

    def to_dict(self):
        return {'receipt_id': self.receipt_id, 'order_key': self.order_key, 'viewer': self.viewer,
                'stall_id': self.stall_id, 'portions': self.portions, 'status': self.status,
                'signed_at': self.signed_at, 'updated_at': self.updated_at, 'reason': self.reason,
                'cut_id': self.cut_id, 'rank_basis': self.rank_basis or {}}


def receipt_identity(viewer, order_key):
    return 'rb-' + fingerprint((viewer, order_key))[:16]


def cut_identity(stall_id, new_remaining, at, reason):
    return 'cut-' + fingerprint((stall_id, new_remaining, at, reason))[:12]


def booking_terms(raw):
    data = object_value(raw, 'booking')
    stall_id = wording(data.get('stall_id', ''), 'stall_id', 80)
    order_key = wording(data.get('order_key', ''), 'order_key', 120)
    if not stall_id or not order_key:
        raise InputError('stall_id and order_key are required')
    portions = integer(data.get('portions', 1), 'portions', 1, 1000)
    return stall_id, order_key, portions
