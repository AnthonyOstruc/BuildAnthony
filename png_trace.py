"""Build a framed light-frame wall model from hand-traced 2D plan polylines.

No AI, no image processing. The browser traces wall centerlines over a PNG
underlay; after the user calibrates the scale on one known dimension (e.g. the
overall 1500 cote), those walls arrive here as straight SEGMENTS in MILLIMETRES
(plan view x, y), each carrying its layer and any openings. Each segment is
extruded to the given wall height into a vertical wall panel (an ElementReport),
openings become void rings inside that panel, and the EXISTING panel-framing +
SAF pipeline produces the studs/headers and the SAF file -- the core engine is
reused unchanged.

2D -> 3D convention: a traced point (x, y) maps to world (x, y, 0) at the floor
and (x, y, height) at the top, so each wall segment becomes a vertical rectangle
whose plane normal is horizontal. For a MUR_EXT / MUR_INT layer the framing code
then auto-orients the studs vertically (perpendicular to the bottom rail).

Opening geometry, per wall segment a->b of length L (mm):
    s0, s1  -> distance along the segment from a (0 <= s0 < s1 <= L)
    z0, z1  -> sill and head heights (0 <= z0 < z1 <= height)
giving a rectangular void [s0,z0]-[s1,z0]-[s1,z1]-[s0,z1] in the wall plane.
"""

from __future__ import annotations

import math

import ifc_to_scia_saf as core

# Default cold-formed C stud used when the caller does not override the section.
DEFAULT_STUD = {"H": 89, "B": 51, "lip": 16, "t": 1.2}

# Wall layers the tracer can assign to vertical wall segments.
TRACE_LAYERS = {core.LAYER_EXTERIOR_WALL, core.LAYER_INTERIOR_WALL}


def _stud_spec(stud: dict | None) -> core.ProfileSpec:
    values = {**DEFAULT_STUD, **(stud or {})}
    return core.ProfileSpec(
        H=int(values["H"]),
        B=int(values["B"]),
        lip=int(values["lip"]),
        t=float(values["t"]),
        source="png-trace",
        family="C",
    )


def _spec_from_profile(profile: object, default: core.ProfileSpec) -> core.ProfileSpec:
    """Build a ProfileSpec from a per-wall profile dict {H,B,lip,t,family,
    designation}; fall back to ``default`` if it is missing/invalid."""
    if not isinstance(profile, dict):
        return default
    try:
        return core.ProfileSpec(
            H=int(round(float(profile["H"]))),
            B=int(round(float(profile["B"]))),
            lip=int(round(float(profile["lip"]))),
            t=float(profile["t"]),
            source="png-trace",
            family=str(profile.get("family") or "C"),
            designation=str(profile.get("designation") or ""),
        )
    except (KeyError, TypeError, ValueError):
        return default


def _normalize_layer(value: object) -> str:
    layer = str(value or "").strip().upper()
    return layer if layer in TRACE_LAYERS else core.LAYER_EXTERIOR_WALL


def _horizontal_panel_ring(panel: dict, base: float) -> list[list[float]] | None:
    """Return one horizontal ring at ``base + z`` from traced plan pts."""
    pts = panel.get("pts") or []
    ring: list[list[float]] = []
    try:
        z = base + float(panel.get("z", 0.0) or 0.0)
        for point in pts:
            if len(point) < 2:
                continue
            ring.append([float(point[0]), float(point[1]), z])
    except (TypeError, ValueError):
        return None
    if len(ring) >= 2 and ring[0] == ring[-1]:
        ring.pop()
    if len(ring) < 3:
        return None
    return ring


def _opening_ring(ax, ay, bx, by, length, base_z, height_mm, opening: dict) -> list[list[float]] | None:
    """Return a void ring (4 world points, mm) for one opening, or None if the
    opening parameters are degenerate / out of bounds. ``z0``/``z1`` are sill /
    head heights measured from THIS level's floor; the ring sits at base_z + z."""
    try:
        s0 = float(opening.get("s0"))
        s1 = float(opening.get("s1"))
        z0 = float(opening.get("z0", 0.0))
        z1 = float(opening.get("z1"))
    except (TypeError, ValueError):
        return None
    s0, s1 = sorted((s0, s1))
    z0, z1 = sorted((z0, z1))
    # Keep the void strictly inside the panel so framing has material to attach.
    margin = core.MIN_EDGE_LENGTH_MM
    s0 = max(margin, s0)
    s1 = min(length - margin, s1)
    z0 = max(margin, z0)
    z1 = min(height_mm - margin, z1)
    if s1 - s0 < margin or z1 - z0 < margin:
        return None
    ux, uy = (bx - ax) / length, (by - ay) / length

    def at(s: float, z: float) -> list[float]:
        return [ax + ux * s, ay + uy * s, base_z + z]

    return [at(s0, z0), at(s1, z0), at(s1, z1), at(s0, z1)]


def build_traced_model(
    levels: list[dict],
    project_name: str = "plan_png",
    *,
    stud: dict | None = None,
) -> core.ProcessedModel:
    """Turn traced storeys into a ``ProcessedModel`` of vertical wall panels
    (with openings), stacked at each level's base elevation, ready for the
    existing framing pipeline.

    ``levels`` is a list of storeys, each a dict::

        {"base_mm": 0, "height_mm": 2700, "segments": [<segment>, ...]}

    and each segment::

        {"a": [x, y], "b": [x, y], "layer": "MUR_EXT" | "MUR_INT",
         "openings": [{"s0": .., "s1": .., "z0": .., "z1": ..}, ...]}

    Coordinates are millimetres, plan view. Opening ``z0``/``z1`` are measured
    from the storey floor; the panel itself spans base_mm .. base_mm+height_mm.
    ``floors`` / ``roofs`` entries are closed plan contours and become
    horizontal PLANCHER / TOITURE slab panels at ``base_mm + z``.
    """
    default_spec = _stud_spec(stud)
    sections: dict[str, core.ProfileSpec] = {}

    elements: list[core.ElementReport] = []
    index = 0
    for level in levels:
        base = float(level.get("base_mm", 0.0) or 0.0)
        height = float(level.get("height_mm", 0.0) or 0.0)
        if height < core.MIN_EDGE_LENGTH_MM:
            continue
        top = base + height
        for segment in level.get("segments", []) or []:
            a = segment.get("a") or []
            b = segment.get("b") or []
            if len(a) < 2 or len(b) < 2:
                continue
            ax, ay = float(a[0]), float(a[1])
            bx, by = float(b[0]), float(b[1])
            length = ((bx - ax) ** 2 + (by - ay) ** 2) ** 0.5
            if length < core.MIN_EDGE_LENGTH_MM:
                continue
            layer = _normalize_layer(segment.get("layer"))
            spec = _spec_from_profile(segment.get("profile"), default_spec)
            section_name = spec.section_name()
            sections.setdefault(section_name, spec)
            outer = [
                [ax, ay, base],
                [bx, by, base],
                [bx, by, top],
                [ax, ay, top],
            ]
            rings = [outer]
            for opening in segment.get("openings", []) or []:
                ring = _opening_ring(ax, ay, bx, by, length, base, height, opening)
                if ring is not None:
                    rings.append(ring)
            elements.append(core.ElementReport(
                guid=f"PNG_{index}",
                ifc_type="PNGWall",
                name=f"Mur {index + 1}",
                category="wall",
                profile_section=section_name,
                profile_saf=spec.saf_profile(),
                profile_source="png-trace",
                layer=layer,
                rings=rings,
            ))
            index += 1

        # PLANCHER contours: horizontal slab panels at the level base by default.
        for floor in level.get("floors", level.get("planchers", [])) or []:
            ring = _horizontal_panel_ring(floor, base)
            if ring is None:
                continue
            spec = _spec_from_profile(floor.get("profile"), default_spec)
            section_name = spec.section_name()
            sections.setdefault(section_name, spec)
            elements.append(core.ElementReport(
                guid=f"PNG_{index}",
                ifc_type="PNGFloor",
                name=f"Plancher {index + 1}",
                category="slab",
                profile_section=section_name,
                profile_saf=spec.saf_profile(),
                profile_source="png-trace",
                layer=core.LAYER_FLOOR,
                rings=[ring],
            ))
            index += 1

        # TOITURE contours: horizontal roof panels, usually at level top.
        for roof in level.get("roofs", level.get("toitures", [])) or []:
            ring = _horizontal_panel_ring(roof, base)
            if ring is None:
                continue
            spec = _spec_from_profile(roof.get("profile"), default_spec)
            section_name = spec.section_name()
            sections.setdefault(section_name, spec)
            elements.append(core.ElementReport(
                guid=f"PNG_{index}",
                ifc_type="PNGRoof",
                name=f"Toiture {index + 1}",
                category="slab",
                profile_section=section_name,
                profile_saf=spec.saf_profile(),
                profile_source="png-trace",
                layer=core.LAYER_ROOF,
                rings=[ring],
            ))
            index += 1

        # FERME (truss) contours, layer FERME -> usable by Anthony Build trusses.
        for fe in level.get("ferme", []) or []:
            pts = fe.get("pts") or []
            if len(pts) < 2:
                continue
            spec = _spec_from_profile(fe.get("profile"), default_spec)
            section_name = spec.section_name()
            if str(fe.get("type") or "horizontal").lower() == "vertical":
                depth = float(fe.get("depth", 500.0) or 500.0)
                z0 = base + float(fe.get("z", 0.0) or 0.0)
                z1 = z0 + depth
                for p, q in zip(pts, pts[1:]):
                    if len(p) < 2 or len(q) < 2:
                        continue
                    px, py, qx, qy = float(p[0]), float(p[1]), float(q[0]), float(q[1])
                    if (px - qx) ** 2 + (py - qy) ** 2 < core.MIN_EDGE_LENGTH_MM ** 2:
                        continue
                    sections.setdefault(section_name, spec)
                    elements.append(core.ElementReport(
                        guid=f"PNG_{index}", ifc_type="PNGFerme", name=f"Treillis {index + 1}",
                        category="wall", profile_section=section_name,
                        profile_saf=spec.saf_profile(), profile_source="png-trace",
                        layer="FERME",
                        rings=[[[px, py, z0], [qx, qy, z0], [qx, qy, z1], [px, py, z1]]]))
                    index += 1
            else:  # horizontal closed contour at z
                z = base + float(fe.get("z", height) or height)
                ring = [[float(p[0]), float(p[1]), z] for p in pts if len(p) >= 2]
                if len(ring) >= 2 and ring[0] == ring[-1]:
                    ring.pop()
                if len(ring) < 3:
                    continue
                sections.setdefault(section_name, spec)
                elements.append(core.ElementReport(
                    guid=f"PNG_{index}", ifc_type="PNGFerme", name=f"Treillis {index + 1}",
                    category="slab", profile_section=section_name,
                    profile_saf=spec.saf_profile(), profile_source="png-trace",
                    layer="FERME", rings=[ring]))
                index += 1

    if not elements:
        raise ValueError("Aucun mur valide tracé.")
    if not sections:
        sections[default_spec.section_name()] = default_spec
    return core.ProcessedModel(
        model=None,
        graph=core.Graph(),
        sections=sections,
        elements=elements,
        project_name=project_name,
        source_mode="png_trace",
    )


def segments_from_polyline(points: list, layer: str = core.LAYER_EXTERIOR_WALL,
                           closed: bool = True) -> list[dict]:
    """Helper: split a polyline (list of [x, y]) into segment dicts. ``closed``
    appends the closing edge back to the first point. Openings are added later
    per segment by the caller."""
    pts = [(float(p[0]), float(p[1])) for p in points]
    if closed and len(pts) >= 3 and pts[0] != pts[-1]:
        pts.append(pts[0])
    return [
        {"a": list(pts[i]), "b": list(pts[i + 1]), "layer": layer, "openings": []}
        for i in range(len(pts) - 1)
    ]


def opening_truss_bars(
    levels: list[dict],
    *,
    stud: dict | None = None,
    target_angle_deg: float = 47.0,
    min_imposte_mm: float = 150.0,
) -> tuple[list[dict], dict[str, core.ProfileSpec]]:
    """For every opening, build a Warren truss in its 'imposte' — the strip
    above the opening, between its head (z1) and the wall top. Returns
    (bars, specs): each bar is {p1, p2, section, layer, normal} in world mm; the
    diagonal angle is kept near ``target_angle_deg`` (clamped to 40-55°).

    Geometry is the same convention as build_traced_model so the truss lands in
    the wall plane. The endpoint adds these bars to the graph (it computes each
    member's local axes from ``normal`` and the bar direction)."""
    default_spec = _stud_spec(stud)
    bars: list[dict] = []
    specs: dict[str, core.ProfileSpec] = {}

    for level in levels:
        base = float(level.get("base_mm", 0.0) or 0.0)
        height = float(level.get("height_mm", 0.0) or 0.0)
        if height < core.MIN_EDGE_LENGTH_MM:
            continue
        top_z = base + height
        for seg in level.get("segments", []) or []:
            a = seg.get("a") or []
            b = seg.get("b") or []
            if len(a) < 2 or len(b) < 2:
                continue
            ax, ay = float(a[0]), float(a[1])
            bx, by = float(b[0]), float(b[1])
            dx, dy = bx - ax, by - ay
            seg_len = math.hypot(dx, dy)
            if seg_len < core.MIN_EDGE_LENGTH_MM:
                continue
            ux, uy = dx / seg_len, dy / seg_len
            normal = [uy, -ux, 0.0]                 # horizontal, perpendicular to the wall
            layer = _normalize_layer(seg.get("layer"))
            spec = _spec_from_profile(seg.get("profile"), default_spec)
            section_name = spec.section_name()

            for opening in seg.get("openings", []) or []:
                try:
                    s0 = float(opening["s0"]); s1 = float(opening["s1"])
                    z1 = float(opening["z1"])
                except (KeyError, TypeError, ValueError):
                    continue
                s0, s1 = sorted((s0, s1))
                width = s1 - s0
                imposte = height - z1               # head -> wall top
                if width < core.MIN_EDGE_LENGTH_MM or imposte < min_imposte_mm:
                    continue
                zb, zt = base + z1, top_z

                def at(s: float, z: float) -> list[float]:
                    return [ax + ux * s, ay + uy * s, z]

                # bay count: full-bay diagonal run = width/n; pick n for ~target angle
                run_target = imposte / math.tan(math.radians(target_angle_deg))
                n = max(1, round(width / run_target)) if run_target > 1e-6 else 1
                angle_of = lambda nb: math.degrees(math.atan2(imposte, width / nb))
                while n > 1 and angle_of(n) > 55:
                    n -= 1
                while n < 40 and angle_of(n) < 40:
                    n += 1

                pairs = [
                    (at(s0, zb), at(s1, zb)),   # bottom chord (lintel)
                    (at(s0, zt), at(s1, zt)),   # top chord
                    (at(s0, zb), at(s0, zt)),   # left post
                    (at(s1, zb), at(s1, zt)),   # right post
                ]
                for i in range(n):              # Warren zig-zag (pairs of diagonals)
                    xl = s0 + i * (width / n)
                    xr = s0 + (i + 1) * (width / n)
                    if i % 2 == 0:
                        pairs.append((at(xl, zb), at(xr, zt)))
                    else:
                        pairs.append((at(xl, zt), at(xr, zb)))

                specs[section_name] = spec
                for p1, p2 in pairs:
                    bars.append({"p1": p1, "p2": p2, "section": section_name,
                                 "layer": layer, "normal": list(normal)})
    return bars, specs


def panel_framing_settings(
    pm: core.ProcessedModel,
    spacing_mm: float = core.EXTERIOR_WALL_STUD_SPACING_MM,
    *,
    enabled: bool = True,
    layers: tuple[str, ...] = (core.LAYER_EXTERIOR_WALL, core.LAYER_INTERIOR_WALL, core.LAYER_FLOOR, core.LAYER_ROOF),
    midrail: bool = True,
    direction: str = "auto",
) -> dict:
    """Panel-framing settings for EVERY traced wall panel.

    Shaped exactly like the session ``panel_framing`` dict consumed by
    ``app._rebuild_graph_from_reports``. With ``enabled=False`` only the wall
    edges (chords) are built -- "juste les bords", validated before framing.
    """
    layer_list = list(layers)
    panel_ids = [f"{report.guid}:0" for report in pm.elements]
    return {
        "enabled": bool(enabled),
        "spacing_mm": float(spacing_mm),
        "direction": direction,
        "layers": layer_list,
        "midrail": bool(midrail),
        "panel_ids": panel_ids,
        "panel_configs": [
            {
                "panel_id": panel_id,
                "spacing_mm": float(spacing_mm),
                "layers": layer_list,
                "direction": direction,
                "midrail": bool(midrail),
            }
            for panel_id in panel_ids
        ],
    }
