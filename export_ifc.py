"""Export a ProcessedModel graph (bars) to an IFC file for 3D visual checking.

Each graph member is written as an ``IfcMember`` with a swept C-shape (or
rectangular) section extruded along its axis. Members are grouped per calque
through an ``IfcPresentationLayerAssignment`` so a viewer can toggle / colour
each layer (MUR_EXT, MUR_INT, TOITURE, PLANCHER, FERME, ...).

The goal is a lightweight, openable IFC to verify positions, profiles and
entraxes in any IFC viewer -- not a production structural model.
"""
from __future__ import annotations

from pathlib import Path

import numpy as np
import ifcopenshell
import ifcopenshell.api

import ifc_to_scia_saf as core


# Per-layer colour (RGB 0-1) so the viewer separates calques at a glance.
_LAYER_COLORS = {
    "MUR_EXT": (0.20, 0.55, 0.85),
    "MUR_INT": (0.45, 0.75, 0.95),
    "TOITURE": (0.85, 0.45, 0.30),
    "PLANCHER": (0.85, 0.78, 0.45),
    "FERME": (0.55, 0.80, 0.45),
    "AUTRES": (0.65, 0.65, 0.70),
}
_DEFAULT_COLOR = (0.70, 0.70, 0.75)


def _perp_refdirection(direction: np.ndarray, hint: np.ndarray | None) -> np.ndarray:
    """Return a unit vector perpendicular to ``direction``.

    Uses ``hint`` (the member lcs_y) when it is not parallel to the axis,
    otherwise falls back to a stable arbitrary perpendicular.
    """
    direction = direction / float(np.linalg.norm(direction))
    if hint is not None:
        hint = np.asarray(hint, dtype=float)
        perp = hint - direction * float(np.dot(hint, direction))
        if float(np.linalg.norm(perp)) > 1e-6:
            return perp / float(np.linalg.norm(perp))
    fallback = np.array([1.0, 0.0, 0.0])
    if abs(float(np.dot(fallback, direction))) > 0.9:
        fallback = np.array([0.0, 1.0, 0.0])
    perp = fallback - direction * float(np.dot(fallback, direction))
    return perp / float(np.linalg.norm(perp))


def _make_profile(f, spec: core.ProfileSpec | None, section: str):
    """Build a 2D profile entity for the member section."""
    if spec is not None and spec.H and spec.B:
        depth = float(spec.H)
        width = float(spec.B)
        girth = float(spec.lip or 0)
        thickness = float(spec.t or max(1.0, min(width, depth) * 0.05))
        if girth > 0 and thickness > 0 and thickness < min(width, depth) / 2:
            return f.create_entity(
                "IfcCShapeProfileDef",
                ProfileType="AREA",
                ProfileName=section or spec.section_name(),
                Depth=depth,
                Width=width,
                WallThickness=thickness,
                Girth=girth,
            )
        return f.create_entity(
            "IfcRectangleProfileDef",
            ProfileType="AREA",
            ProfileName=section or spec.section_name(),
            XDim=width,
            YDim=depth,
        )
    # Unknown profile: a thin generic bar so it is still visible.
    return f.create_entity(
        "IfcRectangleProfileDef",
        ProfileType="AREA",
        ProfileName=section or "bar",
        XDim=50.0,
        YDim=100.0,
    )


def export_graph_to_ifc(pm: core.ProcessedModel, out_path: Path,
                        project_name: str | None = None) -> Path:
    out_path = Path(out_path)
    project_name = project_name or pm.project_name or out_path.stem

    f = ifcopenshell.api.run("project.create_file", version="IFC4")
    project = ifcopenshell.api.run(
        "root.create_entity", f, ifc_class="IfcProject", name=project_name)
    length_unit = ifcopenshell.api.run(
        "unit.add_si_unit", f, unit_type="LENGTHUNIT", prefix="MILLI")
    ifcopenshell.api.run("unit.assign_unit", f, units=[length_unit])
    model_ctx = ifcopenshell.api.run("context.add_context", f, context_type="Model")
    body_ctx = ifcopenshell.api.run(
        "context.add_context", f, context_type="Model",
        context_identifier="Body", target_view="MODEL_VIEW", parent=model_ctx)

    site = ifcopenshell.api.run("root.create_entity", f, ifc_class="IfcSite", name="Site")
    building = ifcopenshell.api.run("root.create_entity", f, ifc_class="IfcBuilding", name="Building")
    storey = ifcopenshell.api.run(
        "root.create_entity", f, ifc_class="IfcBuildingStorey", name=project_name)
    ifcopenshell.api.run("aggregate.assign_object", f, products=[site], relating_object=project)
    ifcopenshell.api.run("aggregate.assign_object", f, products=[building], relating_object=site)
    ifcopenshell.api.run("aggregate.assign_object", f, products=[storey], relating_object=building)

    node_coords = {
        name: np.array([x, y, z], dtype=float)
        for name, x, y, z in pm.graph.nodes()
    }

    shapes_by_layer: dict[str, list] = {}
    count = 0
    for member in pm.graph.members():
        p1 = node_coords.get(member.n1)
        p2 = node_coords.get(member.n2)
        if p1 is None or p2 is None:
            continue
        axis = p2 - p1
        length = float(np.linalg.norm(axis))
        if length < core.MIN_EDGE_LENGTH_MM:
            continue
        direction = axis / length
        ref = _perp_refdirection(direction, np.asarray(member.lcs_y, dtype=float))

        spec = pm.sections.get(member.section)
        profile = _make_profile(f, spec, member.section)

        solid = f.create_entity(
            "IfcExtrudedAreaSolid",
            SweptArea=profile,
            Position=f.create_entity(
                "IfcAxis2Placement3D",
                Location=f.create_entity("IfcCartesianPoint", Coordinates=(0.0, 0.0, 0.0)),
            ),
            ExtrudedDirection=f.create_entity("IfcDirection", DirectionRatios=(0.0, 0.0, 1.0)),
            Depth=length,
        )
        shape = f.create_entity(
            "IfcShapeRepresentation",
            ContextOfItems=body_ctx,
            RepresentationIdentifier="Body",
            RepresentationType="SweptSolid",
            Items=[solid],
        )
        product_shape = f.create_entity(
            "IfcProductDefinitionShape", Representations=[shape])

        placement = f.create_entity(
            "IfcLocalPlacement",
            RelativePlacement=f.create_entity(
                "IfcAxis2Placement3D",
                Location=f.create_entity(
                    "IfcCartesianPoint", Coordinates=tuple(float(v) for v in p1)),
                Axis=f.create_entity(
                    "IfcDirection", DirectionRatios=tuple(float(v) for v in direction)),
                RefDirection=f.create_entity(
                    "IfcDirection", DirectionRatios=tuple(float(v) for v in ref)),
            ),
        )

        new_member = ifcopenshell.api.run(
            "root.create_entity", f, ifc_class="IfcMember",
            name=f"{member.layer}:{member.name}")
        new_member.ObjectPlacement = placement
        new_member.Representation = product_shape
        ifcopenshell.api.run(
            "spatial.assign_container", f, products=[new_member], relating_structure=storey)

        layer_name = str(member.layer or core.LAYER_FALLBACK).strip() or core.LAYER_FALLBACK
        shapes_by_layer.setdefault(layer_name, []).append(shape)
        count += 1

    if count == 0:
        raise ValueError("Aucune barre exploitable dans le modele charge.")

    for layer_name, shapes in shapes_by_layer.items():
        color = _LAYER_COLORS.get(layer_name.upper(), _DEFAULT_COLOR)
        style = f.create_entity(
            "IfcSurfaceStyle",
            Name=layer_name,
            Side="BOTH",
            Styles=[f.create_entity(
                "IfcSurfaceStyleRendering",
                SurfaceColour=f.create_entity(
                    "IfcColourRgb", Red=color[0], Green=color[1], Blue=color[2]),
                Transparency=0.0,
                ReflectanceMethod="NOTDEFINED",
            )],
        )
        for shape in shapes:
            f.create_entity(
                "IfcStyledItem", Item=shape.Items[0], Styles=[style])
        f.create_entity(
            "IfcPresentationLayerAssignment",
            Name=layer_name,
            AssignedItems=shapes,
        )

    f.write(str(out_path))
    return out_path
