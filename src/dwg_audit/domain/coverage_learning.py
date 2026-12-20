"""Read-only projections of the desktop physical coverage review ledger.

Only the numeric `features` of one task at a time are model inputs. Hold out
whole projects by group_key. IDs, source locations and decisions are provenance.
These observations never modify the electrical graph or promote a library entry.
"""

from __future__ import annotations

from collections import defaultdict
import math


SCHEMA_VERSION = "physical-coverage-learning-v1"


def _active(events):
    # The service has already validated the current drawing and target hashes.
    # Also support replay in ledger order, including withdrawal tombstones.
    latest = {}
    for event in events:
        key = (event["project_key"], event["item_id"])
        latest[key] = event
    return [event for event in latest.values() if event["action"] != "undo"]


def _slot(item):
    """A structure hash covers the whole symbol. Its slot is essential too."""
    evidence = item.get("evidence")
    if item["kind"] != "port" or not isinstance(evidence, dict) or not item.get("instance_path"):
        return None
    source = evidence.get("source") or {}
    marker = item.get("marker_handle") or ""
    if source.get("structure_id") and marker.startswith("discovered:") and marker.removeprefix("discovered:"):
        return ("geometry", source["structure_id"], marker)
    if source.get("definition_fingerprint") and source.get("registered_port_id"):
        return ("library", source["definition_fingerprint"], source["registered_port_id"])
    return None


def _origin(event):
    item = event["item"]
    return {
        **{field: event.get(field) for field in (
            "event_id", "created_at", "project_key", "project_id", "run_id",
            "item_id", "evidence_hash", "source_sha256",
        )},
        **{field: item.get(field) for field in (
            "file_id", "sheet_id", "instance_path", "marker_handle", "handle", "coordinates",
        )},
    }


def _knowledge(events):
    groups = defaultdict(list)
    for event in events:
        slot = _slot(event["item"])
        if slot and event["action"] in ("confirm", "reject"):
            groups[(event["project_key"], slot)].append(event)
    for (_, slot), sources in groups.items():
        conflict = len({e["action"] for e in sources}) > 1
        for event in sources:
            yield {
                **_origin(event), "slot_key": list(slot), "action": event["action"],
                "contact": event.get("contact"), "conflict": conflict,
            }


def learning_hints(item: dict, events: list[dict]) -> list[dict]:
    """Show the sources, including disagreements. Never infer wiring by analogy."""
    slot = _slot(item)
    if not slot:
        return []
    hints = []
    for row in _knowledge(_active(events)):
        if row["project_key"] != item.get("project_key") or row["project_id"] != item["project_id"]:
            continue
        if row["slot_key"] != list(slot) or row["item_id"] == item["item_id"]:
            continue
        if all(row[k] == item[k] for k in ("file_id", "sheet_id", "instance_path")):
            continue
        verdict = "确认为端口" if row["action"] == "confirm" else "判为非端口"
        prefix = "同一槽位的人工判断有冲突，请复核。" if row["conflict"] else ""
        hints.append({**row, "message": f"{prefix}同结构同槽位在另一实例上被{verdict}，接线需单独判断。"})
    return hints


def _features(item):
    """Whitelist pre-review evidence only. Never vectorise the review payload."""
    points = item["coordinates"]
    span = math.dist(points[0], points[-1])
    if item["kind"] == "wire":
        return {
            "length": span,
            "horizontal_fraction": abs(points[0][0] - points[-1][0]) / span if span else 0.0,
            "has_wire_style": int(bool(item.get("wire_style"))),
            "port_count": len(item.get("port_ids", ())),
            "line_group_count": len(item.get("line_group_ids", ())),
        }
    evidence = item.get("evidence")
    evidence = evidence if isinstance(evidence, dict) else {}
    peers = evidence.get("peer_observations", ())
    native = item.get("native_evidence") or {}
    # Slot coordinates use the definition's local origin and axes, independent
    # of where or how a copy was placed. Older snapshots lack this measurement.
    (x, y), (other_x, other_y) = evidence.get("slot_local", ((0, 0), (0, 0)))
    width, height = evidence.get("body_size", (0, 0))
    diagonal = math.hypot(width, height)
    return {
        "marker_span": span,
        "body_segment_count": evidence.get("body_segment_count", 0),
        "body_width_fraction": width / diagonal if diagonal else 0.0,
        "slot_x_fraction": x / width if width else 0.0,
        "slot_y_fraction": y / height if height else 0.0,
        "lead_dx_fraction": (x - other_x) / diagonal if diagonal else 0.0,
        "lead_dy_fraction": (y - other_y) / diagonal if diagonal else 0.0,
        "has_terminal_arc": int(bool(native.get("terminal_handle"))),
        "has_terminal_number": int(native.get("port_number") is not None),
        "wire_contact_count": len(item.get("wire_contacts", ())),
        "peer_count": len(peers),
        "peers_with_existing_port": sum(bool(p.get("existing_port_ids")) for p in peers),
        "competitor_count": len(evidence.get("competing_primitives", ())),
    }


def _contact_pair(event):
    """Resolve an exact reviewed pair. Proximity never supplies a missing identity."""
    item = event["item"]
    if event["action"] == "correct":
        target = event.get("alternative")
        if not target or target["item_id"] != event.get("alternative_id"):
            return None
    elif event["action"] in ("confirm", "reject"):
        options = event.get("alternatives", ())
        if item["kind"] == "port":
            contacts = item.get("wire_contacts", ())
            if len(contacts) != 1:
                return None
            wire = contacts[0]
            wire_id = wire.get("wire_id") or (item.get("native_evidence") or {}).get("wire_id")
            if wire_id:
                matches = [t for t in options if t["item_id"] == wire_id]
            elif wire.get("wire_handle"):
                matches = [t for t in options if t.get("handle") == wire["wire_handle"]]
            else:
                return None
        else:
            port_ids = item.get("port_ids", ())
            if len(port_ids) != 1:
                return None
            matches = [t for t in options if t["item_id"] == port_ids[0]]
        if len(matches) != 1:
            return None
        target = matches[0]
    else:
        return None
    if not target.get("coordinates") or {target["kind"], item["kind"]} != {"port", "wire"} or any(
        item[k] != target[k] for k in ("project_id", "file_id", "sheet_id")
    ):
        return None
    return (item, target) if item["kind"] == "port" else (target, item)


def _samples(event):
    item = event["item"]
    if not item.get("coordinates"):
        return
    source = {**_origin(event), "group_key": event["project_id"]}
    pair = _contact_pair(event)
    if event["action"] in ("confirm", "reject"):
        features = _features(item)
        if item["kind"] == "port":
            wire_features = _features(pair[1]) if pair else {}
            features["observed_wire_length"] = wire_features.get("length", 0.0)
            features["observed_wire_horizontal_fraction"] = wire_features.get("horizontal_fraction", 0.0)
        yield {
            **source, "task": f"is_{item['kind']}", "label": int(event["action"] == "confirm"),
            "features": features,
        }
    if pair and event["action"] in ("confirm", "correct") and event.get("contact") in ("confirmed", "rejected"):
        port, wire = pair
        distance = min(math.dist(p, w) for p in port["coordinates"] for w in wire["coordinates"])
        yield {
            **source, "task": "port_wire_contact", "label": int(event["contact"] == "confirmed"),
            "port_id": port["item_id"], "wire_id": wire["item_id"],
            "features": {**_features(port), **_features(wire), "endpoint_distance": distance},
        }


def review_outcome(event: dict, events: list[dict] | None = None) -> dict:
    samples = list(_samples(event))
    knowledge = bool(_slot(event["item"]) and event["action"] in ("confirm", "reject"))
    contact = any(sample["task"] == "port_wire_contact" for sample in samples)
    if contact and events and any(
        event["event_id"] in row["event_ids"] for row in build_learning_export(events)["contact_conflicts"]
    ):
        samples = [sample for sample in samples if sample["task"] != "port_wire_contact"]
        reason = "这条接线与其他人工判断有冲突，已排除接线样本，请复核。"
    elif event.get("contact") in ("confirmed", "rejected") and not contact:
        reason = "接线对象不唯一或无法定位，未生成接线样本。"
    elif samples:
        reason = "已记录二分类样本。附近对象可能同时成立，未生成排序样本。"
    else:
        reason = "仅保留审核记录，未对对象或具体接线作出明确的二分类判断。"
    return {"knowledge": knowledge, "sample": bool(samples), "ranking": False, "reason": reason}


def build_learning_export(events: list[dict], *, history=None) -> dict:
    active = _active(events)
    knowledge = list(_knowledge(active))
    slots = {(row["project_key"], tuple(row["slot_key"])) for row in knowledge if row["conflict"]}
    contact_conflicts = []
    samples = []
    pairs = defaultdict(list)
    rejected = {(e["project_key"], e["item_id"]): e["event_id"] for e in active if e["action"] == "reject"}
    for event in active:
        for sample in _samples(event):
            if sample["task"] == "port_wire_contact":
                key = (sample["project_key"], sample["port_id"], sample["wire_id"])
                pairs[key].append(sample)
            else:
                samples.append(sample)
    # A single contact can be reviewed independently from both ends.
    for (project, port_id, wire_id), reviews in pairs.items():
        ids = [row["event_id"] for row in reviews]
        labels = {row["label"] for row in reviews}
        # A positive contact also requires both physical objects to exist.
        invalid_ends = [rejected[(project, end)] for end in (port_id, wire_id) if (project, end) in rejected]
        if len(labels) > 1 or (1 in labels and invalid_ends):
            contact_conflicts.append({
                "project_key": project, "port_id": port_id, "wire_id": wire_id, "event_ids": ids + invalid_ends,
            })
        else:
            samples.append({**reviews[-1], "event_ids": ids})
    # Desktop alternatives are a truncated neighbourhood. They provide neither
    # exclusivity nor exhaustive binary decisions required by candidate_ranking.
    result = {
        "schema_version": SCHEMA_VERSION, "knowledge": knowledge, "samples": samples,
        "ranking_groups": [], "contact_conflicts": contact_conflicts,
        "counts": {
            "events": len(active), "knowledge": len(knowledge), "samples": len(samples),
            "conflicts": len(slots) + len(contact_conflicts), "ranking_groups": 0,
        },
    }
    if history is not None:
        ids = {event["event_id"] for event in active}
        result["judgments"] = [dict(row, active=row["choice"]["event_id"] in ids) for row in history]
        result["counts"]["judgments"] = len(result["judgments"])
    return result
