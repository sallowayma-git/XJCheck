"""Physical enclosure of virtual backplate panels."""
from collections import defaultdict

from dwg_audit.audit.terminal_identity import virtual_owner


def panel_rectangles(lines):
    """Index verified four-sided polylines by concrete INSERT owner."""
    segments = defaultdict(list)
    for line in lines:
        if line.source_entity_type not in {"LWPOLYLINE", "POLYLINE"}:
            continue
        handle, _, _ = line.handle.rpartition(":")
        if virtual_owner(handle):
            segments[handle].append(line)

    rectangles = defaultdict(list)
    for handle, edges in segments.items():
        if len(edges) != 4:
            continue
        points = {(round(x, 5), round(y, 5)) for edge in edges
                  for x, y in ((edge.start_x, edge.start_y), (edge.end_x, edge.end_y))}
        xs, ys = {x for x, _ in points}, {y for _, y in points}
        if len(points) != 4 or len(xs) != 2 or len(ys) != 2:
            continue
        sides = {frozenset(((round(edge.start_x, 5), round(edge.start_y, 5)),
                            (round(edge.end_x, 5), round(edge.end_y, 5)))) for edge in edges}
        if len(sides) != 4 or any(len({x for x, _ in side}) == len({y for _, y in side}) for side in sides):
            continue
        rectangles[virtual_owner(handle)].append((handle, min(xs), min(ys), max(xs), max(ys)))
    return rectangles


def panel_for_header(header, rectangles):
    """A title is in the framing rectangle's top row."""
    candidates = []
    for panel in rectangles.get(virtual_owner(header.handle), ()):
        _, left, bottom, right, top = panel
        if (left < header.insert_x < right
                and 0 < top - header.insert_y <= 2.5 * header.height
                and top - bottom >= 4 * header.height
                and right - left >= 4 * header.height):
            candidates.append(panel)
    return candidates[0] if len(candidates) == 1 else None


def text_in_panel(text, panel):
    _, left, bottom, right, top = panel
    return left < text.insert_x < right and bottom < text.insert_y < top
