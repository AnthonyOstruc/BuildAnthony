"""Parametric truss generator for SCIA Engineer export.

V1 supports Warren trusses (zig-zag diagonals, no verticals) in horizontal,
vertical, or inclined orientation. The output reuses the existing Graph /
write_saf infrastructure so the generated truss is exported as a SAF .xlsx
identical in format to the IFC-converted output.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import numpy as np

import ifc_to_scia_saf as core


TrussType = Literal["warren", "pratt", "howe", "warren_verticals"]
Orientation = Literal["horizontal", "vertical", "inclined"]

TRUSS_LAYER = "FERME"
DIAGONAL_TARGET_ANGLE_DEG = 45.0
DIAGONAL_ANGLE_TOLERANCE_DEG = 10.0
DEFAULT_MAX_BAYS = 40


def diagonal_angle_deg(length_mm: float, height_mm: float, n_bays: int) -> float:
    """Angle of one Warren diagonal against the chord axis.

    A Warren bay has two diagonals, so one diagonal spans half a bay in the
    chord direction and the full truss height.
    """
    if length_mm <= 0 or height_mm <= 0 or n_bays < 1:
        raise ValueError("length, height and n_bays must be positive")
    half_bay_mm = float(length_mm) / (2.0 * int(n_bays))
    return float(np.degrees(np.arctan2(float(height_mm), half_bay_mm)))


def automatic_n_bays_for_diagonal_angle(
    length_mm: float,
    height_mm: float,
    target_angle_deg: float = DIAGONAL_TARGET_ANGLE_DEG,
    tolerance_deg: float = DIAGONAL_ANGLE_TOLERANCE_DEG,
    max_bays: int = DEFAULT_MAX_BAYS,
) -> tuple[int, float]:
    """Choose the bay count whose Warren diagonals are closest to target.

    The selected value is accepted when the angle is inside
    ``target_angle_deg +/- tolerance_deg``. If the best possible layout is a
    single pair of diagonals, accept it anyway so small contours still get a
    usable Warren brace.
    """
    if length_mm <= 0 or height_mm <= 0:
        raise ValueError("length and height must be > 0")
    if max_bays < 1:
        raise ValueError("max_bays must be >= 1")
    candidates = []
    for n in range(1, int(max_bays) + 1):
        angle = diagonal_angle_deg(length_mm, height_mm, n)
        candidates.append((abs(angle - target_angle_deg), n, angle))
    _delta, n_bays, angle = min(candidates, key=lambda item: (item[0], item[1]))
    if n_bays != 1 and abs(angle - target_angle_deg) > tolerance_deg:
        raise ValueError(
            "No automatic bay count gives a diagonal angle between "
            f"{target_angle_deg - tolerance_deg:.0f} and "
            f"{target_angle_deg + tolerance_deg:.0f} degrees "
            f"(best: N={n_bays}, angle={angle:.1f} deg)"
        )
    return n_bays, angle


@dataclass
class TrussParams:
    length_mm: float
    height_mm: float
    n_bays: int
    truss_type: TrussType = "warren"
    orientation: Orientation = "horizontal"
    incline_deg: float = 0.0   # only used when orientation == "inclined"
    profile: core.ProfileSpec | None = None
    # Apex eccentricity: distance between the TWO top nodes where the
    # incoming and outgoing diagonals of each apex meet. Set to 0 for a
    # standard Warren (single node per apex). Set to e.g. 62 mm for the
    # connection-detail style where the 2 diagonals stop on two close-but-
    # distinct top nodes instead of sharing one.
    eccentricity_mm: float = 0.0
    # Deprecated: kept for backward compatibility only. When > 0, derives
    # n_bays = round(length_mm / bay_spacing_mm).
    bay_spacing_mm: float = 0.0
    # World-coordinates origin of the truss-local (0, 0, 0) point. Used to
    # place multiple trusses at different positions inside a single export.
    origin_mm: tuple[float, float, float] = (0.0, 0.0, 0.0)
    # Optional rotations around the world axes, in degrees. Applied AFTER the
    # orientation basis is computed and BEFORE the origin offset. Rotation
    # order for column vectors is X, then Y, then Z.
    rot_x_deg: float = 0.0
    rot_y_deg: float = 0.0
    rot_z_deg: float = 0.0
    # Deprecated alias for rot_z_deg. Kept so older API payloads still work.
    yaw_deg: float = 0.0
    # When True, top and bottom chord members are emitted along with the
    # diagonals. Default False because the typical workflow places the
    # truss INSIDE an existing IFC panel whose 4 edge bars already act as
    # chords — only the diagonals need to be added.
    export_chords: bool = False
    # Optional direct frame override. When all three are provided, the truss
    # is placed in world coordinates by using ``along_dir`` and ``up_dir``
    # (orthonormalized) as the local in-plane axes, and ``origin_mm`` as
    # the world point of the truss-local (0, 0, 0). When omitted, the
    # truss falls back to ``orientation`` + ``rot_x/y/z`` + ``origin_mm``.
    along_dir: tuple[float, float, float] | None = None
    up_dir: tuple[float, float, float] | None = None

    def __post_init__(self):
        if self.profile is None:
            self.profile = core.ProfileSpec(
                H=89, B=51, lip=16, t=1.2, source="truss_default"
            )


def _orientation_basis(orientation: Orientation,
                       incline_deg: float = 0.0) -> tuple[np.ndarray, np.ndarray]:
    """Return (axis_along, axis_up) unit vectors expressing the truss-local
    frame in world coordinates.

    - horizontal: along=X, up=Z   (a beam-like horizontal truss in the XZ plane)
    - vertical  : along=X, up=Z but rotated 90 deg about X so the truss stands
                  in the XY plane (along=X, up=Y)
    - inclined  : along=X rotated by incline_deg about Y, up perpendicular
    """
    if orientation == "horizontal":
        return np.array([1.0, 0.0, 0.0]), np.array([0.0, 0.0, 1.0])
    if orientation == "vertical":
        return np.array([1.0, 0.0, 0.0]), np.array([0.0, 1.0, 0.0])
    a = float(np.deg2rad(incline_deg))
    c, s = np.cos(a), np.sin(a)
    return (np.array([c, 0.0, s]),  # along
            np.array([-s, 0.0, c]))  # up (perpendicular to along)


def _axis_rotation_matrix(axis: str, deg: float) -> np.ndarray:
    a = float(np.deg2rad(deg))
    c, s = np.cos(a), np.sin(a)
    if axis == "x":
        return np.array([[1.0, 0.0, 0.0],
                         [0.0, c, -s],
                         [0.0, s, c]])
    if axis == "y":
        return np.array([[c, 0.0, s],
                         [0.0, 1.0, 0.0],
                         [-s, 0.0, c]])
    if axis == "z":
        return np.array([[c, -s, 0.0],
                         [s, c, 0.0],
                         [0.0, 0.0, 1.0]])
    raise ValueError(f"unknown rotation axis: {axis}")


def _effective_rotations(params: TrussParams) -> tuple[float, float, float]:
    rot_z = params.rot_z_deg
    if abs(rot_z) <= 1e-12 and abs(params.yaw_deg) > 1e-12:
        rot_z = params.yaw_deg
    return float(params.rot_x_deg), float(params.rot_y_deg), float(rot_z)


def _global_rotation_matrix(rot_x_deg: float,
                            rot_y_deg: float,
                            rot_z_deg: float) -> np.ndarray:
    rx = _axis_rotation_matrix("x", rot_x_deg)
    ry = _axis_rotation_matrix("y", rot_y_deg)
    rz = _axis_rotation_matrix("z", rot_z_deg)
    return rz @ ry @ rx


def _build_warren(params: TrussParams) -> tuple[list[np.ndarray], list[np.ndarray],
                                                list[tuple[int, int, str]]]:
    """Return (bottom_nodes, top_nodes, members) in truss-LOCAL 2D coords
    (along x, up y, z=0). Members is a list of (i, j, kind) where i, j are
    indices into a flat node list [bottom..., top...].

    Warren layout:
      - Each apex (top "peak" or bottom "valley" where 2 diagonals meet) is
        split into TWO close-together nodes when ``eccentricity_mm`` > 0.
        Top apex i (i=1..N) has T_L_i, T_R_i separated by ecc.
        Bottom interior apex i (i=1..N-1) has B_L_i, B_R_i separated by ecc.
        Truss corners (top-left, top-right, bottom-left, bottom-right) are
        always single nodes.
      - Up-going diagonal of apex i: B_R_(i-1) -> T_L_i (or B_corner if i=1).
      - Down-going diagonal of apex i: T_R_i -> B_L_i (or B_corner if i=N).
      - When eccentricity is 0, each apex is a single shared node (classic
        Warren, 2 diagonals meeting on one point).
    """
    N = params.n_bays
    L = params.length_mm
    H = params.height_mm
    ecc = float(params.eccentricity_mm or 0.0)
    bay = L / N

    # Bottom chord nodes (ecc > 0):
    #   idx 0       : corner_BL @ x=0
    #   idx 1       : stub_BL   @ x=ecc/2
    #   idx 2..2N-1 : N-1 pairs (B_L_k, B_R_k) for k=1..N-1 at x = k*bay ± ecc/2
    #   idx 2N      : stub_BR   @ x=L-ecc/2
    #   idx 2N+1    : corner_BR @ x=L
    # Total = 2N + 2.
    bottom: list[np.ndarray] = [np.array([0.0, 0.0, 0.0])]
    if ecc > 0:
        bottom.append(np.array([ecc / 2.0, 0.0, 0.0]))
        for k in range(1, N):
            bottom.append(np.array([k * bay - ecc / 2.0, 0.0, 0.0]))
            bottom.append(np.array([k * bay + ecc / 2.0, 0.0, 0.0]))
        bottom.append(np.array([L - ecc / 2.0, 0.0, 0.0]))
    else:
        for k in range(1, N):
            bottom.append(np.array([k * bay, 0.0, 0.0]))
    bottom.append(np.array([L, 0.0, 0.0]))

    # Top chord nodes (ecc > 0):
    #   idx 0     : corner_TL @ x=0
    #   idx 1     : stub_TL   @ x=ecc/2
    #   idx 2..2N+1 : N pairs (T_L_i, T_R_i) for i=1..N at x = (i-0.5)*bay ± ecc/2
    #   idx 2N+2  : stub_TR   @ x=L-ecc/2
    #   idx 2N+3  : corner_TR @ x=L
    # Total = 2N + 4.
    top: list[np.ndarray] = [np.array([0.0, H, 0.0])]
    if ecc > 0:
        top.append(np.array([ecc / 2.0, H, 0.0]))
    for i in range(N):
        center = (i + 0.5) * bay
        if ecc > 0:
            top.append(np.array([center - ecc / 2.0, H, 0.0]))
            top.append(np.array([center + ecc / 2.0, H, 0.0]))
        else:
            top.append(np.array([center, H, 0.0]))
    if ecc > 0:
        top.append(np.array([L - ecc / 2.0, H, 0.0]))
    top.append(np.array([L, H, 0.0]))

    n_b = len(bottom)
    def bi(i): return i
    def ti(i): return n_b + i

    members: list[tuple[int, int, str]] = []
    # Bottom chord segments (consecutive bottom nodes)
    for i in range(len(bottom) - 1):
        members.append((bi(i), bi(i + 1), "bottom_chord"))
    # Top chord segments (consecutive top nodes)
    for i in range(len(top) - 1):
        members.append((ti(i), ti(i + 1), "top_chord"))

    if ecc > 0:
        # Bottom indices in the new (with stubs) layout:
        #   0 = corner_BL, 1 = stub_BL,
        #   for k=1..N-1: B_L_k = 2k, B_R_k = 2k + 1,
        #   2N = stub_BR, 2N+1 = corner_BR.
        # Up-going to apex i starts at: stub_BL (1) if i=1, else B_R_(i-1) = 2(i-1)+1 = 2i-1.
        # Down-going from apex i ends at: B_L_i = 2i if i<N, else stub_BR = 2N.
        # Top indices: 0=corner_TL, 1=stub_TL, T_L_i = 2i (i=1..N), T_R_i = 2i+1,
        # 2N+2 = stub_TR, 2N+3 = corner_TR.
        for i in range(1, N + 1):
            b_start = 1 if i == 1 else 2 * i - 1
            b_end = 2 * N if i == N else 2 * i
            t_left = 2 * i
            t_right = 2 * i + 1
            members.append((bi(b_start), ti(t_left), "diag"))
            members.append((ti(t_right), bi(b_end), "diag"))
    else:
        # Classic Warren: single inner top node per apex.
        for i in range(N):
            members.append((bi(i), ti(1 + i), "diag"))
            members.append((ti(1 + i), bi(i + 1), "diag"))
    return bottom, top, members


def generate_truss(params: TrussParams) -> tuple[core.Graph,
                                                  dict[str, core.ProfileSpec],
                                                  dict]:
    """Generate the truss geometry and return a Graph + sections + report.

    The Graph is fully populated with nodes and members ready to be written
    via core.write_saf(). Sections contains the single profile used by every
    bar.
    """
    if params.truss_type != "warren":
        raise NotImplementedError(
            f"Truss type '{params.truss_type}' is not yet implemented "
            f"(V1 only supports 'warren')."
        )
    if params.length_mm <= 0 or params.height_mm <= 0:
        raise ValueError("length and height must be > 0")

    if params.n_bays < 1:
        params.n_bays, _ = automatic_n_bays_for_diagonal_angle(
            params.length_mm,
            params.height_mm,
        )
    diag_angle = diagonal_angle_deg(
        params.length_mm,
        params.height_mm,
        params.n_bays,
    )
    # Angle outside the soft window is allowed: we still generate the truss
    # so the export succeeds, the caller can warn the user separately.

    bottom_local, top_local, members_idx = _build_warren(params)
    all_local = bottom_local + top_local

    # Map LOCAL (u along, v up, w=0) to WORLD. Two modes:
    #   - When both along_dir and up_dir are provided (clicked-panel mode),
    #     use them directly (after orthonormalization) and ignore orientation
    #     / rotation Euler angles.
    #   - Otherwise fall back to orientation + rot_x/y/z (manual mode).
    if params.along_dir is not None and params.up_dir is not None:
        along = np.asarray(params.along_dir, dtype=float)
        up = np.asarray(params.up_dir, dtype=float)
        a_norm = float(np.linalg.norm(along))
        if a_norm < 1e-12:
            raise ValueError("along_dir is degenerate (zero length)")
        along = along / a_norm
        # Force up to be orthogonal to along, then normalize
        up = up - float(np.dot(up, along)) * along
        u_norm = float(np.linalg.norm(up))
        if u_norm < 1e-12:
            raise ValueError("up_dir is parallel to along_dir")
        up = up / u_norm
    else:
        along, up = _orientation_basis(params.orientation, params.incline_deg)
        rot_x_deg, rot_y_deg, rot_z_deg = _effective_rotations(params)
        if (abs(rot_x_deg) > 1e-9 or
                abs(rot_y_deg) > 1e-9 or
                abs(rot_z_deg) > 1e-9):
            rot = _global_rotation_matrix(rot_x_deg, rot_y_deg, rot_z_deg)
            along = rot @ along
            up = rot @ up
    web_normal = np.cross(along, up)
    nrm = float(np.linalg.norm(web_normal))
    if nrm > 1e-12:
        web_normal = web_normal / nrm
    else:
        web_normal = np.array([0.0, 1.0, 0.0])
    origin_w = np.asarray(params.origin_mm, dtype=float)
    world_nodes = [origin_w + along * float(p[0]) + up * float(p[1])
                   for p in all_local]

    # Build Graph
    graph = core.Graph()
    profile = params.profile
    assert profile is not None
    section_name = profile.section_name()
    sections = {section_name: profile}
    layer = TRUSS_LAYER
    rx, ry, rz = _effective_rotations(params)
    panel_id = (f"TRUSS-{params.truss_type}-{int(params.length_mm)}x"
                f"{int(params.height_mm)}-N{params.n_bays}-"
                f"@{int(params.origin_mm[0])},{int(params.origin_mm[1])},"
                f"{int(params.origin_mm[2])}:"
                f"R{rx:.3f}_{ry:.3f}_{rz:.3f}")
    panel_label = (f"Treillis {params.truss_type.upper()} L={params.length_mm:.0f} "
                   f"H={params.height_mm:.0f} N={params.n_bays}")
    plane_normal = tuple(web_normal.tolist())

    # Collect chord segments and emit ONE SINGLE chord bar per side (top
    # and bottom) from the leftmost to the rightmost corner -- instead of
    # 2N+3 little bars. The intermediate apex nodes still exist in the
    # graph (used by diagonals) but the chord line stays as a single
    # member, which is what users expect in SCIA after import.
    chord_endpoints: dict[str, list[int]] = {"top_chord": [], "bottom_chord": []}
    other_members: list[tuple[int, int, str]] = []
    for (i, j, kind) in members_idx:
        if kind in ("top_chord", "bottom_chord"):
            chord_endpoints[kind].extend([i, j])
        else:
            other_members.append((i, j, kind))
    chord_pairs: list[tuple[int, int, str]] = []
    if params.export_chords:
        for kind, indices in chord_endpoints.items():
            if not indices:
                continue
            chord_pairs.append((min(indices), max(indices), kind))

    members_to_emit: list[tuple[int, int, str]] = chord_pairs + other_members

    for (i, j, kind) in members_to_emit:
        p1 = world_nodes[i]
        p2 = world_nodes[j]
        # Per-bar LCS y: ROTATED 90 deg vs the "web perpendicular to the truss
        # plane" default. The new lcs_y lies IN the truss plane and is
        # perpendicular to the bar axis. For diagonals this orients the
        # C-section's web in the plane of the truss (typical for light-gauge
        # wall/floor framing).
        bar = np.asarray(p2) - np.asarray(p1)
        nrm_bar = float(np.linalg.norm(bar))
        if nrm_bar < 1e-9:
            continue
        bar_dir = bar / nrm_bar
        lcs_y_vec = np.cross(bar_dir, web_normal)
        nrm_lcs = float(np.linalg.norm(lcs_y_vec))
        if nrm_lcs > 1e-9:
            lcs_y_vec = lcs_y_vec / nrm_lcs
        else:
            lcs_y_vec = web_normal
        graph.add_member(p1, p2, section_name, layer,
                         lcs_y=tuple(lcs_y_vec.tolist()),
                         plane_normal=plane_normal,
                         panel_id=panel_id, panel_label=panel_label)

    report = {
        "type": params.truss_type,
        "orientation": params.orientation,
        "incline_deg": params.incline_deg,
        "n_bays": params.n_bays,
        "n_diagonals": params.n_bays * 2,
        "diagonal_angle_deg": diag_angle,
        "length_mm": params.length_mm,
        "height_mm": params.height_mm,
        "rot_x_deg": rx,
        "rot_y_deg": ry,
        "rot_z_deg": rz,
        "yaw_deg": rz,
        "n_nodes": len(graph.nodes()),
        "n_members": len(graph.members()),
        "section": section_name,
        "profile": profile.saf_profile(),
    }
    return graph, sections, report


def project_name_for(params: TrussParams) -> str:
    rot_x, rot_y, rot_z = _effective_rotations(params)
    rot_part = ""
    if abs(rot_x) > 1e-9 or abs(rot_y) > 1e-9 or abs(rot_z) > 1e-9:
        rot_part = f"_R{rot_x:.0f}_{rot_y:.0f}_{rot_z:.0f}"
    return (f"Treillis_{params.truss_type.capitalize()}_"
            f"L{params.length_mm:.0f}_H{params.height_mm:.0f}_"
            f"N{params.n_bays}_{params.orientation}{rot_part}")


def generate_truss_list(params_list: list[TrussParams]) -> tuple[
        core.Graph, dict[str, core.ProfileSpec], list[dict]]:
    """Generate several trusses sharing a single Graph (so coincident nodes
    are merged via the standard Graph.add_node tolerance). Returns the
    combined graph, the union of sections, and one report per truss."""
    if not params_list:
        raise ValueError("params_list is empty")
    graph = core.Graph()
    sections: dict[str, core.ProfileSpec] = {}
    reports: list[dict] = []
    for idx, params in enumerate(params_list):
        sub_graph, sub_sections, sub_report = generate_truss(params)
        # Merge sections
        for name, spec in sub_sections.items():
            sections.setdefault(name, spec)
        # Re-add members into the shared graph
        nodes_by_name = {name: (x, y, z) for name, x, y, z in sub_graph.nodes()}
        for mb in sub_graph.members():
            p1 = nodes_by_name[mb.n1]
            p2 = nodes_by_name[mb.n2]
            graph.add_member(p1, p2, mb.section, mb.layer,
                             lcs_y=mb.lcs_y, plane_normal=mb.plane_normal,
                             panel_id=(mb.panel_ids[0] if mb.panel_ids
                                       else f"TRUSS-{idx}:0"),
                             panel_label=(mb.panel_labels[0]
                                          if mb.panel_labels else f"Treillis {idx}"))
        # Also re-add any orphan nodes (e.g. corner-top nodes when chords are
        # stripped) so they appear in the merged graph too.
        for _name, x, y, z in sub_graph.nodes():
            graph.add_node((x, y, z))
        sub_report["index"] = idx
        sub_report["origin_mm"] = list(params.origin_mm)
        rot_x, rot_y, rot_z = _effective_rotations(params)
        sub_report["rot_x_deg"] = rot_x
        sub_report["rot_y_deg"] = rot_y
        sub_report["rot_z_deg"] = rot_z
        sub_report["yaw_deg"] = rot_z
        reports.append(sub_report)
    return graph, sections, reports


def project_name_for_list(params_list: list[TrussParams]) -> str:
    if len(params_list) == 1:
        return project_name_for(params_list[0])
    return f"Treillis_x{len(params_list)}"
