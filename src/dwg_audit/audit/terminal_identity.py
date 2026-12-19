"""Physical sightings and engineering addresses have different scopes.

A model/row alias and a page-local column ordinal are useful display names,
but never prove that two drawings describe the same physical terminal.
"""
from __future__ import annotations

import re


IDENTITY_VERSION = 1


def virtual_owner(handle) -> str | None:
    owner, separator, _ = str(handle or "").rpartition(":VIRTUAL:")
    return owner if owner and separator else None


def parse_device_port(value) -> dict | None:
    """Preserve the module portion of an n-device address, including letters."""
    value = re.sub(r"[\s@\u3000]+", "", str(value or ""))
    match = re.fullmatch(r"(\d+(?:-\d+)*n)([A-Z]*)(\d{3,})", value, re.I)
    if match:
        digits = match[3]
        slot = match[2].upper() + str(int(digits[:-2]))
        row = int(digits[-2:])
    else:
        match = re.fullmatch(r"(\d+(?:-\d+)*n)([A-Z])(\d{2})", value, re.I)
        if not match:
            return None
        slot, row = match[2].upper(), int(match[3])
    if not 1 <= row <= 64:
        return None
    device = match[1].lower()
    return {"device": device, "plugin": slot, "row": row,
            "canonical": f"{device}{slot}{row:02d}"}


def is_backplate_pair(pair) -> bool:
    return ((pair.evidence or {}).get("table_mapping") or {}).get("mapping_mode") == "backplate_virtual_table"


def backplate_identity(pair) -> dict | None:
    """Derive authority from retained witnesses, including for reloaded artifacts."""
    if not is_backplate_pair(pair):
        return None
    mapping = pair.evidence["table_mapping"]
    row, device, slot = mapping.get("row_number"), mapping.get("composite_device_instance"), mapping.get("plugin_slot")
    row_ok = type(row) is int and 1 <= row <= 64
    header_owner = virtual_owner(mapping.get("header_handle"))
    row_owner = virtual_owner(mapping.get("middle_handle"))
    slot_owner = virtual_owner(mapping.get("plugin_slot_handle"))
    owner_ok = bool(header_owner and row_owner == header_owner)
    # This key names an observation, not an engineering object across files.
    local_key = [pair.file_id, pair.sheet_id, row_owner,
                 mapping.get("middle_handle") or mapping.get("middle_text_id")]
    missing = []
    if not owner_ok:
        missing.append("physical_instance")
    if not device:
        missing.append("device_instance")
    if not row_ok:
        missing.append("pin_number")
    slot_authority = mapping.get("plugin_slot_authority")
    slot_number_ok = (type(slot) is int and 1 <= slot <= 99
                      and slot_authority in {"same_row_model_and_slot", "same_row_bay_and_slot"})
    slot_letter_ok = (isinstance(slot, str) and re.fullmatch(r"[A-Z]", slot)
                      and slot_authority == "same_row_bay_and_letter_slot"
                      and virtual_owner(mapping.get("panel_handle")) == header_owner)
    slot_ok = ((slot_number_ok or slot_letter_ok)
               and mapping.get("plugin_slot_text_id")
               and slot_owner == header_owner and owner_ok)
    if not slot_ok:
        missing.append("plugin_instance")
    local_verified = bool(owner_ok and row_ok and mapping.get("header_text_id")
                          and mapping.get("middle_text_id") == pair.left_text_id and pair.left_text_id
                          and mapping.get("right_text_id") == pair.right_text_id and pair.right_text_id
                          and mapping.get("right_value") == pair.right_value
                          and mapping.get("logical_endpoint") == pair.left_value
                          and mapping.get("row_number_sequence_valid") in (True, 1))
    if not local_verified:
        missing.append("local_relation")
    canonical = f"{device}{slot}{row:02d}" if not missing else None
    authority = "explicit_plugin_slot" if canonical else None
    binding = mapping.get("native_identity_binding") or {}
    if (missing == ["plugin_instance"] and binding.get("physical_key") == local_key
            and binding.get("native_pair_ids") and binding.get("native_port_id")
            and binding.get("native_pin_text_id") == mapping.get("middle_text_id")
            and binding.get("independent_pin_verification") is True):
        parsed = parse_device_port(binding.get("canonical"))
        if parsed and parsed["device"].casefold() == str(device).casefold() and parsed["row"] == row:
            canonical, authority, missing = parsed["canonical"], "native_physical_pin", []
    return {"version": IDENTITY_VERSION, "state": "RESOLVED" if canonical else "INCOMPLETE",
            "scope": "project" if canonical else "local", "canonical": canonical,
            "authority": authority, "physical_key": local_key,
            "local_relation_verified": local_verified, "missing_fields": missing,
            "display_alias": mapping.get("display_logical_endpoint") or pair.left_value}


def global_identity_eligible(pair) -> bool:
    source = (pair.evidence or {}).get("source")
    if source == "drawn_connector_path":
        from dwg_audit.audit.drawn_connector_identity import drawn_connector_endpoint
        return all(drawn_connector_endpoint(pair, side) for side in ("left", "right"))
    if source == "drawn_switch_contact_path":
        return False
    if (pair.evidence or {}).get("global_identity_eligible") is False:
        return False
    identity = backplate_identity(pair)
    if identity is not None:
        return (identity["state"] == "RESOLVED"
                and not (pair.evidence or {}).get("terminal_identity_conflicts"))
    return (not (pair.evidence or {}).get("terminal_identity_conflicts")
            and native_pin_is_verified(pair))


def native_pin_is_verified(pair) -> bool:
    evidence = pair.evidence or {}
    if evidence.get("component_submode") != "superworks_connect_line_port":
        return True
    if evidence.get("sw_conflicts") or evidence.get("terminal_identity_conflicts"):
        return False
    if evidence.get("independent_pin_verification") is True and evidence.get("native_resolution_state") not in {
            "INCOMPLETE", "AMBIGUOUS", "CONFIRMED_CONFLICT", "ENGINE_FAILURE", "EXCLUDED"}:
        return True
    binding = evidence.get("physical_identity_binding") or {}
    key = binding.get("physical_key") or []
    sw = evidence.get("superworks") or {}
    return bool(binding.get("source") == "numbered_backplate_row"
                and binding.get("table_pair_id") and len(key) == 4
                and key[:2] == [pair.file_id, pair.sheet_id]
                and key[2] == sw.get("symbol_handle")
                and parse_device_port(binding.get("canonical")) == parse_device_port(pair.left_value)
                and parse_device_port(pair.left_value) is not None
                and all(binding.get(name) for name in ("header_text_id", "slot_text_id", "pin_text_id"))
                and (not binding.get("destination_group")
                     or (binding.get("destination_raw") == evidence.get("external_endpoint_raw")
                         and pair.right_value in binding["destination_group"]))
                and binding.get("destination_text_id") == pair.right_text_id)


def audit_endpoint_value(pair, side):
    """A display alias is never the project comparison key of a backplate pin."""
    if (pair.evidence or {}).get("source") == "drawn_connector_path":
        from dwg_audit.audit.drawn_connector_identity import drawn_connector_endpoint
        return drawn_connector_endpoint(pair, side)
    if (pair.evidence or {}).get("source") == "drawn_switch_contact_path":
        return None
    identity = backplate_identity(pair) if side == "left" else None
    value = identity["canonical"] if identity else getattr(pair, f"{side}_value")
    parsed = parse_device_port(value)
    return parsed["canonical"] if parsed else value


def identity_problem(pair) -> dict | None:
    if pair.status == "discard":
        return None
    evidence = pair.evidence or {}
    if evidence.get("source") == "drawn_switch_contact_path":
        contact = (evidence.get("wire_path") or {}).get("end_contact") or {}
        frame = (evidence.get("device_frame") or {}).get("handle")
        if (frame and evidence.get("sheet_frame_owner_handle") and pair.right_value is None
                and evidence.get("switch_pin_number_state") == "INCOMPLETE"
                and evidence.get("local_relation_state") == "RESOLVED"
                and contact.get("contact_state") == "open" and contact.get("pin_number") is None
                and contact.get("designator_handle") and contact.get("lead_handle") and contact.get("blade_handle")
                and contact.get("physical_key") == [pair.file_id, pair.sheet_id, contact.get("designator_handle"),
                                                    contact.get("lead_handle")]
                and contact.get("role") in {"fixed_contact", "moving_contact"}):
            return {"state": "INCOMPLETE", "missing_fields": ["switch_pin_number"],
                    "physical_key": contact["physical_key"], "local_relation_verified": True,
                    "device_frame_handle": frame, "switch_contact": contact}
        return None
    identity = backplate_identity(pair)
    if evidence.get("terminal_identity_conflicts"):
        return {**(identity or {}), "state": "AMBIGUOUS", "missing_fields": [],
                "conflicts": evidence["terminal_identity_conflicts"]}
    if identity and identity["state"] != "RESOLVED":
        return identity
    if not native_pin_is_verified(pair):
        sw = evidence.get("superworks") or {}
        return {"state": "INCOMPLETE", "missing_fields": ["physical_pin_verification"],
                "physical_key": [pair.file_id, pair.sheet_id, sw.get("instance_path"), sw.get("port_number")]}
    return None


def same_verified_pin(first, second) -> bool:
    """Sharing an external label is not a witness that two pins are identical."""
    if (first.file_id, first.sheet_id) != (second.file_id, second.sheet_id):
        return False
    if not global_identity_eligible(first) or not global_identity_eligible(second):
        return False
    first_identity, second_identity = backplate_identity(first), backplate_identity(second)
    first_value = first_identity["canonical"] if first_identity else first.left_value
    second_value = second_identity["canonical"] if second_identity else second.left_value
    first_port, second_port = parse_device_port(first_value), parse_device_port(second_value)
    return bool(first_port and first_port == second_port)


def _same_native_owner(pair, owner) -> bool:
    sw = (pair.evidence or {}).get("superworks") or {}
    path = str(sw.get("instance_path") or "")
    return bool(owner and sw.get("symbol_handle") == owner and path in ("", f"/{owner}"))


def _native_is_independent(pair) -> bool:
    evidence = pair.evidence or {}
    return (pair.status == "pass" and evidence.get("native_resolution_state") == "RESOLVED"
            and evidence.get("independent_pin_verification") is True
            and not evidence.get("sw_conflicts"))


def reconcile_backplate_identities(pairs, context):
    """Bind only same-file, same-instance physical pins; never join by destination alone.

    Reliable native identities can fill a missing module field when the actual pin
    text is shared. Conversely an explicitly numbered CAD row can verify a native
    proposal. Disagreements are retained on both claims, never settled by score.
    """
    from collections import defaultdict
    from dwg_audit.audit.native_panel_identity import verify_native_panel_pins

    tables = []
    natives = []
    for pair in pairs:
        if pair.status == "discard":
            continue
        if is_backplate_pair(pair):
            mapping = pair.evidence["table_mapping"]
            for name, text_id in (("header", mapping.get("header_text_id")),
                                  ("middle", mapping.get("middle_text_id")),
                                  ("plugin_slot", mapping.get("plugin_slot_text_id"))):
                text = context.text_facts.get((pair.file_id, pair.sheet_id, text_id))
                if text is not None:
                    mapping[f"{name}_handle"] = text.handle
                    if name == "middle":
                        mapping["middle_height"] = text.height
            tables.append(pair)
        elif (pair.evidence or {}).get("component_submode") == "superworks_connect_line_port":
            natives.append(pair)

    verify_native_panel_pins(natives, context)

    by_owner = defaultdict(list)
    associated = defaultdict(list)
    for table in tables:
        identity = backplate_identity(table)
        table.evidence["terminal_identity"] = identity
        if identity["local_relation_verified"]:
            by_owner[(table.file_id, table.sheet_id, identity["physical_key"][2])].append(table)

    for native in natives:
        evidence = native.evidence or {}
        sw = evidence.get("superworks") or {}
        if evidence.get("sw_conflicts"):
            continue
        owner = sw.get("symbol_handle")
        if not _same_native_owner(native, owner):
            continue
        candidates = []
        for table in by_owner.get((native.file_id, native.sheet_id, owner), ()):
            mapping = table.evidence["table_mapping"]
            pin_id = evidence.get("component_port_text_id")
            same_pin_text = bool(pin_id and pin_id == table.left_text_id)
            same_destination_text = bool(native.right_text_id and native.right_text_id == table.right_text_id)
            # A coordinate match requires the exact destination observation and a
            # unique local pin. Its threshold scales with the retained text height.
            near = False
            if same_destination_text and all(value is not None for value in
                    (native.left_coord_x, native.left_coord_y, table.left_coord_x, table.left_coord_y)):
                height = float(mapping.get("middle_height") or 0)
                near = (0 < height
                        and abs(native.left_coord_x - table.left_coord_x) <= 2.0 * height
                        and abs(native.left_coord_y - table.left_coord_y) <= 0.75 * height
                        and sw.get("connect_line_geometry_unique") is True
                        and (native.file_id, native.sheet_id, sw.get("connect_line_id")) in context.line_facts)
            if same_pin_text or near:
                candidates.append((table, same_pin_text, same_destination_text))
        # A comma cell has one physical row and one emitted pair per destination.
        # It can support the native observations only as one complete original cell.
        if any(table.evidence["table_mapping"].get("right_endpoint_group") for table, _, _ in candidates):
            raw = evidence.get("external_endpoint_raw")
            branch_candidates = [
                claim for claim in candidates
                if claim[2]
                and claim[0].evidence["table_mapping"].get("right_endpoint_raw") == raw
                and claim[0].evidence["table_mapping"].get("right_endpoint_group")
            ]
            if len(branch_candidates) != len(candidates):
                continue
            physical_keys = {
                tuple(backplate_identity(table)["physical_key"]) for table, _, _ in branch_candidates
            }
            group = branch_candidates[0][0].evidence["table_mapping"]["right_endpoint_group"]
            destinations = {table.right_value for table, _, _ in branch_candidates}
            if (
                len(physical_keys) != 1
                or len(branch_candidates) != len(group)
                or len(destinations) != len(group)
                or destinations != set(group)
            ):
                continue
            candidates = [claim for claim in branch_candidates if claim[0].right_value == native.right_value]
        # Shared labels or nearby rows are not sufficient to choose one pin.
        if len(candidates) != 1:
            continue
        table, same_pin_text, same_destination_text = candidates[0]
        mapping = table.evidence["table_mapping"]
        identity = backplate_identity(table)
        associated[tuple(identity["physical_key"])].append(native)
        parsed = parse_device_port(native.left_value)
        if not parsed:
            continue
        native_independent = _native_is_independent(native)
        if identity["state"] == "RESOLVED":
            expected = parse_device_port(identity["canonical"])
            if not expected or expected != parsed:
                conflict = {"reason": "physical_pin_identity_disagrees", "table_pair_id": table.pair_id,
                            "native_pair_id": native.pair_id, "table_identity": identity["canonical"],
                            "native_identity": native.left_value, "physical_key": identity["physical_key"],
                            "native_identity_verified": native_independent}
                for claim in (table, native):
                    claim.evidence.setdefault("terminal_identity_conflicts", []).append(conflict)
                continue
            if same_destination_text and table.right_value == native.right_value:
                # The numbered table is the source of this verification, not a
                # second independent vote for a metadata-only pin proposal.
                evidence["physical_identity_binding"] = {
                    "source": "numbered_backplate_row", "table_pair_id": table.pair_id,
                    "physical_key": identity["physical_key"], "canonical": identity["canonical"],
                    "header_text_id": mapping.get("header_text_id"),
                    "slot_text_id": mapping.get("plugin_slot_text_id"),
                    "pin_text_id": mapping.get("middle_text_id"),
                    "destination_text_id": mapping.get("right_text_id")}
                if mapping.get("right_endpoint_group"):
                    evidence["physical_identity_binding"]["destination_raw"] = mapping["right_endpoint_raw"]
                    evidence["physical_identity_binding"]["destination_group"] = mapping["right_endpoint_group"]
                context.counts["native_pins_verified_by_backplate"] += 1
        elif native_independent and same_pin_text and same_destination_text and table.right_value == native.right_value:
            mapping["native_identity_binding"] = {
                "physical_key": identity["physical_key"], "canonical": parsed["canonical"],
                "native_pair_ids": [native.pair_id], "native_port_id": sw.get("port_id"),
                "native_pin_text_id": evidence.get("component_port_text_id"),
                "independent_pin_verification": True}
            context.counts["backplate_identities_completed_from_native"] += 1

    conflicts_by_pin = defaultdict(list)
    for table in tables:
        key = tuple(backplate_identity(table)["physical_key"])
        conflicts_by_pin[key].extend(table.evidence.get("terminal_identity_conflicts") or [])
    for key, claims in associated.items():
        conflicts = conflicts_by_pin.get(key)
        if conflicts:
            for native in claims:
                native.evidence["terminal_identity_conflicts"] = list(conflicts)
                native.evidence.pop("physical_identity_binding", None)

    for table in tables:
        identity = backplate_identity(table)
        conflicts = conflicts_by_pin.get(tuple(identity["physical_key"]))
        if conflicts:
            table.evidence["terminal_identity_conflicts"] = list(conflicts)
        table.evidence["terminal_identity"] = identity
        if identity["state"] == "RESOLVED" and not table.evidence.get("terminal_identity_conflicts"):
            mapping = table.evidence["table_mapping"]
            mapping.setdefault("display_logical_endpoint", table.left_value)
            table.left_value = mapping["logical_endpoint"] = identity["canonical"]
            table.pair_key = f"{table.left_value}->{table.right_value}"
        context.counts[f"backplate_identity:{identity['state']}"] += 1
    return pairs
