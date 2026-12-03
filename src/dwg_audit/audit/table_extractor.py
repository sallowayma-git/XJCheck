"""TableExtractor 雏形（任务书第 4 章 113-121 行）。

针对表格型图，识别表格骨架、行、列、单元格，并重点支持两类三列表格：
- 数值三列表格：左列 / 中列 / 右列数字
- 表头型三列表格：表头前缀 + 中列行号 + 左右接线端

两者都生成高置信 `table_mapping` Pair，供 RuleEngine 作为独立信源参与跨页校验。

当前实现是最小骨架：
- 从 polylines + 长水平/竖直线推断表格网格线
- 按 y 聚类水平网格线 → 行；按 x 聚类竖直网格线 → 列
- 三列模式检测（列数 == 3）
- 命中网格表头型三列表格时，合成 `logical_endpoint = header_prefix + row_number`
- 屏端子图表头条带（terminal_header_table）合成 `logical_endpoint = header_prefix + "-" + row_number`
- 否则回退到中列 → 左/右列的数值三列表格映射
"""

from __future__ import annotations

from bisect import bisect_right
from collections import Counter, defaultdict
import math
import re
from statistics import median
from typing import Any

from dwg_audit.domain.models import LineEntity
from dwg_audit.domain.models import LineGroup
from dwg_audit.domain.models import Pair
from dwg_audit.domain.models import PolylineRecord
from dwg_audit.domain.models import SheetRecord
from dwg_audit.domain.models import TextItem
from dwg_audit.domain.models import dxf_text_visibility
from dwg_audit.domain.models import is_dxf_visible_text
from dwg_audit.domain.models import is_invisible_text
from dwg_audit.audit.table_structure import build_table_structure_profiles
from dwg_audit.audit.backplate_geometry import panel_for_header, panel_rectangles, text_in_panel
from dwg_audit.audit.terminal_identity import backplate_identity, virtual_owner
from dwg_audit.utils.ids import IdFactory


_TABLE_GRID_LINE_TOL = 3.0
_TABLE_MIN_ROWS = 2
_TABLE_MIN_COLS = 2
_TABLE_THREE_COLUMN_COUNT = 3
_TABLE_PAIR_CONFIDENCE = 0.95
_OUTPUT_MATRIX_SUBTYPE = "output_contact_matrix_table"
_OUTPUT_MATRIX_MARK_MIN_SPAN_RATIO = 0.7
_OUTPUT_MATRIX_MARK_MAX_SPAN_RATIO = 1.15
_OUTPUT_MATRIX_ROW_PATTERN = re.compile(r"(?:出口\s*\d+|\bOUTPUT\s*\d+\b)", re.IGNORECASE)
_OUTPUT_MATRIX_ROW_STRAP_PATTERN = re.compile(r"^[A-Z0-9-]*CLP\d+$", re.IGNORECASE)
_OUTPUT_MATRIX_COLUMN_STRAP_PATTERN = re.compile(r"^[A-Z0-9-]*KLP\d+$", re.IGNORECASE)
_HEADER_PREFIX_PATTERN = re.compile(r"^[A-Za-z0-9\-_/]*[A-Za-z][A-Za-z0-9\-_/]*$")
_TERMINAL_ENDPOINT_PATTERN = re.compile(r"(?i).*(?:[a-z]\d+(?:-\d+)?)$")
_TERMINAL_DEVICE_PORT_PATTERN = re.compile(
    r"^(?=.*[A-Za-z])(?=.*(?:[0-9]|-[A-Za-z]))[A-Za-z0-9']+(?:-[A-Za-z0-9']+)*$",
    re.IGNORECASE,
)
_BACKPLATE_HEADER_PATTERN = re.compile(r"^[A-Za-z]{2,}-?[0-9]+[A-Za-z]?(?:[（(].*[）)])?$")
_BACKPLATE_ENDPOINT_PATTERN = re.compile(
    r"^(?=.*[A-Za-z])(?=.*[0-9])[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*$",
    re.IGNORECASE,
)
# Free-text whole-device labels require the established compound form. Short
# forms such as "1n" / "5n" are authoritative only in explicit rear-wiring titles.
_DEVICE_INSTANCE_PATTERN = re.compile(r"^\d+-\d+[A-Za-z]$", re.IGNORECASE)
_DEVICE_INSTANCE_TITLE_PATTERN = re.compile(
    r"(?i)(?:REAR\s*WIRING|背板)[^\n]{0,24}?(\d+(?:-\d+)*[A-Za-z])\b|"
    r"(\d+(?:-\d+)*[A-Za-z])\b[^\n]{0,16}(?:REAR\s*WIRING|背板)"
)
_PLUGIN_TITLE_PATTERN = re.compile(r"插件")
# Short English/Chinese bay titles used as plugin headers on 测控 rear wiring.
# Exact titles only — do not match row labels like Power+ / Power- / BI_Local+.
_PLUGIN_BAY_TITLE_PATTERN = re.compile(
    r"^(?:Power|Analog|Binary|CPU|AC|Output|Extend|交流|直流|开入|开出|电源|电压|电流)(?:插件)?$",
    re.IGNORECASE,
)
# Bay labels stamped beside slot numbers (e.g. "2 BI1", "3 BI2") on 测控 multi-bay backplates.
_PLUGIN_BAY_SHORT_TITLE_PATTERN = re.compile(r"^[A-Za-z]{1,8}\d{0,2}$")
_PLUGIN_SLOT_PATTERN = re.compile(r"^\d{1,2}$")
_BACKPLATE_ROW_Y_TOL = 2.0
_BACKPLATE_HEADER_X_TOL = 28.0
_BACKPLATE_HEADER_Y_SPAN = 90.0
_BACKPLATE_ENDPOINT_X_TOL = 28.0
_BACKPLATE_MIN_HEADER_ENDPOINT_HITS = 3
_BACKPLATE_PIN_ENDPOINT_X_TOL = 36.0
_BACKPLATE_PLUGIN_X_TOL = 55.0
_BACKPLATE_PLUGIN_Y_ABOVE = 45.0
# Vertical reach from bay title down to its pin lattice (Power 01..32 is ~80 units).
_BACKPLATE_PLUGIN_PIN_Y_BELOW = 95.0
_BACKPLATE_COLUMN_X_CLUSTER = 12.0
_BACKPLATE_BAY_HALF_WIDTH_DEFAULT = 40.0
_TERMINAL_HEADER_ROW_X_TOL = 8.0
_TERMINAL_HEADER_ROW_Y_SPAN = 260.0
_TERMINAL_HEADER_ENDPOINT_Y_TOL = 1.2
_TERMINAL_HEADER_ENDPOINT_X_TOL = 80.0
_TERMINAL_HEADER_MIN_ENDPOINT_HITS = 2
_TERMINAL_HEADER_MIN_ENDPOINT_ROW_RATIO = 0.5
_TERMINAL_HEADER_SHUOMING_Y_TOL = 4.0
_TERMINAL_HEADER_SHUOMING_X_TOL = 90.0
_TERMINAL_HEADER_DESCRIPTION_LABEL = "说明"
_TERMINAL_HEADER_OUTSIDE_AUDIT_MARGIN = 4.0
_TERMINAL_HEADER_SEMANTIC_ENDPOINTS = {
    "I0",
    "I0'",
    "IA",
    "UA",
    "UB",
    "UC",
    "UN",
    "3U0",
    "3U0'",
}
_COMPONENT_PANEL_PROTOCOL_TITLE_PATTERN = re.compile(
    r"^(?:RS-?\d{3,4}|TTL|FIBER|POWER|NTP|MGM|GNSS|BI\d*)$",
    re.IGNORECASE,
)
_COMPONENT_PANEL_PIN_PATTERN = re.compile(r"^(?:0?[1-9]|[12][0-9]|3[0-2])$")
_COMPONENT_PANEL_MIN_SLOT_COUNT = 3
_COMPONENT_PANEL_MIN_CONTIGUOUS_ROWS = 6
_COMPONENT_PANEL_HEADER_Y_TOL = 3.0
_COMPONENT_PANEL_PIN_X_TOL = 8.0
_COMPONENT_PANEL_PIN_Y_SPAN = 175.0
_COMPONENT_PANEL_ENDPOINT_X_TOL = 30.0
_COMPONENT_PANEL_ROW_Y_TOL = 1.25
_COMPONENT_PANEL_PAIR_CONFIDENCE = 0.97


def extract_table_pairs(
    texts: list[TextItem],
    lines: list[LineEntity],
    polylines: list[PolylineRecord],
    sheets: list[SheetRecord],
    config: dict | None = None,
    *, pair_id_factory: IdFactory | None = None,
) -> tuple[list[Pair], list[dict[str, Any]]]:
    """对表格型页抽取三列映射 Pair。

    返回 (table_pairs, table_mappings)：
    - table_pairs：从表格单元格映射生成的 Pair，confidence >= 0.92，status=pass
    - table_mappings：结构化列映射记录，供 findings 展示和 RuleEngine 作为独立信源
    """
    config = config or {}
    # Hidden DXF text (raw height < 0.01) is not readable on the drawing, so no table
    # channel (cells, contact matrix, header/backplate/terminal rows) may use it.
    texts = [text for text in texts if not is_invisible_text(text)]
    texts_by_sheet = _group_by_sheet(texts)
    lines_by_sheet = _group_by_sheet(lines)
    polylines_by_sheet = _group_by_sheet(polylines)
    verified_profiles_by_sheet: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for profile in build_table_structure_profiles(sheets, lines, config=config):
        verified_profiles_by_sheet[str(profile["sheet_id"])].append(profile)
    pair_ids = pair_id_factory or IdFactory("P")

    table_pairs: list[Pair] = []
    table_mappings: list[dict[str, Any]] = []

    for sheet in sheets:
        if sheet.audit_role == "skip":
            continue
        sheet_id = sheet.sheet_id
        sheet_texts = texts_by_sheet.get(sheet_id, [])
        sheet_lines = lines_by_sheet.get(sheet_id, [])
        sheet_polylines = polylines_by_sheet.get(sheet_id, [])
        if not sheet_texts or not sheet.audit_area_bbox:
            continue

        if sheet.page_subtype == _OUTPUT_MATRIX_SUBTYPE:
            profiles = verified_profiles_by_sheet.get(sheet_id, [])
            profile = max(
                profiles,
                key=lambda item: (
                    int(item.get("cell_count", 0)),
                    len(item.get("row_axes", [])),
                    len(item.get("column_axes", [])),
                ),
                default=None,
            )
            if profile is None:
                continue
            mappings = _build_output_contact_matrix_mappings(
                sheet_texts,
                sheet_lines,
                profile,
                sheet,
            )
            structural_text_ids = _output_contact_matrix_structural_text_ids(mappings)
            table_mappings.append(
                {
                    "sheet_id": sheet_id,
                    "filename": sheet.filename,
                    "sheet_no": sheet.sheet_no,
                    "row_count": len(profile.get("row_axes", [])) - 1,
                    "col_count": len(profile.get("column_axes", [])) - 1,
                    "three_column": False,
                    "matrix_table": True,
                    "mapping_semantics": "non_conductive_contact_matrix",
                    "marked_cell_count": len(mappings),
                    "structural_text_ids": structural_text_ids,
                    "mappings": mappings,
                }
            )
            # Matrix marks are logical configuration facts, not conductive wire
            # joins.  Keep them structured and out of Pair/electrical-union rules.
            continue

        if sheet.sheet_category == "背板接线图":
            mappings = _build_backplate_virtual_mappings(sheet_texts, sheet, sheet_lines)
            if mappings:
                for mapping in mappings:
                    table_pairs.extend(_build_table_pairs(mapping, sheet, pair_ids))
                table_mappings.append(
                    {
                        "sheet_id": sheet_id,
                        "filename": sheet.filename,
                        "sheet_no": sheet.sheet_no,
                        "row_count": len(mappings),
                        "col_count": 0,
                        "three_column": False,
                        "mappings": mappings,
                    }
                )
                continue

        grid = _detect_table_grid(sheet_lines, sheet_polylines, sheet)
        if grid is None:
            continue
        rows, cols = grid
        if len(rows) < _TABLE_MIN_ROWS or len(cols) < _TABLE_MIN_COLS:
            continue

        cells = _build_cells(rows, cols)
        cell_values = _assign_texts_to_cells(sheet_texts, cells, sheet)

        # 单元格列数 = 网格线列数 - 1；三列表格要求 3 个单元格列
        cell_col_count = len(cols) - 1
        if cell_col_count != _TABLE_THREE_COLUMN_COUNT:
            # 当前只对三列表格生成高置信映射；其他列数只记录结构
            table_mappings.append(
                {
                    "sheet_id": sheet_id,
                    "filename": sheet.filename,
                    "sheet_no": sheet.sheet_no,
                    "row_count": len(rows) - 1,
                    "col_count": cell_col_count,
                    "three_column": False,
                    "mappings": [],
                }
            )
            continue

        mappings = _build_three_column_mappings(cell_values, cols, rows, sheet)
        for mapping in mappings:
            table_pairs.extend(_build_table_pairs(mapping, sheet, pair_ids))
        table_mappings.append(
            {
                "sheet_id": sheet_id,
                "filename": sheet.filename,
                "sheet_no": sheet.sheet_no,
                "row_count": len(rows) - 1,
                "col_count": cell_col_count,
                "three_column": True,
                "mappings": mappings,
            }
        )

    return table_pairs, table_mappings


def extract_component_panel_port_table_pairs(
    texts: list[TextItem],
    lines: list[LineEntity],
    line_groups: list[LineGroup],
    sheets: list[SheetRecord],
    *,
    pair_id_factory: IdFactory | None = None,
) -> tuple[list[Pair], list[dict[str, Any]], set[str]]:
    """Extract independent rows from dense slotted component-face tables."""

    pair_ids = pair_id_factory or IdFactory("PCM")
    texts_by_sheet = _group_by_sheet(texts)
    lines_by_sheet = _group_by_sheet(lines)
    groups_by_sheet = _group_by_sheet(line_groups)
    pairs: list[Pair] = []
    tables: list[dict[str, Any]] = []
    consumed_group_ids: set[str] = set()

    for sheet in sheets:
        if sheet.audit_role == "skip" or sheet.sheet_category != "元件接线图":
            continue
        mappings, consumed = _build_component_panel_port_mappings(
            texts_by_sheet.get(sheet.sheet_id, []),
            lines_by_sheet.get(sheet.sheet_id, []),
            groups_by_sheet.get(sheet.sheet_id, []),
            sheet,
        )
        if not mappings:
            continue
        for mapping in mappings:
            if hasattr(pair_ids, "admit") and not pair_ids.admit(sheet, mapping["logical_endpoint"], mapping["right_value"],
                    mapping["middle_text_id"], mapping["right_text_id"], kind="component_mapping",
                    port_number=f"{mapping['plugin_slot']}{mapping['row_number']:02d}"):
                continue
            pairs.append(_build_component_panel_port_pair(mapping, sheet, pair_ids))
        consumed_group_ids.update(consumed)
        tables.append(
            {
                "sheet_id": sheet.sheet_id,
                "filename": sheet.filename,
                "sheet_no": sheet.sheet_no,
                "row_count": len(mappings),
                "col_count": len({mapping["plugin_slot"] for mapping in mappings}),
                "three_column": False,
                "mapping_semantics": "independent_external_ports_no_internal_connectivity",
                "mappings": mappings,
            }
        )
    return pairs, tables, consumed_group_ids


def _build_component_panel_port_mappings(
    texts: list[TextItem],
    lines: list[LineEntity],
    line_groups: list[LineGroup],
    sheet: SheetRecord,
) -> tuple[list[dict[str, Any]], set[str]]:
    audit_texts = [text for text in texts if _text_in_audit_area(text, sheet)]
    virtual_by_source: dict[str, list[TextItem]] = defaultdict(list)
    for text in audit_texts:
        if text.source_block_name:
            virtual_by_source[str(text.source_block_name)].append(text)
    free_texts = [text for text in audit_texts if not text.source_block_name]
    endpoints = [
        text
        for text in free_texts
        if _looks_like_backplate_endpoint(
            _normalize_backplate_endpoint(text.normalized_text)
        )
    ]
    line_by_id = {line.line_id: line for line in lines}
    mappings: list[dict[str, Any]] = []
    consumed_group_ids: set[str] = set()
    used_endpoint_ids: set[str] = set()

    for source_block_name, virtual_texts in virtual_by_source.items():
        instance = _resolve_component_panel_instance(
            free_texts, source_block_name
        )
        if instance is None:
            continue
        instance_prefix, instance_text, model_text = instance
        slots = _collect_component_panel_slots(virtual_texts)
        if len(slots) < _COMPONENT_PANEL_MIN_SLOT_COUNT:
            continue
        _annotate_component_panel_slot_bounds(slots)
        source_mapping_start = len(mappings)
        for slot in slots:
            candidates: list[dict[str, Any]] = []
            for row in virtual_texts:
                raw_pin = str(row.normalized_text or "").strip()
                if not _COMPONENT_PANEL_PIN_PATTERN.fullmatch(raw_pin):
                    continue
                if not (
                    float(slot["x_min"]) <= row.insert_x <= float(slot["x_max"])
                    and abs(row.insert_x - float(slot["x"]))
                    <= _COMPONENT_PANEL_PIN_X_TOL
                    and 0.0 < float(slot["y"]) - row.insert_y
                    <= _COMPONENT_PANEL_PIN_Y_SPAN
                ):
                    continue
                available_endpoints = [
                    endpoint
                    for endpoint in endpoints
                    if endpoint.text_id not in used_endpoint_ids
                    and abs(endpoint.insert_y - row.insert_y)
                    <= _COMPONENT_PANEL_ROW_Y_TOL
                    and 0.0
                    < abs(endpoint.insert_x - row.insert_x)
                    <= _COMPONENT_PANEL_ENDPOINT_X_TOL
                ]
                row_matches: list[tuple[float, TextItem, str]] = []
                for endpoint in available_endpoints:
                    group_id = _component_panel_row_group(
                        row,
                        endpoint,
                        source_block_name=source_block_name,
                        line_groups=line_groups,
                        line_by_id=line_by_id,
                    )
                    if group_id is None:
                        continue
                    row_matches.append(
                        (abs(endpoint.insert_x - row.insert_x), endpoint, group_id)
                    )
                if not row_matches:
                    continue
                _, endpoint, group_id = min(
                    row_matches,
                    key=lambda item: (item[0], item[1].text_id, item[2]),
                )
                port_number = int(raw_pin)
                logical_endpoint = f"{instance_prefix}{slot['slot']}{port_number:02d}"
                candidates.append(
                    {
                        "mapping_mode": "component_panel_port_table",
                        "sheet_id": sheet.sheet_id,
                        "filename": sheet.filename,
                        "sheet_no": sheet.sheet_no,
                        "source_block_name": source_block_name,
                        "component_instance": instance_prefix,
                        "component_instance_text_id": instance_text.text_id,
                        "component_model_text_id": model_text.text_id,
                        "plugin_slot": int(slot["slot"]),
                        "plugin_title": slot["title"],
                        "plugin_title_text_id": slot["title_text_id"],
                        "plugin_slot_text_id": slot["slot_text_id"],
                        "row_number": port_number,
                        "raw_row_number": raw_pin,
                        "middle_value": raw_pin,
                        "middle_text_id": row.text_id,
                        "middle_coord": [row.insert_x, row.insert_y],
                        "logical_endpoint": logical_endpoint,
                        "right_value": _normalize_backplate_endpoint(
                            endpoint.normalized_text
                        ),
                        "right_text_id": endpoint.text_id,
                        "right_coord": [endpoint.insert_x, endpoint.insert_y],
                        "line_group_id": group_id,
                        "row_number_sequence_valid": True,
                        "allow_internal_connectivity": False,
                        "allow_electrical_union": False,
                        "column_roles": {
                            "instance": "scoped_component_instance",
                            "header": "plugin_slot",
                            "middle": "port_number",
                            "outer": "external_terminal_endpoint",
                        },
                    }
                )

            for run in _contiguous_component_panel_runs(candidates):
                if len(run) < _COMPONENT_PANEL_MIN_CONTIGUOUS_ROWS:
                    continue
                for mapping in run:
                    used_endpoint_ids.add(str(mapping["right_text_id"]))
                    consumed_group_ids.add(str(mapping["line_group_id"]))
                    mappings.append(mapping)
        if len(mappings) > source_mapping_start:
            consumed_group_ids.update(
                _component_panel_header_group_ids(
                    slots,
                    source_block_name=source_block_name,
                    line_groups=line_groups,
                    line_by_id=line_by_id,
                )
            )
    return mappings, consumed_group_ids


def _resolve_component_panel_instance(
    free_texts: list[TextItem], source_block_name: str
) -> tuple[str, TextItem, TextItem] | None:
    canonical_source = re.sub(r"[\W_]+", "", source_block_name.casefold())
    model_texts = [
        text
        for text in free_texts
        if re.sub(
            r"[\W_]+",
            "",
            str(text.normalized_text or text.text or "").casefold(),
        )
        == canonical_source
    ]
    instances = [
        text
        for text in free_texts
        if _DEVICE_INSTANCE_PATTERN.fullmatch(
            str(text.normalized_text or text.text or "").strip()
        )
    ]
    matches = [
        (
            abs(instance.insert_y - model.insert_y),
            abs(instance.insert_x - model.insert_x),
            instance,
            model,
        )
        for model in model_texts
        for instance in instances
        if abs(instance.insert_y - model.insert_y) <= 4.0
        and abs(instance.insert_x - model.insert_x) <= 90.0
    ]
    if not matches:
        return None
    _, _, instance, model = min(
        matches, key=lambda item: (item[0], item[1], item[2].text_id, item[3].text_id)
    )
    return str(instance.normalized_text).strip(), instance, model


def _collect_component_panel_slots(
    virtual_texts: list[TextItem],
) -> list[dict[str, Any]]:
    slots: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    for title in virtual_texts:
        raw_title = str(title.normalized_text or "").strip()
        if not _COMPONENT_PANEL_PROTOCOL_TITLE_PATTERN.fullmatch(raw_title):
            continue
        numbers = [
            text
            for text in virtual_texts
            if text.source_block_name == title.source_block_name
            and _is_plugin_bay_number(str(text.normalized_text or "").strip())
            and abs(text.insert_y - title.insert_y)
            <= _COMPONENT_PANEL_HEADER_Y_TOL
            and text.insert_x <= title.insert_x + 1.0
            and abs(text.insert_x - title.insert_x) <= 20.0
        ]
        if not numbers:
            continue
        slot_text = min(
            numbers,
            key=lambda text: (abs(text.insert_x - title.insert_x), text.text_id),
        )
        slot_number = int(str(slot_text.normalized_text).strip())
        key = (str(title.source_block_name), slot_number)
        if key in seen:
            continue
        seen.add(key)
        slots.append(
            {
                "slot": slot_number,
                "title": raw_title,
                "title_text_id": title.text_id,
                "slot_text_id": slot_text.text_id,
                "x": slot_text.insert_x,
                "y": title.insert_y,
                "title_x": title.insert_x,
            }
        )
    return slots


def _annotate_component_panel_slot_bounds(slots: list[dict[str, Any]]) -> None:
    ordered = sorted(slots, key=lambda item: float(item["x"]))
    for index, slot in enumerate(ordered):
        x = float(slot["x"])
        slot["x_min"] = (
            x - 20.0
            if index == 0
            else (float(ordered[index - 1]["x"]) + x) / 2.0
        )
        slot["x_max"] = (
            x + 20.0
            if index + 1 == len(ordered)
            else (x + float(ordered[index + 1]["x"])) / 2.0
        )


def _component_panel_row_group(
    row: TextItem,
    endpoint: TextItem,
    *,
    source_block_name: str,
    line_groups: list[LineGroup],
    line_by_id: dict[str, LineEntity],
) -> str | None:
    endpoint_right = endpoint.insert_x > row.insert_x
    matches: list[tuple[float, str]] = []
    for group in line_groups:
        if group.sheet_id != row.sheet_id or group.orientation != "horizontal":
            continue
        group_y = (group.start_y + group.end_y) / 2.0
        if not (
            row.bbox_min_y - 0.2 <= group_y <= row.bbox_max_y + 0.2
            and endpoint.bbox_min_y - 0.2 <= group_y <= endpoint.bbox_max_y + 0.2
        ):
            continue
        members = [
            line_by_id[line_id]
            for line_id in group.member_line_ids
            if line_id in line_by_id
        ]
        if not any(line.source_block_name == source_block_name for line in members):
            continue
        group_min_x, group_max_x = sorted((group.start_x, group.end_x))
        if endpoint_right:
            reaches = (
                group_min_x <= row.bbox_max_x
                and group_max_x >= endpoint.bbox_min_x - 2.0
                and group_max_x <= endpoint.insert_x + 2.0
            )
        else:
            reaches = (
                group_max_x >= row.bbox_min_x
                and group_min_x <= endpoint.bbox_max_x + 2.0
                and group_min_x >= endpoint.insert_x - 2.0
            )
        if reaches:
            matches.append((abs(group_y - row.insert_y), group.line_group_id))
    return min(matches, default=(0.0, None), key=lambda item: (item[0], item[1]))[1]


def _component_panel_header_group_ids(
    slots: list[dict[str, Any]],
    *,
    source_block_name: str,
    line_groups: list[LineGroup],
    line_by_id: dict[str, LineEntity],
) -> set[str]:
    """Return only the short top/bottom borders enclosing proven slot headers."""

    consumed: set[str] = set()
    for slot in slots:
        slot_x = float(slot["x"])
        title_x = float(slot.get("title_x", slot_x))
        title_y = float(slot["y"])
        for group in line_groups:
            if group.orientation != "horizontal" or not (20.0 <= group.length <= 60.0):
                continue
            group_y = (group.start_y + group.end_y) / 2.0
            if not (title_y - 2.0 <= group_y <= title_y + 5.0):
                continue
            group_min_x, group_max_x = sorted((group.start_x, group.end_x))
            if not (
                group_min_x - 1.0 <= slot_x <= group_max_x + 1.0
                and group_min_x - 1.0 <= title_x <= group_max_x + 1.0
            ):
                continue
            members = [
                line_by_id[line_id]
                for line_id in group.member_line_ids
                if line_id in line_by_id
            ]
            if any(line.source_block_name == source_block_name for line in members):
                consumed.add(group.line_group_id)
    return consumed


def _contiguous_component_panel_runs(
    candidates: list[dict[str, Any]],
) -> list[list[dict[str, Any]]]:
    ordered = sorted(candidates, key=lambda item: int(item["row_number"]))
    runs: list[list[dict[str, Any]]] = []
    for mapping in ordered:
        if not runs or int(mapping["row_number"]) != int(runs[-1][-1]["row_number"]) + 1:
            runs.append([mapping])
        else:
            runs[-1].append(mapping)
    return runs


def _build_component_panel_port_pair(
    mapping: dict[str, Any],
    sheet: SheetRecord,
    pair_ids: IdFactory,
) -> Pair:
    logical_endpoint = str(mapping["logical_endpoint"])
    external_endpoint = str(mapping["right_value"])
    middle_coord = mapping.get("middle_coord") or [None, None]
    right_coord = mapping.get("right_coord") or [None, None]
    evidence = {
        "source": "component_mapping",
        "pair_kind": "component_mapping",
        "component_submode": "structured_component_port_table",
        "ordinary_pair_eligible": False,
        "internal_connectivity_inferred": False,
        "electrical_union_eligible": False,
        "filename": sheet.filename,
        "sheet_no": sheet.sheet_no,
        "sheet_order": sheet.sheet_order,
        "sheet_title": sheet.sheet_title,
        "line_group_id": mapping.get("line_group_id"),
        "line_orientation": "table_row",
        "table_mapping": mapping,
        "score_breakdown": {
            "left_score": 1.0,
            "right_score": 1.0,
            "wire_score": 1.0,
            "ambiguity_gap": None,
        },
    }
    return Pair(
        pair_id=pair_ids.next(),
        line_group_id=str(mapping["line_group_id"]),
        sheet_id=sheet.sheet_id,
        file_id=sheet.file_id,
        selected_pair_candidate_id=None,
        left_value=logical_endpoint,
        right_value=external_endpoint,
        confidence=_COMPONENT_PANEL_PAIR_CONFIDENCE,
        status="pass",
        rationale=(
            "Structured component port table: scoped instance plus plugin slot "
            "and port maps to the same-row outward terminal; ports remain independent."
        ),
        alternative_pair_candidate_ids=[],
        confidence_bucket="high",
        evidence=evidence,
        left_text_id=str(mapping["middle_text_id"]),
        right_text_id=str(mapping["right_text_id"]),
        left_coord_x=middle_coord[0],
        left_coord_y=middle_coord[1],
        right_coord_x=right_coord[0],
        right_coord_y=right_coord[1],
        pair_key=f"{logical_endpoint}->{external_endpoint}",
        left_score=1.0,
        right_score=1.0,
        wire_score=1.0,
        ambiguity_gap=None,
        pair_kind="component_mapping",
    )


def _build_output_contact_matrix_mappings(
    texts: list[TextItem],
    lines: list[LineEntity],
    profile: dict[str, Any],
    sheet: SheetRecord,
) -> list[dict[str, Any]]:
    """Extract full-cell diagonal marks from an output/contact matrix.

    The complete rectangular grid establishes the cells.  A mark is accepted
    only when one non-axis-aligned LINE spans most of one cell in both axes.
    CIRCLE entities used by CLP/KLP strap symbols are intentionally irrelevant.
    """

    rows = sorted(float(value) for value in profile.get("row_axes", []))
    cols = sorted(float(value) for value in profile.get("column_axes", []))
    if len(rows) < 2 or len(cols) < 2:
        return []

    row_texts: dict[int, list[TextItem]] = defaultdict(list)
    for text in texts:
        row_index = _axis_interval_index(rows, text.insert_y)
        if row_index is not None and cols[0] <= text.insert_x <= cols[-1]:
            row_texts[row_index].append(text)

    row_labels: dict[int, TextItem] = {}
    for row_index, candidates in row_texts.items():
        labels = [
            text
            for text in candidates
            if _OUTPUT_MATRIX_ROW_PATTERN.search(text.normalized_text or text.text or "")
        ]
        if labels:
            row_labels[row_index] = min(labels, key=lambda item: (item.insert_x, item.text_id))

    marked_cells: dict[tuple[int, int], list[LineEntity]] = defaultdict(list)
    for line in lines:
        dx = float(line.end_x) - float(line.start_x)
        dy = float(line.end_y) - float(line.start_y)
        if abs(dx) <= _TABLE_GRID_LINE_TOL or abs(dy) <= _TABLE_GRID_LINE_TOL:
            continue
        mid_x = (float(line.start_x) + float(line.end_x)) / 2.0
        mid_y = (float(line.start_y) + float(line.end_y)) / 2.0
        row_index = _axis_interval_index(rows, mid_y)
        col_index = _axis_interval_index(cols, mid_x)
        if row_index is None or col_index is None or row_index not in row_labels:
            continue
        cell_width = cols[col_index + 1] - cols[col_index]
        cell_height = rows[row_index + 1] - rows[row_index]
        if cell_width <= 0 or cell_height <= 0:
            continue
        width_ratio = abs(dx) / cell_width
        height_ratio = abs(dy) / cell_height
        if not (
            _OUTPUT_MATRIX_MARK_MIN_SPAN_RATIO <= width_ratio <= _OUTPUT_MATRIX_MARK_MAX_SPAN_RATIO
            and _OUTPUT_MATRIX_MARK_MIN_SPAN_RATIO <= height_ratio <= _OUTPUT_MATRIX_MARK_MAX_SPAN_RATIO
        ):
            continue
        tolerance = max(_TABLE_GRID_LINE_TOL, min(cell_width, cell_height) * 0.08)
        if not all(
            cols[col_index] - tolerance <= x <= cols[col_index + 1] + tolerance
            and rows[row_index] - tolerance <= y <= rows[row_index + 1] + tolerance
            for x, y in ((line.start_x, line.start_y), (line.end_x, line.end_y))
        ):
            continue
        marked_cells[(row_index, col_index)].append(line)

    if not marked_cells:
        return []

    typical_row_height = median(
        rows[index + 1] - rows[index] for index in range(len(rows) - 1)
    )
    header_max_y = rows[-1] + max(40.0, typical_row_height * 8.0)
    header_texts_by_col: dict[int, list[TextItem]] = defaultdict(list)
    for text in texts:
        if not (rows[-1] < text.insert_y <= header_max_y):
            continue
        col_index = _axis_interval_index(cols, text.insert_x)
        if col_index is not None:
            header_texts_by_col[col_index].append(text)

    mappings: list[dict[str, Any]] = []
    for (row_index, col_index), mark_lines in sorted(
        marked_cells.items(), key=lambda item: (-item[0][0], item[0][1])
    ):
        row_label = row_labels[row_index]
        row_candidates = sorted(row_texts.get(row_index, []), key=lambda item: (item.insert_x, item.text_id))
        row_strap = next(
            (text for text in row_candidates if _OUTPUT_MATRIX_ROW_STRAP_PATTERN.fullmatch(text.normalized_text or "")),
            None,
        )
        row_objects = [
            text
            for text in row_candidates
            if text.text_id != row_label.text_id
            and (row_strap is None or text.text_id != row_strap.text_id)
            and text.insert_x < cols[col_index]
        ]

        header_candidates = sorted(
            header_texts_by_col.get(col_index, []),
            key=lambda item: (item.insert_y, item.insert_x, item.text_id),
        )
        if not header_candidates:
            continue
        column_strap = next(
            (
                text
                for text in header_candidates
                if _OUTPUT_MATRIX_COLUMN_STRAP_PATTERN.fullmatch(text.normalized_text or "")
            ),
            None,
        )
        ordered_headers = ([column_strap] if column_strap is not None else []) + [
            text
            for text in header_candidates
            if column_strap is None or text.text_id != column_strap.text_id
        ]
        header_labels: list[str] = []
        header_text_ids: list[str] = []
        for text in ordered_headers:
            value = text.normalized_text.strip()
            if value and value not in header_labels:
                header_labels.append(value)
                header_text_ids.append(text.text_id)
        if not header_labels:
            continue

        row_output = row_label.normalized_text.strip()
        row_strap_value = row_strap.normalized_text.strip() if row_strap is not None else None
        row_object_values = list(dict.fromkeys(text.normalized_text.strip() for text in row_objects if text.normalized_text.strip()))
        column_value = " | ".join(header_labels)
        row_value = row_strap_value or row_output
        mark_line_ids = sorted({line.line_id for line in mark_lines})
        mark_center = [
            (cols[col_index] + cols[col_index + 1]) / 2.0,
            (rows[row_index] + rows[row_index + 1]) / 2.0,
        ]
        mappings.append(
            {
                "mapping_mode": "output_contact_matrix",
                "sheet_id": sheet.sheet_id,
                "filename": sheet.filename,
                "sheet_no": sheet.sheet_no,
                "row_index": row_index,
                "column_index": col_index,
                "row_value": row_value,
                "row_output": row_output,
                "row_strap": row_strap_value,
                "row_objects": row_object_values,
                "row_object_text_ids": [text.text_id for text in row_objects],
                "row_text_id": row_label.text_id,
                "row_strap_text_id": row_strap.text_id if row_strap is not None else None,
                "column_value": column_value,
                "column_strap": column_strap.normalized_text.strip() if column_strap is not None else None,
                "column_header_labels": header_labels,
                "column_header_text_ids": header_text_ids,
                "mark_line_ids": mark_line_ids,
                "mark_center": mark_center,
                "is_electrical_connectivity": False,
                "internal_connectivity": False,
                "confidence": 0.97,
                "reason_codes": [
                    "VERIFIED_COMPLETE_GRID",
                    "FULL_CELL_DIAGONAL_MARK",
                    "ROW_AND_COLUMN_LABELS_RESOLVED",
                    "NON_CONDUCTIVE_MATRIX_SEMANTICS",
                ],
            }
        )
    return mappings


def _output_contact_matrix_structural_text_ids(
    mappings: list[dict[str, Any]],
) -> list[str]:
    """Return only text identities cited by recovered matrix mappings."""

    text_ids: set[str] = set()
    for mapping in mappings:
        for key in ("row_text_id", "row_strap_text_id"):
            text_id = mapping.get(key)
            if text_id:
                text_ids.add(str(text_id))
        for key in ("row_object_text_ids", "column_header_text_ids"):
            text_ids.update(str(text_id) for text_id in mapping.get(key, []) or [] if text_id)
    return sorted(text_ids)


def _axis_interval_index(axes: list[float], value: float) -> int | None:
    index = bisect_right(axes, float(value)) - 1
    if index < 0 or index >= len(axes) - 1:
        return None
    return index


def extract_terminal_header_table_pairs(
    texts: list[TextItem],
    sheets: list[SheetRecord],
    *,
    pair_id_factory: IdFactory | None = None,
    lines: list[LineEntity] | None = None,
) -> tuple[list[Pair], list[dict[str, Any]]]:
    """Recover header-prefix table mappings inside terminal pages.

    These pages remain terminal diagrams, but a rectangular region can behave
    like a table: header prefix + row number + same-row terminal endpoint.
    """

    texts_by_sheet = _group_by_sheet(texts)
    lines_by_sheet = _group_by_sheet(lines or [])
    pair_ids = pair_id_factory or IdFactory("PTM")
    table_pairs: list[Pair] = []
    table_mappings: list[dict[str, Any]] = []

    for sheet in sheets:
        if sheet.sheet_category != "屏端子图":
            continue
        mappings = _build_terminal_header_table_mappings(
            texts_by_sheet.get(sheet.sheet_id, []), sheet,
            lines=lines_by_sheet.get(sheet.sheet_id, []),
        )
        if not mappings:
            continue
        for mapping in mappings:
            table_pairs.extend(_build_table_pairs(mapping, sheet, pair_ids))
        table_mappings.append(
            {
                "sheet_id": sheet.sheet_id,
                "filename": sheet.filename,
                "sheet_no": sheet.sheet_no,
                "row_count": len(mappings),
                "col_count": 3,
                "three_column": True,
                "mappings": mappings,
            }
        )

    return table_pairs, table_mappings


def _detect_table_grid(
    lines: list[LineEntity],
    polylines: list[PolylineRecord],
    sheet: SheetRecord,
) -> tuple[list[float], list[float]] | None:
    """从长水平线和长竖直线推断表格网格线，返回 (row_y_values, col_x_values)。"""
    audit_bbox = sheet.audit_area_bbox
    if audit_bbox is None:
        return None
    min_x, min_y, max_x, max_y = audit_bbox
    width = max_x - min_x
    height = max_y - min_y
    if width <= 0 or height <= 0:
        return None

    # 收集水平网格线（y 值）
    horizontal_ys: list[float] = []
    tol = 2.0
    min_grid_length = width * 0.3
    for line in lines:
        if line.length < min_grid_length:
            continue
        angle = abs(line.angle_deg)
        if angle <= tol or abs(angle - 180.0) <= tol:
            mid_x = (line.start_x + line.end_x) / 2.0
            mid_y = (line.start_y + line.end_y) / 2.0
            if min_x <= mid_x <= max_x and min_y <= mid_y <= max_y:
                horizontal_ys.append(mid_y)

    # 收集竖直网格线（x 值）
    vertical_xs: list[float] = []
    min_grid_length_v = height * 0.3
    for line in lines:
        if line.length < min_grid_length_v:
            continue
        angle = abs(line.angle_deg)
        if abs(angle - 90.0) <= tol:
            mid_x = (line.start_x + line.end_x) / 2.0
            mid_y = (line.start_y + line.end_y) / 2.0
            if min_x <= mid_x <= max_x and min_y <= mid_y <= max_y:
                vertical_xs.append(mid_x)

    # polyline 也贡献网格线（闭合矩形的边）
    for polyline in polylines:
        if not _polyline_in_audit_area(polyline, sheet):
            continue
        # 用 bbox 中心判断，简化处理
        mid_x = (polyline.bbox_min_x + polyline.bbox_max_x) / 2.0
        mid_y = (polyline.bbox_min_y + polyline.bbox_max_y) / 2.0
        if not (min_x <= mid_x <= max_x and min_y <= mid_y <= max_y):
            continue
        poly_width = polyline.bbox_max_x - polyline.bbox_min_x
        poly_height = polyline.bbox_max_y - polyline.bbox_min_y
        if poly_width > width * 0.3:
            horizontal_ys.append((polyline.bbox_min_y + polyline.bbox_max_y) / 2.0)
        if poly_height > height * 0.3:
            vertical_xs.append((polyline.bbox_min_x + polyline.bbox_max_x) / 2.0)

    rows = _cluster_values(sorted(horizontal_ys), _TABLE_GRID_LINE_TOL)
    cols = _cluster_values(sorted(vertical_xs), _TABLE_GRID_LINE_TOL)
    if len(rows) < _TABLE_MIN_ROWS or len(cols) < _TABLE_MIN_COLS:
        return None
    return rows, cols


def _cluster_values(values: list[float], tol: float) -> list[float]:
    if not values:
        return []
    clusters: list[list[float]] = [[values[0]]]
    for value in values[1:]:
        cluster = clusters[-1]
        if abs(value - cluster[-1]) <= tol:
            cluster.append(value)
        else:
            clusters.append([value])
    return [sum(cluster) / len(cluster) for cluster in clusters]


def _build_cells(rows: list[float], cols: list[float]) -> list[dict[str, float]]:
    """行列交叉形成单元格 bbox。"""
    cells: list[dict[str, float]] = []
    sorted_rows = sorted(rows)
    sorted_cols = sorted(cols)
    for row_index in range(len(sorted_rows) - 1):
        for col_index in range(len(sorted_cols) - 1):
            cells.append(
                {
                    "row_index": row_index,
                    "col_index": col_index,
                    "min_x": sorted_cols[col_index],
                    "max_x": sorted_cols[col_index + 1],
                    "min_y": sorted_rows[row_index],
                    "max_y": sorted_rows[row_index + 1],
                }
            )
    return cells


def _assign_texts_to_cells(
    texts: list[TextItem],
    cells: list[dict[str, float]],
    sheet: SheetRecord,
) -> dict[tuple[int, int], list[TextItem]]:
    """把审计区内文本分配到单元格。"""
    cell_values: dict[tuple[int, int], list[TextItem]] = defaultdict(list)
    for text in texts:
        if not _text_in_audit_area(text, sheet):
            continue
        for cell in cells:
            if cell["min_x"] <= text.insert_x <= cell["max_x"] and cell["min_y"] <= text.insert_y <= cell["max_y"]:
                cell_values[(cell["row_index"], cell["col_index"])].append(text)
                break
    return cell_values


def _build_three_column_mappings(
    cell_values: dict[tuple[int, int], list[TextItem]],
    cols: list[float],
    rows: list[float],
    sheet: SheetRecord,
) -> list[dict[str, Any]]:
    """对三列表格生成映射记录。

    优先识别“表头前缀 + 行号”的表头型三列表格；未命中时回退到数值三列表格。
    """
    header_mappings = _build_header_semantic_mappings(cell_values, rows, sheet)
    if header_mappings:
        return header_mappings

    mappings: list[dict[str, Any]] = []
    row_count = len(rows) - 1
    for row_index in range(row_count):
        # A value cell carries at most one numeral. A cell with several different numerals is an array
        # (for example a port-number strip), not a table value, and "the first numeral" picked
        # from it would pair unrelated items. Identical text repeated in one cell is one numeral.
        # Notes or header prefixes beside one numeral are fine.
        if any(
            len({item.normalized_text for item in cell_values.get((row_index, col), [])
                 if _looks_like_numeric_value(item.normalized_text)}) > 1
            for col in (0, 1, 2)
        ):
            continue
        left_text = _numeric_cell_text(cell_values.get((row_index, 0), []))
        middle_text = _numeric_cell_text(cell_values.get((row_index, 1), []))
        right_text = _numeric_cell_text(cell_values.get((row_index, 2), []))
        if middle_text is None:
            continue
        middle_value = middle_text.normalized_text
        left_value = left_text.normalized_text if left_text is not None else None
        right_value = right_text.normalized_text if right_text is not None else None
        if not _looks_like_numeric_value(middle_value):
            continue
        if left_value is None and right_value is None:
            continue
        mappings.append(
            {
                "mapping_mode": "numeric_three_column",
                "sheet_id": sheet.sheet_id,
                "filename": sheet.filename,
                "sheet_no": sheet.sheet_no,
                "row_index": row_index,
                "left_value": left_value,
                "middle_value": middle_value,
                "right_value": right_value,
                "left_text_id": left_text.text_id if left_text is not None else None,
                "middle_text_id": middle_text.text_id,
                "right_text_id": right_text.text_id if right_text is not None else None,
                "left_coord": [left_text.insert_x, left_text.insert_y] if left_text is not None else None,
                "middle_coord": [middle_text.insert_x, middle_text.insert_y],
                "right_coord": [right_text.insert_x, right_text.insert_y] if right_text is not None else None,
                "column_roles": {
                    "left": "numeric_outer",
                    "middle": "numeric_center",
                    "right": "numeric_outer",
                },
            }
        )
    return mappings


def _build_header_semantic_mappings(
    cell_values: dict[tuple[int, int], list[TextItem]],
    rows: list[float],
    sheet: SheetRecord,
) -> list[dict[str, Any]]:
    row_count = len(rows) - 1
    if row_count < 2:
        return []

    header_text = _header_prefix_cell_text(cell_values.get((0, 1), []))
    header_prefix = header_text.normalized_text if header_text is not None else None
    if not _looks_like_header_prefix(header_prefix):
        return []

    mappings: list[dict[str, Any]] = []
    expected_row_number = 1
    for row_index in range(1, row_count):
        left_text = _endpoint_cell_text(cell_values.get((row_index, 0), []))
        middle_text = _numeric_cell_text(cell_values.get((row_index, 1), []))
        right_text = _endpoint_cell_text(cell_values.get((row_index, 2), []))
        if middle_text is None or not _looks_like_numeric_value(middle_text.normalized_text):
            return []

        row_number = int(middle_text.normalized_text)
        if row_number != expected_row_number:
            return []
        expected_row_number += 1

        left_endpoint_value = left_text.normalized_text if left_text is not None else None
        right_endpoint_value = right_text.normalized_text if right_text is not None else None
        if left_endpoint_value is None and right_endpoint_value is None:
            continue

        logical_endpoint = f"{header_prefix}{row_number}"
        mappings.append(
            {
                "mapping_mode": "header_semantic_three_column",
                "sheet_id": sheet.sheet_id,
                "filename": sheet.filename,
                "sheet_no": sheet.sheet_no,
                "row_index": row_index,
                "header_prefix": header_prefix,
                "header_text_id": header_text.text_id if header_text is not None else None,
                "header_coord": [header_text.insert_x, header_text.insert_y] if header_text is not None else None,
                "row_number": row_number,
                "middle_value": middle_text.normalized_text,
                "middle_text_id": middle_text.text_id,
                "middle_coord": [middle_text.insert_x, middle_text.insert_y],
                "logical_endpoint": logical_endpoint,
                "left_value": left_endpoint_value,
                "right_value": right_endpoint_value,
                "left_text_id": left_text.text_id if left_text is not None else None,
                "right_text_id": right_text.text_id if right_text is not None else None,
                "left_coord": [left_text.insert_x, left_text.insert_y] if left_text is not None else None,
                "right_coord": [right_text.insert_x, right_text.insert_y] if right_text is not None else None,
                "row_number_sequence_valid": True,
                "column_roles": {
                    "left": "terminal_endpoint",
                    "middle": "row_number",
                    "right": "terminal_endpoint",
                },
            }
        )
    return mappings


def _build_terminal_header_table_mappings(
    texts: list[TextItem],
    sheet: SheetRecord,
    *,
    lines: list[LineEntity] | None = None,
) -> list[dict[str, Any]]:
    audit_texts = [text for text in texts if _text_in_audit_area(text, sheet)]
    header_band_texts = [
        text
        for text in texts
        if _text_in_audit_area(text, sheet) or _text_in_terminal_header_band(text, sheet)
    ]
    row_numbers = [text for text in audit_texts if _looks_like_numeric_value(text.normalized_text)]
    endpoints = [text for text in audit_texts if _looks_like_table_endpoint(text.normalized_text)]
    if not row_numbers or not endpoints:
        return []

    shuoming_labels = [
        text
        for text in header_band_texts
        if str(text.normalized_text).strip() == _TERMINAL_HEADER_DESCRIPTION_LABEL
    ]
    terminal_header_identities: dict[str, tuple[str, int | None]] = {}
    terminal_headers: list[TextItem] = []
    for text in header_band_texts:
        has_shuoming = _find_terminal_header_shuoming(text, shuoming_labels) is not None
        identity = _terminal_header_identity(
            text.normalized_text,
            allow_plain=has_shuoming,
            allow_continuation=has_shuoming,
        )
        if identity is None:
            continue
        terminal_headers.append(text)
        terminal_header_identities[text.text_id] = identity
    if not terminal_headers:
        return []

    regular_terminal_headers = [
        header
        for header in terminal_headers
        if terminal_header_identities[header.text_id][1] is None
    ]
    shared_rows_by_header: dict[str, list[list[TextItem]]] = {}
    shared_row_endpoint_sides: dict[tuple[str, str], str] = {}
    bracketed_header_pairs: set[tuple[str, str]] = set()
    for lower_header in regular_terminal_headers:
        if _find_terminal_header_shuoming(lower_header, shuoming_labels) is None:
            continue
        rows_above = _collect_terminal_header_rows_above(
            lower_header,
            row_numbers,
            terminal_headers,
        )
        if len(rows_above) < 2:
            continue
        if not _terminal_header_rows_touch_header_cell(lower_header, rows_above, lines or []):
            continue
        row_ids_above = [row.text_id for row in rows_above]
        for upper_header in regular_terminal_headers:
            if upper_header.insert_y <= lower_header.insert_y:
                continue
            rows_below_upper = _collect_terminal_header_rows(
                upper_header,
                row_numbers,
                regular_terminal_headers,
                lines=lines,
            )
            if [row.text_id for row in rows_below_upper] != row_ids_above:
                continue
            shared_rows_by_header.setdefault(lower_header.text_id, []).append(rows_above)
            bracketed_header_pairs.add((upper_header.text_id, lower_header.text_id))
            for row in rows_above:
                shared_row_endpoint_sides[(upper_header.text_id, row.text_id)] = "right"
                shared_row_endpoint_sides[(lower_header.text_id, row.text_id)] = "left"
            break

    mappings: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for header in sorted(terminal_headers, key=lambda item: (-item.insert_y, item.insert_x, item.text_id)):
        header_prefix, continuation_from_row = terminal_header_identities[header.text_id]
        shuoming = _find_terminal_header_shuoming(header, shuoming_labels)
        if continuation_from_row is None:
            ownership_headers = regular_terminal_headers
            ordered_rows = _collect_terminal_header_rows(
                header,
                row_numbers,
                ownership_headers,
                allow_rows_above=shuoming is not None,
                lines=lines,
            )
        else:
            ownership_headers = terminal_headers
            ordered_rows = _collect_terminal_header_continuation_rows(
                header,
                row_numbers,
                ownership_headers,
                continuation_from_row=continuation_from_row,
                lines=lines,
            )
        ordered_row_groups = [ordered_rows] if ordered_rows else []
        if ordered_rows and all(row.insert_y > header.insert_y for row in ordered_rows):
            if not _terminal_header_rows_touch_header_cell(header, ordered_rows, lines or []):
                ordered_row_groups = []
        ordered_row_groups.extend(shared_rows_by_header.get(header.text_id, []))
        rows_to_map = [
            row
            for row_group in ordered_row_groups
            if _terminal_header_group_has_structure(
                row_group,
                endpoints,
                has_shuoming=shuoming is not None,
                has_explicit_continuation=continuation_from_row is not None,
                has_verified_grid=bool(lines)
                and _terminal_header_row_has_grid_cell(header, lines)
                and all(_terminal_header_row_has_grid_cell(row, lines) for row in row_group),
            )
            for row in row_group
        ]

        for row in rows_to_map:
            row_number = int(row.normalized_text)
            row_endpoints = [
                endpoint
                for endpoint in _same_row_terminal_endpoints(row, endpoints, shuoming=shuoming)
                if _terminal_header_endpoint_owned_by_row(
                    endpoint,
                    row,
                    header,
                    terminal_headers,
                    row_numbers,
                    shared_row_endpoint_sides,
                    bracketed_header_pairs,
                    lines=lines,
                )
            ]
            if not row_endpoints:
                continue
            logical_endpoint = _compose_terminal_header_logical_endpoint(header_prefix, row_number)
            for endpoint in row_endpoints:
                dedupe_key = (header.text_id, row.text_id, endpoint.text_id)
                if dedupe_key in seen:
                    continue
                seen.add(dedupe_key)
                side_key = "left" if endpoint.insert_x < row.insert_x else "right"
                mappings.append(
                    {
                        "mapping_mode": "terminal_header_table",
                        "sheet_id": sheet.sheet_id,
                        "filename": sheet.filename,
                        "sheet_no": sheet.sheet_no,
                        "header_prefix": header_prefix,
                        "header_text_id": header.text_id,
                        "header_coord": [header.insert_x, header.insert_y],
                        "header_outside_audit_area": not _text_in_audit_area(header, sheet),
                        "continuation_from_row": continuation_from_row,
                        "row_number": row_number,
                        "middle_value": row.normalized_text,
                        "middle_text_id": row.text_id,
                        "middle_coord": [row.insert_x, row.insert_y],
                        "logical_endpoint": logical_endpoint,
                        "left_value": endpoint.normalized_text if side_key == "left" else None,
                        "right_value": endpoint.normalized_text if side_key == "right" else None,
                        "left_text_id": endpoint.text_id if side_key == "left" else None,
                        "right_text_id": endpoint.text_id if side_key == "right" else None,
                        "left_coord": [endpoint.insert_x, endpoint.insert_y] if side_key == "left" else None,
                        "right_coord": [endpoint.insert_x, endpoint.insert_y] if side_key == "right" else None,
                        "row_number_sequence_valid": True,
                        "has_shuoming_column": shuoming is not None,
                        "shuoming_text_id": shuoming.text_id if shuoming is not None else None,
                        "endpoint_column_x": endpoint.insert_x,
                        "endpoint_column_authority": "nearest_header_or_named_row",
                        "column_roles": {
                            "left": "terminal_endpoint" if side_key == "left" else "empty",
                            "middle": "row_number",
                            "right": "terminal_endpoint" if side_key == "right" else "empty",
                            "description": "shuoming" if shuoming is not None else "empty",
                        },
                    }
                )
    return mappings


def _build_table_pairs(
    mapping: dict[str, Any],
    sheet: SheetRecord,
    pair_ids: IdFactory,
) -> list[Pair]:
    """把一条三列映射记录转成 Pair。

    - 数值三列表格：优先生成 中列 -> 右列，若右列缺失则生成 中列 -> 左列
    - 表头型三列表格：为同一行左右两侧接线端分别生成 `logical_endpoint -> endpoint`
    """
    if mapping.get("mapping_mode") in {"header_semantic_three_column", "backplate_virtual_table", "terminal_header_table"}:
        return _build_header_semantic_pairs(mapping, sheet, pair_ids)

    middle_value = mapping.get("middle_value")
    right_value = mapping.get("right_value")
    left_value = mapping.get("left_value")
    if middle_value is None:
        return []
    # 优先中列->右列，其次中列->左列
    if right_value is not None:
        left_pair_value = middle_value
        right_pair_value = right_value
        left_text_id = mapping.get("middle_text_id")
        right_text_id = mapping.get("right_text_id")
        left_coord = mapping.get("middle_coord")
        right_coord = mapping.get("right_coord")
    elif left_value is not None:
        left_pair_value = left_value
        right_pair_value = middle_value
        left_text_id = mapping.get("left_text_id")
        right_text_id = mapping.get("middle_text_id")
        left_coord = mapping.get("left_coord")
        right_coord = mapping.get("middle_coord")
    else:
        return []

    pair_key = f"{left_pair_value}->{right_pair_value}"
    if hasattr(pair_ids, "admit") and not pair_ids.admit(sheet, left_pair_value, right_pair_value,
            left_text_id, right_text_id, kind="table_mapping"):
        return []
    evidence = {
        "source": "table_mapping",
        "pair_kind": "table_mapping",
        "filename": sheet.filename,
        "sheet_no": sheet.sheet_no,
        "sheet_order": sheet.sheet_order,
        "sheet_title": sheet.sheet_title,
        "line_orientation": "table",
        "row_band_id": None,
        "left_side_label": "middle",
        "right_side_label": "outer",
        "table_mapping": mapping,
        "score_breakdown": {
            "left_score": 1.0,
            "right_score": 1.0,
            "wire_score": 1.0,
            "ambiguity_gap": None,
        },
    }
    return [
        Pair(
            pair_id=pair_ids.next(),
            line_group_id=None,
            sheet_id=sheet.sheet_id,
            file_id=sheet.file_id,
            selected_pair_candidate_id=None,
            left_value=left_pair_value,
            right_value=right_pair_value,
            confidence=_TABLE_PAIR_CONFIDENCE,
            status="pass",
            rationale="Three-column table mapping: middle column associated with outer column as high-confidence source.",
            alternative_pair_candidate_ids=[],
            confidence_bucket="high",
            evidence=evidence,
            left_text_id=left_text_id,
            right_text_id=right_text_id,
            left_coord_x=left_coord[0] if left_coord else None,
            left_coord_y=left_coord[1] if left_coord else None,
            right_coord_x=right_coord[0] if right_coord else None,
            right_coord_y=right_coord[1] if right_coord else None,
            pair_key=pair_key,
            left_score=1.0,
            right_score=1.0,
            wire_score=1.0,
            ambiguity_gap=None,
            pair_kind="table_mapping",
        )
    ]


def _build_header_semantic_pairs(
    mapping: dict[str, Any],
    sheet: SheetRecord,
    pair_ids: IdFactory,
) -> list[Pair]:
    logical_endpoint = mapping.get("logical_endpoint")
    if not logical_endpoint:
        return []
    if mapping.get("mapping_mode") == "backplate_virtual_table" and mapping.get("right_values"):
        # Each connection retains its original cell text and physical row anchor.
        return [
            pair
            for value in mapping["right_values"]
            for pair in _build_header_semantic_pairs(
                {**mapping, "right_value": value, "right_values": None,
                 "right_endpoint_group": mapping["right_values"]},
                sheet,
                pair_ids,
            )
        ]

    pairs: list[Pair] = []
    for side_key, side_label in (("left_value", "left_endpoint"), ("right_value", "right_endpoint")):
        endpoint_value = mapping.get(side_key)
        if not endpoint_value:
            continue
        endpoint_text_id = mapping.get("left_text_id") if side_key == "left_value" else mapping.get("right_text_id")
        endpoint_coord = mapping.get("left_coord") if side_key == "left_value" else mapping.get("right_coord")
        if hasattr(pair_ids, "admit") and not pair_ids.admit(sheet, logical_endpoint, endpoint_value,
                mapping.get("middle_text_id"), endpoint_text_id, kind="table_mapping"):
            continue
        evidence = {
            "source": "table_mapping",
            "pair_kind": "table_mapping",
            "filename": sheet.filename,
            "sheet_no": sheet.sheet_no,
            "sheet_order": sheet.sheet_order,
            "sheet_title": sheet.sheet_title,
            "line_orientation": "table",
            "row_band_id": None,
            "left_side_label": "logical_endpoint",
            "right_side_label": side_label,
            "table_mapping": mapping,
            "score_breakdown": {
                "left_score": 1.0,
                "right_score": 1.0,
                "wire_score": 1.0,
                "ambiguity_gap": None,
            },
        }
        pairs.append(
            Pair(
                pair_id=pair_ids.next(),
                line_group_id=None,
                sheet_id=sheet.sheet_id,
                file_id=sheet.file_id,
                selected_pair_candidate_id=None,
                left_value=logical_endpoint,
                right_value=endpoint_value,
                confidence=_TABLE_PAIR_CONFIDENCE,
                status="pass",
                rationale=_table_pair_rationale(mapping),
                alternative_pair_candidate_ids=[],
                confidence_bucket="high",
                evidence=evidence,
                left_text_id=mapping.get("middle_text_id"),
                right_text_id=endpoint_text_id,
                left_coord_x=(mapping.get("middle_coord") or [None, None])[0],
                left_coord_y=(mapping.get("middle_coord") or [None, None])[1],
                right_coord_x=endpoint_coord[0] if endpoint_coord else None,
                right_coord_y=endpoint_coord[1] if endpoint_coord else None,
                pair_key=f"{logical_endpoint}->{endpoint_value}",
                left_score=1.0,
                right_score=1.0,
                wire_score=1.0,
                ambiguity_gap=None,
                pair_kind="table_mapping",
            )
        )
        if mapping.get("mapping_mode") == "backplate_virtual_table":
            pairs[-1].evidence["terminal_identity"] = backplate_identity(pairs[-1])
    return pairs


def _table_pair_rationale(mapping: dict[str, Any]) -> str:
    if mapping.get("mapping_mode") == "backplate_virtual_table":
        if mapping.get("composite_device_instance"):
            return (
                "Composite backplate mapping: device instance scopes plugin pin codes "
                "to external terminal designators (e.g. 1-25KLP1-2 → 1-25n201)."
            )
        return "Backplate virtual table mapping: normalized block header plus row number associated with external terminal endpoint."
    if mapping.get("mapping_mode") == "terminal_header_table":
        return "Terminal header table mapping: synthesized header-row endpoint associated with same-row terminal text."
    return "Header semantic three-column table mapping: synthesized logical endpoint associated with row endpoint text."


def _build_backplate_virtual_mappings(
    texts: list[TextItem],
    sheet: SheetRecord,
    lines: list[LineEntity] = (),
) -> list[dict[str, Any]]:
    """Build mappings from backplate INSERT virtual rows to external terminal texts."""
    rectangles = panel_rectangles(lines)
    mappings = _build_backplate_virtual_single_cell_mappings(texts, sheet, rectangles=rectangles)
    comma_cells = {
        text.text_id: values for text in texts
        if not text.source_block_name and _text_in_audit_area(text, sheet)
        if (values := _backplate_endpoint_group(text.normalized_text))
    }
    if not comma_cells:
        return mappings

    # Keep the scalar extraction's choices. A comma cell may contribute only
    # when the same row geometry maps it to a previously unmapped physical pin.
    used_pins = {mapping["middle_text_id"] for mapping in mappings}
    used_endpoints = {mapping["right_text_id"] for mapping in mappings}
    texts_by_id = {text.text_id: text for text in texts}
    for mapping in _build_backplate_virtual_single_cell_mappings(texts, sheet, comma_cells, rectangles=rectangles):
        text_id = mapping["right_text_id"]
        if text_id in used_endpoints or mapping["middle_text_id"] in used_pins:
            continue
        if text_id in comma_cells:
            mapping.update(right_values=comma_cells[text_id], right_endpoint_raw=texts_by_id[text_id].normalized_text)
        mappings.append(mapping)
        used_pins.add(mapping["middle_text_id"])
        used_endpoints.add(text_id)
    return mappings


def _build_backplate_virtual_single_cell_mappings(
    texts: list[TextItem],
    sheet: SheetRecord,
    comma_cells: dict[str, list[str]] | None = None,
    *,
    rectangles=None,
) -> list[dict[str, Any]]:
    audit_texts = [text for text in texts if _text_in_audit_area(text, sheet)]
    virtual_texts = [text for text in audit_texts if text.source_block_name]
    if not virtual_texts:
        return []

    free_texts = [text for text in audit_texts if not text.source_block_name]
    device_instance = _resolve_backplate_device_instance(free_texts, sheet, page_texts=texts)
    headers = [text for text in virtual_texts if _looks_like_backplate_header(text.normalized_text)]
    rows = [text for text in virtual_texts if _looks_like_backplate_row_number(text.normalized_text)]
    endpoints = [
        text
        for text in free_texts
        if _looks_like_backplate_endpoint(_normalize_backplate_endpoint(text.normalized_text))
        or text.text_id in (comma_cells or {})
    ]
    if not rows or not endpoints:
        return []

    rectangles = rectangles or {}
    plugin_slots = _collect_backplate_plugin_slots(virtual_texts, rectangles)
    _annotate_plugin_bay_bounds(plugin_slots)
    mappings: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str, str]] = set()
    used_endpoint_ids: set[str] = set()
    used_pin_ids: set[str] = set()

    # Composite PMU / 测控 rear wiring: pin lattice under whole-device instance name.
    # Prefer pin→external mappings scoped as {instance}{plugin}{pin:02d} so that
    # template headers (Ia1/LAN2) reused across plugin columns do not collide.
    # Power dual-column bays must not steal BI bay endpoints — bay bounds enforce this.
    # Keep classic header mappings (BI1/BI2) after composite for template-scoped keys.
    if device_instance and plugin_slots:
        composite_mappings = _build_composite_pin_grid_mappings(
            sheet=sheet,
            device_instance=device_instance,
            rows=rows,
            endpoints=endpoints,
            virtual_texts=virtual_texts,
            plugin_slots=plugin_slots,
            seen=seen,
            used_endpoint_ids=used_endpoint_ids,
            used_pin_ids=used_pin_ids,
        )
        if len(composite_mappings) >= _BACKPLATE_MIN_HEADER_ENDPOINT_HITS:
            mappings.extend(composite_mappings)

    if not headers and not mappings:
        return mappings

    headers_by_prefix: dict[str, list[TextItem]] = defaultdict(list)
    numbered_model_slots = {header.text_id: _backplate_numbered_model_slot(
                                header, virtual_texts, panel_for_header(header, rectangles))
                            for header in headers}
    slot_text_ids = {slot.get("slot_text_id") for slot in
                     [*plugin_slots, *[slot for slot in numbered_model_slots.values() if slot]]}
    for header in headers:
        prefix = _normalize_backplate_header_prefix(header.normalized_text)
        if prefix:
            headers_by_prefix[prefix].append(header)

    def _header_priority(item: TextItem) -> tuple[str, int, float, float, str]:
        prefix = _normalize_backplate_header_prefix(item.normalized_text)
        peer_count = len(headers_by_prefix.get(prefix or "", []))
        return (item.source_block_name or "", -peer_count, -item.insert_y, item.insert_x, item.text_id)

    for header in sorted(headers, key=_header_priority):
        header_prefix = _normalize_backplate_header_prefix(header.normalized_text)
        if not header_prefix:
            continue
        panel = panel_for_header(header, rectangles)
        # Skip signal-name headers already covered as pin-grid bays (e.g. BI1 when
        # collected as plugin slot 2). Prefer instance/header form only when the bay
        # was not fully mapped by the composite pin lattice.
        header_rows = [
            row
            for row in rows
            if row.source_block_name == header.source_block_name
            and 0.0 < header.insert_y - row.insert_y <= _BACKPLATE_HEADER_Y_SPAN
            and abs(row.insert_x - header.insert_x) <= _BACKPLATE_HEADER_X_TOL
            and row.text_id not in used_pin_ids
            and row.text_id not in slot_text_ids
            and virtual_owner(row.handle) is not None
            and virtual_owner(row.handle) == virtual_owner(header.handle)
            and (panel is None or text_in_panel(row, panel))
            and not any(
                (numbered_model_slots.get(peer.text_id) or _is_backplate_model_header(peer.normalized_text))
                and peer.source_block_name == header.source_block_name
                and virtual_owner(peer.handle) == virtual_owner(header.handle)
                and row.insert_y < peer.insert_y < header.insert_y
                and abs(row.insert_x - peer.insert_x) <= _BACKPLATE_HEADER_X_TOL
                for peer in headers
            )
        ]
        # Dual pin columns under one header must not become @c1 collision keys.
        # Only disambiguate when the same header_prefix is stamped on multiple bays.
        multi_bay_headers = headers_by_prefix.get(header_prefix) or [header]
        use_column_key = len(multi_bay_headers) > 1
        header_mappings: list[dict[str, Any]] = []
        pin_counts = Counter(int(row.normalized_text) for row in header_rows)
        header_seen: set[tuple[str, str, str, str]] = set()
        header_endpoint_ids: set[str] = set()
        header_pin_ids: set[str] = set()
        for row in sorted(header_rows, key=lambda item: (-item.insert_y, item.insert_x, item.text_id)):
            endpoint = _nearest_backplate_endpoint(
                row,
                [
                    item
                    for item in endpoints
                    if item.text_id not in used_endpoint_ids
                    and item.text_id not in header_endpoint_ids
                ],
            )
            if endpoint is None:
                continue
            # When composite pin-grid already bound this pin text or endpoint, skip
            # the template header-row alias that floods cross-page scope reviews.
            if endpoint.text_id in used_endpoint_ids or any(
                mapping.get("middle_text_id") == row.text_id
                or mapping.get("right_text_id") == endpoint.text_id
                for mapping in mappings
            ):
                continue
            row_number = int(row.normalized_text)
            endpoint_value = _normalize_backplate_endpoint(endpoint.normalized_text)
            column_key = (
                _backplate_column_key(header.insert_x, multi_bay_headers)
                if use_column_key
                else None
            )
            # Only attach a plugin bay when the pin actually sits inside that bay —
            # distant CPU/Power fallbacks must not rewrite BI1-1 into 1-21n601.
            plugin = _nearest_plugin_slot(row.insert_x, row.insert_y,
                [slot for slot in plugin_slots if slot.get("owner") == virtual_owner(row.handle)
                 and (slot["panel"] is None or slot["panel"] == panel)])
            if plugin is not None and not _point_in_plugin_bay(row.insert_x, row.insert_y, plugin):
                plugin = None
            numbered_model_slot = numbered_model_slots.get(header.text_id)
            if numbered_model_slot is not None:
                plugin = numbered_model_slot
            # Prefer instance/header-row for classic template headers (BI1/NDY) so
            # multi-device pages keep stable human-readable scope keys.
            use_plugin_for_key = bool(
                plugin
                and plugin.get("slot") is not None
                and (_plugin_title_is_pin_grid_bay(plugin.get("title"))
                     or plugin.get("authority") == "same_row_model_and_slot")
            )
            logical_endpoint = _compose_backplate_logical_endpoint(
                device_instance=device_instance,
                header_prefix=header_prefix,
                row_number=row_number,
                plugin_slot=plugin if use_plugin_for_key else None,
                column_key=column_key,
            )
            dedupe_key = (header.text_id, row.text_id, endpoint.text_id, logical_endpoint)
            if dedupe_key in seen or dedupe_key in header_seen:
                continue
            header_seen.add(dedupe_key)
            header_endpoint_ids.add(endpoint.text_id)
            header_pin_ids.add(row.text_id)
            header_mappings.append(
                {
                    "mapping_mode": "backplate_virtual_table",
                    "sheet_id": sheet.sheet_id,
                    "filename": sheet.filename,
                    "sheet_no": sheet.sheet_no,
                    "source_block_name": header.source_block_name,
                    "header_prefix": header_prefix,
                    "raw_header_text": header.normalized_text,
                    "header_text_id": header.text_id,
                    "header_handle": header.handle,
                    "header_coord": [header.insert_x, header.insert_y],
                    "row_number": row_number,
                    "raw_row_number": row.normalized_text,
                    "middle_value": row.normalized_text,
                    "middle_text_id": row.text_id,
                    "middle_handle": row.handle,
                    "middle_height": row.height,
                    "middle_coord": [row.insert_x, row.insert_y],
                    "logical_endpoint": logical_endpoint,
                    "left_value": None,
                    "right_value": endpoint_value,
                    "left_text_id": None,
                    "right_text_id": endpoint.text_id,
                    "left_coord": None,
                    "right_coord": [endpoint.insert_x, endpoint.insert_y],
                    "row_number_sequence_valid": pin_counts[row_number] == 1,
                    "pin_number_unique_in_section": pin_counts[row_number] == 1,
                    "semantic_notes": _nearby_backplate_notes(row, virtual_texts),
                    "composite_device_instance": device_instance,
                    "plugin_slot": plugin.get("slot") if plugin else None,
                    "plugin_title": plugin.get("title") if plugin else None,
                    "plugin_slot_text_id": plugin.get("slot_text_id") if plugin else None,
                    "plugin_slot_handle": plugin.get("slot_handle") if plugin else None,
                    "plugin_slot_authority": plugin.get("authority") if plugin else None,
                    "panel_handle": panel[0] if panel else None,
                    "column_key": column_key,
                    "column_roles": {
                        "left": "virtual_row_number",
                        "middle": "virtual_row_number",
                        "right": "external_terminal_endpoint",
                    },
                }
            )
        if len(header_mappings) < _BACKPLATE_MIN_HEADER_ENDPOINT_HITS:
            continue
        seen.update(header_seen)
        used_endpoint_ids.update(header_endpoint_ids)
        used_pin_ids.update(header_pin_ids)
        mappings.extend(header_mappings)
    return mappings


_REAR_WIRING_CAPTION_PATTERN = re.compile(
    r"(?i)^\s*(\d+(?:-\d+)*[A-Za-z])\s*REAR\s*WIRING(?:\s*\d+)?\s*$"
)
_STANDALONE_REAR_WIRING_CAPTION_PATTERN = re.compile(r"(?i)^\s*REAR\s*WIRING(?:\s*\d+)?\s*$")
_BARE_BACKPLATE_DEVICE_PATTERN = re.compile(r"(?i)^\d+[A-Z]$")
_BACKPLATE_MODEL_PATTERN = re.compile(r"(?i)^(?=.{6,}$)(?=.*[A-Z])(?=.*\d)[A-Z0-9]+(?:-[A-Z0-9]+)+$")


def _device_selector_text_allowed(text: TextItem) -> bool:
    return not is_invisible_text(text) and dxf_text_visibility(text) is not False


def _rear_wiring_caption_device(page_texts: list[TextItem]) -> str | None:
    """Device named by the page's own rear-wiring caption, e.g. "4n REAR WIRING 2" -> "4n".

    The caption is printed on the drawing (title area), so it outranks the template device field
    that some backplate blocks carry. Only a single distinct device on the page is used; several
    different captions on one page are ambiguous and fall back to the older rules.
    """
    devices = {
        match.group(1)
        for text in page_texts
        if _device_selector_text_allowed(text)
        for match in [_REAR_WIRING_CAPTION_PATTERN.match(str(text.normalized_text or ""))]
        if match
    }
    return devices.pop() if len(devices) == 1 else None


def _resolve_backplate_device_instance(
    free_texts: list[TextItem],
    sheet: SheetRecord,
    page_texts: list[TextItem] | None = None,
) -> str | None:
    """Whole-device instance above plugin tables, e.g. 1-25n / 2-21n.

    Order: sheet title / filename (existing), then the page's rear-wiring caption, then the
    template device field among free texts (existing fallback).
    """
    # The extracted rear-wiring title identifies the local device. Whole-page
    # free text can also contain cabinet/title-block references to other devices.
    for blob in (sheet.sheet_title or "", sheet.filename or ""):
        match = _DEVICE_INSTANCE_TITLE_PATTERN.search(blob)
        if match:
            return next(group for group in match.groups() if group)
        # Without an explicit rear-wiring marker, retain the historical
        # compound-instance fallback; a bare value such as "5n" is too weak.
        bare = re.search(r"(\d+-\d+[A-Za-z])\b", blob)
        if bare and _DEVICE_INSTANCE_PATTERN.fullmatch(bare.group(1)):
            return bare.group(1)

    candidates: list[tuple[float, float, str]] = []
    for text in free_texts:
        if not _device_selector_text_allowed(text):
            continue
        value = str(text.normalized_text or "").strip()
        if _DEVICE_INSTANCE_PATTERN.fullmatch(value):
            candidates.append((-text.insert_y, text.insert_x, value))
    template_device = None
    if candidates:
        candidates.sort()
        template_device = candidates[0][2]

    # The caption replaces the template only when they name different devices. A template that
    # agrees with the caption (same device after dropping the bay prefix and letters) is kept as written.
    caption_device = _rear_wiring_caption_device(page_texts or [])
    if caption_device and (template_device is None
                           or _backplate_device_core(template_device) != _backplate_device_core(caption_device)):
        return caption_device
    if template_device is None:
        standalone_device = _visible_standalone_backplate_device(free_texts, page_texts or [])
        if standalone_device:
            return standalone_device
    return template_device


def _visible_standalone_backplate_device(
    free_texts: list[TextItem],
    page_texts: list[TextItem],
) -> str | None:
    if not any(
        is_dxf_visible_text(text)
        and not is_invisible_text(text)
        and _STANDALONE_REAR_WIRING_CAPTION_PATTERN.fullmatch(str(text.normalized_text or ""))
        for text in page_texts
    ):
        return None

    visible_texts = [
        text for text in free_texts
        if is_dxf_visible_text(text) and not is_invisible_text(text)
    ]
    bare_devices: dict[str, tuple[str, list[TextItem]]] = {}
    models: dict[str, tuple[str, list[TextItem]]] = {}
    for text in visible_texts:
        value = str(text.normalized_text or "").strip()
        key = value.casefold()
        if _BARE_BACKPLATE_DEVICE_PATTERN.fullmatch(value):
            existing = bare_devices.get(key)
            if existing is None:
                bare_devices[key] = (value, [text])
            else:
                existing[1].append(text)
        elif _BACKPLATE_MODEL_PATTERN.fullmatch(value):
            existing = models.get(key)
            if existing is None:
                models[key] = (value, [text])
            else:
                existing[1].append(text)
    if len(bare_devices) != 1 or not models:
        return None

    device, device_texts = next(iter(bare_devices.values()))
    matched_models: set[str] = set()
    for _, model_texts in models.values():
        if any(
            math.hypot(device_text.insert_x - model_text.insert_x,
                       device_text.insert_y - model_text.insert_y)
            <= 4.0 * max(float(device_text.height), float(model_text.height), 0.0)
            for device_text in device_texts
            for model_text in model_texts
        ):
            matched_models.add(str(model_texts[0].normalized_text or "").strip().casefold())
    return device if len(matched_models) == 1 else None


def _backplate_device_core(device: str) -> str:
    return re.sub(r"[A-Z]+$", "", re.sub(r"^\d+-", "", device))


def _looks_like_plugin_bay_title(value: str | None) -> bool:
    if not value:
        return False
    text = str(value).strip()
    if not text or _looks_like_numeric_value(text):
        return False
    # Row labels such as Power+ / Power- / BI_Local+ are not bay titles.
    if any(ch in text for ch in "+-/"):
        return False
    # Single-letter phase labels (A..G) and common pin silkscreen names.
    if len(text) == 1:
        return False
    if re.fullmatch(r"(?i)(?:GND|TXD|RXD|LAN\d*|U[ABC]\d*|DC\d+|Print|Timing|TD\d*)", text):
        return False
    if _PLUGIN_BAY_TITLE_PATTERN.fullmatch(text):
        return True
    if _PLUGIN_TITLE_PATTERN.search(text) and len(text) <= 16:
        return True
    # "BI1" / "BI2" appear as bay titles next to slot numbers on 测控 backplates.
    if re.fullmatch(r"(?i)BI\d{1,2}", text):
        return True
    return False


def _plugin_title_is_pin_grid_bay(title: str | None) -> bool:
    """True when the bay should use instance+slot+pin keys (Power/开入), not BI headers."""
    if not title:
        return False
    text = str(title).strip()
    if _PLUGIN_BAY_TITLE_PATTERN.fullmatch(text):
        return True
    if _PLUGIN_TITLE_PATTERN.search(text):
        return True
    return False


def _is_plugin_bay_number(raw: str) -> bool:
    """Bay slot ids are 1..16 without leading zeros; pin codes use 01..32."""
    if not _PLUGIN_SLOT_PATTERN.fullmatch(raw):
        return False
    if len(raw) >= 2 and raw.startswith("0"):
        return False
    value = int(raw)
    return 1 <= value <= 16


def _backplate_numbered_model_slot(
    header: TextItem, virtual_texts: list[TextItem], panel=None,
) -> dict[str, Any] | None:
    """A numbered model header declares a bay identity independent of page order.

    Repeated plugin model names are not instance identifiers. Accept only a
    unique same-owner, same-row slot immediately to the left of a model
    header. Layer names are presentation attributes, not identity evidence.
    """
    owner = virtual_owner(header.handle)
    if (not _is_backplate_model_header(header.normalized_text) or not header.source_block_name
            or not owner or not _device_selector_text_allowed(header)):
        return None
    candidates = [text for text in virtual_texts
                  if text.source_block_name == header.source_block_name
                  and virtual_owner(text.handle) == owner
                  and _device_selector_text_allowed(text)
                  and re.fullmatch(r"[1-9]\d?", str(text.normalized_text).strip())
                  and abs(text.insert_y - header.insert_y) <= min(text.height, header.height) * 0.15
                  and 0 < header.insert_x - text.insert_x <= 8 * header.height
                  and (panel is None or text_in_panel(text, panel))]
    if len(candidates) != 1:
        return None
    slot = candidates[0]
    return {"slot": int(slot.normalized_text), "title": header.normalized_text,
            "title_text_id": header.text_id, "slot_text_id": slot.text_id,
            "slot_handle": slot.handle, "owner": owner,
            "authority": "same_row_model_and_slot"}


def _is_backplate_model_header(value: str | None) -> bool:
    prefix = _normalize_backplate_header_prefix(value)
    return bool(prefix and re.fullmatch(r"[A-Za-z]{2,}-?\d{3,}[A-Za-z]?", prefix))


def _collect_backplate_plugin_slots(virtual_texts: list[TextItem], rectangles=None) -> list[dict[str, Any]]:
    """Locate plugin bay labels (Power/BI1/开入插件) and bay numbers above pin columns."""
    titles = [
        text
        for text in virtual_texts
        if text.normalized_text and _looks_like_plugin_bay_title(text.normalized_text)
        and _device_selector_text_allowed(text)
    ]
    slots: list[dict[str, Any]] = []
    seen_slot_keys: set[tuple] = set()
    for title in titles:
        owner = virtual_owner(title.handle)
        if not owner:
            continue
        panel = panel_for_header(title, rectangles or {})
        candidates = []
        for text in virtual_texts:
            if (text.source_block_name != title.source_block_name
                    or virtual_owner(text.handle) != owner
                    or not _device_selector_text_allowed(text)):
                continue
            raw = str(text.normalized_text or "").strip()
            if (abs(text.insert_y - title.insert_y) > min(text.height, title.height) * 0.15
                    or not 0 < title.insert_x - text.insert_x <= _BACKPLATE_PLUGIN_X_TOL
                    or (panel is not None and not text_in_panel(text, panel))):
                continue
            if _is_plugin_bay_number(raw):
                candidates.append((int(raw), text, "same_row_bay_and_slot"))
            elif panel is not None and re.fullmatch(r"[A-Z]", raw):
                candidates.append((raw, text, "same_row_bay_and_letter_slot"))
        if len(candidates) != 1:
            continue
        slot_number, nearest_num, authority = candidates[0]
        slot_x = (title.insert_x + nearest_num.insert_x) / 2.0
        slot_key = (owner, slot_number, str(title.normalized_text).strip(), round(slot_x, 1), round(title.insert_y, 1))
        if slot_key in seen_slot_keys:
            continue
        seen_slot_keys.add(slot_key)
        slots.append(
            {
                "slot": slot_number,
                "title": str(title.normalized_text).strip(),
                "title_text_id": title.text_id,
                "title_handle": title.handle,
                "slot_text_id": nearest_num.text_id,
                "slot_handle": nearest_num.handle,
                "owner": owner,
                "authority": authority,
                "panel": panel,
                "x": slot_x,
                "y": title.insert_y,
                "source_block_name": title.source_block_name,
            }
        )
    return slots


def _annotate_plugin_bay_bounds(plugin_slots: list[dict[str, Any]]) -> None:
    """Set left/right x bounds per plugin row so Power never reaches into BI bays."""
    # Group by y-row first: top Power/BI row and lower CPU/AC row must not squeeze each other.
    y_groups: dict[tuple, list[dict[str, Any]]] = defaultdict(list)
    for slot in plugin_slots:
        if slot.get("slot") is None:
            slot["x_min"] = float(slot["x"]) - _BACKPLATE_BAY_HALF_WIDTH_DEFAULT
            slot["x_max"] = float(slot["x"]) + _BACKPLATE_BAY_HALF_WIDTH_DEFAULT
            continue
        y_key = (slot.get("owner"), round(float(slot["y"]) / 4.0) * 4.0)
        y_groups[y_key].append(slot)

    for group in y_groups.values():
        ordered = sorted(group, key=lambda item: (float(item["x"]), str(item.get("slot") or "")))
        for index, slot in enumerate(ordered):
            if index == 0:
                left = float(slot["x"]) - _BACKPLATE_BAY_HALF_WIDTH_DEFAULT
            else:
                left = (float(ordered[index - 1]["x"]) + float(slot["x"])) / 2.0
            if index + 1 >= len(ordered):
                right = float(slot["x"]) + _BACKPLATE_BAY_HALF_WIDTH_DEFAULT
            else:
                right = (float(slot["x"]) + float(ordered[index + 1]["x"])) / 2.0
            slot["x_min"] = left
            slot["x_max"] = right

    for slot in plugin_slots:
        if "x_min" not in slot:
            slot["x_min"] = float(slot["x"]) - _BACKPLATE_BAY_HALF_WIDTH_DEFAULT
            slot["x_max"] = float(slot["x"]) + _BACKPLATE_BAY_HALF_WIDTH_DEFAULT


def _point_in_plugin_bay(x: float, y: float, plugin: dict[str, Any]) -> bool:
    """Pin belongs to a bay if it is under the title and inside the bay x corridor."""
    x_min = float(plugin.get("x_min", plugin["x"] - _BACKPLATE_BAY_HALF_WIDTH_DEFAULT))
    x_max = float(plugin.get("x_max", plugin["x"] + _BACKPLATE_BAY_HALF_WIDTH_DEFAULT))
    if not (x_min <= x <= x_max):
        return False
    if y > float(plugin["y"]) + 1.5:
        return False
    if float(plugin["y"]) - y > _BACKPLATE_PLUGIN_PIN_Y_BELOW:
        return False
    return True


def _nearest_plugin_slot(
    x: float,
    y: float,
    plugin_slots: list[dict[str, Any]],
) -> dict[str, Any] | None:
    if not plugin_slots:
        return None
    # Prefer bay-bound membership first — prevents Power stealing BI pins.
    in_bay = [slot for slot in plugin_slots if _point_in_plugin_bay(x, y, slot)]
    if in_bay:
        return sorted(
            in_bay,
            key=lambda slot: (abs(float(slot["x"]) - x), abs(float(slot["y"]) - y), str(slot.get("slot") or "")),
        )[0]

    candidates = [
        slot
        for slot in plugin_slots
        if 0.0 <= (float(slot["y"]) - y) <= _BACKPLATE_PLUGIN_PIN_Y_BELOW
        and abs(float(slot["x"]) - x) <= _BACKPLATE_PLUGIN_X_TOL
    ]
    if not candidates:
        return None
    return sorted(
        candidates,
        key=lambda slot: (abs(float(slot["x"]) - x), abs(float(slot["y"]) - y), str(slot.get("slot") or "")),
    )[0]


def _backplate_column_key(x: float, peer_headers: list[TextItem]) -> str:
    """Stable bay id when the same header text is stamped on multiple plugin bays."""
    xs = sorted(
        {
            round(item.insert_x / _BACKPLATE_COLUMN_X_CLUSTER) * _BACKPLATE_COLUMN_X_CLUSTER
            for item in peer_headers
        }
    )
    if not xs:
        return f"x{int(round(x))}"
    nearest = min(xs, key=lambda value: abs(value - x))
    return f"c{xs.index(nearest)}"


def _compose_backplate_logical_endpoint(
    *,
    device_instance: str | None,
    header_prefix: str | None,
    row_number: int,
    plugin_slot: dict[str, Any] | None,
    column_key: str | None,
) -> str:
    """Compose a scope-stable logical endpoint for composite / multi-bay backplates."""
    pin = f"{row_number:02d}"
    slot = plugin_slot.get("slot") if plugin_slot else None
    if device_instance and slot is not None:
        # Matches field convention seen elsewhere: 1-25n201 = instance + bay + pin.
        return f"{device_instance}{slot}{pin}"
    if device_instance and header_prefix:
        if column_key:
            return f"{device_instance}/{header_prefix}-{row_number}@{column_key}"
        return f"{device_instance}/{header_prefix}-{row_number}"
    if header_prefix:
        if column_key:
            return f"{header_prefix}-{row_number}@{column_key}"
        return f"{header_prefix}-{row_number}"
    if device_instance:
        return f"{device_instance}{pin}"
    return pin


def _build_composite_pin_grid_mappings(
    *,
    sheet: SheetRecord,
    device_instance: str,
    rows: list[TextItem],
    endpoints: list[TextItem],
    virtual_texts: list[TextItem],
    plugin_slots: list[dict[str, Any]],
    seen: set[tuple[str, str, str, str]],
    used_endpoint_ids: set[str] | None = None,
    used_pin_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Map plugin pin codes next to external designators under a device instance."""
    used_endpoint_ids = used_endpoint_ids if used_endpoint_ids is not None else set()
    used_pin_ids = used_pin_ids if used_pin_ids is not None else set()

    # Only pin-grid bays (Power/CPU/开入) use instance+slot+pin keys. BI1/BI2 stay
    # as header-scoped keys via the classic header path.
    pin_grid_slots = [
        slot
        for slot in plugin_slots
        if slot.get("slot") is not None and _plugin_title_is_pin_grid_bay(slot.get("title"))
    ]
    if not pin_grid_slots:
        return []

    # Assign candidate pins to the nearest numbered plugin bay first so Power/BI
    # dual columns do not steal endpoints from the neighboring bay.
    pins_by_plugin: dict[tuple, list[TextItem]] = defaultdict(list)
    plugin_by_id: dict[tuple, dict[str, Any]] = {}
    slot_text_ids = {slot.get("slot_text_id") for slot in plugin_slots}
    for row in rows:
        if row.text_id in used_pin_ids or row.text_id in slot_text_ids:
            continue
        plugin = _nearest_plugin_slot(row.insert_x, row.insert_y,
            [slot for slot in pin_grid_slots if slot.get("owner") == virtual_owner(row.handle)
             and (slot["panel"] is None or text_in_panel(row, slot["panel"]))])
        if plugin is None or plugin.get("slot") is None:
            continue
        if not _point_in_plugin_bay(row.insert_x, row.insert_y, plugin):
            continue
        plugin_id = (plugin.get("owner"), plugin.get("title"), plugin.get("slot"), plugin.get("x"), plugin.get("y"))
        plugin_by_id[plugin_id] = plugin
        pins_by_plugin[plugin_id].append(row)

    mappings: list[dict[str, Any]] = []
    for plugin_id, plugin_rows in pins_by_plugin.items():
        plugin = plugin_by_id[plugin_id]
        pin_counts = Counter(int(row.normalized_text) for row in plugin_rows)
        bay_min = float(plugin.get("x_min", plugin["x"] - _BACKPLATE_BAY_HALF_WIDTH_DEFAULT))
        bay_max = float(plugin.get("x_max", plugin["x"] + _BACKPLATE_BAY_HALF_WIDTH_DEFAULT))
        pin_xs = [row.insert_x for row in plugin_rows]
        # Endpoint corridor: pin span padded, but never across bay midlines.
        min_x = max(bay_min, min(pin_xs) - _BACKPLATE_PIN_ENDPOINT_X_TOL)
        max_x = min(bay_max, max(pin_xs) + _BACKPLATE_PIN_ENDPOINT_X_TOL)
        median_x = (min(pin_xs) + max(pin_xs)) / 2.0
        local_endpoints = [
            endpoint
            for endpoint in endpoints
            if endpoint.text_id not in used_endpoint_ids and min_x <= endpoint.insert_x <= max_x
        ]
        for row in sorted(plugin_rows, key=lambda item: (-item.insert_y, item.insert_x, item.text_id)):
            # Dual-column tables: left pin column prefers left-side designators,
            # right column prefers right-side (matches Power 01..32 layout).
            prefer_left = row.insert_x <= median_x
            endpoint = _nearest_backplate_endpoint_sided(
                row,
                local_endpoints,
                prefer_left=prefer_left,
                x_tol=_BACKPLATE_PIN_ENDPOINT_X_TOL,
            )
            if endpoint is None:
                # Do not fall back to the opposite side — empty Power rows must stay empty
                # rather than steal a BI bay designator.
                continue
            if endpoint.text_id in used_endpoint_ids:
                continue
            row_number = int(row.normalized_text)
            endpoint_value = _normalize_backplate_endpoint(endpoint.normalized_text)
            logical_endpoint = _compose_backplate_logical_endpoint(
                device_instance=device_instance,
                header_prefix=None,
                row_number=row_number,
                plugin_slot=plugin,
                column_key=None,
            )
            dedupe_key = ("pin-grid", row.text_id, endpoint.text_id, logical_endpoint)
            if dedupe_key in seen:
                continue
            if any(key[0] == "pin-grid" and key[1] == row.text_id for key in seen):
                continue
            seen.add(dedupe_key)
            used_endpoint_ids.add(endpoint.text_id)
            used_pin_ids.add(row.text_id)
            local_endpoints = [item for item in local_endpoints if item.text_id != endpoint.text_id]
            mappings.append(
                {
                    "mapping_mode": "backplate_virtual_table",
                    "sheet_id": sheet.sheet_id,
                    "filename": sheet.filename,
                    "sheet_no": sheet.sheet_no,
                    "source_block_name": row.source_block_name,
                    "header_prefix": f"{device_instance}{plugin['slot']}",
                    "raw_header_text": plugin.get("title") or f"plugin-{plugin['slot']}",
                    "header_text_id": plugin.get("title_text_id"),
                    "header_handle": plugin.get("title_handle"),
                    "header_coord": [plugin["x"], plugin["y"]],
                    "row_number": row_number,
                    "raw_row_number": row.normalized_text,
                    "middle_value": row.normalized_text,
                    "middle_text_id": row.text_id,
                    "middle_handle": row.handle,
                    "middle_height": row.height,
                    "middle_coord": [row.insert_x, row.insert_y],
                    "logical_endpoint": logical_endpoint,
                    "left_value": None,
                    "right_value": endpoint_value,
                    "left_text_id": None,
                    "right_text_id": endpoint.text_id,
                    "left_coord": None,
                    "right_coord": [endpoint.insert_x, endpoint.insert_y],
                    "row_number_sequence_valid": pin_counts[row_number] == 1,
                    "pin_number_unique_in_section": pin_counts[row_number] == 1,
                    "semantic_notes": _nearby_backplate_notes(row, virtual_texts),
                    "composite_device_instance": device_instance,
                    "plugin_slot": plugin.get("slot"),
                    "plugin_title": plugin.get("title"),
                    "plugin_slot_text_id": plugin.get("slot_text_id"),
                    "plugin_slot_handle": plugin.get("slot_handle"),
                    "plugin_slot_authority": plugin.get("authority"),
                    "panel_handle": plugin["panel"][0] if plugin["panel"] else None,
                    "column_roles": {
                        "left": "virtual_row_number",
                        "middle": "virtual_row_number",
                        "right": "external_terminal_endpoint",
                    },
                }
            )
    return mappings


def _nearest_backplate_endpoint_sided(
    row: TextItem,
    endpoints: list[TextItem],
    *,
    prefer_left: bool,
    x_tol: float = _BACKPLATE_PIN_ENDPOINT_X_TOL,
) -> TextItem | None:
    """Nearest same-row endpoint on the preferred side of a dual pin column."""
    same_row = []
    for endpoint in endpoints:
        if abs(endpoint.insert_y - row.insert_y) > _BACKPLATE_ROW_Y_TOL:
            continue
        dx = endpoint.insert_x - row.insert_x
        if abs(dx) > x_tol or abs(dx) < 1e-6:
            continue
        if prefer_left and dx > 0:
            continue
        if not prefer_left and dx < 0:
            continue
        same_row.append(endpoint)
    if not same_row:
        return None
    return sorted(
        same_row,
        key=lambda endpoint: (
            abs(endpoint.insert_x - row.insert_x),
            abs(endpoint.insert_y - row.insert_y),
            endpoint.text_id,
        ),
    )[0]


def _nearest_backplate_endpoint(
    row: TextItem,
    endpoints: list[TextItem],
    *,
    x_tol: float = _BACKPLATE_ENDPOINT_X_TOL,
) -> TextItem | None:
    same_row = [
        endpoint
        for endpoint in endpoints
        if abs(endpoint.insert_y - row.insert_y) <= _BACKPLATE_ROW_Y_TOL
        and abs(endpoint.insert_x - row.insert_x) <= x_tol
    ]
    if not same_row:
        return None
    return sorted(
        same_row,
        key=lambda endpoint: (abs(endpoint.insert_x - row.insert_x), abs(endpoint.insert_y - row.insert_y), endpoint.text_id),
    )[0]


def _nearby_backplate_notes(row: TextItem, virtual_texts: list[TextItem]) -> list[str]:
    notes: list[str] = []
    for text in virtual_texts:
        value = text.normalized_text
        if text.text_id == row.text_id or _looks_like_backplate_row_number(value) or _looks_like_backplate_header(value):
            continue
        if abs(text.insert_y - row.insert_y) <= _BACKPLATE_ROW_Y_TOL and abs(text.insert_x - row.insert_x) <= 25.0:
            notes.append(value)
        if len(notes) >= 3:
            break
    return notes


def _primary_cell_text(texts: list[TextItem]) -> TextItem | None:
    if not texts:
        return None
    return sorted(texts, key=lambda item: (item.insert_y, item.insert_x, item.text_id))[0]


def _preferred_cell_text(
    texts: list[TextItem],
    *,
    predicate,
) -> TextItem | None:
    preferred = [
        text
        for text in sorted(texts, key=lambda item: (item.insert_y, item.insert_x, item.text_id))
        if predicate(text.normalized_text)
    ]
    if preferred:
        return preferred[0]
    return _primary_cell_text(texts)


def _numeric_cell_text(texts: list[TextItem]) -> TextItem | None:
    return _preferred_cell_text(texts, predicate=_looks_like_numeric_value)


def _header_prefix_cell_text(texts: list[TextItem]) -> TextItem | None:
    return _preferred_cell_text(texts, predicate=_looks_like_header_prefix)


def _endpoint_cell_text(texts: list[TextItem]) -> TextItem | None:
    preferred = _preferred_cell_text(texts, predicate=_looks_like_table_endpoint)
    if preferred is not None and _looks_like_table_endpoint(preferred.normalized_text):
        return preferred
    return None


def _looks_like_numeric_value(value: str | None) -> bool:
    return bool(value) and str(value).isdigit()


def _looks_like_header_prefix(value: str | None) -> bool:
    if not value or _looks_like_numeric_value(value):
        return False
    text = str(value)
    return bool(_HEADER_PREFIX_PATTERN.fullmatch(text)) and not text[-1].isdigit()


def _looks_like_table_endpoint(value: str | None) -> bool:
    if not value:
        return False
    text = str(value).strip().upper()
    if text in _TERMINAL_HEADER_SEMANTIC_ENDPOINTS:
        return False
    return bool(
        _TERMINAL_ENDPOINT_PATTERN.fullmatch(text)
        or _TERMINAL_DEVICE_PORT_PATTERN.fullmatch(text)
        or text == "GND"
    )


def _looks_like_terminal_header_prefix(
    value: str | None,
    *,
    allow_plain: bool = False,
) -> bool:
    if not _looks_like_header_prefix(value):
        return False
    text = str(value).strip()
    if not re.search(r"(?i)[A-Z]+$", text):
        return False
    if any(char.isdigit() for char in text):
        return True
    # Plain instance names such as YD are authoritative only when the caller
    # has already found an adjacent 说明 header. Semantic labels remain excluded.
    return (
        allow_plain
        and bool(re.fullmatch(r"[A-Za-z]{2,6}", text))
        and text.upper() not in _TERMINAL_HEADER_SEMANTIC_ENDPOINTS
    )


def _terminal_header_identity(
    value: str | None,
    *,
    allow_plain: bool = False,
    allow_continuation: bool = False,
) -> tuple[str, int | None] | None:
    text = re.sub(r"\s+", "", str(value or "").strip())
    if allow_continuation:
        match = re.fullmatch(r"上接(?P<prefix>.+[A-Za-z])(?P<last_row>\d+)", text)
        if match is not None:
            prefix = match.group("prefix")
            if _looks_like_terminal_header_prefix(prefix):
                return prefix, int(match.group("last_row"))
    if _looks_like_terminal_header_prefix(text, allow_plain=allow_plain):
        return text, None
    return None


def _text_in_terminal_header_band(text: TextItem, sheet: SheetRecord) -> bool:
    bbox = sheet.audit_area_bbox
    if not bbox:
        return False
    min_x, _, max_x, max_y = bbox
    return (
        min_x <= text.insert_x <= max_x
        and max_y < text.insert_y <= max_y + _TERMINAL_HEADER_OUTSIDE_AUDIT_MARGIN
    )


def _compose_terminal_header_logical_endpoint(header_prefix: str, row_number: int) -> str:
    """Compose panel terminal logical keys as header + '-' + row (e.g. 1C5D-10)."""
    return f"{header_prefix}-{row_number}"


def _collect_terminal_header_rows(
    header: TextItem,
    row_numbers: list[TextItem],
    terminal_headers: list[TextItem],
    *,
    allow_rows_above: bool = False,
    lines: list[LineEntity] | None = None,
) -> list[TextItem]:
    """Collect consecutive middle-column rows owned by one header strip.

    Multi-strip terminal pages stack several header blocks in the same x column
    (1C4D / 1C5D / 1C6D). Rows belonging to the next header below must not be
    absorbed into the upper group, otherwise 1..13 + 1..13 fails sequence checks.
    """
    next_header_y: float | None = None
    previous_header_y: float | None = None
    for other in terminal_headers:
        if other.text_id == header.text_id:
            continue
        if abs(other.insert_x - header.insert_x) > _TERMINAL_HEADER_ROW_X_TOL:
            continue
        if other.insert_y < header.insert_y:
            if next_header_y is None or other.insert_y > next_header_y:
                next_header_y = other.insert_y
        elif other.insert_y > header.insert_y:
            if previous_header_y is None or other.insert_y < previous_header_y:
                previous_header_y = other.insert_y

    rows_below = [
        row
        for row in row_numbers
        if 0.0 < header.insert_y - row.insert_y <= _TERMINAL_HEADER_ROW_Y_SPAN
        and abs(row.insert_x - header.insert_x) <= _TERMINAL_HEADER_ROW_X_TOL
        and (next_header_y is None or row.insert_y > next_header_y)
    ]
    ordered_below = sorted(rows_below, key=lambda item: (-item.insert_y, item.insert_x, item.text_id))
    partial_start = bool(lines and _terminal_header_row_has_grid_cell(header, lines))
    below_run = _take_leading_consecutive_terminal_rows(
        ordered_below, allow_partial_start=partial_start,
    )
    if below_run and int(below_run[0].normalized_text) != 1:
        if not all(_terminal_header_row_has_grid_cell(row, lines or []) for row in below_run):
            below_run = []
    candidates = [below_run]

    # Some terminal strips place the instance header and 说明 footer below rows
    # 1..N in world coordinates. Only the explicit 说明 anchor authorizes this
    # reverse ownership, so unrelated numeric columns are not promoted.
    if allow_rows_above and not candidates[0]:
        rows_above = [
            row
            for row in row_numbers
            if 0.0 < row.insert_y - header.insert_y <= _TERMINAL_HEADER_ROW_Y_SPAN
            and abs(row.insert_x - header.insert_x) <= _TERMINAL_HEADER_ROW_X_TOL
            and (previous_header_y is None or row.insert_y < previous_header_y)
        ]
        candidates.append(
            _take_leading_consecutive_terminal_rows(
                sorted(rows_above, key=lambda item: (-item.insert_y, item.insert_x, item.text_id))
            )
        )

    return max(candidates, key=len)


def _terminal_header_rows_touch_header_cell(
    header: TextItem,
    rows: list[TextItem],
    lines: list[LineEntity],
) -> bool:
    """A footer can own adjacent rows, not rows across an intervening cell.

    Stacked strips can share outer rails and a consecutive numeric run. Two
    distinct horizontal borders between the last row and the lower header
    prove a separate closed cell (often a blank footer). Text-only callers
    retain the legacy ownership heuristic; production supplies CAD geometry.
    """
    last_row = min(rows, key=lambda row: row.insert_y)
    tolerance = max(1e-4, min(header.height, last_row.height) * 0.02)
    borders: list[float] = []
    for line in lines:
        if abs(line.start_y - line.end_y) > tolerance:
            continue
        y = (line.start_y + line.end_y) / 2.0
        if not header.insert_y + tolerance < y < last_row.insert_y - tolerance:
            continue
        left, right = sorted((line.start_x, line.end_x))
        if right - left < max(header.height, last_row.height) * 4.0:
            continue
        if not (left - tolerance <= min(header.insert_x, last_row.insert_x)
                and right + tolerance >= max(header.insert_x, last_row.insert_x)):
            continue
        if not any(abs(y - existing) <= tolerance for existing in borders):
            borders.append(y)
        if len(borders) > 1:
            return False
    return True


def _collect_terminal_header_rows_above(
    header: TextItem,
    row_numbers: list[TextItem],
    terminal_headers: list[TextItem],
) -> list[TextItem]:
    """Collect a row run between this header and the nearest header above it."""

    upper_headers = [
        other
        for other in terminal_headers
        if other.text_id != header.text_id
        and other.insert_y > header.insert_y
        and abs(other.insert_x - header.insert_x) <= _TERMINAL_HEADER_ROW_X_TOL
    ]
    if not upper_headers:
        return []
    nearest_upper_y = min(other.insert_y for other in upper_headers)
    rows_between = [
        row
        for row in row_numbers
        if 0.0 < row.insert_y - header.insert_y <= _TERMINAL_HEADER_ROW_Y_SPAN
        and row.insert_y < nearest_upper_y
        and abs(row.insert_x - header.insert_x) <= _TERMINAL_HEADER_ROW_X_TOL
    ]
    return _take_leading_consecutive_terminal_rows(
        sorted(rows_between, key=lambda item: (-item.insert_y, item.insert_x, item.text_id))
    )


def _terminal_header_row_has_grid_cell(text: TextItem, lines: list[LineEntity]) -> bool:
    """Prove a local closed cell from existing extracted grid segments."""
    tolerance = max(1e-4, text.height * 0.02)
    horizontal = [
        line for line in lines
        if abs(line.start_y - line.end_y) <= tolerance
        and min(line.start_x, line.end_x) - tolerance <= text.insert_x
        <= max(line.start_x, line.end_x) + tolerance
    ]
    above = [line.start_y for line in horizontal if text.insert_y + tolerance < line.start_y <= text.insert_y + 4 * text.height]
    below = [line.start_y for line in horizontal if text.insert_y - 4 * text.height <= line.start_y < text.insert_y - tolerance]
    if not above or not below:
        return False
    top, bottom = min(above), max(below)
    rails = [line.start_x for line in lines
             if abs(line.start_x - line.end_x) <= tolerance
             and min(line.start_y, line.end_y) <= bottom + tolerance
             and max(line.start_y, line.end_y) >= top - tolerance]
    left = [x for x in rails if text.insert_x - 30 * text.height <= x < text.insert_x - tolerance]
    right = [x for x in rails if text.insert_x + tolerance < x <= text.insert_x + 30 * text.height]
    if not left or not right:
        return False
    x1, x2 = max(left), min(right)
    return all(any(
        abs(line.start_y - y) <= tolerance
        and min(line.start_x, line.end_x) <= x1 + tolerance
        and max(line.start_x, line.end_x) >= x2 - tolerance
        for line in horizontal
    ) for y in (top, bottom))


def _take_leading_consecutive_terminal_rows(
    rows: list[TextItem], *, allow_partial_start: bool = False,
) -> list[TextItem]:
    """Keep only the leading 1..N run so a restarted strip cannot pollute the group."""
    taken: list[TextItem] = []
    start = int(rows[0].normalized_text) if allow_partial_start and rows and str(rows[0].normalized_text).isdigit() else 1
    expected = start
    for row in rows:
        if not str(row.normalized_text).isdigit():
            break
        value = int(row.normalized_text)
        if value != expected:
            break
        taken.append(row)
        expected += 1
    return taken if len(taken) >= 2 and start > 0 else []


def _collect_terminal_header_continuation_rows(
    header: TextItem,
    row_numbers: list[TextItem],
    terminal_headers: list[TextItem],
    *,
    continuation_from_row: int,
    lines: list[LineEntity] | None = None,
) -> list[TextItem]:
    """Collect `上接<prefix><N>` rows beginning exactly at N+1."""

    next_header_y: float | None = None
    for other in terminal_headers:
        if other.text_id == header.text_id:
            continue
        if abs(other.insert_x - header.insert_x) > _TERMINAL_HEADER_ROW_X_TOL:
            continue
        if other.insert_y < header.insert_y and (
            next_header_y is None or other.insert_y > next_header_y
        ):
            next_header_y = other.insert_y

    rows_below = [
        row
        for row in row_numbers
        if 0.0 < header.insert_y - row.insert_y <= _TERMINAL_HEADER_ROW_Y_SPAN
        and abs(row.insert_x - header.insert_x) <= _TERMINAL_HEADER_ROW_X_TOL
        and (next_header_y is None or row.insert_y > next_header_y)
    ]
    ordered = sorted(rows_below, key=lambda item: (-item.insert_y, item.insert_x, item.text_id))
    expected = continuation_from_row + 1
    taken: list[TextItem] = []
    for row in ordered:
        if not str(row.normalized_text).isdigit():
            break
        value = int(row.normalized_text)
        if value != expected:
            break
        taken.append(row)
        expected += 1
    single_grid_row = (
        len(taken) == 1 and bool(lines)
        and _terminal_header_row_has_grid_cell(header, lines)
        and _terminal_header_row_has_grid_cell(taken[0], lines)
    )
    return taken if len(taken) >= 2 or single_grid_row else []


def _terminal_rows_start_at_one(rows: list[TextItem]) -> bool:
    expected = 1
    for row in rows:
        if not row.normalized_text.isdigit():
            return False
        value = int(row.normalized_text)
        if value != expected:
            return False
        expected += 1
    return expected > 2


def _find_terminal_header_shuoming(
    header: TextItem,
    shuoming_labels: list[TextItem],
) -> TextItem | None:
    """Locate the nearby 说明 column header that marks a three-column terminal strip."""
    candidates = [
        label
        for label in shuoming_labels
        if abs(label.insert_y - header.insert_y) <= _TERMINAL_HEADER_SHUOMING_Y_TOL
        and 0.0 < abs(label.insert_x - header.insert_x) <= _TERMINAL_HEADER_SHUOMING_X_TOL
    ]
    if not candidates:
        return None
    return sorted(
        candidates,
        key=lambda item: (abs(item.insert_x - header.insert_x), abs(item.insert_y - header.insert_y), item.text_id),
    )[0]


def _terminal_header_group_has_structure(
    rows: list[TextItem],
    endpoints: list[TextItem],
    *,
    has_shuoming: bool = False,
    has_explicit_continuation: bool = False,
    has_verified_grid: bool = False,
) -> bool:
    endpoint_counts = [len(_same_row_terminal_endpoints(row, endpoints)) for row in rows]
    endpoint_hit_count = sum(endpoint_counts)
    if has_shuoming and has_explicit_continuation and has_verified_grid and len(rows) == 1:
        return endpoint_hit_count >= 1
    # 说明 locks the three-column strip identity; slightly looser endpoint density is ok.
    min_hits = _TERMINAL_HEADER_MIN_ENDPOINT_HITS
    if has_shuoming:
        min_hits = max(1, _TERMINAL_HEADER_MIN_ENDPOINT_HITS - 1)
    if endpoint_hit_count < min_hits:
        return False
    if has_explicit_continuation or (has_shuoming and has_verified_grid):
        return len(rows) >= 2 and endpoint_hit_count >= 1

    rows_with_endpoint = sum(1 for count in endpoint_counts if count > 0)
    if any(count >= _TERMINAL_HEADER_MIN_ENDPOINT_HITS for count in endpoint_counts):
        return True
    min_ratio = _TERMINAL_HEADER_MIN_ENDPOINT_ROW_RATIO
    if has_shuoming:
        min_ratio = min(min_ratio, 0.35)
    return rows_with_endpoint / len(rows) >= min_ratio and rows_with_endpoint >= 2


def _same_row_terminal_endpoints(
    row: TextItem,
    endpoints: list[TextItem],
    *,
    shuoming: TextItem | None = None,
) -> list[TextItem]:
    same_row = [
        endpoint
        for endpoint in endpoints
        if endpoint.text_id != row.text_id
        and abs(endpoint.insert_y - row.insert_y) <= _TERMINAL_HEADER_ENDPOINT_Y_TOL
        and 0.0 < abs(endpoint.insert_x - row.insert_x) <= _TERMINAL_HEADER_ENDPOINT_X_TOL
        and not _endpoint_beyond_shuoming_column(row, endpoint, shuoming)
    ]
    # A terminal-header strip has one external endpoint column on each side.
    # Dense terminal sheets place the next strip's outer endpoint on the same
    # y-coordinate and still inside the broad x tolerance.  Keeping every
    # same-side text lets the nearer table steal that adjacent strip endpoint
    # (for example 1UD-1 incorrectly claiming 1n2123 beyond 1ZKK1-2).
    # Preserve the nearest endpoint independently on the left and right; this
    # retains the authoritative two-sided fan-out while enforcing three-column
    # ownership.
    nearest_by_side: dict[str, TextItem] = {}
    for endpoint in sorted(
        same_row,
        key=lambda item: (abs(item.insert_x - row.insert_x), item.insert_x, item.text_id),
    ):
        side = "left" if endpoint.insert_x < row.insert_x else "right"
        nearest_by_side.setdefault(side, endpoint)
    return sorted(
        nearest_by_side.values(),
        key=lambda item: (abs(item.insert_x - row.insert_x), item.insert_x, item.text_id),
    )


def _endpoint_targets_terminal_header_row(
    endpoint: TextItem,
    row_number: int,
    terminal_headers: list[TextItem],
) -> bool:
    """Keep a sparse column only when it names another known terminal port."""

    endpoint_key = re.sub(r"[^0-9A-Z]", "", str(endpoint.normalized_text or "").upper())
    if not endpoint_key:
        return False
    return any(
        endpoint_key
        == re.sub(r"[^0-9A-Z]", "", f"{header.normalized_text}{row_number}".upper())
        for header in terminal_headers
    )


def _terminal_header_endpoint_owned_by_row(
    endpoint: TextItem,
    row: TextItem,
    header: TextItem,
    terminal_headers: list[TextItem],
    row_numbers: list[TextItem],
    shared_row_endpoint_sides: dict[tuple[str, str], str],
    bracketed_header_pairs: set[tuple[str, str]],
    *,
    lines: list[LineEntity] | None = None,
) -> bool:
    """Own an endpoint without stealing a different-number neighboring row."""

    shared_side = shared_row_endpoint_sides.get((header.text_id, row.text_id))
    if shared_side is not None:
        endpoint_side = "left" if endpoint.insert_x < row.insert_x else "right"
        if endpoint_side != shared_side:
            return False

    current_distance = abs(endpoint.insert_x - header.insert_x)
    closer_peers: list[TextItem] = []
    for peer in terminal_headers:
        if peer.text_id == header.text_id or abs(peer.insert_x - header.insert_x) <= 1.0:
            continue
        # The upper member of a bracket pair must not compete for a separate
        # row run below the lower header; that run belongs to the lower table.
        if row.insert_y < header.insert_y and (peer.text_id, header.text_id) in bracketed_header_pairs:
            continue
        # A stacked table on the opposite side of this row does not own it
        # merely because its row-number column shares the same X position.
        if (peer.insert_y - row.insert_y) * (header.insert_y - row.insert_y) < 0.0:
            continue
        if abs(endpoint.insert_x - peer.insert_x) + 1e-6 >= current_distance:
            continue

        peer_identity = _terminal_header_identity(
            peer.normalized_text,
            allow_continuation=True,
        )
        continuation_from_row = peer_identity[1] if peer_identity is not None else None
        peer_rows = (
            _collect_terminal_header_continuation_rows(
                peer,
                row_numbers,
                terminal_headers,
                continuation_from_row=continuation_from_row,
                lines=lines,
            )
            if continuation_from_row is not None
            else row_numbers
        )
        peer_has_row_here = any(
            abs(candidate.insert_x - peer.insert_x) <= _TERMINAL_HEADER_ROW_X_TOL
            and abs(candidate.insert_y - row.insert_y) <= _TERMINAL_HEADER_ENDPOINT_Y_TOL
            for candidate in peer_rows
        )
        if peer_has_row_here:
            closer_peers.append(peer)

    if not closer_peers:
        return True

    row_number = int(row.normalized_text)
    if _endpoint_targets_terminal_header_row(endpoint, row_number, terminal_headers):
        return True

    if not re.search(r"(?i)n\d+$", str(endpoint.normalized_text or "").strip()):
        return False

    nearest_peer = min(
        closer_peers,
        key=lambda peer: (abs(endpoint.insert_x - peer.insert_x), peer.text_id),
    )
    same_number_peer_rows = [
        candidate
        for candidate in row_numbers
        if candidate.text_id != row.text_id
        and candidate.normalized_text == row.normalized_text
        and abs(candidate.insert_x - nearest_peer.insert_x) <= _TERMINAL_HEADER_ROW_X_TOL
        and abs(candidate.insert_y - row.insert_y) <= _TERMINAL_HEADER_ENDPOINT_Y_TOL
    ]
    if not same_number_peer_rows:
        # A stacked header can share this exact row-number text; only a
        # separate same-row number in the neighboring panel competes for it.
        return abs(row.insert_x - nearest_peer.insert_x) <= _TERMINAL_HEADER_ROW_X_TOL
    nearest_peer_row = min(
        same_number_peer_rows,
        key=lambda candidate: (abs(endpoint.insert_x - candidate.insert_x), candidate.text_id),
    )
    return abs(endpoint.insert_x - row.insert_x) < abs(endpoint.insert_x - nearest_peer_row.insert_x)


def _endpoint_beyond_shuoming_column(
    row: TextItem,
    endpoint: TextItem,
    shuoming: TextItem | None,
) -> bool:
    """Reject texts that sit past the 说明 column (description/notes, not terminal ends)."""
    if shuoming is None:
        return False
    # 说明 is typically on one side of the middle row column; endpoints live between
    # the row number and that label (or on the opposite outer side).
    shuoming_side = 1.0 if shuoming.insert_x >= row.insert_x else -1.0
    endpoint_side = 1.0 if endpoint.insert_x >= row.insert_x else -1.0
    if endpoint_side != shuoming_side:
        return False
    # Same side as 说明: keep only candidates between the middle column and 说明.
    if shuoming_side > 0:
        return endpoint.insert_x >= shuoming.insert_x
    return endpoint.insert_x <= shuoming.insert_x


def _normalize_backplate_header_prefix(value: str | None) -> str | None:
    if not value:
        return None
    prefix = re.split(r"[（(]", str(value).strip(), maxsplit=1)[0].strip()
    return prefix if _BACKPLATE_HEADER_PATTERN.fullmatch(prefix) else None


def _normalize_backplate_endpoint(value: str | None) -> str:
    if not value:
        return ""
    compact = str(value).strip().replace(" ", "")
    return re.sub(r"^[^0-9A-Za-z]+|[^0-9A-Za-z]+$", "", compact)


def _looks_like_backplate_header(value: str | None) -> bool:
    return _normalize_backplate_header_prefix(value) is not None


def _looks_like_backplate_row_number(value: str | None) -> bool:
    if not value or not str(value).isdigit():
        return False
    number = int(str(value))
    return 1 <= number <= 64 and len(str(value)) <= 2


def _looks_like_backplate_endpoint(value: str | None) -> bool:
    if not value:
        return False
    return bool(_BACKPLATE_ENDPOINT_PATTERN.fullmatch(str(value).strip()))


def _backplate_endpoint_group(value: str | None) -> list[str]:
    tokens = [token.strip() for token in re.split(r"[,，]", value or "")]
    if (
        len(tokens) > 1
        and len({token.casefold() for token in tokens}) == len(tokens)
        and all(_looks_like_backplate_endpoint(token) for token in tokens)
    ):
        return tokens
    return []


def _group_by_sheet(items) -> dict[str, list]:
    grouped: dict[str, list] = defaultdict(list)
    for item in items:
        grouped[getattr(item, "sheet_id")].append(item)
    return grouped


def _polyline_in_audit_area(polyline: PolylineRecord, sheet: SheetRecord) -> bool:
    bbox = sheet.audit_area_bbox
    if bbox is None:
        return True
    min_x, min_y, max_x, max_y = bbox
    mid_x = (polyline.bbox_min_x + polyline.bbox_max_x) / 2.0
    mid_y = (polyline.bbox_min_y + polyline.bbox_max_y) / 2.0
    return min_x <= mid_x <= max_x and min_y <= mid_y <= max_y


def _text_in_audit_area(text: TextItem, sheet: SheetRecord) -> bool:
    bbox = sheet.audit_area_bbox
    if bbox is None:
        return True
    min_x, min_y, max_x, max_y = bbox
    return min_x <= text.insert_x <= max_x and min_y <= text.insert_y <= max_y
