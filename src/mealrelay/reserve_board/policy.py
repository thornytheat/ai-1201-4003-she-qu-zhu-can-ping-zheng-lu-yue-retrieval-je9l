"""Deterministic rebooking policy.

When a stall's stock is cut below what the outstanding receipts already promise,
the board must decide which receipts still exchange for a meal and which are sent
for rebooking. The policy is a total order, so two observers recomputing the same
board always obtain the same displaced set.

Protection order (highest keep-rank first):

1. receipts already marked in-transit -- holders are on the way;
2. smaller orders -- keeping more households served beats one large order;
3. earlier signed receipts -- first signed, first protected within equal size;
4. receipt id -- a final deterministic tie breaker.

The rank basis is attached to every receipt so the decision is auditable.
"""

from .contracts import ISSUED, IN_TRANSIT


def keep_rank(receipt):
    """Lower tuple sorts earlier = stronger claim to the remaining stock."""
    transit_rank = 0 if receipt.status == IN_TRANSIT else 1
    return (transit_rank, receipt.portions, receipt.signed_at, receipt.receipt_id)


def rank_receipts(receipts):
    """Return (kept, displaced) candidates plus per-receipt rank evidence."""
    outstanding = [r for r in receipts if r.status in (ISSUED, IN_TRANSIT)]
    ordered = sorted(outstanding, key=keep_rank)
    evidence = []
    for position, receipt in enumerate(ordered):
        evidence.append({
            'receipt_id': receipt.receipt_id,
            'position': position,
            'in_transit_protected': receipt.status == IN_TRANSIT,
            'portions': receipt.portions,
            'signed_at': receipt.signed_at,
            'rank_key': list(keep_rank(receipt)),
        })
    return ordered, evidence


def choose_displacements(receipts, remaining_actual, already_redeemed):
    """Pick outstanding receipts to displace so the invariant holds.

    redeemed + outstanding portions <= remaining_actual after the cut.
    Returns (kept_receipts, displaced_receipts, evidence).
    """
    ordered, evidence = rank_receipts(receipts)
    budget = remaining_actual - already_redeemed
    if budget < 0:
        # Redeemed meals can never exceed actual stock; a malformed cut is rejected
        # by the service before reaching here, but stay defensive.
        budget = 0
    kept, displaced, covered = [], [], 0
    keep_ids = set()
    for receipt in ordered:
        if covered + receipt.portions <= budget:
            kept.append(receipt)
            keep_ids.add(receipt.receipt_id)
            covered += receipt.portions
        else:
            displaced.append(receipt)
    for item in evidence:
        item['decision'] = 'kept' if item['receipt_id'] in keep_ids else 'displaced'
        item['portions_budget_after_cut'] = budget
    return kept, displaced, evidence
