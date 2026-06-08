"""Convert SFRAME / FRM / SFRM closed contours from an IFC file into a SAF
xlsx workbook (Structural Analysis Format) for import into SCIA Engineer.

Each polygon edge becomes one cold-formed C-section beam. The cross-section
of each beam is auto-detected from the IFC by parsing element names against
the standard light-frame convention ``<PREFIX>-<H>-<B>[-<lip>]--<t>``
(e.g. ``EXT-89-51--1.2``). Voids in the profile (door / window openings)
are converted into sub-frames using the same detected cross-section.

Usage:
    python ifc_to_scia_saf.py <input.ifc> [output.xlsx]

To adapt to another SCIA cold-formed library or naming convention, edit
the CONFIG section at the top of this file.
"""

from __future__ import annotations

import re
import sys
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional

import numpy as np
import ifcopenshell
import ifcopenshell.util.element
import ifcopenshell.util.placement
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font

# =============================================================================
# CONFIG  (edit if your SCIA library / convention differs)
# =============================================================================

# IFC element selection -------------------------------------------------------
WALL_ELEMENT_NAME_PREFIXES = ("SFRAME",)
SLAB_ELEMENT_NAME_PREFIXES = ("FRM", "SFRM")

# Cold-formed C profile -------------------------------------------------------
LIBRARY_NAME = "C-SWEELCO"      # SCIA cold-formed library identifier
DOUBLE_LIBRARY_NAME = "DC-SWEELCO"
SAF_PROFILE_DECIMAL = ","       # "," or "." for the thickness separator
SAF_CROSS_SECTION_TYPE = "Manufactured"         # SAF enum (works for hot- AND cold-rolled library sections)
SAF_FORM_CODE = 5               # SAF form code (0-23). 5 = Channel/C-section.
DEFAULT_LIP_MM = 16             # used when the IFC name omits the lip
MATERIAL_NAME = "S350GD+ZA"     # cold-formed galvanized steel

# Slab default (used when the IFC name only encodes the height, e.g. FRM-150)
SLAB_DEFAULT_B_MM = 51
SLAB_DEFAULT_LIP_MM = 16
SLAB_DEFAULT_T_MM = 1.2

# Wall default (used when the wall name parsing fails)
WALL_DEFAULT_B_MM = 51
WALL_DEFAULT_LIP_MM = 16
WALL_DEFAULT_T_MM = 1.2

# Layer mapping (SCIA calques) -----------------------------------------------
# Beams are routed to these layer names. They MUST already exist in your SCIA
# template, otherwise SCIA will create them. Anything unmatched goes to FALLBACK.
LAYER_EXTERIOR_WALL = "MUR_EXT"
LAYER_INTERIOR_WALL = "MUR_INT"
LAYER_ROOF = "TOITURE"
LAYER_FLOOR = "PLANCHER"
LAYER_FALLBACK = "AUTRES"

# Automatic exterior wall infill ---------------------------------------------
# MUR_EXT contours receive vertical studs at this centre-to-centre spacing.
# A horizontal nogging line is added at mid-height and split between studs.
EXTERIOR_WALL_STUD_SPACING_MM = 600.0
# Openings narrower than this receive one centred cripple stud above/below the
# opening. Wider openings receive cripple studs at the regular panel spacing,
# measured from the opening side jamb.
SMALL_OPENING_JAMB_MAX_WIDTH_MM = 1200.0
# If a generated spacing stud lands too close to a forced opening jamb, keep
# the jamb and suppress the spacing stud. 100 mm = 0.1 m clear keep-out.
NEAR_STUD_DEDUPE_MM = 100.0

# Geometry tolerances ---------------------------------------------------------
# Keep IFC contour coordinates authoritative. This tolerance is intentionally
# tiny: it removes binary floating-point dust only, and must not "correct" or
# snap two distinct constructive points together.
MERGE_TOLERANCE_MM = 5.0   # nodes within 5 mm merge (still << 89 mm section)
MIN_EDGE_LENGTH_MM = 5.0
# Door/window void nodes must not be pulled onto a neighbouring panel node just
# because they are within the global merge tolerance. They are merged only when
# they are effectively the same point.
VOID_NODE_MERGE_TOLERANCE_MM = 0.001
# Same idea for the optional post-build splitter: exact/near-exact only.
SPLIT_PERP_TOL_MM = 0.001
USE_TRUE_IFC_CONTOURS = False
# Export the analysis line/surface at the middle of the panel thickness instead
# of exporting one arbitrary face of the solid. This prevents the same wall from
# appearing twice in plan when the IFC contains both sides or both decomposition
# styles of a 150 mm panel.
USE_PANEL_MID_SURFACE = True
# Cluster radius for "same building corner" detection. Vertices of distinct
# panels within this distance are considered the same building corner and
# snapped to the exact intersection of their planes (wall/wall, wall/roof,
# wall/floor). Should cover the half-thickness offsets between panel faces
# plus a bit of modeling slack. 350 mm catches wall-wall (~63 mm offset),
# wall-roof (~150 mm offset for 150 mm slabs + slope) and wall-floor.
SNAP_CLUSTER_MM = 200.0
# Max distance from a "lonely" corner (panel A) to an edge of another panel
# (panel B) for it to be considered an edge-incident corner that should
# subdivide the edge. With mid-surfaces, 120 mm is enough to connect a
# 200 mm slab mid-plane to a wall top, while avoiding the previous failure
# mode where opening/lintel corners were snapped to a neighbouring wall
# several hundred millimetres away.
EDGE_INCIDENCE_MM = 120.0
EDGE_INCIDENCE_T_MIN = 0.03   # exclude t in [0, 0.03] and [0.97, 1]
# Final coordinate grid in millimetres. This removes 1e-8 style floating
# drift while keeping sub-millimetre geometry from the IFC.
COORD_GRID_MM = 0.0   # 0 = disabled. Quantization conflicts with strict planarity.
# Output quantization grid: every node coordinate written to the SAF is
# rounded to a multiple of this many millimetres. 1e-3 mm = 1 micron is
# representable EXACTLY in IEEE 754 single precision for building-scale
# coordinates (up to ~16 m), so SCIA modules that internally use single
# precision will read the same value bit-exactly. Set to 0 to disable.
COORD_OUTPUT_GRID_MM = 0.001
# Tolerance: a vertex is considered "on" a neighbouring panel's plane if its
# perpendicular distance to that plane is below this. Covers half-thicknesses
# of typical light-frame panels (89 mm walls, 150 mm slabs) plus small slack.
SIMPLE_PROJECT_TOL_MM = 120.0
# Max number of independent constraints used per vertex when projecting onto
# the intersection of nearby planes. 3 is geometrically tight (gives a single
# point); more would over-determine for typical building corners.
SIMPLE_PROJECT_MAX_PLANES = 3
LINE_INTERSECTION_TOL_MM = 3.0
PLANE_INTERSECTION_TOL_MM = 3.0
# Two planes are considered parallel (and skipped from intersection) when
# |n1 . n2| exceeds this. cos(8°) ~ 0.99 -> nearly parallel.
SNAP_PARALLEL_DOT = 0.985

# SAF version reported in the model sheet -------------------------------------
SAF_VERSION = "2.0.0"

# National code written to the model sheet. SCIA needs the French National
# Annex selected so EN-ULS/EN-SLS combinations resolve their NA-specific
# factors. (Previously "EC-EN", which left the project on the default annex.)
SAF_NATIONAL_CODE = "EC-NF-EN (French NA)"


def _resource_dir() -> Path:
    """Directory holding bundled resources, both frozen (PyInstaller) and not."""
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    return Path(__file__).resolve().parent


# Standard load model (groups / cases / combinations) injected into EVERY SAF,
# independent of the IFC geometry. The source of truth is templateSCIA.xlsx,
# read at export time when present so editing that Excel updates the defaults;
# the baked-in fallback below (_DEFAULT_LOAD_*) guarantees the export still
# works if the file is missing from a build.
SAF_TEMPLATE_PATH = _resource_dir() / "templateSCIA.xlsx"

# =============================================================================


# ---------------------------------------------------------------------------
# Profile detection
# ---------------------------------------------------------------------------

# Matches:
#   EXT-89-51--1.2
#   EXT-89-51-16--1.2
#   INT-150-51--1,5
#   FRM-150
#   89-51--1.2
# Groups: 1=H 2=B(opt) 3=lip(opt) 4=t(opt)
_PROFILE_RE = re.compile(
    r"""
    (?:^|[^0-9])                  # not part of a longer number
    (?P<H>\d+)                    # height
    (?:                           # optional: separator B (lip)? t
        \s*[-x]\s*(?P<B>\d+)
        (?:\s*[-x]\s*(?P<lip>\d+))?
        \s*[-x]+\s*(?P<t>\d+(?:[.,]\d+)?)
    )?
    (?:$|[^0-9])
    """,
    re.VERBOSE,
)


@dataclass(frozen=True)
class ProfileSpec:
    H: int
    B: int
    lip: int
    t: float          # millimetres
    source: str       # short string for debugging which channel found it
    family: str = "C"
    designation: str = ""
    flange_t: float = 0.0

    def normalized_family(self) -> str:
        family = (self.family or "C").upper()
        return "CD" if family in {"CD", "DC"} else "C"

    def section_name(self) -> str:
        t_str = ("%g" % self.t).replace(".", "_").replace(",", "_")
        prefix = "CS_CD" if self.normalized_family() == "CD" else "CS_C"
        return f"{prefix}_{self.H}x{self.B}x{self.lip}x{t_str}"

    def profile_designation(self, decimal: str = SAF_PROFILE_DECIMAL) -> str:
        if self.designation:
            return self.designation.replace(",", decimal).replace(".", decimal)
        t_str = ("%g" % self.t).replace(".", decimal).replace(",", decimal)
        base = f"{self.H}x{self.B}x{self.lip}x{t_str}"
        if self.normalized_family() == "CD":
            return f"DC-{base}"
        return base

    def saf_profile(self) -> str:
        designation = self.profile_designation(SAF_PROFILE_DECIMAL)
        if self.normalized_family() == "CD":
            clean = designation
            for prefix in ("DC-", "CD-", "DC_", "CD_"):
                if clean.upper().startswith(prefix):
                    clean = clean[len(prefix):]
                    break
            return f"{DOUBLE_LIBRARY_NAME}{clean}"
        return f"{LIBRARY_NAME}{designation}"


_COMPACT_HT_RE = re.compile(
    r"^([A-Z]+)(\d+)\s*(\d\.\d+)$"
)
"""Compact form ``<letters><H><single_digit>.<decimal>`` used by some IFC
exporters, e.g. ``E891.5`` -> H=89, t=1.5 ; ``E1201.5`` -> H=120, t=1.5."""


def _parse_profile_string(text: str, default_B: int, default_lip: int,
                          default_t: float) -> Optional[ProfileSpec]:
    """Apply the regex; return a ProfileSpec or None. ``default_*`` are used
    when the matched string only provides H (e.g. ``FRM-150``)."""
    if not text:
        return None
    # Try the compact form first (no separator between H and thickness)
    cm = _COMPACT_HT_RE.match(text.strip())
    if cm:
        try:
            H = int(cm.group(2))
            t = float(cm.group(3))
        except (TypeError, ValueError):
            H, t = 0, default_t
        if 40 <= H <= 1000:
            prefix = cm.group(1).upper()
            family = "CD" if "DC" in prefix or "CD" in prefix else "C"
            return ProfileSpec(H=H, B=default_B, lip=default_lip, t=t,
                               source=text, family=family)
    for m in _PROFILE_RE.finditer(text):
        try:
            H = int(m.group("H"))
        except (TypeError, ValueError):
            continue
        if H < 40 or H > 1000:        # plausibility filter
            continue
        B = int(m.group("B")) if m.group("B") else default_B
        lip = int(m.group("lip")) if m.group("lip") else default_lip
        if m.group("t"):
            t = float(m.group("t").replace(",", "."))
        else:
            t = default_t
        prefix = text[max(0, m.start() - 4):m.start()].upper()
        family = "CD" if "DC" in prefix or "CD" in prefix else "C"
        return ProfileSpec(H=H, B=B, lip=lip, t=t, source=text, family=family)
    return None


def _candidate_strings(element) -> Iterable[tuple[str, str]]:
    """Yield (channel_label, text) tuples to try in detection order."""
    if element.Name:
        yield ("self.Name", element.Name)
    # Parent aggregate (e.g. IfcWall for an IfcBuildingElementPart)
    parent = ifcopenshell.util.element.get_aggregate(element)
    if parent is not None and parent.Name:
        yield ("parent.Name", parent.Name)
    # Property sets, walking common reference fields
    psets = ifcopenshell.util.element.get_psets(element) or {}
    for pset_name, props in psets.items():
        for key in ("Reference", "Tag", "Profile", "TypeMark"):
            value = props.get(key)
            if isinstance(value, str) and value:
                yield (f"{pset_name}.{key}", value)
    # IFC material name(s)
    materials = ifcopenshell.util.element.get_materials(element) or []
    for mat in materials:
        if getattr(mat, "Name", None):
            yield ("Material.Name", mat.Name)


def determine_layer(element, category: str) -> str:
    """Return the SCIA layer name (calque) for one element."""
    if category == "wall":
        parent = ifcopenshell.util.element.get_aggregate(element)
        name = (parent.Name if parent is not None and parent.Name else (element.Name or "")).upper().strip()
        if name.startswith("EXT") or name.startswith("E") and any(c.isdigit() for c in name):
            # 'EXT-89-51--1.2' or compact 'E891.5' / 'E1201.5' -> exterior wall
            return LAYER_EXTERIOR_WALL
        if name.startswith("INT") or name.startswith("I") and any(c.isdigit() for c in name):
            return LAYER_INTERIOR_WALL
        # Fallback: any SFRAME panel without naming hint -> exterior wall
        return LAYER_EXTERIOR_WALL
    if category == "slab":
        ptype = getattr(element, "PredefinedType", None)
        if ptype == "ROOF":
            return LAYER_ROOF
        if ptype == "FLOOR":
            return LAYER_FLOOR
        name = (element.Name or "").upper()
        # In IFCs where the predefined type is None, use the structural-
        # prefix heuristic: SFRM = structural floor, FRM = roof frame.
        if name.startswith("SFRM"):
            # Heuristic on the element's Z position is unreliable; default to
            # FLOOR. SCIA users can move misclassified ones to TOITURE manually.
            return LAYER_FLOOR
        if name.startswith("FRM"):
            return LAYER_ROOF
        return LAYER_FALLBACK
    return LAYER_FALLBACK


def detect_profile(element, defaults_b: int, defaults_lip: int,
                   defaults_t: float) -> ProfileSpec:
    """Walk all candidate naming channels; return the first ProfileSpec that
    yields more information than just a height fallback. Falls back to a
    pure-default spec (height from element name) if nothing parses."""
    best: Optional[ProfileSpec] = None
    for channel, text in _candidate_strings(element):
        spec = _parse_profile_string(text, defaults_b, defaults_lip, defaults_t)
        if spec is None:
            continue
        # Prefer a spec that includes an explicit thickness in its source
        explicit_t = ("--" in text or "x" in text.lower()
                      or bool(_COMPACT_HT_RE.match(text.strip())))
        spec = ProfileSpec(spec.H, spec.B, spec.lip, spec.t,
                           source=f"{channel}='{text}'", family=spec.family,
                           designation=spec.designation)
        if explicit_t:
            return spec
        if best is None:
            best = spec
    if best is not None:
        return best
    # Final fallback: pure defaults with H=0 (caller should treat as unknown)
    return ProfileSpec(H=0, B=defaults_b, lip=defaults_lip, t=defaults_t,
                       source="fallback")


# ---------------------------------------------------------------------------
# IFC geometry helpers
# ---------------------------------------------------------------------------

def element_world_matrix(element) -> np.ndarray:
    if element.ObjectPlacement is None:
        return np.identity(4)
    return np.asarray(
        ifcopenshell.util.placement.get_local_placement(element.ObjectPlacement),
        dtype=float,
    )


def axis2placement_matrix(placement) -> np.ndarray:
    if placement is None:
        return np.identity(4)
    return np.asarray(
        ifcopenshell.util.placement.get_axis2placement(placement),
        dtype=float,
    )


_SUPPORTED_PROFILE_TYPES = (
    "IfcArbitraryClosedProfileDef",
    "IfcArbitraryProfileDefWithVoids",
    "IfcRectangleProfileDef",
)


def find_extrusion(item):
    if item is None:
        return None
    if item.is_a("IfcExtrudedAreaSolid"):
        if item.SweptArea.is_a() in _SUPPORTED_PROFILE_TYPES:
            return item
        return None
    if item.is_a("IfcBooleanClippingResult") or item.is_a("IfcBooleanResult"):
        return find_extrusion(item.FirstOperand) or find_extrusion(item.SecondOperand)
    return None


def get_body_extrusion(element):
    if element.Representation is None:
        return None
    for rep in element.Representation.Representations:
        if rep.RepresentationIdentifier != "Body":
            continue
        for item in rep.Items:
            ext = find_extrusion(item)
            if ext is not None:
                return ext
    return None


def polyline_xy(polyline) -> list[tuple[float, float]]:
    return [(float(p.Coordinates[0]), float(p.Coordinates[1])) for p in polyline.Points]


def _approx_equal_2d(a, b, tol=1e-4) -> bool:
    return abs(a[0] - b[0]) <= tol and abs(a[1] - b[1]) <= tol


def curve_to_polygon(curve) -> list[tuple[float, float]]:
    if curve.is_a("IfcPolyline"):
        pts = polyline_xy(curve)
    elif curve.is_a("IfcCompositeCurve"):
        pts: list[tuple[float, float]] = []
        for seg in curve.Segments:
            parent = seg.ParentCurve
            if not parent.is_a("IfcPolyline"):
                raise NotImplementedError(
                    f"Composite segment parent {parent.is_a()} not supported"
                )
            seg_pts = polyline_xy(parent)
            if not seg.SameSense:
                seg_pts = list(reversed(seg_pts))
            if pts and seg_pts and _approx_equal_2d(pts[-1], seg_pts[0]):
                pts.extend(seg_pts[1:])
            else:
                pts.extend(seg_pts)
    else:
        raise NotImplementedError(f"Curve {curve.is_a()} not supported")
    if len(pts) >= 2 and _approx_equal_2d(pts[0], pts[-1]):
        pts = pts[:-1]
    return pts


def polygon_normal(ring: list) -> np.ndarray:
    """Best-fit unit normal of a planar 3D polygon (Newell's method)."""
    n = np.zeros(3, dtype=float)
    m = len(ring)
    if m < 3:
        return np.array([0.0, 0.0, 1.0])
    for i in range(m):
        a = np.asarray(ring[i], dtype=float)
        b = np.asarray(ring[(i + 1) % m], dtype=float)
        n[0] += (a[1] - b[1]) * (a[2] + b[2])
        n[1] += (a[2] - b[2]) * (a[0] + b[0])
        n[2] += (a[0] - b[0]) * (a[1] + b[1])
    norm = float(np.linalg.norm(n))
    if norm < 1e-9:
        return np.array([0.0, 0.0, 1.0])
    return n / norm


def polygon_centroid(ring: list) -> np.ndarray:
    return np.mean(np.asarray(ring, dtype=float), axis=0)


def _resolve_corner(current: np.ndarray, planes: list[tuple[np.ndarray, float]]) -> np.ndarray:
    """Find the point where the given planes meet, closest to ``current``.
    Each plane is given as (unit_normal, offset) with the equation ``n·x = b``.

    - 1 plane  : orthogonal projection of ``current`` on the plane
    - 2 planes : projection of ``current`` on the line of intersection
    - 3+ planes: least-squares intersection (exact if planes truly meet)
    """
    if not planes:
        return current
    if len(planes) == 1:
        n, b = planes[0]
        return current - (float(np.dot(n, current)) - b) * n
    if len(planes) == 2:
        n1, b1 = planes[0]
        n2, b2 = planes[1]
        d = np.cross(n1, n2)
        nd = float(np.linalg.norm(d))
        if nd < 1e-9:
            return current
        d = d / nd
        M = np.array([n1, n2, d], dtype=float)
        rhs = np.array([b1, b2, float(np.dot(d, current))], dtype=float)
        try:
            return np.linalg.solve(M, rhs)
        except np.linalg.LinAlgError:
            return current
    A = np.array([n for (n, _) in planes], dtype=float)
    b = np.array([off for (_, off) in planes], dtype=float)
    try:
        x, *_ = np.linalg.lstsq(A, b, rcond=None)
        return x
    except np.linalg.LinAlgError:
        return current


def _quantize_point(p, grid_mm: float = COORD_GRID_MM) -> np.ndarray:
    p_np = np.asarray(p, dtype=float)
    if grid_mm <= 0:
        return p_np.copy()
    return np.round(p_np / grid_mm) * grid_mm


def verify_void_coplanarity(
    rings_by_element: dict[int, list[list[np.ndarray]]],
    strict_tol_mm: float = 1e-6,
) -> dict:
    """Check that every void ring vertex lies on the OUTER ring's plane of the
    same element. If any vertex is further than ``strict_tol_mm`` from that
    plane, project it onto the plane (we are allowed to move points by a few
    mm — user requirement: voids must 100% coincide with parent plane).

    Returns a report with worst residual before / after, plus the count of
    vertices that had to be force-projected (= drift not absorbed by the
    earlier ``enforce_panel_planarity`` pass)."""
    worst_before = 0.0
    worst_after = 0.0
    worst_loc = None
    forced = 0
    voids = 0
    for elem_idx, rings in rings_by_element.items():
        if not rings or len(rings[0]) < 3:
            continue
        outer_pts = [np.asarray(p, dtype=float) for p in rings[0]]
        n = _clean_plane_normal(polygon_normal(outer_pts))
        d = float(np.mean([float(np.dot(n, p)) for p in outer_pts]))
        for ri, ring in enumerate(rings):
            if ri == 0 or len(ring) < 3:
                continue
            voids += 1
            for i, p in enumerate(ring):
                p_np = np.asarray(p, dtype=float)
                res = abs(float(np.dot(n, p_np)) - d)
                if res > worst_before:
                    worst_before = res
                    worst_loc = (elem_idx, ri, i, res)
                if res > strict_tol_mm:
                    ring[i] = _project_to_plane(p_np, n, d)
                    forced += 1
                    res_after = abs(float(np.dot(n, ring[i])) - d)
                else:
                    res_after = res
                if res_after > worst_after:
                    worst_after = res_after
    return {
        "voids": voids,
        "force_projected": forced,
        "worst_oop_before_mm": worst_before,
        "worst_oop_after_mm": worst_after,
        "worst_location": worst_loc,
    }


def verify_graph_void_coplanarity(
    graph,
    rings_by_element: dict[int, list[list[np.ndarray]]],
    fix_tol_mm: float = 1e-6,
) -> dict:
    """Last-line-of-defense check at the GRAPH level. Even when
    ``enforce_panel_planarity`` succeeded on the ring vertices, the Graph
    merges nodes within ``MERGE_TOLERANCE_MM`` so a void corner can end up
    snapped to a different-element's node that does not sit on the parent
    plane. This routine inspects each (element, void_ring, vertex) -> graph
    node mapping and projects offending node coordinates back onto the
    parent panel plane (mutating ``graph._coords`` in place).

    A graph node is only relocated when ALL the members it carries belong to
    rings of the SAME element (i.e. the node is not shared with another
    panel's geometry). When a node is shared, we keep its current position
    so we don't corrupt the neighbour panel — and log it."""
    node_coords = {name: np.array([x, y, z], dtype=float)
                   for name, x, y, z in graph.nodes()}
    # Build node -> set of element_indexes touching it (via members)
    node_elements: dict[str, set[int]] = {}
    for mb in graph.members():
        for pid in mb.panel_ids:
            guid, _ring = pid.rsplit(":", 1)
            for nn in (mb.n1, mb.n2):
                node_elements.setdefault(nn, set()).add(guid)
    # Lookup graph node by 3D position
    nodes_by_pos = [(name, c) for name, c in node_coords.items()]

    def find_node(p: np.ndarray) -> Optional[str]:
        best = None
        best_d = 1e18
        for name, c in nodes_by_pos:
            d = float(np.linalg.norm(p - c))
            if d < best_d:
                best_d = d
                best = name
        if best is not None and best_d <= MERGE_TOLERANCE_MM:
            return best
        return None

    # We need a mapping from element_idx -> guid; that's outside our scope,
    # so we just snapshot it from the (panel-touching) members.
    elem_idx_to_guid: dict[int, str] = {}

    worst_before = 0.0
    worst_after = 0.0
    forced = 0
    shared_skipped = 0
    voids = 0
    for elem_idx, rings in rings_by_element.items():
        if not rings or len(rings[0]) < 3:
            continue
        outer_pts = [np.asarray(p, dtype=float) for p in rings[0]]
        n_out = _clean_plane_normal(polygon_normal(outer_pts))
        d_out = float(np.mean([float(np.dot(n_out, p)) for p in outer_pts]))
        # Resolve element guid by checking the panel_id of any outer-ring
        # graph node.
        my_guid = None
        for p in outer_pts:
            nn = find_node(p)
            if nn is not None and nn in node_elements:
                # Pick the guid shared by all rings of this element. The
                # outer ring lives at ring_idx 0; the same guid will reappear
                # for every void.
                for cand in node_elements[nn]:
                    my_guid = cand
                    break
                break
        if my_guid is not None:
            elem_idx_to_guid[elem_idx] = my_guid

        for ri, ring in enumerate(rings):
            if ri == 0 or len(ring) < 3:
                continue
            voids += 1
            for vi, p in enumerate(ring):
                nn = find_node(np.asarray(p, dtype=float))
                if nn is None:
                    continue
                q = node_coords[nn]
                res = abs(float(np.dot(n_out, q)) - d_out)
                if res > worst_before:
                    worst_before = res
                if res <= fix_tol_mm:
                    if res > worst_after:
                        worst_after = res
                    continue
                # Node is off-plane. Check shared status.
                touching = node_elements.get(nn, set())
                if my_guid is not None and touching - {my_guid}:
                    shared_skipped += 1
                    if res > worst_after:
                        worst_after = res
                    continue
                # Safe to relocate: project onto parent plane.
                new_q = _project_to_plane(q, n_out, d_out)
                idx0 = int(nn[1:]) - 1   # "N42" -> 41
                graph._coords[idx0] = (float(new_q[0]),
                                       float(new_q[1]),
                                       float(new_q[2]))
                node_coords[nn] = new_q
                nodes_by_pos = [(name, (new_q if name == nn else c))
                                for name, c in nodes_by_pos]
                forced += 1
                res_after = abs(float(np.dot(n_out, new_q)) - d_out)
                if res_after > worst_after:
                    worst_after = res_after
    return {
        "voids": voids,
        "force_projected": forced,
        "shared_node_skipped": shared_skipped,
        "worst_oop_before_mm": worst_before,
        "worst_oop_after_mm": worst_after,
    }


def enforce_panel_planarity(
    rings_by_element: dict[int, list[list[np.ndarray]]],
) -> dict:
    """Final guarantee: each panel's vertices are EXACTLY on a single plane
    (in float arithmetic, n . v - d collapses to within 1 ulp of zero for
    every vertex). This is done AFTER all projection / insertion passes so
    cumulative drift is collapsed.

    Per element (NOT per ring):
      1. Compute the best-fit plane from the OUTER ring (ring index 0). This
         is the panel's reference plane.
      2. Project every vertex of EVERY ring (outer + voids) orthogonally onto
         that single plane. This guarantees window/door void contours are
         strictly coplanar with their parent panel, so the panel reads as a
         flat 2D shape in SCIA / CAD downstream.
    """
    snapped = 0
    panels_seen = 0
    max_residual_before = 0.0
    max_residual_after = 0.0
    for rings in rings_by_element.values():
        if not rings:
            continue
        outer = rings[0]
        if len(outer) < 3:
            continue
        panels_seen += 1
        outer_pts = [np.asarray(p, dtype=float) for p in outer]
        n = _clean_plane_normal(polygon_normal(outer_pts))
        d = float(np.mean([float(np.dot(n, p)) for p in outer_pts]))
        # Project EVERY ring (outer + voids) onto the same outer-derived plane.
        for ring in rings:
            if len(ring) < 3:
                continue
            for i, p in enumerate(ring):
                p_np = np.asarray(p, dtype=float)
                res_before = abs(float(np.dot(n, p_np)) - d)
                if res_before > max_residual_before:
                    max_residual_before = res_before
                new_p = _project_to_plane(p_np, n, d)
                if float(np.linalg.norm(new_p - p_np)) > 1e-15:
                    snapped += 1
                ring[i] = new_p
                res_after = abs(float(np.dot(n, new_p)) - d)
                if res_after > max_residual_after:
                    max_residual_after = res_after
    return {
        "panels_planarized": panels_seen,
        "vertices_snapped_to_plane": snapped,
        "max_residual_before_mm": max_residual_before,
        "max_residual_after_mm": max_residual_after,
    }


def align_voids_to_parent_axes(
    rings_by_element: dict[int, list[list[np.ndarray]]],
    angular_tol_deg: float = 5.0,
) -> dict:
    """Make every rectangular void's edges EXACTLY parallel to the parent
    panel's principal edge directions.

    Why this matters: SCIA's "extend / align bar" tool silently refuses to
    snap two bars unless they are EXACTLY parallel (sub-micro-radian). When
    a void in the IFC is drawn with ~0.01 deg of residual rotation w.r.t.
    its parent's edges, my pipeline keeps it strictly coplanar but its
    edges are still ~0.01 deg off the parent's edges -> SCIA refuses to
    extend a void edge onto the parent's outline.

    Algorithm per panel:
      1. Build (O, e1, e2): parent-plane local frame, e1 along the longest
         outer edge of the parent.
      2. For each 4-corner void ring:
         a. Project corners to 2D (u, v).
         b. If every void edge is within ``angular_tol_deg`` of e1 or e2,
            consider the void axis-aligned in the parent's frame.
         c. Replace the 4 corners with the axis-aligned rectangle
            (u_min, v_min) ... (u_min, v_max), preserving the original
            corner ordering by nearest-corner mapping.
         d. Reproject back to 3D via p = O + u * e1 + v * e2 -> still
            exactly coplanar with the parent's plane, and now exactly
            parallel to e1 / e2.
      3. Voids that are NOT close to axis-aligned (intentional rotated
         skylights, exotic shapes, non-rectangular voids) are left
         untouched.
    """
    snapped = 0
    skipped_non_rect = 0
    skipped_not_aligned = 0
    skipped_degenerate = 0
    cos_tol = float(np.cos(np.deg2rad(angular_tol_deg)))
    max_corner_move_mm = 0.0
    for rings in rings_by_element.values():
        if not rings or len(rings[0]) < 3:
            continue
        outer = [np.asarray(p, dtype=float) for p in rings[0]]
        n = _clean_plane_normal(polygon_normal(outer))
        O = outer[0].copy()
        # Longest outer edge -> e1
        best_e = None
        best_len = 0.0
        m = len(outer)
        for i in range(m):
            e = outer[(i + 1) % m] - outer[i]
            l = float(np.linalg.norm(e))
            if l > best_len:
                best_len = l
                best_e = e
        if best_e is None or best_len < 1e-6:
            continue
        e1 = best_e - (best_e @ n) * n
        nrm = float(np.linalg.norm(e1))
        if nrm < 1e-9:
            continue
        e1 /= nrm
        e2 = np.cross(n, e1)
        nrm = float(np.linalg.norm(e2))
        if nrm < 1e-9:
            continue
        e2 /= nrm
        for ri in range(1, len(rings)):
            ring = rings[ri]
            if len(ring) != 4:
                skipped_non_rect += 1
                continue
            corners = [np.asarray(p, dtype=float) for p in ring]
            uvs: list[tuple[float, float]] = []
            for c in corners:
                u = float((c - O) @ e1)
                v = float((c - O) @ e2)
                uvs.append((u, v))
            # Per-edge angle check
            aligned = True
            for i in range(4):
                du = uvs[(i + 1) % 4][0] - uvs[i][0]
                dv = uvs[(i + 1) % 4][1] - uvs[i][1]
                el = (du * du + dv * dv) ** 0.5
                if el < 1e-6:
                    aligned = False
                    break
                if max(abs(du / el), abs(dv / el)) < cos_tol:
                    aligned = False
                    break
            if not aligned:
                skipped_not_aligned += 1
                continue
            u_min = min(u for u, _ in uvs)
            u_max = max(u for u, _ in uvs)
            v_min = min(v for _, v in uvs)
            v_max = max(v for _, v in uvs)
            if (u_max - u_min) < 1e-3 or (v_max - v_min) < 1e-3:
                skipped_degenerate += 1
                continue
            new_corners = []
            for u, v in uvs:
                nu = u_min if abs(u - u_min) <= abs(u - u_max) else u_max
                nv = v_min if abs(v - v_min) <= abs(v - v_max) else v_max
                new_corners.append(O + nu * e1 + nv * e2)
            keys = set()
            for c in new_corners:
                keys.add((round(float(c[0]), 9), round(float(c[1]), 9),
                          round(float(c[2]), 9)))
            if len(keys) != 4:
                skipped_degenerate += 1
                continue
            for i, nc in enumerate(new_corners):
                move = float(np.linalg.norm(nc - corners[i]))
                if move > max_corner_move_mm:
                    max_corner_move_mm = move
                ring[i] = nc
            snapped += 1
    return {
        "voids_snapped_to_axes": snapped,
        "voids_skipped_non_rect": skipped_non_rect,
        "voids_skipped_not_aligned": skipped_not_aligned,
        "voids_skipped_degenerate": skipped_degenerate,
        "max_corner_displacement_mm": max_corner_move_mm,
    }


def simple_project_to_neighbor_planes(
    rings_by_element: dict[int, list[list[np.ndarray]]],
    tolerance_mm: float = SIMPLE_PROJECT_TOL_MM,
    grid_mm: float = COORD_GRID_MM,
) -> dict:
    """One-pass plane projection.

    For each vertex of every panel:
      1. Always project onto its OWN panel's plane (planarity).
      2. Find every OTHER panel plane that lies within ``tolerance_mm`` of the
         vertex's ORIGINAL position. Keep the closest non-parallel ones, up to
         ``SIMPLE_PROJECT_MAX_PLANES - 1``.
      3. Replace the vertex with the analytical projection onto the
         intersection of (own plane) + (selected neighbour planes):
            - 1 plane  -> orthogonal projection
            - 2 planes -> projection on the line of intersection
            - 3 planes -> exact 3-plane intersection point
      4. Quantize coordinates to a coarse grid so two vertices that should
         coincide produce bit-exact identical numbers.

    Result properties:
      * Each panel stays strictly planar (own plane is always in the constraint
        set).
      * Wall corners on a roof land EXACTLY on the wall x roof line.
      * Slab corners against a wall land EXACTLY on the slab x wall line.
      * A 3-panel building corner ends up at the analytical 3-plane intersection
        (same point for every panel contributing to that corner).
      * No iterative coupling between vertices -> no drift accumulation.
    """
    panels = _build_panels(rings_by_element)

    # Snapshot the original vertex positions BEFORE any move, so neighbour
    # detection is computed against the IFC geometry rather than against
    # already-moved vertices.
    original: list[list[np.ndarray]] = [
        [np.asarray(v, dtype=float).copy() for v in p["verts"]] for p in panels
    ]

    moved = 0
    for pi, panel in enumerate(panels):
        own_plane = (panel["normal"], panel["offset"])
        for vi, _ in enumerate(panel["verts"]):
            v0 = original[pi][vi]
            # Score every other panel by perpendicular distance to its plane.
            scored: list[tuple[float, np.ndarray, float]] = []
            for pj, other in enumerate(panels):
                if pj == pi:
                    continue
                d = abs(float(np.dot(other["normal"], v0)) - other["offset"])
                if d <= tolerance_mm:
                    scored.append((d, other["normal"], other["offset"]))
            scored.sort(key=lambda x: x[0])
            # Build the constraint list, dropping near-parallel duplicates.
            selected: list[tuple[np.ndarray, float]] = [own_plane]
            for d, n, b in scored:
                if len(selected) >= SIMPLE_PROJECT_MAX_PLANES:
                    break
                near_parallel = False
                for (m, _) in selected:
                    if abs(float(np.dot(n, m))) > SNAP_PARALLEL_DOT:
                        near_parallel = True
                        break
                if not near_parallel:
                    selected.append((n, b))
            new_v = _resolve_corner(v0, selected)
            new_v = _quantize_point(new_v, grid_mm)
            # Safety: if the LS / line-projection solver diverged because the
            # plane system was nearly singular, fall back to the original
            # vertex (still strictly planar w.r.t. its own panel since v0
            # comes from the IFC).
            drift = float(np.linalg.norm(new_v - v0))
            if not np.all(np.isfinite(new_v)) or drift > tolerance_mm * 2.0:
                new_v = v0.copy()
                drift = 0.0
            if drift > 1e-9:
                moved += 1
            panel["verts"][vi] = new_v

    removed = _dedupe_consecutive_vertices(rings_by_element)
    return {
        "panels": len(panels),
        "vertices_moved": moved,
        "removed_consecutive_dups": removed,
    }


def _plane_from_ring(ring: list) -> tuple[np.ndarray, float]:
    normal = _clean_plane_normal(polygon_normal(ring))
    p0 = np.asarray(ring[0], dtype=float)
    return normal, float(np.dot(normal, p0))


def _clean_plane_normal(normal: np.ndarray, tolerance: float = 1e-12) -> np.ndarray:
    n = np.asarray(normal, dtype=float).copy()
    n[np.abs(n) <= tolerance] = 0.0
    axis = int(np.argmax(np.abs(n)))
    if abs(abs(float(n[axis])) - 1.0) <= tolerance:
        out = np.zeros(3, dtype=float)
        out[axis] = 1.0 if n[axis] >= 0.0 else -1.0
        return out
    norm = float(np.linalg.norm(n))
    if norm > 1e-15:
        return n / norm
    return np.asarray(normal, dtype=float)


def _parent_plane_from_rings(rings: list[list[np.ndarray]]) -> tuple[np.ndarray, float]:
    """Reference plane for one panel element.

    The outer ring is the parent panel; every door/window/void ring is exported
    on this same plane, even if the IFC opening solid has thickness.
    """
    outer = [np.asarray(p, dtype=float) for p in rings[0]]
    normal = _clean_plane_normal(polygon_normal(outer))
    offset = float(np.mean([float(np.dot(normal, p)) for p in outer]))
    return normal, offset


def split_polygon_by_line(
    ring: list,
    line_p1: np.ndarray,
    line_p2: np.ndarray,
    normal: np.ndarray,
) -> tuple[list[list[float]], list[list[float]]] | None:
    """Split a planar polygon by an infinite line lying in its plane.

    Returns a tuple ``(left_ring, right_ring)`` of two new closed polygons,
    or ``None`` if the line does not properly cut the polygon (less than
    two boundary intersections, line outside the polygon, etc.).

    Both input points and the polygon are expected to be roughly coplanar.
    Points are projected onto the polygon's plane to ensure exact
    coplanarity before computing intersections.
    """
    if len(ring) < 3:
        return None
    n = normal / max(float(np.linalg.norm(normal)), 1e-12)
    p0 = np.asarray(ring[0], dtype=float)
    plane_d = float(np.dot(n, p0))
    pts = [
        (np.asarray(v, dtype=float) -
         (float(np.dot(n, np.asarray(v, dtype=float))) - plane_d) * n)
        for v in ring
    ]
    a = np.asarray(line_p1, dtype=float)
    a = a - (float(np.dot(n, a)) - plane_d) * n
    b = np.asarray(line_p2, dtype=float)
    b = b - (float(np.dot(n, b)) - plane_d) * n
    line_dir = b - a
    line_len = float(np.linalg.norm(line_dir))
    if line_len < 1e-6:
        return None
    line_dir = line_dir / line_len
    # In-plane normal of the cut line (used to classify points left/right)
    cut_normal = np.cross(n, line_dir)
    nl = float(np.linalg.norm(cut_normal))
    if nl < 1e-9:
        return None
    cut_normal = cut_normal / nl

    def side(point: np.ndarray) -> float:
        return float(np.dot(point - a, cut_normal))

    sides = [side(p) for p in pts]
    m = len(pts)
    intersections: list[tuple[int, np.ndarray]] = []  # (edge_index, point)
    for i in range(m):
        j = (i + 1) % m
        s_i = sides[i]
        s_j = sides[j]
        if (s_i > 1e-9 and s_j < -1e-9) or (s_i < -1e-9 and s_j > 1e-9):
            t = s_i / (s_i - s_j)
            inter = pts[i] + t * (pts[j] - pts[i])
            intersections.append((i, inter))
        elif abs(s_i) <= 1e-9 and not any(
            abs(float(np.linalg.norm(x[1] - pts[i]))) < 1e-6
            for x in intersections
        ):
            intersections.append((i - 1 if i > 0 else m - 1, pts[i]))
    if len(intersections) != 2:
        return None
    # Build the two rings by walking the polygon and inserting the two
    # intersection points where they fall.
    (i1, q1), (i2, q2) = intersections
    if i1 > i2:
        (i1, q1), (i2, q2) = (i2, q2), (i1, q1)
    # Ring "left" walks: q1 -> pts[i1+1 .. i2] -> q2 -> back to q1
    # Ring "right" walks: q2 -> pts[i2+1 .. i1] (wrapping) -> q1 -> back to q2
    left_ring: list[list[float]] = [list(q1)]
    for k in range(i1 + 1, i2 + 1):
        left_ring.append(list(pts[k]))
    left_ring.append(list(q2))

    right_ring: list[list[float]] = [list(q2)]
    k = i2 + 1
    while k % m != (i1 + 1) % m:
        right_ring.append(list(pts[k % m]))
        k += 1
        if k - i2 > 2 * m:
            break
    right_ring.append(list(q1))

    def _dedupe(r: list[list[float]]) -> list[list[float]]:
        out: list[list[float]] = []
        for v in r:
            if out and (
                abs(v[0] - out[-1][0]) < 1e-3
                and abs(v[1] - out[-1][1]) < 1e-3
                and abs(v[2] - out[-1][2]) < 1e-3
            ):
                continue
            out.append(v)
        if (len(out) > 1
                and abs(out[0][0] - out[-1][0]) < 1e-3
                and abs(out[0][1] - out[-1][1]) < 1e-3
                and abs(out[0][2] - out[-1][2]) < 1e-3):
            out.pop()
        return out
    left_ring = _dedupe(left_ring)
    right_ring = _dedupe(right_ring)
    if len(left_ring) < 3 or len(right_ring) < 3:
        return None
    return left_ring, right_ring


def _project_to_plane(p, normal: np.ndarray, offset: float) -> np.ndarray:
    p_np = np.asarray(p, dtype=float)
    n = np.asarray(normal, dtype=float)
    projected = p_np - (float(np.dot(n, p_np)) - offset) * n
    axis = int(np.argmax(np.abs(n)))
    if abs(float(n[axis])) > 1e-15:
        fixed = projected.copy()
        other = 0.0
        for i in range(3):
            if i != axis:
                other += float(n[i]) * float(fixed[i])
        fixed[axis] = (float(offset) - other) / float(n[axis])
        return fixed
    return projected


def _segment_closest_points(p1, p2, q1, q2) -> tuple[float, float, np.ndarray, np.ndarray, float]:
    """Return closest parameters/points between two 3D segments."""
    p1 = np.asarray(p1, dtype=float)
    p2 = np.asarray(p2, dtype=float)
    q1 = np.asarray(q1, dtype=float)
    q2 = np.asarray(q2, dtype=float)
    u = p2 - p1
    v = q2 - q1
    w = p1 - q1
    a = float(np.dot(u, u))
    b = float(np.dot(u, v))
    c = float(np.dot(v, v))
    d = float(np.dot(u, w))
    e = float(np.dot(v, w))
    denom = a * c - b * b
    eps = 1e-12
    if a <= eps and c <= eps:
        cp = p1
        cq = q1
        return 0.0, 0.0, cp, cq, float(np.linalg.norm(cp - cq))
    if a <= eps:
        s = 0.0
        t = min(1.0, max(0.0, e / c)) if c > eps else 0.0
    elif c <= eps:
        t = 0.0
        s = min(1.0, max(0.0, -d / a))
    elif abs(denom) > eps:
        s = min(1.0, max(0.0, (b * e - c * d) / denom))
        t = (b * s + e) / c
        if t < 0.0:
            t = 0.0
            s = min(1.0, max(0.0, -d / a))
        elif t > 1.0:
            t = 1.0
            s = min(1.0, max(0.0, (b - d) / a))
    else:
        # Nearly parallel. Project q1 on p, then clamp.
        s = min(1.0, max(0.0, -d / a))
        t = min(1.0, max(0.0, (b * s + e) / c))
    cp = p1 + s * u
    cq = q1 + t * v
    return s, t, cp, cq, float(np.linalg.norm(cp - cq))


def _add_edge_insertion(
    insertions: dict[int, dict[int, list[tuple[float, np.ndarray]]]],
    panel_idx: int,
    edge_idx: int,
    t: float,
    point: np.ndarray,
    margin: float = EDGE_INCIDENCE_T_MIN,
) -> None:
    if t <= margin or t >= 1.0 - margin:
        return
    insertions.setdefault(panel_idx, {}).setdefault(edge_idx, []).append(
        (float(t), np.asarray(point, dtype=float))
    )


def _apply_edge_insertions(
    panels: list[dict],
    insertions: dict[int, dict[int, list[tuple[float, np.ndarray]]]],
) -> int:
    inserted = 0
    for panel_idx, edges in insertions.items():
        ring = panels[panel_idx]["verts"]
        for edge_idx in sorted(edges.keys(), reverse=True):
            points = sorted(edges[edge_idx], key=lambda item: item[0])
            unique: list[tuple[float, np.ndarray]] = []
            for t, point in points:
                if unique and abs(t - unique[-1][0]) <= 1e-6:
                    continue
                unique.append((t, point))
            for offset, (_, point) in enumerate(unique):
                ring.insert(edge_idx + 1 + offset, point)
                inserted += 1
    return inserted


def insert_line_intersections(
    rings_by_element: dict[int, list[list[np.ndarray]]],
    tolerance_mm: float = LINE_INTERSECTION_TOL_MM,
) -> dict:
    """Split panel contours where two already-created border segments meet.

    This is the line-line case: a corner or return wall border can cross a
    border built by another panel. Both panels receive the exact same inserted
    point so the graph can reuse the node/bar instead of relying on near-equal
    coordinates.
    """
    panels = _build_panels(rings_by_element)
    edges: list[dict] = []
    for panel_idx, panel in enumerate(panels):
        ring = panel["verts"]
        for edge_idx in range(len(ring)):
            p1 = np.asarray(ring[edge_idx], dtype=float)
            p2 = np.asarray(ring[(edge_idx + 1) % len(ring)], dtype=float)
            if float(np.linalg.norm(p2 - p1)) < MIN_EDGE_LENGTH_MM:
                continue
            edges.append({
                "panel": panel_idx,
                "edge": edge_idx,
                "p1": p1,
                "p2": p2,
            })

    insertions: dict[int, dict[int, list[tuple[float, np.ndarray]]]] = {}
    for i in range(len(edges)):
        a = edges[i]
        for j in range(i + 1, len(edges)):
            b = edges[j]
            if a["panel"] == b["panel"]:
                continue
            s, t, pa, pb, dist = _segment_closest_points(
                a["p1"], a["p2"], b["p1"], b["p2"]
            )
            if dist > tolerance_mm:
                continue
            panel_a = panels[a["panel"]]
            panel_b = panels[b["panel"]]
            point = 0.5 * (pa + pb)
            if abs(float(np.dot(panel_a["normal"], panel_b["normal"]))) <= SNAP_PARALLEL_DOT:
                point = _resolve_corner(point, [
                    (panel_a["normal"], panel_a["offset"]),
                    (panel_b["normal"], panel_b["offset"]),
                ])
            point = _quantize_point(point)
            _add_edge_insertion(insertions, a["panel"], a["edge"], s, point)
            _add_edge_insertion(insertions, b["panel"], b["edge"], t, point)

    return {"insertions": _apply_edge_insertions(panels, insertions)}


def _line_point_from_planes(n1: np.ndarray, b1: float,
                            n2: np.ndarray, b2: float,
                            direction: np.ndarray) -> np.ndarray:
    matrix = np.array([n1, n2, direction], dtype=float)
    rhs = np.array([b1, b2, 0.0], dtype=float)
    return np.linalg.solve(matrix, rhs)


def _plane_crossings(panel: dict, other_normal: np.ndarray,
                     other_offset: float,
                     tolerance_mm: float) -> list[tuple[int, float, np.ndarray]]:
    ring = panel["verts"]
    crossings: list[tuple[int, float, np.ndarray]] = []
    for edge_idx in range(len(ring)):
        p1 = np.asarray(ring[edge_idx], dtype=float)
        p2 = np.asarray(ring[(edge_idx + 1) % len(ring)], dtype=float)
        d1 = float(np.dot(other_normal, p1) - other_offset)
        d2 = float(np.dot(other_normal, p2) - other_offset)
        if abs(d1) <= tolerance_mm and abs(d2) <= tolerance_mm:
            crossings.append((edge_idx, 0.0, p1))
            crossings.append((edge_idx, 1.0, p2))
            continue
        if d1 * d2 > 0.0:
            continue
        denom = d1 - d2
        if abs(denom) < 1e-12:
            continue
        t = d1 / denom
        if t < -1e-9 or t > 1.0 + 1e-9:
            continue
        t = min(1.0, max(0.0, t))
        point = p1 + t * (p2 - p1)
        crossings.append((edge_idx, t, point))
    return crossings


def _line_intervals_from_crossings(
    crossings: list[tuple[int, float, np.ndarray]],
    line_point: np.ndarray,
    direction: np.ndarray,
) -> list[tuple[float, float]]:
    params = sorted(float(np.dot(point - line_point, direction))
                    for _, _, point in crossings)
    unique: list[float] = []
    for value in params:
        if unique and abs(value - unique[-1]) <= MIN_EDGE_LENGTH_MM:
            continue
        unique.append(value)
    if len(unique) < 2:
        return []
    intervals: list[tuple[float, float]] = []
    for i in range(0, len(unique) - 1, 2):
        start, end = unique[i], unique[i + 1]
        if end - start >= MIN_EDGE_LENGTH_MM:
            intervals.append((start, end))
    return intervals


def plane_intersection_segments(
    rings_by_element: dict[int, list[list[np.ndarray]]],
    tolerance_mm: float = PLANE_INTERSECTION_TOL_MM,
) -> tuple[dict[int, list[tuple[np.ndarray, np.ndarray]]], dict]:
    """Create reusable construction lines where two panel planes overlap.

    This is the plane-plane case: when a roof/floor/wall plane cuts another
    panel inside its contour, the intersection line is added as a member
    segment for both panels. Existing border-only segments are deduplicated by
    the graph later.
    """
    panels = [p for p in _build_panels(rings_by_element) if p["ring"] == 0]
    extra: dict[int, list[tuple[np.ndarray, np.ndarray]]] = {}
    count = 0
    for i in range(len(panels)):
        a = panels[i]
        for j in range(i + 1, len(panels)):
            b = panels[j]
            direction = np.cross(a["normal"], b["normal"])
            direction_norm = float(np.linalg.norm(direction))
            if direction_norm < 1e-9:
                continue
            direction = direction / direction_norm
            if abs(float(np.dot(a["normal"], b["normal"]))) > SNAP_PARALLEL_DOT:
                continue
            try:
                line_point = _line_point_from_planes(
                    a["normal"], a["offset"], b["normal"], b["offset"], direction
                )
            except np.linalg.LinAlgError:
                continue
            crossings_a = _plane_crossings(a, b["normal"], b["offset"], tolerance_mm)
            crossings_b = _plane_crossings(b, a["normal"], a["offset"], tolerance_mm)
            if len(crossings_a) < 2 or len(crossings_b) < 2:
                continue
            intervals_a = _line_intervals_from_crossings(crossings_a, line_point, direction)
            intervals_b = _line_intervals_from_crossings(crossings_b, line_point, direction)
            for start_a, end_a in intervals_a:
                for start_b, end_b in intervals_b:
                    start = max(start_a, start_b)
                    end = min(end_a, end_b)
                    if end - start < MIN_EDGE_LENGTH_MM:
                        continue
                    p_start = _quantize_point(line_point + start * direction)
                    p_end = _quantize_point(line_point + end * direction)
                    elem_a = a["elem"]
                    elem_b = b["elem"]
                    extra.setdefault(elem_a, []).append((p_start, p_end))
                    extra.setdefault(elem_b, []).append((p_start, p_end))
                    count += 1
    return extra, {"plane_segments": count}


def canonicalize_panel_vertices(
    rings_by_element: dict[int, list[list[np.ndarray]]],
    tolerance_mm: float = MERGE_TOLERANCE_MM,
) -> dict:
    """Make shared contour vertices exactly identical after all insertions."""
    refs: list[tuple[int, int, int, np.ndarray]] = []
    for elem_idx, rings in rings_by_element.items():
        for ring_idx, ring in enumerate(rings):
            for vertex_idx, point in enumerate(ring):
                refs.append((elem_idx, ring_idx, vertex_idx, np.asarray(point, dtype=float)))
    clusters: list[dict] = []
    tol2 = tolerance_mm * tolerance_mm
    for ref in refs:
        elem_idx, ring_idx, vertex_idx, point = ref
        assigned = None
        best_d2 = tol2
        owner = (elem_idx, ring_idx)
        for cluster in clusters:
            if owner in cluster["rings"]:
                continue
            d = cluster["center"] - point
            d2 = float(d @ d)
            if d2 <= best_d2:
                best_d2 = d2
                assigned = cluster
        if assigned is None:
            clusters.append({
                "center": point.copy(),
                "refs": [ref],
                "rings": {owner},
            })
        else:
            assigned["refs"].append(ref)
            assigned["rings"].add(owner)
            n = len(assigned["refs"])
            assigned["center"] = assigned["center"] * ((n - 1) / n) + point / n
    for cluster in clusters:
        point = _quantize_point(cluster["center"])
        for elem_idx, ring_idx, vertex_idx, _ in cluster["refs"]:
            rings_by_element[elem_idx][ring_idx][vertex_idx] = point
    removed = _dedupe_consecutive_vertices(rings_by_element)
    return {"canonical_vertices": len(refs), "canonical_clusters": len(clusters), "removed": removed}


def _dedupe_consecutive_vertices(
    rings_by_element: dict[int, list[list[np.ndarray]]],
    tolerance_mm: float = MIN_EDGE_LENGTH_MM,
) -> int:
    removed = 0
    tol2 = tolerance_mm * tolerance_mm
    for rings in rings_by_element.values():
        for ring in rings:
            if len(ring) < 2:
                continue
            deduped: list[np.ndarray] = []
            for point in ring:
                point = _quantize_point(point)
                if deduped:
                    d = point - deduped[-1]
                    if float(d @ d) <= tol2:
                        removed += 1
                        continue
                deduped.append(point)
            if len(deduped) > 1:
                d = deduped[0] - deduped[-1]
                if float(d @ d) <= tol2:
                    deduped.pop()
                    removed += 1
            ring[:] = deduped
    return removed


def build_panel_topology(
    rings_by_element: dict[int, list[list[np.ndarray]]],
) -> tuple[dict, dict[int, list[tuple[np.ndarray, np.ndarray]]]]:
    """Single-pass plane projection. Each panel keeps its own plane; vertices
    that should sit on a neighbouring panel's plane are projected onto the
    analytical intersection. Quantization to ``COORD_GRID_MM`` gives
    bit-exact identical coordinates for corners that should coincide."""
    # Snapshot raw IFC void OOP BEFORE any projection: this is what is
    # actually inside the IFC file (often non-zero — voids drawn slightly
    # off the parent face plane). The pipeline below force-projects them
    # onto the parent plane so SAF / SCIA see strict coplanarity.
    void_check_raw = verify_void_coplanarity(rings_by_element, strict_tol_mm=1e30)
    project_report = simple_project_to_neighbor_planes(rings_by_element)
    void_check_1 = verify_void_coplanarity(rings_by_element)
    edge_report = insert_corners_on_edges(rings_by_element)
    void_check_2 = verify_void_coplanarity(rings_by_element)
    # After edge inserts, run the projection again so any vertex created on
    # an edge is also exactly on its neighbour's plane.
    project_report_2 = simple_project_to_neighbor_planes(rings_by_element)
    void_check_3 = verify_void_coplanarity(rings_by_element)
    # Final guarantee: each panel collapses to a single best-fit plane.
    planar_report = enforce_panel_planarity(rings_by_element)
    # Snap void rectangles to be EXACTLY parallel to their parent's edge
    # directions so SCIA's silent "extend bar" tool can align them.
    axis_report = align_voids_to_parent_axes(rings_by_element)
    # Re-enforce planarity in case the axis-snap created a sub-ulp drift.
    enforce_panel_planarity(rings_by_element)
    void_check_final = verify_void_coplanarity(rings_by_element)
    report = {
        "panels": project_report["panels"],
        "vertices_moved": project_report["vertices_moved"],
        "edge_inserts": edge_report["insertions"],
        "post_insert_moved": project_report_2["vertices_moved"],
        "removed_dups": project_report["removed_consecutive_dups"]
                        + project_report_2["removed_consecutive_dups"],
        "planarized_panels": planar_report["panels_planarized"],
        "max_oop_before_mm": planar_report["max_residual_before_mm"],
        "max_oop_after_mm": planar_report["max_residual_after_mm"],
        "void_oop_after_project1_mm": void_check_1["worst_oop_after_mm"],
        "void_oop_after_edge_insert_mm": void_check_2["worst_oop_after_mm"],
        "void_oop_after_project2_mm": void_check_3["worst_oop_after_mm"],
        "void_oop_after_enforce_planarity_mm": void_check_final["worst_oop_after_mm"],
        "void_force_projections_total": (
            void_check_1["force_projected"] + void_check_2["force_projected"]
            + void_check_3["force_projected"] + void_check_final["force_projected"]
        ),
        "voids_total": void_check_final["voids"],
        "void_oop_raw_ifc_mm": void_check_raw["worst_oop_before_mm"],
        "voids_snapped_to_axes": axis_report["voids_snapped_to_axes"],
        "voids_kept_rotated": axis_report["voids_skipped_not_aligned"],
        "voids_skipped_non_rect": axis_report["voids_skipped_non_rect"],
        "void_axis_snap_max_move_mm": axis_report["max_corner_displacement_mm"],
        # placeholders so older callers that read these keys keep working
        "clusters": project_report["panels"],
        "multi_panel_clusters": 0,
        "line_inserts": 0,
        "plane_segments": 0,
        "canonical_clusters": 0,
    }
    return report, {}


def snap_panels_to_intersections(
    rings_by_element: dict[int, list[list[np.ndarray]]],
    tolerance_mm: float = SNAP_CLUSTER_MM,
) -> dict:
    """Cluster-based corner snap.

    Vertices of DIFFERENT panels that fall within ``tolerance_mm`` of each
    other in 3D are considered to share the same building corner and are
    snapped to the exact intersection of their planes. Two vertices of the
    SAME panel cannot end up in the same cluster, which prevents a panel
    from collapsing on itself even if its own corners happen to be near each
    other.

    Each resolved corner is finally re-projected onto its panel's own plane
    so that every panel stays strictly planar.

    Handles wall-wall, wall-roof and wall-floor junctions in a single pass.

    Mutates ``rings_by_element`` in place. Returns a small report dict.
    """
    # Build a flat panel list. Voids are panels too (they still have a plane).
    panels: list[dict] = []
    for elem_idx, rings in rings_by_element.items():
        for ring_idx, ring in enumerate(rings):
            if len(ring) < 3:
                continue
            normal = _clean_plane_normal(polygon_normal(ring))
            p0 = np.asarray(ring[0], dtype=float)
            offset = float(np.dot(normal, p0))
            panels.append({
                "elem": elem_idx, "ring": ring_idx,
                "normal": normal, "offset": offset,
                "verts": ring,
            })

    # Cluster every vertex of every panel by proximity in 3D, using a
    # closest-pair-first union-find. Compared to the naive greedy scan, this
    # guarantees that the CLOSEST pair of distinct-panel vertices is merged
    # first; pairs that would put two vertices of the same panel in the same
    # cluster are silently dropped. So an irregular wall whose two corners are
    # both near a neighbour wall's corner can no longer "steal" the cluster
    # with its WRONG corner just because that vertex happens to be iterated
    # first.
    tol2 = tolerance_mm * tolerance_mm
    # All (panel_i_vertex, panel_j_vertex) candidates within tolerance, i != j
    pair_candidates: list[tuple[float, int, int, int, int]] = []
    for pi in range(len(panels)):
        verts_i = [np.asarray(v, dtype=float) for v in panels[pi]["verts"]]
        for pj in range(pi + 1, len(panels)):
            verts_j = [np.asarray(v, dtype=float) for v in panels[pj]["verts"]]
            for vi, va in enumerate(verts_i):
                for vj, vb in enumerate(verts_j):
                    d = va - vb
                    d2 = float(d @ d)
                    if d2 <= tol2:
                        pair_candidates.append((d2, pi, vi, pj, vj))
    pair_candidates.sort(key=lambda x: x[0])

    # Each vertex starts as a singleton cluster.
    vertex_to_cluster: dict[tuple[int, int], int] = {}
    clusters: list[dict] = []
    for pi, panel in enumerate(panels):
        for vi, v in enumerate(panel["verts"]):
            clusters.append({
                "center": np.asarray(v, dtype=float).copy(),
                "members": [(pi, vi)],
                "panels": {pi},
            })
            vertex_to_cluster[(pi, vi)] = len(clusters) - 1

    # Merge clusters along closest pairs, skipping any merge that would put
    # two vertices of the SAME panel in one cluster.
    for d2, pi, vi, pj, vj in pair_candidates:
        ci = vertex_to_cluster[(pi, vi)]
        cj = vertex_to_cluster[(pj, vj)]
        if ci == cj:
            continue
        c_a = clusters[ci]
        c_b = clusters[cj]
        if c_a["panels"] & c_b["panels"]:
            continue   # would collapse two distinct corners of one panel
        # Merge b into a; keep b around as an empty stub so list indices
        # remain valid (avoid renumbering work).
        n_a = len(c_a["members"]); n_b = len(c_b["members"])
        new_center = (c_a["center"] * n_a + c_b["center"] * n_b) / (n_a + n_b)
        c_a["center"] = new_center
        c_a["members"].extend(c_b["members"])
        c_a["panels"] |= c_b["panels"]
        for (mpi, mvi) in c_b["members"]:
            vertex_to_cluster[(mpi, mvi)] = ci
        c_b["members"] = []
        c_b["panels"] = set()
    # Compact: drop empty stubs.
    clusters = [c for c in clusters if c["members"]]

    # Resolve each cluster.
    moved_count = 0
    multi_panel_clusters = 0
    for c in clusters:
        if len(c["panels"]) >= 2:
            multi_panel_clusters += 1
        # Unique plane equations (one per contributing panel; voids/duplicates
        # don't exist here thanks to the guard above)
        plane_eqs: list[tuple[np.ndarray, float]] = []
        for pi in c["panels"]:
            plane_eqs.append((panels[pi]["normal"], panels[pi]["offset"]))
        # Drop near-parallel planes from the LS so we don't get a singular
        # system. Keep the first occurrence of each direction.
        deduped: list[tuple[np.ndarray, float]] = []
        for (n, b) in plane_eqs:
            keep = True
            for (m, _) in deduped:
                if abs(float(np.dot(n, m))) > SNAP_PARALLEL_DOT:
                    keep = False
                    break
            if keep:
                deduped.append((n, b))
        resolved = _resolve_corner(c["center"], deduped)
        # Quantize the cluster position so every vertex in this cluster
        # ends up at LITERALLY the same coordinates (bit-exact equality is
        # required by SCIA for two panels to share a node, and downstream
        # rounding can still introduce 10^-10 drift if we keep raw floats).
        resolved = _quantize_point(resolved)
        c["resolved"] = resolved
        # Apply WITHOUT reprojection: every cluster member receives the same
        # coordinates exactly. Planar drift, when the planes don't perfectly
        # intersect, is shared by all panels at the cluster (=< the LS
        # residual). Per-panel planarity is restored later by
        # _project_panels_to_canonical_planes() if needed.
        for (pi, vi) in c["members"]:
            original = np.asarray(panels[pi]["verts"][vi], dtype=float)
            if float(np.linalg.norm(resolved - original)) > 1e-9:
                moved_count += 1
            panels[pi]["verts"][vi] = resolved

    return {
        "panels": len(panels),
        "clusters": len(clusters),
        "multi_panel_clusters": multi_panel_clusters,
        "vertices_moved": moved_count,
    }


def _build_panels(rings_by_element: dict[int, list[list[np.ndarray]]]) -> list[dict]:
    """Build the flat panel list. For each IFC element, the plane is computed
    ONCE from the outer ring (ring 0) and shared by every void ring of that
    element, so window/door void contours are guaranteed to live on the same
    plane as the parent panel."""
    panels: list[dict] = []
    for elem_idx, rings in rings_by_element.items():
        if not rings or len(rings[0]) < 3:
            continue
        outer_normal = _clean_plane_normal(polygon_normal(rings[0]))
        outer_offset = float(np.dot(outer_normal, rings[0][0]))
        for ring_idx, ring in enumerate(rings):
            if len(ring) < 3:
                continue
            panels.append({
                "elem": elem_idx, "ring": ring_idx,
                "normal": outer_normal,
                "offset": outer_offset,
                "verts": ring,
            })
    return panels


def insert_corners_on_edges(
    rings_by_element: dict[int, list[list[np.ndarray]]],
    tolerance_mm: float = EDGE_INCIDENCE_MM,
) -> dict:
    """For each corner that did not get a peer in the cluster snap, find any
    edge of another panel whose carrying line, intersected with the corner's
    own panel plane, lands close to the corner. If found, snap the corner to
    that intersection and subdivide the other panel's edge by inserting a new
    vertex at the same point.

    The intersection is on the carrying line of the edge (which is in the
    other panel's plane) AND on the corner's own plane, so both panels stay
    strictly planar.
    """
    panels = _build_panels(rings_by_element)

    # Capture the current corner positions BEFORE we start mutating, so that
    # we don't try to subdivide edges that have just been recreated by a move
    # of the same corner in this pass.
    original_corners: list[list[np.ndarray]] = [
        [np.asarray(v, dtype=float).copy() for v in p["verts"]] for p in panels
    ]

    insertions: list[dict] = []   # snapping + edge-subdivision plan

    for pi, panel_A in enumerate(panels):
        n_A = panel_A["normal"]; b_A = panel_A["offset"]
        for ci, corner in enumerate(panel_A["verts"]):
            C = original_corners[pi][ci]
            best = None
            for pj, panel_B in enumerate(panels):
                if pj == pi:
                    continue
                # Edge must NOT be parallel to plane A (otherwise no intersection)
                ring_B = panel_B["verts"]
                m = len(ring_B)
                for ei in range(m):
                    P1 = np.asarray(ring_B[ei], dtype=float)
                    P2 = np.asarray(ring_B[(ei + 1) % m], dtype=float)
                    edge = P2 - P1
                    edge_len = float(np.linalg.norm(edge))
                    if edge_len < 1e-6:
                        continue
                    denom = float(np.dot(n_A, edge))
                    if abs(denom) < 1e-6 * edge_len:
                        # Edge is parallel to plane A. If the edge actually
                        # LIES IN plane A (= it is on the line where A and B
                        # planes intersect), C can still snap to it by simple
                        # in-plane projection onto the edge line.
                        dist_P1_to_A = abs(float(np.dot(n_A, P1)) - b_A)
                        if dist_P1_to_A > 0.5:   # edge parallel but offset
                            continue
                        t = float(np.dot(C - P1, edge)) / (edge_len * edge_len)
                    else:
                        t = (b_A - float(np.dot(n_A, P1))) / denom
                    if t < EDGE_INCIDENCE_T_MIN or t > 1.0 - EDGE_INCIDENCE_T_MIN:
                        continue   # outside segment or too close to endpoints
                    I = P1 + t * edge
                    dist = float(np.linalg.norm(C - I))
                    if dist > tolerance_mm:
                        continue
                    if best is None or dist < best["dist"]:
                        best = {
                            "pj": pj, "ei": ei, "t": t, "I": I,
                            "dist": dist, "pi": pi, "ci": ci,
                        }
            if best is not None:
                insertions.append(best)

    # Apply phase 1: move corners to their intersection points.
    for ins in insertions:
        panels[ins["pi"]]["verts"][ins["ci"]] = ins["I"]

    # Apply phase 2: insert new vertices into the recipient panels' rings.
    # Group by (pj, ei). Within an edge, sort by t ascending and insert
    # sequentially. Across edges of the same panel, process in DESCENDING
    # edge_index order so the indices of earlier edges remain valid.
    by_panel_edge: dict[int, dict[int, list[tuple[float, np.ndarray]]]] = {}
    for ins in insertions:
        by_panel_edge.setdefault(ins["pj"], {}).setdefault(ins["ei"], []).append(
            (ins["t"], ins["I"]))

    for pj, edges_dict in by_panel_edge.items():
        ring = panels[pj]["verts"]
        for ei in sorted(edges_dict.keys(), reverse=True):
            points = sorted(edges_dict[ei], key=lambda x: x[0])
            for k, (_, pos) in enumerate(points):
                ring.insert(ei + 1 + k, pos)

    return {"insertions": len(insertions)}


def inward_direction(p1, p2, centroid: np.ndarray,
                     plane_normal: np.ndarray) -> np.ndarray:
    """Unit vector in the polygon's plane, perpendicular to the edge p1->p2,
    pointing from the edge midpoint toward the polygon centroid."""
    p1 = np.asarray(p1, dtype=float)
    p2 = np.asarray(p2, dtype=float)
    edge = p2 - p1
    edge_norm = float(np.linalg.norm(edge))
    if edge_norm < 1e-9:
        return np.array([1.0, 0.0, 0.0])
    e = edge / edge_norm
    mid = 0.5 * (p1 + p2)
    to_center = centroid - mid
    # remove components along edge axis and out-of-plane
    to_center = to_center - np.dot(to_center, e) * e
    to_center = to_center - np.dot(to_center, plane_normal) * plane_normal
    norm = float(np.linalg.norm(to_center))
    if norm < 1e-9:
        # degenerate (e.g. centroid on the edge): use plane_normal x edge
        v = np.cross(plane_normal, e)
        nv = float(np.linalg.norm(v))
        return v / nv if nv > 1e-9 else np.array([1.0, 0.0, 0.0])
    return to_center / norm


def rectangle_corners(profile) -> list[tuple[float, float]]:
    xd = float(profile.XDim) / 2.0
    yd = float(profile.YDim) / 2.0
    local = [(-xd, -yd), (xd, -yd), (xd, yd), (-xd, yd)]
    M2 = axis2placement_matrix(profile.Position)
    out = []
    for (x, y) in local:
        v = M2 @ np.array([x, y, 0.0, 1.0])
        out.append((float(v[0]), float(v[1])))
    return out


def _face_polygons(face) -> tuple[Optional[list[np.ndarray]], list[list[np.ndarray]]]:
    """Return (outer_polygon, [void_polygons]) for an IfcFace, as 3D points."""
    outer = None
    inners: list[list[np.ndarray]] = []
    for bound in face.Bounds:
        loop = bound.Bound
        if not loop.is_a("IfcPolyLoop"):
            continue
        polygon = [np.array([float(p.Coordinates[0]),
                              float(p.Coordinates[1]),
                              float(p.Coordinates[2])], dtype=float)
                   for p in loop.Polygon]
        if not bound.Orientation:
            polygon = list(reversed(polygon))
        if bound.is_a("IfcFaceOuterBound") or outer is None:
            if bound.is_a("IfcFaceOuterBound"):
                outer = polygon
            elif outer is None:
                outer = polygon
        else:
            inners.append(polygon)
    return outer, inners


def _polygon_area_3d(polygon: list[np.ndarray]) -> float:
    """Newell-based area of a planar polygon in 3D."""
    n = np.zeros(3, dtype=float)
    m = len(polygon)
    if m < 3:
        return 0.0
    for i in range(m):
        a = polygon[i]
        b = polygon[(i + 1) % m]
        n[0] += (a[1] - b[1]) * (a[2] + b[2])
        n[1] += (a[2] - b[2]) * (a[0] + b[0])
        n[2] += (a[0] - b[0]) * (a[1] + b[1])
    return float(np.linalg.norm(n)) * 0.5


def extract_rings_from_brep(brep, element) -> list[list[np.ndarray]]:
    """For an IfcFacetedBrep (closed polyhedron from a thin extruded panel),
    pick the largest face = one of the two parallel "front" faces of the
    panel, and use its outer + inner bounds as the panel contour. When
    ``USE_PANEL_MID_SURFACE`` is enabled, project that face halfway toward its
    matching opposite face so the exported members follow the panel mid-plane.
    Returns the polygons in WORLD coordinates."""
    if not brep.is_a("IfcFacetedBrep"):
        return []
    shell = brep.Outer
    if shell is None:
        return []
    M = element_world_matrix(element)
    faces: list[dict] = []
    for face in shell.CfsFaces:
        outer, inners = _face_polygons(face)
        if outer is None or len(outer) < 3:
            continue

        def to_world(p: np.ndarray) -> np.ndarray:
            v = M @ np.array([p[0], p[1], p[2], 1.0])
            return v[:3]

        outer_world = [to_world(p) for p in outer]
        inner_world = [[to_world(p) for p in inner] for inner in inners]
        area = _polygon_area_3d(outer_world)
        if area <= 0.0:
            continue
        normal = _clean_plane_normal(polygon_normal(outer_world))
        offset = float(np.dot(normal, outer_world[0]))
        faces.append({
            "area": area,
            "outer": outer_world,
            "inners": inner_world,
            "normal": normal,
            "offset": offset,
        })
    if not faces:
        return []

    best = max(faces, key=lambda item: item["area"])
    rings: list[list[np.ndarray]] = [
        [np.asarray(p, dtype=float).copy() for p in best["outer"]]
    ]
    rings.extend([[np.asarray(p, dtype=float).copy() for p in inner]
                  for inner in best["inners"]])

    if USE_PANEL_MID_SURFACE:
        normal = best["normal"]
        offset = best["offset"]
        mate = None
        mate_distance = 0.0
        area_tol = max(1.0, best["area"] * 0.01)
        for candidate in faces:
            if candidate is best:
                continue
            if abs(candidate["area"] - best["area"]) > area_tol:
                continue
            if abs(float(np.dot(candidate["normal"], normal))) < SNAP_PARALLEL_DOT:
                continue
            signed_distance = float(np.dot(normal, candidate["outer"][0])) - offset
            if abs(signed_distance) <= MIN_EDGE_LENGTH_MM:
                continue
            if mate is None or abs(signed_distance) > abs(mate_distance):
                mate = candidate
                mate_distance = signed_distance
        if mate is not None:
            mid_offset = offset + 0.5 * mate_distance
            for ring in rings:
                for i, point in enumerate(ring):
                    ring[i] = _project_to_plane(point, normal, mid_offset)
    return rings


def extract_rings_world(element) -> list[list[np.ndarray]]:
    # Path A: extruded area solid (existing logic)
    solid = get_body_extrusion(element)
    if solid is not None:
        profile = solid.SweptArea
        rings_2d: list[list[tuple[float, float]]] = []
        if profile.is_a("IfcArbitraryProfileDefWithVoids"):
            rings_2d.append(curve_to_polygon(profile.OuterCurve))
            for inner in profile.InnerCurves:
                rings_2d.append(curve_to_polygon(inner))
        elif profile.is_a("IfcArbitraryClosedProfileDef"):
            rings_2d.append(curve_to_polygon(profile.OuterCurve))
        elif profile.is_a("IfcRectangleProfileDef"):
            rings_2d.append(rectangle_corners(profile))
        M = element_world_matrix(element) @ axis2placement_matrix(solid.Position)
        local_offset = np.zeros(3, dtype=float)
        if USE_PANEL_MID_SURFACE:
            direction = np.array(
                [float(x) for x in solid.ExtrudedDirection.DirectionRatios],
                dtype=float,
            )
            norm = float(np.linalg.norm(direction))
            if norm > 1e-12:
                local_offset = direction / norm * (float(solid.Depth) * 0.5)
        rings_3d: list[list[np.ndarray]] = []
        for ring in rings_2d:
            pts3d = [
                M @ np.array([
                    x + local_offset[0],
                    y + local_offset[1],
                    local_offset[2],
                    1.0,
                ])
                for (x, y) in ring
            ]
            rings_3d.append([p[:3] for p in pts3d])
        return rings_3d

    # Path B: faceted Brep — pick the largest face as the panel contour
    if element.Representation is None:
        return []
    for rep in element.Representation.Representations:
        if rep.RepresentationIdentifier != "Body":
            continue
        for item in rep.Items:
            if item.is_a("IfcFacetedBrep"):
                rings = extract_rings_from_brep(item, element)
                if rings:
                    return rings
    return []


# ---------------------------------------------------------------------------
# Node / member graph
# ---------------------------------------------------------------------------

@dataclass
class Member:
    name: str
    n1: str
    n2: str
    section: str
    layer: str
    lcs_y: tuple[float, float, float]   # inward vector in the polygon plane
    plane_normal: tuple[float, float, float]
    panel_ids: tuple[str, ...] = ()
    panel_labels: tuple[str, ...] = ()
    release_ends: str = ""              # "", "begin", "end", "both"; pin rotations y/z
    visual_offset: tuple[float, float, float] = (0.0, 0.0, 0.0)


@dataclass
class PointSupport:
    name: str
    node: str
    support_type: str = "Hinged"
    ux: str = "Rigid"
    uy: str = "Rigid"
    uz: str = "Rigid"
    fix: str = "Free"
    fiy: str = "Free"
    fiz: str = "Free"
    layer: str = "MUR_EXT"


@dataclass
class LoadDistributionPanel:
    name: str
    points: list[tuple[float, float, float]]
    layer: str
    lcs_x: tuple[float, float, float]
    panel_type: str = "Beams and edges"
    distribution_to: str = "One way - X"
    load_applied_to: str = ""
    source_layer: str = ""
    wind_enabled: bool = False
    exterior: bool = False
    source_panel_id: str = ""
    is_opening: bool = False
    ring_index: int = 0
    distribution_dir: tuple[float, float, float] = (0.0, 0.0, 0.0)
    purlin_dir: tuple[float, float, float] = (0.0, 0.0, 0.0)


def _graph_member_layer_priority(layer: str) -> int:
    key = str(layer or "").strip().upper()
    if key in {LAYER_ROOF, LAYER_FLOOR}:
        return 30
    if key in {LAYER_EXTERIOR_WALL, LAYER_INTERIOR_WALL}:
        return 10
    return 0


def _merge_release_ends(existing: str, incoming: str) -> str:
    values: set[str] = set()
    for value in (existing, incoming):
        value = str(value or "").strip().lower()
        if value == "both":
            values.update({"begin", "end"})
        elif value in {"begin", "end"}:
            values.add(value)
    if {"begin", "end"}.issubset(values):
        return "both"
    if "begin" in values:
        return "begin"
    if "end" in values:
        return "end"
    return ""


class Graph:
    def __init__(self, tol_mm: float = MERGE_TOLERANCE_MM):
        self._tol_mm = tol_mm
        self._scale = 1.0 / tol_mm
        self._nodes: dict[tuple[int, int, int], str] = {}
        self._coords: list[tuple[float, float, float]] = []
        self._members: list[Member] = []
        self._supports: list[PointSupport] = []
        self._support_nodes: set[str] = set()
        self._edge_set: set[tuple[str, str]] = set()
        self._edge_owner: dict[tuple[str, str], int] = {}

    def _key(self, p) -> tuple[int, int, int]:
        return (
            int(round(p[0] * self._scale)),
            int(round(p[1] * self._scale)),
            int(round(p[2] * self._scale)),
        )

    def add_node(self, p, merge_tolerance_mm: Optional[float] = None) -> str:
        p_np = np.asarray(p, dtype=float)
        tol_mm = self._tol_mm if merge_tolerance_mm is None else merge_tolerance_mm
        tol2 = tol_mm * tol_mm
        # True-proximity search (O(N) per insert) so we don't miss pairs that
        # happen to straddle a discrete bin boundary; the bin index is kept
        # only for fast exact-key memoization of repeated calls.
        for idx, coord in enumerate(self._coords):
            d = p_np - np.asarray(coord)
            if float(d @ d) <= tol2:
                return f"N{idx + 1}"
        k = self._key(p_np)
        name = f"N{len(self._coords) + 1}"
        self._nodes[k] = name
        self._coords.append((float(p_np[0]), float(p_np[1]), float(p_np[2])))
        return name

    def add_member(self, p1, p2, section: str, layer: str,
                   lcs_y: tuple[float, float, float],
                   plane_normal: tuple[float, float, float],
                   panel_id: str = "",
                   panel_label: str = "",
                   node_merge_tolerance_mm: Optional[float] = None,
                   release_ends: str = "",
                   allow_duplicate: bool = False,
                   visual_offset: tuple[float, float, float] = (0.0, 0.0, 0.0)) -> Optional[str]:
        if np.linalg.norm(np.asarray(p1) - np.asarray(p2)) < MIN_EDGE_LENGTH_MM:
            return None
        n1 = self.add_node(p1, node_merge_tolerance_mm)
        n2 = self.add_node(p2, node_merge_tolerance_mm)
        if n1 == n2:
            return None
        edge_key = (n1, n2) if n1 < n2 else (n2, n1)
        if edge_key in self._edge_set and not allow_duplicate:
            owner_index = self._edge_owner.get(edge_key)
            if owner_index is not None:
                member = self._members[owner_index]
                if _graph_member_layer_priority(layer) > _graph_member_layer_priority(member.layer):
                    member.section = section
                    member.layer = layer
                    member.lcs_y = tuple(lcs_y)
                    member.plane_normal = tuple(plane_normal)
                    member.visual_offset = tuple(float(v) for v in visual_offset)
                if panel_id and panel_id not in member.panel_ids:
                    member.panel_ids = member.panel_ids + (panel_id,)
                    label = panel_label or panel_id
                    member.panel_labels = member.panel_labels + (label,)
                member.release_ends = _merge_release_ends(member.release_ends, release_ends)
            return None
        if edge_key not in self._edge_set:
            self._edge_set.add(edge_key)
            self._edge_owner[edge_key] = len(self._members)
        name = f"B{len(self._members) + 1}"
        panel_ids = (panel_id,) if panel_id else ()
        panel_labels = ((panel_label or panel_id),) if panel_id else ()
        self._members.append(Member(name, n1, n2, section, layer,
                                    tuple(lcs_y), tuple(plane_normal),
                                    panel_ids, panel_labels,
                                    release_ends,
                                    tuple(float(v) for v in visual_offset)))
        return name

    def nodes(self) -> list[tuple[str, float, float, float]]:
        out = []
        for idx, (x, y, z) in enumerate(self._coords):
            name = f"N{idx + 1}"
            x, y, z = self._coords[idx]
            out.append((name, x, y, z))
        return out

    def members(self) -> list[Member]:
        return list(self._members)

    def add_point_support(self, node: str, layer: str = "MUR_EXT") -> Optional[str]:
        if not node or node in self._support_nodes:
            return None
        self._support_nodes.add(node)
        name = f"S{len(self._supports) + 1}"
        self._supports.append(PointSupport(name=name, node=node, layer=layer or "MUR_EXT"))
        return name

    def supports(self) -> list[PointSupport]:
        return list(self._supports)

    def split_at_intermediate_nodes(self, perp_tol_mm: float = SPLIT_PERP_TOL_MM) -> int:
        """For every member, find any other node that lies on its segment
        (perpendicular distance ≤ ``perp_tol_mm`` and strictly between the
        endpoints). Split the member into a chain of sub-members through
        those nodes. Duplicate sub-edges are dropped.

        Returns the number of split operations performed (= members that had
        at least one intermediate node).
        """
        nodes_pos = {name: np.array([x, y, z])
                     for name, x, y, z in self.nodes()}
        new_members: list[Member] = []
        seen: set[tuple[str, str]] = set()
        splits = 0
        for mb in self._members:
            p1 = nodes_pos[mb.n1]
            p2 = nodes_pos[mb.n2]
            edge = p2 - p1
            edge_len = float(np.linalg.norm(edge))
            if edge_len < MIN_EDGE_LENGTH_MM:
                continue
            e_dir = edge / edge_len
            intermediates: list[tuple[float, str]] = []
            for name, pos in nodes_pos.items():
                if name == mb.n1 or name == mb.n2:
                    continue
                diff = pos - p1
                t_scalar = float(np.dot(diff, e_dir))
                # Strict interior with a small margin (avoid endpoint dups)
                if t_scalar < perp_tol_mm or t_scalar > edge_len - perp_tol_mm:
                    continue
                perp = diff - t_scalar * e_dir
                if float(np.linalg.norm(perp)) > perp_tol_mm:
                    continue
                intermediates.append((t_scalar, name))
            if intermediates:
                splits += 1
            intermediates.sort()
            chain = [mb.n1] + [n for _, n in intermediates] + [mb.n2]
            for i in range(len(chain) - 1):
                n1, n2 = chain[i], chain[i + 1]
                key = (n1, n2) if n1 < n2 else (n2, n1)
                keep_duplicate = any(abs(float(v)) > 1e-9 for v in mb.visual_offset)
                if key in seen and not keep_duplicate:
                    continue
                if not keep_duplicate:
                    seen.add(key)
                new_members.append(Member(
                    mb.name if len(chain) == 2 else f"{mb.name}_{i + 1}",
                    n1, n2, mb.section, mb.layer, mb.lcs_y, mb.plane_normal,
                    mb.panel_ids, mb.panel_labels, mb.release_ends,
                    mb.visual_offset,
                ))
        # Renumber B1..Bn for a clean SAF
        self._members = [
            Member(f"B{i + 1}", m.n1, m.n2, m.section, m.layer,
                   m.lcs_y, m.plane_normal, m.panel_ids, m.panel_labels,
                   m.release_ends, m.visual_offset)
            for i, m in enumerate(new_members)
        ]
        self._edge_set = set()
        self._edge_owner = {}
        for idx, member in enumerate(self._members):
            key = (member.n1, member.n2) if member.n1 < member.n2 else (member.n2, member.n1)
            self._edge_set.add(key)
            if key not in self._edge_owner:
                self._edge_owner[key] = idx
        return splits


# ---------------------------------------------------------------------------
# SAF writer
# ---------------------------------------------------------------------------

def _write_header(ws, headers: list[str]) -> None:
    bold = Font(bold=True)
    for col, value in enumerate(headers, start=1):
        cell = ws.cell(row=1, column=col, value=value)
        cell.font = bold


def _simple_section_number(name: str) -> int | None:
    text = str(name or "").strip().upper()
    if len(text) > 1 and text[0] == "C" and text[1:].isdigit():
        return int(text[1:])
    return None


def _section_output_sort_key(item: tuple[str, ProfileSpec] | str) -> tuple:
    if isinstance(item, tuple):
        name, spec = item
    else:
        name, spec = item, None
    simple_number = _simple_section_number(str(name))
    if simple_number is not None:
        return (0, simple_number)
    if spec is None:
        return (1, str(name))
    family_rank = 1 if spec.normalized_family() == "CD" else 0
    return (
        1,
        family_rank,
        int(spec.H),
        int(spec.B),
        int(spec.lip),
        round(float(spec.t), 6),
        str(name),
    )


def _new_uuid() -> str:
    return str(uuid.uuid4())


def _quantize_to_grid(value_mm: float, grid_mm: float) -> float:
    if grid_mm <= 0:
        return value_mm
    return round(value_mm / grid_mm) * grid_mm


def quantize_graph_nodes_to_output_grid(
    graph,
    rings_by_element: dict[int, list[list[np.ndarray]]] | None = None,
    grid_mm: float = COORD_OUTPUT_GRID_MM,
) -> dict:
    """Round every graph node coordinate to a multiple of ``grid_mm`` (default
    1 micron). This guarantees the coordinates written to SAF are EXACTLY
    representable in IEEE 754 single precision for building-scale models
    (< 16 m), so any SCIA module that internally promotes coordinates to
    single precision will read the same value bit-exactly.

    If ``rings_by_element`` is provided, the routine then re-projects every
    void corner so its (already-rounded) coordinates are pulled back onto
    the rounded outer-ring plane — preserving void-vs-parent coplanarity to
    the maximum extent allowed by the chosen grid.

    Returns a small report.
    """
    if grid_mm <= 0:
        return {"grid_mm": 0.0, "nodes_rounded": 0,
                "void_oop_after_mm": 0.0}
    coords = graph._coords
    moved = 0
    max_move = 0.0
    for i, (x, y, z) in enumerate(coords):
        qx = _quantize_to_grid(x, grid_mm)
        qy = _quantize_to_grid(y, grid_mm)
        qz = _quantize_to_grid(z, grid_mm)
        if (qx, qy, qz) != (x, y, z):
            moved += 1
            d = ((qx - x) ** 2 + (qy - y) ** 2 + (qz - z) ** 2) ** 0.5
            if d > max_move:
                max_move = d
        coords[i] = (qx, qy, qz)
    # If we know which graph nodes belong to which element/ring, reproject
    # void nodes onto the rounded outer-ring plane. Each panel's plane is
    # recomputed from the JUST-ROUNDED outer-ring coords.
    void_oop_after = 0.0
    if rings_by_element is not None:
        node_coords = {f"N{i + 1}": np.array(coords[i], dtype=float)
                       for i in range(len(coords))}
        node_elements: dict[str, set[str]] = {}
        for mb in graph.members():
            for pid in mb.panel_ids:
                guid, _ring = pid.rsplit(":", 1)
                for nn in (mb.n1, mb.n2):
                    node_elements.setdefault(nn, set()).add(guid)
        TOL = MERGE_TOLERANCE_MM

        def find_node(p: np.ndarray) -> Optional[str]:
            best = None
            best_d = 1e18
            for name, c in node_coords.items():
                d = float(np.linalg.norm(p - c))
                if d < best_d:
                    best_d = d
                    best = name
            return best if best is not None and best_d <= TOL else None

        for elem_idx, rings in rings_by_element.items():
            if not rings or len(rings[0]) < 3:
                continue
            outer_nodes = []
            for p in rings[0]:
                nn = find_node(np.asarray(p, dtype=float))
                if nn is not None:
                    outer_nodes.append(node_coords[nn])
            if len(outer_nodes) < 3:
                continue
            n = _clean_plane_normal(polygon_normal(outer_nodes))
            d = float(np.mean([float(np.dot(n, q)) for q in outer_nodes]))
            my_guids = set()
            for q in outer_nodes:
                # Pull the element guid that owns this node
                pass
            for ri, ring in enumerate(rings):
                if ri == 0 or len(ring) < 3:
                    continue
                for p in ring:
                    nn = find_node(np.asarray(p, dtype=float))
                    if nn is None:
                        continue
                    q = node_coords[nn]
                    res = abs(float(np.dot(n, q)) - d)
                    if res <= 1e-9:
                        if res > void_oop_after:
                            void_oop_after = res
                        continue
                    touching = node_elements.get(nn, set())
                    # Only relocate if this node belongs to a single element
                    if len(touching) > 1:
                        if res > void_oop_after:
                            void_oop_after = res
                        continue
                    # Project onto plane, then re-quantize.
                    proj = q - (float(np.dot(n, q)) - d) * n
                    qx = _quantize_to_grid(float(proj[0]), grid_mm)
                    qy = _quantize_to_grid(float(proj[1]), grid_mm)
                    qz = _quantize_to_grid(float(proj[2]), grid_mm)
                    idx0 = int(nn[1:]) - 1
                    coords[idx0] = (qx, qy, qz)
                    new_q = np.array([qx, qy, qz], dtype=float)
                    node_coords[nn] = new_q
                    new_res = abs(float(np.dot(n, new_q)) - d)
                    if new_res > void_oop_after:
                        void_oop_after = new_res
    return {
        "grid_mm": grid_mm,
        "nodes_rounded": moved,
        "max_move_mm": max_move,
        "void_oop_after_mm": void_oop_after,
    }


# ---------------------------------------------------------------------------
# Default load model (seeded ONLY on a fresh import, never on an .esa update)
# ---------------------------------------------------------------------------
# On an UPDATE, SCIA reconciles the .esa against the SAF: anything in the .esa
# but not in the SAF is DELETED. So injecting these load sheets into an update
# SAF would wipe the load model the user already built in their .esa template
# (incl. SCIA's auto-generated linear-combination explosions). We therefore
# only write them when creating a brand-new project (write_saf's
# include_load_model flag, default False), and keep stable GUIDs so a later
# round-trip matches by Id instead of delete+recreate.

# Names of the load sheets pulled from templateSCIA.xlsx (in this order).
SAF_DEFAULT_LOAD_SHEETS = (
    "StructuralLoadGroup",
    "StructuralLoadCase",
    "StructuralLoadCombination",
)
# Combination sheet exposes 20 (factor, multiplier, load-case) slots.
SAF_LOAD_COMBINATION_SLOTS = 20

# Fixed namespace so a load object's fallback GUID is derived from its name and
# stays identical across exports (stable Id -> SCIA matches instead of churns).
_SAF_LOAD_GUID_NS = uuid.UUID("6d5f3a1e-2c47-4b9a-8e10-7f0c2d9a4b51")


def _stable_load_uuid(name: str) -> str:
    return str(uuid.uuid5(_SAF_LOAD_GUID_NS, f"saf-load:{name}"))

# Fallback values, kept in sync with templateSCIA.xlsx. Cases reference groups
# by name, combinations reference cases by name -> the Id column is just each
# object's own GUID and is regenerated per export, so it is never a cross-ref.
_DEFAULT_LOAD_GROUPS = [
    # Name, Load group type, Relation, Load type
    ("LG1", "Permanent", "Standard", ""),
    ("LG2", "Variable", "Standard", "Domestic"),
    ("LG3", "Variable", "Standard", "Snow"),
    ("LG4", "Variable", "Standard", "Wind"),
    ("LG5", "Variable", "Exclusive", "Wind"),
]

# 16 wind cases: directions {0, 90, 180, 270} x {+/- CPE} x {+/- CPI}.
_WIND_CASE_DESCRIPTIONS = [
    f"{angle}, {cpe} CPE, {cpi} CPI"
    for angle in (0, 90, 180, 270)
    for cpe in ("+", "-")
    for cpi in ("+", "-")
]
_WIND_CASE_NAMES = [f"3DWind{i}" for i in range(1, len(_WIND_CASE_DESCRIPTIONS) + 1)]


def _default_load_cases() -> list[tuple]:
    # Name, Description, Action type, Load group, Load type, Duration
    cases = [
        ("Pp", "Poids_Propre", "Permanent", "LG1", "Self weight", ""),
        ("G", "Permanente", "Permanent", "LG1", "Others", ""),
        ("Q", "EXPLOITATION", "Variable", "LG2", "Static", "Short"),
        ("Q_T", "EXPLOITATION_TOITURE", "Variable", "LG2", "Static", "Short"),
        ("S", "NEIGE", "Variable", "LG3", "Static", "Short"),
    ]
    for name, desc in zip(_WIND_CASE_NAMES, _WIND_CASE_DESCRIPTIONS):
        cases.append((name, desc, "Variable", "LG5", "Static", "Short"))
    return cases


def _default_load_combinations() -> list[tuple]:
    # Name, National standard, variable companion case (besides Pp/G/Q + wind)
    specs = [
        ("ELU_T", "EN-ULS (STR/GEO) Set B", "Q_T"),
        ("ELU_W", "EN-ULS (STR/GEO) Set B", "S"),
        ("ELS_W", "EN-SLS Characteristic", "S"),
        ("ELS_T", "EN-SLS Characteristic", "Q_T"),
    ]
    combos = []
    for name, standard, companion in specs:
        cases = ["Pp", "G", "Q", companion] + _WIND_CASE_NAMES
        combos.append((name, standard, cases))
    return combos


def _write_fallback_load_groups(wb) -> None:
    ws = wb.create_sheet("StructuralLoadGroup")
    _write_header(ws, ["Name", "Load group type", "Relation", "Load type", "Id"])
    for name, gtype, relation, ltype in _DEFAULT_LOAD_GROUPS:
        ws.append([name, gtype, relation, ltype, _stable_load_uuid(name)])


def _write_fallback_load_cases(wb) -> None:
    ws = wb.create_sheet("StructuralLoadCase")
    _write_header(ws, ["Name", "Description", "Action type", "Load group",
                       "Load type", "Duration", "Id"])
    for name, desc, action, group, ltype, duration in _default_load_cases():
        ws.append([name, desc, action, group, ltype, duration, _stable_load_uuid(name)])


def _write_fallback_load_combinations(wb) -> None:
    ws = wb.create_sheet("StructuralLoadCombination")
    header = ["Name", "Description", "Category", "National standard", "Type"]
    for i in range(1, SAF_LOAD_COMBINATION_SLOTS + 1):
        header += [f"Load Factor {i}", f"Multiplier {i}", f"Load Case name {i}"]
    header.append("Id")
    _write_header(ws, header)
    for name, standard, cases in _default_load_combinations():
        row = [name, name, "According National Standard", standard, ""]
        for case_name in cases[:SAF_LOAD_COMBINATION_SLOTS]:
            row += [1, 1, case_name]
        for _ in range(SAF_LOAD_COMBINATION_SLOTS - len(cases)):
            row += ["", "", ""]
        row.append(_stable_load_uuid(name))
        ws.append(row)


def _copy_load_sheets_from_template(wb, template_path: Path | None) -> set[str]:
    """Copy the load sheets verbatim from templateSCIA.xlsx, refreshing the Id
    column with a new GUID. Returns the set of sheet names successfully copied;
    anything not returned is filled by the baked-in fallback instead."""
    copied: set[str] = set()
    if not template_path or not Path(template_path).exists():
        return copied
    try:
        src = load_workbook(template_path, read_only=True, data_only=True)
    except Exception:
        return copied
    try:
        for sheet_name in SAF_DEFAULT_LOAD_SHEETS:
            if sheet_name not in src.sheetnames:
                continue
            rows = [
                list(r) for r in src[sheet_name].iter_rows(values_only=True)
                if any(c is not None and str(c).strip() for c in r)
            ]
            if len(rows) < 2:  # header only / empty -> let the fallback handle it
                continue
            header = ["" if c is None else c for c in rows[0]]
            ws = wb.create_sheet(sheet_name)
            _write_header(ws, header)
            for data_row in rows[1:]:
                values = ["" if c is None else c for c in data_row]
                values = (values + [""] * len(header))[:len(header)]
                # Keep the template's Id (last column) so the GUID is stable
                # across exports; only fabricate one if the template left it blank.
                if not str(values[-1]).strip():
                    values[-1] = _stable_load_uuid(str(values[0]))
                ws.append(values)
            copied.add(sheet_name)
    except Exception:
        return copied
    finally:
        src.close()
    return copied


def _write_default_load_model(wb, template_path: Path | None) -> None:
    """Write StructuralLoadGroup / LoadCase / LoadCombination into the SAF.

    Prefers the live templateSCIA.xlsx so the user's Excel edits flow through;
    falls back per-sheet to the baked-in constants so the export never breaks
    when the template is absent or unreadable.
    """
    copied = _copy_load_sheets_from_template(wb, template_path)
    if "StructuralLoadGroup" not in copied:
        _write_fallback_load_groups(wb)
    if "StructuralLoadCase" not in copied:
        _write_fallback_load_cases(wb)
    if "StructuralLoadCombination" not in copied:
        _write_fallback_load_combinations(wb)


def write_saf(path: Path, graph: Graph, project_name: str,
              sections: dict[str, ProfileSpec],
              ignored_objects: str = "",
              ignored_groups: str = "",
              load_distribution_panels: list[LoadDistributionPanel] | None = None,
              include_load_model: bool = False) -> None:
    # include_load_model: seed the default load groups/cases/combinations. Use
    # True ONLY for a fresh import (new project); leave False for an .esa update
    # so SCIA does not delete/recreate the load model already in the project.
    wb = Workbook()
    wb.remove(wb.active)
    now = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    load_distribution_panels = load_distribution_panels or []
    load_panel_node_names: dict[str, list[str]] = {}

    def load_panel_node_key(point: tuple[float, float, float]) -> tuple[int, int, int]:
        return tuple(
            int(round(float(coord) / COORD_OUTPUT_GRID_MM))
            for coord in point
        )

    # Project ---------------------------------------------------------------
    ws = wb.create_sheet("Project")
    _write_header(ws, ["Name", "Description", "Project nr", "Created",
                        "Last update", "Project type", "Project kind",
                        "Building type", "Status", "Location", "Id"])
    ws.append([project_name, "Converted from IFC SFRAME / FRM contours",
               "", now, now, "", "", "", "Planning", "", _new_uuid()])

    # Model -----------------------------------------------------------------
    ws = wb.create_sheet("model")
    _write_header(ws, ["Name", "Description", "Discipline", "Level of detail",
                        "Status", "Owner", "Revision number", "Created",
                        "Last update", "Source type", "Source application",
                        "SAF Version", "Source company",
                        "Global coordinate system", "LCS of cross-section",
                        "System of units", "National code", "Ignored objects",
                        "Ignored groups", "Id"])
    ws.append([project_name, "IFC contour -> cold-formed C frame",
               "Load-bearing structure", "Analysis", "Planning", "", "1",
               now, now, "Converter", "ifc_to_scia_saf.py", SAF_VERSION, "",
               "Z vertical", "ZYX", "Metric", SAF_NATIONAL_CODE,
               ignored_objects, ignored_groups, _new_uuid()])

    # Material --------------------------------------------------------------
    ws = wb.create_sheet("StructuralMaterial")
    _write_header(ws, ["Name", "Type", "Subtype", "Quality",
                        "Unit mass [kg/m3]", "E modulus [MPa]",
                        "G modulus [MPa]", "Poisson Coefficient",
                        "Thermal expansion [1/K]", "Design properties", "Id"])
    ws.append([MATERIAL_NAME, "Steel", "", MATERIAL_NAME,
               7850, 210000, 80769, 0.3, 1.2e-5, "", _new_uuid()])

    # Cross-sections --------------------------------------------------------
    ws = wb.create_sheet("StructuralCrossSection")
    _write_header(ws, ["Name", "Material", "Cross-section type", "Profile",
                        "Form code", "Id"])
    for section_name, spec in sorted(
        sections.items(),
        key=_section_output_sort_key,
    ):
        ws.append([section_name, MATERIAL_NAME, SAF_CROSS_SECTION_TYPE,
                   spec.saf_profile(), SAF_FORM_CODE, _new_uuid()])

    # Nodes -----------------------------------------------------------------
    ws = wb.create_sheet("StructuralPointConnection")
    _write_header(ws, ["Name", "Coordinate X [m]", "Coordinate Y [m]",
                        "Coordinate Z [m]", "Id"])
    existing_node_by_coord: dict[tuple[int, int, int], str] = {}
    for name, x, y, z in graph.nodes():
        # Keep the full float64 coordinate. Rounding here can move generated
        # diagonals off the exact lisse axes imported from SCIA IFC.
        existing_node_by_coord.setdefault(load_panel_node_key((x, y, z)), name)
        ws.append([name,
                   float(x / 1000.0),
                   float(y / 1000.0),
                   float(z / 1000.0),
                   _new_uuid()])
    for panel in load_distribution_panels:
        names: list[str] = []
        for index, point in enumerate(panel.points, start=1):
            node_key = load_panel_node_key(point)
            node_name = existing_node_by_coord.get(node_key)
            if node_name:
                names.append(node_name)
                continue
            node_name = f"{panel.name}_N{index}"
            existing_node_by_coord[node_key] = node_name
            names.append(node_name)
            x, y, z = point
            ws.append([
                node_name,
                float(x / 1000.0),
                float(y / 1000.0),
                float(z / 1000.0),
                _new_uuid(),
            ])
        load_panel_node_names[panel.name] = names

    # Members ---------------------------------------------------------------
    ws = wb.create_sheet("StructuralCurveMember")
    _write_header(ws, ["Name", "Cross section", "Nodes", "Segments", "LCS",
                        "LCS Rotation [deg]", "Coordinate X [m]",
                        "Coordinate Y [m]", "Coordinate Z [m]",
                        "System line",
                        "Analysis Y Eccentricity of Beg Node [mm]",
                        "Analysis Z Eccentricity of Beg Node [mm]",
                        "Analysis Y Eccentricity of End Node [mm]",
                        "Analysis Z Eccentricity of End Node [mm]",
                        "Behaviour in analysis", "Layer", "Id"])
    for mb in graph.members():
        ws.append([mb.name, mb.section, f"{mb.n1}; {mb.n2}", "Line",
                   "y by vector", 0.0,
                   float(mb.lcs_y[0]), float(mb.lcs_y[1]), float(mb.lcs_y[2]),
                   "Centre", 0, 0, 0, 0, "Standard",
                   mb.layer, _new_uuid()])

    supports = graph.supports()
    if supports:
        ws = wb.create_sheet("StructuralPointSupport")
        _write_header(ws, [
            "Name", "Type", "Boundary condition", "Node", "Member",
            "Coordinate system", "Origin", "Coordinate definition",
            "Position x [m]",
            "ux", "uy", "uz", "fix", "fiy", "fiz",
            "Stiffness X [MN/m]", "Stiffness Y [MN/m]", "Stiffness Z [MN/m]",
            "Stiffness Fix [MNm/rad]", "Stiffness Fiy [MNm/rad]",
            "Stiffness Fiz [MNm/rad]", "Layer", "Id",
        ])
        for support in supports:
            ws.append([
                support.name, support.support_type, "In node", support.node, "",
                "Global", "", "", "",
                support.ux, support.uy, support.uz,
                support.fix, support.fiy, support.fiz,
                "", "", "", "", "", "", support.layer, _new_uuid(),
            ])

    released_members = [mb for mb in graph.members() if mb.release_ends]
    if released_members:
        ws = wb.create_sheet("RelConnectsStructuralMember")
        _write_header(ws, [
            "Name", "Member", "Position",
            "ux", "uy", "uz", "fix", "fiy", "fiz",
            "Stiffness X [MN/m]", "Stiffness Y [MN/m]", "Stiffness Z [MN/m]",
            "Stiffness Fix [MNm/rad]", "Stiffness Fiy [MNm/rad]",
            "Stiffness Fiz [MNm/rad]", "Parent ID", "Id",
        ])
        for idx, mb in enumerate(released_members, start=1):
            position = "Both" if mb.release_ends == "both" else mb.release_ends.capitalize()
            ws.append([
                f"H{idx}", mb.name, position,
                "Rigid", "Rigid", "Rigid", "Rigid", "Free", "Free",
                "", "", "", "", "", "", "", _new_uuid(),
            ])

    if load_distribution_panels:
        ws = wb.create_sheet("StructuralSurfaceActionDistri")
        _write_header(ws, [
            "Name", "Type", "Nodes", "Edges", "Layer", "LCS Type",
            "Coordinate X [m]", "Coordinate Y [m]", "Coordinate Z [m]",
            "LCS Rotation [deg]", "Distribution to", "Load applied to", "Id",
        ])
        for panel in load_distribution_panels:
            node_names = load_panel_node_names.get(panel.name, [])
            if len(node_names) < 3:
                continue
            edges = "; ".join(["Line"] * len(node_names))
            ws.append([
                panel.name,
                panel.panel_type,
                "; ".join(node_names),
                edges,
                panel.layer,
                "x by vector",
                float(panel.lcs_x[0]),
                float(panel.lcs_x[1]),
                float(panel.lcs_x[2]),
                0.0,
                panel.distribution_to,
                panel.load_applied_to,
                _new_uuid(),
            ])

    # Standard load model is seeded only for a fresh import (see flag above);
    # an update must preserve the load model already in the .esa.
    if include_load_model:
        _write_default_load_model(wb, SAF_TEMPLATE_PATH)

    wb.save(path)


def _xml_elem(parent, tag: str, **attrs):
    elem = ET.SubElement(parent, tag)
    for key, value in attrs.items():
        if value is not None:
            elem.set(key, str(value))
    return elem


_SCIA_XML_DEFAULT_TABLE_IDS = {
    "ProjectData.EP_ProjectData.1": "E23DA7D5-A7DB-42ED-BEC5-4E396B2EE9BA",
    "CrossSection.EP_CssGeometry.1": "B0EB41C5-4567-484F-8816-2636D8AC156A",
    "EP_DSG_Elements.EP_StructNode.1": "34C5EE7F-A95C-4F9D-A7B4-F3D4A5D96306",
    "EP_DSG_Elements.EP_Beam.1": "6B908DCF-20A0-408F-BB52-BE0CC2B6B0A7",
}


def _scia_xml_table_ids(def_template_path: Path | None) -> dict[str, str]:
    table_ids = dict(_SCIA_XML_DEFAULT_TABLE_IDS)
    if def_template_path is None or not Path(def_template_path).exists():
        return table_ids
    try:
        root = ET.parse(def_template_path).getroot()
    except Exception:
        return table_ids
    ns = {"s": "http://www.scia.cz"}
    for def_table in root.findall(".//s:def_table", ns):
        progid = str(def_table.get("progid") or "").strip()
        table_id = str(def_table.get("id") or "").strip()
        if progid in table_ids and table_id:
            table_ids[progid] = table_id
    return table_ids


def write_scia_xml(path: Path, graph: Graph, project_name: str,
                   sections: dict[str, ProfileSpec],
                   def_template_path: Path | None = None,
                   name_prefix: str = "",
                   object_id_start: int = 1) -> None:
    """Write a minimal SCIA XML model containing nodes, cross-sections and
    Member 1D bars. This is intended for delta exports such as generated
    diagonals, where the analytical lines matter more than profile solids.
    """
    path = Path(path)
    table_ids = _scia_xml_table_ids(def_template_path)
    root = ET.Element("project", {"xmlns": "http://www.scia.cz"})
    _xml_elem(root, "def", uri=f"{path.name}.def")

    project_container = _xml_elem(
        root, "container",
        id="{AC021036-C943-4B46-88E4-72CFB9D9391C}",
        t="EP_GraphicDsObjects.EP_BaseDataProjectHeader.1",
    )
    project_table = _xml_elem(
        project_container, "table",
        id=table_ids["ProjectData.EP_ProjectData.1"],
        t="ProjectData.EP_ProjectData.1",
        name="Project",
    )
    h = _xml_elem(project_table, "h")
    for idx, title in enumerate([
        "Licence user", "Organization", "National code", "Version",
        "Structure", "No. of nodes :", "No. of beams :", "No. of slabs :",
        "No. of solids :", "No. of used profiles :", "No. of load cases :",
        "No. of used materials :", "Project",
    ]):
        _xml_elem(h, f"h{idx}", t=title)
    obj = _xml_elem(project_table, "obj", id="1")
    values = ["", "", "EC - EN", "SCIA XML", "8",
              str(len(graph.nodes())), str(len(graph.members())), "0", "0",
              str(len(sections)), "0", "1", project_name]
    for idx, value in enumerate(values):
        _xml_elem(obj, f"p{idx}", v=value)

    section_container = _xml_elem(
        root, "container",
        id="{2127A9B3-36BD-11D4-B337-00104BC3B531}",
        t="CrossSection.EP_CrossSection.1",
    )
    section_table = _xml_elem(
        section_container, "table",
        id=table_ids["CrossSection.EP_CssGeometry.1"],
        t="CrossSection.EP_CssGeometry.1",
        name="Cross-sections",
    )
    h = _xml_elem(section_table, "h")
    for idx, title in enumerate(["Name", "Catalogue ID", "Catalogue item", "Parameters"]):
        _xml_elem(h, f"h{idx}", t=title)
    section_ids: dict[str, int] = {}
    for idx, section_name in enumerate(
        sorted(sections, key=_section_output_sort_key),
        start=object_id_start,
    ):
        section_ids[section_name] = idx
        obj = _xml_elem(section_table, "obj", id=str(idx), nm=section_name)
        _xml_elem(obj, "p0", v=section_name)
        _xml_elem(obj, "p1", v="EP_CssLib.EP_ProfLib_Rolled.1")
        _xml_elem(obj, "p2", v="114")
        _xml_elem(obj, "p3", v="")

    # Layers table: declare every distinct layer that appears on graph
    # members so SCIA Engineer sees them in the project tree. Member->layer
    # assignment is preserved later via the EP_DataLayer assignment rows.
    distinct_layers: list[str] = []
    seen_layers: set[str] = set()
    for mb in graph.members():
        layer_name = (mb.layer or "").strip()
        if not layer_name or layer_name in seen_layers:
            continue
        seen_layers.add(layer_name)
        distinct_layers.append(layer_name)
    if distinct_layers:
        layer_container = _xml_elem(
            root, "container",
            id="{D3885EC4-BAE5-11D4-B3FA-00104BC3B531}",
            t="EP_DSG_Elements.EP_DataLayer.1",
        )
        layer_table = _xml_elem(
            layer_container, "table",
            id=table_ids.get(
                "EP_DSG_Elements.EP_DataLayer.1",
                "F3FFBE2C-75BE-45D5-A121-81782BE58611",
            ),
            t="EP_DSG_Elements.EP_DataLayer.1",
            name="Layers",
        )
        h = _xml_elem(layer_table, "h")
        for idx, title in enumerate(["Name", "Comment"]):
            _xml_elem(h, f"h{idx}", t=title)
        layer_ids: dict[str, int] = {}
        for li, lname in enumerate(distinct_layers, start=object_id_start):
            layer_ids[lname] = li
            obj = _xml_elem(layer_table, "obj", id=str(li), nm=lname)
            _xml_elem(obj, "p0", v=lname)
            _xml_elem(obj, "p1", v="")
    else:
        layer_ids = {}

    node_container = _xml_elem(
        root, "container",
        id="{39A7F468-A0D4-4DFF-8E5C-5843E1807D13}",
        t="EP_DSG_Elements.EP_StructNode.1",
    )
    node_table = _xml_elem(
        node_container, "table",
        id=table_ids["EP_DSG_Elements.EP_StructNode.1"],
        t="EP_DSG_Elements.EP_StructNode.1",
        name="Node",
    )
    h = _xml_elem(node_table, "h")
    for idx, title in enumerate(["Name", "Coord X", "Coord Y", "Coord Z"]):
        _xml_elem(h, f"h{idx}", t=title)
    xml_node_names = {name: f"{name_prefix}{name}" for name, *_rest in graph.nodes()}
    for idx, (name, x, y, z) in enumerate(graph.nodes(), start=object_id_start):
        xml_name = xml_node_names[name]
        obj = _xml_elem(node_table, "obj", id=str(idx), nm=xml_name)
        _xml_elem(obj, "p0", v=xml_name)
        _xml_elem(obj, "p1", v=repr(float(x / 1000.0)))
        _xml_elem(obj, "p2", v=repr(float(y / 1000.0)))
        _xml_elem(obj, "p3", v=repr(float(z / 1000.0)))

    member_container = _xml_elem(
        root, "container",
        id="{ECB5D684-7357-11D4-9F6C-00104BC3B443}",
        t="EP_DSG_Elements.EP_Beam.1",
    )
    member_table = _xml_elem(
        member_container, "table",
        id=table_ids["EP_DSG_Elements.EP_Beam.1"],
        t="EP_DSG_Elements.EP_Beam.1",
        name="Member 1D",
    )
    h = _xml_elem(member_table, "h")
    for idx, title in enumerate([
        "Name", "Beg. node", "End node", "Cross-section", "FEM type",
        "Member system-line at", "ey", "ez", "Table of geometry",
    ]):
        _xml_elem(h, f"h{idx}", t=title)
    node_ids = {name: idx for idx, (name, *_rest) in enumerate(graph.nodes(), start=object_id_start)}
    default_section_id = next(iter(section_ids.values()), object_id_start)
    for idx, mb in enumerate(graph.members(), start=object_id_start):
        section_id = section_ids.get(mb.section, default_section_id)
        member_name = f"{name_prefix}{mb.name}"
        n1_name = xml_node_names.get(mb.n1, mb.n1)
        n2_name = xml_node_names.get(mb.n2, mb.n2)
        obj = _xml_elem(member_table, "obj", id=str(idx), nm=member_name)
        _xml_elem(obj, "p0", v=member_name)
        _xml_elem(obj, "p1", i=node_ids.get(mb.n1, 0), n=n1_name)
        _xml_elem(obj, "p2", i=node_ids.get(mb.n2, 0), n=n2_name)
        _xml_elem(obj, "p3", i=section_id, n=mb.section)
        _xml_elem(obj, "p4", v="0", t="standard")
        _xml_elem(obj, "p5", v="1", t="Centre")
        _xml_elem(obj, "p6", v="0")
        _xml_elem(obj, "p7", v="0")
        geometry = _xml_elem(obj, "p8", t="")
        gh = _xml_elem(geometry, "h")
        _xml_elem(gh, "h1", t="Node")
        _xml_elem(gh, "h2", t="Edge")
        row = _xml_elem(geometry, "row", id="0")
        _xml_elem(row, "p1", i=node_ids.get(mb.n1, 0), n=n1_name)
        _xml_elem(row, "p2", v="0", t="Ligne")
        row = _xml_elem(geometry, "row", id="1")
        _xml_elem(row, "p1", i=node_ids.get(mb.n2, 0), n=n2_name)
        # Experimental: write a p9 ref to the layer so SCIA's import can
        # associate this Member 1D with the layer declared above. The format
        # mirrors p1/p2/p3 which are also <pN i="<id>" n="<name>"/> refs.
        layer_name = (mb.layer or "").strip()
        if layer_name and layer_name in layer_ids:
            _xml_elem(obj, "p9", i=layer_ids[layer_name], n=layer_name)

    tree = ET.ElementTree(root)
    ET.indent(tree, space="   ")
    tree.write(path, encoding="utf-16", xml_declaration=True)

    def_path = path.with_name(f"{path.name}.def")
    if def_template_path is not None and Path(def_template_path).exists():
        def_path.write_bytes(Path(def_template_path).read_bytes())
    else:
        def_root = ET.Element("def_project", {"xmlns": "http://www.scia.cz"})
        ET.ElementTree(def_root).write(def_path, encoding="utf-16", xml_declaration=True)


def _saf_rows(wb, sheet_name: str) -> list[dict[str, object]]:
    if sheet_name not in wb.sheetnames:
        return []
    ws = wb[sheet_name]
    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        return []
    headers = [str(value).strip() if value is not None else "" for value in rows[0]]
    out: list[dict[str, object]] = []
    for row in rows[1:]:
        if not row or not any(value is not None for value in row):
            continue
        out.append({
            header: row[index] if index < len(row) else None
            for index, header in enumerate(headers)
            if header
        })
    return out


def _saf_profile_spec(section_name: str, profile: object) -> ProfileSpec:
    """Parse a SAF profile designation into a ProfileSpec.

    - If the designation is recognised as a C / CD profile (e.g. matches
      ``<H>x<B>x<lip>x<t>``), return a clean spec. The ``designation`` is
      LEFT EMPTY so ``saf_profile()`` regenerates a canonical name from
      H/B/lip/t (avoids double prefix bugs like
      ``C-SWEELCOCD-SWEELCO120x51x16x1.5``).
    - If it can't be parsed cleanly (CS3, RD23, IPE200, foreign libs...),
      fall back to the SCIA-default light-frame C profile
      ``C-SWEELCO89x51x16x1.2`` so the SAF re-import doesn't end up with
      "???" unmapped entries.
    """
    raw = str(profile or section_name or "").strip()
    raw_upper = raw.upper()
    forced_family = "CD" if raw_upper.startswith((
        DOUBLE_LIBRARY_NAME.upper(),
        "CD-SWEELCO",
        f"{LIBRARY_NAME}DC",
        f"{LIBRARY_NAME}CD",
    )) else ""
    designation = raw
    # Strip any combination of "C-SWEELCO" / "CD-SWEELCO" / "DC-SWEELCO"
    # prefixes that may already be present (possibly repeated).
    for _ in range(3):
        for known in (LIBRARY_NAME, "CD-SWEELCO", "DC-SWEELCO"):
            if designation.upper().startswith(known.upper()):
                designation = designation[len(known):]
                break
        else:
            break
    designation = designation.strip()
    # Heuristic: a SWEELCO C profile designation must start with the H
    # value (a digit) after stripping known prefixes. If the residue still
    # starts with a letter (CS3, RD23, IPE200, foreign nomenclatures...),
    # treat as unknown and force the default.
    designation_upper = designation.upper()
    if (
        not designation
        or (
            not designation[0].isdigit()
            and not designation_upper.startswith(("DC-", "CD-", "DC_", "CD_"))
        )
    ):
        return ProfileSpec(
            H=89, B=51, lip=16, t=1.2,
            source=f"SAF default for unknown '{raw}'",
            family="C", designation="",
        )
    spec = _parse_profile_string(
        designation,
        WALL_DEFAULT_B_MM,
        WALL_DEFAULT_LIP_MM,
        WALL_DEFAULT_T_MM,
    )
    if spec is not None:
        family = forced_family or spec.normalized_family()
        # leave designation EMPTY so saf_profile() reconstructs the canonical
        # name (LIBRARY_NAME + H x B x lip x t) on the export side.
        return ProfileSpec(
            H=spec.H, B=spec.B, lip=spec.lip, t=spec.t,
            source="SAF", family=family, designation="",
        )
    # Unknown / unrecognised profile -> default to C89x51x16x1.2
    return ProfileSpec(
        H=89, B=51, lip=16, t=1.2,
        source=f"SAF default for unknown '{raw}'",
        family="C",
        designation="",
    )


def _float_cell(value: object, default: float = 0.0) -> float:
    if value is None:
        return default
    if isinstance(value, str):
        value = value.strip().replace(",", ".")
        if not value:
            return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _saf_member_normal(p1: np.ndarray, p2: np.ndarray, lcs_y: np.ndarray) -> np.ndarray:
    edge = p2 - p1
    edge_len = float(np.linalg.norm(edge))
    if edge_len < 1e-9:
        return np.array([0.0, 0.0, 1.0])
    x_axis = edge / edge_len
    y_axis = np.asarray(lcs_y, dtype=float)
    y_axis = y_axis - float(np.dot(y_axis, x_axis)) * x_axis
    if float(np.linalg.norm(y_axis)) < 1e-9:
        y_axis = np.array([0.0, 0.0, 1.0])
        y_axis = y_axis - float(np.dot(y_axis, x_axis)) * x_axis
        if float(np.linalg.norm(y_axis)) < 1e-9:
            y_axis = np.array([0.0, 1.0, 0.0])
    y_axis = y_axis / float(np.linalg.norm(y_axis))
    return _clean_plane_normal(np.cross(x_axis, y_axis))


def _layer_category(layer: str) -> str:
    layer_u = (layer or "").upper()
    if layer_u.startswith("MUR"):
        return "wall"
    if layer_u in {"PLANCHER", "TOITURE"}:
        return "slab"
    return "wall"


def _layer_panel_family(layer: str) -> str:
    """Return the strict panel family used for same-panel filtering."""
    layer_u = (layer or "").strip().upper()
    if layer_u == LAYER_ROOF:
        return "roof"
    if layer_u == LAYER_FLOOR:
        return "floor"
    if layer_u.startswith("MUR"):
        return "wall"
    return layer_u or "other"


def _is_saf_surface_layer(layer: str) -> bool:
    layer_u = (layer or "").strip().upper()
    return layer_u in {LAYER_ROOF, LAYER_FLOOR, LAYER_FALLBACK, "AUTRES"}


def _normalize_saf_layer_name(layer: object, default: str = LAYER_FALLBACK) -> str:
    raw = str(layer or "").strip()
    if not raw:
        return default
    compact = re.sub(r"[\s.\-]+", "_", raw.strip().upper())
    if "TOIT" in compact or "ROOF" in compact:
        return LAYER_ROOF
    if "PLANCH" in compact or "FLOOR" in compact:
        return LAYER_FLOOR
    if compact in {"MUR_EXT", "MUR_EXTERIEUR", "EXT", "EXTERIEUR", "EXTERIOR_WALL"}:
        return LAYER_EXTERIOR_WALL
    if compact in {"MUR_INT", "MUR_INTERIEUR", "INT", "INTERIEUR", "INTERIOR_WALL"}:
        return LAYER_INTERIOR_WALL
    if "FERME" in compact or "TRUSS" in compact:
        return "FERME"
    return compact or default


def _walk_degree_two_loop(nodes: set[str], edges: list[tuple[int, str, str]]) -> list[str] | None:
    adjacency: dict[str, list[str]] = {node: [] for node in nodes}
    for _, n1, n2 in edges:
        adjacency.setdefault(n1, []).append(n2)
        adjacency.setdefault(n2, []).append(n1)
    if len(nodes) < 3 or any(len(adjacency.get(node, [])) != 2 for node in nodes):
        return None
    start = sorted(nodes)[0]
    order = [start]
    previous = None
    current = start
    for _ in range(len(nodes) + 1):
        neighbours = adjacency[current]
        nxt = neighbours[0] if neighbours[0] != previous else neighbours[1]
        if nxt == start:
            return order if len(order) == len(nodes) else None
        if nxt in order:
            return None
        order.append(nxt)
        previous, current = current, nxt
    return None


def _canonical_plane(normal: np.ndarray, offset: float) -> tuple[np.ndarray, float]:
    normal = _clean_plane_normal(np.asarray(normal, dtype=float))
    for value in normal:
        if abs(float(value)) > 1e-8:
            if value < 0:
                return -normal, -offset
            break
    return normal, offset


def _plane_basis_from_normal(normal: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    normal = _clean_plane_normal(normal)
    ref = np.array([0.0, 0.0, 1.0])
    if abs(float(np.dot(ref, normal))) > 0.9:
        ref = np.array([1.0, 0.0, 0.0])
    u = np.cross(ref, normal)
    u = u / float(np.linalg.norm(u))
    v = np.cross(normal, u)
    v = v / float(np.linalg.norm(v))
    return u, v


def _convex_hull_indices(points_2d: list[tuple[float, float]]) -> list[int]:
    unique: dict[tuple[int, int], int] = {}
    for idx, (x, y) in enumerate(points_2d):
        unique.setdefault((round(x, 3), round(y, 3)), idx)
    ordered = sorted((points_2d[idx][0], points_2d[idx][1], idx) for idx in unique.values())
    if len(ordered) < 3:
        return []

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower: list[tuple[float, float, int]] = []
    for point in ordered:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], point) <= 1e-6:
            lower.pop()
        lower.append(point)
    upper: list[tuple[float, float, int]] = []
    for point in reversed(ordered):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], point) <= 1e-6:
            upper.pop()
        upper.append(point)
    hull = lower[:-1] + upper[:-1]
    return [idx for _, _, idx in hull]


def _fallback_panel_from_edges(
    graph: Graph,
    node_coords: dict[str, np.ndarray],
    edges: list[tuple[int, str, str]],
    layer: str,
    section: str,
    normal_key: tuple[float, float, float],
    counter: int,
    sections: dict[str, ProfileSpec],
    force_rectangle: bool = False,
) -> ElementReport | None:
    normal = np.array(normal_key, dtype=float)
    points: list[np.ndarray] = []
    for _, n1, n2 in edges:
        if n1 in node_coords:
            points.append(node_coords[n1])
        if n2 in node_coords:
            points.append(node_coords[n2])
    if len(points) < 3:
        return None
    if force_rectangle:
        ring = _rect_ring_from_edges(node_coords, edges, normal_key)
        if ring is None:
            return None
    else:
        origin = np.mean(np.asarray(points, dtype=float), axis=0)
        u, v = _plane_basis_from_normal(normal)
        pts_2d = [
            (float(np.dot(p - origin, u)), float(np.dot(p - origin, v)))
            for p in points
        ]
        hull = _convex_hull_indices(pts_2d)
        if len(hull) < 3:
            return None
        ring = [points[index].tolist() for index in hull]
    if _polygon_area_3d([np.asarray(p, dtype=float) for p in ring]) < 1.0:
        return None
    panel_id = f"SAF_{counter}:0"
    label = f"SAF {layer} {section} #{counter}"
    for idx, _, _ in edges:
        mb = graph._members[idx]
        if panel_id not in mb.panel_ids:
            mb.panel_ids = mb.panel_ids + (panel_id,)
            mb.panel_labels = mb.panel_labels + (label,)
    spec = sections.get(section)
    return ElementReport(
        guid=f"SAF_{counter}",
        ifc_type="SAFPlane",
        name=label,
        category=_layer_category(layer),
        profile_section=section,
        profile_saf=spec.saf_profile() if spec else section,
        profile_source=spec.source if spec else "SAF",
        layer=layer,
        rings=[ring],
        skipped=False,
    )


def _rect_ring_from_edges(
    node_coords: dict[str, np.ndarray],
    edges: list[tuple[int, str, str]],
    normal_key: tuple[float, float, float],
) -> list[list[float]] | None:
    """Build a 4-corner rectangle from a closed SCIA bar contour.

    SCIA IFC member exports are bar-only models. In that workflow each closed
    contour represents one rectangular plane, even if the contour has
    intermediate collinear nodes. Use the dominant bar direction as the local
    rectangle axis and return only the four rectangle corners.
    """
    if len(edges) < 4:
        return None
    normal = _clean_plane_normal(np.array(normal_key, dtype=float))
    points_by_key: dict[tuple[float, float, float], np.ndarray] = {}
    direction_bins: list[dict] = []

    for _, n1, n2 in edges:
        p1 = node_coords.get(n1)
        p2 = node_coords.get(n2)
        if p1 is None or p2 is None:
            continue
        for point in (p1, p2):
            key = tuple(round(float(v), 3) for v in point)
            points_by_key.setdefault(key, point)
        axis = np.asarray(p2, dtype=float) - np.asarray(p1, dtype=float)
        axis = axis - float(np.dot(axis, normal)) * normal
        length = float(np.linalg.norm(axis))
        if length < MIN_EDGE_LENGTH_MM:
            continue
        axis = axis / length
        for value in axis:
            if abs(float(value)) > 1e-9:
                if value < 0:
                    axis = -axis
                break
        matched = False
        for bin_item in direction_bins:
            if abs(float(np.dot(axis, bin_item["axis"]))) > 0.985:
                bin_item["weight"] += length
                matched = True
                break
        if not matched:
            direction_bins.append({"axis": axis, "weight": length})

    points = list(points_by_key.values())
    if len(points) < 3:
        return None
    if direction_bins:
        u = max(direction_bins, key=lambda item: item["weight"])["axis"]
    else:
        u, _ = _plane_basis_from_normal(normal)
    u = u - float(np.dot(u, normal)) * normal
    u_norm = float(np.linalg.norm(u))
    if u_norm < 1e-12:
        return None
    u = u / u_norm
    v = np.cross(normal, u)
    v_norm = float(np.linalg.norm(v))
    if v_norm < 1e-12:
        return None
    v = v / v_norm

    origin = np.mean(np.asarray(points, dtype=float), axis=0)
    coords = [
        (float(np.dot(point - origin, u)), float(np.dot(point - origin, v)))
        for point in points
    ]
    u_min = min(c[0] for c in coords)
    u_max = max(c[0] for c in coords)
    v_min = min(c[1] for c in coords)
    v_max = max(c[1] for c in coords)
    width = u_max - u_min
    height = v_max - v_min
    if width < MIN_EDGE_LENGTH_MM or height < MIN_EDGE_LENGTH_MM:
        return None
    if width * height < 1.0:
        return None

    side_tol = max(80.0, min(width, height) * 0.20)
    bottom_len = top_len = left_len = right_len = 0.0
    for _, n1, n2 in edges:
        p1 = node_coords.get(n1)
        p2 = node_coords.get(n2)
        if p1 is None or p2 is None:
            continue
        x1 = float(np.dot(p1 - origin, u))
        y1 = float(np.dot(p1 - origin, v))
        x2 = float(np.dot(p2 - origin, u))
        y2 = float(np.dot(p2 - origin, v))
        dx = abs(x2 - x1)
        dy = abs(y2 - y1)
        if dx < MIN_EDGE_LENGTH_MM and dy < MIN_EDGE_LENGTH_MM:
            continue
        avg_x = (x1 + x2) * 0.5
        avg_y = (y1 + y2) * 0.5
        if dy <= side_tol and dx > MIN_EDGE_LENGTH_MM:
            if abs(avg_y - v_min) <= side_tol:
                bottom_len += dx
            if abs(avg_y - v_max) <= side_tol:
                top_len += dx
        if dx <= side_tol and dy > MIN_EDGE_LENGTH_MM:
            if abs(avg_x - u_min) <= side_tol:
                left_len += dy
            if abs(avg_x - u_max) <= side_tol:
                right_len += dy
    if (
        bottom_len < width * 0.35 or top_len < width * 0.35 or
        left_len < height * 0.35 or right_len < height * 0.35
    ):
        return None

    corners = [
        origin + u * u_min + v * v_min,
        origin + u * u_max + v * v_min,
        origin + u * u_max + v * v_max,
        origin + u * u_min + v * v_max,
    ]
    return [corner.tolist() for corner in corners]


def _cluster_axis_values(values: list[float], tolerance: float) -> list[float]:
    if not values:
        return []
    ordered = sorted(float(value) for value in values)
    clusters: list[list[float]] = [[ordered[0]]]
    for value in ordered[1:]:
        if abs(value - clusters[-1][-1]) <= tolerance:
            clusters[-1].append(value)
        else:
            clusters.append([value])
    return [float(sum(cluster) / len(cluster)) for cluster in clusters]


def _nearest_cluster_value(value: float, clusters: list[float]) -> float:
    return min(clusters, key=lambda item: abs(item - value))


def _covered_interval_edges(
    segments: list[tuple[float, float, int]],
    start: float,
    end: float,
    tolerance: float,
) -> set[int] | None:
    if end <= start:
        return None
    relevant = [
        (max(min(a, b), start), min(max(a, b), end), idx)
        for a, b, idx in segments
        if max(a, b) >= start - tolerance and min(a, b) <= end + tolerance
    ]
    relevant = [
        (a, b, idx) for a, b, idx in relevant
        if b - a > max(MIN_EDGE_LENGTH_MM, tolerance)
    ]
    if not relevant:
        return None
    relevant.sort(key=lambda item: item[0])
    covered_to = start
    used: set[int] = set()
    for a, b, idx in relevant:
        if a > covered_to + tolerance:
            return None
        if b > covered_to:
            covered_to = b
            used.add(idx)
        if covered_to >= end - tolerance:
            return used
    return used if covered_to >= end - tolerance else None


def _rect_rings_from_edges(
    node_coords: dict[str, np.ndarray],
    edges: list[tuple[int, str, str]],
    normal_key: tuple[float, float, float],
    snap_tolerance_mm: float = 80.0,
) -> list[tuple[list[list[float]], set[int]]]:
    """Return minimal closed rectangular cells from a coplanar bar group.

    This is stricter than the fallback rectangle: two separated rectangles in
    the same plane become two panels, and diagonals are ignored because they do
    not lie on an axis-aligned contour side.
    """
    if len(edges) < 4:
        return []
    normal = _clean_plane_normal(np.array(normal_key, dtype=float))
    points: list[np.ndarray] = []
    direction_bins: list[dict] = []
    raw_edges: list[tuple[int, np.ndarray, np.ndarray]] = []
    for idx, n1, n2 in edges:
        p1 = node_coords.get(n1)
        p2 = node_coords.get(n2)
        if p1 is None or p2 is None:
            continue
        raw_edges.append((idx, p1, p2))
        points.extend([p1, p2])
        axis = np.asarray(p2, dtype=float) - np.asarray(p1, dtype=float)
        axis = axis - float(np.dot(axis, normal)) * normal
        length = float(np.linalg.norm(axis))
        if length < MIN_EDGE_LENGTH_MM:
            continue
        axis = axis / length
        for value in axis:
            if abs(float(value)) > 1e-9:
                if value < 0:
                    axis = -axis
                break
        matched = False
        for bin_item in direction_bins:
            if abs(float(np.dot(axis, bin_item["axis"]))) > 0.985:
                bin_item["weight"] += length
                matched = True
                break
        if not matched:
            direction_bins.append({"axis": axis, "weight": length})
    if len(points) < 4 or not direction_bins:
        return []

    u = max(direction_bins, key=lambda item: item["weight"])["axis"]
    u = u - float(np.dot(u, normal)) * normal
    u_norm = float(np.linalg.norm(u))
    if u_norm < 1e-12:
        return []
    u = u / u_norm
    v = np.cross(normal, u)
    v_norm = float(np.linalg.norm(v))
    if v_norm < 1e-12:
        return []
    v = v / v_norm
    origin = np.mean(np.asarray(points, dtype=float), axis=0)

    projected_edges: list[tuple[int, float, float, float, float]] = []
    values_x: list[float] = []
    values_y: list[float] = []
    for idx, p1, p2 in raw_edges:
        a = p1 - origin
        b = p2 - origin
        x1, y1 = float(np.dot(a, u)), float(np.dot(a, v))
        x2, y2 = float(np.dot(b, u)), float(np.dot(b, v))
        projected_edges.append((idx, x1, y1, x2, y2))
        values_x.extend([x1, x2])
        values_y.extend([y1, y2])

    x_levels = _cluster_axis_values(values_x, snap_tolerance_mm)
    y_levels = _cluster_axis_values(values_y, snap_tolerance_mm)
    if len(x_levels) < 2 or len(y_levels) < 2:
        return []

    h_segments: dict[int, list[tuple[float, float, int]]] = {}
    v_segments: dict[int, list[tuple[float, float, int]]] = {}
    for idx, x1, y1, x2, y2 in projected_edges:
        sx1 = _nearest_cluster_value(x1, x_levels)
        sx2 = _nearest_cluster_value(x2, x_levels)
        sy1 = _nearest_cluster_value(y1, y_levels)
        sy2 = _nearest_cluster_value(y2, y_levels)
        if abs(sy1 - sy2) <= snap_tolerance_mm and abs(sx1 - sx2) > snap_tolerance_mm:
            yi = y_levels.index(sy1)
            h_segments.setdefault(yi, []).append((sx1, sx2, idx))
        elif abs(sx1 - sx2) <= snap_tolerance_mm and abs(sy1 - sy2) > snap_tolerance_mm:
            xi = x_levels.index(sx1)
            v_segments.setdefault(xi, []).append((sy1, sy2, idx))

    candidates: list[tuple[float, int, int, int, int, set[int]]] = []
    for xi0 in range(len(x_levels) - 1):
        for xi1 in range(xi0 + 1, len(x_levels)):
            x0, x1 = x_levels[xi0], x_levels[xi1]
            if x1 - x0 < MIN_EDGE_LENGTH_MM:
                continue
            for yi0 in range(len(y_levels) - 1):
                for yi1 in range(yi0 + 1, len(y_levels)):
                    y0, y1 = y_levels[yi0], y_levels[yi1]
                    if y1 - y0 < MIN_EDGE_LENGTH_MM:
                        continue
                    bottom = _covered_interval_edges(
                        h_segments.get(yi0, []), x0, x1, snap_tolerance_mm
                    )
                    top = _covered_interval_edges(
                        h_segments.get(yi1, []), x0, x1, snap_tolerance_mm
                    )
                    left = _covered_interval_edges(
                        v_segments.get(xi0, []), y0, y1, snap_tolerance_mm
                    )
                    right = _covered_interval_edges(
                        v_segments.get(xi1, []), y0, y1, snap_tolerance_mm
                    )
                    if bottom is None or top is None or left is None or right is None:
                        continue
                    used = set().union(bottom, top, left, right)
                    area = (x1 - x0) * (y1 - y0)
                    candidates.append((area, xi0, xi1, yi0, yi1, used))

    accepted: list[tuple[list[list[float]], set[int]]] = []
    occupied_cells: set[tuple[int, int]] = set()
    # Prefer the outer contour of a framed panel. When panel studs/purlins are
    # present, the same bars form many small rectangular grid cells; accepting
    # smallest-first turns those cells into bogus panels in the viewer.
    for _area, xi0, xi1, yi0, yi1, used in sorted(
        candidates,
        key=lambda item: item[0],
        reverse=True,
    ):
        elementary = {
            (xi, yi)
            for xi in range(xi0, xi1)
            for yi in range(yi0, yi1)
        }
        if occupied_cells.intersection(elementary):
            continue
        occupied_cells.update(elementary)
        x0, x1 = x_levels[xi0], x_levels[xi1]
        y0, y1 = y_levels[yi0], y_levels[yi1]
        corners = [
            origin + u * x0 + v * y0,
            origin + u * x1 + v * y0,
            origin + u * x1 + v * y1,
            origin + u * x0 + v * y1,
        ]
        accepted.append(([corner.tolist() for corner in corners], used))
    return accepted


def _rect_components_from_edges(
    node_coords: dict[str, np.ndarray],
    edges: list[tuple[int, str, str]],
    normal_key: tuple[float, float, float],
    endpoint_tolerance_mm: float = 120.0,
) -> list[tuple[list[list[float]], set[int]]]:
    """Split a coplanar SCIA member group into geometrically connected
    rectangular contours.

    SCIA often exports bar endpoints with small offsets at C-profile corners,
    so exact node identity is not reliable. Endpoints within tolerance are
    snapped into the same connectivity node. Each connected component with at
    least four boundary bars becomes one rectangle.
    """
    if len(edges) < 4:
        return []
    clusters: list[dict] = []
    endpoint_cluster: dict[str, int] = {}

    def cluster_for(node_name: str) -> int | None:
        point = node_coords.get(node_name)
        if point is None:
            return None
        for idx, cluster in enumerate(clusters):
            if float(np.linalg.norm(point - cluster["center"])) <= endpoint_tolerance_mm:
                cluster["points"].append(point)
                cluster["center"] = np.mean(np.asarray(cluster["points"], dtype=float), axis=0)
                return idx
        clusters.append({"center": point.copy(), "points": [point]})
        return len(clusters) - 1

    snapped_edges: list[tuple[int, int, tuple[int, str, str]]] = []
    for item in edges:
        edge_index, n1, n2 = item
        if n1 not in endpoint_cluster:
            value = cluster_for(n1)
            if value is not None:
                endpoint_cluster[n1] = value
        if n2 not in endpoint_cluster:
            value = cluster_for(n2)
            if value is not None:
                endpoint_cluster[n2] = value
        c1 = endpoint_cluster.get(n1)
        c2 = endpoint_cluster.get(n2)
        if c1 is None or c2 is None or c1 == c2:
            continue
        snapped_edges.append((c1, c2, item))

    adjacency: dict[int, list[tuple[int, tuple[int, str, str]]]] = {}
    for c1, c2, item in snapped_edges:
        adjacency.setdefault(c1, []).append((c2, item))
        adjacency.setdefault(c2, []).append((c1, item))

    seen_edges: set[int] = set()
    rectangles: list[tuple[list[list[float]], set[int]]] = []
    for c1, c2, item in snapped_edges:
        edge_index = item[0]
        if edge_index in seen_edges:
            continue
        stack = [c1, c2]
        component_edges: list[tuple[int, str, str]] = []
        component_nodes: set[int] = set()
        while stack:
            node = stack.pop()
            if node in component_nodes:
                continue
            component_nodes.add(node)
            for other, edge_item in adjacency.get(node, []):
                idx = edge_item[0]
                if idx not in seen_edges:
                    seen_edges.add(idx)
                    component_edges.append(edge_item)
                if other not in component_nodes:
                    stack.append(other)
        if len(component_edges) < 4 or len(component_nodes) < 4:
            continue
        ring = _rect_ring_from_edges(node_coords, component_edges, normal_key)
        if ring is None:
            continue
        rectangles.append((ring, {idx for idx, _, _ in component_edges}))
    return rectangles


def _fit_plane_normal_for_edges(
    node_coords: dict[str, np.ndarray],
    edges: list[tuple[int, str, str]],
) -> tuple[float, float, float] | None:
    points: list[np.ndarray] = []
    for _, n1, n2 in edges:
        p1 = node_coords.get(n1)
        p2 = node_coords.get(n2)
        if p1 is not None:
            points.append(p1)
        if p2 is not None:
            points.append(p2)
    if len(points) < 4:
        return None
    pts = np.asarray(points, dtype=float)
    centroid = np.mean(pts, axis=0)
    centered = pts - centroid
    try:
        _, singular_values, vh = np.linalg.svd(centered, full_matrices=False)
    except np.linalg.LinAlgError:
        return None
    if len(singular_values) < 3 or singular_values[1] < MIN_EDGE_LENGTH_MM:
        return None
    normal = vh[-1]
    normal_len = float(np.linalg.norm(normal))
    if normal_len < 1e-12:
        return None
    normal = normal / normal_len
    residual = float(np.max(np.abs(centered @ normal)))
    in_plane_span = float(max(singular_values[0], singular_values[1]))
    if residual > max(150.0, 0.08 * in_plane_span):
        return None
    normal = _clean_plane_normal(normal)
    return tuple(float(v) for v in normal)


def _rect_components_from_mixed_normal_edges(
    node_coords: dict[str, np.ndarray],
    edges: list[tuple[int, str, str]],
    endpoint_tolerance_mm: float = 120.0,
) -> list[tuple[list[list[float]], set[int]]]:
    """Detect closed rectangular frames when SCIA exported the side members
    with different local web normals.

    Some SCIA IFC frames have the horizontal bars on the panel plane normal
    and the vertical side bars on another local normal. The normal-key grouping
    above then leaves the frame as visible bars but without a selectable panel.
    This pass works on remaining unassigned edges and fits the plane from the
    whole connected contour.
    """
    if len(edges) < 4:
        return []
    clusters: list[dict] = []
    endpoint_cluster: dict[str, int] = {}

    def cluster_for(node_name: str) -> int | None:
        point = node_coords.get(node_name)
        if point is None:
            return None
        for idx, cluster in enumerate(clusters):
            if float(np.linalg.norm(point - cluster["center"])) <= endpoint_tolerance_mm:
                cluster["points"].append(point)
                cluster["center"] = np.mean(np.asarray(cluster["points"], dtype=float), axis=0)
                return idx
        clusters.append({"center": point.copy(), "points": [point]})
        return len(clusters) - 1

    snapped_edges: list[tuple[int, int, tuple[int, str, str]]] = []
    for item in edges:
        edge_index, n1, n2 = item
        if n1 not in endpoint_cluster:
            value = cluster_for(n1)
            if value is not None:
                endpoint_cluster[n1] = value
        if n2 not in endpoint_cluster:
            value = cluster_for(n2)
            if value is not None:
                endpoint_cluster[n2] = value
        c1 = endpoint_cluster.get(n1)
        c2 = endpoint_cluster.get(n2)
        if c1 is None or c2 is None or c1 == c2:
            continue
        snapped_edges.append((c1, c2, item))

    adjacency: dict[int, list[tuple[int, tuple[int, str, str]]]] = {}
    degree: dict[int, int] = {}
    for c1, c2, item in snapped_edges:
        adjacency.setdefault(c1, []).append((c2, item))
        adjacency.setdefault(c2, []).append((c1, item))
        degree[c1] = degree.get(c1, 0) + 1
        degree[c2] = degree.get(c2, 0) + 1

    seen_edges: set[int] = set()
    rectangles: list[tuple[list[list[float]], set[int]]] = []
    for c1, c2, item in snapped_edges:
        edge_index = item[0]
        if edge_index in seen_edges:
            continue
        stack = [c1, c2]
        component_edges: list[tuple[int, str, str]] = []
        component_nodes: set[int] = set()
        while stack:
            node = stack.pop()
            if node in component_nodes:
                continue
            component_nodes.add(node)
            for other, edge_item in adjacency.get(node, []):
                idx = edge_item[0]
                if idx not in seen_edges:
                    seen_edges.add(idx)
                    component_edges.append(edge_item)
                if other not in component_nodes:
                    stack.append(other)
        if len(component_edges) < 4 or len(component_nodes) < 4:
            continue
        if any(degree.get(node, 0) < 2 for node in component_nodes):
            continue
        normal_key = _fit_plane_normal_for_edges(node_coords, component_edges)
        if normal_key is None:
            continue
        ring = _rect_ring_from_edges(node_coords, component_edges, normal_key)
        if ring is None:
            continue
        rectangles.append((ring, {idx for idx, _, _ in component_edges}))
    return rectangles


def _ring_match_data(ring: list[list[float]] | list[np.ndarray]) -> dict | None:
    pts = [np.asarray(p, dtype=float) for p in ring]
    if len(pts) < 3:
        return None
    area = _polygon_area_3d(pts)
    if area < 1.0:
        return None
    normal = _clean_plane_normal(polygon_normal(pts))
    offset = float(np.dot(normal, np.mean(np.asarray(pts, dtype=float), axis=0)))
    normal, offset = _canonical_plane(normal, offset)
    arr = np.asarray(pts, dtype=float)
    return {
        "normal": normal,
        "offset": offset,
        "area": area,
        "min": arr.min(axis=0),
        "max": arr.max(axis=0),
    }


def _ring_matches_known_geometry(
    ring: list[list[float]] | list[np.ndarray],
    known: list[dict],
    plane_tol_mm: float = 50.0,
    bbox_tol_mm: float = 100.0,
) -> bool:
    data = _ring_match_data(ring)
    if data is None:
        return False
    for item in known:
        if abs(float(np.dot(data["normal"], item["normal"]))) < 0.999:
            continue
        if abs(float(data["offset"] - item["offset"])) > plane_tol_mm:
            continue
        area_tol = max(10_000.0, 0.02 * max(data["area"], item["area"]))
        if abs(float(data["area"] - item["area"])) > area_tol:
            continue
        if float(np.linalg.norm(data["min"] - item["min"])) > bbox_tol_mm:
            continue
        if float(np.linalg.norm(data["max"] - item["max"])) > bbox_tol_mm:
            continue
        return True
    return False


def _dominant_cycle_layer_section(
    graph: Graph,
    used_edges: set[int],
    cycle_normal: np.ndarray,
) -> tuple[str, str]:
    from collections import Counter

    layer_counts = Counter(graph._members[idx].layer for idx in used_edges)
    has_roof_edge = any(
        (graph._members[idx].layer or "").strip().upper() == LAYER_ROOF
        for idx in used_edges
    )
    has_floor_edge = any(
        (graph._members[idx].layer or "").strip().upper() == LAYER_FLOOR
        for idx in used_edges
    )
    if abs(float(cycle_normal[2])) > 0.25 and has_roof_edge:
        layer = LAYER_ROOF
    elif abs(float(cycle_normal[2])) > 0.85 and has_floor_edge:
        layer = LAYER_FLOOR
    else:
        layer = layer_counts.most_common(1)[0][0] if layer_counts else LAYER_FALLBACK

    matching_sections = [
        graph._members[idx].section for idx in used_edges
        if (graph._members[idx].layer or "").strip().upper() == layer
    ]
    section_source = matching_sections or [graph._members[idx].section for idx in used_edges]
    section_counts = Counter(section_source)
    section = section_counts.most_common(1)[0][0] if section_counts else "MIXED"
    return layer, section


def _distance_point_segment_2d(
    point: tuple[float, float],
    a: tuple[float, float],
    b: tuple[float, float],
) -> float:
    px, py = point
    ax, ay = a
    bx, by = b
    dx = bx - ax
    dy = by - ay
    length2 = dx * dx + dy * dy
    if length2 <= 1e-12:
        return float(((px - ax) ** 2 + (py - ay) ** 2) ** 0.5)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / length2))
    qx = ax + t * dx
    qy = ay + t * dy
    return float(((px - qx) ** 2 + (py - qy) ** 2) ** 0.5)


def _ring_nested_and_touching_parent_boundary(
    child_ring: list[list[float]],
    parent_ring: list[list[float]],
    plane_tol_mm: float = 50.0,
    boundary_tol_mm: float = 25.0,
    require_boundary_touch: bool = True,
) -> bool:
    child_data = _ring_match_data(child_ring)
    parent_data = _ring_match_data(parent_ring)
    if child_data is None or parent_data is None:
        return False
    if abs(float(np.dot(child_data["normal"], parent_data["normal"]))) < 0.999:
        return False
    if abs(float(child_data["offset"] - parent_data["offset"])) > plane_tol_mm:
        return False

    normal = parent_data["normal"]
    u, v = _plane_basis_from_normal(normal)
    parent_pts = [np.asarray(p, dtype=float) for p in parent_ring]
    child_pts = [np.asarray(p, dtype=float) for p in child_ring]
    origin = np.mean(np.asarray(parent_pts, dtype=float), axis=0)

    def to_2d(point: np.ndarray) -> tuple[float, float]:
        rel = point - origin
        return float(np.dot(rel, u)), float(np.dot(rel, v))

    parent_2d = [to_2d(point) for point in parent_pts]
    child_2d = [to_2d(point) for point in child_pts]
    if not all(
        _point_in_polygon_2d(point, parent_2d, include_boundary=True)
        for point in child_2d
    ):
        return False
    if not require_boundary_touch:
        return True

    for point in child_2d:
        for idx, a in enumerate(parent_2d):
            b = parent_2d[(idx + 1) % len(parent_2d)]
            if _distance_point_segment_2d(point, a, b) <= boundary_tol_mm:
                return True
    return False


def _remove_panel_id_from_graph(graph: Graph, panel_id: str) -> None:
    for mb in graph._members:
        if panel_id not in mb.panel_ids:
            continue
        kept_ids: list[str] = []
        kept_labels: list[str] = []
        for idx, current_id in enumerate(mb.panel_ids):
            if current_id == panel_id:
                continue
            kept_ids.append(current_id)
            if idx < len(mb.panel_labels):
                kept_labels.append(mb.panel_labels[idx])
            else:
                kept_labels.append(current_id)
        mb.panel_ids = tuple(kept_ids)
        mb.panel_labels = tuple(kept_labels)


def _drop_nested_grid_rectangles(
    graph: Graph,
    reports: list[ElementReport],
    min_grid_area_m2: float = 3.0,
) -> list[ElementReport]:
    """Remove false SAF panels created from generated framing grids.

    When a SAF is exported after studs/purlins were generated, those internal
    members can close large rectangular cells along the side of a real panel.
    They are not DAP panels. Keep small nested rectangles so door/window loops
    are still available as openings for the panel generator.
    """
    remove_ids: set[str] = set()
    void_rings_by_parent: dict[int, list[list[list[float]]]] = {}
    for child in reports:
        child_family = _layer_panel_family(child.layer)
        if (
            (child.ifc_type != "SAFRectangle" and child_family not in {"roof", "floor"})
            or not child.rings
        ):
            continue
        if (child.layer or "").strip().upper() == "FERME":
            continue
        child_data = _ring_match_data(child.rings[0])
        if child_data is None:
            continue
        for parent_index, parent in enumerate(reports):
            if parent is child or not parent.rings:
                continue
            parent_family = _layer_panel_family(parent.layer)
            child_family = _layer_panel_family(child.layer)
            same_family = (
                parent_family == child_family
                or {parent_family, child_family}.issubset({"roof", "floor"})
            )
            if not same_family:
                continue
            is_surface_parent = parent_family in {"roof", "floor"}
            parent_data = _ring_match_data(parent.rings[0])
            if parent_data is None:
                continue
            min_parent_ratio = 1.02 if is_surface_parent else 1.20
            if parent_data["area"] <= child_data["area"] * min_parent_ratio:
                continue
            if (
                child_data["area"] < min_grid_area_m2 * 1_000_000.0
                and not is_surface_parent
            ):
                continue
            if _ring_nested_and_touching_parent_boundary(
                child.rings[0],
                parent.rings[0],
                require_boundary_touch=not is_surface_parent,
            ):
                if is_surface_parent and child_data["area"] <= parent_data["area"] * 0.50:
                    existing = [
                        data for data in (
                            _ring_match_data(ring)
                            for ring in parent.rings[1:]
                        )
                        if data is not None
                    ]
                    if not _ring_matches_known_geometry(child.rings[0], existing):
                        void_rings_by_parent.setdefault(
                            parent_index, []
                        ).append([list(point) for point in child.rings[0]])
                remove_ids.add(f"{child.guid}:0")
                break

    for parent_index, void_rings in void_rings_by_parent.items():
        if 0 <= parent_index < len(reports):
            reports[parent_index].rings.extend(void_rings)

    if not remove_ids:
        return reports
    for panel_id in remove_ids:
        _remove_panel_id_from_graph(graph, panel_id)
    return [report for report in reports if f"{report.guid}:0" not in remove_ids]


def _add_shared_edge_cycle_panels(
    graph: Graph,
    node_coords: dict[str, np.ndarray],
    sections: dict[str, ProfileSpec],
    reports: list[ElementReport],
    counter: int,
) -> int:
    """Add SAF panels whose contour reuses edges already owned by neighbors.

    SCIA SAF can represent one physical bar as the border of two panels
    (wall/roof, wall/ferme, adjacent walls). Earlier passes skip already-owned
    edges, which leaves gables and main roof planes unselectable in Anthony
    Build. This pass scans all chordless closed cycles, skips geometry already
    represented by an existing panel, and lets shared edges carry another
    panel id.
    """
    edges = [(idx, mb.n1, mb.n2) for idx, mb in enumerate(graph._members)]
    if len(edges) < 4:
        return counter
    adjacency: dict[str, set[str]] = {}
    edge_lookup: dict[tuple[str, str], int] = {}
    for idx, n1, n2 in edges:
        adjacency.setdefault(n1, set()).add(n2)
        adjacency.setdefault(n2, set()).add(n1)
        edge_lookup[(n1, n2) if n1 < n2 else (n2, n1)] = idx

    known = [
        data for data in (_ring_match_data(report.rings[0]) for report in reports)
        if data is not None
    ]
    candidates: list[tuple[float, int, tuple[str, ...], set[int], str, str]] = []
    cycles = _simple_cycles_for_edges(edges, max_len=64, max_cycles=10_000)
    for cycle in cycles:
        if len(cycle) < 4:
            continue
        if not _cycle_is_chordless(cycle, adjacency):
            continue
        points = [node_coords[node] for node in cycle if node in node_coords]
        if len(points) != len(cycle):
            continue
        if _cycle_plane_deviation(points) > 25.0:
            continue
        area = _polygon_area_3d(points)
        if area < 50_000.0:
            continue
        if _ring_matches_known_geometry(points, known):
            continue

        used_edges: set[int] = set()
        ok = True
        for idx, n1 in enumerate(cycle):
            n2 = cycle[(idx + 1) % len(cycle)]
            edge_idx = edge_lookup.get((n1, n2) if n1 < n2 else (n2, n1))
            if edge_idx is None:
                ok = False
                break
            used_edges.add(edge_idx)
        if not ok or not used_edges:
            continue

        common_panel_ids: set[str] | None = None
        for edge_idx in used_edges:
            panel_ids = set(graph._members[edge_idx].panel_ids)
            common_panel_ids = (
                panel_ids if common_panel_ids is None
                else common_panel_ids.intersection(panel_ids)
            )
        if common_panel_ids:
            continue

        cycle_normal = _clean_plane_normal(polygon_normal(points))
        layer, section = _dominant_cycle_layer_section(graph, used_edges, cycle_normal)
        if (layer or "").strip().upper() == "FERME":
            continue
        candidates.append((area, len(cycle), cycle, used_edges, layer, section))

    for _area, cycle_len, cycle, used_edges, layer, section in sorted(
        candidates, key=lambda item: (item[0], item[1], item[2])
    ):
        ring = [node_coords[node].tolist() for node in cycle]
        if _ring_matches_known_geometry(ring, known):
            continue
        panel_id = f"SAF_{counter}:0"
        label = f"SAF {layer} shared cycle {cycle_len}-gon #{counter}"
        for edge_idx in used_edges:
            mb = graph._members[edge_idx]
            if panel_id not in mb.panel_ids:
                mb.panel_ids = mb.panel_ids + (panel_id,)
                mb.panel_labels = mb.panel_labels + (label,)
        spec = sections.get(section)
        reports.append(ElementReport(
            guid=f"SAF_{counter}",
            ifc_type="SAFSharedCycle",
            name=label,
            category=_layer_category(layer),
            profile_section=section,
            profile_saf=spec.saf_profile() if spec else section,
            profile_source=spec.source if spec else "SAF",
            layer=layer,
            rings=[ring],
            skipped=False,
        ))
        data = _ring_match_data(ring)
        if data is not None:
            known.append(data)
        counter += 1
    return counter


def _surface_envelope_ring_from_nearby_nodes(
    node_coords: dict[str, np.ndarray],
    edges: list[tuple[int, str, str]],
    normal_key: tuple[float, float, float],
    plane_tolerance_mm: float = 80.0,
) -> list[list[float]] | None:
    normal = _clean_plane_normal(np.array(normal_key, dtype=float))
    edge_points: list[np.ndarray] = []
    for _, n1, n2 in edges:
        p1 = node_coords.get(n1)
        p2 = node_coords.get(n2)
        if p1 is not None:
            edge_points.append(p1)
        if p2 is not None:
            edge_points.append(p2)
    if len(edge_points) < 3:
        return None

    offset = float(np.mean([float(np.dot(normal, p)) for p in edge_points]))
    z_values = [float(point[2]) for point in node_coords.values()]
    z_min = min(z_values)
    z_max = max(z_values)
    z_cut = z_min + 0.20 * max(z_max - z_min, 1.0)

    nearby_by_key: dict[tuple[float, float, float], np.ndarray] = {}
    for point in node_coords.values():
        if float(point[2]) < z_cut:
            continue
        if abs(float(np.dot(normal, point)) - offset) > plane_tolerance_mm:
            continue
        key = tuple(round(float(value), 3) for value in point)
        nearby_by_key.setdefault(key, point)

    nearby = list(nearby_by_key.values())
    if len(nearby) < 3:
        return None
    origin = np.mean(np.asarray(nearby, dtype=float), axis=0)
    u, v = _plane_basis_from_normal(normal)
    pts_2d = [
        (float(np.dot(point - origin, u)), float(np.dot(point - origin, v)))
        for point in nearby
    ]
    hull = _convex_hull_indices(pts_2d)
    if len(hull) < 3:
        return None
    ring = [nearby[index].tolist() for index in hull]
    if _polygon_area_3d([np.asarray(point, dtype=float) for point in ring]) < 1_000_000.0:
        return None
    return ring


def _add_surface_envelope_panel(
    graph: Graph,
    node_coords: dict[str, np.ndarray],
    sections: dict[str, ProfileSpec],
    reports: list[ElementReport],
    edges: list[tuple[int, str, str]],
    layer: str,
    section: str,
    normal_key: tuple[float, float, float],
    counter: int,
    current_rect_areas: list[float],
) -> int:
    layer_u = (layer or "").strip().upper()
    if not _is_saf_surface_layer(layer_u):
        return counter
    normal = _clean_plane_normal(np.array(normal_key, dtype=float))
    nz = abs(float(normal[2]))
    if nz < 0.12:
        return counter

    ring = _surface_envelope_ring_from_nearby_nodes(node_coords, edges, normal_key)
    if ring is None:
        return counter
    area = _polygon_area_3d([np.asarray(point, dtype=float) for point in ring])
    if area < 10_000_000.0:
        return counter
    if current_rect_areas and area <= max(current_rect_areas) * 2.0:
        return counter

    known = [
        data for data in (_ring_match_data(report.rings[0]) for report in reports if report.rings)
        if data is not None
    ]
    if _ring_matches_known_geometry(ring, known, plane_tol_mm=120.0, bbox_tol_mm=250.0):
        return counter

    panel_id = f"SAF_{counter}:0"
    label = f"SAF {LAYER_ROOF} envelope #{counter}"
    for edge_idx, _, _ in edges:
        mb = graph._members[edge_idx]
        if panel_id not in mb.panel_ids:
            mb.panel_ids = mb.panel_ids + (panel_id,)
            mb.panel_labels = mb.panel_labels + (label,)
    spec = sections.get(section)
    reports.append(ElementReport(
        guid=f"SAF_{counter}",
        ifc_type="SAFRoofEnvelope",
        name=label,
        category="slab",
        profile_section=section,
        profile_saf=spec.saf_profile() if spec else section,
        profile_source=spec.source if spec else "SAF",
        layer=LAYER_ROOF,
        rings=[ring],
        skipped=False,
    ))
    return counter + 1


def _infer_saf_element_reports(
    graph: Graph,
    sections: dict[str, ProfileSpec],
    force_rectangles: bool = False,
) -> list[ElementReport]:
    node_coords = {
        name: np.array([x, y, z], dtype=float)
        for name, x, y, z in graph.nodes()
    }
    groups: dict[tuple[str, str, tuple[float, float, float], float], list[tuple[int, str, str]]] = {}
    for index, mb in enumerate(graph._members):
        p1 = node_coords.get(mb.n1)
        p2 = node_coords.get(mb.n2)
        if p1 is None or p2 is None:
            continue
        normal = _clean_plane_normal(np.asarray(mb.plane_normal, dtype=float))
        offset = float(np.dot(normal, p1))
        normal, offset = _canonical_plane(normal, offset)
        # Looser rounding so bars with minor SCIA-side numerical noise still
        # land in the same group. 3-digit normal direction = ~0.06 deg,
        # 1-mm offset precision is well below any physical panel thickness.
        key = (
            mb.layer,
            mb.section,
            tuple(round(float(v), 3) for v in normal),
            round(offset, 0),
        )
        groups.setdefault(key, []).append((index, mb.n1, mb.n2))

    reports: list[ElementReport] = []
    counter = 1
    for (layer, section, normal_key, _offset), edges in groups.items():
        if force_rectangles:
            rects = _rect_components_from_edges(node_coords, edges, normal_key)
            if not rects:
                rects = _rect_rings_from_edges(node_coords, edges, normal_key)
            if not rects and _is_saf_surface_layer(layer) and abs(float(normal_key[2])) > 0.12:
                report = _fallback_panel_from_edges(
                    graph, node_coords, edges, layer, section, normal_key,
                    counter, sections, force_rectangle=False
                )
                if report is not None:
                    reports.append(report)
                    counter += 1
            rect_areas: list[float] = []
            for ring, used_edges in rects:
                area = _polygon_area_3d([np.asarray(p, dtype=float) for p in ring])
                if len(ring) < 3 or area < 1.0:
                    continue
                rect_areas.append(area)
                panel_id = f"SAF_{counter}:0"
                label = f"SAF {layer} {section} #{counter}"
                for idx in used_edges:
                    mb = graph._members[idx]
                    if panel_id not in mb.panel_ids:
                        mb.panel_ids = mb.panel_ids + (panel_id,)
                        mb.panel_labels = mb.panel_labels + (label,)
                spec = sections.get(section)
                reports.append(ElementReport(
                    guid=f"SAF_{counter}",
                    ifc_type="SAFRectangle",
                    name=label,
                    category=_layer_category(layer),
                    profile_section=section,
                    profile_saf=spec.saf_profile() if spec else section,
                    profile_source=spec.source if spec else "SAF",
                    layer=layer,
                    rings=[ring],
                    skipped=False,
                ))
                counter += 1
            counter = _add_surface_envelope_panel(
                graph, node_coords, sections, reports, edges,
                layer, section, normal_key, counter, rect_areas,
            )
            continue
        reports_before = len(reports)
        edge_by_node: dict[str, list[tuple[int, str, str]]] = {}
        for item in edges:
            _, n1, n2 = item
            edge_by_node.setdefault(n1, []).append(item)
            edge_by_node.setdefault(n2, []).append(item)
        seen_edges: set[int] = set()
        for edge_index, n1, n2 in edges:
            if edge_index in seen_edges:
                continue
            stack = [n1, n2]
            comp_nodes: set[str] = set()
            comp_edges: list[tuple[int, str, str]] = []
            while stack:
                node = stack.pop()
                if node in comp_nodes:
                    continue
                comp_nodes.add(node)
                for item in edge_by_node.get(node, []):
                    idx, a, b = item
                    if idx not in seen_edges:
                        seen_edges.add(idx)
                        comp_edges.append(item)
                    other = b if a == node else a
                    if other not in comp_nodes:
                        stack.append(other)
            order = _walk_degree_two_loop(comp_nodes, comp_edges)
            if force_rectangles:
                ring = _rect_ring_from_edges(node_coords, comp_edges, normal_key)
            elif order is not None:
                ring = [node_coords[node].tolist() for node in order if node in node_coords]
            else:
                ring = None
            if ring is None:
                continue
            if len(ring) < 3 or _polygon_area_3d([np.asarray(p, dtype=float) for p in ring]) < 1.0:
                continue
            panel_id = f"SAF_{counter}:0"
            label = f"SAF {layer} {section} #{counter}"
            for idx, _, _ in comp_edges:
                mb = graph._members[idx]
                if panel_id not in mb.panel_ids:
                    mb.panel_ids = mb.panel_ids + (panel_id,)
                    mb.panel_labels = mb.panel_labels + (label,)
            spec = sections.get(section)
            reports.append(ElementReport(
                guid=f"SAF_{counter}",
                ifc_type="SAFLoop",
                name=label,
                category=_layer_category(layer),
                profile_section=section,
                profile_saf=spec.saf_profile() if spec else section,
                profile_source=spec.source if spec else "SAF",
                layer=layer,
                rings=[ring],
                skipped=False,
            ))
            counter += 1
        if len(reports) == reports_before:
            report = _fallback_panel_from_edges(
                graph, node_coords, edges, layer, section, normal_key,
                counter, sections, force_rectangle=force_rectangles
            )
            if report is not None:
                reports.append(report)
                counter += 1
    if force_rectangles:
        remaining: dict[tuple[str, str], list[tuple[int, str, str]]] = {}
        for index, mb in enumerate(graph._members):
            if mb.panel_ids:
                continue
            remaining.setdefault((mb.layer, mb.section), []).append((index, mb.n1, mb.n2))
        for (layer, section), edges in remaining.items():
            rects = _rect_components_from_mixed_normal_edges(node_coords, edges)
            for ring, used_edges in rects:
                if len(ring) < 3 or _polygon_area_3d([np.asarray(p, dtype=float) for p in ring]) < 1.0:
                    continue
                panel_id = f"SAF_{counter}:0"
                label = f"SAF {layer} {section} #{counter}"
                for idx in used_edges:
                    mb = graph._members[idx]
                    if panel_id not in mb.panel_ids:
                        mb.panel_ids = mb.panel_ids + (panel_id,)
                        mb.panel_labels = mb.panel_labels + (label,)
                spec = sections.get(section)
                reports.append(ElementReport(
                    guid=f"SAF_{counter}",
                    ifc_type="SAFRectangle",
                    name=label,
                    category=_layer_category(layer),
                    profile_section=section,
                    profile_saf=spec.saf_profile() if spec else section,
                    profile_source=spec.source if spec else "SAF",
                    layer=layer,
                    rings=[ring],
                    skipped=False,
                ))
                counter += 1

        # Last-pass: scan remaining bars across ALL layers/sections to catch
        # contours whose bars span MULTIPLE sections or layers (e.g. a wall
        # whose top rail uses C140 and verticals use C89). Without this
        # they would be silently dropped because the per-(layer, section)
        # passes never see them together.
        leftover: list[tuple[int, str, str]] = []
        for index, mb in enumerate(graph._members):
            if mb.panel_ids:
                continue
            leftover.append((index, mb.n1, mb.n2))

        # 5th pass: detect ANY closed polygon (triangles, L-shapes,
        # arbitrary n-gons) among the still-unassigned bars. Many SCIA
        # houses have triangular roof gables / sloped roof panels that
        # the rect-only detectors above silently drop.
        if leftover:
            cycles = _simple_cycles_for_edges(leftover)
            edge_lookup = {}
            for idx, n1, n2 in leftover:
                key = (n1, n2) if n1 < n2 else (n2, n1)
                edge_lookup[key] = idx
            for cycle in cycles:
                if len(cycle) < 3:
                    continue
                pts = [node_coords[n].tolist() for n in cycle if n in node_coords]
                if len(pts) != len(cycle):
                    continue
                pts_np = [np.asarray(p, dtype=float) for p in pts]
                if _polygon_area_3d(pts_np) < 1.0:
                    continue
                used_edges_set: set[int] = set()
                ok = True
                for k, n_a in enumerate(cycle):
                    n_b = cycle[(k + 1) % len(cycle)]
                    key = (n_a, n_b) if n_a < n_b else (n_b, n_a)
                    eidx = edge_lookup.get(key)
                    if eidx is None or graph._members[eidx].panel_ids:
                        ok = False
                        break
                    used_edges_set.add(eidx)
                if not ok or not used_edges_set:
                    continue
                from collections import Counter
                layer_counts = Counter(graph._members[idx].layer for idx in used_edges_set)
                section_counts = Counter(graph._members[idx].section for idx in used_edges_set)
                layer = layer_counts.most_common(1)[0][0] if layer_counts else LAYER_FALLBACK
                section = section_counts.most_common(1)[0][0] if section_counts else "MIXED"
                panel_id = f"SAF_{counter}:0"
                label = f"SAF {layer} (cycle {len(cycle)}-gon) #{counter}"
                for idx in used_edges_set:
                    mb = graph._members[idx]
                    if panel_id not in mb.panel_ids:
                        mb.panel_ids = mb.panel_ids + (panel_id,)
                        mb.panel_labels = mb.panel_labels + (label,)
                spec = sections.get(section)
                reports.append(ElementReport(
                    guid=f"SAF_{counter}",
                    ifc_type="SAFClosedPolygon",
                    name=label,
                    category=_layer_category(layer),
                    profile_section=section,
                    profile_saf=spec.saf_profile() if spec else section,
                    profile_source=spec.source if spec else "SAF",
                    layer=layer,
                    rings=[pts],
                    skipped=False,
                ))
                counter += 1
            # Refresh leftover for the next pass (some were consumed)
            leftover = [item for item in leftover
                        if not graph._members[item[0]].panel_ids]

        if leftover:
            mixed_rects = _rect_components_from_mixed_normal_edges(node_coords, leftover)
            for ring, used_edges in mixed_rects:
                if len(ring) < 3 or _polygon_area_3d([np.asarray(p, dtype=float) for p in ring]) < 1.0:
                    continue
                # Pick the dominant layer/section among the bars in this loop.
                from collections import Counter
                layer_counts = Counter(graph._members[idx].layer for idx in used_edges)
                section_counts = Counter(graph._members[idx].section for idx in used_edges)
                layer = layer_counts.most_common(1)[0][0] if layer_counts else LAYER_FALLBACK
                section = section_counts.most_common(1)[0][0] if section_counts else "MIXED"
                panel_id = f"SAF_{counter}:0"
                label = f"SAF {layer} (mixed) #{counter}"
                for idx in used_edges:
                    mb = graph._members[idx]
                    if panel_id not in mb.panel_ids:
                        mb.panel_ids = mb.panel_ids + (panel_id,)
                        mb.panel_labels = mb.panel_labels + (label,)
                spec = sections.get(section)
                reports.append(ElementReport(
                    guid=f"SAF_{counter}",
                    ifc_type="SAFRectangleMixed",
                    name=label,
                    category=_layer_category(layer),
                    profile_section=section,
                    profile_saf=spec.saf_profile() if spec else section,
                    profile_source=spec.source if spec else "SAF",
                    layer=layer,
                    rings=[ring],
                    skipped=False,
                ))
                counter += 1
        counter = _add_shared_edge_cycle_panels(
            graph, node_coords, sections, reports, counter
        )
        reports = _drop_nested_grid_rectangles(graph, reports)
    return reports


def _auto_reclassify_saf_roofs(graph: Graph, reports: list[ElementReport]) -> dict:
    """Recover roof layers from SAF files edited/exported by SCIA.

    SCIA sometimes exports previously distinct roof bars back as PLANCHER or
    leaves only analytical members without the original DAP layer. For the
    Anthony Build workflow, inclined slab-like panels and the highest slab-like
    panels are roofs unless SCIA explicitly kept them as MUR/FERME.
    """
    node_z = [float(z) for _, _, _, z in graph.nodes()]
    if not node_z:
        return {"reclassified": 0, "member_layers": 0}
    z_min = min(node_z)
    z_max = max(node_z)
    z_span = max(z_max - z_min, 1.0)
    top_threshold = z_min + 0.60 * z_span
    reclassified_panel_ids: set[str] = set()
    roof_panel_ids: set[str] = set()
    renamed = 0

    for report in reports:
        if not report.rings or len(report.rings[0]) < 3:
            continue
        current_layer = (report.layer or "").strip().upper()
        panel_id = f"{report.guid}:0"
        if current_layer == LAYER_ROOF:
            roof_panel_ids.add(panel_id)
            continue
        if current_layer == "FERME" or current_layer.startswith("MUR"):
            continue
        if not _is_saf_surface_layer(current_layer):
            continue
        pts = [np.asarray(p, dtype=float) for p in report.rings[0]]
        try:
            normal = _clean_plane_normal(polygon_normal(pts))
        except Exception:
            continue
        nz = abs(float(normal[2]))
        centroid_z = float(np.mean([float(p[2]) for p in pts]))
        # Non-vertical, non-horizontal surfaces are roof slopes. Horizontal
        # slab-like surfaces are roofs only when they sit in the upper part of
        # the model, which catches flat roofs without turning lower floors into
        # roof panels.
        is_inclined_surface = 0.12 < nz < 0.985
        is_high_surface = nz >= 0.12 and centroid_z >= top_threshold
        if not (is_inclined_surface or is_high_surface):
            continue
        old_layer = report.layer
        report.layer = LAYER_ROOF
        report.category = "slab"
        if report.name:
            report.name = str(report.name).replace(old_layer, LAYER_ROOF)
        reclassified_panel_ids.add(panel_id)
        roof_panel_ids.add(panel_id)
        renamed += 1

    if not roof_panel_ids:
        return {"reclassified": 0, "member_layers": 0}

    changed_members = 0
    for mb in graph._members:
        if not roof_panel_ids.intersection(mb.panel_ids):
            continue
        layer_u = (mb.layer or "").strip().upper()
        if layer_u.startswith("MUR") or layer_u == "FERME":
            continue
        if layer_u != LAYER_ROOF:
            mb.layer = LAYER_ROOF
            changed_members += 1
    return {"reclassified": renamed, "member_layers": changed_members}


def read_saf(path: Path) -> ProcessedModel:
    """Read a SAF .xlsx exported from SCIA into the same graph model used by
    the IFC converter. This supports the round trip:
    SCIA -> SAF -> interface -> SAF -> SCIA update.
    """
    wb = load_workbook(path, data_only=True, read_only=True)
    project_rows = _saf_rows(wb, "Project")
    project_name = str(project_rows[0].get("Name") or path.stem) if project_rows else path.stem

    sections: dict[str, ProfileSpec] = {}
    for row in _saf_rows(wb, "StructuralCrossSection"):
        name = str(row.get("Name") or "").strip()
        if not name:
            continue
        sections[name] = _saf_profile_spec(name, row.get("Profile"))

    node_coords: dict[str, np.ndarray] = {}
    for row in _saf_rows(wb, "StructuralPointConnection"):
        name = str(row.get("Name") or "").strip()
        if not name:
            continue
        node_coords[name] = np.array([
            _float_cell(row.get("Coordinate X [m]")) * 1000.0,
            _float_cell(row.get("Coordinate Y [m]")) * 1000.0,
            _float_cell(row.get("Coordinate Z [m]")) * 1000.0,
        ], dtype=float)

    graph = Graph()
    release_by_member: dict[str, str] = {}
    for row in _saf_rows(wb, "RelConnectsStructuralMember"):
        member_name = str(row.get("Member") or "").strip()
        if not member_name:
            continue
        position = str(row.get("Position") or "").strip().lower()
        fiy = str(row.get("fiy") or row.get("phiy") or "").strip().lower()
        fiz = str(row.get("fiz") or row.get("phiz") or "").strip().lower()
        release_position = {
            "begin": "begin",
            "debut": "begin",
            "début": "begin",
            "end": "end",
            "fin": "end",
            "both": "both",
            "les deux": "both",
        }.get(position, "")
        if (
            release_position
            and fiy in {"free", "libre"}
            and fiz in {"free", "libre"}
        ):
            release_by_member[member_name] = release_position

    for row in _saf_rows(wb, "StructuralCurveMember"):
        member_name = str(row.get("Name") or "").strip()
        nodes_text = str(row.get("Nodes") or "")
        names = [part.strip() for part in re.split(r"[;,]", nodes_text) if part.strip()]
        if len(names) < 2:
            continue
        p1 = node_coords.get(names[0])
        p2 = node_coords.get(names[1])
        if p1 is None or p2 is None:
            continue
        section = str(row.get("Cross section") or "").strip()
        if section and section not in sections:
            sections[section] = _saf_profile_spec(section, section)
        lcs_y = np.array([
            _float_cell(row.get("Coordinate X [m]"), 0.0),
            _float_cell(row.get("Coordinate Y [m]"), 1.0),
            _float_cell(row.get("Coordinate Z [m]"), 0.0),
        ], dtype=float)
        if float(np.linalg.norm(lcs_y)) < 1e-9:
            lcs_y = np.array([0.0, 1.0, 0.0])
        else:
            lcs_y = lcs_y / float(np.linalg.norm(lcs_y))
        normal = _saf_member_normal(p1, p2, lcs_y)
        layer = _normalize_saf_layer_name(row.get("Layer"), LAYER_FALLBACK)
        added_name = graph.add_member(
            p1, p2,
            section=section or "SAF_SECTION",
            layer=layer,
            lcs_y=tuple(float(v) for v in lcs_y),
            plane_normal=tuple(float(v) for v in normal),
            release_ends=release_by_member.get(member_name, ""),
            allow_duplicate=True,
        )
        if added_name and member_name and graph._members:
            graph._members[-1].name = member_name

    for row in _saf_rows(wb, "StructuralPointSupport"):
        node_name = str(row.get("Node") or "").strip()
        point = node_coords.get(node_name)
        if not node_name or point is None:
            continue
        ux = str(row.get("ux") or "").strip().lower()
        uy = str(row.get("uy") or "").strip().lower()
        uz = str(row.get("uz") or "").strip().lower()
        fix = str(row.get("fix") or "").strip().lower()
        fiy = str(row.get("fiy") or "").strip().lower()
        fiz = str(row.get("fiz") or "").strip().lower()
        if (
            ux in {"rigid", "rigide"}
            and uy in {"rigid", "rigide"}
            and uz in {"rigid", "rigide"}
            and fix in {"free", "libre"}
            and fiy in {"free", "libre"}
            and fiz in {"free", "libre"}
        ):
            graph.add_point_support(
                graph.add_node(point),
                layer=_normalize_saf_layer_name(row.get("Layer"), LAYER_EXTERIOR_WALL),
            )

    # SAF from SCIA contains the analytical curve members directly. Treat
    # every closed rectangular contour as a separate panel, same as the SCIA
    # IFC member workflow, but without the solid-profile axis offset from IFC.
    elements = _infer_saf_element_reports(graph, sections, force_rectangles=True)
    # Merge inner contours (openings) into their parent panel as void rings
    # so the "Doubler chevetre" tool detects them.
    elements = _merge_inner_contours_as_voids(elements)
    _auto_reclassify_saf_roofs(graph, elements)
    return ProcessedModel(
        model=None,
        graph=graph,
        sections=sections,
        elements=elements,
        project_name=project_name,
        source_mode="saf",
    )


def _merge_inner_contours_as_voids(
    elements: list["ElementReport"],
) -> list["ElementReport"]:
    """Detect contours nested INSIDE larger contours on the same plane and
    promote them to void rings of the parent.

    Two contours are considered nested when:
      - Their best-fit planes are nearly the same (normal angle < 5 deg and
        offset difference < 50 mm).
      - The smaller's centroid lies inside the larger polygon (in-plane).
      - The smaller's area is strictly less than the larger's.

    After merging, the inner panel is removed from the standalone element
    list (it now exists only as ring index >= 1 of its parent), and the
    parent's ``rings`` attribute carries the openings.
    """
    if not elements:
        return elements
    info: list[dict] = []
    for idx, el in enumerate(elements):
        if not el.rings or len(el.rings[0]) < 3:
            info.append(None)
            continue
        pts = [np.asarray(p, dtype=float) for p in el.rings[0]]
        try:
            n = _clean_plane_normal(polygon_normal(pts))
        except Exception:
            info.append(None)
            continue
        offset = float(np.mean([float(np.dot(n, p)) for p in pts]))
        area = _polygon_area_3d(pts)
        centroid = polygon_centroid(pts)
        info.append({
            "idx": idx,
            "pts": pts,
            "normal": n,
            "offset": offset,
            "area": area,
            "centroid": centroid,
        })

    void_assignments: dict[int, list[int]] = {}   # parent_idx -> [inner_idx, ...]
    used_as_void: set[int] = set()
    for i, a in enumerate(info):
        if a is None:
            continue
        best_parent = -1
        best_parent_area = float("inf")
        for j, b in enumerate(info):
            if b is None or i == j:
                continue
            child_family = _layer_panel_family(elements[i].layer)
            parent_family = _layer_panel_family(elements[j].layer)
            if child_family != parent_family:
                continue
            if parent_family in {"roof", "floor"}:
                continue
            if b["area"] <= a["area"] * 1.05:
                continue
            cos = abs(float(np.dot(a["normal"], b["normal"])))
            if cos < 0.95:
                continue
            sign = 1.0 if float(np.dot(a["normal"], b["normal"])) > 0 else -1.0
            offset_b_aligned = sign * b["offset"]
            normal_b_aligned = sign * b["normal"]
            offset_a_relative_to_b = float(np.dot(normal_b_aligned, a["centroid"]))
            if abs(offset_a_relative_to_b - offset_b_aligned) > 50.0:
                continue
            if not _point_in_polygon_3d(a["centroid"], b["pts"], normal_b_aligned):
                continue
            if b["area"] < best_parent_area:
                best_parent = j
                best_parent_area = b["area"]
        if best_parent >= 0:
            void_assignments.setdefault(best_parent, []).append(i)
            used_as_void.add(i)

    for parent_idx, inner_indices in void_assignments.items():
        parent = elements[parent_idx]
        # Sort by area descending so larger voids come first (just for stable ordering)
        inner_indices.sort(key=lambda x: -(info[x]["area"]))
        for inner_idx in inner_indices:
            inner = elements[inner_idx]
            if inner.rings and inner.rings[0]:
                parent.rings.append([list(p) for p in inner.rings[0]])

    if used_as_void:
        return [el for i, el in enumerate(elements) if i not in used_as_void]
    return elements


def _point_in_polygon_3d(point: np.ndarray, polygon: list[np.ndarray],
                          normal: np.ndarray) -> bool:
    """Ray-casting point-in-polygon test for a 3D polygon. Projects to 2D
    using two basis vectors in the polygon plane."""
    if len(polygon) < 3:
        return False
    n = normal / max(float(np.linalg.norm(normal)), 1e-12)
    ref = np.array([1.0, 0.0, 0.0])
    if abs(float(np.dot(ref, n))) > 0.9:
        ref = np.array([0.0, 1.0, 0.0])
    u = np.cross(n, ref); u = u / max(float(np.linalg.norm(u)), 1e-12)
    v = np.cross(n, u); v = v / max(float(np.linalg.norm(v)), 1e-12)
    px = float(np.dot(point, u))
    py = float(np.dot(point, v))
    inside = False
    m = len(polygon)
    for i in range(m):
        a = polygon[i]; b = polygon[(i + 1) % m]
        ax = float(np.dot(a, u)); ay = float(np.dot(a, v))
        bx = float(np.dot(b, u)); by = float(np.dot(b, v))
        if (ay > py) != (by > py):
            x_cross = ax + (py - ay) * (bx - ax) / (by - ay + 1e-15)
            if px < x_cross:
                inside = not inside
    return inside


def _xml_child(obj, index: int):
    for child in list(obj):
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == f"p{index}":
            return child
    return None


def _xml_value(obj, index: int, default: str = "") -> str:
    child = _xml_child(obj, index)
    if child is None:
        return default
    return str(child.get("v") or child.get("n") or child.get("t") or default)


def _xml_ref_name(obj, index: int) -> str:
    child = _xml_child(obj, index)
    if child is None:
        return ""
    return str(child.get("n") or child.get("v") or "")


def _section_name_from_xml_ref(ref: str) -> str:
    name = str(ref or "").strip()
    if " - " in name:
        name = name.split(" - ", 1)[0].strip()
    return name or "XML_SECTION"


def _xml_has_layer(root, ns: dict[str, str], layer_name: str) -> bool:
    target = layer_name.strip().upper()
    for table in root.findall(".//s:table", ns):
        if str(table.get("name") or "") != "Layers":
            continue
        for obj in table.findall("./s:obj", ns):
            name = (_xml_value(obj, 0, obj.get("nm") or "") or "").strip()
            if name.upper() == target:
                return True
    return False


def _canonical_cycle(nodes: list[str]) -> tuple[str, ...]:
    if not nodes:
        return tuple()
    variants: list[tuple[str, ...]] = []
    for seq in (nodes, list(reversed(nodes))):
        for idx in range(len(seq)):
            variants.append(tuple(seq[idx:] + seq[:idx]))
    return min(variants)


def _cycle_is_chordless(cycle: tuple[str, ...], adjacency: dict[str, set[str]]) -> bool:
    count = len(cycle)
    for i, node in enumerate(cycle):
        for j in range(i + 1, count):
            if j == i + 1 or (i == 0 and j == count - 1):
                continue
            if cycle[j] in adjacency.get(node, set()):
                return False
    return True


def _cycle_plane_deviation(points: list[np.ndarray]) -> float:
    pts = np.asarray(points, dtype=float)
    if len(pts) < 3:
        return float("inf")
    centroid = pts.mean(axis=0)
    try:
        _, _, vh = np.linalg.svd(pts - centroid)
    except np.linalg.LinAlgError:
        return float("inf")
    normal = vh[-1]
    distances = np.abs((pts - centroid) @ normal)
    return float(np.max(distances)) if len(distances) else float("inf")


def _simple_cycles_for_edges(
    edges: list[tuple[int, str, str]],
    max_len: int = 64,
    max_cycles: int = 5000,
) -> set[tuple[str, ...]]:
    adjacency: dict[str, set[str]] = {}
    for _, n1, n2 in edges:
        adjacency.setdefault(n1, set()).add(n2)
        adjacency.setdefault(n2, set()).add(n1)

    ordered_nodes = sorted(adjacency)
    node_order = {node: idx for idx, node in enumerate(ordered_nodes)}
    cycles: set[tuple[str, ...]] = set()

    for start in ordered_nodes:
        stack: list[tuple[str, list[str]]] = [(start, [start])]
        while stack:
            node, path = stack.pop()
            for nxt in sorted(adjacency.get(node, ()), reverse=True):
                if nxt == start and len(path) >= 3:
                    cycles.add(_canonical_cycle(path))
                    if len(cycles) >= max_cycles:
                        return cycles
                elif (
                    nxt not in path
                    and node_order.get(nxt, -1) >= node_order[start]
                    and len(path) < max_len
                ):
                    stack.append((nxt, path + [nxt]))
    return cycles


def _infer_xml_closed_contour_reports(
    graph: Graph,
    sections: dict[str, ProfileSpec],
    layer: str = "FERME",
) -> list[ElementReport]:
    node_coords = {
        name: np.array([x, y, z], dtype=float)
        for name, x, y, z in graph.nodes()
    }
    edge_index_by_nodes: dict[tuple[str, str], int] = {}
    edges_by_section: dict[str, list[tuple[int, str, str]]] = {}
    for index, mb in enumerate(graph._members):
        edge_key = (mb.n1, mb.n2) if mb.n1 < mb.n2 else (mb.n2, mb.n1)
        edge_index_by_nodes[edge_key] = index
        edges_by_section.setdefault(mb.section, []).append((index, mb.n1, mb.n2))

    reports: list[ElementReport] = []
    counter = 1
    for section, edges in sorted(edges_by_section.items()):
        adjacency: dict[str, set[str]] = {}
        for _, n1, n2 in edges:
            adjacency.setdefault(n1, set()).add(n2)
            adjacency.setdefault(n2, set()).add(n1)

        cycles = _simple_cycles_for_edges(edges)
        candidates: list[tuple[float, tuple[str, ...], list[int]]] = []
        for cycle in cycles:
            if not _cycle_is_chordless(cycle, adjacency):
                continue
            points = [node_coords[node] for node in cycle if node in node_coords]
            if len(points) != len(cycle):
                continue
            if _cycle_plane_deviation(points) > 5.0:
                continue
            area = _polygon_area_3d(points)
            if area < 1.0:
                continue
            used_edges: list[int] = []
            for idx, n1 in enumerate(cycle):
                n2 = cycle[(idx + 1) % len(cycle)]
                edge_key = (n1, n2) if n1 < n2 else (n2, n1)
                edge_index = edge_index_by_nodes.get(edge_key)
                if edge_index is None:
                    used_edges = []
                    break
                used_edges.append(edge_index)
            if used_edges:
                candidates.append((area, cycle, used_edges))

        for _area, cycle, used_edges in sorted(candidates, key=lambda item: (item[0], len(item[1]), item[1])):
            ring = [node_coords[node].tolist() for node in cycle]
            panel_id = f"XMLFERME_{counter}:0"
            label = f"FERME {section} #{counter}"
            for edge_index in used_edges:
                mb = graph._members[edge_index]
                # NOTE: do NOT overwrite mb.layer here. Each member keeps
                # its original layer (MUR_EXT / PLANCHER / TOITURE / ...);
                # we only ADD the panel-id tag so the cycle can be
                # selected as a truss candidate.
                if panel_id not in mb.panel_ids:
                    mb.panel_ids = mb.panel_ids + (panel_id,)
                    mb.panel_labels = mb.panel_labels + (label,)
            spec = sections.get(section)
            reports.append(ElementReport(
                guid=f"XMLFERME_{counter}",
                ifc_type="SCIAClosedContour",
                name=label,
                category=_layer_category(layer),
                profile_section=section,
                profile_saf=spec.saf_profile() if spec else section,
                profile_source=spec.source if spec else "SCIA XML",
                layer=layer,
                rings=[ring],
                skipped=False,
            ))
            counter += 1
    return reports


def read_scia_xml(path: Path) -> ProcessedModel:
    """Read a SCIA model XML export.

    The SCIA XML "Member 1D" table stores analytical node references directly,
    which avoids the profile-solid axis offsets present in IFC exports.
    """
    path = Path(path)
    root = ET.parse(path).getroot()
    ns = {"s": "http://www.scia.cz"}

    project_name = path.stem
    closed_contour_layer = "FERME" if _xml_has_layer(root, ns, "FERME") else LAYER_FALLBACK
    nodes_mm: dict[str, np.ndarray] = {}
    sections: dict[str, ProfileSpec] = {}
    members_rows: list[object] = []

    for table in root.findall(".//s:table", ns):
        name = str(table.get("name") or "")
        if name == "Project":
            obj = table.find("./s:obj", ns)
            if obj is not None:
                project_name = _xml_value(obj, 12, path.stem) or path.stem
        elif name == "Node":
            for obj in table.findall("./s:obj", ns):
                node_name = _xml_value(obj, 0, obj.get("nm") or "")
                if not node_name:
                    continue
                nodes_mm[node_name] = np.array([
                    _float_cell(_xml_value(obj, 1)) * 1000.0,
                    _float_cell(_xml_value(obj, 2)) * 1000.0,
                    _float_cell(_xml_value(obj, 3)) * 1000.0,
                ], dtype=float)
        elif name == "Cross-sections":
            for obj in table.findall("./s:obj", ns):
                section_name = _xml_value(obj, 0, obj.get("nm") or "")
                section_name = _section_name_from_xml_ref(section_name)
                if section_name:
                    sections[section_name] = _saf_profile_spec(section_name, section_name)
        elif name == "Member 1D":
            members_rows.extend(table.findall("./s:obj", ns))

    if not nodes_mm:
        raise ValueError(f"No Node table found in SCIA XML: {path.name}")
    if not members_rows:
        raise ValueError(f"No Member 1D table found in SCIA XML: {path.name}")

    graph = Graph()
    for obj in members_rows:
        n1 = _xml_ref_name(obj, 1)
        n2 = _xml_ref_name(obj, 2)
        p1 = nodes_mm.get(n1)
        p2 = nodes_mm.get(n2)
        if p1 is None or p2 is None:
            continue
        section = _section_name_from_xml_ref(_xml_ref_name(obj, 3))
        if section and section not in sections:
            sections[section] = _saf_profile_spec(section, section)
        axis = p2 - p1
        axis_len = float(np.linalg.norm(axis))
        if axis_len < MIN_EDGE_LENGTH_MM:
            continue
        axis_dir = axis / axis_len
        lcs_y = np.array([0.0, 0.0, 1.0], dtype=float)
        lcs_y = lcs_y - float(np.dot(lcs_y, axis_dir)) * axis_dir
        if float(np.linalg.norm(lcs_y)) < 1e-9:
            lcs_y = np.array([0.0, 1.0, 0.0], dtype=float)
            lcs_y = lcs_y - float(np.dot(lcs_y, axis_dir)) * axis_dir
        lcs_y = lcs_y / float(np.linalg.norm(lcs_y))
        normal = _saf_member_normal(p1, p2, lcs_y)
        graph.add_member(
            p1, p2,
            section=section or "XML_SECTION",
            layer=LAYER_FALLBACK,
            lcs_y=tuple(float(v) for v in lcs_y),
            plane_normal=tuple(float(v) for v in normal),
        )

    if not graph.members():
        raise ValueError(f"No readable Member 1D bars found in SCIA XML: {path.name}")

    # Detection des panneaux en deux passes complementaires :
    #  1. Rectangles classiques regroupes par (layer, section, plane) ;
    #     conserve les couches d'origine de chaque barre.
    #  2. Cycles fermes additionnels marques FERME pour la generation de
    #     treillis (sans ecraser la couche des barres impliquees).
    elements = _infer_saf_element_reports(graph, sections, force_rectangles=True)
    seen_signatures: set[tuple[tuple[float, float, float], ...]] = set()
    for report in elements:
        if not report.rings:
            continue
        sig = tuple(tuple(round(float(c), 3) for c in p)
                    for p in report.rings[0])
        seen_signatures.add(sig)
    extra = _infer_xml_closed_contour_reports(
        graph, sections, layer=closed_contour_layer,
    )
    for report in extra:
        if not report.rings:
            continue
        sig = tuple(tuple(round(float(c), 3) for c in p)
                    for p in report.rings[0])
        if sig in seen_signatures:
            continue
        seen_signatures.add(sig)
        elements.append(report)
    return ProcessedModel(
        model=None,
        graph=graph,
        sections=sections,
        elements=elements,
        project_name=project_name,
        source_mode="scia_xml",
    )


# ---------------------------------------------------------------------------
# Driver
# ---------------------------------------------------------------------------

def _matches(name: str | None, prefixes: tuple[str, ...]) -> bool:
    if not name:
        return False
    return any(name.startswith(p) for p in prefixes)


def _bpart_names_in_assemblies(model) -> set[str]:
    """Names of IfcBuildingElementPart elements that live inside an
    IfcElementAssembly. When such parts already cover the structural geometry,
    the IfcSlab/IfcWall representation of the same name is the architectural
    surface duplicate and must NOT be processed (avoids overlapping bars)."""
    names: set[str] = set()
    for part in model.by_type("IfcBuildingElementPart"):
        if not part.Name:
            continue
        parent = ifcopenshell.util.element.get_aggregate(part)
        if parent is not None and parent.is_a("IfcElementAssembly"):
            names.add(part.Name)
    return names


def collect_targets(model) -> list[tuple[object, str]]:
    """Return list of (element, category) where category is 'wall' or 'slab'.

    Skips IfcSlab/IfcWall whose name matches an IfcBuildingElementPart inside
    an IfcElementAssembly: that means the same physical panel is already
    represented by structural sub-parts, and processing both would create
    overlapping beams in SCIA.
    """
    assembly_part_names = _bpart_names_in_assemblies(model)
    out: list[tuple[object, str]] = []
    for el in model.by_type("IfcBuildingElementPart"):
        if _matches(el.Name, WALL_ELEMENT_NAME_PREFIXES):
            out.append((el, "wall"))
    for el in model.by_type("IfcSlab"):
        if not _matches(el.Name, SLAB_ELEMENT_NAME_PREFIXES):
            continue
        if el.Name in assembly_part_names:
            continue   # covered by the assembly sub-parts -> skip duplicate
        out.append((el, "slab"))
    for el in model.by_type("IfcBuildingElementPart"):
        if _matches(el.Name, SLAB_ELEMENT_NAME_PREFIXES):
            out.append((el, "slab"))
    return out


def _representation_priority(element) -> int:
    """Higher priority wins when two IFC decompositions cover the same panel."""
    parent = ifcopenshell.util.element.get_aggregate(element)
    if parent is not None and parent.is_a("IfcElementAssembly"):
        return 2
    return 1


def _planes_match(a: list[np.ndarray], b: list[np.ndarray],
                  tolerance_mm: float = MERGE_TOLERANCE_MM) -> bool:
    if len(a) < 3 or len(b) < 3:
        return False
    n_a, off_a = _plane_from_ring(a)
    n_b, off_b = _plane_from_ring(b)
    if abs(float(np.dot(n_a, n_b))) < SNAP_PARALLEL_DOT:
        return False
    return abs(float(np.dot(n_a, np.asarray(b[0], dtype=float))) - off_a) <= tolerance_mm


def _segment_covered_by_segments(
    p1: np.ndarray,
    p2: np.ndarray,
    cover_segments: list[tuple[np.ndarray, np.ndarray]],
    tolerance_mm: float = MERGE_TOLERANCE_MM,
) -> bool:
    edge = np.asarray(p2, dtype=float) - np.asarray(p1, dtype=float)
    length = float(np.linalg.norm(edge))
    if length < MIN_EDGE_LENGTH_MM:
        return True
    direction = edge / length
    intervals: list[tuple[float, float]] = []
    for q1, q2 in cover_segments:
        q1 = np.asarray(q1, dtype=float)
        q2 = np.asarray(q2, dtype=float)
        other = q2 - q1
        other_len = float(np.linalg.norm(other))
        if other_len < MIN_EDGE_LENGTH_MM:
            continue
        if float(np.linalg.norm(np.cross(direction, other / other_len))) > 0.01:
            continue
        for q in (q1, q2):
            rel = q - p1
            perp = rel - float(np.dot(rel, direction)) * direction
            if float(np.linalg.norm(perp)) > tolerance_mm:
                break
        else:
            t1 = float(np.dot(q1 - p1, direction))
            t2 = float(np.dot(q2 - p1, direction))
            start = max(0.0, min(t1, t2))
            end = min(length, max(t1, t2))
            if end - start >= MIN_EDGE_LENGTH_MM:
                intervals.append((start, end))
    if not intervals:
        return False

    intervals.sort()
    covered_start, covered_end = intervals[0]
    if covered_start > tolerance_mm:
        return False
    for start, end in intervals[1:]:
        if start > covered_end + tolerance_mm:
            return False
        covered_end = max(covered_end, end)
        if covered_end >= length - tolerance_mm:
            return True
    return covered_end >= length - tolerance_mm


def _ring_boundary_covered(
    candidate_rings: list[list[np.ndarray]],
    cover_rings_by_element: list[list[list[np.ndarray]]],
    tolerance_mm: float = MERGE_TOLERANCE_MM,
) -> bool:
    if not candidate_rings:
        return False
    for candidate_ring in candidate_rings:
        if len(candidate_ring) < 3:
            continue
        cover_segments: list[tuple[np.ndarray, np.ndarray]] = []
        for cover_rings in cover_rings_by_element:
            for cover_ring in cover_rings:
                if len(cover_ring) < 3:
                    continue
                if not _planes_match(candidate_ring, cover_ring, tolerance_mm):
                    continue
                for i in range(len(cover_ring)):
                    cover_segments.append((
                        np.asarray(cover_ring[i], dtype=float),
                        np.asarray(cover_ring[(i + 1) % len(cover_ring)], dtype=float),
                    ))
        if not cover_segments:
            return False
        for i in range(len(candidate_ring)):
            p1 = np.asarray(candidate_ring[i], dtype=float)
            p2 = np.asarray(candidate_ring[(i + 1) % len(candidate_ring)], dtype=float)
            if not _segment_covered_by_segments(p1, p2, cover_segments, tolerance_mm):
                return False
    return True


def remove_covered_duplicate_panels(
    rings_by_element: dict[int, list[list[np.ndarray]]],
    element_info: dict[int, dict],
    tolerance_mm: float = MERGE_TOLERANCE_MM,
) -> dict:
    """Drop low-priority panels whose boundary is already represented.

    Some exports contain both IfcWall decomposition parts and IfcElementAssembly
    parts for the same framing panel. After extracting mid-surfaces those
    contours can be identical, or one large contour can be covered by several
    assembly panels. Keeping both creates overlapping bars and can confuse the
    topology snap pass.
    """
    removed = 0
    indices = list(rings_by_element.keys())
    priorities = {
        idx: _representation_priority(element_info[idx]["element"])
        for idx in indices
    }
    for idx in indices:
        if idx not in rings_by_element:
            continue
        info = element_info[idx]
        priority = priorities[idx]
        cover: list[list[list[np.ndarray]]] = []
        for other_idx in indices:
            if other_idx == idx or other_idx not in rings_by_element:
                continue
            if element_info[other_idx]["category"] != info["category"]:
                continue
            if (
                _layer_panel_family(element_info[other_idx].get("layer", ""))
                != _layer_panel_family(info.get("layer", ""))
            ):
                continue
            other_priority = priorities[other_idx]
            if other_priority < priority:
                continue
            if other_priority == priority and other_idx > idx:
                continue
            cover.append(rings_by_element[other_idx])
        if cover and _ring_boundary_covered(rings_by_element[idx], cover, tolerance_mm):
            del rings_by_element[idx]
            info["skip_reason"] = "duplicate panel covered by assembly"
            removed += 1
    return {"covered_duplicates": removed}


@dataclass
class ElementReport:
    guid: str
    ifc_type: str
    name: str
    category: str            # 'wall' or 'slab'
    profile_section: str     # section_name in graph
    profile_saf: str         # saf-formatted profile string
    profile_source: str      # which channel found it
    layer: str
    rings: list[list[list[float]]]   # rings in world coords (mm)
    skipped: bool = False


@dataclass
class ProcessedModel:
    model: object
    graph: Graph
    sections: dict[str, ProfileSpec]
    elements: list[ElementReport]
    project_name: str
    source_mode: str = "unknown"

    def stats(self) -> dict:
        return {
            "elements": len(self.elements),
            "skipped": sum(1 for e in self.elements if e.skipped),
            "outer_rings": sum(1 for e in self.elements if e.rings),
            "voids": sum(max(0, len(e.rings) - 1) for e in self.elements),
            "nodes": len(self.graph.nodes()),
            "members": len(self.graph.members()),
            "sections": len(self.sections),
            "source_mode": self.source_mode,
        }


def _point_on_segment_2d(
    point: tuple[float, float],
    a: tuple[float, float],
    b: tuple[float, float],
    tolerance: float = 1e-6,
) -> bool:
    px, py = point
    ax, ay = a
    bx, by = b
    cross = (px - ax) * (by - ay) - (py - ay) * (bx - ax)
    if abs(cross) > tolerance:
        return False
    dot = (px - ax) * (bx - ax) + (py - ay) * (by - ay)
    if dot < -tolerance:
        return False
    length2 = (bx - ax) ** 2 + (by - ay) ** 2
    return dot <= length2 + tolerance


def _point_in_polygon_2d(
    point: tuple[float, float],
    ring: list[tuple[float, float]],
    include_boundary: bool = True,
) -> bool:
    if len(ring) < 3:
        return False
    x, y = point
    inside = False
    j = len(ring) - 1
    for i, pi in enumerate(ring):
        pj = ring[j]
        if include_boundary and _point_on_segment_2d(point, pj, pi):
            return True
        xi, yi = pi
        xj, yj = pj
        if (yi > y) != (yj > y):
            x_intersection = (xj - xi) * (y - yi) / (yj - yi) + xi
            if x < x_intersection:
                inside = not inside
        j = i
    return inside


def _dedupe_sorted_values(values: list[float], tolerance: float = 1e-5) -> list[float]:
    out: list[float] = []
    for value in sorted(float(v) for v in values):
        if not out or abs(value - out[-1]) > tolerance:
            out.append(value)
    return out


def _line_breakpoints_2d(
    ring: list[tuple[float, float]],
    fixed: float,
    vertical: bool,
    tolerance: float = 1e-6,
) -> list[float]:
    values: list[float] = []
    if len(ring) < 2:
        return values
    for i, a in enumerate(ring):
        b = ring[(i + 1) % len(ring)]
        ax, ay = a
        bx, by = b
        ca = ax if vertical else ay
        cb = bx if vertical else by
        va = ay if vertical else ax
        vb = by if vertical else bx
        da = ca - fixed
        db = cb - fixed
        if abs(da) <= tolerance and abs(db) <= tolerance:
            values.extend([va, vb])
            continue
        denom = cb - ca
        if abs(denom) <= tolerance:
            continue
        t = (fixed - ca) / denom
        if -tolerance <= t <= 1.0 + tolerance:
            values.append(va + t * (vb - va))
    return values


def _line_clear_intervals_2d(
    outer: list[tuple[float, float]],
    holes: list[list[tuple[float, float]]],
    fixed: float,
    vertical: bool,
    extra_breaks: list[float] | None = None,
) -> list[tuple[float, float]]:
    breakpoints = _line_breakpoints_2d(outer, fixed, vertical)
    for hole in holes:
        breakpoints.extend(_line_breakpoints_2d(hole, fixed, vertical))
    if extra_breaks:
        breakpoints.extend(extra_breaks)
    values = _dedupe_sorted_values(breakpoints)
    intervals: list[tuple[float, float]] = []
    for start, end in zip(values, values[1:]):
        if end - start < MIN_EDGE_LENGTH_MM:
            continue
        mid = (start + end) * 0.5
        point = (fixed, mid) if vertical else (mid, fixed)
        if not _point_in_polygon_2d(point, outer, include_boundary=True):
            continue
        if any(_point_in_polygon_2d(point, hole, include_boundary=True) for hole in holes):
            continue
        intervals.append((start, end))
    return intervals


def _member_lcs_y_for_generated_bar(
    p1: np.ndarray,
    p2: np.ndarray,
    normal: np.ndarray,
    fallback: np.ndarray,
) -> tuple[float, float, float]:
    axis = np.asarray(p2, dtype=float) - np.asarray(p1, dtype=float)
    axis_len = float(np.linalg.norm(axis))
    if axis_len < MIN_EDGE_LENGTH_MM:
        vec = fallback
    else:
        axis_dir = axis / axis_len
        vec = np.cross(axis_dir, normal)
        if float(np.linalg.norm(vec)) < 1e-9:
            vec = fallback - float(np.dot(fallback, axis_dir)) * axis_dir
    vec_len = float(np.linalg.norm(vec))
    if vec_len < 1e-9:
        vec = np.array([0.0, 0.0, 1.0], dtype=float)
        vec_len = float(np.linalg.norm(vec))
    vec = vec / vec_len
    return tuple(float(v) for v in vec)


def _preferred_lcs_y_for_bar(
    p1: np.ndarray,
    p2: np.ndarray,
    preferred: np.ndarray,
    normal: np.ndarray,
) -> tuple[float, float, float]:
    axis = np.asarray(p2, dtype=float) - np.asarray(p1, dtype=float)
    axis_len = float(np.linalg.norm(axis))
    preferred_vec = np.asarray(preferred, dtype=float)
    if axis_len >= MIN_EDGE_LENGTH_MM:
        axis_dir = axis / axis_len
        preferred_vec = preferred_vec - float(np.dot(preferred_vec, axis_dir)) * axis_dir
    vec_len = float(np.linalg.norm(preferred_vec))
    if vec_len < 1e-9:
        return _member_lcs_y_for_generated_bar(p1, p2, normal, preferred)
    preferred_vec = preferred_vec / vec_len
    return tuple(float(v) for v in preferred_vec)


def _segment_already_covered(
    graph: Graph,
    p1: np.ndarray,
    p2: np.ndarray,
    section: str,
    layer: str,
    tolerance_mm: float = MERGE_TOLERANCE_MM,
) -> bool:
    nodes = {
        name: np.array([x, y, z], dtype=float)
        for name, x, y, z in graph.nodes()
    }
    axis = np.asarray(p2, dtype=float) - np.asarray(p1, dtype=float)
    length = float(np.linalg.norm(axis))
    if length < MIN_EDGE_LENGTH_MM:
        return True
    direction = axis / length
    intervals: list[tuple[float, float]] = []
    for mb in graph.members():
        if mb.section != section or mb.layer != layer:
            continue
        q1 = nodes.get(mb.n1)
        q2 = nodes.get(mb.n2)
        if q1 is None or q2 is None:
            continue
        other = q2 - q1
        other_len = float(np.linalg.norm(other))
        if other_len < MIN_EDGE_LENGTH_MM:
            continue
        other_dir = other / other_len
        if float(np.linalg.norm(np.cross(direction, other_dir))) > 0.01:
            continue
        for point in (q1, q2):
            rel = point - p1
            perp = rel - float(np.dot(rel, direction)) * direction
            if float(np.linalg.norm(perp)) > tolerance_mm:
                break
        else:
            t1 = float(np.dot(q1 - p1, direction))
            t2 = float(np.dot(q2 - p1, direction))
            start = max(0.0, min(t1, t2))
            end = min(length, max(t1, t2))
            if end - start >= MIN_EDGE_LENGTH_MM:
                intervals.append((start, end))
    if not intervals:
        return False
    intervals.sort()
    covered_to = 0.0
    for start, end in intervals:
        if start > covered_to + tolerance_mm:
            return False
        covered_to = max(covered_to, end)
        if covered_to >= length - tolerance_mm:
            return True
    return covered_to >= length - tolerance_mm


def _rebuild_graph_member_index(graph: Graph) -> None:
    graph._members = [
        Member(
            f"B{i + 1}",
            mb.n1,
            mb.n2,
            mb.section,
            mb.layer,
            mb.lcs_y,
            mb.plane_normal,
            mb.panel_ids,
            mb.panel_labels,
            mb.release_ends,
            mb.visual_offset,
        )
        for i, mb in enumerate(graph._members)
    ]
    graph._edge_set = set()
    graph._edge_owner = {}
    for index, mb in enumerate(graph._members):
        edge_key = (mb.n1, mb.n2) if mb.n1 < mb.n2 else (mb.n2, mb.n1)
        graph._edge_set.add(edge_key)
        if edge_key not in graph._edge_owner:
            graph._edge_owner[edge_key] = index


def _member_has_visual_offset(member: Member) -> bool:
    try:
        return float(np.linalg.norm(np.asarray(member.visual_offset, dtype=float))) > 1e-9
    except Exception:
        return False


def _remove_same_layer_covered_members(
    graph: Graph,
    tolerance_mm: float = MERGE_TOLERANCE_MM,
) -> int:
    """Drop short bars fully covered by a longer bar on the same line."""
    nodes = {
        name: np.asarray([x, y, z], dtype=float)
        for name, x, y, z in graph.nodes()
    }
    members = list(graph._members)
    remove_indices: set[int] = set()

    def is_covered(candidate: Member, cover: Member) -> bool:
        if candidate.layer != cover.layer or candidate.section != cover.section:
            return False
        if _member_has_visual_offset(candidate) or _member_has_visual_offset(cover):
            return False
        p1 = nodes.get(candidate.n1)
        p2 = nodes.get(candidate.n2)
        q1 = nodes.get(cover.n1)
        q2 = nodes.get(cover.n2)
        if p1 is None or p2 is None or q1 is None or q2 is None:
            return False
        axis = p2 - p1
        cover_axis = q2 - q1
        length = float(np.linalg.norm(axis))
        cover_length = float(np.linalg.norm(cover_axis))
        if length < MIN_EDGE_LENGTH_MM or cover_length < length + tolerance_mm:
            return False
        direction = axis / length
        cover_direction = cover_axis / cover_length
        if float(np.linalg.norm(np.cross(direction, cover_direction))) > 0.01:
            return False
        t_values = []
        for point in (p1, p2):
            rel = point - q1
            perp = rel - float(np.dot(rel, cover_direction)) * cover_direction
            if float(np.linalg.norm(perp)) > tolerance_mm:
                return False
            t_values.append(float(np.dot(rel, cover_direction)))
        return (
            min(t_values) >= -tolerance_mm and
            max(t_values) <= cover_length + tolerance_mm
        )

    for index, member in enumerate(members):
        if index in remove_indices:
            continue
        for other_index, other in enumerate(members):
            if other_index == index or other_index in remove_indices:
                continue
            if is_covered(member, other):
                remove_indices.add(index)
                break

    if not remove_indices:
        return 0
    graph._members = [
        mb for index, mb in enumerate(graph._members)
        if index not in remove_indices
    ]
    _rebuild_graph_member_index(graph)
    return len(remove_indices)


def remove_priority_overlapping_members(
    graph: Graph,
    tolerance_mm: float = MERGE_TOLERANCE_MM,
) -> dict:
    """Remove same-line overlaps between wall and deck framing.

    At wall/deck intersections SCIA can receive two analytical bars on the
    same physical line: one from the wall panel and one from the roof/floor
    panel. Deck layers are authoritative there, so the duplicated wall portion
    is deleted. If only part of a wall member is covered, the remaining pieces
    are kept.
    """
    covered_short_removed = _remove_same_layer_covered_members(graph, tolerance_mm)
    layer_priority = {
        LAYER_EXTERIOR_WALL: 10,
        LAYER_INTERIOR_WALL: 10,
        LAYER_ROOF: 30,
        LAYER_FLOOR: 30,
    }
    preferred_layers = {LAYER_ROOF, LAYER_FLOOR}
    trim_layers = {LAYER_EXTERIOR_WALL, LAYER_INTERIOR_WALL}
    nodes = {
        name: np.asarray([x, y, z], dtype=float)
        for name, x, y, z in graph.nodes()
    }
    members = list(graph._members)
    remove_indices: set[int] = set()
    replacements: list[tuple[Member, np.ndarray, np.ndarray, str]] = []
    min_keep_length = max(MIN_EDGE_LENGTH_MM, NEAR_STUD_DEDUPE_MM)

    def release_has(existing: str, position: str) -> bool:
        existing = str(existing or "").strip().lower()
        return existing == "both" or existing == position

    def release_for_interval(member: Member, start: float, end: float, length: float) -> str:
        begin = start <= tolerance_mm and release_has(member.release_ends, "begin")
        finish = end >= length - tolerance_mm and release_has(member.release_ends, "end")
        if begin and finish:
            return "both"
        if begin:
            return "begin"
        if finish:
            return "end"
        return ""

    def merged_intervals(intervals: list[tuple[float, float]]) -> list[tuple[float, float]]:
        if not intervals:
            return []
        intervals = sorted(intervals)
        merged = [intervals[0]]
        for start, end in intervals[1:]:
            prev_start, prev_end = merged[-1]
            if start <= prev_end + tolerance_mm:
                merged[-1] = (prev_start, max(prev_end, end))
            else:
                merged.append((start, end))
        return merged

    for lower_index, lower in enumerate(members):
        lower_layer = str(lower.layer or "").strip().upper()
        if lower_layer not in trim_layers:
            continue
        lower_priority = layer_priority.get(lower_layer, 0)
        p1 = nodes.get(lower.n1)
        p2 = nodes.get(lower.n2)
        if p1 is None or p2 is None:
            continue
        axis = p2 - p1
        length = float(np.linalg.norm(axis))
        if length < MIN_EDGE_LENGTH_MM:
            continue
        direction = axis / length
        covered: list[tuple[float, float]] = []
        for higher_index, higher in enumerate(members):
            if higher_index == lower_index:
                continue
            higher_layer = str(higher.layer or "").strip().upper()
            if higher_layer not in preferred_layers:
                continue
            if layer_priority.get(higher_layer, 0) <= lower_priority:
                continue
            q1 = nodes.get(higher.n1)
            q2 = nodes.get(higher.n2)
            if q1 is None or q2 is None:
                continue
            other = q2 - q1
            other_len = float(np.linalg.norm(other))
            if other_len < MIN_EDGE_LENGTH_MM:
                continue
            other_dir = other / other_len
            if float(np.linalg.norm(np.cross(direction, other_dir))) > 0.01:
                continue
            same_line = True
            for point in (q1, q2):
                rel = point - p1
                perp = rel - float(np.dot(rel, direction)) * direction
                if float(np.linalg.norm(perp)) > tolerance_mm:
                    same_line = False
                    break
            if not same_line:
                continue
            t1 = float(np.dot(q1 - p1, direction))
            t2 = float(np.dot(q2 - p1, direction))
            start = max(0.0, min(t1, t2))
            end = min(length, max(t1, t2))
            if end - start >= MIN_EDGE_LENGTH_MM:
                covered.append((start, end))
        covered = merged_intervals(covered)
        if not covered:
            continue
        remaining: list[tuple[float, float]] = []
        cursor = 0.0
        for start, end in covered:
            if start - cursor >= min_keep_length:
                remaining.append((cursor, start))
            cursor = max(cursor, end)
        if length - cursor >= min_keep_length:
            remaining.append((cursor, length))
        remove_indices.add(lower_index)
        for start, end in remaining:
            new_p1 = p1 + direction * start
            new_p2 = p1 + direction * end
            replacements.append((
                lower,
                new_p1,
                new_p2,
                release_for_interval(lower, start, end, length),
            ))

    if not remove_indices:
        return {
            "removed": 0,
            "trimmed": 0,
            "added": 0,
            "covered_short_removed": covered_short_removed,
        }

    graph._members = [
        mb for index, mb in enumerate(graph._members)
        if index not in remove_indices
    ]
    _rebuild_graph_member_index(graph)
    added = 0
    for source, p1, p2, release_ends in replacements:
        if graph.add_member(
            p1,
            p2,
            source.section,
            source.layer,
            lcs_y=source.lcs_y,
            plane_normal=source.plane_normal,
            panel_id=source.panel_ids[0] if source.panel_ids else "",
            panel_label=source.panel_labels[0] if source.panel_labels else "",
            release_ends=release_ends,
            visual_offset=source.visual_offset,
        ):
            added += 1
            member = graph._members[-1]
            member.panel_ids = source.panel_ids
            member.panel_labels = source.panel_labels
    _rebuild_graph_member_index(graph)
    return {
        "removed": len(remove_indices),
        "trimmed": len(replacements),
        "added": added,
        "covered_short_removed": covered_short_removed,
    }


def _add_continuous_generated_segment(
    graph: Graph,
    p1: np.ndarray,
    p2: np.ndarray,
    section: str,
    layer: str,
    lcs_y: tuple[float, float, float],
    plane_normal: tuple[float, float, float],
    panel_id: str,
    panel_label: str,
    tolerance_mm: float = MERGE_TOLERANCE_MM,
) -> int:
    """Replace overlapping collinear pieces with one continuous generated bar.

    Door/window jambs must be one physical member, not bottom/opening/top
    segments. If an opening side already exists, remove the overlapping pieces
    and add one full-height member carrying the same panel ids.
    """
    nodes = {
        name: np.array([x, y, z], dtype=float)
        for name, x, y, z in graph.nodes()
    }
    axis = np.asarray(p2, dtype=float) - np.asarray(p1, dtype=float)
    length = float(np.linalg.norm(axis))
    if length < MIN_EDGE_LENGTH_MM:
        return 0
    direction = axis / length
    overlapping_indices: list[int] = []
    panel_ids: list[str] = []
    panel_labels: list[str] = []

    def remember_panel_labels(member: Member) -> None:
        for idx, current_id in enumerate(member.panel_ids):
            if current_id in panel_ids:
                continue
            panel_ids.append(current_id)
            if idx < len(member.panel_labels):
                panel_labels.append(member.panel_labels[idx])
            else:
                panel_labels.append(current_id)

    for index, mb in enumerate(graph._members):
        if mb.section != section or mb.layer != layer:
            continue
        q1 = nodes.get(mb.n1)
        q2 = nodes.get(mb.n2)
        if q1 is None or q2 is None:
            continue
        other = q2 - q1
        other_len = float(np.linalg.norm(other))
        if other_len < MIN_EDGE_LENGTH_MM:
            continue
        other_dir = other / other_len
        if float(np.linalg.norm(np.cross(direction, other_dir))) > 0.01:
            continue
        for point in (q1, q2):
            rel = point - p1
            perp = rel - float(np.dot(rel, direction)) * direction
            if float(np.linalg.norm(perp)) > tolerance_mm:
                break
        else:
            t1 = float(np.dot(q1 - p1, direction))
            t2 = float(np.dot(q2 - p1, direction))
            start = max(0.0, min(t1, t2))
            end = min(length, max(t1, t2))
            if end - start >= MIN_EDGE_LENGTH_MM:
                overlapping_indices.append(index)
                remember_panel_labels(mb)

    if panel_id and panel_id not in panel_ids:
        panel_ids.append(panel_id)
        panel_labels.append(panel_label or panel_id)

    if overlapping_indices:
        remove_set = set(overlapping_indices)
        graph._members = [
            mb for index, mb in enumerate(graph._members)
            if index not in remove_set
        ]
        _rebuild_graph_member_index(graph)

    added_name = graph.add_member(
        p1,
        p2,
        section,
        layer,
        lcs_y=lcs_y,
        plane_normal=plane_normal,
        panel_id=panel_id,
        panel_label=panel_label,
    )
    if not added_name:
        for mb in graph._members:
            if mb.section != section or mb.layer != layer:
                continue
            q1 = nodes.get(mb.n1)
            q2 = nodes.get(mb.n2)
            if q1 is None or q2 is None:
                continue
            if (
                float(np.linalg.norm(q1 - np.asarray(p1, dtype=float))) <= tolerance_mm and
                float(np.linalg.norm(q2 - np.asarray(p2, dtype=float))) <= tolerance_mm
            ) or (
                float(np.linalg.norm(q1 - np.asarray(p2, dtype=float))) <= tolerance_mm and
                float(np.linalg.norm(q2 - np.asarray(p1, dtype=float))) <= tolerance_mm
            ):
                mb.lcs_y = lcs_y
                mb.plane_normal = plane_normal
                for current_id, current_label in zip(panel_ids, panel_labels):
                    if current_id not in mb.panel_ids:
                        mb.panel_ids = mb.panel_ids + (current_id,)
                        mb.panel_labels = mb.panel_labels + (current_label,)
                break
        return 0

    member = graph._members[-1]
    member.panel_ids = tuple(panel_ids)
    member.panel_labels = tuple(panel_labels)
    return 1


def _framing_axes_for_panel(
    outer_3d: list[np.ndarray],
    normal: np.ndarray,
    layer: str,
    direction: str,
) -> tuple[np.ndarray, np.ndarray] | None:
    """Return (spacing_axis, member_axis) for generated panel members."""
    direction = str(direction or "auto").strip().lower()
    world_z = np.array([0.0, 0.0, 1.0], dtype=float)
    vertical = world_z - float(np.dot(world_z, normal)) * normal
    vertical_norm = float(np.linalg.norm(vertical))
    vertical_axis = vertical / vertical_norm if vertical_norm > 0.25 else None
    if vertical_axis is not None and float(np.dot(vertical_axis, world_z)) < 0.0:
        vertical_axis = -vertical_axis

    points = [np.asarray(point, dtype=float) for point in outer_3d]
    if len(points) < 2:
        return None
    origin = np.mean(np.asarray(points, dtype=float), axis=0)

    def clean_axis(axis: np.ndarray) -> np.ndarray | None:
        axis = np.asarray(axis, dtype=float)
        axis = axis - float(np.dot(axis, normal)) * normal
        nrm = float(np.linalg.norm(axis))
        if nrm < 1e-9:
            return None
        axis = axis / nrm
        for value in axis:
            if abs(float(value)) > 1e-9:
                if value < 0:
                    axis = -axis
                break
        return axis

    def projected_span(axis: np.ndarray) -> float:
        coords = [float(np.dot(point - origin, axis)) for point in points]
        return max(coords) - min(coords)

    # Find the panel length from the real outline: longueur = largest projected
    # dimension, largeur = its perpendicular in the panel plane.
    candidate_axes: list[np.ndarray] = []

    def add_candidate_axis(axis: np.ndarray) -> None:
        clean = clean_axis(axis)
        if clean is None:
            return
        if any(abs(float(np.dot(clean, other))) > 0.985 for other in candidate_axes):
            return
        candidate_axes.append(clean)

    m = len(points)
    for i in range(m):
        a = points[i]
        b = points[(i + 1) % m]
        edge = b - a
        edge = edge - float(np.dot(edge, normal)) * normal
        length = float(np.linalg.norm(edge))
        if length < MIN_EDGE_LENGTH_MM:
            continue
        add_candidate_axis(edge / length)

    long_axis = None
    if not candidate_axes:
        u0, v0 = _plane_basis_from_normal(normal)
        coords = np.asarray([
            [float(np.dot(point - origin, u0)),
             float(np.dot(point - origin, v0))]
            for point in points
        ], dtype=float)
        if len(coords) < 2:
            return None
        centered = coords - coords.mean(axis=0)
        try:
            _u, singular_values, vh = np.linalg.svd(centered, full_matrices=False)
        except np.linalg.LinAlgError:
            return None
        if len(singular_values) < 2 or singular_values[0] < MIN_EDGE_LENGTH_MM:
            return None
        long_2d = vh[0]
        add_candidate_axis(u0 * float(long_2d[0]) + v0 * float(long_2d[1]))
    if candidate_axes:
        long_axis = max(candidate_axes, key=projected_span)
    if long_axis is None:
        return None

    short_axis = np.cross(normal, long_axis)
    short_norm = float(np.linalg.norm(short_axis))
    if short_norm < 1e-9:
        return None
    short_axis = short_axis / short_norm

    layer_key = str(layer or "").strip().upper()

    # Identify the BOTTOM RAIL (lisse basse) = the in-plane perimeter edge
    # with the lowest mean Z and a small vertical component. On facade/gable
    # panels the generated studs must always be perpendicular to this rail;
    # otherwise a pentagonal pignon can make "longueur panneau" follow the
    # inclined roof edge.
    bottom_axis = None
    try:
        best_edge_dir = None
        best_z = float("inf")
        for i in range(m):
            a = points[i]
            b = points[(i + 1) % m]
            edge = b - a
            edge_planar = edge - float(np.dot(edge, normal)) * normal
            edge_len = float(np.linalg.norm(edge_planar))
            if edge_len < MIN_EDGE_LENGTH_MM:
                continue
            vertical_component = abs(float(edge_planar[2])) / edge_len
            if vertical_component > 0.30:
                continue
            mean_z = 0.5 * float(a[2] + b[2])
            if mean_z < best_z:
                best_z = mean_z
                best_edge_dir = edge_planar / edge_len
        if best_edge_dir is not None:
            rail = best_edge_dir
            perp = np.cross(normal, rail)
            nrm = float(np.linalg.norm(perp))
            if nrm > 1e-9:
                bottom_axis = perp / nrm
    except Exception:
        bottom_axis = None

    if layer_key in (LAYER_EXTERIOR_WALL, LAYER_INTERIOR_WALL) and bottom_axis is not None:
        member_axis = bottom_axis
    elif direction == "auto":
        if bottom_axis is not None:
            member_axis = bottom_axis
        elif layer_key in (LAYER_EXTERIOR_WALL, LAYER_INTERIOR_WALL) and vertical_axis is not None:
            member_axis = vertical_axis
        else:
            member_axis = long_axis
    elif direction == "vertical":
        member_axis = vertical_axis if vertical_axis is not None else long_axis
    elif direction == "horizontal":
        if vertical_axis is not None:
            member_axis = np.cross(vertical_axis, normal)
            member_axis = member_axis / float(np.linalg.norm(member_axis))
        else:
            member_axis = long_axis
    elif direction in ("short", "width", "largeur"):
        member_axis = short_axis
    else:
        member_axis = long_axis

    member_axis = member_axis - float(np.dot(member_axis, normal)) * normal
    member_norm = float(np.linalg.norm(member_axis))
    if member_norm < 1e-9:
        return None
    member_axis = member_axis / member_norm
    spacing_axis = np.cross(member_axis, normal)
    spacing_norm = float(np.linalg.norm(spacing_axis))
    if spacing_norm < 1e-9:
        return None
    spacing_axis = spacing_axis / spacing_norm
    return spacing_axis, member_axis


def add_panel_framing(
    graph: Graph,
    elements: list[ElementReport],
    spacing_mm: float = EXTERIOR_WALL_STUD_SPACING_MM,
    disabled_panel_ids: set[str] | None = None,
    panel_ids: Iterable[str] | None = None,
    layers: Iterable[str] | None = None,
    direction: str = "auto",
    add_mid_rail: bool = True,
) -> dict:
    """Add panel members with opening-aware cuts."""
    disabled_panel_ids = disabled_panel_ids or set()
    selected_panel_ids = (
        {str(panel_id).strip() for panel_id in panel_ids if str(panel_id).strip()}
        if panel_ids is not None else None
    )
    source_layers = (
        (
            LAYER_EXTERIOR_WALL,
            LAYER_INTERIOR_WALL,
            LAYER_ROOF,
            LAYER_FLOOR,
        )
        if layers is None else layers
    )
    target_layers = {
        str(layer).strip().upper()
        for layer in source_layers
        if str(layer).strip()
    }
    if spacing_mm <= MIN_EDGE_LENGTH_MM:
        return {"panels": 0, "studs": 0, "rails": 0, "members": 0}
    added_studs = 0
    added_rails = 0
    panels = 0
    for report in elements:
        if report.skipped or not report.rings:
            continue
        layer_key = (report.layer or "").strip().upper()
        panel_id = f"{report.guid}:0"
        if selected_panel_ids is not None:
            if panel_id not in selected_panel_ids:
                continue
        elif layer_key not in target_layers:
            continue
        if panel_id in disabled_panel_ids:
            continue
        outer_3d = [np.asarray(p, dtype=float) for p in report.rings[0]]
        if len(outer_3d) < 3:
            continue
        normal = _clean_plane_normal(polygon_normal(outer_3d))
        axes = _framing_axes_for_panel(outer_3d, normal, report.layer, direction)
        if axes is None:
            continue
        spacing_axis, member_axis = axes
        origin = np.mean(np.asarray(outer_3d, dtype=float), axis=0)

        def to_2d(point: np.ndarray) -> tuple[float, float]:
            rel = np.asarray(point, dtype=float) - origin
            return float(np.dot(rel, spacing_axis)), float(np.dot(rel, member_axis))

        def to_3d(u_value: float, v_value: float) -> np.ndarray:
            return origin + spacing_axis * float(u_value) + member_axis * float(v_value)

        outer = [to_2d(p) for p in outer_3d]
        parent_area = _polygon_area_3d(outer_3d)
        outer_centroid_2d = (
            sum(p[0] for p in outer) / len(outer),
            sum(p[1] for p in outer) / len(outer),
        )
        nested_in_larger_contour = False
        report_family = _layer_panel_family(report.layer)
        for possible_parent in elements:
            if possible_parent is report or possible_parent.skipped or not possible_parent.rings:
                continue
            if _layer_panel_family(possible_parent.layer) != report_family:
                continue
            possible_outer_3d = [
                np.asarray(p, dtype=float) for p in possible_parent.rings[0]
            ]
            if len(possible_outer_3d) < 3:
                continue
            possible_area = _polygon_area_3d(possible_outer_3d)
            if possible_area <= parent_area * 1.05:
                continue
            if not _planes_match(possible_outer_3d, outer_3d, tolerance_mm=MERGE_TOLERANCE_MM):
                continue
            possible_outer_2d = [to_2d(p) for p in possible_outer_3d]
            if _point_in_polygon_2d(
                outer_centroid_2d, possible_outer_2d, include_boundary=False
            ):
                nested_in_larger_contour = True
                break
        if nested_in_larger_contour:
            continue

        holes = [
            [to_2d(np.asarray(p, dtype=float)) for p in ring]
            for ring in report.rings[1:]
            if len(ring) >= 3
        ]
        for child in elements:
            if child is report or child.skipped or not child.rings:
                continue
            if _layer_panel_family(child.layer) != report_family:
                continue
            child_outer_3d = [np.asarray(p, dtype=float) for p in child.rings[0]]
            if len(child_outer_3d) < 3:
                continue
            child_area = _polygon_area_3d(child_outer_3d)
            if child_area < 1.0 or child_area >= parent_area * 0.95:
                continue
            if not _planes_match(outer_3d, child_outer_3d, tolerance_mm=MERGE_TOLERANCE_MM):
                continue
            child_outer = [to_2d(p) for p in child_outer_3d]
            child_centroid = (
                sum(p[0] for p in child_outer) / len(child_outer),
                sum(p[1] for p in child_outer) / len(child_outer),
            )
            if not _point_in_polygon_2d(child_centroid, outer, include_boundary=False):
                continue
            if any(_point_in_polygon_2d(child_centroid, hole, include_boundary=True)
                   for hole in holes):
                continue
            holes.append(child_outer)
        u_values = [p[0] for p in outer]
        v_values = [p[1] for p in outer]
        u_min, u_max = min(u_values), max(u_values)
        v_min, v_max = min(v_values), max(v_values)
        if u_max - u_min < MIN_EDGE_LENGTH_MM or v_max - v_min < MIN_EDGE_LENGTH_MM:
            continue

        deck_layer = layer_key in {LAYER_ROOF, LAYER_FLOOR}
        opening_u_ranges: list[tuple[float, float]] = []
        opening_side_u_values: list[float] = []
        opening_infill_u_values: list[float] = []
        for hole in holes:
            if len(hole) < 3:
                continue
            hole_u_values = [p[0] for p in hole]
            hole_u_min, hole_u_max = min(hole_u_values), max(hole_u_values)
            hole_u_width = hole_u_max - hole_u_min
            if hole_u_width >= MIN_EDGE_LENGTH_MM:
                opening_u_ranges.append((hole_u_min, hole_u_max))
                opening_side_u_values.extend([hole_u_min, hole_u_max])
            if hole_u_width < SMALL_OPENING_JAMB_MAX_WIDTH_MM:
                if hole_u_width >= 2.0 * NEAR_STUD_DEDUPE_MM:
                    opening_infill_u_values.append((hole_u_min + hole_u_max) * 0.5)
            else:
                current_opening_u = hole_u_min + spacing_mm
                while current_opening_u < hole_u_max - MIN_EDGE_LENGTH_MM:
                    opening_infill_u_values.append(float(current_opening_u))
                    current_opening_u += spacing_mm
        opening_side_u_values = _dedupe_sorted_values(opening_side_u_values)
        u_keepout_values = _dedupe_sorted_values([u_min, u_max, *opening_side_u_values])

        def crosses_opening(u_value: float) -> bool:
            margin = max(MIN_EDGE_LENGTH_MM, 1e-5)
            return any(
                start + margin < u_value < end - margin
                for start, end in opening_u_ranges
            )

        def too_close_to_u_keepout(u_value: float) -> bool:
            return any(
                abs(u_value - boundary_u) < NEAR_STUD_DEDUPE_MM
                for boundary_u in u_keepout_values
            )

        stud_u_values: list[float] = []

        def add_stud_u_value(u_value: float, *, allow_opening_infill: bool = False) -> None:
            if u_value <= u_min + NEAR_STUD_DEDUPE_MM:
                return
            if u_value >= u_max - NEAR_STUD_DEDUPE_MM:
                return
            if too_close_to_u_keepout(u_value):
                return
            if not allow_opening_infill and crosses_opening(u_value):
                return
            if any(abs(u_value - existing) < NEAR_STUD_DEDUPE_MM for existing in stud_u_values):
                return
            stud_u_values.append(float(u_value))

        for u_opening in opening_infill_u_values:
            add_stud_u_value(u_opening, allow_opening_infill=True)

        current_u = u_min + spacing_mm
        while current_u < u_max - MIN_EDGE_LENGTH_MM:
            add_stud_u_value(float(current_u))
            current_u += spacing_mm
        stud_u_values = _dedupe_sorted_values(stud_u_values, NEAR_STUD_DEDUPE_MM)

        if not stud_u_values and not opening_side_u_values and not add_mid_rail:
            continue
        panels += 1
        panel_label = f"{layer_key} {report.name or report.guid[:8]} framing"
        plane_normal_tuple = tuple(float(v) for v in normal)
        purlin_release_ends = "both" if layer_key in {LAYER_ROOF, LAYER_FLOOR} else ""

        def opening_horizontal_span(hole: list[tuple[float, float]], side_v: float) -> tuple[float, float, float] | None:
            span_values = _line_breakpoints_2d(hole, side_v, vertical=False)
            if len(span_values) < 2:
                tolerance = max(MIN_EDGE_LENGTH_MM, 10.0)
                span_values = [u for u, v in hole if abs(v - side_v) <= tolerance]
            if len(span_values) < 2:
                return None
            u_start = min(span_values)
            u_end = max(span_values)
            if u_end - u_start < MIN_EDGE_LENGTH_MM:
                return None
            return float(u_start), float(u_end), float(side_v)

        # Add/opening side jambs first. They force a vertical member on both
        # sides of doors/windows, and the C web points away from the opening.
        for hole_index, hole in enumerate(holes):
            if len(hole) < 3:
                continue
            hole_u_values = [p[0] for p in hole]
            hole_v_values = [p[1] for p in hole]
            hole_u_min, hole_u_max = min(hole_u_values), max(hole_u_values)
            hole_v_min, hole_v_max = min(hole_v_values), max(hole_v_values)
            if hole_u_max - hole_u_min < MIN_EDGE_LENGTH_MM:
                continue
            if hole_v_max - hole_v_min < MIN_EDGE_LENGTH_MM:
                continue
            other_holes = [
                other for other_idx, other in enumerate(holes)
                if other_idx != hole_index
            ]
            for u_side, away_vec in (
                (hole_u_min, -spacing_axis),
                (hole_u_max, spacing_axis),
            ):
                intervals = _line_clear_intervals_2d(
                    outer, other_holes, u_side, vertical=True
                )
                for v_start, v_end in intervals:
                    if v_end - v_start < NEAR_STUD_DEDUPE_MM:
                        continue
                    p1 = to_3d(u_side, v_start)
                    p2 = to_3d(u_side, v_end)
                    lcs_y = _preferred_lcs_y_for_bar(p1, p2, away_vec, normal)
                    added_studs += _add_continuous_generated_segment(
                        graph,
                        p1,
                        p2,
                        report.profile_section,
                        report.layer,
                        lcs_y,
                        plane_normal_tuple,
                        panel_id,
                        panel_label,
                    )

            opening_height = hole_v_max - hole_v_min
            side_tolerance = max(10.0, min(80.0, opening_height * 0.03))
            for side_v, preferred_lcs, keep_side in (
                (hole_v_min, member_axis, hole_v_min - v_min > side_tolerance),
                (hole_v_max, -member_axis, v_max - hole_v_max > side_tolerance),
            ):
                if not keep_side:
                    continue
                span = opening_horizontal_span(hole, side_v)
                if span is None:
                    continue
                u_start, u_end, v_value = span
                if u_end - u_start < NEAR_STUD_DEDUPE_MM:
                    continue
                p1 = to_3d(u_start, v_value)
                p2 = to_3d(u_end, v_value)
                lcs_y = _preferred_lcs_y_for_bar(p1, p2, preferred_lcs, normal)
                if graph.add_member(
                    p1,
                    p2,
                    report.profile_section,
                    report.layer,
                    lcs_y=lcs_y,
                    plane_normal=plane_normal_tuple,
                    panel_id=panel_id,
                    panel_label=panel_label,
                    release_ends=purlin_release_ends,
                    allow_duplicate=True,
                ):
                    added_rails += 1

        for u_value in stud_u_values:
            intervals = _line_clear_intervals_2d(outer, holes, u_value, vertical=True)
            for v_start, v_end in intervals:
                if v_end - v_start < NEAR_STUD_DEDUPE_MM:
                    continue
                p1 = to_3d(u_value, v_start)
                p2 = to_3d(u_value, v_end)
                if _segment_already_covered(
                    graph, p1, p2, report.profile_section, report.layer
                ):
                    continue
                lcs_y = _member_lcs_y_for_generated_bar(p1, p2, normal, spacing_axis)
                if graph.add_member(
                    p1, p2, report.profile_section, report.layer,
                    lcs_y=lcs_y,
                    plane_normal=plane_normal_tuple,
                    panel_id=panel_id,
                    panel_label=panel_label,
                    release_ends=purlin_release_ends,
                ):
                    added_studs += 1

        if add_mid_rail:
            mid_v = (v_min + v_max) * 0.5
            horizontal_breaks = [u_min, u_max, *stud_u_values, *opening_side_u_values]
            for hole in holes:
                horizontal_breaks.extend(_line_breakpoints_2d(hole, mid_v, vertical=False))
            intervals = _line_clear_intervals_2d(
                outer, holes, mid_v, vertical=False, extra_breaks=horizontal_breaks
            )
            for u_start, u_end in intervals:
                if u_end - u_start < NEAR_STUD_DEDUPE_MM:
                    continue
                p1 = to_3d(u_start, mid_v)
                p2 = to_3d(u_end, mid_v)
                if _segment_already_covered(
                    graph, p1, p2, report.profile_section, report.layer
                ):
                    continue
                lcs_y = _member_lcs_y_for_generated_bar(p1, p2, normal, member_axis)
                if graph.add_member(
                    p1, p2, report.profile_section, report.layer,
                    lcs_y=lcs_y,
                    plane_normal=plane_normal_tuple,
                    panel_id=panel_id,
                    panel_label=panel_label,
                    release_ends="both",
                ):
                    added_rails += 1

    # Keep generated studs/joists continuous. Only the mid blocking is cut
    # between adjacent members/openings; splitting here would add unwanted
    # joints to the main generated members.
    return {
        "panels": panels,
        "studs": added_studs,
        "rails": added_rails,
        "members": added_studs + added_rails,
    }


def add_mur_ext_wall_framing(
    graph: Graph,
    elements: list[ElementReport],
    spacing_mm: float = EXTERIOR_WALL_STUD_SPACING_MM,
    disabled_panel_ids: set[str] | None = None,
) -> dict:
    return add_panel_framing(
        graph,
        elements,
        spacing_mm=spacing_mm,
        disabled_panel_ids=disabled_panel_ids,
        layers=(LAYER_EXTERIOR_WALL,),
        direction="vertical",
        add_mid_rail=True,
    )


def _infer_model_default_thickness(model) -> float:
    """Scan every IfcWall name in the model, parse the thickness using the
    same regex set as ``detect_profile``, and return the most common value.
    Falls back to WALL_DEFAULT_T_MM if no IfcWall is parseable. This lets
    SFRAME parts that live inside an IfcElementAssembly (no IfcWall parent
    to look up) inherit the project-wide thickness."""
    from collections import Counter
    counter: Counter[float] = Counter()
    for wall in model.by_type("IfcWall"):
        if not wall.Name:
            continue
        spec = _parse_profile_string(wall.Name, WALL_DEFAULT_B_MM,
                                     WALL_DEFAULT_LIP_MM, WALL_DEFAULT_T_MM)
        if spec is None or spec.t is None:
            continue
        # Only keep specs where the parser actually saw a decimal thickness
        # (i.e. didn't fall back to the default we passed in).
        if abs(spec.t - WALL_DEFAULT_T_MM) < 1e-9 and "1.2" not in wall.Name:
            continue
        counter[spec.t] += 1
    if not counter:
        return WALL_DEFAULT_T_MM
    return counter.most_common(1)[0][0]


def _find_nested_ifc(entity, type_name: str, seen: set[int] | None = None):
    if seen is None:
        seen = set()
    if not hasattr(entity, "is_a"):
        return None
    try:
        entity_id = entity.id()
    except Exception:
        entity_id = id(entity)
    if entity_id in seen:
        return None
    seen.add(entity_id)
    if entity.is_a(type_name):
        return entity
    for attr in entity:
        values = attr if isinstance(attr, tuple) else (attr,)
        for value in values:
            if hasattr(value, "is_a"):
                found = _find_nested_ifc(value, type_name, seen)
                if found is not None:
                    return found
    return None


def _scia_ifc_layer_map(model) -> dict[int, str]:
    layer_by_rep: dict[int, str] = {}
    for layer in model.by_type("IfcPresentationLayerAssignment"):
        name = str(layer.Name or "AUTRES")
        for item in layer.AssignedItems or []:
            try:
                layer_by_rep[item.id()] = name
            except Exception:
                continue
    return layer_by_rep


def _layer_for_ifc_member(member, layer_by_rep: dict[int, str]) -> str:
    if member.Representation:
        for rep in member.Representation.Representations or []:
            try:
                layer = layer_by_rep.get(rep.id())
            except Exception:
                layer = None
            if layer:
                return layer
    return "AUTRES"


def _profile_type_family(text: str, default_family: str = "C") -> str:
    upper = str(text or "").strip().upper().replace("_", "-")
    if upper.startswith(("CS-CD-", "CS-DC-", "DC", "CD")):
        return "CD"
    if "DC-SWEELCO" in upper or "CD-SWEELCO" in upper:
        return "CD"
    return "CD" if str(default_family or "").upper() in {"CD", "DC"} else "C"


def _strip_sweelco_type_prefix(text: str) -> str:
    cleaned = str(text or "").strip()
    if not cleaned:
        return ""
    for _ in range(3):
        upper = cleaned.upper()
        for prefix in (
            "CS_CD_", "CS_DC_", "CS_C_",
            "DC-SWEELCO", "CD-SWEELCO", "C-SWEELCO",
            "DC_SWEELCO", "CD_SWEELCO", "C_SWEELCO",
        ):
            if upper.startswith(prefix):
                cleaned = cleaned[len(prefix):].strip()
                break
        else:
            break
    upper = cleaned.upper()
    for prefix in ("DC-", "CD-", "DC_", "CD_", "DC", "CD", "C-", "C_", "C"):
        if upper.startswith(prefix):
            rest = cleaned[len(prefix):].strip()
            if rest and rest[0].isdigit():
                return rest
    return cleaned


def _profile_spec_from_type_name(
    name: str,
    source: str,
    default_family: str = "C",
) -> ProfileSpec | None:
    raw = str(name or "").strip()
    if not raw:
        return None
    family = _profile_type_family(raw, default_family)
    designation = _strip_sweelco_type_prefix(raw)
    designation = re.sub(r"(?<=\d)_(?=\d)", ".", designation)
    parse_text = designation or raw
    parse_text = re.sub(r"(?<=\d)_(?=\d)", ".", parse_text)
    spec = _parse_profile_string(
        parse_text,
        WALL_DEFAULT_B_MM,
        WALL_DEFAULT_LIP_MM,
        WALL_DEFAULT_T_MM,
    )
    if spec is None and designation != raw:
        spec = _parse_profile_string(
            re.sub(r"(?<=\d)_(?=\d)", ".", raw),
            WALL_DEFAULT_B_MM,
            WALL_DEFAULT_LIP_MM,
            WALL_DEFAULT_T_MM,
        )
    if spec is None:
        return None
    return ProfileSpec(
        H=spec.H, B=spec.B, lip=spec.lip, t=spec.t,
        source=source, family=family, designation=designation,
    )


def _is_generic_profile_name(name: str) -> bool:
    """True for placeholder ProfileNames that carry no real designation.

    Vertex exports leave the IfcProfileDef.ProfileName as the bare entity type
    ('CShapeProfileDef', 'RectangleProfileDef', ...). Those must be ignored so
    the real section name comes from the geometry (and the bar .Name), instead
    of leaking 'CShapeProfileDef' into the table and the SAF profile."""
    n = str(name or "").strip().lower().replace(" ", "")
    return not n or n.endswith("profiledef")


def _profile_spec_from_cshape(profile) -> ProfileSpec:
    name = str(getattr(profile, "ProfileName", "") or "").strip()
    if _is_generic_profile_name(name):
        name = ""
    named_spec = _profile_spec_from_type_name(name, "SCIA IFC CShape", "C")
    if named_spec is not None:
        return named_spec
    designation = _strip_sweelco_type_prefix(name)
    family = _profile_type_family(name, "C")
    return ProfileSpec(
        H=int(round(float(getattr(profile, "Depth", 0) or 0))),
        B=int(round(float(getattr(profile, "Width", WALL_DEFAULT_B_MM) or WALL_DEFAULT_B_MM))),
        lip=int(round(float(getattr(profile, "Girth", WALL_DEFAULT_LIP_MM) or WALL_DEFAULT_LIP_MM))),
        t=float(getattr(profile, "WallThickness", WALL_DEFAULT_T_MM) or WALL_DEFAULT_T_MM),
        source="SCIA IFC CShape",
        family=family,
        designation=designation,
    )


def _collect_profile_points_2d(entity, seen: set[int]) -> list[tuple[float, float]]:
    """Recursively gather 2D cartesian points referenced under a profile curve.

    Used to size profiles drawn as free polylines / composite curves
    (IfcArbitraryClosedProfileDef) where no explicit dimensions exist."""
    points: list[tuple[float, float]] = []
    try:
        ident = entity.id()
    except Exception:
        return points
    if ident in seen:
        return points
    seen.add(ident)
    if entity.is_a("IfcCartesianPoint"):
        coords = entity.Coordinates or ()
        if len(coords) >= 2:
            points.append((float(coords[0]), float(coords[1])))
        return points
    try:
        info = entity.get_info(include_identifier=False, recursive=False)
    except Exception:
        return points
    for value in info.values():
        values = value if isinstance(value, (list, tuple)) else [value]
        for item in values:
            if hasattr(item, "is_a") and hasattr(item, "id"):
                points.extend(_collect_profile_points_2d(item, seen))
    return points


def _arbitrary_profile_designation(profile) -> str:
    points = _collect_profile_points_2d(profile, set())
    if len(points) >= 2:
        xs = [p[0] for p in points]
        ys = [p[1] for p in points]
        w = int(round(max(xs) - min(xs)))
        h = int(round(max(ys) - min(ys)))
        if w > 0 and h > 0:
            return f"PROF{max(w, h)}x{min(w, h)}"
    name = str(getattr(profile, "ProfileName", "") or "").strip()
    return name or "PROF"


def _meaningful_profile_name(profile) -> str:
    """The profile's own designation when SCIA stored a real one in ProfileName.

    Some SCIA exports keep the true section name (``I270x135``, ``RHS100x100x5``,
    ``RND23``, ...) on an IfcRectangleProfileDef whose geometry is only a bounding
    box. We trust that name. Degenerate placeholders such as ``CS_C_0x0x0x0``
    (all dimensions zero) carry no information and are ignored."""
    name = str(getattr(profile, "ProfileName", "") or "").strip()
    if not name:
        return ""
    if "0X0X0" in name.upper().replace(" ", ""):
        return ""
    if _is_generic_profile_name(name):
        return ""
    return name


def _spec_from_any_profile(profile) -> ProfileSpec | None:
    """Build a ProfileSpec for any IFC profile type used by SCIA bar exports.

    Beyond the C-shape (light-gauge studs), structural models also use double-C
    (composite), circular bracing rods, I-sections and rectangular hollow
    tubes. We map each to a readable designation so its calque appears in the
    table even when we cannot describe it as a true C section.
    """
    if profile is None:
        return None
    if profile.is_a("IfcCShapeProfileDef"):
        return _profile_spec_from_cshape(profile)
    if profile.is_a("IfcCompositeProfileDef"):
        named = _meaningful_profile_name(profile)
        if named:
            named_spec = _profile_spec_from_type_name(
                named,
                "SCIA IFC composite",
                "CD",
            )
            if named_spec is not None:
                return named_spec
        subs = list(profile.Profiles or [])
        cshapes = [p for p in subs if p.is_a("IfcCShapeProfileDef")]
        if cshapes:
            base = _profile_spec_from_cshape(cshapes[0])
            # Two C back-to-back -> double-C (DC) family.
            return ProfileSpec(
                H=base.H, B=base.B, lip=base.lip, t=base.t,
                source="SCIA IFC composite", family="CD",
                designation=base.designation,
            )
        if named:
            return ProfileSpec(H=0, B=0, lip=0, t=0.0,
                               source="SCIA IFC composite",
                               family="NAMED", designation=named)
        if subs:
            return _spec_from_any_profile(subs[0])
        return None
    named = _meaningful_profile_name(profile)
    if profile.is_a("IfcCircleProfileDef"):
        dia = int(round(2.0 * float(profile.Radius or 0)))
        return ProfileSpec(H=dia, B=dia, lip=0, t=float(profile.Radius or 0),
                           source="SCIA IFC circle", family="RND",
                           designation=named or f"RND{dia}")
    if profile.is_a("IfcIShapeProfileDef"):
        h = int(round(float(getattr(profile, "OverallDepth", 0) or 0)))
        b = int(round(float(getattr(profile, "OverallWidth", 0) or 0)))
        tw = float(getattr(profile, "WebThickness", 0) or 0)
        tf = float(getattr(profile, "FlangeThickness", 0) or 0)
        return ProfileSpec(H=h, B=b, lip=0, t=tw, source="SCIA IFC I",
                           family="I", designation=named or f"I{h}x{b}",
                           flange_t=tf)
    if profile.is_a("IfcRectangleHollowProfileDef"):
        x = int(round(float(getattr(profile, "XDim", 0) or 0)))
        y = int(round(float(getattr(profile, "YDim", 0) or 0)))
        tw = float(getattr(profile, "WallThickness", 0) or 0)
        return ProfileSpec(H=y, B=x, lip=0, t=tw, source="SCIA IFC RHS",
                           family="RHS", designation=named or f"RHS{x}x{y}x{tw:g}")
    if profile.is_a("IfcRectangleProfileDef"):
        # SCIA often stores the real section name here (I/RHS/RND/...), with the
        # geometry as a bounding box. Trust the name; fall back to the box size.
        x = int(round(float(getattr(profile, "XDim", 0) or 0)))
        y = int(round(float(getattr(profile, "YDim", 0) or 0)))
        return ProfileSpec(H=y, B=x, lip=0, t=0, source="SCIA IFC rect",
                           family=("NAMED" if named else "RECT"),
                           designation=named or f"RECT{x}x{y}")
    if profile.is_a("IfcArbitraryClosedProfileDef"):
        designation = _arbitrary_profile_designation(profile)
        return ProfileSpec(H=0, B=0, lip=0, t=0.0,
                           source="SCIA IFC arbitrary", family="C",
                           designation=designation)
    # Unknown profile: keep its name so the bar still shows up.
    name = str(getattr(profile, "ProfileName", "") or "").strip() or profile.is_a()
    return ProfileSpec(H=0, B=0, lip=0, t=0.0,
                       source=f"SCIA IFC {profile.is_a()}",
                       family="C", designation=name)


def _section_name_for_spec(spec: ProfileSpec) -> str:
    """Stable grouping key. C / double-C reuse the canonical CS_ name; other
    families use their readable designation so they do not collide."""
    if spec.normalized_family() in ("C", "CD") and spec.family in ("C", "CD"):
        return spec.section_name()
    return spec.designation or spec.section_name()


def _member_axis_from_scia_ifc(member, solid):
    M = element_world_matrix(member) @ axis2placement_matrix(solid.Position)
    direction = np.array(
        [float(v) for v in solid.ExtrudedDirection.DirectionRatios],
        dtype=float,
    )
    if float(np.linalg.norm(direction)) < 1e-12:
        direction = np.array([0.0, 0.0, 1.0])
    p1 = (M @ np.array([0.0, 0.0, 0.0, 1.0]))[:3]
    p2 = (M @ np.array([*(direction * float(solid.Depth)), 1.0]))[:3]
    lcs_y = (M @ np.array([1.0, 0.0, 0.0, 0.0]))[:3]
    if float(np.linalg.norm(lcs_y)) < 1e-12:
        lcs_y = np.array([0.0, 1.0, 0.0])
    lcs_y = lcs_y / float(np.linalg.norm(lcs_y))
    axis = p2 - p1
    if float(np.linalg.norm(axis)) < MIN_EDGE_LENGTH_MM:
        return None
    normal = _saf_member_normal(p1, p2, lcs_y)
    return p1, p2, lcs_y, normal


def _process_scia_member_ifc(model, ifc_path: Path) -> ProcessedModel:
    # SCIA / structural exports represent light-gauge bars as IfcMember, but
    # some exporters use IfcBeam / IfcColumn instead. They all carry the same
    # geometry (an extruded C-shape), so read all three.
    members = (
        list(model.by_type("IfcMember"))
        + list(model.by_type("IfcBeam"))
        + list(model.by_type("IfcColumn"))
    )
    if not members:
        raise ValueError(
            f"No IfcMember / IfcBeam / IfcColumn bars found in {ifc_path.name}")

    layer_by_rep = _scia_ifc_layer_map(model)
    graph = Graph()
    sections: dict[str, ProfileSpec] = {}

    for member in members:
        solid = None
        if member.Representation:
            for rep in member.Representation.Representations or []:
                for item in rep.Items or []:
                    solid = _find_nested_ifc(item, "IfcExtrudedAreaSolid")
                    if solid is not None:
                        break
                if solid is not None:
                    break
        if solid is None or not solid.SweptArea:
            continue
        spec = _spec_from_any_profile(solid.SweptArea)
        if spec is None:
            continue
        section_name = _section_name_for_spec(spec)
        sections.setdefault(section_name, spec)
        axis = _member_axis_from_scia_ifc(member, solid)
        if axis is None:
            continue
        p1, p2, lcs_y, normal = axis
        graph.add_member(
            p1, p2,
            section_name,
            _layer_for_ifc_member(member, layer_by_rep),
            tuple(float(v) for v in lcs_y),
            tuple(float(v) for v in normal),
        )

    if not graph.members():
        raise ValueError(f"No readable SCIA IfcMember bars found in {ifc_path.name}")

    elements = _infer_saf_element_reports(graph, sections, force_rectangles=True)
    return ProcessedModel(
        model=model,
        graph=graph,
        sections=sections,
        elements=elements,
        project_name=ifc_path.stem,
        source_mode="ifc_members",
    )


def process_ifc(ifc_path: Path, log=print) -> ProcessedModel:
    """Run the full IFC -> beam-graph pipeline and return the result without
    writing the SAF file. Usable by both CLI and GUI front-ends."""
    ifc_path = Path(ifc_path)
    model = ifcopenshell.open(str(ifc_path))
    targets = collect_targets(model)
    if not targets:
        return _process_scia_member_ifc(model, ifc_path)

    # Pre-scan: model-wide thickness fallback (overrides WALL_DEFAULT_T_MM)
    wall_default_t = _infer_model_default_thickness(model)
    if log and abs(wall_default_t - WALL_DEFAULT_T_MM) > 1e-9:
        log(f"  inferred wall default thickness from model: {wall_default_t} mm")

    graph = Graph()
    sections: dict[str, ProfileSpec] = {}
    reports: list[ElementReport] = []

    # ----- Pass 1: extract geometry & detect profiles ----------------------
    rings_by_element: dict[int, list[list[np.ndarray]]] = {}
    element_info: dict[int, dict] = {}
    for idx, (element, category) in enumerate(targets):
        if category == "wall":
            spec = detect_profile(element, WALL_DEFAULT_B_MM,
                                  WALL_DEFAULT_LIP_MM, wall_default_t)
        else:
            spec = detect_profile(element, SLAB_DEFAULT_B_MM,
                                  SLAB_DEFAULT_LIP_MM, SLAB_DEFAULT_T_MM)
        if spec.H == 0:
            spec = ProfileSpec(
                H=(89 if category == "wall" else 150),
                B=(WALL_DEFAULT_B_MM if category == "wall" else SLAB_DEFAULT_B_MM),
                lip=(WALL_DEFAULT_LIP_MM if category == "wall" else SLAB_DEFAULT_LIP_MM),
                t=(WALL_DEFAULT_T_MM if category == "wall" else SLAB_DEFAULT_T_MM),
                source="hard fallback",
            )
        section_name = spec.section_name()
        if section_name not in sections:
            sections[section_name] = spec
        layer = determine_layer(element, category)
        rings = extract_rings_world(element)
        element_info[idx] = {
            "element": element, "category": category, "spec": spec,
            "section": section_name, "layer": layer, "skip_reason": "no geometry",
        }
        if rings:
            rings_by_element[idx] = rings

    # Frame/structural exports (e.g. *_FRA*.ifc): the IfcBuildingElementPart
    # entries match the wall/slab name prefixes but carry no panel geometry of
    # their own -- the real bars live in IfcBeam/IfcColumn/IfcMember. When no
    # target yields a contour, fall back to the member route so these models
    # still read with the right sections instead of producing an empty model.
    if not rings_by_element:
        member_types = ("IfcMember", "IfcBeam", "IfcColumn")
        if any(model.by_type(t) for t in member_types):
            if log:
                log("  no panel geometry on targets -> switching to "
                    "IfcMember/IfcBeam/IfcColumn route")
            return _process_scia_member_ifc(model, ifc_path)

    duplicate_report = remove_covered_duplicate_panels(rings_by_element, element_info)
    if log and duplicate_report["covered_duplicates"]:
        log(f"  topology input: skipped covered duplicate panels="
            f"{duplicate_report['covered_duplicates']}")

    # ----- Pass 2: keep IFC contour coordinates authoritative --------------
    # No plane projection, no inferred intersection point, no coordinate grid:
    # each panel contour is exported from its IFC vertices.
    extra_segments_by_element: dict[int, list[tuple[np.ndarray, np.ndarray]]] = {}
    if USE_TRUE_IFC_CONTOURS:
        if log:
            panel_count = sum(len(rings) for rings in rings_by_element.values())
            vertex_count = sum(len(ring) for rings in rings_by_element.values() for ring in rings)
            log(f"  topology: true_ifc_contours panels={panel_count} vertices={vertex_count}")
    else:
        topology_report, extra_segments_by_element = build_panel_topology(rings_by_element)
        if log:
            log(f"  topology: panels={topology_report['panels']}  "
                f"moved={topology_report['vertices_moved']}  "
                f"edge_inserts={topology_report['edge_inserts']}  "
                f"post_insert_moved={topology_report.get('post_insert_moved', 0)}  "
                f"removed_dups={topology_report.get('removed_dups', 0)}  "
                f"OOP_before={topology_report.get('max_oop_before_mm', 0):.2e} "
                f"OOP_after={topology_report.get('max_oop_after_mm', 0):.2e} mm")
            log(f"  void coplanarity guarantee:  "
                f"voids={topology_report.get('voids_total', 0)}  "
                f"raw_IFC_OOP={topology_report.get('void_oop_raw_ifc_mm', 0):.2e} mm  "
                f"-> after_pipeline_OOP={topology_report.get('void_oop_after_enforce_planarity_mm', 0):.2e} mm  "
                f"(intersection_stages: proj1={topology_report.get('void_oop_after_project1_mm', 0):.1e}, "
                f"edge_insert={topology_report.get('void_oop_after_edge_insert_mm', 0):.1e}, "
                f"proj2={topology_report.get('void_oop_after_project2_mm', 0):.1e})")
            log(f"  void axis-alignment:  "
                f"snapped_axis_aligned={topology_report.get('voids_snapped_to_axes', 0)}  "
                f"kept_rotated={topology_report.get('voids_kept_rotated', 0)}  "
                f"skipped_non_rect={topology_report.get('voids_skipped_non_rect', 0)}  "
                f"max_corner_move={topology_report.get('void_axis_snap_max_move_mm', 0):.3f} mm")

    # ----- Pass 3: build the graph -----------------------------------------
    for idx, (element, category) in enumerate(targets):
        info = element_info[idx]
        spec = info["spec"]
        section_name = info["section"]
        layer = info["layer"]
        rings = rings_by_element.get(idx)
        skipped = rings is None
        ring_dump: list[list[list[float]]] = []
        if not skipped:
            parent_normal, parent_offset = _parent_plane_from_rings(rings)
            for ring_index, ring in enumerate(rings):
                if ring_index == 0:
                    continue
                for vertex_index, point in enumerate(ring):
                    ring[vertex_index] = _project_to_plane(point, parent_normal, parent_offset)
            for ring in rings:
                ring_dump.append([[float(p[0]), float(p[1]), float(p[2])] for p in ring])
            for ring_index, ring in enumerate(rings):
                is_void = ring_index > 0
                normal = parent_normal
                centroid = polygon_centroid(ring)
                panel_id = f"{element.GlobalId}:{ring_index}"
                panel_label = (
                    f"{category.upper()} {element.Name or element.GlobalId[:8]} "
                    f"#{ring_index + 1}"
                )
                n = len(ring)
                for i in range(n):
                    p1 = ring[i]
                    p2 = ring[(i + 1) % n]
                    inward = inward_direction(p1, p2, centroid, normal)
                    if is_void:
                        inward = -inward
                    graph.add_member(p1, p2, section_name, layer,
                                     tuple(inward.tolist()),
                                     tuple(normal.tolist()),
                                     panel_id=panel_id,
                                     panel_label=panel_label,
                                     node_merge_tolerance_mm=(
                                         VOID_NODE_MERGE_TOLERANCE_MM
                                         if is_void else None
                                     ))
            for p1, p2 in extra_segments_by_element.get(idx, []):
                normal = parent_normal
                centroid = polygon_centroid(rings[0])
                inward = inward_direction(p1, p2, centroid, normal)
                panel_id = f"{element.GlobalId}:0"
                panel_label = f"{category.upper()} {element.Name or element.GlobalId[:8]} #1"
                graph.add_member(p1, p2, section_name, layer,
                                 tuple(inward.tolist()),
                                 tuple(normal.tolist()),
                                 panel_id=panel_id,
                                 panel_label=panel_label)
        reports.append(ElementReport(
            guid=element.GlobalId,
            ifc_type=element.is_a(),
            name=element.Name or "",
            category=category,
            profile_section=section_name,
            profile_saf=spec.saf_profile(),
            profile_source=spec.source,
            layer=layer,
            rings=ring_dump,
            skipped=skipped,
        ))
        if log:
            reason = info.get("skip_reason", "no geometry")
            tag = f" ({reason}, skipped)" if skipped else f"  rings={len(rings)}"
            log(f"  - {category:4s} '{element.Name}'  profile={spec.saf_profile()}  "
                f"layer={layer}{tag}  via {spec.source}")

    # ----- Pass 4: split beams at intermediate nodes -----------------------
    # Final guard: if an inserted/canonical node lies on a longer reused edge,
    # break that edge so the SAF receives the same topology on both sides.
    n_splits = graph.split_at_intermediate_nodes()
    if log:
        log(f"  graph split: members_split={n_splits}  "
            f"final_nodes={len(graph.nodes())}  "
            f"final_members={len(graph.members())}")

    # ----- Pass 5: final void coplanarity check at the GRAPH level ---------
    # Even when the ring vertices are coplanar, Graph.add_node may have
    # merged a void corner onto a non-sibling node within MERGE_TOLERANCE_MM,
    # which could pull the void off the parent plane. This re-projects any
    # node whose member graph is purely within the same element.
    graph_void_report = verify_graph_void_coplanarity(graph, rings_by_element)
    if log:
        log(f"  graph void check (mm):  "
            f"voids={graph_void_report['voids']}  "
            f"OOP_before={graph_void_report['worst_oop_before_mm']:.2e}  "
            f"OOP_after={graph_void_report['worst_oop_after_mm']:.2e}  "
            f"forced={graph_void_report['force_projected']}  "
            f"shared_skipped={graph_void_report['shared_node_skipped']}")

    # ----- Pass 6: quantize ALL graph coords to the output grid ------------
    # Single-precision-exact node coordinates (default 1 micron). Critical
    # for SCIA modules that promote to single precision internally — at
    # full float64 precision, two coplanar nodes may map to slightly
    # different single-precision representations, breaking SCIA's silent
    # "extend / align" tools even when our math says coplanar.
    quantize_report = quantize_graph_nodes_to_output_grid(
        graph, rings_by_element=rings_by_element,
        grid_mm=COORD_OUTPUT_GRID_MM,
    )
    if log:
        log(f"  output quantization:  "
            f"grid={quantize_report['grid_mm']} mm  "
            f"nodes_rounded={quantize_report['nodes_rounded']}  "
            f"max_node_move={quantize_report.get('max_move_mm', 0):.3e} mm  "
            f"void_OOP_after={quantize_report['void_oop_after_mm']:.2e} mm")

    return ProcessedModel(
        model=model,
        graph=graph,
        sections=sections,
        elements=reports,
        project_name=ifc_path.stem,
        source_mode="ifc_panels",
    )


def convert(ifc_path: Path, out_path: Path) -> ProcessedModel:
    print(f"IFC: {ifc_path.name}")
    print("Detected elements:")
    pm = process_ifc(ifc_path)
    # CLI produces a standalone SAF meant for a fresh SCIA import, so seed the
    # default load model. App update paths leave include_load_model False.
    write_saf(out_path, pm.graph, pm.project_name, pm.sections, include_load_model=True)
    s = pm.stats()
    print()
    print(f"Unique cross-sections: {s['sections']}")
    for name, spec in sorted(pm.sections.items(), key=_section_output_sort_key):
        print(f"  {name}  ->  {spec.saf_profile()}")
    print()
    print(f"OK  elements={s['elements']}  outer_rings={s['outer_rings']}  "
          f"voids={s['voids']}  skipped={s['skipped']}  "
          f"nodes={s['nodes']}  members={s['members']}")
    print(f"    -> {out_path}")
    return pm


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 2
    ifc_path = Path(argv[1])
    if not ifc_path.is_file():
        raise SystemExit(f"File not found: {ifc_path}")
    out_path = Path(argv[2]) if len(argv) >= 3 else ifc_path.with_suffix(".saf.xlsx")
    convert(ifc_path, out_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
