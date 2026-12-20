import pytest

from dwg_audit.domain.coverage_queue import route, explain
from dwg_audit.audit.physical_coverage import _proven_internal, _summary


def candidate(reason, **trace):
    return {"candidate_decision": {"reason": reason}, "wire_contacts": [{"wire_handle": "A"}],
            "lead_trace": trace}


@pytest.mark.parametrize("reason", [
    "conflicting_pairs", "open_references", "competing_wire_records", "conflicting_references",
    "undeclared_branch", "route_reference_mismatch", "human_uncertain", "human_conflict",
])
def test_conflict_precedes_gaps(reason):
    item = candidate(reason, comparison="agree")
    item["wire_contacts"] = []
    assert route(item, set()) == ("pending", reason)


def test_visible_issue_is_required_and_each_item_has_one_destination():
    item = candidate("audit_conflict", comparison="conflict")
    item["candidate_decision"]["issue_ids"] = ["hidden", "visible"]
    assert route(item, set()) == ("pending", "missing_alert")
    assert route(item, {"visible"}) == ("attached", "audit_conflict")
    item = candidate("missing_record", comparison="conflict", geometry={"terminals": [{"identity": "7QD4"}]},
                     cad={"terminals": [{"identity": "7QD3"}, {"identity": "7QD4"}]})
    assert route(item, set()) == ("pending", "destination_conflict")
    assert explain(item, "destination_conflict") == "图面走到 7QD4，记录为 7QD3、7QD4。"


def test_diagnosis_never_proves_contact():
    item = candidate("missing_peer_number", comparison="agree", geometry={"direct_pin": {"local_number": "1"}},
                     cad={"terminals": [{"port_id": "P"}]})
    assert route(item, set()) == ("diagnostic", "agree")
    del item["lead_trace"]["comparison"]
    assert route(item, set()) == ("diagnostic", "unnumbered")
    del item["lead_trace"]["geometry"]
    assert route(item, set()) == ("diagnostic", "record")
    del item["lead_trace"]["cad"]
    assert route(item, set()) == ("diagnostic", "no_record")
    item["wire_contacts"].append({"wire_handle": "B"})
    assert route(item, set()) == ("diagnostic", "no_lead")
    item["candidate_decision"]["reason"] = "future_reason"
    assert route(item, set()) == ("diagnostic", "unknown")


def test_only_proven_device_internal_links_are_out_of_scope():
    link = dict(relation="device_internal", link_id="L", device_label="1n", element_label="1N",
                port_id="P", endpoint_identity="1n1", overruled_by_pair=False)
    assert _proven_internal(link)
    assert not _proven_internal(dict(link, element_label="1-1n"))
    assert not _proven_internal(dict(link, overruled_by_pair=True))
    item = candidate("source_contact_unproven", cad={"terminals": [{"port_id": "P"}]})
    item["native_evidence"] = dict(internal_links=["L"])
    assert route(item, set())[0] == "diagnostic"
    item["native_evidence"]["internal_proof"] = link
    assert route(item, set()) == ("excluded", "device_internal")
    item["lead_trace"]["open_references"] = [{}]
    assert route(item, set())[0] == "pending"
    row = dict(in_audit_scope=True, contact_observed=True, coverage_status="audit_only",
               relations=[dict(kind="device_internal", id="L")])
    assert _summary([row], port=True)["eligible_observed"] == 1
    assert _summary([row], port=True, internal_ids={"L"})["eligible_observed"] == 0
    assert _summary([dict(row, coverage_status="project_relation")], port=True, internal_ids={"L"})["eligible_observed"] == 1
