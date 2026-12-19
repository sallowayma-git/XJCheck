"""Independent checks on the original DXF entities, scoped to one drawing."""

from __future__ import annotations

import math

import ezdxf
from shapely.geometry import LineString, Point
from shapely.strtree import STRtree

from dwg_audit.audit.project_symbol_discovery import CONTACT_TOL


TERMPOINT = "LD_SYMB1LIB_TERMPOINT"
TOLERANCE = 0.001


def unknown(reason):
    return dict(port="unknown", touch="unknown", direct="unknown", reasons=[reason])


class Drawing:
    """Check only supported, unambiguous modelspace instances and straight wires."""

    def __init__(self, path):
        document = ezdxf.readfile(path)
        self.entities = {entity.dxf.handle: entity for entity in document.modelspace()}
        self.lines = [e for e in document.modelspace().query("LINE") if not e.dxf.invisible
                      and max(abs(e.dxf.start.z), abs(e.dxf.end.z)) <= TOLERANCE]
        self.tree = STRtree([LineString([e.dxf.start.xy, e.dxf.end.xy]) for e in self.lines])
        self.markers = []
        for insert in document.modelspace().query("INSERT"):
            block = insert.block()
            if block is None or insert.mcount != 1:
                continue
            for entity in block:
                if not (entity.dxftype() == "LWPOLYLINE" and entity.dxf.invisible
                        and len(entity) == 2 and entity.has_xdata(TERMPOINT)):
                    continue
                tags = entity.get_xdata(TERMPOINT)
                if not tags:
                    continue
                a, b = entity.vertices_in_wcs()
                point = insert.matrix44().transform(a.lerp(b))
                if abs(point.z) <= TOLERANCE and not a.isclose(b):
                    self.markers.append(dict(insert_handle=insert.dxf.handle, marker_handle=entity.dxf.handle,
                                             point=[point.x, point.y], number=str(tags[0].value)))

    def verify(self, sample):
        handle = sample["insert_handle"]
        insert = self.entities.get(handle)
        if (not insert or insert.dxftype() != "INSERT" or insert.mcount != 1
                or insert.dxf.name != sample["definition"]
                or sample["instance_path"] != f"{insert.dxf.name}[{handle}]"):
            return unknown("instance_mismatch")
        result = dict(port="unknown", touch="unknown", direct="unknown", reasons=[],
                      tolerance=TOLERANCE, discovery_tolerance=CONTACT_TOL)
        point = sample["coordinates"][0]
        near = [m for m in self.markers if m["insert_handle"] == handle
                and math.dist(m["point"], point) <= CONTACT_TOL]
        result["near_markers"] = near
        if len(near) == 1:
            result["marker_distance"] = distance = math.dist(near[0]["point"], point)
            if distance <= TOLERANCE:
                result["port"] = "yes"
            else:
                result["reasons"].append("marker_tolerance_boundary")
        else:
            result["reasons"].append("ambiguous_marker" if near else "no_native_marker")
        if sample["wire_state"] != "unique":
            result["reasons"].append(sample["wire_state"])
            return result
        line = self.entities.get(sample["wire_handle"])
        if (not line or line.dxftype() != "LINE" or line.dxf.invisible
                or line.dxf.layer != sample["wire_layer"]):
            result["reasons"].append("wire_unverified")
            return result
        ends = line.dxf.start, line.dxf.end
        points = [[p.x, p.y] for p in ends]
        if (any(abs(p.z) > TOLERANCE for p in ends) or math.dist(*points) <= 2 * TOLERANCE
                or not any(all(math.dist(a, b) <= TOLERANCE for a, b in zip(order, sample["wire_coordinates"]))
                           for order in (points, points[::-1]))):
            result["reasons"].append("wire_geometry_mismatch")
            return result
        distances = [math.dist(p, point) for p in points]
        side = distances.index(min(distances))
        result.update(line=points, distance=distances[side])
        gap = distances[side]
        if len(near) == 1:
            result["marker_to_wire_distance"] = math.dist(near[0]["point"], points[side])
            gap = max(gap, result["marker_to_wire_distance"])
        if gap <= TOLERANCE:
            result["touch"] = "yes"
        elif gap <= CONTACT_TOL:
            result["reasons"].append("touch_tolerance_boundary")
        else:
            result["reasons"].append("endpoint_gap")
            if distances[side] > CONTACT_TOL:
                result["touch"] = "no"
        far = points[1 - side]
        other = [m for m in self.markers if m["insert_handle"] != handle
                 and math.dist(m["point"], far) <= CONTACT_TOL]
        result.update(far=far, far_markers=other)
        if len(other) == 1:
            result["far_marker_distance"] = distance = math.dist(other[0]["point"], far)
            if distance > TOLERANCE:
                result["reasons"].append("far_tolerance_boundary")
            elif result["port"] == result["touch"] == "yes":
                result["direct"] = "yes"
        else:
            # A missing XDATA tag says nothing about an unregistered terminal.
            result["reasons"].append("ambiguous_far_marker" if other else "no_native_far_marker")
            result["far_adjacent_lines"] = []
            for index in sorted(self.tree.query(Point(far), predicate="dwithin", distance=TOLERANCE)):
                adjacent = self.lines[index]
                if adjacent is line:
                    continue
                endpoint = min(math.dist(far, [p.x, p.y]) for p in (adjacent.dxf.start, adjacent.dxf.end))
                result["far_adjacent_lines"].append(dict(handle=adjacent.dxf.handle, layer=adjacent.dxf.layer,
                                                         at_endpoint=endpoint <= TOLERANCE))
        return result
