"""Replay the retained pytest DXF fault cases. No training or thresholds here."""

import json
from argparse import ArgumentParser
from pathlib import Path

from dwg_audit.report.physical_coverage import read_physical_coverage

from .cpu import infer, load
from .dataset import Page, pages


def faults(root):
    for i, name in enumerate(
        (
            "cut_tap",
            "cut_bus",
            "extra_branch",
            "missing_junction",
            "peer_number",
            "direct_number",
            "other_slot",
        ),
        1,
    ):
        yield (
            root / f"test_physical_decision_on_one_{i}",
            name,
            {"other_slot": "2B0C4", "direct_number": "349CA"}.get(name, "349E1"),
        )
    for i, name in enumerate(
        (
            "cut",
            "cut_witness",
            "added_branch",
            "wrong_remote",
            "wrong_number",
            "missing_view",
            "lead_disagrees",
            "missing_strip",
            "wrong_strip",
            "other_marker",
            "dashed",
            "dashed_layer",
            "frame",
            "border_layer",
            "hidden",
            "closed_layer",
            "local_conflict",
            "remote_conflict",
        ),
        2,
    ):
        if name != "lead_disagrees":
            yield root / f"test_lead_without_a_native_rec{i}", name, "1E345"
    for name in ("cut", "unavailable", "different"):
        yield root / "test_offset_with_unique_eviden0" / name, "offset_" + name, "102B8"


def audit(root, folder):
    manifest = json.loads((folder / "frozen.json").read_text(encoding="utf8"))
    models = {
        k: load(folder / (k + ".json"), v) for k, v in manifest["files"].items() if k.startswith("graph-")
    }
    assert len(models) == 5 and all(models.values())
    raw = {k: [] for k in models}
    absent = []
    for parent, name, handle in faults(root):
        (f,) = parent.rglob("findings.json")
        found = [
            r
            for r in read_physical_coverage(f.parent, kind="port", status="candidate")
            if r.get("native_evidence", {}).get("wire_handle") == handle
        ]
        if not found:
            assert name in ("frame", "border_layer", "hidden", "closed_layer"), name
            absent.append(name)
            continue
        (item,) = found
        assert item["candidate_decision"]["status"] == "review", name
        (page,) = [Page(*p) for p in pages(f.parent, multiline=False) if p[0] == item["file_id"]]
        if handle not in page.wires:
            absent.append(name)
            continue
        graph, _, _ = page.context_for(handle, item["wire_contacts"][0]["wire_side"])
        for k, m in models.items():
            if infer(m, graph, page.unit)["choice"]:
                raw[k].append(name)
    return {"absent": absent, "unguarded": raw}


if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument("pytest_root", type=Path)
    parser.add_argument("folder", type=Path)
    args = parser.parse_args()
    print(audit(args.pytest_root, args.folder))
