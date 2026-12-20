"""Offline release gates. No runtime imports this experimental policy."""
from math import dist

from dwg_audit.audit.native_pin_binding import EXACT


def outcome(search, vote, declared, *, records, own_pin=False, peer_text=False,
            audit_passed=False, human_dispute=False, open_references=False,
            pair_conflict=False, branches=False, marker_length=0.):
    """Classify a proposed witness without touching the production ledger."""
    if human_dispute or open_references or pair_conflict or records > 1:
        return "question"
    if not audit_passed:
        return "veto"
    answer = vote.get("answer")
    if (search.status != "complete" or vote.get("status") != "selected"
            or answer not in search.hits):
        return "diagnostic"
    if not records or not declared:
        return "suggestion"
    if answer not in declared:
        return "question"
    path = search.hits[answer]
    if not (own_pin and peer_text and len(declared) == 1 and records == 1):
        return "diagnostic"
    if branches or path.tees or path.crosses or path.middle or path.layers or len(search.hits) != 1:
        return "diagnostic"
    # Only a terminal offset can be documented by the existing gap proof.
    # A cut between conductors is never repaired, even at small distance.
    if any(step[3] for step in path.steps[:-1]):
        return "diagnostic"
    _, a, b, *_ = path.steps[-1]
    if not marker_length > 0 or dist(a, b) > max(EXACT, .015 * marker_length):
        return "diagnostic"
    return "supported"
