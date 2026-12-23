from __future__ import annotations

from collections import defaultdict
import math
import re

from dwg_audit.audit.candidates import GROUND_NETWORK_NAME_PATTERN
from dwg_audit.audit.candidates import _is_ascending_schematic_terminal_range
from dwg_audit.audit.graph_builder import PairGraphSummary
from dwg_audit.extract.text_overlap import overlap_detected_text
from dwg_audit.extract.superworks_semantics import PART_MARKER_CONNECT_METHOD
from dwg_audit.audit.graph_builder import build_pair_graph
from dwg_audit.audit.rule_base import AuditRule
from dwg_audit.audit.rule_base import IssueFactory
from dwg_audit.audit.rule_base import RuleContext
from dwg_audit.audit.issue_triage import classify_and_group_issues
from dwg_audit.audit.terminal_identity import audit_endpoint_value, global_identity_eligible, identity_problem, is_backplate_pair, native_pin_is_verified, same_verified_pin
from dwg_audit.audit.rule_base import cluster_issues
from dwg_audit.audit.rule_base import select_rules
from dwg_audit.audit.series_chains import is_cross_view_terminal_series_chain
from dwg_audit.domain.models import Issue
from dwg_audit.domain.models import LineGroup
from dwg_audit.domain.models import Pair
from dwg_audit.domain.models import SheetRecord
from dwg_audit.domain.models import TerminalCandidate
from dwg_audit.utils.ids import IdFactory

_SEMANTIC_ENDPOINT_PATTERNS = (
    re.compile(r"(KLP\d+-\d+)", re.IGNORECASE),
    re.compile(r"(CLP\d+-\d+)", re.IGNORECASE),
    re.compile(r"(DK\d*-\d+)", re.IGNORECASE),
    re.compile(r"((?:K)?ZKK-\d+)", re.IGNORECASE),
    re.compile(r"(KK-[A-Z0-9+\-]+)", re.IGNORECASE),
    re.compile(r"(ZK-\d+)", re.IGNORECASE),
)
_HIGH_CONFIDENCE_STRUCTURED_SOURCES = {"table_mapping", "component_mapping"}
# Component-diagram submodes shared by the legacy and SuperWORKS producers.
# A SuperWORKS connect-line port names its own body/port split through the
# logical endpoint, so it can corroborate a legacy component-diagram view.
_COMPONENT_DIAGRAM_SUBMODES = frozenset(
    {
        "kk_multi_port_component",
        "strip_two_port_component",
        "inline_two_port_component",
        "small_port_box_component",
        "opposed_port_panel",
        "four_port_contact_component",
    }
)
# F3/F4: the old chain (commit 994d0e7) owns the ascending terminal-range
# endpoint semantics.  The fallback only widens the prefix so the same
# semantics also cover non-QD ranges such as 7UD16~18.
_TERMINAL_RANGE_FALLBACK_PATTERN = re.compile(
    r"^(?P<prefix>\d*[A-Za-z][0-9A-Za-z]*?)(?P<start>\d+)[~～](?P<end>\d+)$"
)


def _is_terminal_range_endpoint(value: object) -> bool:
    """Reuse the old-chain ascending terminal-range endpoint semantics."""
    text = str(value or "").strip()
    if not text:
        return False
    if _is_ascending_schematic_terminal_range(text):
        return True
    match = _TERMINAL_RANGE_FALLBACK_PATTERN.fullmatch(text)
    if match is None:
        return False
    return int(match.group("start")) < int(match.group("end"))


# G5/G9: the dashed variant admits device-prefixed ranges such as 1-4Q1D7~8.
# It is only used for range expansion (coverage/equivalence), never to widen
# the bridge-claim predicate above.
_TERMINAL_RANGE_DASHED_PATTERN = re.compile(
    r"^(?P<prefix>[0-9-]*[A-Za-z][0-9A-Za-z-]*?)(?P<start>\d+)[~～](?P<end>\d+)$"
)
_TERMINAL_RANGE_MAX_SPAN = 64


def _terminal_range_members(value: object) -> set[str]:
    """Expand an ascending terminal range (7QD9~10, 7UD16~18, 1-4Q1D7~8) to identities.

    Returns an empty set for anything that is not an ascending range. The
    members use the same identity normalization as the endpoint comparisons.
    """
    text = str(value or "").strip()
    if not text:
        return set()
    match = _TERMINAL_RANGE_FALLBACK_PATTERN.fullmatch(text) or _TERMINAL_RANGE_DASHED_PATTERN.fullmatch(text)
    if match is None:
        return set()
    start, end = int(match.group("start")), int(match.group("end"))
    if not start < end or end - start > _TERMINAL_RANGE_MAX_SPAN:
        return set()
    prefix = match.group("prefix")
    return {_terminal_endpoint_identity(f"{prefix}{number}") for number in range(start, end + 1)}


def _bridge_covered_terminal_identities(linked_pairs: list[Pair]) -> set[str]:
    """Terminals spanned by a range value in the group (e.g. 7QD9~10 covers 7QD9 and 7QD10).

    Bridge claims cover their range on both sides (G5). K2: a non-bridge pair's
    range left value also covers its members, so a member listed separately in
    the same group (1-7UD20~21 with 1-7UD21) is the same end, not a second left.
    """
    covered: set[str] = set()
    for pair in linked_pairs:
        values = (
            (pair.left_value, pair.right_value)
            if _is_terminal_strip_bridge_claim(pair)
            else (pair.left_value,)
        )
        for value in values:
            covered |= _terminal_range_members(value)
    return covered


# L-16 R1/R3: 上接 (continuation) header text. The pattern is the one used by
# table_extractor._terminal_header_identity(allow_continuation=True); it is
# re-declared here so rules.py does not import the extractor.
_CONTINUATION_MARK = "上接"
_CONTINUATION_HEADER_PATTERN = re.compile(r"上接(?P<prefix>.+[A-Za-z])(?P<last_row>\d+)")


def _compact_endpoint_text(value: object) -> str:
    return re.sub(r"\s+", "", str(value or "").strip())


def _fold_continuation_identity(value: object) -> str:
    """Identity of an endpoint value with the 上接 continuation alias folded to its bare text."""
    text = _compact_endpoint_text(value)
    if text.startswith(_CONTINUATION_MARK):
        text = text[len(_CONTINUATION_MARK):]
    return _terminal_endpoint_identity(text)


def _terminal_row_logical_identity(table_mapping: dict[str, object]) -> str | None:
    """Identity of the endpoint a terminal-header row names (header prefix + row number).

    For a continuation header (上接7U1D48, row 92) the "48" is the last row of the
    upper block, so the row names 7U1D92 and not 7U1D4892.
    """
    header = _compact_endpoint_text(table_mapping.get("header_prefix"))
    row = table_mapping.get("row_number")
    if not header or row is None or str(row).strip() == "":
        return None
    match = _CONTINUATION_HEADER_PATTERN.fullmatch(header)
    prefix = match.group("prefix") if match is not None else header
    return _terminal_endpoint_identity(f"{prefix}{row}") or None


def _pair_endpoint_identity(pair: Pair, value: object) -> str:
    """Identity of a left endpoint in a many-to-one comparison (L-16 R1).

    A continuation endpoint (上接7U1D4892) that is the logical endpoint of its own
    terminal-header row names the same terminal as that row (7U1D92). Any other
    上接 value is compared by its bare text (上接JD511 -> JD511).
    """
    if value == pair.left_value:
        value = audit_endpoint_value(pair, "left") or value
    text = _compact_endpoint_text(value)
    if not text.startswith(_CONTINUATION_MARK):
        return _terminal_endpoint_identity(value)
    table_mapping = (pair.evidence or {}).get("table_mapping") or {}
    header = _compact_endpoint_text(table_mapping.get("header_prefix"))
    row = table_mapping.get("row_number")
    if header.startswith(_CONTINUATION_MARK) and row is not None and text == f"{header}{row}":
        logical = _terminal_row_logical_identity(table_mapping)
        if logical:
            return logical
    return _fold_continuation_identity(text)


def _range_member_identities_by_end(linked_pairs: list[Pair]) -> dict[str, frozenset[str]]:
    """Range end identity -> member identities, for the non-bridge range lefts of a group (L-16 R2)."""
    members: dict[str, frozenset[str]] = {}
    for pair in linked_pairs:
        if _is_terminal_strip_bridge_claim(pair):
            continue
        range_members = _terminal_range_members(pair.left_value)
        if range_members:
            members[_pair_endpoint_identity(pair, pair.left_value)] = frozenset(range_members)
    return members


def _terminal_row_side_index(pairs: list[Pair]) -> dict[str, list[frozenset[str]]]:
    """Logical endpoint identity -> value sets of the two-sided terminal-header rows (L-16 R3).

    One (sheet, sw_row_id) of table_mapping evidence is indexed only when the row
    number sits in the middle column and terminal endpoints sit in both the left
    and the right column. The row's own endpoint (header prefix + row number) is
    the middle terminal, and its two side terminals are the wires on that terminal.
    """
    rows: dict[tuple[str, str], dict[str, object]] = {}
    for pair in pairs:
        if pair.pair_kind != "table_mapping":
            continue
        table_mapping = (pair.evidence or {}).get("table_mapping") or {}
        row_id = table_mapping.get("sw_row_id")
        roles = table_mapping.get("column_roles") or {}
        if not row_id or roles.get("middle") != "row_number":
            continue
        entry = rows.setdefault((str(pair.sheet_id or ""), str(row_id)), {"logical": None, "sides": {}})
        entry["logical"] = entry["logical"] or _terminal_row_logical_identity(table_mapping)
        for side in ("left", "right"):
            value = table_mapping.get(f"{side}_value")
            if roles.get(side) == "terminal_endpoint" and value:
                entry["sides"].setdefault(side, _fold_continuation_identity(value))
    index: dict[str, list[frozenset[str]]] = defaultdict(list)
    for entry in rows.values():
        sides = entry["sides"]
        if entry["logical"] and set(sides) == {"left", "right"} and sides["left"] != sides["right"]:
            index[entry["logical"]].append(frozenset(sides.values()))
    return dict(index)


def _is_terminal_row_junction_group(
    ends: set[str],
    range_members: dict[str, frozenset[str]],
    right_value: object,
    row_index: dict[str, list[frozenset[str]]],
) -> bool:
    """True when every left end of a many-to-one group is a side wire of one two-sided terminal row.

    The row's middle terminal is the group's shared right value. Its left-column and
    right-column wires are two legitimate ends of one terminal (L-16 R3). A range end
    (1-7UD20~21) is explained by its member side (1-7UD21) (L-16 R2). Any left end
    outside the row keeps the group a many-to-one finding.
    """
    shared = _fold_continuation_identity(right_value)
    for sides in row_index.get(shared, ()):
        if all(end in sides or (range_members.get(end, frozenset()) & sides) for end in ends):
            return True
    return False


# L-16b Y3-a: component records that name the device-side pin of a terminal.
_PIN_NAME_COMPONENT_PAIR_KINDS = frozenset({"component_mapping", "wire_component_mapping"})


def _pin_alias_index(pairs: list[Pair]) -> dict[str, list[Pair]]:
    """Terminal identity -> records whose right value is that terminal (L-16b Y3-a).

    Only groups records for later lookup; no decision is made here.
    """
    index: dict[str, list[Pair]] = defaultdict(list)
    for pair in pairs:
        if pair.left_value and pair.right_value and pair.right_text_id:
            index[_terminal_endpoint_identity(pair.right_value)].append(pair)
    return dict(index)


def _same_pin_alias_roots(
    effective_lefts: set[str],
    right_value: str,
    pin_index: dict[str, list[Pair]],
) -> dict[str, str]:
    """Left identity -> representative of the physical pin it names (L-16b Y3-a).

    Two left names are one pin when a terminal-table record and a component record
    name them on the same sheet at the same right text id of the shared terminal
    (the same terminal text, e.g. 1-21n/BI2-20 from the table and 1-21n320 from the
    component). The structural co-occurrence decides; name shape is not inspected.
    """
    parent: dict[str, str] = {}

    def find(name: str) -> str:
        parent.setdefault(name, name)
        while parent[name] != name:
            parent[name] = parent[parent[name]]
            name = parent[name]
        return name

    anchors: dict[tuple[str, str, str], list[Pair]] = defaultdict(list)
    for pair in pin_index.get(_terminal_endpoint_identity(right_value), ()):
        anchors[(str(pair.file_id or ""), str(pair.sheet_id or ""), str(pair.right_text_id))].append(pair)
    for records in anchors.values():
        kinds = {pair.pair_kind for pair in records}
        if "table_mapping" not in kinds or not kinds & _PIN_NAME_COMPONENT_PAIR_KINDS:
            continue
        for first in records:
            for second in records:
                if (first.pair_kind == "table_mapping" and second.pair_kind in _PIN_NAME_COMPONENT_PAIR_KINDS
                        and same_verified_pin(first, second)):
                    parent[find(_pair_endpoint_identity(first, first.left_value))] = find(
                        _pair_endpoint_identity(second, second.left_value))
    return {name: find(name) for name in effective_lefts}


def _is_terminal_table_device_record(pair: Pair, right_value: str) -> bool:
    """Device-side record of a backplate terminal table: the terminal sits in its external column (L-16b Y3-b)."""
    if pair.pair_kind != "table_mapping":
        return False
    table_mapping = (pair.evidence or {}).get("table_mapping") or {}
    roles = table_mapping.get("column_roles") or {}
    return (
        table_mapping.get("mapping_mode") == "backplate_virtual_table"
        and roles.get("right") == "external_terminal_endpoint"
        and _terminal_endpoint_identity(pair.right_value) == _terminal_endpoint_identity(right_value)
    )


def _is_two_sided_terminal_passthrough_group(
    linked_pairs: list[Pair],
    right_value: str,
    alias_roots: dict[str, str],
) -> bool:
    """A terminal with exactly two left pins: its device side and its external wire (L-16b Y3-b).

    After same-pin merging, the shared terminal has exactly two left identities. One
    side is the device-side terminal-table record, the other an ordinary wire on a
    different sheet. That is one terminal wired from both of its sides, not a
    many-to-one conflict. Two device sides or two wires keep the finding.
    """
    sides: dict[str, list[Pair]] = defaultdict(list)
    for pair in linked_pairs:
        if _is_terminal_strip_bridge_claim(pair):
            continue
        name = _pair_endpoint_identity(pair, pair.left_value)
        if name not in alias_roots:
            return False
        sides[alias_roots[name]].append(pair)
    if len(sides) != 2:
        return False
    first, second = sides.values()
    for device, wire in ((first, second), (second, first)):
        # The device side is a table record; a component record of the same pin
        # (Y3-a alias) may join it, but a wire may not.
        if not any(_is_terminal_table_device_record(pair, right_value) for pair in device):
            continue
        if not all(
            _is_terminal_table_device_record(pair, right_value)
            or pair.pair_kind in _PIN_NAME_COMPONENT_PAIR_KINDS
            for pair in device
        ):
            continue
        if not all(_ordinary_pair_eligible(pair) for pair in wire):
            continue
        if not {pair.sheet_id for pair in wire} & {pair.sheet_id for pair in device}:
            return True
    return False


# Z-6 m2o: category labels of SW endpoints that are terminals (wire ends, not component ports).
_SW_TERMINAL_ENDPOINT_CATEGORIES = frozenset({"端子", "装置端子"})


def _sw_terminal_direct_partners(pairs: list[Pair], shared_identity: str) -> set[str]:
    """Terminals joined to the shared right terminal by a SW terminal-terminal pass line (Z-6 m2o clause b).

    Only superworks wire records whose two ends are both terminal labels count; component
    port records and bridge claims are not direct terminal-terminal lines.
    """
    partners: set[str] = set()
    for pair in pairs:
        if pair.status != "pass" or _is_terminal_strip_bridge_claim(pair):
            continue
        superworks = (pair.evidence or {}).get("superworks") or {}
        left, right = superworks.get("left"), superworks.get("right")
        if not isinstance(left, dict) or not isinstance(right, dict):
            continue
        if left.get("category") not in _SW_TERMINAL_ENDPOINT_CATEGORIES:
            continue
        if right.get("category") not in _SW_TERMINAL_ENDPOINT_CATEGORIES:
            continue
        ends = {_pair_endpoint_identity(pair, pair.left_value), _fold_continuation_identity(pair.right_value)}
        if shared_identity in ends:
            partners |= ends - {shared_identity}
    return partners


def _is_net_explained_many_to_one_group(
    effective_lefts: set[str],
    right_value: str,
    context_pairs: list[Pair],
    pin_index: dict[str, list[Pair]],
    row_index: dict[str, list[frozenset[str]]],
) -> bool:
    """True when every conflicting left end is on the same net as the shared right terminal (Z-6 m2o).

    A left end L is explained when, with names of one physical pin merged (Y3-a, same sheet
    and right text id):
      (a) L and another member sit on the two sides of one terminal-header row (the other side
          may be a same-pin alias of that member);
      (b) L is, or is a same-pin alias of, a terminal joined to the right terminal by a SW
          terminal-terminal pass line;
      (c) L is a same-pin alias of a member that is explained by (a), (b) or (c).
    The group is legal only when every left end is explained.
    """
    shared = _fold_continuation_identity(right_value)
    partners = _sw_terminal_direct_partners(context_pairs, shared)
    rows = row_index.get(shared, ())
    row_names: set[str] = set().union(*rows) if rows else set()
    roots = _same_pin_alias_roots(set(effective_lefts) | partners | row_names, right_value, pin_index)

    def same_net(first: str, second: str) -> bool:
        return roots.get(first, first) == roots.get(second, second)

    def clause_a(left: str) -> bool:
        others = [name for name in effective_lefts if name != left]
        return any(
            left in sides
            and any(side != left and any(same_net(side, member) for member in others) for side in sides)
            for sides in rows
        )

    def clause_b(left: str) -> bool:
        return any(same_net(left, partner) for partner in partners)

    # Clause (c) only links a left to a member that is itself explained by (a) or (b) or by
    # such a member in turn, so two aliases of one pin with no SW path to the shared
    # terminal explain nothing.
    explained = {left for left in effective_lefts if clause_a(left) or clause_b(left)}
    grown = True
    while grown:
        grown = False
        for left in effective_lefts - explained:
            if any(same_net(left, member) for member in explained):
                explained.add(left)
                grown = True
    return explained == set(effective_lefts)


def _values_are_one_terminal_end(values: list[str]) -> bool:
    """True when every value is a range or a member of one range (1-4Q1D7~8 and 1-4Q1D7)."""
    expanded = [
        _terminal_range_members(value) or {_terminal_endpoint_identity(value)}
        for value in values
    ]
    for value, container in zip(values, expanded):
        if not _terminal_range_members(value):
            continue
        if all(members <= container for members in expanded):
            return True
    return False


def build_issues(
    pairs: list[Pair],
    line_groups: list[LineGroup],
    sheets: list[SheetRecord],
    config: dict,
    terminal_candidates: list[TerminalCandidate] | None = None,
    *,
    cross_page_reference_candidates: list[dict] | None = None,
    native_branch_nets=None,
) -> list[Issue]:
    enabled = set(config.get("rules", {}).get("enable", []))
    group_map = {group.line_group_id: group for group in line_groups}
    sheet_map = {sheet.sheet_id: sheet for sheet in sheets}
    context = RuleContext(
        pairs=pairs,
        line_groups=line_groups,
        sheets=sheets,
        config=config,
        terminal_candidates=terminal_candidates or [],
        high_threshold=float(config.get("confidence", {}).get("high_threshold", 0.92)),
        duplicate_delta=float(config.get("rules", {}).get("duplicate_same_line_score_delta", 0.08)),
        reciprocal_required=bool(config.get("rules", {}).get("reciprocal_required", False)),
        group_map=group_map,
        sheet_map=sheet_map,
        issue_factory=IssueFactory(issue_ids=IdFactory("I"), group_map=group_map, sheet_map=sheet_map),
        native_branch_nets=native_branch_nets,
    )
    issues: list[Issue] = []
    from dwg_audit.audit.superworks_extractor import build_superworks_issues
    issues.extend(build_superworks_issues(context))
    issues.extend(_run_terminal_identity_gaps(context))
    if cross_page_reference_candidates and "R-CROSS-PAGE-CONFLICT" in enabled:
        from dwg_audit.audit.superworks_cross_page import build_cross_page_reference_issues
        issues.extend(build_cross_page_reference_issues(context, cross_page_reference_candidates))
    for rule in select_rules(_RULES, enabled):
        issues.extend(rule.runner(context))
    if native_branch_nets is not None:
        from dwg_audit.audit.native_component_nets import consolidate_net_reviews
        issues = consolidate_net_reviews(issues)
    # First merge technical duplicates, then attach user-facing handling buckets
    # and review groups so the workbench can triage hundreds of findings.
    return classify_and_group_issues(cluster_issues(issues))


def _run_terminal_identity_gaps(context: RuleContext) -> list[Issue]:
    """Preserve unresolved objects without inventing a cross-page wiring conflict."""
    grouped = defaultdict(list)
    for pair in context.pairs:
        problem = identity_problem(pair)
        if problem is None:
            continue
        mapping = _table_mapping_evidence(pair)
        sw = (pair.evidence or {}).get("superworks") or {}
        physical = problem.get("physical_key") or []
        if problem.get("switch_contact"):
            key = pair.file_id, pair.sheet_id, problem["device_frame_handle"], "switch_contact"
        else:
            key = (pair.file_id, pair.sheet_id,
                   physical[2] if len(physical) > 2 else sw.get("instance_path"),
                   mapping.get("header_text_id") or "native_pin")
        grouped[key].append((pair, problem))
    issues = []
    for rows in grouped.values():
        pairs = [pair for pair, _ in rows]
        missing = sorted({field for _, problem in rows for field in problem.get("missing_fields", [])})
        conflicts = [item for _, problem in rows for item in problem.get("conflicts", [])]
        if rows[0][1].get("switch_contact"):
            pairs.sort(key=lambda pair: (pair.evidence["wire_path"]["end_contact"]["role"], pair.pair_id))
            issues.append(context.issue_factory.build(
                "R-TERMINAL-IDENTITY", "review", pairs[0], "Open switch contact pin numbers could not be verified.",
                title="开关触点针号待确认",
                explanation="已定位接插件至开关各触点的图面接线。开关触点缺少可核实的针号，开口两侧分别保留定位。",
                recommended_action="如需按针号核对接线，请查对开关端子图或针脚定义。",
                related_pairs=pairs,
                extra={"identity_state": "INCOMPLETE", "missing_identity_fields": missing,
                       "local_relation_count": len(pairs), "identity_pair_ids": [pair.pair_id for pair in pairs],
                       "switch_contact_paths": {pair.pair_id: pair.evidence["wire_path"] for pair in pairs},
                       "connector_preview_segments": pairs[0].evidence["wire_path"]["segments"]}))
            continue
        issues.append(context.issue_factory.build(
            "R-TERMINAL-IDENTITY", "review", pairs[0],
            "Terminal identity is incomplete or has incompatible physical evidence.",
            title="端子身份依据不一致" if conflicts else "插件端子身份待确认",
            explanation=("同一物理端子的身份依据不一致，已保留各项证据，需要核对插件号、针脚和标注。"
                         if conflicts else "已保留局部接线和定位，但装置、插件或物理针脚的身份依据尚不完整，暂不能据此认定跨页接线冲突。"),
            recommended_action="核对图中的装置标识、插件编号及针脚标注。",
            related_pairs=pairs,
            extra={"identity_state": "AMBIGUOUS" if conflicts else "INCOMPLETE",
                   "missing_identity_fields": missing, "identity_evidence_conflicts": conflicts,
                   "local_relation_count": sum(bool(problem.get("local_relation_verified")) for _, problem in rows),
                   "identity_pair_ids": [pair.pair_id for pair in pairs]}))
    return issues


def _run_pair_missing_side(context: RuleContext) -> list[Issue]:
    issues: list[Issue] = []
    aggregated_pair_ids: set[str] = set()
    for pair, related_pair, evidence in _complementary_half_pair_matches(context):
        aggregated_pair_ids.add(pair.pair_id)
        aggregated_pair_ids.add(related_pair.pair_id)
        issues.append(
            context.issue_factory.build(
                "R-PAIR-MISSING-SIDE",
                "review",
                pair,
                "Complementary half-pairs share a text anchor and likely belong to one broken wire chain.",
                title="互补半链待复核",
                explanation="两条单侧配对共享同一个数字文本锚点，且几何上表现为被 inline 数字切开的相邻线段，通常需要作为同一条连接链一起复核。",
                recommended_action="优先检查共享数字附近是否存在被切断的同一根导线，再决定是否调整桥接阈值或保留为真实单侧缺失。",
                related_pairs=[pair, related_pair],
                extra=evidence,
            )
        )

    duplicate_claims, duplicate_related_ids = _duplicate_missing_side_text_claim_groups(
        context,
        excluded_pair_ids=aggregated_pair_ids,
    )

    for pair in context.pairs:
        if pair.status == "discard":
            continue
        if pair.pair_kind == "component_mapping" and pair.evidence.get("unresolved_component_port"):
            message = "Physical component port retained without a unique external label."
            explanation = "元件身份与端口已保留，但外部标注缺失或同位置存在冲突文字；这不代表检测到电气断线。"
            extra: dict = {"missing_side_classification": pair.evidence.get("unresolved_reason")}
            overlap_values = pair.evidence.get("overlapping_text_values")
            if overlap_values:
                # Stacked contradictory texts with no readable order: name them for review.
                overlap_text = overlap_detected_text(overlap_values)
                message += f" {overlap_text}"
                explanation = f"{overlap_text}（同一位置的文字内容互相矛盾，且无法读出先后）。" + explanation
                extra["overlapping_text_values"] = list(overlap_values)
            if pair.evidence.get("missing_side_reason") == "unlabelled_port":
                # Only set when the port's search window holds no external text at all;
                # overlapping conflicting labels keep the generic explanation.
                port_no = pair.evidence.get("component_port") or "?"
                message += f"（端口 {port_no} 无任何外部标注，可能为备用脚或漏标，请核验）"
                explanation = f"该元件端口（端口 {port_no}）无标注：其搜索窗口内没有任何外部标注文字。" + explanation
                extra["missing_side_reason"] = "unlabelled_port"
            issues.append(context.issue_factory.build(
                "R-PAIR-MISSING-SIDE", "review", pair,
                message,
                title="元件端口标注待核验",
                explanation=explanation,
                recommended_action="核对原图该端口的外部标注及重叠文字；另一端的有效映射仍然保留。",
                extra=extra,
            ))
            continue
        if (pair.pair_kind == "wire_component_mapping" and pair.status == "review"
                and pair.evidence.get("component_submode") == "schematic_wire_logic_annotation"
                and pair.evidence.get("semantic_mapping_missing_side")
                and not _resolved_by_explicit_external_lead(pair, context)
                and any(candidate.line_group_id == pair.line_group_id
                        and candidate.text_id == pair.evidence.get("logical_endpoint_text_id")
                        and candidate.physical_endpoint_evidence
                        for candidate in context.terminal_candidates)):
            issues.append(context.issue_factory.build(
                "R-PAIR-MISSING-SIDE", "review", pair,
                "CAD-owned terminal annotation retained without two independently identified physical endpoints.",
                title="端子物理端点待核验",
                explanation="CAD 端子身份已保留，但两端的物理对应关系尚未完成；记录类型变化不能视作配对已解决。",
                extra={"missing_side_classification": "unresolved_physical_terminal_annotation"},
            ))
            continue
        if not _ordinary_pair_eligible(pair):
            continue
        if pair.pair_id in aggregated_pair_ids:
            continue
        if pair.pair_id in duplicate_related_ids:
            continue
        if pair.left_value and pair.right_value:
            continue
        if not _missing_side_line_group_candidate(pair, context.group_map):
            continue
        related_pairs = duplicate_claims.get(pair.pair_id, [])
        if related_pairs:
            shared_text_id = pair.left_text_id or pair.right_text_id
            issues.append(
                context.issue_factory.build(
                    "R-PAIR-MISSING-SIDE",
                    "review",
                    pair,
                    "Near-duplicate line groups claim the same one-sided text anchor.",
                    title="重复线文本归属待复核",
                    explanation="同一数字文本被同页近邻且重叠的线组重复认领；只保留到该文字最近的线组归属该文字并报一个缺侧问题，其余近邻线组不因该共享文字报缺端。",
                    recommended_action="核对共享文本所在的实际导线，并检查近邻重叠线是否为重复图元、并行辅助线或同一连接的分段表示。",
                    related_pairs=[pair, *related_pairs],
                    extra={
                        "missing_side_classification": "duplicate_text_line_claim",
                        "shared_text_id": shared_text_id,
                        "duplicate_line_group_ids": sorted(
                            str(item.line_group_id)
                            for item in [pair, *related_pairs]
                            if item.line_group_id
                        ),
                        "owner_line_group_id": str(pair.line_group_id or ""),
                        "non_owner_line_group_ids": sorted(
                            str(item.line_group_id)
                            for item in related_pairs
                            if item.line_group_id
                        ),
                    },
                )
            )
            continue
        issues.append(
            context.issue_factory.build(
                "R-PAIR-MISSING-SIDE",
                "review",
                pair,
                "Pair is missing one side.",
                title="端点数字缺失",
                explanation="该候选连接线仅匹配到一侧数字，需要人工复核另一端附近标注或图纸缺失情况。",
                recommended_action="检查该线两端附近的数字文本、图层过滤和标题栏裁剪配置。",
            )
        )
    return issues


def _duplicate_missing_side_text_claim_groups(
    context: RuleContext,
    *,
    excluded_pair_ids: set[str],
) -> tuple[dict[str, list[Pair]], set[str]]:
    claims: dict[tuple[str, str, str], list[Pair]] = defaultdict(list)
    for pair in context.pairs:
        if pair.pair_id in excluded_pair_ids or pair.status == "discard":
            continue
        if not _ordinary_pair_eligible(pair) or not _missing_side_line_group_candidate(
            pair,
            context.group_map,
        ):
            continue
        if pair.left_value and not pair.right_value and pair.left_text_id:
            claims[(pair.sheet_id, pair.left_text_id, pair.left_value)].append(pair)
        elif pair.right_value and not pair.left_value and pair.right_text_id:
            claims[(pair.sheet_id, pair.right_text_id, pair.right_value)].append(pair)

    primary_to_related: dict[str, list[Pair]] = {}
    related_ids: set[str] = set()
    for grouped_pairs in claims.values():
        remaining = list(grouped_pairs)
        while remaining:
            component = [remaining.pop(0)]
            changed = True
            while changed:
                changed = False
                for candidate in list(remaining):
                    if all(
                        _near_duplicate_missing_side_line_groups(
                            candidate,
                            member,
                            context.group_map,
                        )
                        for member in component
                    ):
                        component.append(candidate)
                        remaining.remove(candidate)
                        changed = True
            if len(component) < 2:
                continue
            component.sort(key=lambda pair: _missing_side_text_claim_rank(pair, context.group_map))
            primary, *related = component
            primary_to_related[primary.pair_id] = related
            related_ids.update(pair.pair_id for pair in related)
            # L-12 S3: the shared text belongs to the nearest line group only; the
            # others are not reported as missing a side because of this text.
    return primary_to_related, related_ids


def _near_duplicate_missing_side_line_groups(
    first: Pair,
    second: Pair,
    group_map: dict[str, LineGroup],
) -> bool:
    first_group = group_map.get(first.line_group_id)
    second_group = group_map.get(second.line_group_id)
    if first_group is None or second_group is None:
        return False
    if first_group.orientation not in {"horizontal", "grid"}:
        return False
    if second_group.orientation not in {"horizontal", "grid"}:
        return False
    first_y = (first_group.start_y + first_group.end_y) / 2.0
    second_y = (second_group.start_y + second_group.end_y) / 2.0
    if abs(first_y - second_y) > 6.0:
        return False
    first_min_x, first_max_x = sorted((first_group.start_x, first_group.end_x))
    second_min_x, second_max_x = sorted((second_group.start_x, second_group.end_x))
    overlap = max(0.0, min(first_max_x, second_max_x) - max(first_min_x, second_min_x))
    shortest = min(first_max_x - first_min_x, second_max_x - second_min_x)
    return shortest > 0.0 and overlap / shortest >= 0.35


def _missing_side_text_claim_rank(
    pair: Pair,
    group_map: dict[str, LineGroup],
) -> tuple[float, float, float, float, str]:
    """Owner order for a shared text (L-12 S3): nearest line to the text anchor first."""
    group = group_map.get(pair.line_group_id)
    if group is None:
        return (float("inf"), float("inf"), 0.0, 0.0, pair.pair_id)
    text_x = pair.left_coord_x if pair.left_value else pair.right_coord_x
    text_y = pair.left_coord_y if pair.left_value else pair.right_coord_y
    group_y = (group.start_y + group.end_y) / 2.0
    text_gap = abs(float(text_y) - group_y) if text_y is not None else float("inf")
    segment_gap = _point_segment_distance(
        text_x,
        text_y,
        group.start_x,
        group.start_y,
        group.end_x,
        group.end_y,
    )
    return (
        segment_gap,
        text_gap,
        -float(group.wire_candidate_score),
        -float(group.length),
        pair.pair_id,
    )


def _point_segment_distance(
    px: float | None,
    py: float | None,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
) -> float:
    if px is None or py is None:
        return float("inf")
    dx, dy = x2 - x1, y2 - y1
    length_sq = dx * dx + dy * dy
    if length_sq <= 0.0:
        return math.hypot(float(px) - x1, float(py) - y1)
    t = max(0.0, min(1.0, ((float(px) - x1) * dx + (float(py) - y1) * dy) / length_sq))
    return math.hypot(float(px) - (x1 + t * dx), float(py) - (y1 + t * dy))


def _complementary_half_pair_matches(
    context: RuleContext,
) -> list[tuple[Pair, Pair, dict[str, object]]]:
    missing_left: list[Pair] = []
    missing_right_by_key = defaultdict(list)
    for pair in context.pairs:
        if pair.status == "discard":
            continue
        if not _ordinary_pair_eligible(pair):
            continue
        if pair.left_value is None and pair.right_value and pair.right_text_id:
            missing_left.append(pair)
            continue
        if pair.right_value is None and pair.left_value and pair.left_text_id:
            key = (pair.sheet_id, pair.left_text_id, pair.left_value)
            missing_right_by_key[key].append(pair)

    inline_gap = float(context.config.get("geometry", {}).get("inline_numeric_bridge_gap", 13.0))
    inline_y_tol = float(context.config.get("geometry", {}).get("inline_numeric_bridge_y_tolerance", 4.0))
    used_pair_ids: set[str] = set()
    matches: list[tuple[Pair, Pair, dict[str, object]]] = []

    for pair in missing_left:
        if pair.pair_id in used_pair_ids:
            continue
        key = (pair.sheet_id, pair.right_text_id, pair.right_value)
        candidates = [item for item in missing_right_by_key.get(key, []) if item.pair_id not in used_pair_ids]
        if not candidates:
            continue

        compatible: list[tuple[float, Pair, dict[str, object]]] = []
        for candidate in candidates:
            evidence = _complementary_half_pair_evidence(
                pair,
                candidate,
                context.group_map,
                inline_gap=inline_gap,
                inline_y_tol=inline_y_tol,
            )
            if evidence is None:
                continue
            compatible.append((float(evidence["bridge_gap"]), candidate, evidence))
        if not compatible:
            continue

        compatible.sort(key=lambda item: item[0])
        _, related_pair, evidence = compatible[0]
        primary_pair, secondary_pair = _order_half_pairs(pair, related_pair, context.group_map)
        used_pair_ids.add(primary_pair.pair_id)
        used_pair_ids.add(secondary_pair.pair_id)
        matches.append((primary_pair, secondary_pair, evidence))
    return matches


def _complementary_half_pair_evidence(
    missing_left: Pair,
    missing_right: Pair,
    group_map: dict[str, LineGroup],
    *,
    inline_gap: float,
    inline_y_tol: float,
) -> dict[str, object] | None:
    left_group = group_map.get(missing_left.line_group_id)
    right_group = group_map.get(missing_right.line_group_id)
    if left_group is None or right_group is None:
        return None
    if not _complementary_half_pair_orientation(left_group, right_group):
        return None
    if not _line_groups_wire_chain_compatible(left_group, right_group, inline_y_tol):
        return None

    bridge_gap = right_group.start_x - left_group.end_x
    min_gap, max_gap = _complementary_half_pair_gap_bounds(left_group, right_group, inline_gap)
    if bridge_gap < min_gap or bridge_gap > max_gap:
        return None

    left_anchor_y = missing_left.right_coord_y
    right_anchor_y = missing_right.left_coord_y
    if left_anchor_y is None or right_anchor_y is None:
        return None
    bridge_y_delta = abs(left_anchor_y - right_anchor_y)
    if bridge_y_delta > inline_y_tol:
        return None

    return {
        "chain_kind": "complementary_half_pair",
        "shared_text_id": missing_left.right_text_id,
        "shared_value": missing_left.right_value,
        "bridge_gap": round(bridge_gap, 4),
        "bridge_gap_min": round(min_gap, 4),
        "bridge_gap_max": round(max_gap, 4),
        "bridge_y_delta": round(bridge_y_delta, 4),
        "line_group_y_delta": round(abs(left_group.start_y - right_group.start_y), 4),
    }


def _complementary_half_pair_orientation(left_group: LineGroup, right_group: LineGroup) -> bool:
    allowed = {"horizontal", "grid"}
    return left_group.orientation in allowed and right_group.orientation in allowed


def _complementary_half_pair_gap_bounds(
    left_group: LineGroup,
    right_group: LineGroup,
    inline_gap: float,
) -> tuple[float, float]:
    if "grid" in {left_group.orientation, right_group.orientation}:
        return -3.0, max(inline_gap, 20.0)
    return 0.0, inline_gap


def _line_groups_wire_chain_compatible(
    left_group: LineGroup,
    right_group: LineGroup,
    inline_y_tol: float,
) -> bool:
    if abs(left_group.start_y - right_group.start_y) > inline_y_tol:
        return False
    return _wire_chain_group_candidate(left_group) and _wire_chain_group_candidate(right_group)


def _wire_chain_group_candidate(group: LineGroup) -> bool:
    layers = {str(layer).upper() for layer in group.layer_hints}
    if layers and layers.issubset({"DIM"}):
        return False
    return group.wire_candidate_score >= 0.55


def _missing_side_line_group_candidate(
    pair: Pair,
    group_map: dict[str, LineGroup],
) -> bool:
    group = group_map.get(pair.line_group_id)
    if group is None:
        return True
    layers = {str(layer).upper() for layer in group.layer_hints}
    return not (layers and layers.issubset({"DIM"}))


def _order_half_pairs(
    first: Pair,
    second: Pair,
    group_map: dict[str, LineGroup],
) -> tuple[Pair, Pair]:
    first_group = group_map.get(first.line_group_id)
    second_group = group_map.get(second.line_group_id)
    if first_group is None or second_group is None:
        return first, second
    if first_group.start_x <= second_group.start_x:
        return first, second
    return second, first


def _run_pair_low_confidence(context: RuleContext) -> list[Issue]:
    issues: list[Issue] = []
    for pair in context.pairs:
        if pair.status == "discard":
            continue
        if identity_problem(pair) is not None:
            continue  # The grouped identity review retains this object and its location.
        if (
            not _ordinary_pair_eligible(pair)
            and pair.pair_kind != "component_mapping"
            and not _unresolved_physical_wire_endpoint(pair, context)
        ):
            continue
        if not pair.left_value or not pair.right_value:
            continue
        if (
            _is_native_finite_number(pair.confidence)
            and pair.confidence >= context.high_threshold
            and pair.status == "pass"
        ):
            continue
        issues.append(
            context.issue_factory.build(
                "R-PAIR-LOW-CONFIDENCE",
                "review",
                pair,
                "Pair requires review due to low confidence or ambiguity.",
                title="低置信度配对",
                explanation="该配对分数不足以自动通过，或多个候选之间分差过小。",
                recommended_action="检查候选数字距离、垂直偏差、文本高度和多候选竞争情况。",
            )
        )
    return issues


def _unresolved_physical_wire_endpoint(pair: Pair, context: RuleContext) -> bool:
    """A change of record kind does not resolve a physical terminal review."""
    if (pair.pair_kind != "wire_component_mapping"
            or pair.evidence.get("component_submode") != "schematic_wire_logic_endpoint"
            or _resolved_by_explicit_external_lead(pair, context)):
        return False
    selected = [pair.evidence.get(f"selected_{side}_physical_endpoint") for side in ("left", "right")]
    if any(isinstance(proof, dict)
           and proof.get("source") == "reciprocal_cad_label_and_terminal_geometry" for proof in selected):
        return True
    return any(candidate.line_group_id == pair.line_group_id
               and candidate.sheet_id == pair.sheet_id and candidate.file_id == pair.file_id
               and candidate.text_id in {pair.left_text_id, pair.right_text_id}
               and candidate.status == "accepted"
               and candidate.physical_endpoint_evidence.get("source") == "reciprocal_cad_label_and_terminal_geometry"
               for candidate in context.terminal_candidates)


def _run_duplicate_same_line(context: RuleContext) -> list[Issue]:
    issues: list[Issue] = []
    ambiguous_groups = _ambiguous_candidate_groups(context.terminal_candidates, context.duplicate_delta)
    pair_by_group = {pair.line_group_id: pair for pair in context.pairs}
    for key, candidates in ambiguous_groups.items():
        line_group_id, side = key
        pair = pair_by_group.get(line_group_id)
        if pair is None or pair.status == "discard":
            continue
        if not _ordinary_pair_eligible(pair):
            continue
        top_values = [candidate.value for candidate in candidates[:2] if candidate.value]
        top_scores = [candidate.score for candidate in candidates[:2]]
        issues.append(
            context.issue_factory.build(
                "R-DUPLICATE-SAME-LINE",
                "review",
                pair,
                "Multiple close numeric candidates appear on one side of a candidate line.",
                title="同端多候选数字",
                explanation="同一候选连接线的一侧存在多个分数接近的数字候选，不能自动选择唯一端点数字。",
                recommended_action="人工复核该线端点附近的数字标注，必要时调整搜索窗口、文字高度或图层过滤配置。",
                extra={"side": side, "candidate_values": top_values, "candidate_scores": top_scores},
            )
        )

    if not ambiguous_groups and not context.terminal_candidates:
        for pair in context.pairs:
            if not _ordinary_pair_eligible(pair):
                continue
            if pair.left_value and pair.right_value and pair.left_value == pair.right_value:
                issues.append(
                    context.issue_factory.build(
                        "R-DUPLICATE-SAME-LINE",
                        "review",
                        pair,
                        "Same numeric value appears on both ends of one candidate line.",
                        title="同线两端同号",
                        explanation="缺少端点候选明细时的兼容检查：同一候选连接线两端出现相同数字，需要人工确认。",
                    )
                )
    return issues


def _schematic_port_anchor(pair: Pair) -> tuple[str, ...] | None:
    evidence = pair.evidence or {}
    if (
        _legacy_inline_component_view(pair) != "schematic_inline_two_port"
        or not str(pair.right_value or "").isdigit()
        or not pair.file_id or not pair.sheet_id
        or pair.left_text_id != evidence.get("component_port_text_id")
        or pair.right_text_id != evidence.get("external_endpoint_text_id")
        or pair.left_text_id == pair.right_text_id
    ):
        return None
    return (
        pair.file_id, pair.sheet_id, pair.left_value, evidence["component_block_handle"],
        evidence["component_port"], evidence["component_body_text_id"], pair.left_text_id, pair.right_text_id,
    )


def _schematic_device_pin_index(
    pairs: list[Pair],
) -> dict[tuple[str, ...], dict[tuple[str, str], str]]:
    """Bind a drawn two-end relation to the device pin verified on its own wire."""
    pins: dict[tuple[str, ...], dict[tuple[str, str], str]] = defaultdict(dict)
    for pair in pairs:
        evidence = pair.evidence or {}
        route = evidence.get("sw_wire_route") or {}
        sw = evidence.get("superworks") or {}
        if (
            pair.pair_kind != "wire_component_mapping"
            or pair.status not in {"pass", "review"}
            or sw.get("source") != "superworks"
            or evidence.get("sw_conflicts")
            or route.get("source_kind") != "LOGGEN"
            or not route.get("wire_handle")
            or route.get("wire_confirmed") is not True
            or route.get("review_reasons") not in ([], ["pin_identity_symb2_text_slot"])
        ):
            continue
        for component_side, pin_side in (("left", "right"), ("right", "left")):
            component = sw.get(component_side) or {}
            pin = sw.get(pin_side) or {}
            identity = pin.get("value")
            validation = pin.get("validation") or {}
            port_ids = pin.get("port_ids") or []
            if (
                component.get("identity_source") != "symb2_text_slot"
                or component.get("value") != getattr(pair, f"{component_side}_value")
                or component.get("text_id") != getattr(pair, f"{component_side}_text_id")
                or pin.get("category") != "装置端子"
                or not identity
                or identity != getattr(pair, f"{pin_side}_value")
                or pin.get("candidate_values") != [identity]
                or len(port_ids) != 1
                or pin.get("competing_ports")
                or pin.get("text_id") != pin.get("pin_text_id")
                or pin.get("pin_text_id") != getattr(pair, f"{pin_side}_text_id")
                or not pin.get("pin_handle")
                or not pin.get("label_text_id")
                or not pin.get("label_handle")
                or pin.get("wire_touched") is not True
                or validation.get("handle_resolved") is not True
                or validation.get("reciprocal_ok") is not True
                or validation.get("stale_suspect") is not False
            ):
                continue
            key = (
                pair.file_id, pair.sheet_id, component.get("value"), component.get("symbol_handle"),
                component.get("port_number"), component.get("label_text_id"), component.get("pin_text_id"),
                pin.get("pin_text_id"),
            )
            if all(key):
                pins[key][(identity, port_ids[0])] = pair.pair_id
    return pins


def _cross_page_endpoint_comparisons(
    pairs: list[Pair],
    values: dict[str, str],
    pin_witnesses: dict[str, str],
) -> tuple[set[str], set[str]]:
    unbound_schematic = {
        pair.pair_id for pair in pairs
        if pair.pair_id not in pin_witnesses and _schematic_port_anchor(pair)
    }
    if not unbound_schematic:
        return set(), set()
    wiring_view = {
        pair.pair_id for pair in pairs
        if (
            _legacy_inline_component_view(pair) == "accessory_backplate_inline_two_port"
            or (
                _superworks_structured_source_kind(pair) == "component_mapping"
                and (pair.evidence.get("view_scope") or {}).get("view") == "component_diagram"
            )
        ) and not str(pair.right_value or "").isdigit()
    }
    if not wiring_view:
        return set(), set()
    unresolved: set[str] = set()
    comparable: set[str] = set()
    for index, first in enumerate(pairs):
        first_id = first.pair_id
        if first_id not in values:
            continue
        for second in pairs[index + 1:]:
            second_id = second.pair_id
            if second_id not in values or first.sheet_id == second.sheet_id:
                continue
            first_value, second_value = values[first_id], values[second_id]
            if first_value == second_value or _values_are_one_terminal_end([first_value, second_value]):
                continue
            comparison_ids = {first_id, second_id}
            if comparison_ids & unbound_schematic and comparison_ids & wiring_view:
                unresolved.update(comparison_ids)
            else:
                comparable.update(comparison_ids)
    return unresolved, comparable


def _part_marker_cross_page_counterpart(pair: Pair) -> bool:
    evidence = pair.evidence or {}
    if (pair.status != "pass" or not _is_native_finite_number(pair.confidence) or pair.confidence < .95
            or evidence.get("native_resolution_state") != "RESOLVED"
            or evidence.get("sw_conflicts") or not global_identity_eligible(pair)
            or _is_terminal_strip_bridge_claim(pair)):
        return False
    if _superworks_structured_source_kind(pair) in {"table_mapping", "component_mapping"}:
        return True
    sw = evidence.get("superworks") or {}
    if (pair.pair_kind != "wire_component_mapping" or sw.get("source") != "superworks"):
        return False
    for side in ("left", "right"):
        endpoint = sw.get(side) or {}
        validation = endpoint.get("validation") or {}
        if (endpoint.get("value") != getattr(pair, f"{side}_value")
                or endpoint.get("candidate_values") != [endpoint.get("value")]
                or not endpoint.get("text_id") or endpoint["text_id"] != getattr(pair, f"{side}_text_id")
                or not endpoint.get("port_ids") or endpoint.get("competing_ports") or not endpoint.get("wire_touched")
                or validation.get("handle_resolved") is not True or validation.get("reciprocal_ok") is not True
                or validation.get("stale_suspect")):
            return False
    return True


def _part_marker_cross_page_conflicts(context: RuleContext, strip_links) -> list[Issue]:
    """Compare a local component lead against independently admitted source views, in either direction."""
    def local_marker(pair):
        return ((pair.evidence or {}).get("physical_pin_witness") or {}).get("source") == PART_MARKER_CONNECT_METHOD

    local_pairs = [pair for pair in context.pairs if local_marker(pair)
                   and _part_marker_cross_page_counterpart(pair)]
    if not local_pairs:
        return []

    local_by_port = defaultdict(list)
    for pair in local_pairs:
        local_by_port[audit_endpoint_value(pair, "left")].append(pair)
    by_port = defaultdict(list)
    for pair in context.pairs:
        if not _part_marker_cross_page_counterpart(pair):
            continue
        left = audit_endpoint_value(pair, "left")
        right = audit_endpoint_value(pair, "right")
        if not left or not right or left == right:
            continue
        if left in local_by_port:
            by_port[left].append((pair, right))
        if right in local_by_port:
            by_port[right].append((pair, left))

    issues = []
    for port, local_group in local_by_port.items():
        comparisons = {}
        for local in local_group:
            local_destination = audit_endpoint_value(local, "right")
            for other, destination in by_port[port]:
                if other.file_id == local.file_id or other.sheet_id == local.sheet_id:
                    continue
                if (str(local_destination).casefold() == str(destination).casefold()
                        or _values_are_one_terminal_end([local_destination, destination])):
                    continue
                comparisons[local.pair_id] = (local, local_destination)
                comparisons[other.pair_id] = (other, destination)
        if not comparisons:
            continue
        compared_pairs = [pair for pair, _ in comparisons.values()]
        values = sorted({value for _, value in comparisons.values()})
        if _is_strip_recorded_one_end_multi_wire(port, values, strip_links):
            continue
        first = next(pair for pair in local_group if pair.pair_id in comparisons)
        issues.append(context.issue_factory.build(
            "R-CROSS-PAGE-CONFLICT", "high", first,
            f"Device port {port} has different destinations in independently resolved drawing views.",
            title="装置端口跨页对端冲突",
            explanation="本页由元件实例、端口标记和引线确认的对端，与其他页同一装置端口的独立记录不一致。",
            related_pairs=compared_pairs,
            extra={
                "device_port": port,
                "one_to_many_classification": "conflict",
                "conflicting_values": values,
                "sheet_ids": sorted({pair.sheet_id for pair in compared_pairs}),
                "cross_page_comparisons": {pair_id: value for pair_id, (_, value) in comparisons.items()},
            },
        ))
    return issues


def _run_cross_page_conflict(context: RuleContext) -> list[Issue]:
    from dwg_audit.audit.native_component_nets import component_net_issues
    strip_links = _superworks_strip_link_index(context.pairs)
    issues = _part_marker_cross_page_conflicts(context, strip_links)
    issues.extend(_drawn_connector_cross_page_conflicts(context))
    issues.extend(component_net_issues(context))
    schematic_pins = _schematic_device_pin_index(context.pairs)
    scoped_pairs=defaultdict(list)
    for pair in _high_confidence_pairs(context):
        if pair.pair_kind=="table_mapping" and _is_superworks_pair(pair):
            mapping=_table_mapping_evidence(pair)
            key=(audit_endpoint_value(pair, "left"),"superworks_strip_slot",mapping.get("sw_side"),mapping.get("sw_branch"))
        else:
            key=(audit_endpoint_value(pair, "left"),"logical_endpoint")
        scoped_pairs[key].append(pair)
    for key,linked_pairs in scoped_pairs.items():
        left_value=key[0]
        # F3/F4: a same-row short/series span (range endpoint or bridge) is not
        # an independent connection, so it cannot create a cross-page conflict.
        comparison_values = {}
        pin_witnesses = {}
        for pair in linked_pairs:
            if not pair.right_value or _is_terminal_strip_bridge_claim(pair):
                continue
            value = audit_endpoint_value(pair, "right")
            pins = schematic_pins.get(_schematic_port_anchor(pair), {})
            if len(pins) == 1:
                (value, _), witness = next(iter(pins.items()))
                pin_witnesses[pair.pair_id] = witness
            comparison_values[pair.pair_id] = value
        rights = set(comparison_values.values())
        sheet_ids = {pair.sheet_id for pair in linked_pairs}
        if len(rights) > 1 and len(sheet_ids) > 1:
            first = linked_pairs[0]
            # G9: the other ends are one range and its member (1-4Q1D7~8 and 1-4Q1D7).
            if _values_are_one_terminal_end(sorted(rights)):
                continue
            # G8: a terminal strip records this end against every other end
            # (SuperWORKS one-end multi-wire, e.g. KD23 on 1-2QD7 and 1-2QD8).
            if _is_strip_recorded_one_end_multi_wire(left_value, sorted(rights), strip_links):
                continue
            if _is_authoritative_terminal_strip_backplate_attachment_group(linked_pairs):
                continue
            if _is_authoritative_inline_component_cross_diagram_correspondence(linked_pairs):
                continue
            if all(_is_superworks_pair(pair) for pair in linked_pairs) and _is_authoritative_structured_cardinality_group(linked_pairs):
                continue
            if _is_page_local_numeric_three_column_group(linked_pairs, left_value):
                continue
            complete_backplates = all(is_backplate_pair(pair) and global_identity_eligible(pair) for pair in linked_pairs)
            if not complete_backplates and _are_backplate_pairs_in_distinct_explicit_scopes(linked_pairs):
                continue
            if not complete_backplates and _is_backplate_virtual_table_scope_review(linked_pairs):
                table_mappings = [_table_mapping_evidence(pair) for pair in linked_pairs]
                issues.append(
                    context.issue_factory.build(
                        "R-CROSS-PAGE-CONFLICT",
                        "review",
                        first,
                        f"Backplate table endpoint {left_value} maps to multiple scoped terminals across pages.",
                        title="背板表格作用域待复核",
                        explanation=(
                            "同型背板插件表格中的逻辑端在不同背板页或装置作用域下指向不同外部端。"
                            "这通常表示同一表头/行号模板在不同装置实例中复用，应作为作用域待复核，"
                            "不直接按全项目同名端子 critical 冲突处理。"
                        ),
                        recommended_action="核对背板页、插件块名、表头和行号，确认这些表格行是否属于不同装置作用域。",
                        related_pairs=linked_pairs,
                        extra={
                            "conflicting_values": sorted(rights),
                            "sheet_ids": sorted(sheet_ids),
                            "one_to_many_classification": "backplate_table_scope_review",
                            "table_mapping_mode": "backplate_virtual_table",
                            "source_block_names": sorted(
                                {
                                    str(mapping.get("source_block_name"))
                                    for mapping in table_mappings
                                    if mapping.get("source_block_name")
                                }
                            ),
                            "header_prefixes": sorted(
                                {
                                    str(mapping.get("header_prefix"))
                                    for mapping in table_mappings
                                    if mapping.get("header_prefix")
                                }
                            ),
                        },
                    )
                )
                continue
            unresolved, comparable = _cross_page_endpoint_comparisons(
                linked_pairs, comparison_values, pin_witnesses,
            )
            if unresolved and not comparable:
                issues.append(
                    context.issue_factory.build(
                        "R-CROSS-PAGE-CONFLICT", "review", first,
                        f"Confirm the cross-page endpoint identity for {left_value}.",
                        title="跨页对端身份待确认",
                        explanation="同一元件针脚的原理图对端只有针脚号，接线图给出了带装置标识的对端。需核对导线及针脚归属后确认两页是否指向同一端。",
                        recommended_action="核对原理图对端装置、物理针脚及接线图标注。",
                        related_pairs=linked_pairs,
                        extra={
                            "conflicting_values": sorted(rights),
                            "sheet_ids": sorted(sheet_ids),
                            "one_to_many_classification": "cross_view_endpoint_identity_review",
                            "unresolved_endpoint_pair_ids": sorted(unresolved),
                        },
                    )
                )
                continue
            if unresolved:
                rights = {comparison_values[pair_id] for pair_id in comparable}
                first = next(pair for pair in linked_pairs if pair.pair_id in comparable)
            issues.append(
                context.issue_factory.build(
                    "R-CROSS-PAGE-CONFLICT",
                    "high",
                    first,
                    f"Left value {left_value} maps to multiple right values across pages.",
                    title="跨页配对冲突",
                    explanation="同一左侧数字在不同页映射到了不同右侧数字，存在跨页一致性冲突。",
                    recommended_action="核对相关页的引用关系、页号和重复配对来源。",
                    related_pairs=linked_pairs,
                    extra={
                        "conflicting_values": sorted(rights),
                        "sheet_ids": sorted(sheet_ids),
                        "one_to_many_classification": "conflict",
                        **({"unresolved_endpoint_pair_ids": sorted(unresolved)} if unresolved else {}),
                        **({"endpoint_identity_witnesses": pin_witnesses} if pin_witnesses else {}),
                    },
                )
            )
    return issues


def _drawn_connector_cross_page_conflicts(context: RuleContext) -> list[Issue]:
    from dwg_audit.audit.drawn_connector_identity import comparable_drawn_connector_pairs

    by_contact = defaultdict(lambda: defaultdict(list))
    for pair in comparable_drawn_connector_pairs(context.pairs):
        sheet = context.sheet_map.get(pair.sheet_id)
        if sheet is None or sheet.file_id != pair.file_id or not sheet.sheet_no:
            continue
        page_no = str(sheet.sheet_no).strip()
        scope = pair.file_id, pair.sheet_id, page_no.lstrip("0") if page_no.isascii() and page_no.isdecimal() else page_no
        owner = tuple(pair.evidence["connector_identity"]["device_owner"])
        wire = pair.evidence["wire_path"]
        for side, opposite, end in (("left", "right", "start_contact"), ("right", "left", "end_contact")):
            role = wire[end].get("contact_side")
            # Only the outer end of a numbered row defines the same physical
            # radial contact in different views. The circle's other sides
            # may depict an independent connection on the same pin.
            if role in {"row_start", "row_end"}:
                identity = audit_endpoint_value(pair, side)
                by_contact[owner, identity, role][scope].append((audit_endpoint_value(pair, opposite), pair))

    issues = []
    for (owner, identity, role), by_page in by_contact.items():
        if any(len(claims) != 1 for claims in by_page.values()):
            continue
        conflicting = {}
        views = [(scope, claims[0]) for scope, claims in by_page.items()]
        for index, (scope, (opposite, pair)) in enumerate(views):
            for other_scope, (other_opposite, other_pair) in views[index + 1:]:
                if opposite != other_opposite and all(a != b for a, b in zip(scope, other_scope, strict=True)):
                    conflicting[pair.pair_id] = opposite, pair
                    conflicting[other_pair.pair_id] = other_opposite, other_pair
        if conflicting:
            linked = [pair for _, pair in conflicting.values()]
            issues.append(context.issue_factory.build(
                "R-CROSS-PAGE-CONFLICT", "high", linked[0],
                f"Connector contact {identity} connects to different pins in the device wiring views.",
                title="插接件内部接线跨页冲突",
                explanation="两张图纸已核对为同一装置，其同一排端针脚的接触位置接到了不同针脚。",
                recommended_action="核对两张接线图标出的针脚号和对应导线。",
                related_pairs=linked,
                extra={"connector_contact": identity, "contact_side": role, "connector_device_owner": list(owner),
                       "one_to_many_classification": "conflict",
                       "conflicting_values": sorted({value for value, _ in conflicting.values()}),
                       "connector_witnesses": {pair.pair_id: {
                           "connector_identity": pair.evidence["connector_identity"],
                           "wire_path": pair.evidence["wire_path"],
                       } for pair in linked}},
            ))
    return issues


def _run_semantic_mapping_conflict(context: RuleContext) -> list[Issue]:
    by_terminal_sheet: dict[str, dict[str, dict[str, object]]] = defaultdict(dict)
    for pair in context.pairs:
        if getattr(pair, "pair_kind", "ordinary_pair") != "semantic_mapping":
            continue
        terminal_value = _semantic_mapping_terminal_value(pair)
        if not terminal_value:
            continue
        terminal_scope_key = _semantic_mapping_terminal_scope_key(pair, terminal_value)
        endpoints = _normalized_semantic_endpoints(pair)
        if len(endpoints) != 1:
            continue
        sheet_entry = by_terminal_sheet[terminal_scope_key].setdefault(
            pair.sheet_id,
            {"targets": set(), "pairs": [], "terminal_values": set()},
        )
        sheet_entry["targets"].update(endpoints)
        sheet_entry["pairs"].append(pair)
        sheet_entry["terminal_values"].add(terminal_value)

    issues: list[Issue] = []
    for terminal_scope_key, sheet_entries in by_terminal_sheet.items():
        stable_entries = {
            sheet_id: entry
            for sheet_id, entry in sheet_entries.items()
            if len(entry["targets"]) == 1
        }
        if len(stable_entries) <= 1:
            continue

        endpoint_by_sheet = {
            sheet_id: next(iter(entry["targets"]))
            for sheet_id, entry in stable_entries.items()
        }
        distinct_endpoints = sorted(set(endpoint_by_sheet.values()))
        if len(distinct_endpoints) <= 1:
            continue

        ordered_sheet_entries = sorted(
            stable_entries.items(),
            key=lambda item: (
                _sheet_order_key(context.sheet_map.get(item[0])),
                item[0],
            ),
        )
        primary_sheet_id, primary_entry = ordered_sheet_entries[0]
        primary_pair = _semantic_conflict_primary_pair(primary_entry["pairs"])
        terminal_values = sorted(
            {
                str(value)
                for _, entry in ordered_sheet_entries
                for value in entry.get("terminal_values", set())
                if value
            }
        )
        terminal_value = terminal_values[0] if len(terminal_values) == 1 else terminal_scope_key

        related_pairs: list[Pair] = []
        for _, entry in ordered_sheet_entries:
            related_pairs.extend(entry["pairs"])

        issues.append(
            context.issue_factory.build(
                "R-SEMANTIC-MAPPING-CONFLICT",
                "review",
                primary_pair,
                f"Terminal value {terminal_value} maps to different semantic endpoints across sheets.",
                title="端子-语义映射冲突",
                explanation="同一端子号在不同图页被稳定映射到不同的语义端，存在 terminal-to-semantic consistency 风险。",
                recommended_action="优先复核相关端子页的语义行、端子列和跨页引用，确认这些 semantic endpoint 是否本应一致。",
                related_pairs=related_pairs,
                extra={
                    "terminal_value": terminal_value,
                    "terminal_scope_key": terminal_scope_key,
                    "semantic_targets": {
                        sheet_id: endpoint_by_sheet[sheet_id]
                        for sheet_id, _ in ordered_sheet_entries
                    },
                    "conflicting_values": distinct_endpoints,
                    "semantic_conflict_kind": "cross_sheet_semantic_endpoint_mismatch",
                },
            )
        )
    return issues


def _is_terminal_strip_bridge_claim(pair: Pair) -> bool:
    """Same-row terminal short/series bridge, from either producer (F4)."""
    evidence = pair.evidence or {}
    if getattr(pair, "pair_kind", "") == "bridge_mapping":
        return True
    if evidence.get("semantic_kind") == "terminal_bridge_mapping" or evidence.get("bridge_mapping_kind"):
        return True
    if evidence.get("terminal_short_bridge") or evidence.get("series_chain"):
        return True
    # K3: a terminal-strip connection text that starts with "&" is a jumper to
    # the adjacent strip. The same terminal is joined across strips, so it is a
    # series bridge, not an independent competing wire.
    if evidence.get("strip_connection_jumper") is True:
        return True
    # A wire between two strips that the port reader named uses an unknown side of
    # each terminal, so it cannot compete with what is connected to the other side.
    if evidence.get("terminal_side_unverified") is True:
        return True
    # G7: a cross-strip wire that the terminal-strip tables corroborate is one
    # terminal-to-terminal connection, not an independent competing value.
    # An uncorroborated cross-strip link stays an ordinary pair.
    if evidence.get("terminal_cross_strip_link") and evidence.get("strip_corroborated") is True:
        return True
    if (evidence.get("table_mapping") or {}).get("same_strip_destination"):
        return True
    # F4: a terminal-range endpoint (e.g. 1QD39~40) is a same-row short/series
    # span, so it is never an ordinary terminal mapping.
    return _is_terminal_range_endpoint(pair.left_value) or _is_terminal_range_endpoint(pair.right_value)


def _superworks_strip_link_index(pairs: list[Pair]) -> set[frozenset[str]]:
    """Identity pairs that one SuperWORKS terminal-strip row records as connected.

    A strip row relates its logical terminal (pair.left_value) with the value
    wired to it (pair.right_value), on either side or branch of the strip.
    """
    links: set[frozenset[str]] = set()
    for pair in pairs:
        if pair.pair_kind != "table_mapping" or pair.status != "pass" or not _is_superworks_pair(pair):
            continue
        if not pair.left_value or not pair.right_value:
            continue
        first = _terminal_endpoint_identity(pair.left_value)
        second = _terminal_endpoint_identity(pair.right_value)
        if first and second and first != second:
            links.add(frozenset({first, second}))
    return links


def _is_strip_recorded_one_end_multi_wire(
    shared_value: str,
    other_values: list[str],
    strip_links: set[frozenset[str]],
) -> bool:
    """G8: one terminal feeding several other ends, each recorded by a terminal strip.

    The shared end is a legal one-end-to-many-wires junction when the terminal
    strip itself records the shared end against every other end of the group.
    """
    shared_id = _terminal_endpoint_identity(shared_value)
    other_ids = {_terminal_endpoint_identity(value) for value in other_values}
    other_ids.discard("")
    if not shared_id or len(other_ids) < 2 or shared_id in other_ids:
        return False
    return all(frozenset({shared_id, other_id}) in strip_links for other_id in other_ids)


_LEGACY_TABLE_VIEWS = {
    "terminal_header_table": "terminal_strip",
    "backplate_virtual_table": "backplate",
    "numeric_three_column": "numeric_table",
}
# XDATA style marking a terminal-strip connection to an internal component.
_INTERNAL_STRIP_ENDPOINT_STYLE = "端子排内接元件"


def _pair_view_identity(pair: Pair) -> tuple[str, str, str] | None:
    """The (view, view_key, scope_key) a structured pair uses to describe its view (F3).

    SuperWORKS pairs carry an explicit ``view_scope`` record; legacy structured
    mappings reuse the same view vocabulary so both producers hit the same
    cross-view exemption instead of a blanket SuperWORKS exemption.
    """

    evidence = pair.evidence or {}
    file_id = str(pair.file_id or "")
    sheet_id = str(pair.sheet_id or "")
    if not file_id or not sheet_id:
        return None
    if _is_superworks_pair(pair):
        scope = evidence.get("view_scope")
        if not isinstance(scope, dict) or str(scope.get("source") or "") != "superworks":
            return None
        if not all(str(scope.get(key) or "").strip() for key in ("view", "view_key", "scope_key", "record_id")):
            return None
        return str(scope["view"]), str(scope["view_key"]), str(scope["scope_key"])
    if pair.pair_kind == "table_mapping" and _is_authoritative_table_mapping_group([pair]):
        mapping = _table_mapping_evidence(pair)
        view = _LEGACY_TABLE_VIEWS.get(str(mapping.get("mapping_mode") or ""))
        record = str(mapping.get("middle_text_id") or mapping.get("row_number") or "")
        if not view or not record:
            return None
        return view, f"{file_id}:{sheet_id}:{view}", f"{file_id}:{sheet_id}:{record}"
    if pair.pair_kind == "component_mapping" and _is_authoritative_component_mapping_pair(pair):
        submode = str(evidence.get("component_submode") or "")
        body = str(evidence.get("component_body") or "")
        port = str(evidence.get("component_port") or "")
        if not submode or not body or not port:
            return None
        view = "component_diagram" if submode in _COMPONENT_DIAGRAM_SUBMODES else "schematic"
        return view, f"{file_id}:{sheet_id}:{view}", f"{file_id}:{sheet_id}:{body}:{port}"
    return None


def _is_authoritative_cross_view_group(
    linked_pairs: list[Pair],
    *,
    shared_value: object,
    shared_side: str,
) -> bool:
    """One connection described once per view is neither duplicate nor many-to-one (F3).

    Accepted only when every claim is a complete high-confidence structured
    claim with its own view/scope identity, the views come from at least two
    different diagram categories and every view/scope is distinct, at least one
    claim is an authoritative structured mapping, and the same ordered
    connection is repeated across two different views.  A bare (non-anchored)
    SuperWORKS wire claim, or two rows of the same diagram category, therefore
    still produces the original issue.
    """

    if len(linked_pairs) < 2 or not str(shared_value or ""):
        return False
    shared = str(shared_value)
    views: set[str] = set()
    view_keys: set[str] = set()
    scope_keys: set[str] = set()
    anchored = 0
    connection_counts: dict[tuple[str, str], set[str]] = defaultdict(set)
    for pair in linked_pairs:
        if pair.status != "pass" or not _is_native_finite_number(pair.confidence) or pair.confidence < 0.95:
            return False
        other_side = "left" if shared_side == "right" else "right"
        if str(getattr(pair, f"{shared_side}_value") or "") != shared:
            return False
        other = str(getattr(pair, f"{other_side}_value") or "")
        if not other or _terminal_endpoint_identity(other) == _terminal_endpoint_identity(shared):
            return False
        identity = _pair_view_identity(pair)
        if identity is None:
            return False
        view, view_key, scope_key = identity
        views.add(view)
        view_keys.add(view_key)
        scope_keys.add(scope_key)
        if _superworks_structured_source_kind(pair) is not None or _is_authoritative_table_mapping_group([pair]) \
                or _is_authoritative_component_mapping_pair(pair):
            anchored += 1
        connection_counts[(str(pair.left_value or ""), str(pair.right_value or ""))].add(view_key)
    if len(views) < 2:
        return False
    if len(view_keys) != len(linked_pairs) or len(scope_keys) != len(linked_pairs):
        return False
    if anchored < 1:
        return False
    # A cross-view convergence must actually repeat one connection in two views.
    return any(len(view_set) > 1 for view_set in connection_counts.values())


def _run_table_mapping_source_conflict(context: RuleContext) -> list[Issue]:
    grouped: dict[str, dict[str, list[Pair]]] = defaultdict(lambda: {"table_mapping": [], "ordinary_pair": []})
    for pair in _high_confidence_pairs(context):
        if not pair.left_value or not pair.right_value:
            continue
        source_kind = _table_mapping_source_kind(pair)
        if source_kind not in {"table_mapping", "ordinary_pair"}:
            continue
        if _is_terminal_strip_bridge_claim(pair):
            # A same-row short or series bridge is never an ordinary terminal
            # mapping, so it cannot be compared against the strip declaration.
            continue
        grouped[audit_endpoint_value(pair, "left")][source_kind].append(pair)

    issues: list[Issue] = []
    for left_value, source_pairs in grouped.items():
        table_pairs = source_pairs["table_mapping"]
        ordinary_pairs = source_pairs["ordinary_pair"]
        if not table_pairs or not ordinary_pairs:
            continue
        if not any(pair.right_value for pair in ordinary_pairs):
            continue
        by_slot=defaultdict(list)
        for pair in table_pairs:
            mapping=_table_mapping_evidence(pair)
            sw=pair.evidence.get("superworks") or {}
            if sw.get("source")=="superworks":
                slot=(str(mapping.get("scope_key") or ""),str(mapping.get("sw_side") or ""),str(mapping.get("sw_branch") or ""))
            else:
                slot=("legacy", "", "")
            by_slot[slot].append(pair)
        sw_slots=[slot for slot in by_slot if slot[0]!="legacy"]
        for slot,slot_pairs in by_slot.items():
            table_values={pair.right_value for pair in slot_pairs if pair.right_value}
            slot_ordinary_pairs=ordinary_pairs
            if slot[0]!="legacy":
                slot_mapping=_table_mapping_evidence(slot_pairs[0])
                if str(slot_mapping.get("endpoint_style") or "")==_INTERNAL_STRIP_ENDPOINT_STYLE:
                    # F4: an internal strip-component connection is a different
                    # physical side from an external schematic connection, so it
                    # can only be compared against internal ordinary pairs.
                    expected_categories={"内部元件","线圈","接插件"}
                else:
                    expected_categories={"端子","装置端子"} if slot[1]=="left" else {"内部元件","线圈","接插件"}
                slot_ordinary_pairs=[pair for pair in ordinary_pairs
                    if _sw_other_endpoint_category(pair,left_value) in expected_categories]
                # A legacy ordinary pair has no SW endpoint category, and cannot
                # establish which side of the terminal strip it should validate.
                if not slot_ordinary_pairs:
                    continue
            ordinary_values={pair.right_value for pair in slot_ordinary_pairs if pair.right_value}
            if not table_values or not ordinary_values or table_values & ordinary_values:
                continue
            # A schematic connection has no strip-side/parallel-branch identity.
            # When several independent SW branches exist, a mismatch cannot be
            # assigned to one branch without guessing, so preserve it as comparable
            # only after an exact side/branch relation is available.
            if slot[0]!="legacy":
                side=slot[1]
                mapping=_table_mapping_evidence(slot_pairs[0])
                branch=slot[2]
                same_side_slots=[key for key in sw_slots if key[0]==slot[0] and key[1]==side]
                if len(same_side_slots)>1:
                    continue
            else:
                side=branch=""
                mapping={}
            related_pairs=sorted([*slot_pairs,*slot_ordinary_pairs],key=lambda pair:(_sheet_order_key(pair),pair.pair_id))
            primary_pair=sorted(slot_pairs,key=lambda pair:(_sheet_order_key(pair),pair.pair_id))[0]
            issues.append(context.issue_factory.build(
                "R-TABLE-MAPPING-SOURCE-CONFLICT","major",primary_pair,
                f"Table mapping for left value {left_value} conflicts with ordinary terminal mapping.",
                title="表格映射与图内配对不一致",
                explanation="同一端子表行的对应接线侧与图内配对指向不同对象；并接分支和不同侧别按独立槽位核验。",
                recommended_action="核对端子排表头、行号、侧别、并接分支及原理图物理端点。",
                related_pairs=related_pairs,
                extra={"source_conflict_kind":"table_mapping_vs_ordinary_pair","table_mapping_values":sorted(table_values),
                    "ordinary_pair_values":sorted(ordinary_values),"conflicting_values":sorted(table_values|ordinary_values),
                    "table_sheet_ids":sorted({pair.sheet_id for pair in slot_pairs}),
                    "ordinary_sheet_ids":sorted({pair.sheet_id for pair in slot_ordinary_pairs}),
                    "strip_side":side,"strip_branch":branch,"strip_scope_key":mapping.get("scope_key"),
                    "source_pair_counts":{"table_mapping":len(slot_pairs),"ordinary_pair":len(slot_ordinary_pairs)}}))
    return issues


def _run_one_to_many(context: RuleContext) -> list[Issue]:
    from dwg_audit.audit.native_branches import is_verified_native_branch

    issues: list[Issue] = []
    graph, left_to_pairs, _ = _graph_maps(_high_confidence_pairs(context))
    branch_allowlist = _one_to_many_branch_left_values(context.config)
    for left_value, rights in graph.left_to_rights.items():
        linked_pairs = left_to_pairs[left_value]
        if len(rights) <= 1:
            continue

        sheet_ids = {pair.sheet_id for pair in linked_pairs}
        if len(sheet_ids) > 1:
            continue

        first = linked_pairs[0]
        if is_verified_native_branch(linked_pairs) or _is_authoritative_structured_cardinality_group(linked_pairs):
            # A complete backplate table row is already a machine-extracted
            # structured fact. Repeated scoped rows may intentionally fan out;
            # graph-shape rules must not reinterpret that evidence as an
            # ordinary wire ambiguity. Source conflicts remain covered by the
            # dedicated table-vs-ordinary rule.
            continue
        backplate_scope_info = _backplate_virtual_table_same_sheet_scope_info(linked_pairs)
        if _is_authoritative_cross_view_group(linked_pairs, shared_value=left_value, shared_side="left"):
            # The same source endpoint described once per view fans out to the
            # other views' own targets; that is not an ordinary one-to-many.
            continue
        if backplate_scope_info is not None:
            issues.append(
                context.issue_factory.build(
                    "R-ONE-TO-MANY",
                    "review",
                    pair=first,
                    message=f"Backplate table endpoint {left_value} maps to multiple scoped terminals on the same sheet.",
                    title="背板表格同页作用域待复核",
                    explanation=(
                        "同页背板虚拟表格中，同一表头行号在不同表格区域或装置作用域下指向多个外部端。"
                        "这通常表示同一插件/表头模板在同一背板页内分区复用，应按背板表格作用域复核，"
                        "不直接按普通端子一对多解释。"
                    ),
                    recommended_action="核对背板页、插件块名、表头文本、行号和表格区域，确认这些端点是否属于不同背板表格作用域。",
                    related_pairs=linked_pairs,
                    extra={
                        "conflicting_values": sorted(rights),
                        "sheet_ids": sorted(sheet_ids),
                        "one_to_many_classification": "backplate_table_same_sheet_scope_review",
                        **backplate_scope_info,
                    },
                )
            )
            continue

        terminal_header_info = _terminal_header_table_multi_endpoint_info(linked_pairs)
        if terminal_header_info is not None:
            # Same-row left+right dual endpoints are normal terminal-sheet facts
            # (e.g. 1UD-1 → 1n2001 and 1UD-1 → 1ZKK1-2). Keep both table_mapping
            # pairs; do not raise cardinality issues for that pattern.
            if _is_terminal_header_dual_endpoint_normal(terminal_header_info):
                continue
            # Same-side multi-endpoint remains soft review only (geometry ambiguous).
            issues.append(
                context.issue_factory.build(
                    "R-ONE-TO-MANY",
                    "review",
                    pair=first,
                    message=f"Terminal header table logical endpoint {left_value} maps to multiple terminal endpoints on the same row.",
                    title="端子表多端点行映射待复核",
                    explanation="同页 terminal_header_table 表格映射中，同一表头逻辑端在同一侧列关联多个端子文本，几何位置不够明确，需要按表格行复核。",
                    recommended_action="核对端子表表头、行号、端子列和端子文本坐标，确认这些端点是否属于同一表格行的多端映射。",
                    related_pairs=linked_pairs,
                    extra={
                        "conflicting_values": sorted(rights),
                        "sheet_ids": sorted(sheet_ids),
                        "one_to_many_classification": "terminal_header_table_multi_endpoint_review",
                        **terminal_header_info,
                    },
                )
            )
            continue

        split_endpoint_info = _strip_two_port_component_split_endpoint_info(linked_pairs)
        if split_endpoint_info is not None:
            if _is_geometry_owned_accessory_component_group(linked_pairs, context.pairs):
                continue
            issues.append(
                context.issue_factory.build(
                    "R-ONE-TO-MANY",
                    "review",
                    pair=first,
                    message=f"Left value {left_value} maps to multiple endpoints split from the same component text.",
                    title="组件逗号端点拆分待复核",
                    explanation=(
                        "同页 strip_two_port_component 组件映射中，同一组件端子关联的多个邻接端来自逗号分隔文本拆分。"
                        "这通常表示同一标注文本内列出了多个邻接端，应按组件端口和原始文本一起复核。"
                    ),
                    recommended_action="核对组件本体、端口、原始逗号文本和拆分端点，确认这些拆分端是否都属于同一组件邻接关系。",
                    related_pairs=linked_pairs,
                    extra={
                        "conflicting_values": sorted(rights),
                        "sheet_ids": sorted(sheet_ids),
                        "one_to_many_classification": "component_split_endpoint_group_review",
                        **split_endpoint_info,
                    },
                )
            )
            continue

        if _is_same_sheet_strip_two_port_component_mapping(linked_pairs):
            issues.append(
                context.issue_factory.build(
                    "R-ONE-TO-MANY",
                    "review",
                    pair=first,
                    message=f"Left value {left_value} maps to multiple strip two-port component endpoints on the same page.",
                    title="组件端子分支映射待复核",
                    explanation="同页 strip_two_port_component 组件映射中，同一组件端子关联多个邻接端点，更可能表示组件分支/邻接关系，需要按组件上下文复核。",
                    recommended_action="核对组件本体、端子标注和相邻连接关系，确认这些端点是否属于同一组件分支映射。",
                    related_pairs=linked_pairs,
                    extra={
                        "conflicting_values": sorted(rights),
                        "sheet_ids": sorted(sheet_ids),
                        "one_to_many_classification": "component_branch_review",
                        "component_submode": "strip_two_port_component",
                    },
                )
            )
            continue

        if left_value in branch_allowlist:
            issues.append(
                context.issue_factory.build(
                    "R-ONE-TO-MANY",
                    "low",
                    pair=first,
                    message=f"Left value {left_value} fans out to multiple right values under an allowed branch rule.",
                    title="一对多合法分支",
                    explanation="该左值命中了项目允许的一对多配置，作为结构现象保留可见，但默认不记为错误。",
                    recommended_action="若该左值不应再允许分支，请移除项目配置并重新复核相关配对。",
                    related_pairs=linked_pairs,
                    extra={
                        "conflicting_values": sorted(rights),
                        "sheet_ids": sorted(sheet_ids),
                        "one_to_many_classification": "branch",
                    },
                )
            )
            continue

        issues.append(
            context.issue_factory.build(
                "R-ONE-TO-MANY",
                "review",
                pair=first,
                message=f"Left value {left_value} maps to multiple right values and requires review.",
                title="一对多待复核",
                explanation="同一左值对应多个右值，但当前缺少足够证据判定为合法分支或明确冲突，默认保守进入 review。",
                recommended_action="人工核对相关页上下文、反向引用和项目允许分支规则，再决定是否升级为 branch 或 conflict。",
                related_pairs=linked_pairs,
                extra={
                    "conflicting_values": sorted(rights),
                    "sheet_ids": sorted(sheet_ids),
                    "one_to_many_classification": "review",
                },
            )
        )
    return issues


def _is_ground_network_endpoint(value: str | None) -> bool:
    """True when a terminal endpoint names the public-ground network (GND).

    The name identity is the one used by the schematic ground semantic endpoints
    (candidates.GROUND_NETWORK_NAME_PATTERN). The SuperWORKS symbol category
    (LD_SYMB2_SPECIAL=接地) is not attached to terminal-strip table endpoints, so the
    name is the only available signal for these pairs. The exemption is keyed on the
    shared endpoint only; it never judges the individual left ends.
    """
    return bool(value) and GROUND_NETWORK_NAME_PATTERN.fullmatch(str(value).strip()) is not None


def _is_many_to_one_structured_exemption(
    linked_pairs: list[Pair],
    context: RuleContext,
    right_value: str,
    schematic_failures: dict[str, dict],
) -> bool:
    """Structured exemptions that turn one shared right endpoint into a legal junction.

    The sequence is shared by the full group and by its non-bridge subgroup (G6);
    it only ever removes findings, never adds one.
    """
    from dwg_audit.audit.native_branches import _endpoint_key, is_verified_native_reciprocal_branch

    def schematic_net(pair, expected):
        if context.native_branch_nets is None:
            return None
        decision = context.native_branch_nets.compare(
            pair, expected, context.pairs, key=_endpoint_key, range_members=_terminal_range_members,
        )
        if decision is None:
            return None
        if decision["reason"] is None:
            return True
        schematic_failures[decision["record_id"]] = decision
        return False

    if is_verified_native_reciprocal_branch(
        linked_pairs, context.pairs, right_value,
        authoritative_table=_is_authoritative_table_mapping_group,
        schematic_net=schematic_net,
    ):
        return True
    if schematic_failures:
        return False
    if is_cross_view_terminal_series_chain(linked_pairs):
        # Producer-owned series junction (wire -> terminal -> component
        # port); the chain auditor owns this group and records it in
        # series_chains.json, so it is not a many-to-one conflict.
        return True
    if _is_page_local_numeric_three_column_many_to_one_group(
        linked_pairs,
        right_value,
    ):
        return True
    if _is_authoritative_cross_view_group(linked_pairs, shared_value=right_value, shared_side="right"):
        # One shared endpoint described once per view (schematic,
        # terminal strip, component/backplate diagram) is a legitimate
        # convergence, not a many-to-one conflict.
        return True
    if _is_authoritative_structured_cardinality_group(linked_pairs):
        return True
    if _is_authoritative_component_table_cross_diagram_endpoint_group(
        linked_pairs,
        context.pairs,
        shared_value=right_value,
    ):
        return True
    if _is_authoritative_terminal_header_reciprocal_chain_group(
        linked_pairs,
        context.pairs,
        right_value,
    ):
        return True
    if _is_authoritative_terminal_header_reciprocal_physical_cluster_group(
        linked_pairs,
        context.pairs,
        right_value,
    ):
        return True
    return _is_distinct_xjdz_instance_pin_group(linked_pairs)


def _attach_native_branch_failures(issue: Issue, failures: dict[str, dict], context: RuleContext) -> None:
    if not failures:
        return
    issue.evidence["native_branch_net_failures"] = list(failures.values())
    issue.explanation += "原理图的多端接线记录与实画连通或核验后的去向不一致。"
    issue.recommended_action = (issue.recommended_action or "") + "查看原理图标出的端口与导线接点。"
    for failure in failures.values():
        sheet_id = failure["sheet_id"]
        sheet = context.sheet_map.get(sheet_id)
        if sheet_id not in issue.sheet_ids:
            issue.sheet_ids.append(sheet_id)
        for port in failure["problem_ports"]:
            issue.evidence_refs.append({
                "kind": "native_resolution", "sheet_id": sheet_id, "file_id": failure["file_id"],
                "filename": sheet.filename if sheet else None, "sheet_no": sheet.sheet_no if sheet else None,
                "sheet_title": sheet.sheet_title if sheet else None, "sheet_order": sheet.sheet_order if sheet else None,
                "left": {"value": port["endpoint_identity"], "ports": [{
                    "port_id": port["record_id"], "endpoint_identity": port["endpoint_identity"],
                    "start": [port["start_x"], port["start_y"]], "end": [port["end_x"], port["end_y"]],
                }]},
            })
    issue.sheet_ids.sort()


def _run_many_to_one(context: RuleContext) -> list[Issue]:
    issues: list[Issue] = []
    high_confidence_pairs = _high_confidence_pairs(context)
    graph, _, right_to_pairs = _graph_maps(high_confidence_pairs)
    row_index = _terminal_row_side_index(high_confidence_pairs)
    pin_index = _pin_alias_index(context.pairs)
    failures_by_endpoint: dict[str, dict[str, dict]] = {}
    for right_value, lefts in graph.right_to_lefts.items():
        linked_pairs = right_to_pairs[right_value]
        if len(lefts) > 1:
            first = linked_pairs[0]
            # F3/F4: a terminal-range endpoint is a same-row short/series span,
            # not an independent connection, so it never creates a many-to-one.
            # G5: terminals spanned by a range value (7QD9~10 covers 7QD9) are the
            # same short/series span and are not counted either; K2 extends the
            # coverage from bridge claims to every pair's range value.
            # L-16 R1: a 上接 continuation endpoint is compared by the terminal it names.
            effective_lefts = {
                _pair_endpoint_identity(pair, pair.left_value)
                for pair in linked_pairs
                if not _is_terminal_strip_bridge_claim(pair)
            } - _bridge_covered_terminal_identities(linked_pairs)
            if len(effective_lefts) <= 1:
                continue
            # L-16b Y3-a: names of one physical pin (same sheet, same right text id,
            # table record + component record) are one left end.
            alias_roots = _same_pin_alias_roots(effective_lefts, right_value, pin_index)
            if len(set(alias_roots.values())) <= 1:
                continue
            # L-16 R2/R3: the two wires on the two sides of one terminal-header row
            # (range ends explained by their members) are one terminal, not a conflict.
            if _is_terminal_row_junction_group(
                effective_lefts,
                _range_member_identities_by_end(linked_pairs),
                right_value,
                row_index,
            ):
                continue
            # L-16b Y3-b: a pass-through terminal with its device side and its external
            # wire as its only two left ends is a normal two-sided connection.
            if _is_two_sided_terminal_passthrough_group(linked_pairs, right_value, alias_roots):
                continue
            # Z-6 m2o: every left end is on the same net as the shared terminal
            # (a row-side partner, a SW direct terminal line, or a same-pin alias).
            if _is_net_explained_many_to_one_group(
                effective_lefts,
                right_value,
                context.pairs,
                pin_index,
                row_index,
            ):
                continue
            schematic_failures = failures_by_endpoint.setdefault(right_value, {})
            if _is_many_to_one_structured_exemption(linked_pairs, context, right_value, schematic_failures):
                continue
            # G6: bridge claims are not independent connections; when the full
            # group has no structured exemption, judge the non-bridge subgroup
            # with the same sequence (only ever adds exemptions).
            non_bridge_pairs = [pair for pair in linked_pairs if not _is_terminal_strip_bridge_claim(pair)]
            if (
                not schematic_failures
                and 2 <= len(non_bridge_pairs) < len(linked_pairs)
                and _is_many_to_one_structured_exemption(non_bridge_pairs, context, right_value, schematic_failures)
            ):
                continue
            # G-1: a shared public-ground network endpoint (GND) is one common-ground net
            # across terminal strips and devices; it is legal and is not reported as many-to-one.
            if _is_ground_network_endpoint(right_value):
                continue
            terminal_header_info = _terminal_header_table_shared_endpoint_info(
                linked_pairs,
                right_value,
            )
            if terminal_header_info is not None:
                # Same physical terminal text (shared text_id/coords) claimed by
                # neighboring header rows is normal adjacent-column bridging on
                # terminal sheets (e.g. right of 1I16D3 and left of 1XD14 both
                # bind 1n102). Keep both table_mapping facts; not a conflict.
                if _is_terminal_header_shared_endpoint_normal(terminal_header_info):
                    continue
                sheet_ids = {pair.sheet_id for pair in linked_pairs}
                issues.append(
                    context.issue_factory.build(
                        "R-MANY-TO-ONE",
                        "review",
                        pair=first,
                        message=f"Terminal header table endpoint {right_value} is shared by multiple logical header rows.",
                        title="端子表共享端点待复核",
                        explanation="同页 terminal_header_table 表格映射中，多个表头逻辑端共享同一个端子文本，更可能是端子表跨列/跨表头的共享端点语义，需要按表格行列复核。",
                        recommended_action="核对相关表头、行号和共享端子文本坐标，确认这些逻辑端是否共同引用同一个端子列文本。",
                        related_pairs=linked_pairs,
                        extra={
                            "conflicting_values": sorted(lefts),
                            "sheet_ids": sorted(sheet_ids),
                            "many_to_one_classification": "terminal_header_table_shared_endpoint_review",
                            **terminal_header_info,
                        },
                    )
                )
                continue

            split_endpoint_info = _strip_two_port_component_split_endpoint_info(
                linked_pairs,
                require_same_sheet=False,
                shared_value=right_value,
            )
            if split_endpoint_info is not None:
                if _is_geometry_owned_accessory_component_group(linked_pairs, context.pairs):
                    continue
                sheet_ids = {pair.sheet_id for pair in linked_pairs}
                issues.append(
                    context.issue_factory.build(
                        "R-MANY-TO-ONE",
                        "review",
                        pair=first,
                        message=f"Right value {right_value} is referenced by multiple component endpoints from comma-split text groups.",
                        title="组件逗号端点邻接待复核",
                        explanation=(
                            "同页 strip_two_port_component 组件映射中，共享邻接端来自一个或多个逗号分隔端点组。"
                            "这更像组件链路中的拆分端点邻接关系，需要按原始文本组和组件端口复核。"
                        ),
                        recommended_action="核对共享端点、逗号原始文本、组件本体和端口序号，确认这些入口是否属于同一组件链路邻接。",
                        related_pairs=linked_pairs,
                        extra={
                            "conflicting_values": sorted(lefts),
                            "sheet_ids": sorted(sheet_ids),
                            "many_to_one_classification": "component_split_endpoint_group_review",
                            **split_endpoint_info,
                        },
                    )
                )
                continue

            if _is_same_sheet_strip_two_port_component_mapping(linked_pairs):
                sheet_ids = {pair.sheet_id for pair in linked_pairs}
                issues.append(
                    context.issue_factory.build(
                        "R-MANY-TO-ONE",
                        "review",
                        pair=first,
                        message=f"Right value {right_value} receives multiple strip two-port component endpoints on the same page.",
                        title="组件端子多入口映射待复核",
                        explanation="同页 strip_two_port_component 组件映射中，多个组件端子指向同一邻接端点，可能是组件端子多入口/邻接映射，需要按组件上下文复核。",
                        recommended_action="核对组件本体、端子标注和相邻连接关系，确认这些入口是否属于同一组件邻接映射。",
                        related_pairs=linked_pairs,
                        extra={
                            "conflicting_values": sorted(lefts),
                            "sheet_ids": sorted(sheet_ids),
                            "many_to_one_classification": "component_branch_review",
                            "component_submode": "strip_two_port_component",
                        },
                    )
                )
                continue

            structured_scope_info = _structured_mapping_shared_endpoint_scope_info(
                linked_pairs,
                shared_value=right_value,
            )
            if structured_scope_info is not None:
                sheet_ids = {pair.sheet_id for pair in linked_pairs}
                issue_text = _structured_mapping_shared_endpoint_issue_text(
                    right_value,
                    structured_scope_info,
                )
                issues.append(
                    context.issue_factory.build(
                        "R-MANY-TO-ONE",
                        "review",
                        pair=first,
                        message=issue_text["message"],
                        title=issue_text["title"],
                        explanation=issue_text["explanation"],
                        recommended_action=issue_text["recommended_action"],
                        related_pairs=linked_pairs,
                        extra={
                            "conflicting_values": sorted(lefts),
                            "sheet_ids": sorted(sheet_ids),
                            "many_to_one_classification": "backplate_structured_shared_endpoint_review",
                            **structured_scope_info,
                        },
                    )
                )
                continue

            issues.append(
                context.issue_factory.build(
                    "R-MANY-TO-ONE",
                    "review",
                    pair=first,
                    message=f"Right value {right_value} maps back to multiple left values.",
                    title="多对一配对",
                    explanation="多个左值指向同一右值，存在回指冲突或重复引用。",
                    related_pairs=linked_pairs,
                    extra={"conflicting_values": sorted(lefts)},
                )
            )
    for issue in issues:
        _attach_native_branch_failures(issue, failures_by_endpoint.get(issue.right_value, {}), context)
    return issues


def _is_distinct_xjdz_instance_pin_group(pairs: list[Pair]) -> bool:
    """The same definition pin on distinct INSERT instances is not one terminal."""

    instance_handles: list[str] = []
    for pair in pairs:
        evidence = pair.evidence or {}
        if (
            pair.pair_kind != "component_mapping"
            or evidence.get("component_submode") != "xjdz_structural_terminal"
            or evidence.get("right_structural_role") != "native_pin"
            or evidence.get("electrical_union_eligible") is not False
        ):
            return False
        handles = [str(value) for value in evidence.get("xjdz_instance_handles", []) if value]
        if len(handles) != 1:
            return False
        instance_handles.append(handles[0])
    return len(instance_handles) > 1 and len(set(instance_handles)) == len(instance_handles)


def _run_missing_reciprocal(context: RuleContext) -> list[Issue]:
    if not context.reciprocal_required:
        return []
    issues: list[Issue] = []
    graph, _, _ = _graph_maps(_high_confidence_pairs(context))
    for pair in context.pairs:
        if not _ordinary_pair_eligible(pair):
            continue
        if not pair.left_value or not pair.right_value:
            continue
        if (audit_endpoint_value(pair, "right"), audit_endpoint_value(pair, "left")) not in graph.pair_lookup:
            issues.append(
                context.issue_factory.build(
                    "R-MISSING-RECIPROCAL",
                    "major",
                    pair,
                    "No reciprocal pair exists in the project.",
                    title="缺少反向配对",
                    explanation="项目中未找到反向引用配对，可能是漏页、漏标或同号引用不完整。",
                )
            )
    return issues


def _run_duplicate_pair(context: RuleContext) -> list[Issue]:
    issues: list[Issue] = []
    graph, _, _ = _graph_maps(_high_confidence_pairs(context))
    ordered_pairs = defaultdict(list)
    for pair in _high_confidence_pairs(context):
        ordered_pairs[(audit_endpoint_value(pair, "left"), audit_endpoint_value(pair, "right"))].append(pair)
    for key, occurrences in graph.ordered_pair_counts.items():
        if occurrences > 1:
            linked_pairs = ordered_pairs[key]
            if _is_authoritative_numeric_table_duplicate(linked_pairs):
                continue
            if _is_authoritative_structured_cardinality_group(linked_pairs):
                continue
            if _is_superworks_distinct_physical_duplicate(linked_pairs):
                continue
            if _is_authoritative_cross_view_group(linked_pairs, shared_value=key[1], shared_side="right"):
                continue
            first = linked_pairs[0]
            issues.append(
                context.issue_factory.build(
                    "R-DUPLICATE-PAIR",
                    "minor",
                    pair=first,
                    message=f"Pair {key[0]} -> {key[1]} appears multiple times.",
                    title="重复配对",
                    explanation="相同有序配对在项目中出现多次，需要人工确认是否为合法重复或误识别。",
                    related_pairs=linked_pairs,
                    extra={"occurrences": occurrences},
                )
            )
    return issues


def _is_authoritative_numeric_table_duplicate(linked_pairs: list[Pair]) -> bool:
    """Treat equal values on distinct rows as separate table facts.

    Numeric three-column tables can legitimately repeat a value pair on different
    physical rows.  A duplicate-pair warning is still useful when the same row or
    text identity is emitted twice, so this guard requires unique row and text IDs.
    """

    if len(linked_pairs) < 2 or len({pair.sheet_id for pair in linked_pairs}) != 1:
        return False
    row_indices: set[int] = set()
    middle_text_ids: set[str] = set()
    right_text_ids: set[str] = set()
    for pair in linked_pairs:
        if pair.pair_kind != "table_mapping" or pair.status != "pass" or pair.confidence < 0.95:
            return False
        mapping = _table_mapping_evidence(pair)
        if mapping.get("mapping_mode") != "numeric_three_column":
            return False
        if mapping.get("sheet_id") != pair.sheet_id:
            return False
        if str(mapping.get("middle_value") or "") != str(pair.left_value or ""):
            return False
        if str(mapping.get("right_value") or "") != str(pair.right_value or ""):
            return False
        if mapping.get("column_roles") != {
            "left": "numeric_outer",
            "middle": "numeric_center",
            "right": "numeric_outer",
        }:
            return False
        try:
            row_indices.add(int(mapping["row_index"]))
        except (KeyError, TypeError, ValueError):
            return False
        middle_text_id = str(mapping.get("middle_text_id") or "")
        right_text_id = str(mapping.get("right_text_id") or "")
        if not middle_text_id or not right_text_id:
            return False
        middle_text_ids.add(middle_text_id)
        right_text_ids.add(right_text_id)
    return (
        len(row_indices) == len(linked_pairs)
        and len(middle_text_ids) == len(linked_pairs)
        and len(right_text_ids) == len(linked_pairs)
    )


def _resolved_by_explicit_external_lead(pair: Pair, context: RuleContext) -> bool:
    mapping_id = pair.evidence.get("external_lead_mapping_pair_id")
    group = context.group_map.get(pair.line_group_id)
    if not mapping_id or group is None:
        return False
    for mapping in context.pairs:
        proof = mapping.evidence or {}
        if (mapping.pair_id == mapping_id and mapping.sheet_id == pair.sheet_id and mapping.file_id == pair.file_id
                and mapping.pair_kind == "wire_component_mapping" and mapping.status == "pass"
                and _is_native_finite_number(mapping.confidence) and mapping.confidence >= 0.95
                and proof.get("component_submode") == "explicit_external_device_lead"
                and mapping.right_text_id == pair.evidence.get("logical_endpoint_text_id")
                and (mapping.left_text_id in {pair.left_text_id, pair.right_text_id}
                     or (mapping.left_text_id == pair.evidence.get("resolved_device_pin_text_id")
                         and proof.get("device_identity_authority") == "cad-declared-device-pin-label-v1"
                         and proof.get("local_number_text_id") == mapping.left_text_id
                         and (proof.get("device_pin_label_context") or {}).get("source") == "reciprocal_cad_device_pin_label"))
                and proof.get("source_line_ids") and set(proof["source_line_ids"]).issubset(group.member_line_ids)
                and (proof.get("physical_endpoint") or {}).get("source") == "reciprocal_cad_label_and_terminal_geometry"
                and proof.get("internal_connectivity_inferred") is False
                and proof.get("electrical_union_eligible") is False):
            return True
    return False


def _high_confidence_pairs(context: RuleContext) -> list[Pair]:
    return [
        pair
        for pair in context.pairs
        if _high_confidence_source_eligible(pair)
        if pair.left_value
        and pair.right_value
        and (
            (
                _is_native_finite_number(pair.confidence)
                and pair.confidence >= context.high_threshold
                and (pair.status == "pass" or pair.confidence_bucket == "high")
            )
            or _structured_source_kind(pair) == "table_mapping"
        )
    ]


def _is_native_finite_number(value: object) -> bool:
    if type(value) is int:
        return True
    return type(value) is float and math.isfinite(value)


def _high_confidence_source_eligible(pair: Pair) -> bool:
    if not global_identity_eligible(pair):
        return False
    if (pair.evidence or {}).get("recognition_state") in {"INCOMPLETE", "AMBIGUOUS", "CONFIRMED_CONFLICT", "ENGINE_FAILURE", "EXCLUDED"}:
        return False
    if (pair.evidence or {}).get("source")=="superworks":
        if pair.status != "pass" or pair.evidence.get("sw_conflicts"):
            return False
        if pair.pair_kind in {"table_mapping", "component_mapping"}:
            if _superworks_structured_source_kind(pair) != pair.pair_kind:
                return False
    if _structured_source_kind(pair) in _HIGH_CONFIDENCE_STRUCTURED_SOURCES:
        return True
    return _ordinary_pair_eligible(pair)


def _is_backplate_virtual_table_scope_review(linked_pairs: list[Pair]) -> bool:
    if not linked_pairs:
        return False
    for pair in linked_pairs:
        if getattr(pair, "pair_kind", "ordinary_pair") != "table_mapping":
            return False
        mapping = _table_mapping_evidence(pair)
        if mapping.get("mapping_mode") != "backplate_virtual_table":
            return False
    return True


def _are_backplate_pairs_in_distinct_explicit_scopes(
    linked_pairs: list[Pair],
) -> bool:
    """Prove reused logical rows belong to differently named plugin scopes."""
    if not _is_backplate_virtual_table_scope_review(linked_pairs):
        return False
    source_to_headers: dict[str, set[str]] = defaultdict(set)
    scope_keys: set[tuple[str, ...]] = set()
    file_ids: set[str] = set()
    device_instances: set[str] = set()
    header_prefixes: set[str] = set()
    row_numbers: set[str] = set()
    for pair in linked_pairs:
        if pair.status != "pass" or float(pair.confidence or 0.0) < 0.95:
            return False
        if not _is_authoritative_table_mapping_group([pair]):
            return False
        mapping = _table_mapping_evidence(pair)
        source_block_name = str(mapping.get("source_block_name") or "").strip()
        normalized_source_block_name = source_block_name.casefold()
        raw_header_text = str(mapping.get("raw_header_text") or "").strip()
        device_instance = str(mapping.get("composite_device_instance") or "").strip()
        header_prefix = str(mapping.get("header_prefix") or "").strip()
        row_number = str(mapping.get("row_number") or "").strip()
        header_text_id = str(mapping.get("header_text_id") or "").strip()
        if not source_block_name or not raw_header_text or not device_instance:
            return False
        if not header_prefix or not row_number or not header_text_id:
            return False
        file_id = str(pair.file_id or "").strip()
        if not file_id:
            return False
        file_ids.add(file_id)
        scope_keys.add(
            (
                str(pair.sheet_id or ""),
                str(pair.file_id or ""),
                normalized_source_block_name,
                header_text_id,
                raw_header_text.casefold(),
            )
        )
        source_to_headers[normalized_source_block_name].add(raw_header_text.casefold())
        device_instances.add(device_instance.casefold())
        header_prefixes.add(header_prefix.casefold())
        row_numbers.add(row_number)
    if len(source_to_headers) < 2:
        return False
    if len(scope_keys) != len(linked_pairs):
        return False
    if len(file_ids) != len(linked_pairs):
        return False
    if len(device_instances) != 1 or len(header_prefixes) != 1 or len(row_numbers) != 1:
        return False
    if any(len(headers) != 1 for headers in source_to_headers.values()):
        return False
    return len({next(iter(headers)) for headers in source_to_headers.values()}) > 1


def _is_authoritative_table_mapping_group(linked_pairs: list[Pair]) -> bool:
    """Recognize complete table facts that need no generic graph review."""

    if not linked_pairs:
        return False
    scope_keys: set[tuple[str, ...]] = set()
    mapping_modes: set[str] = set()
    for pair in linked_pairs:
        if getattr(pair, "pair_kind", "ordinary_pair") != "table_mapping":
            return False
        mapping = _table_mapping_evidence(pair)
        mapping_mode = str(mapping.get("mapping_mode") or "")
        if mapping_mode not in {"backplate_virtual_table", "terminal_header_table"}:
            return False
        mapping_modes.add(mapping_mode)
        row_sequence_valid = mapping.get("row_number_sequence_valid")
        if not (row_sequence_valid is True or row_sequence_valid == 1):
            return False
        if str(mapping.get("sheet_id") or "") != str(pair.sheet_id or ""):
            return False
        if str(mapping.get("logical_endpoint") or "") != str(pair.left_value or ""):
            return False
        mapped_endpoint = mapping.get("right_value") or mapping.get("left_value")
        if str(mapped_endpoint or "") != str(pair.right_value or ""):
            return False
        if not all(
            mapping.get(key)
            for key in (
                "header_prefix",
                "header_text_id",
                "middle_text_id",
            )
        ):
            return False
        if mapping.get("row_number") is None:
            return False
        column_roles = mapping.get("column_roles")
        if not isinstance(column_roles, dict):
            return False
        if mapping_mode == "backplate_virtual_table":
            if not mapping.get("source_block_name") or not mapping.get("right_text_id"):
                return False
            if column_roles.get("middle") != "virtual_row_number":
                return False
            if column_roles.get("right") != "external_terminal_endpoint":
                return False
            scope_keys.add(
                (
                    mapping_mode,
                    str(pair.sheet_id or ""),
                    str(pair.file_id or ""),
                    str(mapping.get("source_block_name") or ""),
                )
            )
        else:
            if column_roles.get("middle") != "row_number":
                return False
            left_is_endpoint = (
                bool(mapping.get("left_text_id"))
                and not mapping.get("right_text_id")
                and column_roles.get("left") == "terminal_endpoint"
                and column_roles.get("right") == "empty"
            )
            right_is_endpoint = (
                bool(mapping.get("right_text_id"))
                and not mapping.get("left_text_id")
                and column_roles.get("right") == "terminal_endpoint"
                and column_roles.get("left") == "empty"
            )
            if not (left_is_endpoint or right_is_endpoint):
                return False
            scope_keys.add(
                (
                    mapping_mode,
                    str(pair.sheet_id or ""),
                    str(pair.file_id or ""),
                    str(mapping.get("header_prefix") or ""),
                    str(mapping.get("header_text_id") or ""),
                )
            )
    if mapping_modes == {"backplate_virtual_table"}:
        return bool(scope_keys)
    return len(scope_keys) == 1


def _strip_endpoint_decoration_free(value: object) -> str:
    """Drop SuperWORKS endpoint decorations (* and &) and spaces, as the lattice path does."""
    return re.sub(r"[\s*&]", "", str(value or ""))


def _terminal_strip_row_witness(pair: Pair) -> dict[str, object] | None:
    """Return the terminal-strip row that one pair states, or None.

    A terminal_strip_lattice pair states its row directly.  A SuperWORKS
    connect-line half states the same row through one port: it carries both
    external terminals, both pins and the strip instance.  The half is a
    witness only when its own logical endpoint is the pin that its own external
    terminal lands on (TF<instance>-<pin>), so the SuperWORKS source alone never
    establishes the row.
    """
    evidence = pair.evidence or {}
    submode = evidence.get("component_submode")
    if submode == "terminal_strip_lattice":
        return {
            "left": pair.left_value,
            "right": pair.right_value,
            "left_text_id": pair.left_text_id,
            "right_text_id": pair.right_text_id,
            "status": pair.status,
            "confidence": pair.confidence,
            "evidence": evidence,
        }
    if (submode != "superworks_connect_line_port"
            or evidence.get("line_orientation") != "terminal_strip_lattice_row"
            or not _is_superworks_pair(pair)
            or evidence.get("sw_conflicts")
            or evidence.get("independent_pin_verification") is not True):
        return None
    instance = evidence.get("terminal_strip_instance")
    left_terminal = evidence.get("left_terminal")
    right_terminal = evidence.get("right_terminal")
    if not isinstance(instance, str) or not instance.strip():
        return None
    if not isinstance(left_terminal, str) or not isinstance(right_terminal, str):
        return None
    logical = _terminal_reciprocal_identity(evidence.get("logical_endpoint"))
    external = _strip_endpoint_decoration_free(evidence.get("external_endpoint"))
    if not logical or not external:
        return None
    if external == _strip_endpoint_decoration_free(left_terminal):
        row_side = "left"
    elif external == _strip_endpoint_decoration_free(right_terminal):
        row_side = "right"
    else:
        return None
    port = str(evidence.get("component_port") or "")
    pin = evidence.get(f"terminal_strip_{row_side}_pin") or {}
    if not port or str(pin.get("value") or "") != port:
        return None
    if _terminal_reciprocal_identity(f"{instance}-{port}") != logical:
        return None
    # The pair itself must state exactly this logical endpoint against this external terminal.
    pair_is_logical_left = (_terminal_reciprocal_identity(pair.left_value) == logical
                            and _strip_endpoint_decoration_free(pair.right_value) == external)
    pair_is_logical_right = (_terminal_reciprocal_identity(pair.right_value) == logical
                             and _strip_endpoint_decoration_free(pair.left_value) == external)
    if not (pair_is_logical_left or pair_is_logical_right):
        return None
    return {
        "left": left_terminal,
        "right": right_terminal,
        "left_text_id": evidence.get("left_terminal_text_id"),
        "right_text_id": evidence.get("right_terminal_text_id"),
        "status": pair.status,
        "confidence": pair.confidence,
        "evidence": evidence,
    }


def _is_authoritative_terminal_strip_backplate_attachment_group(linked_pairs: list[Pair]) -> bool:
    """Compare a backplate attachment with the explicit strip's external path.

    A -> TF-1 on the backplate and A -> B on a TF strip row describe the same
    path when TF-1 is that row's CAD-owned left pin. No equality of arbitrary
    net labels, switch contacts or component interior establishes this proof.
    The strip row may be stated by a lattice pair or by an equivalent
    SuperWORKS connect-line half (see _terminal_strip_row_witness).
    """
    if len(linked_pairs) != 2 or len({p.sheet_id for p in linked_pairs}) != 2:
        return False
    table = next((p for p in linked_pairs if p.pair_kind == "table_mapping"), None)
    strip_pair = next((p for p in linked_pairs if p.pair_kind != "table_mapping"), None)
    if strip_pair is None or table is None:
        return False
    strip = _terminal_strip_row_witness(strip_pair)
    if strip is None or strip["left"] != table.left_value:
        return False
    if not _is_authoritative_table_mapping_group([table]):
        return False
    mapping = _table_mapping_evidence(table)
    if mapping.get("mapping_mode") != "backplate_virtual_table" or mapping.get("plugin_slot_authority") != "same_row_model_and_slot":
        return False
    evidence = strip["evidence"]
    if strip["status"] != "pass" or not _is_native_finite_number(strip["confidence"]) or strip["confidence"] < 0.95:
        return False
    instance = evidence.get("terminal_strip_instance")
    owner = evidence.get("terminal_strip_insert_handle")
    left_pin = evidence.get("terminal_strip_left_pin") or {}
    right_pin = evidence.get("terminal_strip_right_pin") or {}
    if not isinstance(instance, str) or not instance.strip() or not isinstance(owner, str) or not owner.strip():
        return False
    if not evidence.get("terminal_strip_instance_text_id") or not evidence.get("terminal_strip_flank_line_ids"):
        return False
    if evidence.get("left_terminal") != strip["left"] or evidence.get("right_terminal") != strip["right"]:
        return False
    if evidence.get("left_terminal_text_id") != strip["left_text_id"] or evidence.get("right_terminal_text_id") != strip["right_text_id"]:
        return False
    if not strip["left_text_id"] or not strip["right_text_id"] or strip["left_text_id"] == strip["right_text_id"]:
        return False
    if not all(isinstance(pin.get("handle"), str) and pin["handle"].startswith(f"{owner}:VIRTUAL:")
               and str(pin.get("value") or "").isdigit() and pin.get("text_id")
               for pin in (left_pin, right_pin)):
        return False
    if left_pin["text_id"] == right_pin["text_id"] or left_pin["value"] == right_pin["value"]:
        return False
    expected_attachment = _terminal_reciprocal_identity(f"{instance}-{left_pin['value']}")
    return bool(expected_attachment) and expected_attachment == _terminal_reciprocal_identity(table.right_value)


def _is_authoritative_structured_cardinality_group(linked_pairs: list[Pair]) -> bool:
    return _is_authoritative_table_mapping_group(
        linked_pairs
    ) or _is_authoritative_terminal_backplate_bridge_group(
        linked_pairs
    ) or _is_authoritative_comma_component_mapping_group(
        linked_pairs
    ) or _is_authoritative_geometry_owned_comma_component_mapping_group(
        linked_pairs
    ) or _is_authoritative_inline_component_cross_diagram_correspondence(
        linked_pairs
    ) or _is_authoritative_schematic_kk_component_duplicate(
        linked_pairs
    ) or _is_authoritative_schematic_small_port_component_duplicate(
        linked_pairs
    ) or _is_authoritative_same_sheet_kk_small_port_alias(
        linked_pairs
    ) or _is_authoritative_schematic_inline_backplate_endpoint_group(linked_pairs)


def _is_authoritative_inline_component_cross_diagram_correspondence(
    linked_pairs: list[Pair],
) -> bool:
    """Accept one schematic/backplate description of the same independent port.

    This is comparison-only corroboration.  It does not make either component
    electrically union-eligible and does not erase genuine endpoint changes.
    """

    if len(linked_pairs) != 2 or len({str(pair.sheet_id or "") for pair in linked_pairs}) != 2:
        return False
    return (
        {_legacy_inline_component_view(pair) for pair in linked_pairs}
        == {"schematic_inline_two_port", "accessory_backplate_inline_two_port"}
        and len({str(pair.left_value).upper() for pair in linked_pairs}) == 1
        and len({str(pair.right_value).strip().upper() for pair in linked_pairs}) == 1
    )


def _legacy_inline_component_view(pair: Pair) -> str | None:
    evidence = pair.evidence or {}
    mode = str(evidence.get("mapping_mode") or "")
    body = evidence.get("component_body")
    port = evidence.get("component_port")
    if (
        pair.pair_kind != "component_mapping"
        or pair.status != "pass"
        or not _is_native_finite_number(pair.confidence)
        or pair.confidence < 0.95
        or evidence.get("source") != "component_mapping"
        or evidence.get("component_submode") != "inline_two_port_component"
        or mode not in {"schematic_inline_two_port", "accessory_backplate_inline_two_port"}
        or evidence.get("electrical_union_eligible") is not False
        or evidence.get("internal_connectivity_inferred") is not False
        or not body or not port
        or evidence.get("logical_endpoint") != f"{body}-{port}"
        or evidence.get("logical_endpoint") != pair.left_value
        or not pair.right_value
        or evidence.get("external_endpoint") != pair.right_value
        or not all(evidence.get(key) for key in (
            "component_body_text_id", "component_port_text_id",
            "component_block_handle", "external_endpoint_text_id",
        ))
    ):
        return None
    return mode


def _is_authoritative_schematic_kk_component_duplicate(linked_pairs: list[Pair]) -> bool:
    """Accept exact schematic/component-diagram descriptions of one component port.

    The component-diagram side may be produced by the legacy KK extractor or by
    the SuperWORKS connect-line producer; both must carry a complete body/port
    and external-endpoint provenance chain.
    """

    if len(linked_pairs) != 2 or len({str(pair.sheet_id or "") for pair in linked_pairs}) != 2:
        return False
    schematic_identities = [
        identity
        for pair in linked_pairs
        if (identity := _authoritative_schematic_role_identity(pair)) is not None
    ]
    kk_identities = [
        identity
        for pair in linked_pairs
        if (identity := _authoritative_component_diagram_identity(pair)) is not None
    ]
    return (
        len(schematic_identities) == 1
        and len(kk_identities) == 1
        and schematic_identities[0] == kk_identities[0]
    )


def _authoritative_component_diagram_identity(pair: Pair) -> tuple[str, str, str] | None:
    """A component-diagram port identity, from the legacy KK or SuperWORKS view."""
    return _authoritative_kk_component_identity(pair) or _authoritative_superworks_component_identity(pair)


def _authoritative_schematic_role_identity(pair: Pair) -> tuple[str, str, str] | None:
    """A schematic-role port identity: the inline schematic pair only (K1).

    A SuperWORKS connect-line port is a component-diagram view of the port, so
    it never counts as a schematic role. Otherwise the same physical port seen
    once on the schematic and once on a connect-line diagram would yield two
    schematic identities and defeat the one-schematic/one-diagram exemption.
    """
    if (pair.evidence or {}).get("component_submode") == "superworks_connect_line_port":
        return None
    return _authoritative_schematic_inline_component_identity(pair)


def _is_authoritative_schematic_small_port_component_duplicate(
    linked_pairs: list[Pair],
) -> bool:
    """Accept an exact schematic/small-port description of one component port.

    The schematic and small-port extractors describe the same independent port
    in different sheet roles.  Suppression is comparison-only: it requires two
    distinct sheets and complete block/text/line provenance on the small-port
    side, so a bare submode or component body can never hide a duplicate.
    """

    if len(linked_pairs) != 2 or len({str(pair.sheet_id or "") for pair in linked_pairs}) != 2:
        return False
    schematic_identities = [
        identity
        for pair in linked_pairs
        if (identity := _authoritative_schematic_role_identity(pair)) is not None
    ]
    small_port_identities = [
        identity
        for pair in linked_pairs
        if (identity := _authoritative_small_port_component_identity(pair)) is not None
    ]
    return (
        len(schematic_identities) == 1
        and len(small_port_identities) == 1
        and schematic_identities[0] == small_port_identities[0]
    )


def _is_authoritative_same_sheet_kk_small_port_alias(
    linked_pairs: list[Pair],
) -> bool:
    """Accept two extractor views of one same-sheet KK2P physical port.

    The KK extractor may use a hidden parent/body label while the small-port
    extractor uses the visible device label.  This is comparison-only: the
    two Pair facts remain intact and no electrical connectivity is inferred.
    Every physical anchor must be shared by both facts; missing or malformed
    provenance deliberately keeps the many-to-one review visible.
    """

    if len(linked_pairs) != 2:
        return False
    sheet_ids = {str(pair.sheet_id or "").strip() for pair in linked_pairs}
    file_ids = {str(pair.file_id or "").strip() for pair in linked_pairs}
    if len(sheet_ids) != 1 or "" in sheet_ids or len(file_ids) != 1 or "" in file_ids:
        return False

    kk_pairs: list[Pair] = []
    small_pairs: list[Pair] = []
    for pair in linked_pairs:
        evidence = pair.evidence or {}
        if (
            pair.pair_kind != "component_mapping"
            or pair.status != "pass"
            or not _is_native_finite_number(pair.confidence)
            or pair.confidence < 0.95
            or evidence.get("source") != "component_mapping"
        ):
            return False
        submode = evidence.get("component_submode")
        if submode == "kk_multi_port_component":
            kk_pairs.append(pair)
        elif submode == "small_port_box_component":
            small_pairs.append(pair)
        else:
            return False
    if len(kk_pairs) != 1 or len(small_pairs) != 1:
        return False

    kk_pair = kk_pairs[0]
    small_pair = small_pairs[0]
    kk_identity = _authoritative_kk_component_identity(kk_pair)
    small_identity = _authoritative_small_port_component_identity(small_pair)
    if kk_identity is None or small_identity is None:
        return False
    # This contract is specifically for different visible/hidden body labels;
    # same semantic identity must continue through the ordinary duplicate rule.
    if (
        kk_identity[0] == small_identity[0]
        or kk_identity[1] != small_identity[1]
        or kk_identity[2] != small_identity[2]
        or kk_pair.left_value == small_pair.left_value
    ):
        return False

    kk_evidence = kk_pair.evidence or {}
    small_evidence = small_pair.evidence or {}

    def _strict_coord(value: object) -> tuple[float, float] | None:
        if not isinstance(value, (list, tuple)) or len(value) != 2:
            return None
        if not all(_is_native_finite_number(item) for item in value):
            return None
        return float(value[0]), float(value[1])

    def _pair_coord(pair: Pair, *, left: bool) -> tuple[float, float] | None:
        values = (
            (pair.left_coord_x, pair.left_coord_y)
            if left
            else (pair.right_coord_x, pair.right_coord_y)
        )
        return _strict_coord(values)

    def _supporting_ids(evidence: dict[str, object]) -> tuple[str, ...] | None:
        values = evidence.get("supporting_line_ids")
        if not isinstance(values, (list, tuple)) or not values:
            return None
        if not all(isinstance(value, str) and value.strip() for value in values):
            return None
        return tuple(values)

    # Both extractors must point at exactly the same block, port text, endpoint
    # text, line group and raw endpoint spelling.
    if any(
        not kk_evidence.get(key)
        or kk_evidence.get(key) != small_evidence.get(key)
        for key in (
            "component_block_id",
            "component_block_name",
            "component_port_text_id",
            "external_endpoint_text_id",
            "line_group_id",
            "external_endpoint_raw",
        )
    ):
        return False
    if kk_evidence.get("component_port") != small_evidence.get("component_port"):
        return False
    if kk_evidence.get("external_endpoint") != small_evidence.get("external_endpoint"):
        return False
    if (
        str(kk_pair.line_group_id or "") != str(kk_evidence.get("line_group_id") or "")
        or str(small_pair.line_group_id or "")
        != str(small_evidence.get("line_group_id") or "")
        or kk_pair.left_text_id != kk_evidence.get("component_port_text_id")
        or small_pair.left_text_id != small_evidence.get("component_port_text_id")
        or kk_pair.right_text_id != kk_evidence.get("external_endpoint_text_id")
        or small_pair.right_text_id != small_evidence.get("external_endpoint_text_id")
    ):
        return False
    if _supporting_ids(kk_evidence) != _supporting_ids(small_evidence):
        return False

    block_coords = {
        _strict_coord(kk_evidence.get("component_block_coord")),
        _strict_coord(small_evidence.get("component_block_coord")),
    }
    if None in block_coords or len(block_coords) != 1:
        return False
    for pair, evidence in ((kk_pair, kk_evidence), (small_pair, small_evidence)):
        if (
            _strict_coord(evidence.get("component_port_coord"))
            != _pair_coord(pair, left=True)
            or _strict_coord(evidence.get("external_endpoint_coord"))
            != _pair_coord(pair, left=False)
        ):
            return False

    bbox = small_evidence.get("component_instance_bbox")
    if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
        return False
    if not all(_is_native_finite_number(value) for value in bbox):
        return False
    min_x, min_y, max_x, max_y = map(float, bbox)
    if min_x >= max_x or min_y >= max_y:
        return False
    for coordinate in (
        _strict_coord(small_evidence.get("component_port_coord")),
        _strict_coord(small_evidence.get("external_endpoint_coord")),
    ):
        if coordinate is None or not (
            min_x <= coordinate[0] <= max_x and min_y <= coordinate[1] <= max_y
        ):
            return False
    return True


def _is_authoritative_schematic_inline_backplate_endpoint_group(
    linked_pairs: list[Pair],
) -> bool:
    """Accept one schematic port joining one authoritative backplate endpoint.

    An optional KK component mapping may corroborate the same exact component
    port.  Existing KK/table reviews without schematic geometry deliberately do
    not satisfy this contract.
    """

    if len(linked_pairs) not in {2, 3}:
        return False
    if len({str(pair.sheet_id or "") for pair in linked_pairs}) != len(linked_pairs):
        return False
    right_values = {str(pair.right_value or "").upper() for pair in linked_pairs}
    if "" in right_values or len(right_values) != 1:
        return False

    schematic_identities: list[tuple[str, str, str]] = []
    kk_identities: list[tuple[str, str, str]] = []
    table_pairs: list[Pair] = []
    for pair in linked_pairs:
        schematic_identity = _authoritative_schematic_inline_component_identity(pair)
        if schematic_identity is not None:
            schematic_identities.append(schematic_identity)
            continue
        kk_identity = _authoritative_kk_component_identity(pair)
        if kk_identity is not None:
            kk_identities.append(kk_identity)
            continue
        if (
            pair.pair_kind == "table_mapping"
            and _is_authoritative_table_mapping_group([pair])
            and _table_mapping_evidence(pair).get("mapping_mode") == "backplate_virtual_table"
        ):
            table_pairs.append(pair)
            continue
        return False

    # G3: the same schematic port seen once in each of two views is one
    # corroborated identity, not two claims.
    unique_schematic = set(schematic_identities)
    if not unique_schematic or len(unique_schematic) != 1 or len(table_pairs) != 1 or len(kk_identities) > 1:
        return False
    return not kk_identities or kk_identities[0] == schematic_identities[0]


def _authoritative_schematic_inline_component_identity(
    pair: Pair,
) -> tuple[str, str, str] | None:
    evidence = pair.evidence or {}
    if evidence.get("component_submode") == "superworks_connect_line_port":
        # G3: a SuperWORKS connect-line port that resolves to a component-port
        # identity yields the same triple as the inline producer.
        return _authoritative_superworks_component_identity(pair)
    if (
        pair.pair_kind != "component_mapping"
        or pair.status != "pass"
        or float(pair.confidence or 0.0) < 0.95
        or evidence.get("source") != "component_mapping"
        or evidence.get("component_submode") != "inline_two_port_component"
        or evidence.get("mapping_mode") != "schematic_inline_two_port"
        or evidence.get("recognition_mode") != "geometry_insert_backed_inline_two_port"
        or evidence.get("internal_connectivity_inferred") is not False
        or evidence.get("electrical_union_eligible") is not False
        or evidence.get("ordinary_pair_eligible") is not False
    ):
        return None
    return _authoritative_component_port_identity(
        pair,
        required_evidence=(
            "component_body_text_id",
            "component_port_text_id",
            "component_block_handle",
            "external_endpoint_text_id",
        ),
    )


def _authoritative_kk_component_identity(pair: Pair) -> tuple[str, str, str] | None:
    evidence = pair.evidence or {}
    if (
        pair.pair_kind != "component_mapping"
        or pair.status != "pass"
        or float(pair.confidence or 0.0) < 0.95
        or evidence.get("source") != "component_mapping"
        or evidence.get("component_submode") != "kk_multi_port_component"
    ):
        return None
    return _authoritative_component_port_identity(
        pair,
        required_evidence=(
            "component_body_text_id",
            "component_port_text_id",
            "component_block_id",
            "component_block_name",
            "external_endpoint_text_id",
            "line_group_id",
            "supporting_line_ids",
        ),
    )


def _authoritative_small_port_component_identity(
    pair: Pair,
) -> tuple[str, str, str] | None:
    evidence = pair.evidence or {}
    if (
        pair.pair_kind != "component_mapping"
        or pair.status != "pass"
        or float(pair.confidence or 0.0) < 0.95
        or evidence.get("source") != "component_mapping"
        or evidence.get("component_submode") != "small_port_box_component"
        or evidence.get("endpoint_side") not in {"top", "bottom", "left", "right"}
    ):
        return None
    return _authoritative_component_port_identity(
        pair,
        required_evidence=(
            "component_body_text_id",
            "component_port_text_id",
            "component_block_id",
            "component_block_name",
            "component_instance_bbox",
            "external_endpoint_text_id",
            "line_group_id",
            "supporting_line_ids",
        ),
    )


def _authoritative_strip_component_identity(pair: Pair) -> tuple[str, str, str] | None:
    evidence = pair.evidence or {}
    if (
        pair.pair_kind != "component_mapping"
        or pair.status != "pass"
        or float(pair.confidence or 0.0) < 0.95
        or evidence.get("source") != "component_mapping"
        or evidence.get("component_submode") != "strip_two_port_component"
        or evidence.get("endpoint_side") not in {"top", "bottom", "left", "right"}
    ):
        return None
    raw_endpoint = str(evidence.get("external_endpoint_raw") or "").strip()
    split_endpoint = str(evidence.get("external_endpoint_split") or "").strip()
    if not raw_endpoint or split_endpoint != str(pair.right_value or "").strip():
        return None
    return _authoritative_component_port_identity(
        pair,
        required_evidence=(
            "component_body_text_id",
            "component_port_text_id",
            "component_block_name",
            "external_endpoint_text_id",
            "line_group_id",
            "supporting_line_ids",
        ),
    )


_GEOMETRY_OWNED_ACCESSORY_MODES = frozenset(
    {
        (
            "accessory_backplate_two_port",
            "geometry_owned_two_port_capsule",
            "strip_two_port_component",
        ),
        (
            "accessory_backplate_multi_port",
            "geometry_owned_opposed_port_panel",
            "opposed_port_panel",
        ),
        (
            "accessory_backplate_inline_two_port",
            "geometry_owned_inline_two_port",
            "inline_two_port_component",
        ),
        (
            "accessory_backplate_four_port_contact",
            "geometry_owned_four_port_contact",
            "four_port_contact_component",
        ),
    }
)


def _authoritative_geometry_owned_component_identity(
    pair: Pair,
) -> tuple[str, str, str] | None:
    """Validate block-owned accessory mappings without line-group provenance."""

    evidence = pair.evidence or {}
    if (
        pair.pair_kind != "component_mapping"
        or pair.status != "pass"
        or float(pair.confidence or 0.0) < 0.95
        or evidence.get("source") != "component_mapping"
        or (
            str(evidence.get("mapping_mode") or ""),
            str(evidence.get("recognition_mode") or ""),
            str(evidence.get("component_submode") or ""),
        )
        not in _GEOMETRY_OWNED_ACCESSORY_MODES
        or evidence.get("internal_connectivity_inferred") is not False
        or evidence.get("electrical_union_eligible") is not False
        or evidence.get("ordinary_pair_eligible") is not False
    ):
        return None
    for coordinate_key in ("component_port_coord", "external_endpoint_coord"):
        coordinate = evidence.get(coordinate_key)
        if not isinstance(coordinate, (list, tuple)) or len(coordinate) != 2:
            return None
        try:
            numeric_coordinate = [float(value) for value in coordinate]
        except (TypeError, ValueError):
            return None
        if any(value != value or abs(value) == float("inf") for value in numeric_coordinate):
            return None
        pair_coordinate = (
            [pair.left_coord_x, pair.left_coord_y]
            if coordinate_key == "component_port_coord"
            else [pair.right_coord_x, pair.right_coord_y]
        )
        try:
            numeric_pair_coordinate = [float(value) for value in pair_coordinate]
        except (TypeError, ValueError):
            return None
        if numeric_coordinate != numeric_pair_coordinate:
            return None
    raw_endpoint = str(evidence.get("external_endpoint_raw") or "").strip()
    split_endpoint = str(evidence.get("external_endpoint_split") or "").strip()
    raw_tokens = [token.strip() for token in re.split(r"[,，]", raw_endpoint)]
    raw_token_identities = [_terminal_endpoint_identity(token) for token in raw_tokens]
    split_identity = _terminal_endpoint_identity(split_endpoint)
    if (
        not raw_endpoint
        or not split_identity
        or any(not token for token in raw_tokens)
        or any(not identity for identity in raw_token_identities)
        or split_identity not in raw_token_identities
        or split_endpoint != str(pair.right_value or "").strip()
        or str(pair.left_text_id or "").strip()
        != str(evidence.get("component_port_text_id") or "").strip()
        or str(pair.right_text_id or "").strip()
        != str(evidence.get("external_endpoint_text_id") or "").strip()
    ):
        return None
    return _authoritative_component_port_identity(
        pair,
        required_evidence=(
            "component_body_text_id",
            "component_port_text_id",
            "component_block_name",
            "component_block_handle",
            "external_endpoint_text_id",
            "external_endpoint_coord",
        ),
    )


def _authoritative_component_port_identity(
    pair: Pair,
    *,
    required_evidence: tuple[str, ...],
) -> tuple[str, str, str] | None:
    evidence = pair.evidence or {}
    body = str(evidence.get("component_body") or "").strip()
    port = str(evidence.get("component_port") or "").strip()
    logical_endpoint = str(evidence.get("logical_endpoint") or "").strip()
    external_endpoint = str(evidence.get("external_endpoint") or "").strip()
    if (
        not body
        or not port
        or logical_endpoint != f"{body}-{port}"
        or logical_endpoint != str(pair.left_value or "").strip()
        or external_endpoint != str(pair.right_value or "").strip()
        or not all(evidence.get(key) for key in required_evidence)
    ):
        return None
    return (
        body.upper(),
        port.upper(),
        external_endpoint.upper(),
    )


def _matches_exact_pair_coordinate(
    value: object,
    pair_x: object,
    pair_y: object,
) -> bool:
    return bool(
        isinstance(value, (list, tuple))
        and len(value) == 2
        and all(_is_native_finite_number(item) for item in value)
        and _is_native_finite_number(pair_x)
        and _is_native_finite_number(pair_y)
        and value[0] == pair_x
        and value[1] == pair_y
    )


def _has_exact_unit_scores(pair: Pair, evidence: dict[str, object]) -> bool:
    score_breakdown = evidence.get("score_breakdown")
    if not isinstance(score_breakdown, dict):
        return False
    for field in ("left_score", "right_score", "wire_score"):
        pair_score = getattr(pair, field)
        evidence_score = score_breakdown.get(field)
        if (
            not _is_native_finite_number(pair_score)
            or not _is_native_finite_number(evidence_score)
            or pair_score != 1.0
            or evidence_score != pair_score
        ):
            return False
    return pair.ambiguity_gap is None and score_breakdown.get("ambiguity_gap") is None


def _authoritative_strip_endpoint_bridge_identity(
    pair: Pair,
) -> tuple[str, str] | None:
    """Return the device scope and endpoint for a complete vertical ZK-to-n bridge."""

    evidence = pair.evidence
    if not isinstance(evidence, dict):
        return None
    if (
        pair.pair_kind != "component_mapping"
        or pair.status != "pass"
        or pair.confidence_bucket != "high"
        or not _is_native_finite_number(pair.confidence)
        or pair.confidence < 0.95
        or pair.confidence > 1.0
        or pair.selected_pair_candidate_id is not None
        or pair.left_candidate_id is not None
        or pair.right_candidate_id is not None
        or pair.alternative_pair_candidate_ids != []
        or evidence.get("source") != "component_mapping"
        or evidence.get("pair_kind") != "component_mapping"
        or evidence.get("component_submode") != "strip_two_port_endpoint_bridge"
        or evidence.get("line_orientation") != "strip_two_port_endpoint_bridge_vertical"
        or evidence.get("left_side_label") != "top_endpoint"
        or evidence.get("right_side_label") != "bottom_endpoint"
        or evidence.get("top_port") != "1"
        or evidence.get("bottom_port") != "2"
    ):
        return None

    required_text = (
        "component_block_name",
        "top_port_text_id",
        "bottom_port_text_id",
        "top_endpoint",
        "top_endpoint_raw",
        "top_endpoint_text_id",
        "bottom_endpoint",
        "bottom_endpoint_raw",
        "bottom_endpoint_text_id",
        "logical_endpoint",
        "external_endpoint",
        "line_group_id",
    )
    if any(
        not isinstance(evidence.get(field), str)
        or not evidence[field]
        or evidence[field] != evidence[field].strip()
        for field in required_text
    ):
        return None
    text_ids = {
        evidence["top_port_text_id"],
        evidence["bottom_port_text_id"],
        evidence["top_endpoint_text_id"],
        evidence["bottom_endpoint_text_id"],
    }
    supporting_line_ids = evidence.get("supporting_line_ids")
    if (
        len(text_ids) != 4
        or not isinstance(pair.line_group_id, str)
        or not pair.line_group_id
        or pair.line_group_id != evidence["line_group_id"]
        or not isinstance(supporting_line_ids, (list, tuple))
        or not supporting_line_ids
        or any(
            not isinstance(line_id, str) or not line_id or line_id != line_id.strip()
            for line_id in supporting_line_ids
        )
        or len(set(supporting_line_ids)) != len(supporting_line_ids)
    ):
        return None
    for coordinate_key in (
        "top_port_coord",
        "bottom_port_coord",
    ):
        coordinate = evidence.get(coordinate_key)
        if (
            not isinstance(coordinate, (list, tuple))
            or len(coordinate) != 2
            or not all(_is_native_finite_number(item) for item in coordinate)
        ):
            return None
    if (
        not _matches_exact_pair_coordinate(
            evidence.get("top_endpoint_coord"),
            pair.left_coord_x,
            pair.left_coord_y,
        )
        or not _matches_exact_pair_coordinate(
            evidence.get("bottom_endpoint_coord"),
            pair.right_coord_x,
            pair.right_coord_y,
        )
        or pair.left_text_id != evidence["top_endpoint_text_id"]
        or pair.right_text_id != evidence["bottom_endpoint_text_id"]
        or pair.left_value != evidence["top_endpoint"]
        or pair.left_value != evidence["top_endpoint_raw"]
        or pair.left_value != evidence["logical_endpoint"]
        or pair.right_value != evidence["bottom_endpoint"]
        or pair.right_value != evidence["bottom_endpoint_raw"]
        or pair.right_value != evidence["external_endpoint"]
        or not _has_exact_unit_scores(pair, evidence)
    ):
        return None

    top_match = re.fullmatch(
        r"(?P<prefix>\d+-\d+)ZK-(?P<port>\d+)",
        pair.left_value,
        flags=re.IGNORECASE,
    )
    bottom_match = re.fullmatch(
        r"(?P<prefix>\d+-\d+)n(?P<number>\d{3,})",
        pair.right_value,
        flags=re.IGNORECASE,
    )
    if (
        top_match is None
        or bottom_match is None
        or top_match.group("prefix").casefold() != bottom_match.group("prefix").casefold()
    ):
        return None
    return bottom_match.group("prefix").upper(), pair.right_value.upper()


def _authoritative_pluginless_backplate_endpoint_identity(
    pair: Pair,
) -> tuple[str, str] | None:
    """Return the device instance and endpoint for one complete pluginless table row."""

    evidence = pair.evidence
    if not isinstance(evidence, dict):
        return None
    if (
        pair.pair_kind != "table_mapping"
        or pair.status != "pass"
        or pair.confidence_bucket != "high"
        or not _is_native_finite_number(pair.confidence)
        or pair.confidence < 0.95
        or pair.confidence > 1.0
        or pair.selected_pair_candidate_id is not None
        or pair.left_candidate_id is not None
        or pair.right_candidate_id is not None
        or pair.alternative_pair_candidate_ids != []
        or pair.line_group_id not in {None, "nan"}
        or evidence.get("source") != "table_mapping"
        or evidence.get("pair_kind") != "table_mapping"
        or evidence.get("line_orientation") != "table"
        or evidence.get("left_side_label") != "logical_endpoint"
        or evidence.get("right_side_label") != "right_endpoint"
        or evidence.get("row_band_id") is not None
        or not _is_authoritative_table_mapping_group([pair])
        or not _has_exact_unit_scores(pair, evidence)
    ):
        return None
    mapping = _table_mapping_evidence(pair)
    if (
        mapping.get("mapping_mode") != "backplate_virtual_table"
        or mapping.get("plugin_slot") is not None
        or mapping.get("plugin_title") is not None
        or mapping.get("column_key") is not None
        or mapping.get("left_value") is not None
        or mapping.get("left_text_id") is not None
        or mapping.get("left_coord") is not None
    ):
        return None

    required_text = (
        "filename",
        "source_block_name",
        "header_prefix",
        "raw_header_text",
        "header_text_id",
        "raw_row_number",
        "middle_value",
        "middle_text_id",
        "logical_endpoint",
        "right_value",
        "right_text_id",
        "composite_device_instance",
    )
    if any(
        not isinstance(mapping.get(field), str)
        or not mapping[field]
        or mapping[field] != mapping[field].strip()
        for field in required_text
    ):
        return None
    row_number = mapping.get("row_number")
    if type(row_number) is not int or not 1 <= row_number <= 64:
        return None
    row_text = f"{row_number:02d}"
    header_prefix = mapping["header_prefix"]
    raw_header_text = mapping["raw_header_text"]
    device_instance = mapping["composite_device_instance"]
    device_match = re.fullmatch(r"(?P<prefix>\d+-\d+)n", device_instance, flags=re.IGNORECASE)
    header_suffix = raw_header_text[len(header_prefix) :] if raw_header_text.startswith(header_prefix) else ""
    if (
        device_match is None
        or re.fullmatch(r"[0-9A-Za-z]+", header_prefix) is None
        or mapping["raw_row_number"] != row_text
        or mapping["middle_value"] != row_text
        or mapping["logical_endpoint"].casefold()
        != f"{device_instance}/{header_prefix}-{row_text}".casefold()
        or raw_header_text != header_prefix
        and not (
            len(header_suffix) >= 3
            and header_suffix[0] in "(（"
            and header_suffix[-1] in ")）"
        )
    ):
        return None
    if (
        mapping.get("sheet_id") != pair.sheet_id
        or evidence.get("filename") != mapping["filename"]
        or evidence.get("sheet_no") != mapping.get("sheet_no")
        or pair.left_value != mapping["logical_endpoint"]
        or pair.right_value != mapping["right_value"]
        or pair.left_text_id != mapping["middle_text_id"]
        or pair.right_text_id != mapping["right_text_id"]
        or len({mapping["header_text_id"], mapping["middle_text_id"], mapping["right_text_id"]}) != 3
        or not _matches_exact_pair_coordinate(
            mapping.get("middle_coord"),
            pair.left_coord_x,
            pair.left_coord_y,
        )
        or not _matches_exact_pair_coordinate(
            mapping.get("right_coord"),
            pair.right_coord_x,
            pair.right_coord_y,
        )
    ):
        return None
    header_coord = mapping.get("header_coord")
    semantic_notes = mapping.get("semantic_notes")
    if (
        not isinstance(header_coord, (list, tuple))
        or len(header_coord) != 2
        or not all(_is_native_finite_number(value) for value in header_coord)
        or not isinstance(semantic_notes, list)
        or not semantic_notes
        or any(
            not isinstance(note, str) or not note or note != note.strip()
            for note in semantic_notes
        )
        or mapping.get("column_roles")
        != {
            "left": "virtual_row_number",
            "middle": "virtual_row_number",
            "right": "external_terminal_endpoint",
        }
    ):
        return None
    right_match = re.fullmatch(
        rf"{re.escape(device_instance)}(?P<number>\d{{3,}})",
        pair.right_value,
        flags=re.IGNORECASE,
    )
    if right_match is None:
        return None
    return device_instance.upper(), pair.right_value.upper()


def _is_authoritative_component_table_cross_diagram_endpoint_group(
    linked_pairs: list[Pair],
    all_pairs: list[Pair],
    *,
    shared_value: str,
) -> bool:
    """Accept two independent structured descriptions of one external endpoint.

    A component chain that starts from the shared endpoint on the component page
    remains visible because it may represent a real same-sheet branch.
    """

    if (
        len(linked_pairs) != 2
        or any(not isinstance(pair.pair_id, str) or not pair.pair_id for pair in linked_pairs)
        or len({pair.pair_id for pair in linked_pairs}) != len(linked_pairs)
    ):
        return False
    component_pairs = [pair for pair in linked_pairs if pair.pair_kind == "component_mapping"]
    table_pairs = [pair for pair in linked_pairs if pair.pair_kind == "table_mapping"]
    if len(component_pairs) != 1 or len(table_pairs) != 1:
        return False
    component_pair = component_pairs[0]
    table_pair = table_pairs[0]
    scope_ids = (
        component_pair.sheet_id,
        table_pair.sheet_id,
        component_pair.file_id,
        table_pair.file_id,
    )
    if (
        any(
            not isinstance(scope_id, str)
            or not scope_id
            or scope_id != scope_id.strip()
            for scope_id in scope_ids
        )
        or component_pair.sheet_id.casefold() == table_pair.sheet_id.casefold()
        or component_pair.file_id.casefold() == table_pair.file_id.casefold()
    ):
        return False
    if (
        component_pair.status != "pass"
        or not _is_native_finite_number(component_pair.confidence)
        or component_pair.confidence < 0.95
        or component_pair.confidence > 1.0
    ):
        return False
    if (
        table_pair.status != "pass"
        or not _is_native_finite_number(table_pair.confidence)
        or table_pair.confidence < 0.95
        or table_pair.confidence > 1.0
    ):
        return False
    if any(str(pair.right_value or "") != str(shared_value or "") for pair in linked_pairs):
        return False
    evidence = component_pair.evidence or {}
    geometry_signal = (
        str(evidence.get("mapping_mode") or "").startswith("accessory_backplate_")
        or str(evidence.get("recognition_mode") or "").startswith("geometry_owned_")
    )
    geometry_owned_identity = _authoritative_geometry_owned_component_identity(component_pair)
    endpoint_bridge_identity = _authoritative_strip_endpoint_bridge_identity(component_pair)
    if endpoint_bridge_identity is not None:
        table_identity = _authoritative_pluginless_backplate_endpoint_identity(table_pair)
        if table_identity != (
            f"{endpoint_bridge_identity[0]}N",
            endpoint_bridge_identity[1],
        ):
            return False
        component_identity = endpoint_bridge_identity
    elif geometry_signal:
        component_identity = geometry_owned_identity
    else:
        component_identity = _authoritative_kk_component_identity(
            component_pair
        ) or _authoritative_strip_component_identity(component_pair) or _authoritative_superworks_component_identity(component_pair)
    if component_identity is None:
        return False
    if not _is_authoritative_table_mapping_group([table_pair]):
        return False
    table_mode = _table_mapping_evidence(table_pair).get("mapping_mode")
    if table_mode not in {"backplate_virtual_table", "terminal_header_table"}:
        return False
    if (
        table_mode == "backplate_virtual_table"
        and _is_same_scoped_n_terminal_transition(
            table_pair.left_value,
            table_pair.right_value,
        )
        and not _is_authoritative_backplate_virtual_endpoint_bridge(table_pair)
    ):
        return False
    for pair in all_pairs:
        if pair.pair_id == component_pair.pair_id or pair.sheet_id != component_pair.sheet_id:
            continue
        if (
            pair.pair_kind == "component_mapping"
            and pair.status == "pass"
            and _is_native_finite_number(pair.confidence)
            and pair.confidence >= 0.95
            and pair.confidence <= 1.0
            and (pair.evidence or {}).get("source") == "component_mapping"
            and _terminal_endpoint_identity(pair.left_value)
            == _terminal_endpoint_identity(shared_value)
        ):
            # A strip component may describe all neighboring ports in one
            # comma-separated label.  Accept the shared endpoint only when
            # that outgoing group closes the graph by naming every incoming
            # component/table source (display separators are normalized).
            outgoing = [
                candidate
                for candidate in all_pairs
                if candidate.sheet_id == component_pair.sheet_id
                and candidate.pair_kind == "component_mapping"
                and _terminal_endpoint_identity(candidate.left_value)
                == _terminal_endpoint_identity(shared_value)
            ]
            incoming_sources = {
                _terminal_endpoint_identity(candidate.left_value)
                for candidate in linked_pairs
            }
            outgoing_targets = {
                _terminal_endpoint_identity(candidate.right_value)
                for candidate in outgoing
            }
            if geometry_owned_identity is not None:
                authoritative_outgoing = (
                    _is_authoritative_geometry_owned_comma_component_mapping_group(outgoing)
                )
            else:
                authoritative_outgoing = _is_authoritative_comma_component_mapping_group(outgoing)
            if not authoritative_outgoing:
                return False
            if not incoming_sources or outgoing_targets != incoming_sources:
                return False
    return True


def _is_authoritative_backplate_virtual_endpoint_bridge(pair: Pair) -> bool:
    """Prove a virtual backplate row is an independent endpoint description."""

    mapping = _table_mapping_evidence(pair)
    if mapping.get("mapping_mode") != "backplate_virtual_table":
        return False
    required_text = (
        "source_block_name",
        "raw_header_text",
        "header_prefix",
        "header_text_id",
        "raw_row_number",
        "middle_value",
        "middle_text_id",
        "logical_endpoint",
        "right_value",
        "right_text_id",
        "composite_device_instance",
        "plugin_title",
    )
    if not all(str(mapping.get(key) or "").strip() for key in required_text):
        return False
    if mapping.get("row_number") is None or mapping.get("plugin_slot") is None:
        return False

    row_number = mapping.get("row_number")
    if isinstance(row_number, bool) or not isinstance(row_number, int) or not 1 <= row_number <= 64:
        return False
    row_number_text = f"{row_number:02d}"
    raw_row_text = mapping.get("raw_row_number")
    middle_value_text = mapping.get("middle_value")
    if not isinstance(raw_row_text, str) or not isinstance(middle_value_text, str):
        return False
    device_instance = str(mapping.get("composite_device_instance")).strip()
    plugin_slot = str(mapping.get("plugin_slot")).strip()
    header_prefix = str(mapping.get("header_prefix")).strip()
    logical_endpoint = str(mapping.get("logical_endpoint")).strip()
    if raw_row_text != row_number_text or middle_value_text != row_number_text:
        return False
    if header_prefix.casefold() != f"{device_instance}{plugin_slot}".casefold():
        return False
    if logical_endpoint.casefold() != f"{header_prefix}{row_number_text}".casefold():
        return False
    if str(pair.left_value or "").strip().casefold() != logical_endpoint.casefold():
        return False
    if str(pair.right_value or "").strip() != str(mapping.get("right_value")).strip():
        return False
    if str(mapping.get("raw_header_text")).strip().casefold() != str(
        mapping.get("plugin_title")
    ).strip().casefold():
        return False

    semantic_notes = mapping.get("semantic_notes")
    if not isinstance(semantic_notes, list) or not any(
        str(note or "").strip() for note in semantic_notes
    ):
        return False
    column_roles = mapping.get("column_roles")
    return bool(
        isinstance(column_roles, dict)
        and column_roles.get("left") == "virtual_row_number"
        and column_roles.get("middle") == "virtual_row_number"
        and column_roles.get("right") == "external_terminal_endpoint"
    )


def _is_same_scoped_n_terminal_transition(left_value: object, right_value: object) -> bool:
    """Keep same-device n-terminal transitions visible for contradiction review."""

    left_match = re.fullmatch(r"(?P<scope>.+N)(?P<number>\d+)", str(left_value or "").upper())
    right_match = re.fullmatch(r"(?P<scope>.+N)(?P<number>\d+)", str(right_value or "").upper())
    return bool(
        left_match
        and right_match
        and left_match.group("scope") == right_match.group("scope")
        and left_match.group("number") != right_match.group("number")
    )


def _is_page_local_numeric_three_column_group(
    linked_pairs: list[Pair],
    left_value: str,
) -> bool:
    """Bare middle-row numbers in unrelated tables are not global endpoints."""

    if not str(left_value or "").isdigit() or len(linked_pairs) < 2:
        return False
    sheet_ids: set[str] = set()
    for pair in linked_pairs:
        if str(pair.left_value or "") != str(left_value):
            return False
        sheet_ids.add(str(pair.sheet_id or ""))
        if not _is_page_local_numeric_three_column_pair(pair):
            return False
    return len(sheet_ids) == len(linked_pairs)


def _is_page_local_numeric_three_column_many_to_one_group(
    linked_pairs: list[Pair],
    right_value: str,
) -> bool:
    """Do not globally merge bare outer numbers from different table pages."""

    if not str(right_value or "") or len(linked_pairs) < 2:
        return False
    sheet_ids = {str(pair.sheet_id or "") for pair in linked_pairs}
    return (
        len(sheet_ids) == len(linked_pairs)
        and all(str(pair.right_value or "") == str(right_value) for pair in linked_pairs)
        and all(_is_page_local_numeric_three_column_pair(pair) for pair in linked_pairs)
    )


def _is_page_local_numeric_three_column_pair(pair: Pair) -> bool:
    if pair.pair_kind != "table_mapping":
        return False
    mapping = _table_mapping_evidence(pair)
    if mapping.get("mapping_mode") != "numeric_three_column":
        return False
    if mapping.get("header_prefix") or mapping.get("logical_endpoint"):
        return False
    if str(mapping.get("middle_value") or "") != str(pair.left_value or ""):
        return False
    if str(mapping.get("right_value") or "") != str(pair.right_value or ""):
        return False
    if not mapping.get("middle_text_id") or not mapping.get("right_text_id"):
        return False
    try:
        if int(mapping.get("row_index")) < 0:
            return False
    except (TypeError, ValueError):
        return False
    return mapping.get("column_roles") == {
        "left": "numeric_outer",
        "middle": "numeric_center",
        "right": "numeric_outer",
    }


def _is_authoritative_terminal_header_reciprocal_chain_group(
    linked_pairs: list[Pair],
    all_pairs: list[Pair],
    shared_value: str,
) -> bool:
    """Accept a reciprocal terminal-strip chain repeated on opposite sides."""

    if len(linked_pairs) < 2:
        return False
    row_numbers: set[int] = set()
    header_ids: set[str] = set()
    endpoint_ids: set[str] = set()
    source_endpoint_keys: set[str] = set()
    for pair in linked_pairs:
        if not _is_authoritative_table_mapping_group([pair]):
            return False
        mapping = _table_mapping_evidence(pair)
        if mapping.get("mapping_mode") != "terminal_header_table":
            return False
        if mapping.get("has_shuoming_column") is not True or not mapping.get("shuoming_text_id"):
            return False
        if _terminal_endpoint_identity(mapping.get("logical_endpoint")) != _terminal_endpoint_identity(pair.left_value):
            return False
        if _terminal_endpoint_identity(mapping.get("left_value") or mapping.get("right_value")) != _terminal_endpoint_identity(shared_value):
            return False
        left_text_id = str(mapping.get("left_text_id") or "")
        right_text_id = str(mapping.get("right_text_id") or "")
        if left_text_id and not right_text_id:
            endpoint_ids.add(left_text_id)
        elif right_text_id and not left_text_id:
            endpoint_ids.add(right_text_id)
        else:
            return False
        try:
            row_numbers.add(int(mapping.get("row_number")))
        except (TypeError, ValueError):
            return False
        header_id = str(mapping.get("header_text_id") or "")
        if not header_id:
            return False
        header_ids.add(header_id)
        source_endpoint_keys.add(_terminal_endpoint_identity(pair.left_value))
    if not (
        len(header_ids) == len(linked_pairs)
        and len(endpoint_ids) == len(linked_pairs)
        and len(source_endpoint_keys) == len(linked_pairs)
        and "" not in source_endpoint_keys
    ):
        return False

    # The shared text must itself be an extracted terminal-header logical port
    # on the same sheet, and that reciprocal strip must point back to both
    # source ports.  This proves a closed U1D <-> U2D <-> U3D terminal chain
    # instead of suppressing an unrelated same-row many-to-one coincidence.
    shared_key = _terminal_endpoint_identity(shared_value)
    reciprocal_targets: set[str] = set()
    reciprocal_rows: set[tuple[str, str, str, str]] = set()
    for pair in all_pairs:
        if pair.pair_kind != "table_mapping":
            continue
        mapping = _table_mapping_evidence(pair)
        if mapping.get("mapping_mode") != "terminal_header_table":
            continue
        if mapping.get("has_shuoming_column") is not True or not mapping.get("shuoming_text_id"):
            continue
        if _terminal_endpoint_identity(mapping.get("logical_endpoint")) != shared_key:
            continue
        if not _is_authoritative_table_mapping_group([pair]):
            continue
        reciprocal_rows.add((pair.sheet_id, pair.file_id,
                             str(mapping.get("header_text_id") or ""),
                             str(mapping.get("middle_text_id") or "")))
        reciprocal_targets.add(_terminal_endpoint_identity(pair.right_value))
    # Cross-page continuation and different terminal numbers are valid only
    # when one physical reciprocal row explicitly closes every source claim.
    return len(reciprocal_rows) == 1 and reciprocal_targets == source_endpoint_keys


def _is_authoritative_terminal_header_reciprocal_physical_cluster_group(
    linked_pairs: list[Pair],
    all_pairs: list[Pair],
    shared_value: str,
) -> bool:
    """Accept physical terminal clusters closed by one reciprocal two-sided row."""

    if len(linked_pairs) < 3:
        return False
    scope_keys = {
        (str(pair.sheet_id or ""), str(pair.file_id or ""))
        for pair in linked_pairs
    }
    if len(scope_keys) != 1 or any(not value.strip() for value in next(iter(scope_keys))):
        return False
    pair_ids = [pair.pair_id for pair in linked_pairs]
    if any(not isinstance(pair_id, str) or not pair_id.strip() for pair_id in pair_ids):
        return False
    if len(set(pair_ids)) != len(pair_ids):
        return False

    shared_key = _terminal_reciprocal_identity(shared_value)
    if not shared_key:
        return False
    source_keys: set[str] = set()
    physical_clusters: dict[tuple[str, float | int, float | int], set[str]] = defaultdict(set)
    for pair in linked_pairs:
        fact = _authoritative_terminal_header_endpoint_fact(pair)
        if fact is None:
            return False
        source_key, endpoint_key, _, _ = fact
        mapping = _table_mapping_evidence(pair)
        mapped_endpoint = mapping.get("left_value") or mapping.get("right_value")
        if mapped_endpoint != shared_value or pair.right_value != shared_value:
            return False
        source_keys.add(source_key)
        physical_clusters[endpoint_key].add(source_key)
    if len(source_keys) != len(linked_pairs) or len(physical_clusters) < 2:
        return False

    sheet_id, file_id = next(iter(scope_keys))
    reciprocal_pairs = [
        pair
        for pair in all_pairs
        if str(pair.sheet_id or "") == sheet_id
        and str(pair.file_id or "") == file_id
        and _terminal_reciprocal_identity(pair.left_value) == shared_key
    ]
    if len(reciprocal_pairs) != 2:
        return False
    reciprocal_pair_ids = [pair.pair_id for pair in reciprocal_pairs]
    if (
        any(not isinstance(pair_id, str) or not pair_id.strip() for pair_id in reciprocal_pair_ids)
        or len(set(reciprocal_pair_ids)) != len(reciprocal_pair_ids)
        or set(reciprocal_pair_ids).intersection(pair_ids)
    ):
        return False
    if not _is_authoritative_table_mapping_group(reciprocal_pairs):
        return False

    reciprocal_targets: set[str] = set()
    reciprocal_endpoint_keys: set[tuple[str, float | int, float | int]] = set()
    reciprocal_sides: set[str] = set()
    reciprocal_rows: set[tuple[int, str, float | int, float | int]] = set()
    for pair in reciprocal_pairs:
        fact = _authoritative_terminal_header_endpoint_fact(pair)
        if fact is None:
            return False
        reciprocal_source, endpoint_key, side, row_number = fact
        if reciprocal_source != shared_key:
            return False
        target_key = _terminal_reciprocal_identity(pair.right_value)
        if not target_key:
            return False
        reciprocal_targets.add(target_key)
        reciprocal_endpoint_keys.add(endpoint_key)
        reciprocal_sides.add(side)
        reciprocal_rows.add(row_number)
    if (
        reciprocal_sides != {"left", "right"}
        or len(reciprocal_rows) != 1
        or len(reciprocal_endpoint_keys) != len(reciprocal_pairs)
        or len(reciprocal_targets) != len(reciprocal_pairs)
        or len(reciprocal_targets) != len(physical_clusters)
        or not reciprocal_targets.issubset(source_keys)
    ):
        return False

    cluster_targets = {
        next(iter(intersection))
        for sources in physical_clusters.values()
        if len(intersection := sources.intersection(reciprocal_targets)) == 1
    }
    return len(cluster_targets) == len(physical_clusters) and cluster_targets == reciprocal_targets


def _authoritative_terminal_header_endpoint_fact(
    pair: Pair,
) -> tuple[
    str,
    tuple[str, float | int, float | int],
    str,
    tuple[int, str, float | int, float | int],
] | None:
    evidence = pair.evidence or {}
    if (
        pair.pair_kind != "table_mapping"
        or evidence.get("source") != "table_mapping"
        or pair.status != "pass"
        or not _is_native_finite_number(pair.confidence)
        or pair.confidence < 0.95
        or pair.confidence > 1.0
        or not _is_authoritative_table_mapping_group([pair])
    ):
        return None
    mapping = _table_mapping_evidence(pair)
    if (
        mapping.get("mapping_mode") != "terminal_header_table"
        or not isinstance(mapping.get("header_prefix"), str)
        or not mapping.get("header_prefix").strip()
        or not isinstance(mapping.get("header_text_id"), str)
        or not mapping.get("header_text_id").strip()
        or mapping.get("has_shuoming_column") is not True
        or not isinstance(mapping.get("shuoming_text_id"), str)
        or not mapping.get("shuoming_text_id").strip()
        or mapping.get("endpoint_column_authority")
        != "nearest_header_or_named_row"
    ):
        return None
    row_number = mapping.get("row_number")
    middle_value = mapping.get("middle_value")
    middle_text_id = mapping.get("middle_text_id")
    middle_coord = mapping.get("middle_coord")
    if (
        type(row_number) is not int
        or row_number < 1
        or not isinstance(middle_value, str)
        or middle_value != str(row_number)
        or not isinstance(middle_text_id, str)
        or not middle_text_id.strip()
        or not isinstance(middle_coord, (list, tuple))
        or len(middle_coord) != 2
        or not all(_is_native_finite_number(value) for value in middle_coord)
        or not all(
            _is_native_finite_number(value)
            for value in (pair.left_coord_x, pair.left_coord_y)
        )
        or pair.left_text_id != middle_text_id
        or pair.left_coord_x != middle_coord[0]
        or pair.left_coord_y != middle_coord[1]
    ):
        return None
    source_key = _terminal_reciprocal_identity(pair.left_value)
    if (
        not source_key
        or _terminal_reciprocal_identity(mapping.get("logical_endpoint")) != source_key
        or _terminal_reciprocal_identity(f"{mapping.get('header_prefix')}{row_number}")
        != source_key
    ):
        return None

    column_roles = mapping.get("column_roles")
    if not isinstance(column_roles, dict):
        return None
    if column_roles.get("left") == "terminal_endpoint" and column_roles.get("right") == "empty":
        side, other_side = "left", "right"
    elif column_roles.get("right") == "terminal_endpoint" and column_roles.get("left") == "empty":
        side, other_side = "right", "left"
    else:
        return None
    endpoint_value = mapping.get(f"{side}_value")
    text_id = mapping.get(f"{side}_text_id")
    coord = mapping.get(f"{side}_coord")
    if (
        endpoint_value != pair.right_value
        or not isinstance(text_id, str)
        or not text_id.strip()
        or not isinstance(coord, (list, tuple))
        or len(coord) != 2
        or not all(_is_native_finite_number(value) for value in coord)
        or not all(
            _is_native_finite_number(value)
            for value in (pair.right_coord_x, pair.right_coord_y)
        )
        or pair.right_text_id != text_id
        or pair.right_coord_x != coord[0]
        or pair.right_coord_y != coord[1]
        or any(mapping.get(f"{other_side}_{field}") is not None for field in ("value", "text_id", "coord"))
    ):
        return None
    row_key = (row_number, middle_text_id, middle_coord[0], middle_coord[1])
    return source_key, (text_id, coord[0], coord[1]), side, row_key


def _terminal_reciprocal_identity(value: object) -> str:
    """Normalize only the optional hyphens emitted in terminal references."""

    if not isinstance(value, str) or not value or value != value.strip():
        return ""
    if re.fullmatch(r"[0-9A-Za-z-]+", value) is None:
        return ""
    return value.upper().replace("-", "")


def _terminal_endpoint_identity(value: object) -> str:
    """Normalize display-only separators in terminal endpoint references."""

    return re.sub(r"[^0-9A-Z]", "", str(value or "").upper())


def _is_authoritative_terminal_backplate_bridge_group(linked_pairs: list[Pair]) -> bool:
    """Accept redundant terminal-strip/backplate descriptions of one endpoint.

    Each pair must independently satisfy the strict authoritative table contract;
    the mixed group is then a cross-diagram bridge, not an electrical union or a
    generic many-to-one conflict.
    """

    if len(linked_pairs) < 2:
        return False
    modes: set[str] = set()
    for pair in linked_pairs:
        if not _is_authoritative_table_mapping_group([pair]):
            return False
        mapping = _table_mapping_evidence(pair)
        modes.add(str(mapping.get("mapping_mode") or ""))
    return modes == {"terminal_header_table", "backplate_virtual_table"}


def _is_authoritative_comma_component_mapping_group(linked_pairs: list[Pair]) -> bool:
    """Accept complete component-chain facts sourced from comma endpoint groups."""

    if len(linked_pairs) < 2:
        return False
    has_comma_group = False
    for pair in linked_pairs:
        if not _is_authoritative_component_mapping_pair(pair):
            return False
        evidence = pair.evidence or {}
        raw_endpoint = str(evidence.get("external_endpoint_raw") or "")
        if "," in raw_endpoint or "，" in raw_endpoint:
            has_comma_group = True
    return has_comma_group


def _is_authoritative_geometry_owned_comma_component_mapping_group(
    linked_pairs: list[Pair],
) -> bool:
    """Validate every split row from one geometry-owned raw comma label."""

    if len(linked_pairs) < 2:
        return False
    group_keys: set[tuple[str, str, str, str, float, float, str, str, float, float]] = set()
    split_identities: set[str] = set()
    raw_token_identities: set[str] | None = None
    for pair in linked_pairs:
        if _authoritative_geometry_owned_component_identity(pair) is None:
            return False
        evidence = pair.evidence or {}
        raw_endpoint = str(evidence.get("external_endpoint_raw") or "").strip()
        if "," not in raw_endpoint and "，" not in raw_endpoint:
            return False
        tokens = [token.strip() for token in re.split(r"[,，]", raw_endpoint)]
        token_identities = {_terminal_endpoint_identity(token) for token in tokens}
        split_identity = _terminal_endpoint_identity(evidence.get("external_endpoint_split"))
        if (
            any(not token for token in tokens)
            or "" in token_identities
            or split_identity not in token_identities
        ):
            return False
        current_group_key = (
            str(pair.sheet_id or ""),
            str(pair.file_id or ""),
            str(pair.left_value or ""),
            str(pair.left_text_id or ""),
            float(pair.left_coord_x),
            float(pair.left_coord_y),
            str(evidence.get("external_endpoint_text_id") or ""),
            raw_endpoint,
            float(pair.right_coord_x),
            float(pair.right_coord_y),
        )
        group_keys.add(current_group_key)
        split_identities.add(split_identity)
        if raw_token_identities is None:
            raw_token_identities = token_identities
        elif raw_token_identities != token_identities:
            return False
    return (
        len(group_keys) == 1
        and raw_token_identities is not None
        and len(raw_token_identities) >= 2
        and split_identities == raw_token_identities
    )


def _is_authoritative_component_mapping_pair(pair: Pair) -> bool:
    """Validate one complete high-confidence strip-component mapping edge."""

    if (
        getattr(pair, "pair_kind", "ordinary_pair") != "component_mapping"
        or pair.status != "pass"
        or float(pair.confidence or 0.0) < 0.95
    ):
        return False
    evidence = pair.evidence or {}
    # G1: a SuperWORKS connect-line port whose identity is authoritative is a
    # complete strip-component mapping edge (same contract as the legacy one).
    if (
        evidence.get("component_submode") == "superworks_connect_line_port"
        and evidence.get("structured_source") == "component_mapping"
        and _authoritative_superworks_component_identity(pair) is not None
    ):
        return True
    if evidence.get("source")=="superworks":
        return _superworks_structured_source_kind(pair)=="component_mapping"
    if str(evidence.get("mapping_mode") or "").startswith("accessory_backplate_"):
        return False
    if str(evidence.get("recognition_mode") or "").startswith("geometry_owned_"):
        return False
    if (
        evidence.get("source") != "component_mapping"
        or evidence.get("component_submode") != "strip_two_port_component"
        or str(evidence.get("logical_endpoint") or "") != str(pair.left_value or "")
        or str(evidence.get("external_endpoint") or "") != str(pair.right_value or "")
    ):
        return False
    if not all(
        evidence.get(key)
        for key in (
            "component_body",
            "component_body_text_id",
            "component_port",
            "component_port_text_id",
            "component_block_name",
            "external_endpoint_text_id",
            "line_group_id",
            "supporting_line_ids",
        )
    ):
        return False
    raw_endpoint = str(evidence.get("external_endpoint_raw") or "")
    split_endpoint = str(evidence.get("external_endpoint_split") or "")
    return bool(raw_endpoint) and split_endpoint == str(pair.right_value or "")


def _structured_mapping_shared_endpoint_scope_info(
    linked_pairs: list[Pair],
    *,
    shared_value: str,
) -> dict[str, object] | None:
    if not linked_pairs:
        return None

    pair_kinds = {getattr(pair, "pair_kind", "ordinary_pair") for pair in linked_pairs}
    if not pair_kinds.issubset({"table_mapping", "component_mapping"}):
        return None

    table_modes: set[str] = set()
    component_submodes: set[str] = set()
    source_block_names: set[str] = set()
    header_prefixes: set[str] = set()
    logical_endpoints: set[str] = set()
    filenames: set[str] = set()
    for pair in linked_pairs:
        if pair.right_value != shared_value:
            return None
        if pair.left_value:
            logical_endpoints.add(str(pair.left_value))
        evidence = pair.evidence or {}
        filename = evidence.get("filename")
        if filename:
            filenames.add(str(filename))

        if getattr(pair, "pair_kind", "ordinary_pair") == "table_mapping":
            mapping = _table_mapping_evidence(pair)
            mode = mapping.get("mapping_mode")
            if isinstance(mode, str) and mode:
                table_modes.add(mode)
            source_block_name = mapping.get("source_block_name")
            if source_block_name:
                source_block_names.add(str(source_block_name))
            header_prefix = mapping.get("header_prefix")
            if header_prefix:
                header_prefixes.add(str(header_prefix))
        elif getattr(pair, "pair_kind", "ordinary_pair") == "component_mapping":
            submode = evidence.get("component_submode") or evidence.get("submode")
            if isinstance(submode, str) and submode:
                component_submodes.add(submode)

    if "backplate_virtual_table" in table_modes:
        structured_scope_kind = (
            "backplate_table_shared_endpoint"
            if pair_kinds == {"table_mapping"}
            else "backplate_table_component_shared_endpoint"
        )
        classification = "backplate_structured_shared_endpoint_review"
    elif (
        pair_kinds == {"component_mapping", "table_mapping"}
        and table_modes == {"terminal_header_table"}
    ):
        structured_scope_kind = "terminal_header_component_shared_endpoint"
        classification = "terminal_header_component_shared_endpoint_review"
    else:
        return None

    result: dict[str, object] = {
        "shared_endpoint": shared_value,
        "pair_kinds": sorted(str(kind) for kind in pair_kinds),
        "many_to_one_classification": classification,
        "structured_scope_kind": structured_scope_kind,
        "logical_endpoints": sorted(logical_endpoints),
    }
    if table_modes:
        result["table_mapping_modes"] = sorted(table_modes)
    if component_submodes:
        result["component_submodes"] = sorted(component_submodes)
    if source_block_names:
        result["source_block_names"] = sorted(source_block_names)
    if header_prefixes:
        result["header_prefixes"] = sorted(header_prefixes)
    if filenames:
        result["filenames"] = sorted(filenames)
    return result


def _structured_mapping_shared_endpoint_issue_text(
    shared_value: str,
    structured_scope_info: dict[str, object],
) -> dict[str, str]:
    structured_scope_kind = structured_scope_info.get("structured_scope_kind")
    if structured_scope_kind == "backplate_table_shared_endpoint":
        return {
            "message": f"Backplate table mappings share endpoint {shared_value} across table scopes.",
            "title": "背板表格共享端点待复核",
            "explanation": (
                "多个背板虚拟表格或端子表结构化映射共同指向同一个外部端点。"
                "这通常是表格作用域、表头或行号复用造成的结构化共享端点现象，"
                "应按表格证据复核，而不是按普通线端多对一直接解释。"
            ),
            "recommended_action": "核对共享端点、背板表格行、端子表行、source block 和表头前缀，确认这些表格关系是否共同引用同一物理端子。",
        }
    if structured_scope_kind == "terminal_header_component_shared_endpoint":
        return {
            "message": f"Terminal header table and component mappings share endpoint {shared_value}.",
            "title": "端子表组件共享端点待复核",
            "explanation": (
                "端子表 terminal_header_table 映射与元件端口 component_mapping 共同指向同一个端点。"
                "这通常表示端子表行与元件端口在同一接线端汇合，应按结构化证据复核，"
                "而不是按普通线端多对一直接解释。"
            ),
            "recommended_action": "核对共享端点、端子表表头/行号、组件本体和端口序号，确认这些结构化关系是否共同引用同一物理端子。",
        }
    return {
        "message": f"Backplate structured mappings share endpoint {shared_value} across table/component scopes.",
        "title": "背板结构化端点汇合待复核",
        "explanation": (
            "背板虚拟表格与其他结构化 table/component 映射共同指向同一个外部端点。"
            "这通常是背板表格、端子表或元件端口在同一物理端子处汇合的作用域现象，"
            "应按结构化证据复核，而不是按普通线端多对一直接解释。"
        ),
        "recommended_action": "核对共享端点、背板表格行、端子表行和元件端口，确认这些结构化关系是否共同引用同一物理端子。",
    }


def _backplate_virtual_table_same_sheet_scope_info(linked_pairs: list[Pair]) -> dict[str, object] | None:
    if not linked_pairs:
        return None
    if len({pair.sheet_id for pair in linked_pairs}) != 1:
        return None
    if not _is_backplate_virtual_table_scope_review(linked_pairs):
        return None

    mappings = [_table_mapping_evidence(pair) for pair in linked_pairs]
    source_block_names = _sorted_mapping_values(mappings, "source_block_name")
    header_prefixes = _sorted_mapping_values(mappings, "header_prefix")
    raw_header_texts = _sorted_mapping_values(mappings, "raw_header_text")
    header_text_ids = _sorted_mapping_values(mappings, "header_text_id")
    header_coords = sorted(
        {
            _format_coord(mapping.get("header_coord"))
            for mapping in mappings
            if _format_coord(mapping.get("header_coord")) is not None
        }
    )
    row_numbers = sorted(
        {
            str(mapping.get("row_number"))
            for mapping in mappings
            if mapping.get("row_number") is not None
        }
    )

    # Same-sheet backplate fanout is only treated as scope review when there is
    # evidence of multiple table regions or block/header scopes.
    scope_variants = [
        len(source_block_names),
        len(raw_header_texts),
        len(header_text_ids),
        len(header_coords),
    ]
    if max(scope_variants, default=0) <= 1:
        return None

    semantic_notes = sorted(
        {
            str(note)
            for mapping in mappings
            for note in (
                mapping.get("semantic_notes")
                if isinstance(mapping.get("semantic_notes"), list)
                else []
            )
            if note is not None
        }
    )
    result: dict[str, object] = {
        "table_mapping_mode": "backplate_virtual_table",
        "backplate_scope_kind": "same_sheet_virtual_table",
        "source_block_names": source_block_names,
        "header_prefixes": header_prefixes,
        "raw_header_texts": raw_header_texts,
        "header_text_ids": header_text_ids,
        "header_coords": header_coords,
        "row_numbers": row_numbers,
    }
    if semantic_notes:
        result["semantic_notes"] = semantic_notes
    return result


def _sorted_mapping_values(mappings: list[dict[str, object]], key: str) -> list[str]:
    return sorted({str(mapping.get(key)) for mapping in mappings if mapping.get(key) is not None})


def _format_coord(value: object) -> str | None:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    x, y = value
    if not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
        return None
    return f"{x:.3f},{y:.3f}"


def _table_mapping_evidence(pair: Pair) -> dict[str, object]:
    evidence = pair.evidence or {}
    table_mapping = evidence.get("table_mapping")
    if isinstance(table_mapping, dict):
        return table_mapping
    return {}


def _ordinary_pair_eligible(pair: Pair) -> bool:
    if getattr(pair, "pair_kind", "ordinary_pair") != "ordinary_pair":
        return False
    return pair.evidence.get("ordinary_pair_eligible", True) is not False


def _structured_source_kind(pair: Pair) -> str | None:
    source = pair.evidence.get("source")
    if isinstance(source, str) and source in _HIGH_CONFIDENCE_STRUCTURED_SOURCES:
        return source
    if _is_superworks_pair(pair):
        return _superworks_structured_source_kind(pair)
    pair_kind = getattr(pair, "pair_kind", "ordinary_pair")
    if isinstance(pair_kind, str) and pair_kind in _HIGH_CONFIDENCE_STRUCTURED_SOURCES:
        return pair_kind
    return None


def _run_sheet_page_mismatch(context: RuleContext) -> list[Issue]:
    """R-SHEET-PAGE-MISMATCH：文件名页码与标题栏页码不一致。

    触发条件：当 page_no_source 包含 filename 和 title_block 两个来源，
    且两者解析出的页码不一致时，输出 major 级 issue。
    """
    issues: list[Issue] = []
    for sheet in context.sheets:
        filename_page_no = _extract_filename_page_no(sheet.filename)
        title_block_page_no = _extract_title_block_page_no(sheet)
        if filename_page_no is None or title_block_page_no is None:
            continue
        if filename_page_no == title_block_page_no:
            continue
        issue_id = context.issue_factory.issue_ids.next()
        evidence = {
            "filename": sheet.filename,
            "sheet_no": sheet.sheet_no,
            "sheet_order": sheet.sheet_order,
            "filename_page_no": filename_page_no,
            "title_block_page_no": title_block_page_no,
            "page_no_source": sheet.page_no_source,
        }
        issues.append(
            Issue(
                issue_id=issue_id,
                rule_id="R-SHEET-PAGE-MISMATCH",
                severity="major",
                status="open",
                confidence=0.9,
                message=f"Filename page no '{filename_page_no}' differs from title block page no '{title_block_page_no}'.",
                sheet_id=sheet.sheet_id,
                file_id=sheet.file_id,
                pair_id=None,
                line_group_id=None,
                left_value=None,
                right_value=None,
                filename=sheet.filename,
                sheet_no=sheet.sheet_no,
                sheet_order=sheet.sheet_order,
                rationale="filename_title_block_page_mismatch",
                evidence=evidence,
                issue_type="sheet_page_mismatch",
                title="页码不一致",
                summary=f"文件名页码 {filename_page_no} 与标题栏页码 {title_block_page_no} 不一致。",
                explanation="文件名推断的页码与标题栏推断的页码不匹配，可能存在命名错误或标题栏填写错误。",
                recommended_action="核对文件名与标题栏页码，确认哪个是正确的页码并修正另一个。",
                primary_pair_id=None,
                related_pair_ids=[],
                sheet_ids=[sheet.sheet_id] if sheet.sheet_id else [],
                values=[filename_page_no, title_block_page_no],
                evidence_refs=[
                    {
                        "sheet_id": sheet.sheet_id,
                        "filename": sheet.filename,
                        "sheet_no": sheet.sheet_no,
                        "sheet_order": sheet.sheet_order,
                    }
                ],
            )
        )
    return issues


def _extract_filename_page_no(filename: str) -> str | None:
    """从文件名前缀提取页码，例如 '08 测控1开入回路图1.dwg' -> '08'。"""
    if not filename:
        return None
    # 取文件名开头连续数字
    stripped = filename.strip()
    digits = ""
    for char in stripped:
        if char.isdigit():
            digits += char
        else:
            break
    return digits if digits else None


def _extract_title_block_page_no(sheet: SheetRecord) -> str | None:
    """从 sheet_no 提取标题栏页码。

    当 page_no_source 标记为 title_block 时，sheet_no 即来自标题栏；
    当 page_no_source 为 filename 时，sheet_no 也可能来自文件名。
    这里保守地返回 sheet_no，让上游对比逻辑只在两者都有值时触发。
    """
    if sheet.page_no_source not in {"title_block", "filename", "prj"}:
        return None
    return sheet.sheet_no


def _graph_maps(
    pairs: list[Pair],
) -> tuple[PairGraphSummary, dict[str, list[Pair]], dict[str, list[Pair]]]:
    summary = build_pair_graph(pairs, endpoint_value=audit_endpoint_value)
    left_to_pairs = defaultdict(list)
    right_to_pairs = defaultdict(list)
    for pair in pairs:
        left_to_pairs[audit_endpoint_value(pair, "left")].append(pair)
        right_to_pairs[audit_endpoint_value(pair, "right")].append(pair)
    return summary, left_to_pairs, right_to_pairs


def _one_to_many_branch_left_values(config: dict) -> set[str]:
    configured = config.get("rules", {}).get("one_to_many_branch_left_values", [])
    return {str(value) for value in configured if value is not None}


def _is_same_sheet_strip_two_port_component_mapping(linked_pairs: list[Pair]) -> bool:
    if not linked_pairs:
        return False
    if len({pair.sheet_id for pair in linked_pairs}) != 1:
        return False
    return all(
        pair.pair_kind == "component_mapping"
        and (pair.evidence or {}).get("component_submode") == "strip_two_port_component"
        for pair in linked_pairs
    )


def _is_geometry_owned_accessory_component_group(
    linked_pairs: list[Pair],
    all_pairs: list[Pair] | None = None,
) -> bool:
    """Validate geometry-owned shared endpoints and every comma group they use."""

    if not linked_pairs:
        return False
    if any(_authoritative_geometry_owned_component_identity(pair) is None for pair in linked_pairs):
        return False
    available_pairs = all_pairs if all_pairs is not None else linked_pairs
    comma_group_seen = False
    for pair in linked_pairs:
        evidence = pair.evidence or {}
        raw_endpoint = str(evidence.get("external_endpoint_raw") or "").strip()
        if "," not in raw_endpoint and "，" not in raw_endpoint:
            continue
        comma_group_seen = True
        group_pairs = []
        for candidate in available_pairs:
            candidate_evidence = candidate.evidence or {}
            if candidate.pair_kind != "component_mapping":
                continue
            if (
                candidate.sheet_id != pair.sheet_id
                or candidate.file_id != pair.file_id
                or candidate.left_value != pair.left_value
                or candidate.left_text_id != pair.left_text_id
                or candidate.left_coord_x != pair.left_coord_x
                or candidate.left_coord_y != pair.left_coord_y
                or str(candidate_evidence.get("external_endpoint_raw") or "").strip()
                != raw_endpoint
                or str(candidate_evidence.get("external_endpoint_text_id") or "")
                != str(evidence.get("external_endpoint_text_id") or "")
                or candidate.right_coord_x != pair.right_coord_x
                or candidate.right_coord_y != pair.right_coord_y
            ):
                continue
            group_pairs.append(candidate)
        if not _is_authoritative_geometry_owned_comma_component_mapping_group(group_pairs):
            return False
    return comma_group_seen


def _strip_two_port_component_split_endpoint_info(
    linked_pairs: list[Pair],
    *,
    require_same_sheet: bool = True,
    shared_value: str | None = None,
) -> dict[str, object] | None:
    if not linked_pairs:
        return None
    if require_same_sheet and len({pair.sheet_id for pair in linked_pairs}) != 1:
        return None
    if not all(
        pair.pair_kind == "component_mapping"
        and (pair.evidence or {}).get("component_submode") == "strip_two_port_component"
        for pair in linked_pairs
    ):
        return None

    split_mappings: list[dict[str, object]] = []
    for pair in linked_pairs:
        evidence = pair.evidence or {}
        raw_value = evidence.get("external_endpoint_raw")
        split_value = evidence.get("external_endpoint_split")
        if not isinstance(raw_value, str) or ("," not in raw_value and "，" not in raw_value):
            continue
        if not isinstance(split_value, str) or not split_value:
            continue
        if shared_value is not None and pair.right_value != shared_value:
            continue
        split_mappings.append(evidence)

    if not split_mappings:
        return None

    if shared_value is None:
        raw_text_ids = {
            str(mapping.get("external_endpoint_text_id"))
            for mapping in split_mappings
            if mapping.get("external_endpoint_text_id")
        }
        raw_values = {
            str(mapping.get("external_endpoint_raw"))
            for mapping in split_mappings
            if mapping.get("external_endpoint_raw")
        }
        if len(split_mappings) < 2 or (len(raw_text_ids) != 1 and len(raw_values) != 1):
            return None

    result: dict[str, object] = {
        "component_submode": "strip_two_port_component",
        "component_branch_kind": "split_endpoint_group",
        "external_endpoint_splits": sorted(
            {
                str(mapping.get("external_endpoint_split"))
                for mapping in split_mappings
                if mapping.get("external_endpoint_split")
            }
        ),
        "external_endpoint_raw_values": sorted(
            {
                str(mapping.get("external_endpoint_raw"))
                for mapping in split_mappings
                if mapping.get("external_endpoint_raw")
            }
        ),
    }
    text_ids = sorted(
        {
            str(mapping.get("external_endpoint_text_id"))
            for mapping in split_mappings
            if mapping.get("external_endpoint_text_id")
        }
    )
    if text_ids:
        result["external_endpoint_text_ids"] = text_ids
    logical_endpoints = sorted(
        {
            str(mapping.get("logical_endpoint"))
            for mapping in split_mappings
            if mapping.get("logical_endpoint")
        }
    )
    if logical_endpoints:
        result["logical_endpoints"] = logical_endpoints
    if shared_value is not None:
        result["shared_endpoint"] = shared_value
    return result


def _is_terminal_header_dual_endpoint_normal(info: dict[str, object]) -> bool:
    """Same-row left+right dual endpoints are structured terminal-sheet facts."""

    endpoint_columns = {
        str(value)
        for value in (info.get("endpoint_columns") or [])
        if value is not None and str(value)
    }
    return "left_endpoint" in endpoint_columns and "right_endpoint" in endpoint_columns


def _is_terminal_header_shared_endpoint_normal(info: dict[str, object]) -> bool:
    """Same physical text shared across header rows is adjacent-column bridging."""

    text_ids = [
        value
        for value in (info.get("shared_endpoint_text_ids") or [])
        if value is not None and str(value)
    ]
    coords = [
        value
        for value in (info.get("shared_endpoint_coords") or [])
        if value is not None
    ]
    # Detector already requires a single text_id or coordinate; treat that as
    # authoritative shared-label geometry, not many-to-one conflict.
    return bool(text_ids) or bool(coords)


def _terminal_header_table_multi_endpoint_info(
    linked_pairs: list[Pair],
) -> dict[str, object] | None:
    if not linked_pairs:
        return None
    if len({pair.sheet_id for pair in linked_pairs}) != 1:
        return None

    mappings: list[dict[str, object]] = []
    for pair in linked_pairs:
        if pair.pair_kind != "table_mapping":
            return None
        mapping = _table_mapping_evidence(pair)
        if mapping.get("mapping_mode") != "terminal_header_table":
            return None
        if mapping.get("row_number_sequence_valid") is False:
            return None
        mappings.append(mapping)

    logical_endpoints = {
        str(mapping.get("logical_endpoint"))
        for mapping in mappings
        if mapping.get("logical_endpoint")
    }
    row_numbers = {
        str(mapping.get("row_number"))
        for mapping in mappings
        if mapping.get("row_number") is not None
    }
    header_prefixes = {
        str(mapping.get("header_prefix"))
        for mapping in mappings
        if mapping.get("header_prefix")
    }
    if len(logical_endpoints) != 1 or len(row_numbers) != 1:
        return None

    endpoint_columns: set[str] = set()
    endpoint_values: set[str] = set()
    for mapping in mappings:
        if mapping.get("left_value"):
            endpoint_columns.add("left_endpoint")
            endpoint_values.add(str(mapping.get("left_value")))
        if mapping.get("right_value"):
            endpoint_columns.add("right_endpoint")
            endpoint_values.add(str(mapping.get("right_value")))
    if len(endpoint_values) < 2:
        return None

    result: dict[str, object] = {
        "table_mapping_mode": "terminal_header_table",
        "terminal_header_table_classification": "multi_endpoint_row_review",
        "logical_endpoint": next(iter(logical_endpoints)),
        "row_number": next(iter(row_numbers)),
        "endpoint_columns": sorted(endpoint_columns),
        "terminal_header_table_endpoint_values": sorted(endpoint_values),
    }
    if len(header_prefixes) == 1:
        result["header_prefix"] = next(iter(header_prefixes))
    return result


def _terminal_header_table_shared_endpoint_info(
    linked_pairs: list[Pair],
    shared_value: str,
) -> dict[str, object] | None:
    if not linked_pairs:
        return None
    if len({pair.sheet_id for pair in linked_pairs}) != 1:
        return None

    header_prefixes: set[str] = set()
    logical_endpoints: set[str] = set()
    row_numbers: set[str] = set()
    endpoint_columns: set[str] = set()
    endpoint_text_ids: set[str] = set()
    endpoint_coords: set[tuple[float, float]] = set()
    for pair in linked_pairs:
        if pair.pair_kind != "table_mapping":
            return None
        mapping = _table_mapping_evidence(pair)
        if mapping.get("mapping_mode") != "terminal_header_table":
            return None
        if mapping.get("row_number_sequence_valid") is False:
            return None

        if mapping.get("header_prefix"):
            header_prefixes.add(str(mapping.get("header_prefix")))
        if mapping.get("logical_endpoint"):
            logical_endpoints.add(str(mapping.get("logical_endpoint")))
        if mapping.get("row_number") is not None:
            row_numbers.add(str(mapping.get("row_number")))

        matched_column: str | None = None
        if mapping.get("left_value") == shared_value:
            matched_column = "left_endpoint"
            text_id = mapping.get("left_text_id")
            coord = mapping.get("left_coord")
        elif mapping.get("right_value") == shared_value:
            matched_column = "right_endpoint"
            text_id = mapping.get("right_text_id")
            coord = mapping.get("right_coord")
        else:
            return None

        endpoint_columns.add(matched_column)
        if text_id:
            endpoint_text_ids.add(str(text_id))
        if isinstance(coord, (list, tuple)) and len(coord) >= 2:
            endpoint_coords.add((round(float(coord[0]), 3), round(float(coord[1]), 3)))

    if len(logical_endpoints) <= 1:
        return None
    if len(endpoint_text_ids) > 1 or len(endpoint_coords) > 1:
        return None
    if not endpoint_text_ids and not endpoint_coords:
        return None

    result: dict[str, object] = {
        "table_mapping_mode": "terminal_header_table",
        "terminal_header_table_classification": "shared_endpoint_review",
        "shared_endpoint": shared_value,
        "logical_endpoints": sorted(logical_endpoints),
        "row_numbers": sorted(row_numbers),
        "endpoint_columns": sorted(endpoint_columns),
    }
    if header_prefixes:
        result["header_prefixes"] = sorted(header_prefixes)
    if endpoint_text_ids:
        result["shared_endpoint_text_ids"] = sorted(endpoint_text_ids)
    if endpoint_coords:
        result["shared_endpoint_coords"] = [list(coord) for coord in sorted(endpoint_coords)]
    return result


def _semantic_mapping_terminal_value(pair: Pair) -> str | None:
    if pair.left_value:
        return str(pair.left_value)
    if pair.right_value:
        return str(pair.right_value)
    return None


def _semantic_mapping_terminal_scope_key(pair: Pair, terminal_value: str) -> str:
    evidence = pair.evidence if isinstance(pair.evidence, dict) else {}
    raw_text_keys = (
        "selected_left_raw_text" if pair.left_value else None,
        "selected_right_raw_text" if pair.right_value else None,
        "selected_left_raw_text",
        "selected_right_raw_text",
    )
    for key in raw_text_keys:
        if not key:
            continue
        raw_text = evidence.get(key)
        if not isinstance(raw_text, str):
            continue
        normalized = _normalize_semantic_terminal_scope(raw_text, terminal_value)
        if normalized:
            return normalized
    return str(terminal_value)


def _normalize_semantic_terminal_scope(raw_text: str, terminal_value: str) -> str | None:
    text = re.sub(r"\s+", "", raw_text).upper()
    if not text:
        return None
    terminal = str(terminal_value).strip().upper()
    if not terminal:
        return None
    match = re.search(rf"[A-Z0-9\-]*N{re.escape(terminal)}\b", text)
    if match:
        return match.group(0)
    if text == terminal:
        return None
    if text.endswith(terminal):
        return text
    return None


def _normalized_semantic_endpoints(pair: Pair) -> set[str]:
    evidence = pair.evidence or {}
    marker_texts = evidence.get("semantic_marker_texts")
    if not isinstance(marker_texts, list):
        return set()

    endpoints: set[str] = set()
    for marker_text in marker_texts:
        if not isinstance(marker_text, str):
            continue
        normalized = _normalize_semantic_endpoint(marker_text)
        if normalized:
            endpoints.add(normalized)
    return endpoints


def _normalize_semantic_endpoint(marker_text: str) -> str | None:
    for pattern in _SEMANTIC_ENDPOINT_PATTERNS:
        match = pattern.search(marker_text)
        if match:
            return match.group(1).upper()
    return None


def _semantic_conflict_primary_pair(pairs: list[Pair]) -> Pair:
    return sorted(
        pairs,
        key=lambda pair: (
            _sheet_order_key(pair),
            pair.pair_id,
        ),
    )[0]


def _sheet_order_key(sheet_or_pair) -> int:
    if isinstance(sheet_or_pair, SheetRecord):
        return int(sheet_or_pair.sheet_order or 0)
    if isinstance(sheet_or_pair, Pair):
        evidence = sheet_or_pair.evidence or {}
        sheet_order = evidence.get("sheet_order")
        if isinstance(sheet_order, int):
            return sheet_order
        try:
            return int(sheet_order)
        except (TypeError, ValueError):
            return 0
    return 0


def _table_mapping_source_kind(pair: Pair) -> str:
    if pair.evidence.get("source") == "table_mapping":
        return "table_mapping"
    if getattr(pair, "pair_kind", "ordinary_pair") == "ordinary_pair":
        return "ordinary_pair"
    return getattr(pair, "pair_kind", "ordinary_pair")


def _authoritative_superworks_component_identity(
    pair: Pair,
) -> tuple[str, str, str] | None:
    """Validate one SuperWORKS connect-line component port mapping.

    The SuperWORKS producer binds the part label, the physical port number and
    the connection-line text through one reciprocal metadata chain; the port pin
    text id may legitimately be absent when the pin was resolved from the strip
    text or from the block definition.
    """

    evidence = pair.evidence or {}
    if (
        pair.pair_kind != "component_mapping"
        or pair.status != "pass"
        or not _is_native_finite_number(pair.confidence)
        or pair.confidence < 0.95
        or evidence.get("structured_source") != "component_mapping"
        or evidence.get("component_submode") != "superworks_connect_line_port"
        or evidence.get("electrical_union_eligible") is not False
        or evidence.get("ordinary_pair_eligible") is not False
    ):
        return None
    sw = evidence.get("superworks") or {}
    logical_endpoint = str(evidence.get("logical_endpoint") or "")
    external_endpoint = str(evidence.get("external_endpoint") or "")
    body = str(evidence.get("component_body") or "")
    port = str(evidence.get("component_port") or "")
    if (
        not logical_endpoint
        or not external_endpoint
        or not body
        or not port
        or logical_endpoint != str(pair.left_value or "")
        or external_endpoint != str(pair.right_value or "")
    ):
        return None
    if not (evidence.get("component_body_text_id") and evidence.get("external_endpoint_text_id")):
        return None
    if not (
        evidence.get("component_port_text_id")
        or sw.get("corroborating_strip_text_ids")
        or sw.get("port_resolution_method")
    ):
        return None
    if not all(sw.get(key) for key in ("part_id", "instance_path", "symbol_handle", "port_id",
                                       "label_handle", "connection_handle")):
        return None
    if sw.get("connect_line_geometry_unique") is not True:
        return None
    # The old chain identifies a component-diagram port by (body, port,
    # external endpoint); the SuperWORKS producer keeps the same body/port
    # split in its logical endpoint (e.g. 1ZKK-1 -> body 1ZKK, port 1).
    if not logical_endpoint.endswith(f"-{port}"):
        return None
    logical_body = logical_endpoint[: -(len(port) + 1)]
    # G2: the connect-line submode above is itself the component-diagram
    # contract; producers that do not also write a legacy submode qualify.
    submode_ok = (
        str(evidence.get("submode") or "") in _COMPONENT_DIAGRAM_SUBMODES
        or evidence.get("component_submode") == "superworks_connect_line_port"
    )
    if not logical_body or not submode_ok:
        return None
    return (logical_body.upper(), port.upper(), external_endpoint.upper())


def _is_superworks_pair(pair: Pair) -> bool:
    evidence=pair.evidence or {}
    return evidence.get("source")=="superworks" or (evidence.get("superworks") or {}).get("source")=="superworks"


def _table_endpoint_column_side(roles: dict) -> str | None:
    """The single column ("left" or "right") that carries the terminal endpoint."""
    left_is_endpoint = roles.get("left") == "terminal_endpoint"
    right_is_endpoint = roles.get("right") == "terminal_endpoint"
    if left_is_endpoint == right_is_endpoint:
        return None
    return "left" if left_is_endpoint else "right"


def _superworks_structured_source_kind(pair: Pair) -> str | None:
    evidence=pair.evidence or {}
    sw=evidence.get("superworks") or {}
    if sw.get("source")!="superworks":
        return None
    if (evidence.get("source")!="superworks"
            and evidence.get("component_submode")!="superworks_connect_line_port"):
        return None
    if evidence.get("sw_conflicts") or pair.status!="pass" or not _is_native_finite_number(pair.confidence) or pair.confidence<0.95:
        return None
    kind=evidence.get("structured_source")
    if kind=="table_mapping" and pair.pair_kind=="table_mapping":
        mapping=_table_mapping_evidence(pair)
        roles=mapping.get("column_roles") or {}
        # The terminal endpoint is read from the column that carries the
        # terminal_endpoint role: right-column rows (legacy shape) and
        # left-column rows (sw_side=left, legacy-left shape) both qualify.
        endpoint_side=_table_endpoint_column_side(roles)
        if (mapping.get("mapping_mode")=="terminal_header_table"
            and mapping.get("row_number_sequence_valid") is True
            and endpoint_side is not None
            and mapping.get("logical_endpoint")==pair.left_value
            and mapping.get(f"{endpoint_side}_value")==pair.right_value
            and mapping.get(f"{endpoint_side}_text_id")==pair.right_text_id
            and mapping.get("middle_text_id") and mapping.get("header_text_id")
            and mapping.get("scope_key") and mapping.get("sw_side") in {"left","right"}
            and mapping.get("sw_branch") in {"_1","_2"}
            and roles.get("middle")=="row_number"
            and sw.get("row_handle") and sw.get("connection_handle")
            and sw.get("side")==mapping.get("sw_side") and sw.get("branch")==mapping.get("sw_branch")):
            return "table_mapping"
    if kind=="component_mapping" and pair.pair_kind=="component_mapping":
        if (evidence.get("component_submode")=="superworks_connect_line_port"
            and evidence.get("logical_endpoint")==pair.left_value
            and evidence.get("external_endpoint")==pair.right_value
            and evidence.get("external_endpoint_split")==pair.right_value
            and evidence.get("external_endpoint_text_id")==pair.right_text_id
            and evidence.get("component_body") and evidence.get("component_block_name")
            and evidence.get("component_body_text_id") and evidence.get("component_port")
            and native_pin_is_verified(pair)
            and (evidence.get("component_port_text_id") or sw.get("corroborating_strip_text_ids")
                 or sw.get("port_resolution_method") or evidence.get("physical_identity_binding"))
            and sw.get("part_id") and sw.get("instance_path") and sw.get("symbol_handle")
            and sw.get("port_id") and sw.get("label_handle") and sw.get("connection_handle")
            and sw.get("connect_line_handle") and sw.get("connect_line_geometry_unique") is True):
            return "component_mapping"
    return None


def _sw_other_endpoint_category(pair: Pair, value: str) -> str | None:
    sw=(pair.evidence or {}).get("superworks") or {}
    for side,other in (("left","right"),("right","left")):
        if (sw.get(side) or {}).get("value")==value:
            return (sw.get(other) or {}).get("category")
    return None


def _is_superworks_distinct_physical_duplicate(linked_pairs: list[Pair]) -> bool:
    if len(linked_pairs)<2 or not all(_is_superworks_pair(pair) and pair.status=="pass" for pair in linked_pairs):
        return False
    if (len({(pair.left_value,pair.right_value) for pair in linked_pairs})==1
        and any(pair.pair_kind=="table_mapping" for pair in linked_pairs)
        and any(pair.pair_kind in {"ordinary_pair","wire_component_mapping","bridge_mapping"} for pair in linked_pairs)):
        table_pairs=[pair for pair in linked_pairs if pair.pair_kind=="table_mapping"]
        if (all(_superworks_structured_source_kind(pair)=="table_mapping" for pair in table_pairs)
            and len({(_table_mapping_evidence(pair).get("sw_row_id"),_table_mapping_evidence(pair).get("right_text_id"))
                     for pair in table_pairs})==len(table_pairs)):
            return True
    endpoint_sets=[]
    signatures=[]
    for pair in linked_pairs:
        sw=(pair.evidence or {}).get("superworks") or {}
        left=sw.get("left") or {}
        right=sw.get("right") or {}
        left_ids=set(left.get("port_ids",[]))
        right_ids=set(right.get("port_ids",[]))
        if not left_ids or not right_ids or not left.get("wire_touched") or not right.get("wire_touched"):
            return False
        endpoint_sets.append(left_ids|right_ids)
        signatures.append(tuple(sorted([tuple(sorted(left_ids)),tuple(sorted(right_ids))])))
    identical=all(signature==signatures[0] for signature in signatures[1:])
    distinct=all(not (endpoint_sets[i]&endpoint_sets[j]) for i in range(len(endpoint_sets)) for j in range(i+1,len(endpoint_sets)))
    return identical or distinct


def _ambiguous_candidate_groups(
    terminal_candidates: list[TerminalCandidate],
    duplicate_delta: float,
) -> dict[tuple[str, str], list[TerminalCandidate]]:
    by_group_side = defaultdict(list)
    for candidate in terminal_candidates:
        if (
            candidate.status == "accepted"
            and candidate.value
            and candidate.channel_detail != "schematic_ac_phase_label"
        ):
            by_group_side[(candidate.line_group_id, candidate.side)].append(candidate)

    ambiguous = {}
    for key, candidates in by_group_side.items():
        ordered = sorted(candidates, key=lambda item: item.score, reverse=True)
        if len(ordered) >= 2 and abs(ordered[0].score - ordered[1].score) < duplicate_delta:
            ambiguous[key] = ordered
    return ambiguous


_RULES = [
    AuditRule(
        rule_id="R-PAIR-MISSING-SIDE",
        name="Pair Missing Side",
        description="A candidate line only has one reliable side matched.",
        severity_default="review",
        runner=_run_pair_missing_side,
        input_tables=("pairs", "line_groups", "pages"),
        output_issue_type="pair_missing_side",
    ),
    AuditRule(
        rule_id="R-PAIR-LOW-CONFIDENCE",
        name="Pair Low Confidence",
        description="A pair remains ambiguous or below the automatic pass threshold.",
        severity_default="review",
        runner=_run_pair_low_confidence,
        input_tables=("pairs", "pair_candidates"),
        output_issue_type="pair_low_confidence",
    ),
    AuditRule(
        rule_id="R-DUPLICATE-SAME-LINE",
        name="Duplicate Same Line",
        description="One side of a candidate line contains multiple close numeric candidates.",
        severity_default="review",
        runner=_run_duplicate_same_line,
        input_tables=("pairs", "terminal_candidates"),
        parameters=("duplicate_same_line_score_delta",),
        output_issue_type="duplicate_same_line",
    ),
    AuditRule(
        rule_id="R-CROSS-PAGE-CONFLICT",
        name="Cross Page Conflict",
        description="The same left-side value maps to different right-side values across pages.",
        severity_default="high",
        runner=_run_cross_page_conflict,
        input_tables=("pairs", "pages"),
        output_issue_type="cross_page_conflict",
    ),
    AuditRule(
        rule_id="R-SEMANTIC-MAPPING-CONFLICT",
        name="Semantic Mapping Conflict",
        description="The same terminal value maps to different normalized semantic endpoints across sheets.",
        severity_default="review",
        runner=_run_semantic_mapping_conflict,
        input_tables=("pairs", "pages"),
        output_issue_type="semantic_mapping_conflict",
    ),
    AuditRule(
        rule_id="R-TABLE-MAPPING-SOURCE-CONFLICT",
        name="Table Mapping Source Conflict",
        description="Table-mapping evidence conflicts with ordinary terminal mapping for the same left value.",
        severity_default="major",
        runner=_run_table_mapping_source_conflict,
        input_tables=("pairs", "pages"),
        output_issue_type="table_mapping_source_conflict",
    ),
    AuditRule(
        rule_id="R-ONE-TO-MANY",
        name="One To Many",
        description="One left-side value maps to multiple right-side values and must be triaged as branch or review.",
        severity_default="review",
        runner=_run_one_to_many,
        input_tables=("pairs",),
        output_issue_type="one_to_many",
    ),
    AuditRule(
        rule_id="R-MANY-TO-ONE",
        name="Many To One",
        description="Multiple left-side values map back to the same right-side value.",
        severity_default="review",
        runner=_run_many_to_one,
        input_tables=("pairs",),
        output_issue_type="many_to_one",
    ),
    AuditRule(
        rule_id="R-MISSING-RECIPROCAL",
        name="Missing Reciprocal",
        description="A pair has no reciprocal mapping in the project.",
        severity_default="major",
        runner=_run_missing_reciprocal,
        input_tables=("pairs",),
        parameters=("reciprocal_required",),
        output_issue_type="missing_reciprocal",
    ),
    AuditRule(
        rule_id="R-DUPLICATE-PAIR",
        name="Duplicate Pair",
        description="The same ordered pair appears multiple times.",
        severity_default="minor",
        runner=_run_duplicate_pair,
        input_tables=("pairs",),
        output_issue_type="duplicate_pair",
    ),
    AuditRule(
        rule_id="R-SHEET-PAGE-MISMATCH",
        name="Sheet Page Mismatch",
        description="Filename page number differs from title block page number.",
        severity_default="major",
        runner=_run_sheet_page_mismatch,
        input_tables=("pages",),
        output_issue_type="sheet_page_mismatch",
    ),
]
