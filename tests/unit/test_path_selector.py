import hashlib
import json

import pytest

from tools.lead_graph.path_examples import geometric_field
from tools.lead_graph.path_model import PARAMETERS, SEEDS, SHAPES, consensus, decide, load
from tools.lead_graph.path_policy import outcome
from tools.lead_graph.path_search import Drawing


def page(end=(10, 0), *, other=(), terminals=None, dots=(), strokes=(), pins=()):
    wires = {"a": ((0., 0.), end, False), **dict(other)}
    return Drawing(wires, {"T": (10, 0)} if terminals is None else terminals, pins, strokes, dots, 1.)


def judge(result, **changes):
    proof = dict(records=1, own_pin=True, peer_text=True, audit_passed=True, marker_length=1.,
                 declared={"T"}, vote={"status": "selected", "answer": "T"})
    return outcome(result, **{**proof, **changes})


def test_cut_branch_parallel_and_deleted_peer_do_not_pass_even_with_a_confident_vote():
    cut = page((4., 0), other={"b": ((4.01, 0), (10., 0), False)}).walk("a", 0)
    assert cut.hits["T"].gap == pytest.approx(.01)
    assert judge(cut) == "diagnostic"
    branch = page(other={"b": ((5, 0), (5, 4), False)}, terminals={"T": (10, 0), "X": (5, 4)}).walk("a", 0)
    assert judge(branch) == "diagnostic"
    parallel = page(other={"b": ((0, .2), (10, .2), False)}, terminals={"T": (10, .2)}).walk("a", 0)
    assert judge(parallel) == "diagnostic"
    assert judge(page(terminals={}).walk("a", 0)) == "diagnostic"


def test_junctions_middle_and_layer_are_distinct_from_clean_paths():
    for start, kind in [((5, 0), "tees"), ((5, -4), "crosses")]:
        opts = dict(other={"b": (start, (5, 4), False)}, terminals={"T": (5, 4)})
        result = page(**opts).walk("a", 0)
        assert getattr(result.hits["T"], kind) == 1
        assert judge(result) == "diagnostic"
        assert not getattr(page(**opts, dots=[(5, 0)]).walk("a", 0).hits["T"], kind)
    result = page((5, 0), other={"b": ((5, 0), (10, 0), True)}).walk("a", 0)
    assert result.hits["T"].layers and judge(result) == "diagnostic"
    result = page(terminals={"T": (5, 0)}).walk("a", 0)
    assert result.hits["T"].middle and judge(result) == "diagnostic"


def test_no_passage_through_origin_symbol_or_unnumbered_pin():
    assert not page(other={"b": ((0, 0), (-5, 0), False)}, terminals={"T": (-5, 0)}).walk("a", 0).hits
    assert not page(strokes=[((5, -1), (5, 1))]).walk("a", 0).hits
    assert not page(pins=[(5, 0)]).walk("a", 0).hits
    assert not page((2, 0), strokes=[((2.1, -1), (2.1, 1))], terminals={"T": (2.2, 0)}).walk("a", 0).hits


def test_search_limit_invalidates_an_earlier_hit():
    result = page(other={"b": ((4, 0), (4, 4), False)}).walk("a", 0, limit=1)
    assert result.status == "limit" and not result.hits and judge(result) == "diagnostic"


def test_offset_and_every_veto_take_precedence():
    result = page(terminals={"T": (9.99, 0)}).walk("a", 0)
    assert result.hits["T"].gap == pytest.approx(.01)
    assert judge(result) == "supported"
    assert judge(result, declared={"OTHER"}) == "question"
    assert judge(result, records=2) == "question"
    assert judge(result, records=0) == "suggestion"
    for key in ("human_dispute", "open_references", "pair_conflict", "branches"):
        assert judge(result, **{key: True}) != "supported"
    for key in ("own_pin", "peer_text", "audit_passed"):
        assert judge(result, **{key: False}) != "supported"
    assert judge(result, marker_length=.5) == "diagnostic"


def test_deletion_rebuilds_every_shortlist_and_rank():
    drawing = page(terminals={i: (10+i*.1, .1) for i in range(10)})
    result = drawing.walk("a", 0)
    before = geometric_field((0, 0), (10, 0), 1., drawing.terminals, result)
    gone = geometric_field((0, 0), (10, 0), 1., drawing.terminals, result, {0})
    assert 0 not in gone["ids"] and len(gone["ids"]) == len(before["ids"])
    assert set(gone["ids"]) - set(before["ids"])
    assert before["features"][1][-3:] == [.5, .5, .5]
    assert gone["features"][0][-3:] == [1., 1., 1.]


def test_missing_damaged_and_nonunanimous_networks_abstain(tmp_path):
    file = tmp_path / "weights.json"
    assert load(file, "missing") is None
    file.write_bytes(b"bad")
    assert load(file, "wrong") is None
    assert decide(None, {})["answer"] is None
    model = {}
    for key, (n, m) in SHAPES.items():
        model[key + ".weight"] = [[0.] * m for _ in range(n)]
        model[key + ".bias"] = [0.] * n
    model["refuse.bias"] = [20.]
    file.write_text(json.dumps(dict(seeds=SEEDS, models=[model]*5, threshold=.95)))
    weights = load(file, hashlib.sha256(file.read_bytes()).hexdigest())
    field = dict(ids=["T"], features=[[1.] * 18])
    assert PARAMETERS <= 20_000 and decide(weights, field)["votes"][0][0] is None
    for last in [(0, .94), (None, 1.), (1, .99)]:
        assert consensus(field, [(0, .99)] * 4 + [last], .95) is None
