from __future__ import annotations

import json
import math
import re
from time import perf_counter
from collections import defaultdict
from dataclasses import asdict, dataclass, field, fields, is_dataclass
from pathlib import Path

from dwg_audit import __version__
from dwg_audit.domain.models import BlockRecord
from dwg_audit.domain.models import ExtractionWarning
from dwg_audit.domain.models import LineEntity
from dwg_audit.domain.models import PolylineRecord
from dwg_audit.domain.models import ProjectScanResult
from dwg_audit.domain.models import SheetRecord
from dwg_audit.domain.models import SourceFileRecord
from dwg_audit.domain.models import TerminalPortBinding
from dwg_audit.domain.models import TextItem
from dwg_audit.audit.symbol_port_proposal import propose_ports_from_block
from dwg_audit.audit.symbol_registry import definition_fingerprint_from_children
from dwg_audit.readers import EzdxfReader
from dwg_audit.readers import ReaderError
from dwg_audit.readers import ReaderOptions
from dwg_audit.utils.ids import IdFactory
from dwg_audit.extract.document_walker import walk_document
from dwg_audit.extract.extraction_census import build_extraction_census
from dwg_audit.extract.primitive_normalizer import PrimitiveSegment
from dwg_audit.extract.primitive_normalizer import normalize_document_primitives
from dwg_audit.extract.terminal_port_bindings import extract_terminal_port_bindings
from dwg_audit.extract.terminal_port_bindings import bind_labelled_terminal_ports
from dwg_audit.extract.terminal_port_bindings import bind_vendor_device_pin_labels
from dwg_audit.extract.text_geometry import cad_text_geometry
from dwg_audit.extract.superworks_semantics import xvalues

_FILENAME_PAGE_PATTERN = re.compile(r"^(?P<page>\d+)\s+(?P<title>.+?)(?:\.dwg)?$", re.IGNORECASE)
_TITLE_BLOCK_PAGE_LABELS = ("页号", "page", "sheet", "图号")
_TITLE_BLOCK_TITLE_LABELS = ("图名", "图纸名称", "title")


@dataclass(slots=True)
class CadExtractionResult:
    texts: list[TextItem]
    lines: list[LineEntity]
    blocks: list[BlockRecord]
    polylines: list[PolylineRecord]
    pages: list[SheetRecord]
    warnings: list[ExtractionWarning]
    primitive_segments: list[PrimitiveSegment] = field(default_factory=list)
    extraction_censuses: list[dict[str, object]] = field(default_factory=list)
    canonical_scenes: list[dict[str, object]] = field(default_factory=list)
    symbol_port_definition_proposals: list[dict[str, object]] = field(
        default_factory=list
    )
    terminal_port_bindings: list[TerminalPortBinding] = field(default_factory=list)
    superworks: object = None
    page_facts: dict = field(default_factory=dict)
    reused_page_count: int = 0
    stage_seconds: dict = field(default_factory=dict)

    def __iter__(self):
        # Preserve the public six-value unpacking contract for legacy callers.
        yield self.texts
        yield self.lines
        yield self.blocks
        yield self.polylines
        yield self.pages
        yield self.warnings


def page_fact_fingerprint(project_root, config):
    """XML, configuration and installed producer code invalidate the current page facts."""
    import hashlib
    from importlib.metadata import version
    digest = hashlib.sha256(json.dumps(config, sort_keys=True, ensure_ascii=False).encode())
    # Frozen desktop distributions do not necessarily include the producer .py files.
    digest.update(b"native-pin-and-frame-refs-v1")
    digest.update(__version__.encode())
    digest.update(version("ezdxf").encode())
    for path in sorted(p for p in Path(project_root).rglob("*") if p.suffix.casefold() in {".xml", ".prj"}):
        digest.update(str(path.relative_to(project_root)).encode())
        digest.update(path.read_bytes())
    for path in sorted(Path(__file__).parents[1].rglob("*.py")):
        digest.update(str(path.relative_to(Path(__file__).parents[1])).encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


def encode_page_facts(value):
    """Explicit typed JSON, including tuple keys; never deserialize executable objects."""
    if is_dataclass(value):
        return {"type": type(value).__name__, "fields": {f.name: encode_page_facts(getattr(value, f.name)) for f in fields(value)}}
    if isinstance(value, dict):
        return {"dict": [[encode_page_facts(k), encode_page_facts(v)] for k, v in value.items()]}
    if isinstance(value, tuple):
        return {"tuple": [encode_page_facts(v) for v in value]}
    if isinstance(value, set):
        return {"set": [encode_page_facts(v) for v in sorted(value)]}
    if isinstance(value, list):
        return [encode_page_facts(v) for v in value]
    return value


def decode_page_facts(value):
    from dwg_audit.domain.models import SwSymbolInstance, SwPort, SwStripRow, SwPartInstance, SwConnectLabel, SwConnectDot
    from dwg_audit.extract.superworks_semantics import SuperworksData
    from dwg_audit.extract.superworks_loggen import PageWireRoutes
    from dwg_audit.domain.models import Pair, PairCandidate, LineGroup, TerminalCandidate
    registry = {c.__name__: c for c in (TextItem, LineEntity, BlockRecord, PolylineRecord, SheetRecord,
        ExtractionWarning, PrimitiveSegment, TerminalPortBinding, SwSymbolInstance, SwPort, SwStripRow,
        SwPartInstance, SwConnectLabel, SwConnectDot, SuperworksData, PageWireRoutes,
        Pair, PairCandidate, LineGroup, TerminalCandidate)}
    def decode(item):
        if isinstance(item, list):
            return [decode(v) for v in item]
        if not isinstance(item, dict):
            return item
        if "type" in item:
            return registry[item["type"]](**{k: decode(v) for k, v in item["fields"].items()})
        if "dict" in item:
            return {decode(k): decode(v) for k, v in item["dict"]}
        if "tuple" in item:
            return tuple(decode(v) for v in item["tuple"])
        if "set" in item:
            return set(decode(v) for v in item["set"])
        raise ValueError("Invalid typed page facts")
    return decode(value)


def reusable_page_facts(source, sheet, payload, fingerprint, counters, *, include_canonical_scenes=None):
    matched = bool(payload and payload.get("schema_version") == 1 and payload.get("fingerprint") == fingerprint
        and payload.get("source_sha256") == source.sha256 and payload.get("source_path") == str(Path(source.path).resolve())
        and payload.get("file_id") == source.file_id and payload.get("sheet_id") == sheet.sheet_id
        and payload.get("sheet_seed") == json.loads(json.dumps(asdict(sheet)))
        and (include_canonical_scenes is None or payload.get("canonical_scenes_included") == include_canonical_scenes)
        and payload.get("start_counters") == counters and payload.get("dependency_scope") == "page")
    if not matched:
        return False
    try:
        facts = decode_page_facts(payload["facts"])
        return (isinstance(facts, dict) and isinstance(facts.get("sheet"), SheetRecord)
            and facts["sheet"].file_id == source.file_id and facts["sheet"].sheet_id == sheet.sheet_id
            and len(facts["collections"]) == 10 and all(isinstance(rows, list) for rows in facts["collections"])
            and len(payload["end_counters"]) == 5
            and all(isinstance(n, int) and n >= before for n, before in zip(payload["end_counters"], counters, strict=True))
            and type(facts.get("superworks")).__name__ == "SuperworksData")
    except (KeyError, ValueError, TypeError, AttributeError):
        return False


def _normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _approx_text_bbox(text: str, x: float, y: float, height: float) -> tuple[float, float, float, float]:
    width = max(height * 0.7, len(text) * height * 0.62)
    return (x, y - height * 0.35, x + width, y + height * 0.8)


def _line_bbox(start_x: float, start_y: float, end_x: float, end_y: float) -> tuple[float, float, float, float]:
    return (
        min(start_x, end_x),
        min(start_y, end_y),
        max(start_x, end_x),
        max(start_y, end_y),
    )


def _angle_deg(start_x: float, start_y: float, end_x: float, end_y: float) -> float:
    return math.degrees(math.atan2(end_y - start_y, end_x - start_x))


def _bind_symbol_proposal_fingerprints(
    proposals: list[dict[str, object]],
    primitive_segments: list[PrimitiveSegment],
) -> None:
    proposal_names = {
        str(row.get("definition_name") or "").strip()
        for row in proposals
        if str(row.get("definition_name") or "").strip()
    }
    children_by_definition: dict[str, list[dict[str, object]]] = {
        name: [] for name in proposal_names
    }
    for segment in primitive_segments:
        name = str(segment.definition_name or "").strip()
        if name in children_by_definition and segment.primitive_kind != "INSERT":
            children_by_definition[name].append(asdict(segment))
    fingerprints = {
        name: definition_fingerprint_from_children(children)
        for name, children in children_by_definition.items()
    }
    for row in proposals:
        name = str(row.get("definition_name") or "").strip()
        if name in fingerprints:
            row["definition_fingerprint"] = fingerprints[name]


def _extent_bbox(
    texts: list[TextItem],
    lines: list[LineEntity],
    blocks: list[BlockRecord],
) -> tuple[float, float, float, float] | None:
    xs: list[float] = []
    ys: list[float] = []
    for item in texts:
        xs.extend([item.bbox_min_x, item.bbox_max_x])
        ys.extend([item.bbox_min_y, item.bbox_max_y])
    for item in lines:
        xs.extend([item.bbox_min_x, item.bbox_max_x])
        ys.extend([item.bbox_min_y, item.bbox_max_y])
    for item in blocks:
        xs.append(item.insert_x)
        ys.append(item.insert_y)
    if not xs or not ys:
        return None
    return (min(xs), min(ys), max(xs), max(ys))


def _coerce_bbox(value: object) -> tuple[float, float, float, float] | None:
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return None
    try:
        return tuple(float(item) for item in value)
    except (TypeError, ValueError):
        return None


def _point_in_bbox(x: float, y: float, bbox: tuple[float, float, float, float] | None) -> bool:
    if bbox is None:
        return False
    min_x, min_y, max_x, max_y = bbox
    return min_x <= x <= max_x and min_y <= y <= max_y


def _source_rank(source: str | None, config: dict) -> int:
    priority = config.get("layout", {}).get("page_no_source_priority", [])
    if source in priority:
        return priority.index(source)
    return len(priority) + 10


def _filename_title_hint(filename: str) -> str:
    match = _FILENAME_PAGE_PATTERN.match(Path(filename).stem)
    if match:
        return match.group("title")
    return Path(filename).stem


def _texts_in_title_block(
    texts: list[TextItem],
    title_bbox: tuple[float, float, float, float] | None,
) -> list[TextItem]:
    return [text for text in texts if _point_in_bbox(text.insert_x, text.insert_y, title_bbox)]


def _extract_inline_labeled_value(text: str, labels: tuple[str, ...], *, numeric_only: bool) -> str | None:
    for label in labels:
        escaped = re.escape(label)
        pattern = rf"(?i).*{escaped}\s*[:：]?\s*(?P<value>{'[0-9]+' if numeric_only else '.+'})$"
        match = re.match(pattern, text)
        if not match:
            continue
        value = _normalize_text(match.group("value"))
        if value and value.lower() != label.lower():
            return value
    return None


def _nearest_labeled_value(
    texts: list[TextItem],
    labels: tuple[str, ...],
    *,
    numeric_only: bool,
) -> str | None:
    label_texts = [text for text in texts if any(label.lower() in text.normalized_text.lower() for label in labels)]
    for label_text in label_texts:
        inline = _extract_inline_labeled_value(label_text.normalized_text, labels, numeric_only=numeric_only)
        if inline:
            return inline

        neighbors = []
        for candidate in texts:
            if candidate.text_id == label_text.text_id:
                continue
            if numeric_only and not candidate.is_numeric_candidate:
                continue
            if not numeric_only and candidate.is_numeric_candidate:
                continue
            dx = candidate.insert_x - label_text.insert_x
            dy = abs(candidate.insert_y - label_text.insert_y)
            if dx < -2.0 or dy > max(label_text.height * 3.0, 6.0):
                continue
            neighbors.append((dy, dx if dx >= 0 else 9999.0, candidate))
        if neighbors:
            neighbors.sort(key=lambda item: (item[0], item[1], -len(item[2].normalized_text)))
            return neighbors[0][2].normalized_text
    return None


def _fallback_title_block_page(texts: list[TextItem], title_bbox: tuple[float, float, float, float] | None) -> str | None:
    if title_bbox is None:
        return None
    min_x, min_y, max_x, max_y = title_bbox
    width = max(max_x - min_x, 1.0)
    height = max(max_y - min_y, 1.0)
    candidates = [
        text
        for text in texts
        if text.is_numeric_candidate and 1 <= len(text.normalized_text) <= 4
    ]
    if not candidates:
        return None

    def score(item: TextItem) -> tuple[float, float, float]:
        rightness = (item.insert_x - min_x) / width
        lowness = 1.0 - ((item.insert_y - min_y) / height)
        return (rightness + lowness, item.height, -len(item.normalized_text))

    return max(candidates, key=score).normalized_text


def _fallback_title_block_title(texts: list[TextItem]) -> str | None:
    keywords = ("回路", "保护", "信号", "接线", "端子", "图")
    candidates = [
        text
        for text in texts
        if not text.is_numeric_candidate and len(text.normalized_text) >= 2 and not any(label.lower() == text.normalized_text.lower() for label in _TITLE_BLOCK_TITLE_LABELS)
    ]
    if not candidates:
        return None

    def score(item: TextItem) -> tuple[int, int, float]:
        keyword_bonus = 1 if any(keyword in item.normalized_text for keyword in keywords) else 0
        return (keyword_bonus, len(item.normalized_text), item.height)

    return max(candidates, key=score).normalized_text


def _extract_title_block_metadata(
    sheet_texts: list[TextItem],
    sheet: SheetRecord,
    config: dict,
) -> None:
    title_texts = _texts_in_title_block(sheet_texts, sheet.title_block_bbox)
    if not title_texts:
        return

    page_candidate = _nearest_labeled_value(title_texts, _TITLE_BLOCK_PAGE_LABELS, numeric_only=True)
    if page_candidate is None:
        page_candidate = _fallback_title_block_page(title_texts, sheet.title_block_bbox)

    title_candidate = _nearest_labeled_value(title_texts, _TITLE_BLOCK_TITLE_LABELS, numeric_only=False)
    if title_candidate is None:
        title_candidate = _fallback_title_block_title(title_texts)

    if page_candidate:
        current_page = sheet.sheet_no
        title_rank = _source_rank("title_block", config)
        current_rank = _source_rank(sheet.page_no_source, config)
        should_override = not current_page or title_rank < current_rank
        if should_override:
            sheet.sheet_no = page_candidate
            sheet.page_no_source = "title_block"
            if "title_block" not in sheet.source_refs:
                sheet.source_refs.append("title_block")
            if current_page and current_page != page_candidate:
                sheet.warnings.append(
                    f"Title block page number {page_candidate} overrides {current_page} based on source priority."
                )
        elif current_page != page_candidate:
            sheet.warnings.append(
                f"Title block page number {page_candidate} differs from {current_page}; kept existing source {sheet.page_no_source}."
            )

    if title_candidate:
        filename_title = _filename_title_hint(sheet.filename)
        current_title = sheet.sheet_title.strip()
        if current_title in {"", filename_title, Path(sheet.filename).stem} or sheet.page_no_source == "title_block":
            sheet.sheet_title = title_candidate
            if "title_block" not in sheet.source_refs:
                sheet.source_refs.append("title_block")


def _layout_boxes(
    extent: tuple[float, float, float, float],
    config: dict,
) -> tuple[tuple[float, float, float, float], tuple[float, float, float, float]]:
    min_x, min_y, max_x, max_y = extent
    width = max_x - min_x
    height = max_y - min_y

    title_cfg = config.get("layout", {}).get("title_block", {})
    audit_cfg = config.get("layout", {}).get("audit_area", {})

    title_manual = _coerce_bbox(title_cfg.get("manual_bbox"))
    if title_cfg.get("mode", "auto") == "manual" and title_manual is not None:
        title_bbox = title_manual
    else:
        title_width = width * float(title_cfg.get("width_ratio", 0.28))
        title_height = height * float(title_cfg.get("height_ratio", 0.22))
        title_bbox = (max_x - title_width, min_y, max_x, min_y + title_height)

    audit_manual = _coerce_bbox(audit_cfg.get("manual_bbox"))
    if audit_cfg.get("mode", "auto") == "manual" and audit_manual is not None:
        audit_bbox = audit_manual
    else:
        bottom_trim = height * float(audit_cfg.get("bottom_trim_ratio", 0.16))
        side_trim = width * float(audit_cfg.get("side_trim_ratio", 0.02))
        audit_bbox = (min_x + side_trim, min_y + bottom_trim, max_x - side_trim, max_y - side_trim)
    return title_bbox, audit_bbox


def _append_text(
    sheet_texts: list[TextItem],
    text_ids: IdFactory,
    numeric_pattern: re.Pattern[str],
    sheet: SheetRecord,
    handle: str,
    entity_type: str,
    layer: str,
    raw_text: str,
    insert_x: float,
    insert_y: float,
    height: float,
    rotation: float,
    source_block_name: str | None = None,
    color_index: int | None = None,
    true_color: int | None = None,
    text_geometry: dict | None = None,
    dxf_visible: bool | None = None,
) -> None:
    text = _normalize_text(raw_text)
    if not text:
        return
    bbox = _approx_text_bbox(text, insert_x, insert_y, max(height, 1.0))
    sheet_texts.append(
        TextItem(
            text_id=text_ids.next(),
            sheet_id=sheet.sheet_id,
            file_id=sheet.file_id,
            handle=handle,
            entity_type=entity_type,
            text=text,
            normalized_text=text,
            is_numeric_candidate=bool(numeric_pattern.match(text)),
            layer=layer,
            rotation_deg=float(text_geometry.get("rotation_deg", rotation)) if text_geometry else rotation,
            height=max(height, 1.0),
            insert_x=insert_x,
            insert_y=insert_y,
            bbox_min_x=bbox[0],
            bbox_min_y=bbox[1],
            bbox_max_x=bbox[2],
            bbox_max_y=bbox[3],
            source_block_name=source_block_name,
            color_index=color_index,
            true_color=true_color,
            text_geometry_json=json.dumps(text_geometry or {}, ensure_ascii=False),
            raw_height=float(height),
            dxf_visible=dxf_visible,
        )
    )


def _append_line(
    sheet_lines: list[LineEntity],
    line_ids: IdFactory,
    sheet: SheetRecord,
    handle: str,
    source_entity_type: str,
    layer: str,
    start_x: float,
    start_y: float,
    end_x: float,
    end_y: float,
    source_block_name: str | None = None,
    dxf_visible: bool | None = None,
    native_wire_style: str | None = None,
) -> None:
    bbox = _line_bbox(start_x, start_y, end_x, end_y)
    sheet_lines.append(
        LineEntity(
            line_id=line_ids.next(),
            sheet_id=sheet.sheet_id,
            file_id=sheet.file_id,
            handle=handle,
            source_entity_type=source_entity_type,
            layer=layer,
            start_x=float(start_x),
            start_y=float(start_y),
            end_x=float(end_x),
            end_y=float(end_y),
            length=math.dist((start_x, start_y), (end_x, end_y)),
            angle_deg=_angle_deg(start_x, start_y, end_x, end_y),
            bbox_min_x=bbox[0],
            bbox_min_y=bbox[1],
            bbox_max_x=bbox[2],
            bbox_max_y=bbox[3],
            source_block_name=source_block_name,
            dxf_visible=dxf_visible,
            native_wire_style=native_wire_style,
        )
    )


def _optional_dxf_int(entity, attribute: str) -> int | None:
    try:
        value = getattr(entity.dxf, attribute, None)
    except Exception:
        return None
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _layer_visibility_by_name(doc) -> dict[str, bool | None]:
    visibility: dict[str, bool | None] = {}
    try:
        layers = doc.layers
    except Exception:
        return visibility
    for layer in layers:
        name = str(getattr(layer.dxf, "name", "") or "").casefold()
        flags = _optional_dxf_int(layer, "flags")
        color = _optional_dxf_int(layer, "color")
        if not name or flags is None or color is None:
            continue
        visibility[name] = not (bool(flags & 1) or color < 0)
    return visibility


def _combine_visibility(*values: bool | None) -> bool | None:
    if any(value is False for value in values):
        return False
    if all(value is True for value in values):
        return True
    return None


def _entity_visibility(
    entity,
    *,
    dxftype: str,
    layer: str,
    layer_visibility_by_name: dict[str, bool | None] | None,
    inherited_visibility: bool | None,
) -> bool | None:
    # DXF group 60 defaults to 0 (visible); attribute flags use bit 0 for
    # invisible ATTRIB/ATTDEF text.
    visible = _optional_dxf_int(entity, "invisible") != 1
    if dxftype in {"ATTRIB", "ATTDEF"}:
        attribute_flags = _optional_dxf_int(entity, "flags")
        if attribute_flags is not None and attribute_flags & 1:
            visible = False
    if layer_visibility_by_name is None:
        layer_visible: bool | None = True
    else:
        layer_visible = layer_visibility_by_name.get(layer.casefold())
    return _combine_visibility(visible, layer_visible, inherited_visibility)


def _extract_graphic_entity(
    entity,
    *,
    sheet: SheetRecord,
    numeric_pattern: re.Pattern[str],
    text_ids: IdFactory,
    line_ids: IdFactory,
    block_ids: IdFactory,
    polyline_ids: IdFactory,
    sheet_texts: list[TextItem],
    sheet_lines: list[LineEntity],
    sheet_blocks: list[BlockRecord],
    sheet_polylines: list[PolylineRecord],
    synthetic_handle: str | None = None,
    capture_block_record: bool = False,
    expand_virtual_insert: bool = False,
    source_block_name: str | None = None,
    layer_visibility_by_name: dict[str, bool | None] | None = None,
    inherited_visibility: bool | None = True,
) -> None:
    dxftype = entity.dxftype()
    handle = synthetic_handle or str(getattr(entity.dxf, "handle", "") or f"virtual:{dxftype}")
    layer = str(getattr(entity.dxf, "layer", "0") or "0")
    color_index = _optional_dxf_int(entity, "color")
    true_color = _optional_dxf_int(entity, "true_color")
    entity_visibility = _entity_visibility(
        entity,
        dxftype=dxftype,
        layer=layer,
        layer_visibility_by_name=layer_visibility_by_name,
        inherited_visibility=inherited_visibility,
    )

    if dxftype == "TEXT":
        insert = entity.dxf.insert
        _append_text(
            sheet_texts,
            text_ids,
            numeric_pattern,
            sheet,
            handle,
            dxftype,
            layer,
            entity.dxf.text,
            float(insert.x),
            float(insert.y),
            float(entity.dxf.height),
            float(entity.dxf.rotation),
            source_block_name,
            color_index,
            true_color,
            cad_text_geometry(entity),
            entity_visibility,
        )
        return

    if dxftype == "MTEXT":
        insert = entity.dxf.insert
        _append_text(
            sheet_texts,
            text_ids,
            numeric_pattern,
            sheet,
            handle,
            dxftype,
            layer,
            entity.plain_text(),
            float(insert.x),
            float(insert.y),
            float(entity.dxf.char_height or 0.0),
            0.0,
            source_block_name,
            color_index,
            true_color,
            cad_text_geometry(entity),
            entity_visibility,
        )
        return

    if dxftype in {"ATTRIB", "ATTDEF"}:
        insert = entity.dxf.insert
        _append_text(
            sheet_texts,
            text_ids,
            numeric_pattern,
            sheet,
            handle,
            dxftype,
            layer,
            entity.dxf.text,
            float(insert.x),
            float(insert.y),
            float(entity.dxf.height),
            float(entity.dxf.rotation),
            source_block_name,
            color_index,
            true_color,
            cad_text_geometry(entity),
            entity_visibility,
        )
        return

    if dxftype == "LINE":
        start = entity.dxf.start
        end = entity.dxf.end
        styles = xvalues(entity, "LD_LINE_STYLE", 1000) if source_block_name is None else []
        wire_style = styles[0].strip() if len(styles) == 1 else ""
        _append_line(
            sheet_lines,
            line_ids,
            sheet,
            handle,
            dxftype,
            layer,
            float(start.x),
            float(start.y),
            float(end.x),
            float(end.y),
            source_block_name,
            dxf_visible=entity_visibility,
            native_wire_style=wire_style or None,
        )
        return

    if dxftype == "LWPOLYLINE":
        points = [(float(x), float(y)) for x, y, *_ in entity.get_points("xy")]
        if not points:
            return
        bbox = _polyline_bbox(points)
        sheet_polylines.append(
            PolylineRecord(
                polyline_id=polyline_ids.next(),
                sheet_id=sheet.sheet_id,
                file_id=sheet.file_id,
                handle=handle,
                source_entity_type=dxftype,
                layer=layer,
                vertex_count=len(points),
                is_closed=bool(entity.closed),
                bbox_min_x=bbox[0],
                bbox_min_y=bbox[1],
                bbox_max_x=bbox[2],
                bbox_max_y=bbox[3],
            )
        )
        if entity.closed and len(points) > 1:
            points.append(points[0])
        for index, (start, end) in enumerate(zip(points, points[1:], strict=False)):
            _append_line(
                sheet_lines,
                line_ids,
                sheet,
                f"{handle}:{index}",
                dxftype,
                layer,
                start[0],
                start[1],
                end[0],
                end[1],
                source_block_name,
            )
        return

    if dxftype == "POLYLINE":
        points = [(float(vertex.dxf.location.x), float(vertex.dxf.location.y)) for vertex in entity.vertices]
        if not points:
            return
        bbox = _polyline_bbox(points)
        is_closed = bool(entity.is_closed)
        sheet_polylines.append(
            PolylineRecord(
                polyline_id=polyline_ids.next(),
                sheet_id=sheet.sheet_id,
                file_id=sheet.file_id,
                handle=handle,
                source_entity_type=dxftype,
                layer=layer,
                vertex_count=len(points),
                is_closed=is_closed,
                bbox_min_x=bbox[0],
                bbox_min_y=bbox[1],
                bbox_max_x=bbox[2],
                bbox_max_y=bbox[3],
            )
        )
        if is_closed and len(points) > 1:
            points.append(points[0])
        for index, (start, end) in enumerate(zip(points, points[1:], strict=False)):
            _append_line(
                sheet_lines,
                line_ids,
                sheet,
                f"{handle}:{index}",
                dxftype,
                layer,
                start[0],
                start[1],
                end[0],
                end[1],
                source_block_name,
        )
        return

    if dxftype == "INSERT":
        insert = entity.dxf.insert
        if capture_block_record:
            attributes = {attrib.dxf.tag: _normalize_text(attrib.dxf.text) for attrib in entity.attribs}
            sheet_blocks.append(
                BlockRecord(
                    block_id=block_ids.next(),
                    sheet_id=sheet.sheet_id,
                    file_id=sheet.file_id,
                    handle=handle,
                    name=str(entity.dxf.name),
                    layer=layer,
                    insert_x=float(insert.x),
                    insert_y=float(insert.y),
                    rotation_deg=float(entity.dxf.rotation),
                    attributes_json=json.dumps(attributes, ensure_ascii=False, sort_keys=True),
                )
            )
            for index, attrib in enumerate(entity.attribs):
                _extract_graphic_entity(
                    attrib,
                    sheet=sheet,
                    numeric_pattern=numeric_pattern,
                    text_ids=text_ids,
                    line_ids=line_ids,
                    block_ids=block_ids,
                    polyline_ids=polyline_ids,
                    sheet_texts=sheet_texts,
                    sheet_lines=sheet_lines,
                    sheet_blocks=sheet_blocks,
                    sheet_polylines=sheet_polylines,
                    synthetic_handle=f"{handle}:ATTRIB:{index}",
                    capture_block_record=False,
                    expand_virtual_insert=expand_virtual_insert,
                    source_block_name=str(entity.dxf.name),
                    layer_visibility_by_name=layer_visibility_by_name,
                    inherited_visibility=entity_visibility,
                )

        if expand_virtual_insert:
            try:
                virtual_entities = list(entity.virtual_entities())
            except Exception:
                virtual_entities = []
            for index, virtual in enumerate(virtual_entities):
                _extract_graphic_entity(
                    virtual,
                    sheet=sheet,
                    numeric_pattern=numeric_pattern,
                    text_ids=text_ids,
                    line_ids=line_ids,
                    block_ids=block_ids,
                    polyline_ids=polyline_ids,
                    sheet_texts=sheet_texts,
                    sheet_lines=sheet_lines,
                    sheet_blocks=sheet_blocks,
                    sheet_polylines=sheet_polylines,
                    synthetic_handle=f"{handle}:VIRTUAL:{index}",
                    capture_block_record=False,
                    expand_virtual_insert=expand_virtual_insert,
                    source_block_name=str(entity.dxf.name),
                    layer_visibility_by_name=layer_visibility_by_name,
                    inherited_visibility=entity_visibility,
                )
        return


def _polyline_bbox(points: list[tuple[float, float]]) -> tuple[float, float, float, float]:
    xs = [point[0] for point in points]
    ys = [point[1] for point in points]
    return (min(xs), min(ys), max(xs), max(ys))


def extract_cad_artifacts(
    scan: ProjectScanResult,
    source_files: list[SourceFileRecord],
    config: dict,
    logger,
    *,
    cached_pages=None,
    capture_page_facts=False,
    fingerprint=None,
    include_canonical_scenes=True,
) -> CadExtractionResult:
    sheet_map = {sheet.file_id: sheet for sheet in scan.pages}
    text_ids = IdFactory("T")
    line_ids = IdFactory("L")
    block_ids = IdFactory("B")
    polyline_ids = IdFactory("PL")
    warning_ids = IdFactory("W")

    all_texts: list[TextItem] = []
    all_lines: list[LineEntity] = []
    all_blocks: list[BlockRecord] = []
    all_polylines: list[PolylineRecord] = []
    extraction_warnings: list[ExtractionWarning] = []
    primitive_segments: list[PrimitiveSegment] = []
    extraction_censuses: list[dict[str, object]] = []
    canonical_scenes: list[dict[str, object]] = []
    symbol_port_definition_proposals: list[dict[str, object]] = []
    terminal_port_bindings: list[TerminalPortBinding] = []
    from dwg_audit.extract.superworks_semantics import SuperworksData, extract_superworks_semantics, bind_text_ids, read_project_dictionary
    from dwg_audit.extract.superworks_loggen import read_page_wire_routes
    superworks = SuperworksData(dictionary=read_project_dictionary(Path(scan.project_root)))
    wire_routes_enabled = bool((config.get("superworks_wire_routes") or {}).get("enabled", True))
    dxf_reader = EzdxfReader()
    reader_options = ReaderOptions()

    numeric_pattern = re.compile(config.get("text", {}).get("numeric_pattern", r"^[0-9]+$"))
    page_facts = {}
    stage_seconds = defaultdict(float)
    reused_page_count = 0
    factories = [text_ids, line_ids, block_ids, polyline_ids, warning_ids]
    collections = [all_texts, all_lines, all_blocks, all_polylines, extraction_warnings, primitive_segments,
        extraction_censuses, canonical_scenes, symbol_port_definition_proposals, terminal_port_bindings]
    for source in source_files:
        sheet = sheet_map[source.file_id]
        counters = [f.counter for f in factories]
        sheet_seed = json.loads(json.dumps(asdict(sheet)))
        key = str(Path(source.path).resolve())
        cached = (cached_pages or {}).get(key)
        if reusable_page_facts(source, sheet, cached, fingerprint, counters, include_canonical_scenes=include_canonical_scenes):
            try:
                facts = decode_page_facts(cached["facts"])
                for dest, rows in zip(collections, facts["collections"], strict=True):
                    dest.extend(rows)
                sheet_map[source.file_id] = facts["sheet"]
                facts["superworks"].extraction_seconds = 0.0
                superworks.extend(facts["superworks"])
                superworks.wire_route_pages.extend(facts["superworks"].wire_route_pages)
                superworks.wire_route_failures.update(facts["superworks"].wire_route_failures)
                for factory, count in zip(factories, cached["end_counters"], strict=True):
                    factory.counter = count
                source.conversion_status = "cached"
                source.conversion_detail = "Reused verified normalized facts from the current snapshot"
                page_facts[key] = cached
                reused_page_count += 1
                continue
            except (ValueError, KeyError, TypeError):
                # Validation happens before conversion is skipped. A mutation
                # after validation fails the new batch without touching the old one.
                raise ValueError("Invalid current snapshot page facts")
        start_lengths = [len(c) for c in collections]
        if source.conversion_status not in {"converted", "cached"} or not source.dxf_path:
            extraction_warnings.append(
                ExtractionWarning(
                    warning_id=warning_ids.next(),
                    file_id=source.file_id,
                    sheet_id=sheet.sheet_id,
                    stage="extract",
                    code="missing_dxf",
                    message=source.conversion_detail or f"Skipping extraction for {source.filename} due to conversion status {source.conversion_status}.",
                )
            )
            continue

        try:
            read_started = perf_counter()
            cad_document = dxf_reader.read(Path(source.dxf_path), reader_options)
            stage_seconds["cad_read"] += perf_counter() - read_started
            doc = cad_document.native_document
            if doc is None:
                raise ReaderError(
                    "native_document_missing",
                    f"DXF reader returned no native document: {source.dxf_path}",
                    backend_name=dxf_reader.backend_name,
                )
        except ReaderError as exc:
            warning_code = "missing_dxf" if exc.code == "source_not_found" else "read_dxf_failed"
            message = f"[{exc.code}] {exc}"
            extraction_warnings.append(
                ExtractionWarning(
                    warning_id=warning_ids.next(),
                    file_id=source.file_id,
                    sheet_id=sheet.sheet_id,
                    stage="extract",
                    code=warning_code,
                    message=message,
                    severity="error",
                )
            )
            sheet.warnings.append(f"Failed to read DXF: {message}")
            continue
        except Exception as exc:  # pragma: no cover - depends on malformed DXF samples
            extraction_warnings.append(
                ExtractionWarning(
                    warning_id=warning_ids.next(),
                    file_id=source.file_id,
                    sheet_id=sheet.sheet_id,
                    stage="extract",
                    code="read_dxf_failed",
                    message=str(exc),
                    severity="error",
                )
            )
            sheet.warnings.append(f"Failed to read DXF: {exc}")
            continue

        stage_started = perf_counter()
        try:
            census_payload = build_extraction_census(
                doc,
                document_path=source.dxf_path,
                xref_search_paths=config.get("extract", {}).get(
                    "xref_search_paths", []
                ),
            ).to_dict()
        except Exception as exc:  # pragma: no cover - defensive artifact boundary
            census_payload = {
                "schema_version": "extraction-census-v2",
                "status": "FAILED",
                "complete": False,
                "errors": [
                    {
                        "severity": "error",
                        "code": "CENSUS_BUILD_FAILED",
                        "message": str(exc),
                    }
                ],
                "warnings": [],
            }
        extraction_censuses.append(
            {
                "file_id": source.file_id,
                "sheet_id": sheet.sheet_id,
                "filename": source.filename,
                "dxf_path": source.dxf_path,
                **census_payload,
            }
        )
        stage_seconds["census"] += perf_counter() - stage_started
        if include_canonical_scenes:
            stage_started = perf_counter()
            try:
                canonical_scene_payload = walk_document(
                    doc,
                    file_id=source.file_id,
                    document_path=source.dxf_path,
                ).to_dict()
            except Exception as exc:  # pragma: no cover - defensive shadow boundary
                canonical_scene_payload = {
                    "schema_version": "canonical-scene-v1",
                    "algorithm_version": "document-walker-v1",
                    "file_id": source.file_id,
                    "shadow_only": True,
                    "complete": False,
                    "layouts": [],
                    "entities": [],
                    "records": [],
                    "layout_views": [],
                    "views": [],
                    "diagnostics": [
                        {
                            "severity": "error",
                            "code": "CANONICAL_SCENE_BUILD_FAILED",
                            "message": str(exc),
                        }
                    ],
                    "unresolved_sources": [],
                    "source_entity_counts": {},
                    "source_space_counts": {},
                }
            canonical_scenes.append(
                {
                    "source_file_id": source.file_id,
                    "sheet_id": sheet.sheet_id,
                    "filename": source.filename,
                    "dxf_path": source.dxf_path,
                    **canonical_scene_payload,
                }
            )
            stage_seconds["canonical_scene"] += perf_counter() - stage_started

        msp = doc.modelspace()
        layer_visibility_by_name = _layer_visibility_by_name(doc)
        sheet.layout_name = "Model"
        sheet.drawing_units = getattr(doc, "units", None) or "unknown"
        stage_started = perf_counter()
        primitive_segments.extend(
            normalize_document_primitives(
                doc,
                sheet_id=sheet.sheet_id,
                file_id=source.file_id,
                reader_backend=cad_document.backend_name,
                reader_version=cad_document.backend_version,
                layout_name=sheet.layout_name,
            )
        )
        terminal_port_bindings.extend(
            extract_terminal_port_bindings(
                doc,
                sheet_id=sheet.sheet_id,
                file_id=source.file_id,
            )
        )
        stage_seconds["shared_geometry_and_ports"] += perf_counter() - stage_started
        if wire_routes_enabled:
            # Wire-route records (LD_SYMB2LOGGEN / LD_PARTCONNECTLINE) are read from this open
            # document; the DXF is not opened a second time. Diagnostic: a failure never stops extraction.
            try:
                superworks.wire_route_pages.append(
                    read_page_wire_routes(doc, file_id=source.file_id, sheet_id=sheet.sheet_id)
                )
            except Exception as exc:
                superworks.wire_route_failures[source.file_id] = type(exc).__name__

        sheet_texts: list[TextItem] = []
        sheet_lines: list[LineEntity] = []
        sheet_blocks: list[BlockRecord] = []
        sheet_polylines: list[PolylineRecord] = []
        expand_virtual_insert = sheet.sheet_category in {
            str(item)
            for item in config.get("extract", {}).get("insert_virtual_entity_categories", [])
        }

        for entity in msp:
            _extract_graphic_entity(
                entity,
                sheet=sheet,
                numeric_pattern=numeric_pattern,
                text_ids=text_ids,
                line_ids=line_ids,
                block_ids=block_ids,
                polyline_ids=polyline_ids,
                sheet_texts=sheet_texts,
                sheet_lines=sheet_lines,
                sheet_blocks=sheet_blocks,
                sheet_polylines=sheet_polylines,
                capture_block_record=True,
                expand_virtual_insert=expand_virtual_insert,
                layer_visibility_by_name=layer_visibility_by_name,
            )

        stage_started = perf_counter()
        label_port_proposals = []
        definition_handles: dict[str, list[str]] = {}
        for item in sheet_blocks:
            definition_handles.setdefault(item.name, []).append(item.handle)
        for definition_name, instance_handles in sorted(definition_handles.items()):
            try:
                block_definition = doc.blocks.get(definition_name)
                proposal = propose_ports_from_block(
                    block_definition,
                    definition_name=definition_name,
                    source_dxf=str(source.dxf_path),
                    max_ports=6,
                )
            except Exception:
                continue
            if not proposal.ports:
                continue
            label_port_proposals.append(proposal)
            proposal_payload = proposal.to_dict()
            proposal_payload["ports"] = [
                port.to_review_port() for port in proposal.ports
            ]
            symbol_port_definition_proposals.append(
                {
                    "file_id": source.file_id,
                    "sheet_id": sheet.sheet_id,
                    "filename": source.filename,
                    "definition_name": definition_name,
                    "instance_handles": sorted(set(instance_handles)),
                    **proposal_payload,
                }
            )

        stage_seconds["v2_proposals"] += perf_counter() - stage_started
        stage_started = perf_counter()
        bind_labelled_terminal_ports(doc, sheet_texts, label_port_proposals)
        bind_vendor_device_pin_labels(doc, sheet_texts)
        stage_seconds["v2_geometry_binding"] += perf_counter() - stage_started
        stage_started = perf_counter()
        sw_sheet = extract_superworks_semantics(doc, sheet_id=sheet.sheet_id, file_id=source.file_id)
        bind_text_ids(sw_sheet, sheet_texts)
        stage_seconds["sw_semantics"] += perf_counter() - stage_started
        sw_sheet.wire_route_pages = [p for p in superworks.wire_route_pages if p.file_id == source.file_id]
        sw_sheet.wire_route_failures = {k: v for k, v in superworks.wire_route_failures.items() if k == source.file_id}
        superworks.extend(sw_sheet)
        extent = _extent_bbox(sheet_texts, sheet_lines, sheet_blocks)
        if extent is not None:
            title_bbox, audit_bbox = _layout_boxes(extent, config)
            sheet.extent_bbox = extent
            sheet.frame_bbox = extent
            sheet.title_block_bbox = title_bbox
            sheet.audit_area_bbox = audit_bbox
            _extract_title_block_metadata(sheet_texts, sheet, config)
        else:
            message = "No extractable geometry found in DXF."
            sheet.warnings.append(message)
            extraction_warnings.append(
                ExtractionWarning(
                    warning_id=warning_ids.next(),
                    file_id=source.file_id,
                    sheet_id=sheet.sheet_id,
                    stage="extract",
                    code="empty_geometry",
                    message=message,
                )
            )

        logger.info(
            "Extracted %s: texts=%s lines=%s blocks=%s polylines=%s",
            source.filename,
            len(sheet_texts),
            len(sheet_lines),
            len(sheet_blocks),
            len(sheet_polylines),
        )
        all_texts.extend(sheet_texts)
        all_lines.extend(sheet_lines)
        all_blocks.extend(sheet_blocks)
        all_polylines.extend(sheet_polylines)
        if capture_page_facts:
            page_facts[key] = {"schema_version": 1, "fingerprint": fingerprint,
                "source_path": key, "source_sha256": source.sha256, "file_id": source.file_id,
                "sheet_seed": sheet_seed,
                "canonical_scenes_included": include_canonical_scenes,
                "sheet_id": sheet.sheet_id, "start_counters": counters, "end_counters": [f.counter for f in factories],
                "dependency_scope": "project" if census_payload.get("xref_count") or config.get("extract", {}).get("xref_search_paths") or config.get("runtime", {}).get("profile", "regression") != "production" else "page",
                "facts": encode_page_facts({"sheet": sheet, "collections": [c[n:] for c, n in zip(collections, start_lengths, strict=True)], "superworks": sw_sheet})}

    _bind_symbol_proposal_fingerprints(
        symbol_port_definition_proposals,
        primitive_segments,
    )
    from dwg_audit.extract.superworks_semantics import corroborate_internal_pin_identities
    corroborate_internal_pin_identities(superworks)
    return CadExtractionResult(
        texts=all_texts,
        lines=all_lines,
        blocks=all_blocks,
        polylines=all_polylines,
        pages=list(sheet_map.values()),
        warnings=extraction_warnings,
        primitive_segments=primitive_segments,
        extraction_censuses=extraction_censuses,
        canonical_scenes=canonical_scenes,
        symbol_port_definition_proposals=symbol_port_definition_proposals,
        terminal_port_bindings=terminal_port_bindings,
        superworks=superworks,
        page_facts=page_facts,
        reused_page_count=reused_page_count,
        stage_seconds=dict(stage_seconds),
    )
