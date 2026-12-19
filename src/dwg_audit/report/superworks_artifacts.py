"""Production semantic facts and physical-port consumption accounting."""
from __future__ import annotations

import json
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from dataclasses import asdict, fields

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from dwg_audit.audit.cross_page_native_targets import native_target_ports
from dwg_audit.audit.superworks_cross_page import build_cross_page_links, short_bridge_pairs, verified_short_bridges
from dwg_audit.audit.superworks_device_internal import build_device_internal_links, split_terminal_wires, wire_keys_from_lines, wire_members_of_links
from dwg_audit.domain.models import SwSymbolInstance, SwPort, SwStripRow, SwPartInstance, SwConnectLabel, SwConnectDot


def write_superworks_artifacts(artifacts, findings_dir, *, compact=False):
    data=artifacts.superworks
    if data is None:
        return
    resolution_records = {r["record_id"]: r for r in data.resolution_observations}
    # GAP-COORD: what lies at the two ends of an element-only gap (no terminal side); read by the gate in recognition_coordinator.
    end_geometry = _observation_end_geometry(artifacts, data)
    observation_columns = ["record_id", "object_key", "file_id", "sheet_id", "line_group_id", "state", "reason_codes", "source_handles", "left", "right", "coords", "connect_label_id", "end_geometry"]
    observation_rows = [{key: json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list, tuple)) else value
        for key, value in {**row, "end_geometry": end_geometry.get(row["record_id"])}.items()} for row in resolution_records.values()]
    pq.write_table(pa.Table.from_pandas(pd.DataFrame(observation_rows, columns=observation_columns),
        schema=pa.schema([(name, pa.string()) for name in observation_columns]), preserve_index=False),
        findings_dir / "sw_resolution_observations.parquet")
    specs=(("sw_symbols","symbols",SwSymbolInstance),("sw_ports","ports",SwPort),
           ("sw_strip_rows","strip_rows",SwStripRow),("sw_part_instances","part_instances",SwPartInstance),
           ("sw_connect_labels","connect_labels",SwConnectLabel),("sw_connect_dots","connect_dots",SwConnectDot))
    for filename,attr,cls in specs:
        rows=[]
        for item in getattr(data,attr):
            row=asdict(item)
            if attr == "symbols" and item.category in ("端子", "装置端子"):
                # Retain the physical marker and *original* slot evidence for
                # offline comparison. SwPort.pin may already carry a sibling's
                # shared display value. Leave all live audit objects untouched.
                raw = getattr(data, "native_symbol_refs", {}).get((item.file_id, item.sheet_id, item.insert_handle))
                keys = ("visible", "point_markers", "label_reference", "pin_references")
                if raw and all(k in raw for k in keys) and item.instance_path == "/" + item.insert_handle:
                    row["validation"]["terminal_evidence"] = {key: raw[key] for key in keys}
                    if raw.get("exclusive_label_handle"):
                        row["validation"]["terminal_evidence"]["exclusive_label_handle"] = raw["exclusive_label_handle"]
            row["project_id"]=artifacts.scan.manifest.project_id
            for key,value in row.items():
                if isinstance(value,(list,dict,tuple)):
                    row[key]=json.dumps(value,ensure_ascii=False)
            rows.append(row)
        columns=["project_id",*[f.name for f in fields(cls)]]
        float_fields={"start_x","start_y","end_x","end_y","insert_x","insert_y","x","y","tolerance"}
        schema=pa.schema([(name,pa.float64() if name in float_fields else pa.string()) for name in columns])
        pq.write_table(pa.Table.from_pandas(pd.DataFrame(rows,columns=columns),schema=schema,preserve_index=False),findings_dir/f"{filename}.parquet")
    ledger=[]
    for row in artifacts.superworks_supersession:
        if compact:
            keep = {"pair_id", "file_id", "sheet_id", "line_group_id", "left_value", "right_value", "status", "pair_kind"}
            row = {**row, "old_pair": {k: v for k, v in (row.get("old_pair") or {}).items() if k in keep} or None,
                "new_pairs": [{k: v for k, v in p.items() if k in keep} for p in row.get("new_pairs", [])]}
        ledger.append({k:json.dumps(v,ensure_ascii=False) if isinstance(v,(list,dict)) else v for k,v in row.items()})
    ledger_columns=["element_key","category","reason","old_pair","new_pairs"]
    pq.write_table(pa.Table.from_pandas(pd.DataFrame(ledger,columns=ledger_columns),schema=pa.schema([(name,pa.string()) for name in ledger_columns]),preserve_index=False),findings_dir/"superworks_supersession.parquet")

    # P2-BACKPLATE: audit-only candidates (backplate virtual-table pass pairs that disagree with a same-project SW pass pair).
    contradiction_rows=[{key:(json.dumps(value,ensure_ascii=False) if isinstance(value,(list,dict)) else
                              "" if value is None else value if isinstance(value,str) else str(value))
                         for key,value in item.items()} for item in (getattr(artifacts,"sw_backplate_contradictions",None) or [])]
    contradiction_columns=["candidate_id","action","contradiction_type","pair_id","file_id","sheet_id","sheet_no","filename",
        "left_value","right_value","v1_row","v1_device","v1_header_prefix","v1_header_text_id","v1_middle_text_id",
        "v1_right_text_id","v1_confidence","sw_pair_id","sw_identity","sw_row","sw_device","sw_same_sheet",
        "sw_partner_count","sw_partners"]
    pq.write_table(pa.Table.from_pandas(pd.DataFrame(contradiction_rows,columns=contradiction_columns),
        schema=pa.schema([(name,pa.string()) for name in contradiction_columns]),preserve_index=False),
        findings_dir/"sw_backplate_contradictions.parquet")

    # F1: same-identity wire groups are diagnostics only.  They never become
    # production pairs, so they are reported here instead of in the pair table.
    diagnostics=[item for item in data.conflict_observations if item.get("kind")=="self_connection"]
    diagnostic_columns=["kind","reason_code","detail","identity","file_id","sheet_id","line_group_id","line_group_origin",
        "left_symbol_id","right_symbol_id","left_port_ids","right_port_ids","left_port_number","right_port_number",
        "left_coord","right_coord","split_at_port","split_result","member_line_ids"]
    diagnostic_rows=[{key:(json.dumps(value,ensure_ascii=False) if isinstance(value,(list,dict,tuple))
                      else value if isinstance(value,str) else ("" if value is None else str(value)))
                      for key,value in item.items()} for item in diagnostics]
    pq.write_table(pa.Table.from_pandas(pd.DataFrame(diagnostic_rows,columns=diagnostic_columns),
        schema=pa.schema([(name,pa.string()) for name in diagnostic_columns]),preserve_index=False),
        findings_dir/"sw_diagnostics.parquet")

    consumption=defaultdict(list)
    bindings=defaultdict(list)
    coverage_observations=defaultdict(list)
    for observation in data.coverage_observations:
        coverage_observations[observation.get("port_id")].append(observation)
    two_endpoint_ports=set()
    observed_groups=defaultdict(lambda:{"left":False,"right":False,"ports":set()})
    for observation in data.coverage_observations:
        group=(observation.get("file_id"),observation.get("sheet_id"),observation.get("line_group_id"))
        item=observed_groups[group]
        if observation.get("identity_resolved"):
            item[observation.get("endpoint_side")]=True
            item["ports"].add(observation.get("port_id"))
    for item in observed_groups.values():
        if item["left"] and item["right"]:
            two_endpoint_ports.update(item["ports"])
    sw_consumption=defaultdict(list)
    for pair in artifacts.pairs:
        sw=pair.evidence.get("superworks") or {}
        is_sw=pair.evidence.get("source")=="superworks" or sw.get("source")=="superworks"
        for side in ("left","right"):
            endpoint=sw.get(side) or {}
            for port_id in endpoint.get("port_ids",[]):
                binding={"pair_id":pair.pair_id,"side":side,"status":pair.status,
                    "value_matches":bool(endpoint.get("value")) and str(getattr(pair,f"{side}_value") or "").casefold()==str(endpoint.get("value") or "").casefold(),
                    "source":"superworks" if is_sw else pair.evidence.get("source")}
                bindings[port_id].append(binding)
                if pair.status!="discard":
                    consumption[port_id].append(binding)
                    if is_sw:
                        sw_consumption[port_id].append(binding)
    pages={p.sheet_id:p for p in artifacts.scan.pages}
    rows=[]
    for port in data.ports:
        if port.category not in ("端子","装置端子"):
            continue
        page=pages.get(port.sheet_id)
        eligible=bool(port.wire_contacts and port.label.get("resolved"))
        used=consumption.get(port.record_id,[])
        used=[u for u in used if u["value_matches"]]
        sw_used=[u for u in sw_consumption.get(port.record_id,[]) if u["value_matches"]]
        observations=coverage_observations.get(port.record_id,[])
        reasons=list(port.reason_codes)
        if not used:
            if not port.wire_contacts:
                reasons.append("no_wire_contact")
            elif page and (page.audit_disposition in ("skip_stable","classify_only") or page.audit_role=="skip"):
                reasons.append("page_not_in_pair_audit")
            elif not port.endpoint_identity:
                reasons.append("unresolved_endpoint_identity")
            elif not (port.label if port.category=="端子" else port.pin).get("text_id"):
                reasons.append("endpoint_text_not_extracted")
            else:
                reasons.append("no_matching_production_pair")
        rows.append({"port_id":port.record_id,"sheet_id":port.sheet_id,"file_id":port.file_id,"category":port.category,
            "page_type":page.page_type if page else None,"endpoint_identity":port.endpoint_identity,
            "eligible":eligible,"consumed":bool(used),"pass":any(u["status"]=="pass" for u in used),
            "production_pairs":used,"sw_production_pair_consumed":bool(sw_used),
            "sw_production_pairs":sw_used,"main_two_end_eligible":port.record_id in two_endpoint_ports,
            "main_two_end_consumed":port.record_id in two_endpoint_ports and bool(sw_used),
            "wire_group_observations":observations,"reason_codes":sorted(set(reasons))})
    # X2 continuity: a target port that is the far end of a connection the terminal-strip page already
    # records. It is counted as a second, additive coverage figure; `consumed` (pairs only) is unchanged.
    cross_page=_cross_page_continuity(artifacts,data)
    for row in rows:
        link_ids=cross_page["covered"].get(row["port_id"],[])
        row["continuity_link_ids"]=link_ids
        row["consumed_with_continuity"]=bool(row["consumed"] or (row["eligible"] and link_ids))
    # DEV-INT: a device terminal wired to an internal pin of its own device (same label) is recorded as a
    # device-internal link. It is a third, additive coverage figure; `consumed` and continuity are unchanged.
    device_internal=_device_internal_links(artifacts,data)
    # DEV-INT-DISCARD: the terminal ports of the pairs the device-internal rule discarded.
    discarded_pairs=defaultdict(list)
    for pair in artifacts.pairs:
        evidence=pair.evidence or {}
        found=evidence.get("device_internal_discard") or {}
        if evidence.get("discard_reason")=="device_internal":
            for port_id in found.get("terminal_port_ids") or []:
                discarded_pairs[port_id].append(pair.pair_id)
    for row in rows:
        link_ids=device_internal["covered"].get(row["port_id"],[])
        row["device_internal_link_ids"]=link_ids
        row["device_internal_pair_ids"]=discarded_pairs.get(row["port_id"],[])
        # Device-internal ports leave the denominator of the *_excl_device_internal views and count as uncovered in
        # the others (their pairs are discarded, and they have no pair of their own). A port that a non-discard
        # pair names is an external connection by that pair: the pair overrules a wire-level device-internal link
        # (the wire-level rule cannot see unregistered pins on the same wire), and the link is kept for audit only.
        internal_fact=bool(link_ids or row["device_internal_pair_ids"])
        row["device_internal_overruled"]=bool(internal_fact and row["consumed"])
        row["excluded_device_internal"]=bool(internal_fact and not row["consumed"])
    eligible=[r for r in rows if r["eligible"]]
    by_page=[]
    for sid in sorted({r["sheet_id"] for r in rows}):
        items=[r for r in eligible if r["sheet_id"]==sid]
        by_page.append({"sheet_id":sid,"page_type":pages[sid].page_type,"eligible":len(items),
                        "consumed":sum(r["consumed"] for r in items),"pass":sum(r["pass"] for r in items)})
    # Comparison denominator distinguishes absent strip rows from actual disagreement.
    strip_lookup=defaultdict(list)
    for row in data.strip_rows:
        if row.endpoint_identity:
            for connection in row.connections:
                values={value.strip().strip("&").casefold()
                        for value in connection.get("normalized",connection.get("value","")).replace("，",",").split(",")
                        if value.strip().strip("&")}
                strip_lookup[row.endpoint_identity.casefold()].append({"row":row,"connection":connection,"values":values})
    port_category_by_id={port.record_id:port.category for port in data.ports}
    category_by_identity=defaultdict(set)
    for port in data.ports:
        if port.endpoint_identity:
            category_by_identity[port.endpoint_identity.casefold()].add(port.category)
    for label in data.connect_labels:
        if label.endpoint_identity:
            category_by_identity[label.endpoint_identity.casefold()].add("内部元件")
    comparisons=[]
    for pair in artifacts.pairs:
        sw=pair.evidence.get("superworks") or {}
        if pair.evidence.get("discard_reason")=="device_internal":
            continue
        if (pair.evidence.get("source")!="superworks" and sw.get("source")!="superworks") or pair.pair_kind not in ("ordinary_pair","bridge_mapping","wire_component_mapping"):
            continue
        for side,other in (("left","right"),("right","left")):
            endpoint=sw.get(side) or {}
            if endpoint.get("category")!="端子":
                continue
            terminal=getattr(pair,f"{side}_value")
            target=getattr(pair,f"{other}_value")
            owner_rows=strip_lookup.get((terminal or "").casefold(),[])
            target_categories={port_category_by_id.get(port_id) for port_id in (sw.get(other) or {}).get("port_ids",[])}
            target_categories.update(category_by_identity.get((target or "").casefold(),set()))
            if target_categories & {"内部元件","线圈","接插件"}:
                expected_side="right"
            elif target_categories & {"端子","装置端子"}:
                expected_side="left"
            else:
                expected_side=None
            slots=[item for item in owner_rows if item["connection"].get("side")==expected_side] if expected_side else []
            by_slot=defaultdict(list)
            for item in slots:
                connection=item["connection"]
                by_slot[(item["row"].record_id,connection.get("side"),connection.get("branch"))].append(item)
            if not owner_rows:
                comparisons.append({"pair_id":pair.pair_id,"sheet_id":pair.sheet_id,"terminal":terminal,"target":target,
                    "status":"missing_row","strip_side":expected_side,"strip_branch":None,"row_scope":None,"strip_destinations":[]})
                continue
            if not target or not expected_side or not by_slot:
                comparisons.append({"pair_id":pair.pair_id,"sheet_id":pair.sheet_id,"terminal":terminal,"target":target,
                    "status":"uncomparable","strip_side":expected_side,"strip_branch":None,"row_scope":None,
                    "strip_destinations":sorted({v for item in owner_rows for v in item["values"]})})
                continue
            parallel_slots=len(by_slot)>1
            for (row_id,slot_side,branch),items in sorted(by_slot.items()):
                values=set().union(*(item["values"] for item in items))
                match=(target or "").casefold() in values
                status="agree" if match else "uncomparable" if parallel_slots else "disagree"
                row=items[0]["row"]
                comparisons.append({"pair_id":pair.pair_id,"sheet_id":pair.sheet_id,"terminal":terminal,"target":target,
                    "status":status,"strip_side":slot_side,"strip_branch":branch,"row_scope":f"{row.file_id}:{row.row_handle}",
                    "strip_destinations":sorted(values),"target_categories":sorted(str(v) for v in target_categories if v)})
    coverage_columns=["port_id","sheet_id","file_id","category","page_type","endpoint_identity","eligible","consumed","pass",
        "production_pairs","sw_production_pair_consumed","sw_production_pairs","main_two_end_eligible","main_two_end_consumed",
        "wire_group_observations","reason_codes","continuity_link_ids","consumed_with_continuity",
        "device_internal_link_ids","device_internal_pair_ids","excluded_device_internal","device_internal_overruled"]
    pd.DataFrame(rows,columns=coverage_columns).assign(
        production_pairs=lambda f:f.production_pairs.map(lambda v:json.dumps(v,ensure_ascii=False)),
        sw_production_pairs=lambda f:f.sw_production_pairs.map(lambda v:json.dumps(v,ensure_ascii=False)),
        wire_group_observations=lambda f:f.wire_group_observations.map(lambda v:json.dumps(v,ensure_ascii=False)),
        reason_codes=lambda f:f.reason_codes.map(lambda v:json.dumps(v,ensure_ascii=False)),
        continuity_link_ids=lambda f:f.continuity_link_ids.map(lambda v:json.dumps(v,ensure_ascii=False)),
        device_internal_link_ids=lambda f:f.device_internal_link_ids.map(lambda v:json.dumps(v,ensure_ascii=False)),
        device_internal_pair_ids=lambda f:f.device_internal_pair_ids.map(lambda v:json.dumps(v,ensure_ascii=False))).to_parquet(findings_dir/"sw_port_coverage.parquet",index=False)
    _write_cross_page_tables(findings_dir,cross_page)
    # A wire-level link whose port a non-discard pair names is overruled by that pair (kept for audit only).
    consumed_ports={r["port_id"] for r in rows if r["consumed"]}
    for link in device_internal["links"]:
        link["overruled_by_pair"]=link["port_id"] in consumed_ports
    _write_device_internal_links(findings_dir,device_internal)
    _write_unregistered_symb2(findings_dir,data)
    _write_topology_unknown(findings_dir,data)
    main_eligible=[r for r in rows if r["main_two_end_eligible"]]
    summary={"schema_version":2,"project_id":artifacts.scan.manifest.project_id,
        "counts":{attr:len(getattr(data,attr)) for _,attr,_ in specs},
        "port_coverage":{"eligible":len(eligible),"consumed":sum(r["consumed"] for r in eligible),"pass":sum(r["pass"] for r in eligible),
                         "bound_in_evidence":sum(bool(bindings[r["port_id"]]) for r in eligible),
                         "binding_status_counts":dict(Counter(b["status"] for r in eligible for b in bindings[r["port_id"]])),
                         "ratio":sum(r["consumed"] for r in eligible)/len(eligible) if eligible else None,"by_page":by_page,
                         "unconsumed":[r for r in eligible if not r["consumed"]],
                         "main_two_end":{"eligible":len(main_eligible),"consumed_by_superworks":sum(r["main_two_end_consumed"] for r in main_eligible),
                             "ratio":sum(r["main_two_end_consumed"] for r in main_eligible)/len(main_eligible) if main_eligible else None,
                             "by_page_type":_coverage_by_page(main_eligible,pages)}},
        "port_coverage_with_continuity":_continuity_coverage(eligible),
        "coverage_views":_coverage_views(eligible),
        "device_internal":{"stats":device_internal["stats"],"link_count":len(device_internal["links"]),
            "excluded_device_internal_ports":sum(r["excluded_device_internal"] for r in eligible),
            "overruled_by_external_pair_ports":sum(r["device_internal_overruled"] for r in eligible),
            "pair_discards":dict(getattr(data,"device_internal_discard_stats",None) or {}),
            "link_count_by_source":dict(Counter(l["source"] for l in device_internal["links"])),
            "unregistered_symb2":{"blocks":len(data.unregistered_symb2),
                "label_resolved":sum(bool(b["label_resolved"]) for b in data.unregistered_symb2),
                "termpoints":sum(len(b["termpoints"]) for b in data.unregistered_symb2)},
            "pcl_corroborated":sum(bool(l["pcl_corroborated"]) for l in device_internal["links"]),
            "terminal_splits":len(device_internal["terminal_splits"]),
            "note":"device-internal ports are excluded from the *_excl_device_internal views; their pairs are discarded (discard_reason device_internal) and they raise no issue"},
        "topology":{"stats":dict(getattr(data,"topology_stats",None) or {}),
            "unknown_count":len(getattr(data,"topology_unknown",None) or []),
            "unknown_by_reason":dict(Counter(r["reason_code"] for r in (getattr(data,"topology_unknown",None) or []))),
            "note":"WIRE-BREAK: symbol bodies cut line groups; unknown rows keep their legacy decision and are listed for review"},
        "cross_page":{"stats":cross_page["stats"],"link_count":len(cross_page["links"]),
            "candidate_counts":dict(Counter(c["candidate"] for c in cross_page["candidates"])),
            "unresolved_count":len(cross_page["unresolved"]),
            "native_links_by_resolution":dict(Counter(
                r["native_resolution"] for r in cross_page["links"] if "native_resolution" in r)),
            "note":"verified reference disagreements feed the ordinary audit; continuity links create no pairs"},
        "strip_agreement":{"counts":dict(Counter(r["status"] for r in comparisons)),"by_side_branch":_agreement_by_slot(comparisons),"comparisons":comparisons},
        "dictionary":data.dictionary,"timing":{"extraction_seconds":data.extraction_seconds,"recognition_seconds":data.recognition_seconds},
        "pin_resolution_counts":data.pin_resolution_counts,
        "self_connection_diagnostics":{
            "total":len(diagnostics),
            "by_reason_code":dict(Counter(item.get("reason_code") for item in diagnostics)),
            "by_detail":dict(Counter(item.get("detail") for item in diagnostics)),
            "split_at_port":sum(1 for item in diagnostics if item.get("split_at_port")),
            "note":"same-identity wire groups are diagnostics only and produce no production pair"},
        "supersession_categories":dict(Counter(r["category"] for r in artifacts.superworks_supersession))}
    summary["resolution_states"] = dict(Counter(r["state"] for r in resolution_records.values()))
    if compact:
        summary["port_coverage"]["unconsumed_count"] = len(summary["port_coverage"].pop("unconsumed"))
        summary["port_coverage"]["details_artifact"] = "sw_port_coverage.parquet"
        agreement_rows = [{k: json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else v for k, v in r.items()} for r in comparisons]
        pd.DataFrame(agreement_rows, columns=["pair_id", "sheet_id", "terminal", "target", "status", "strip_side", "strip_branch", "row_scope", "strip_destinations", "target_categories"]).to_parquet(findings_dir / "sw_strip_agreement.parquet", index=False)
        summary["strip_agreement"].pop("comparisons")
        summary["strip_agreement"]["details_artifact"] = "sw_strip_agreement.parquet"
    (findings_dir/"superworks_summary.json").write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding="utf-8")
    return cross_page, device_internal


def _coverage_by_page(rows,pages):
    output={}
    for row in rows:
        page=pages.get(row["sheet_id"])
        key=f"{page.page_type if page else 'unknown'}"
        item=output.setdefault(key,{"eligible":0,"consumed":0})
        item["eligible"]+=1
        item["consumed"]+=int(row["main_two_end_consumed"])
    for item in output.values():
        item["ratio"]=item["consumed"]/item["eligible"] if item["eligible"] else None
    return output


def _agreement_by_slot(comparisons):
    grouped=defaultdict(Counter)
    for item in comparisons:
        key=(item.get("strip_side") or "unknown",item.get("strip_branch") or "unknown")
        grouped[key][item["status"]]+=1
    return {f"{side}:{branch}":dict(counts) for (side,branch),counts in sorted(grouped.items())}


def _cross_page_continuity(artifacts,data):
    """Continuity links of the terminal-strip cross-page references (see audit/superworks_cross_page.py)."""
    pages=getattr(getattr(artifacts,"scan",None),"pages",[]) or []
    strips=[{"record_id":r.record_id,"sheet_id":r.sheet_id,"file_id":r.file_id,"endpoint_identity":r.endpoint_identity,
        "connections":r.connections,"cross_page_refs":r.cross_page_refs,"row_handle":r.row_handle,
        "verified_strip":(r.validation or {}).get("reciprocal_ok") is True
        and (r.validation or {}).get("handle_resolved") is True
        and not (r.validation or {}).get("header_mismatch")} for r in getattr(data,"strip_rows",[]) or []]
    ports=[{"record_id":p.record_id,"file_id":p.file_id,"sheet_id":p.sheet_id,"insert_handle":p.insert_handle,
        "port_number":p.port_number,"endpoint_identity":p.endpoint_identity,"category":p.category,
        "has_wire_contact":bool(p.wire_contacts)} for p in getattr(data,"ports",[]) or []]
    pairs=[]
    for pair in artifacts.pairs:
        evidence=getattr(pair,"evidence",None) or {}
        sw=evidence.get("superworks") or {}
        mapping=evidence.get("table_mapping") or {}
        pairs.append({"pair_id":pair.pair_id,"status":getattr(pair,"status",None),"sheet_id":getattr(pair,"sheet_id",None),
            "verified_strip_pair": pair.status == "pass" and evidence.get("source") == "superworks"
            and mapping.get("endpoint_column_authority") == "superworks_reciprocal_row_reference"
            and not evidence.get("sw_conflicts"),
            "strip_row_id":sw.get("row_id"),
            "left_value":getattr(pair,"left_value",None),"right_value":getattr(pair,"right_value",None),
            "left_text_id":getattr(pair,"left_text_id",None),"right_text_id":getattr(pair,"right_text_id",None),
            "left_port_ids":list((sw.get("left") or {}).get("port_ids") or []),"right_port_ids":list((sw.get("right") or {}).get("port_ids") or [])})
    page_rows=[{"file_id":p.file_id,"sheet_no":p.sheet_no} for p in pages]
    # XPAGE-2: rows joined by a short bridge drawn on their strip page are electrically equivalent.
    bridge_rows=[{"record_id":r.record_id,"file_id":r.file_id,"group":(r.header or {}).get("handle"),
        "x":(r.row or {}).get("x"),"y":(r.row or {}).get("y")} for r in getattr(data,"strip_rows",[]) or []]
    bridge_lines=[{"file_id":l.file_id,"x0":l.start_x,"y0":l.start_y,"x1":l.end_x,"y1":l.end_y}
        for l in getattr(artifacts,"lines",[]) or []]
    bridges=short_bridge_pairs(bridge_rows,bridge_lines)
    anchored_rows = [
        {**row, "x": (strip.row or {}).get("anchor_x")}
        for row, strip in zip(bridge_rows, getattr(data, "strip_rows", ()))
    ]
    lines, circles = [], []
    for primitive in getattr(artifacts, "primitive_segments", ()) or ():
        if primitive.primitive_kind not in ("LINE", "CIRCLE") or primitive.definition_name or not primitive.visible:
            continue
        geometry = json.loads(primitive.world_geometry_json)
        anchor = {"file_id": primitive.file_id, "handle": primitive.entity_handle}
        if primitive.primitive_kind == "LINE" and "start" in geometry and "end" in geometry:
            lines.append({**anchor, "x0": geometry["start"][0], "y0": geometry["start"][1],
                          "x1": geometry["end"][0], "y1": geometry["end"][1]})
        if primitive.primitive_kind == "CIRCLE" and "center" in geometry and "radius" in geometry:
            circles.append({**anchor, "x": geometry["center"][0], "y": geometry["center"][1],
                            "radius": geometry["radius"]})
    blocks=[{"file_id":b.file_id,"insert_handle":b.handle} for b in getattr(artifacts,"blocks",[]) or []]
    return build_cross_page_links(
        strips, ports, pairs, page_rows, bridges,
        inserts=[*blocks, *getattr(data, "cross_page_native_inserts", ())],
        native_ports=native_target_ports(data, getattr(artifacts, "lines", ()) or ()),
        verified_bridges=verified_short_bridges(anchored_rows, lines, circles),
    )


def _write_cross_page_tables(findings_dir,cross_page):
    for name,records in (("sw_cross_page_links",cross_page["links"]),("sw_cross_page_candidates",cross_page["candidates"]),
                         ("sw_cross_page_unresolved",cross_page["unresolved"])):
        rows=[{key:(json.dumps(value,ensure_ascii=False) if isinstance(value,(list,dict)) else value) for key,value in record.items()} for record in records]
        frame=pd.DataFrame(rows) if rows else pd.DataFrame(columns=["link_id"])
        frame.to_parquet(findings_dir/f"{name}.parquet",index=False)


def _device_internal_links(artifacts,data):
    """Device-internal links of the device terminals (see audit/superworks_device_internal.py)."""
    ports=[{"record_id":p.record_id,"file_id":p.file_id,"sheet_id":p.sheet_id,"insert_handle":p.insert_handle,
        "port_number":p.port_number,"category":p.category,"endpoint_identity":p.endpoint_identity,
        "label":p.label,"wire_contacts":p.wire_contacts,"start_x":p.start_x,"start_y":p.start_y,
        "end_x":p.end_x,"end_y":p.end_y} for p in getattr(data,"ports",[]) or []]
    routes=[dict(r) for r in getattr(data,"wire_route_rows",[]) or []]
    lines=[{"file_id":l.file_id,"line_id":l.line_id,"handle":l.handle,"source_block_name":l.source_block_name,
        "sx":l.start_x,"sy":l.start_y,"ex":l.end_x,"ey":l.end_y} for l in getattr(artifacts,"lines",[]) or []]
    groups=[{"file_id":g.file_id,"member_line_ids":list(g.member_line_ids or [])}
        for g in getattr(artifacts,"line_groups",[]) or []]
    dots=[{"file_id":d.file_id,"x":d.x,"y":d.y} for d in getattr(data,"connect_dots",[]) or []]
    # DEV-INT-PATH: an internal element's identity is its port's, or else the text its non-discard pair names
    # for that port (a terminal-form identity such as 1-21n332 sits in the pair text, not on the SW port).
    element_identities={}
    for pair in getattr(artifacts,"pairs",[]) or []:
        if pair.status=="discard":
            continue
        sw=(pair.evidence or {}).get("superworks") or {}
        for side in ("left","right"):
            end=sw.get(side) or {}
            if end.get("category") not in ("内部元件","线圈"):
                continue
            value=end.get("value") or getattr(pair,f"{side}_value")
            for port_id in end.get("port_ids") or []:
                if value:
                    element_identities.setdefault(port_id,value)
    # GAP2-S: the wire mapping is cut at terminal bodies inside DEV-INT (line groups and pairs are unchanged).
    # G1P: unregistered SYMB2 blocks (TERMPOINT ends) and the end points of every model-space wire.
    result=build_device_internal_links(ports,routes,
        unregistered=list(getattr(data,"unregistered_symb2",[]) or []),
        wire_endpoints=dict(getattr(data,"wire_endpoints",{}) or {}),
        terminal_split={"lines":lines,"line_groups":groups,"connect_dots":dots},
        element_identities=element_identities)
    # GAP-COORD: every handle of the wire each link lies on, so the recognition gate can tell whether an observed
    # segment is on that wire. Read-only over the same mapping the link rule used.
    mapping=split_terminal_wires(ports,lines,groups,dots)["mapping"]
    members=wire_members_of_links(result["links"],mapping)
    for link in result["links"]:
        link["wire_handles"]=members[link["link_id"]]
    return result


_GAP_NON_TERMINAL_CATEGORIES=frozenset({"内部元件","线圈","接地","接插件","",None})
_GAP_UNREG_PIN_DISTANCE=1.5
_GAP_RAIL_MIN_LENGTH=50.0
_GAP_RAIL_CONTACT=0.6
_GAP_RAIL_PIECE_GAP=12.0


def _sheet_line_index(artifacts):
    """{(file_id, sheet_id, vertical): sorted [(coord, low, high, handle)]} for axis-parallel model-space lines."""
    index=defaultdict(list)
    for line in getattr(artifacts,"lines",[]) or []:
        if getattr(line,"source_block_name",None):
            continue
        sheet_id=getattr(line,"sheet_id",None)
        coords=[getattr(line,name,None) for name in ("start_x","start_y","end_x","end_y")]
        if sheet_id is None or any(c is None for c in coords):
            continue
        start_x,start_y,end_x,end_y=coords
        handle=str(getattr(line,"handle",None) or "")
        if abs(start_x-end_x)<=1e-6:
            low,high=sorted((start_y,end_y))
            index[(line.file_id,sheet_id,True)].append((start_x,low,high,handle))
        elif abs(start_y-end_y)<=1e-6:
            low,high=sorted((start_x,end_x))
            index[(line.file_id,sheet_id,False)].append((start_y,low,high,handle))
    return {key:sorted(items) for key,items in index.items()}


def _reaches_long_line(index,file_id,sheet_id,vertical,coord,along,own_handles):
    """True when a chain of model-space lines of at least 50 units on this coordinate reaches the point at `along`.

    Pieces are chained when they touch or are split by a gap of at most _GAP_RAIL_PIECE_GAP: a terminal or a junction
    dot splits a rail into pieces, so splitting never hides a rail; a chain within one gap of the end counts too (a break). The wire under test (its own source handles) is not
    evidence for a rail and is left out; every other line on the coordinate counts, including one that overlaps it.
    """
    items=index.get((file_id,sheet_id,vertical),[])
    if not items:
        return False
    coords=[item[0] for item in items]
    lo_index=bisect_left(coords,coord-_GAP_RAIL_CONTACT)
    hi_index=bisect_right(coords,coord+_GAP_RAIL_CONTACT)
    pieces=sorted((low,high) for _,low,high,handle in items[lo_index:hi_index] if handle not in own_handles)
    chains=[]
    for low,high in pieces:
        if chains and low-chains[-1][1]<=_GAP_RAIL_PIECE_GAP:
            chains[-1][1]=max(chains[-1][1],high)
        else:
            chains.append([low,high])
    for low,high in chains:
        # A long chain up to one merge gap beyond the end is the other side of a break in the same wire, so it counts.
        if high-low>=_GAP_RAIL_MIN_LENGTH and low-_GAP_RAIL_PIECE_GAP<=along<=high+_GAP_RAIL_PIECE_GAP:
            return True
    return False


def _handle_set(value):
    if isinstance(value,str):
        try:
            value=json.loads(value)
        except ValueError:
            value=[value]
    return {str(item) for item in (value or []) if item not in (None,"")}


def _observation_end_geometry(artifacts,data):
    """GAP-COORD: {record_id: [{unreg_pin, rail_t}, {...}]} for element-only gap observations (audit input of the gate).

    Only observations whose sides are all non-terminal get a value; the others map to None (never element-only).
    unreg_pin: a SYMB2 TERMPOINT of an unregistered block lies within 1.5 of the end (a terminal block in disguise).
    rail_t: a chain of model-space lines of at least 50 units (vertical or horizontal, pieces split by a gap of at most
    12 units merged, which covers the dashes of a dashed rail) reaches the end: a terminal-strip rail or a common line. The wire under test is excluded by its
    source handles only, so a rail that merely overlaps it still counts.
    """
    from dwg_audit.audit.superworks_device_internal import _dist
    termpoints=defaultdict(list)
    for block in getattr(data,"unregistered_symb2",[]) or []:
        for termpoint in block.get("termpoints") or []:
            for key in ("a","b"):
                if termpoint.get(key):
                    termpoints[(block.get("file_id"),block.get("sheet_id"))].append(tuple(termpoint[key]))
    lines=_sheet_line_index(artifacts)
    result={}
    for row in getattr(data,"resolution_observations",[]) or []:
        if row.get("state") not in {"INCOMPLETE","AMBIGUOUS"}:
            continue
        sides=[row.get("left") or {},row.get("right") or {}]
        if any(side.get("category") not in _GAP_NON_TERMINAL_CATEGORIES for side in sides):
            continue
        coords=row.get("coords") or []
        if len(coords)!=4:
            continue
        key=(row.get("file_id"),row.get("sheet_id"))
        x1,y1,x2,y2=(float(v) for v in coords)
        ends=[]
        own=_handle_set(row.get("source_handles"))
        for point in ((x1,y1),(x2,y2)):
            unreg=any(_dist(point,pin)<=_GAP_UNREG_PIN_DISTANCE for pin in termpoints.get(key,()))
            rail=(_reaches_long_line(lines,key[0],key[1],True,point[0],point[1],own)
                or _reaches_long_line(lines,key[0],key[1],False,point[1],point[0],own))
            ends.append({"unreg_pin":unreg,"rail_t":rail})
        result[row["record_id"]]=ends
    return result


def _write_topology_unknown(findings_dir,data):
    """WIRE-BREAK: gaps whose shape the symbol-body rule does not classify (kept merged), for review."""
    rows=[{"sheet_id":r["sheet_id"],"file_id":r["file_id"],"reason_code":r["reason_code"],"action":r["action"],
           "orientation":r["orientation"],"gap_start":r["gap_start"],"gap_end":r["gap_end"],"gap_width":r["gap_width"],
           "cross":r["cross"],"wire_handles":json.dumps(r["wire_handles"],ensure_ascii=False),
           "line_ids":json.dumps(r["line_ids"],ensure_ascii=False),
           "left_marks":json.dumps(r["left_marks"],ensure_ascii=False),"right_marks":json.dumps(r["right_marks"],ensure_ascii=False)}
          for r in (getattr(data,"topology_unknown",None) or [])]
    columns=["sheet_id","file_id","reason_code","action","orientation","gap_start","gap_end","gap_width","cross",
             "wire_handles","line_ids","left_marks","right_marks"]
    pd.DataFrame(rows,columns=columns).to_parquet(findings_dir/"sw_topology_unknown.parquet",index=False)


def _write_unregistered_symb2(findings_dir,data):
    """G1P: unregistered SYMB2 blocks (label, no LD_SYMB2_SPECIAL) and their TERMPOINT ends, for audit only."""
    rows=[{"record_id":b["record_id"],"sheet_id":b["sheet_id"],"file_id":b["file_id"],"insert_handle":b["insert_handle"],
           "instance_path":b["instance_path"],"block_name":b["block_name"],"label_handle":b["label_handle"],
           "label_value":b["label_value"],"label_resolved":b["label_resolved"],"label_reciprocal":b["label_reciprocal"],
           "termpoints":json.dumps([{"number":t["number"],"a":list(t["a"]),"b":list(t["b"])} for t in b["termpoints"]],ensure_ascii=False)}
          for b in data.unregistered_symb2]
    columns=["record_id","sheet_id","file_id","insert_handle","instance_path","block_name","label_handle","label_value",
             "label_resolved","label_reciprocal","termpoints"]
    pd.DataFrame(rows,columns=columns).to_parquet(findings_dir/"sw_unregistered_symb2.parquet",index=False)


def _write_device_internal_links(findings_dir,device_internal):
    rows=[{key:(json.dumps(value,ensure_ascii=False) if isinstance(value,(list,dict)) else value) for key,value in link.items()}
        for link in device_internal["links"]]
    frame=pd.DataFrame(rows) if rows else pd.DataFrame(columns=["link_id"])
    frame.to_parquet(findings_dir/"sw_device_internal_links.parquet",index=False)
    # GAP2-S: one row per device-terminal body cut (audit only; the cut changes no line group and no pair).
    split_rows=[{key:(json.dumps(value,ensure_ascii=False) if isinstance(value,(list,dict)) else value) for key,value in item.items()}
        for item in device_internal["terminal_splits"]]
    split_frame=pd.DataFrame(split_rows) if split_rows else pd.DataFrame(columns=["file_id"])
    split_frame.to_parquet(findings_dir/"sw_terminal_splits.parquet",index=False)
    # G1P: one row per single-end device wire decided against the unregistered SYMB2 blocks (audit only).
    decisions=[{key:(json.dumps(value,ensure_ascii=False) if isinstance(value,(list,dict,tuple)) else value)
                for key,value in item.items()} for item in device_internal["unregistered_decisions"]]
    decision_frame=pd.DataFrame(decisions) if decisions else pd.DataFrame(columns=["port_id"])
    decision_frame.to_parquet(findings_dir/"sw_unregistered_pin_decisions.parquet",index=False)


def _coverage_views(eligible):
    """Four coverage views, each consumed / denominator.

    strict and with_continuity keep the eligible denominator. The two *_excl_device_internal views drop the
    device-internal ports from the denominator (eligible minus excluded_device_internal) and count only the
    remaining ports as covered. A device-internal port is never counted as covered in any view.
    """
    free=[r for r in eligible if not r["excluded_device_internal"]]
    def view(rows,key):
        count=sum(bool(r[key]) for r in rows)
        return {"eligible":len(rows),"consumed":count,"ratio":count/len(rows) if rows else None}
    return {"eligible":len(eligible),"excluded_device_internal":len(eligible)-len(free),
        "strict":view(eligible,"consumed"),"with_continuity":view(eligible,"consumed_with_continuity"),
        "strict_excl_device_internal":view(free,"consumed"),
        "with_continuity_excl_device_internal":view(free,"consumed_with_continuity")}


def _continuity_coverage(eligible):
    """Coverage of eligible terminal ports with pairs and continuity links (the additive figure)."""
    consumed=sum(r["consumed_with_continuity"] for r in eligible)
    return {"eligible":len(eligible),"consumed":consumed,"pairs_only_consumed":sum(r["consumed"] for r in eligible),
        "added_by_continuity":consumed-sum(r["consumed"] for r in eligible),
        "ratio":consumed/len(eligible) if eligible else None}
