"""Shared JSON contract for physical suggestions, with no CAD or desktop dependencies."""
import hashlib
import json
import re


SCHEMA = "physical-prelabel-v1"
IDENTITY = ("project_id", "file_id", "sheet_id", "port_id", "instance_path",
            "source_sha256", "evidence_hash", "wire_id", "wire_handle", "sample_version", "dxf_sha256")
QUESTIONS = ("port", "touch", "direct")
CATEGORIES = ("conflict", "negative", "unknown", "agreed")
VIEWS = ("unanimous_without_records", "unassigned_number")
DIRECT_NOTE = "仅判断指定线段远端是否直达另一实例的物理端口。未直达或未知均不代表电气断路。"


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _hash(value):
    return hashlib.sha256(_json(value).encode()).hexdigest()


def observed_item(item):
    """Discard model suggestions for evidence fingerprints and training examples."""
    return {k: v for k, v in item.items() if k not in ("label_ranking", "lead_trace", "candidate_decision")}


def physical_sample_hash(source_sha256, port):
    """The three v1 questions concern the original port and wire observations.

    Derived identity may depend on another sheet. Human review still fingerprints
    the current evidence including that identity, excluding advisory scores.
    """
    sample = {**observed_item(port), "item_id": port["port_id"]}
    sample.pop("pin_binding", None)
    return _hash([source_sha256, _json(sample)])


def validate_reply(task, reply, source):
    if not isinstance(reply, dict) or any(reply.get(key) not in ("yes", "no", "unknown") for key in QUESTIONS):
        raise ValueError(f"Invalid {source} answer")
    if not all(isinstance(reply.get(k), str) and reply[k].strip() for k in ("model", "reason")):
        raise ValueError(f"Missing {source} model or reason")
    model = reply["model"].casefold()
    if source not in model or ("luna" if source == "terra" else "terra") in model:
        raise ValueError(f"Model does not match {source}")
    if type(reply.get("confidence")) not in (int, float) or not 0 <= reply["confidence"] <= 1:
        raise ValueError(f"Invalid {source} confidence")
    if not task["wire_id"] and (reply["touch"], reply["direct"]) != ("unknown", "unknown"):
        raise ValueError("Contact and direct reach require a unique wire")
    if "final_review" in reply:
        review = reply["final_review"]
        initial = reply.get("initial_answer")
        previous = reply.get("round2_direct", initial.get("direct") if isinstance(initial, dict) else None)
        if (not isinstance(review, dict) or previous not in ("yes", "no", "unknown")
                or review.get("previous_direct") != previous or review.get("final_direct") != reply["direct"]
                or not task["wire_handle"] or review.get("wire_handle") != task["wire_handle"]
                or not all(isinstance(review.get(k), str) and review[k].strip()
                           for k in ("previous_reason", "source"))):
            raise ValueError("Final review does not match the previous answer, current verdict or wire")
    elif "round2_direct" in reply and reply["round2_direct"] != reply["direct"]:
        raise ValueError("Final choice differs from the second-round answer")
    if "round2_reason" in reply and not isinstance(reply["round2_reason"], str):
        raise ValueError("Invalid second-round reason")
    for key in ("sample_version", "dxf_sha256"):
        if not isinstance(reply.get(key), str) or not re.fullmatch("[0-9a-f]{64}", reply[key]):
            raise ValueError(f"Missing or invalid {source} {key}")
    for key in (*IDENTITY, "insert_handle", "coordinates", "marker_handle", "definition",
                "wire_coordinates", "wire_state"):
        if (key in IDENTITY or key in reply) and (key not in reply or reply[key] != task[key]):
            raise ValueError(f"Stale or invalid {source} {key}")


def display_reply(reply):
    """Keep the original transcript in the full bundle, show only current reasoning in the UI."""
    if reply is None:
        return None
    result = {k: reply[k] for k in (*IDENTITY, "model", "reason", "confidence", *QUESTIONS)}
    reason = reply["reason"]
    if "final_review" not in reply and reply.get("round2_reason") and reply.get("round1_direct") != reply["direct"]:
        reason = reply["round2_reason"]
    reason = re.sub(r"np\.float(?:32|64)\(([-+.0-9Ee]+)\)", r"\1", reason)
    reason = re.sub(r"direct=no 只(?:描述|表示)[^。]*。", "", reason)
    result["reason"] = reason.replace("指定单段端点距离=None，远端=None；", "").strip()
    return result


def reconcile(task, terra, luna):
    """Require affirmative evidence on all three channels, independently per question."""
    replies = dict(terra=terra, luna=luna)
    for source, response in replies.items():
        if response is not None:
            validate_reply(task, response, source)
    flags = [f"missing_{name}" for name, row in replies.items() if row is None]
    flags.extend(task["cad"]["reasons"])
    suggestion = {}
    for question in QUESTIONS:
        votes = [row[question] if row else "unknown" for row in (terra, luna, task["cad"])]
        if "yes" in votes and "no" in votes:
            flags.append(f"{question}_conflict")
        if "no" in votes:
            flags.append(f"{question}_negative")
        value = votes[0] if len(set(votes)) == 1 else "unknown"
        if question == "direct" and (suggestion["port"], suggestion["touch"]) != ("yes", "yes"):
            value = "unknown"
        if value == "unknown":
            flags.append(f"{question}_unknown")
        suggestion[question] = value
    return dict(**task, origin="machine_proposal", human_confirmed=False, training_eligible=False,
                audit_eligible=False, electrical_union_eligible=False, responses=replies,
                suggestion=suggestion, flags=flags, direct_note=DIRECT_NOTE)


def priority(row):
    flags = row["flags"]
    if any(flag.endswith("_conflict") for flag in flags):
        return 0
    if any(flag.endswith("_negative") for flag in flags):
        return 1
    return 2 if flags else 3


def native_records(port):
    native = port.get("native_evidence")
    native = native if isinstance(native, dict) else {}
    pairs, links = native.get("pairs"), native.get("internal_links")
    if not isinstance(pairs, list) or not isinstance(links, list):
        group = "unavailable"
    else:
        group = "paired" if pairs else "internal_only" if links else "neither"
    return dict(group=group, pairs=pairs, internal_links=links, port_number=native.get("port_number"),
                port_number_recorded="port_number" in native)


def review_views(row, records):
    unanimous = records["group"] == "neither" and all(row["suggestion"][q] == "yes" for q in QUESTIONS)
    return dict(native_records=records, unanimous_without_records=unanimous,
                unassigned_number=unanimous and records["port_number_recorded"]
                and records["port_number"] in (None, ""))
