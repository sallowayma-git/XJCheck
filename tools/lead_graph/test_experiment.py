"""Synthetic contract tests for the isolated study. Never open the holdout."""

import json
import random
from hashlib import sha256

import pytest

from tools.lead_graph import cpu, dataset
from tools.lead_graph.geometry import PORT, WIRE, Stroke, graph, traverse


@pytest.fixture(scope="module")
def exp():
    pytest.importorskip("torch")
    from tools.lead_graph import experiment

    return experiment


@pytest.fixture
def example():
    return {
        "shape": "elbow",
        "unit": 1.0,
        "nodes": [
            [WIRE, (0, 0), (4, 0), 0],
            [WIRE, (4, 0), (4, 2), 0],
            [WIRE, (2, -1), (2, 1), 0],
            [WIRE, (1, 0), (1, 1), 0],
            [PORT, (3.5, 2), (4.5, 2), 2],
            [PORT, (1.5, 1), (2.5, 1), 2],
        ],
        "owners": [1, 1, 2, None],
        "target": [4],
    }


def test_series():
    assert [dataset.split(f"test/GJ-{n}/panel") for n in [75, 76, 80, 85, 74, 73, 79, 81]] == [
        "train",
        "train",
        "train",
        "train",
        "val",
        "A",
        "A",
        "A",
    ]
    assert dataset.split("test/合同/PAC-74") == "B"


def test_invariants(example):
    def move(p):
        return 20 + p[1] * 7, -10 + p[0] * 7

    original = [Stroke(*v) for v in example["nodes"]]
    transformed = [Stroke(s.kind, move(s.a), move(s.b), s.layer) for s in original]
    assert graph(original, 1) == graph(transformed, 7)
    assert traverse(original, 1) == traverse(transformed, 7) == {4}


def test_labels_are_not_features(exp, example):
    x, links, edge, y, joint = exp.encode(example)
    labels = dict(zip(links, joint, strict=True))
    assert labels[0, 1] == 1 and labels[0, 2] == 0 and labels[0, 3] == -1
    assert y == [-1, -1, -1, -1, 1, 0]
    altered = {
        **example,
        "project": "ignored",
        "file": "id",
        "root": ("handle", 0),
        "direction": "ignored",
        "owners": [None] * 4,
        "target": [5],
    }
    assert exp.encode(altered)[:3] == (x, links, edge)
    assert not exp.deduplicate([example, altered])
    assert len(exp.deduplicate([example, example])["elbow"]) == 1


def test_broken_wire_and_unknown_losses(exp, example):
    _, links, _, y, joint = exp.encode(example, "cut", random.Random(42))
    assert set(y) == {-1}
    assert dict(zip(links, joint, strict=True))[0, 6] == 0
    v = exp.torch.tensor([0.6, 0.3], requires_grad=True)
    loss = exp.loss(v, exp.torch.tensor([-1.0, -1.0]))
    loss.backward()
    assert loss.item() == 0 and not v.grad.any()


def test_cpu_matches_training_and_rejects_corrupt_weights(exp, example, tmp_path):
    exp.torch.manual_seed(1)
    model = exp.Model("graph").eval()
    assert sum(p.numel() for p in model.parameters()) == 7682
    digest = exp.save_model(tmp_path, "sample", "graph", model, 0.999)
    path = tmp_path / "sample.json"
    loaded = cpu.load(path, digest)
    assert loaded
    data = exp.encode(example)
    ports, joints = model(exp.Batch([data]))
    result = cpu.infer(loaded, exp.nodes(example), 1)
    assert result["choice"] is None
    assert result["ports"] == pytest.approx({i: ports.sigmoid()[i].item() for i in (4, 5)}, abs=1e-6)
    assert result["joints"] == pytest.approx(
        dict(zip(data[1], joints.sigmoid().tolist(), strict=True)), abs=1e-6
    )
    assert cpu.load(path, "0" * 64) is None
    invalid = json.loads(path.read_bytes())
    invalid["version"] = "different"
    path.write_text(json.dumps(invalid), encoding="utf8")
    assert cpu.load(path, sha256(path.read_bytes()).hexdigest()) is None
    assert cpu.infer(cpu.load(tmp_path / "missing.json", digest), exp.nodes(example), 1) is None


def test_threshold_and_exclusive_scoring(exp, example, tmp_path):
    assert exp.threshold([({5}, 0.60001), ({4}, 0.8)], [example, example]) == 0.601
    assert exp.summarize([example, example, {"excluded": "no_leaf"}], [{4}, {4, 5}, set()]) == [1, 1, 1]
    (tmp_path / "frozen.json").write_text('{"inputs":{},"files":{}}', encoding="utf8")
    output = tmp_path / "test.jsonl"
    output.write_bytes(b"existing")
    with pytest.raises(FileExistsError):
        exp.test_once(tmp_path, tmp_path)
    assert output.read_bytes() == b"existing"
