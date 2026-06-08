"""Add user notes (3D comments) to an IFC file.

Each note becomes an ``IfcAnnotation`` placed at the picked world point: a small
cube so it is visible in any IFC viewer, with the comment stored on the entity
(Name / Description) and in a ``Commentaire`` property set. The original model
is otherwise untouched, so the saved IFC is the same model plus the notes.
"""
from __future__ import annotations

import uuid
from pathlib import Path

import ifcopenshell


def _guid() -> str:
    return ifcopenshell.guid.compress(uuid.uuid4().hex)


def _owner_history(model):
    histories = model.by_type("IfcOwnerHistory")
    return histories[0] if histories else None


def _body_context(model):
    for ctx in model.by_type("IfcGeometricRepresentationContext"):
        # Prefer a sub-context, else the main model context.
        if ctx.is_a("IfcGeometricRepresentationSubContext"):
            return ctx
    ctxs = model.by_type("IfcGeometricRepresentationContext")
    return ctxs[0] if ctxs else None


def _spatial_container(model):
    for ifc_type in ("IfcBuildingStorey", "IfcBuilding", "IfcSite", "IfcSpace"):
        items = model.by_type(ifc_type)
        if items:
            return items[0]
    return None


def _box_representation(model, context, size: float):
    half = size / 2.0
    profile = model.create_entity(
        "IfcRectangleProfileDef",
        ProfileType="AREA",
        Position=model.create_entity(
            "IfcAxis2Placement2D",
            Location=model.create_entity("IfcCartesianPoint", Coordinates=(0.0, 0.0)),
        ),
        XDim=float(size),
        YDim=float(size),
    )
    solid = model.create_entity(
        "IfcExtrudedAreaSolid",
        SweptArea=profile,
        Position=model.create_entity(
            "IfcAxis2Placement3D",
            Location=model.create_entity("IfcCartesianPoint", Coordinates=(0.0, 0.0, -half)),
        ),
        ExtrudedDirection=model.create_entity("IfcDirection", DirectionRatios=(0.0, 0.0, 1.0)),
        Depth=float(size),
    )
    shape = model.create_entity(
        "IfcShapeRepresentation",
        ContextOfItems=context,
        RepresentationIdentifier="Body",
        RepresentationType="SweptSolid",
        Items=[solid],
    )
    _apply_red_style(model, solid)
    return model.create_entity("IfcProductDefinitionShape", Representations=[shape]), shape


def _apply_red_style(model, solid) -> None:
    """Best-effort red colour so notes stand out; ignored if it fails."""
    try:
        colour = model.create_entity("IfcColourRgb", Red=0.95, Green=0.30, Blue=0.25)
        rendering = model.create_entity(
            "IfcSurfaceStyleRendering",
            SurfaceColour=colour,
            ReflectanceMethod="NOTDEFINED",
        )
        surface_style = model.create_entity(
            "IfcSurfaceStyle", Side="BOTH", Styles=[rendering])
        if model.schema == "IFC2X3":
            assignment = model.create_entity(
                "IfcPresentationStyleAssignment", Styles=[surface_style])
            model.create_entity("IfcStyledItem", Item=solid, Styles=[assignment])
        else:
            model.create_entity("IfcStyledItem", Item=solid, Styles=[surface_style])
    except Exception:
        pass


def _placement(model, point) -> object:
    return model.create_entity(
        "IfcLocalPlacement",
        RelativePlacement=model.create_entity(
            "IfcAxis2Placement3D",
            Location=model.create_entity(
                "IfcCartesianPoint",
                Coordinates=tuple(float(v) for v in point),
            ),
        ),
    )


def _attach_comment(model, owner, annotation, comment: str) -> None:
    try:
        prop = model.create_entity(
            "IfcPropertySingleValue",
            Name="Texte",
            NominalValue=model.create_entity("IfcText", str(comment)),
        )
        pset = model.create_entity(
            "IfcPropertySet",
            GlobalId=_guid(),
            OwnerHistory=owner,
            Name="Commentaire",
            HasProperties=[prop],
        )
        model.create_entity(
            "IfcRelDefinesByProperties",
            GlobalId=_guid(),
            OwnerHistory=owner,
            RelatedObjects=[annotation],
            RelatingPropertyDefinition=pset,
        )
    except Exception:
        pass


def _presentation_layer_map(model) -> dict[int, str]:
    rep_to_layer: dict[int, str] = {}
    for assignment in model.by_type("IfcPresentationLayerAssignment"):
        name = str(assignment.Name or "").strip()
        if not name:
            continue
        for item in assignment.AssignedItems or []:
            try:
                rep_to_layer[item.id()] = name
            except Exception:
                continue
    return rep_to_layer


def _element_layer(element, rep_to_layer: dict[int, str]) -> str:
    representation = getattr(element, "Representation", None)
    if representation is not None:
        for rep in representation.Representations or []:
            try:
                name = rep_to_layer.get(rep.id())
            except Exception:
                name = None
            if name:
                return name
    return "Autres"


def _layer_info_from_rows(rows: list[dict]) -> dict[str, dict]:
    """One info record per calque (entraxe / OSB), from the edited table."""
    info: dict[str, dict] = {}
    for row in rows or []:
        layer = str(row.get("layer") or "").strip()
        if not layer or layer in info:
            continue
        info[layer] = {
            "Calque": layer,
            "Entraxe": str(row.get("spacing") or "").strip(),
            "OSB": str(row.get("osb") or "").strip(),
            "Ep_OSB": str(row.get("osb_ep") or "").strip(),
            "Panneau_OSB": str(row.get("osb_panneau") or "").strip(),
        }
    return info


def _attach_pset(model, owner, element, name: str, values: dict) -> None:
    try:
        props = []
        for key, val in values.items():
            if val in (None, ""):
                continue
            props.append(model.create_entity(
                "IfcPropertySingleValue", Name=key,
                NominalValue=model.create_entity("IfcText", str(val))))
        if not props:
            return
        pset = model.create_entity(
            "IfcPropertySet", GlobalId=_guid(), OwnerHistory=owner,
            Name=name, HasProperties=props)
        model.create_entity(
            "IfcRelDefinesByProperties", GlobalId=_guid(), OwnerHistory=owner,
            RelatedObjects=[element], RelatingPropertyDefinition=pset)
    except Exception:
        pass


def add_annotations(source_ifc: Path, annotations: list[dict], out_path: Path,
                   rows: list[dict] | None = None) -> int:
    """Write ``out_path`` = source IFC + notes + table info on every element.

    annotations: list of {x, y, z, comment, size?, guid?}.
    rows: the edited table rows (calque/entraxe/OSB...) stamped per element so
    the exported IFC carries every piece of information clearly.
    Returns the number of notes added."""
    model = ifcopenshell.open(str(source_ifc))
    owner = _owner_history(model)
    context = _body_context(model)
    container = _spatial_container(model)

    # ----- Stamp the table info onto every structural element, per calque ----
    layer_info = _layer_info_from_rows(rows or [])
    if layer_info:
        rep_to_layer = _presentation_layer_map(model)
        for ifc_type in ("IfcMember", "IfcBeam", "IfcColumn", "IfcPlate"):
            for element in model.by_type(ifc_type):
                layer = _element_layer(element, rep_to_layer)
                info = layer_info.get(layer)
                if info:
                    _attach_pset(model, owner, element, "Anthony Intra", info)

    created = []
    for index, ann in enumerate(annotations, start=1):
        try:
            point = (float(ann["x"]), float(ann["y"]), float(ann["z"]))
        except (KeyError, TypeError, ValueError):
            continue
        comment = str(ann.get("comment") or "").strip()
        # A clearly visible marker (min 250 mm) so it shows in every viewer.
        size = max(float(ann.get("size") or 0), 250.0)
        product_shape = None
        if context is not None:
            product_shape, _shape = _box_representation(model, context, size)
        name = f"NOTE {index}: {comment}" if comment else f"NOTE {index}"
        if len(name) > 120:
            name = name[:119] + "…"
        # IfcBuildingElementProxy (a real object) is always rendered & listed
        # in the model tree -- unlike IfcAnnotation, which BIMvision hides.
        marker = model.create_entity(
            "IfcBuildingElementProxy",
            GlobalId=_guid(),
            OwnerHistory=owner,
            Name=name,
            Description=comment,
            ObjectPlacement=_placement(model, point),
            Representation=product_shape,
        )
        _attach_comment(model, owner, marker, comment)
        # Professional link: also stamp the comment onto the picked element
        # itself, so selecting that bar in any IFC viewer shows the note.
        guids = []
        raw_guids = ann.get("guids") or []
        if isinstance(raw_guids, str):
            raw_guids = [raw_guids]
        for raw_guid in [ann.get("guid"), *raw_guids]:
            guid = str(raw_guid or "").strip()
            if guid and guid not in guids:
                guids.append(guid)
        for guid in guids:
            try:
                element = model.by_guid(guid)
            except Exception:
                element = None
            if element is not None:
                _attach_comment(model, owner, element, comment)
        created.append(marker)

    if created and container is not None:
        model.create_entity(
            "IfcRelContainedInSpatialStructure",
            GlobalId=_guid(),
            OwnerHistory=owner,
            Name="Notes",
            RelatedElements=created,
            RelatingStructure=container,
        )

    model.write(str(out_path))
    return len(created)
