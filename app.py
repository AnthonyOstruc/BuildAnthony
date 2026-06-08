"""DAP -> SCIA local app.

Launches a Flask server on 127.0.0.1 and opens a pywebview window pointing
at it. Workflow:
    1. user uploads an IFC file
    2. backend parses it -> meshes (for the 3D viewer) + beam segments
       (for the structural overlay)
    3. user inspects and clicks "Valider et exporter"
    4. backend writes the SCIA XML export

Run modes:
    python app.py                 -> pywebview window (default)
    python app.py --browser       -> serve on 127.0.0.1:5173 if available,
                                     otherwise the next free port, and open
                                     the user's browser (useful for dev /
                                     debugging)
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import traceback
import uuid
import webbrowser
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Iterable

import ifcopenshell
import ifcopenshell.geom
import ifcopenshell.util.element
import numpy as np
from flask import Flask, jsonify, render_template, request, send_file, send_from_directory

import ifc_to_scia_saf as core
import png_trace
import truss as truss_module
from profile_catalog import ProfileCatalog

HOST = "127.0.0.1"
PORT = 5173
PORT_SCAN_LIMIT = 50
# When frozen by PyInstaller, bundled resources (templates/static/data) live
# under sys._MEIPASS, while user data (projects, history) lives next to the .exe.
if getattr(sys, "frozen", False):
    BASE_DIR = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    APP_ROOT_DIR = Path(sys.executable).resolve().parent
else:
    BASE_DIR = Path(__file__).resolve().parent
    APP_ROOT_DIR = BASE_DIR
PROFILE_CATALOG = ProfileCatalog.load(
    BASE_DIR / "static" / "data" / "profiles_c_cd_library.json"
)
# Folder of reusable note images (drop your images here, named as you like).
NOTES_IMAGES_DIR = BASE_DIR / "notes_images"
NOTES_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
# Per-source note history: each archived version keeps notes.json + modele.ifc
# under historique/<scia|vertex>/<timestamp>/ so old notes survive a model swap.
HISTORY_DIR = APP_ROOT_DIR / "historique"

# Anthony Intra project files use a dedicated extension so they can be
# double-clicked to open the app (Windows file association). The content is
# plain JSON (the same project payload).
PROJECT_EXT = ".kaboom"
# A .kaboom passed on the command line (double-click) is loaded on startup.
STARTUP_PROJECT: dict[str, object] = {"path": None}
SAF_UPDATE_IGNORED_GROUPS = "StructuralLoad"
SCIA_XML_DEF_TEMPLATES = (
    BASE_DIR / "testxml.xml.def",
    BASE_DIR / "SenImport_diagonals.xml.def",
)
SCIA_BRIDGE_PROJECT = BASE_DIR / "scia_bridge" / "SciaBridge.csproj"
SCIA_BRIDGE_EXE = BASE_DIR / "scia_bridge" / "bin" / "Release" / "net48" / "SciaBridge.exe"


def _default_scia_system_path() -> str:
    candidates = [
        r"C:\Program Files\SCIA\Engineer26.0",
        r"C:\Program Files\SCIA\Engineer25.0",
        r"C:\Program Files\SCIA\Engineer24.0",
        r"C:\Program Files\SCIA\Engineer22.1",
        r"C:\Program Files\SCIA\Engineer22.0",
        r"C:\Program Files\SCIA\Engineer21.1",
        r"C:\Program Files\SCIA\Engineer19.1",
    ]
    return next((path for path in candidates if Path(path).exists()), candidates[0])


_DEFAULT_SCIA_SYSTEM_PATH = _default_scia_system_path()
SCIA_SYSTEM_PATH = Path(os.environ.get("SCIA_SYSTEM_DIR", _DEFAULT_SCIA_SYSTEM_PATH))
SCIA_OPENAPI_DIR = Path(os.environ.get("SCIA_OPENAPI_DIR", str(SCIA_SYSTEM_PATH / "OpenAPI_dll")))

# Default Three.js material colors per IFC type (RGB 0-1)
DEFAULT_COLORS: dict[str, tuple[float, float, float]] = {
    "IfcWall":              (0.55, 0.55, 0.60),
    "IfcWallStandardCase":  (0.55, 0.55, 0.60),
    "IfcSlab":              (0.85, 0.78, 0.55),
    "IfcRoof":              (0.85, 0.78, 0.55),
    "IfcDoor":              (0.55, 0.35, 0.20),
    "IfcWindow":            (0.40, 0.65, 0.85),
    "IfcBuildingElementPart": (0.65, 0.55, 0.45),
    "IfcBuildingElementProxy": (0.50, 0.50, 0.50),
    "IfcPlate":             (0.70, 0.70, 0.75),
    "IfcCovering":          (0.80, 0.75, 0.65),
}

# Layer colors for the beam overlay (RGB 0-1, kept high-saturation to pop)
LAYER_COLORS: dict[str, tuple[float, float, float]] = {
    "MUR_EXT":   (0.20, 0.80, 0.30),   # green
    "MUR_INT":   (0.40, 0.80, 1.00),   # light blue
    "TOITURE":   (0.70, 0.35, 0.95),   # mauve / purple
    "PLANCHER":  (1.00, 0.90, 0.10),   # yellow
    "FERME":     (1.00, 0.55, 0.10),   # orange
    "AUTRES":    (0.60, 0.60, 0.60),   # neutral grey
}

INTERFACE_MIN_LENGTH_MM = 10.0
INTERFACE_PLANE_TOL_MM = 3.0
INTERFACE_UNIQUE_TOL_MM = 0.5
INTERFACE_PARALLEL_EPS = 1e-8
MESH_PARENT_PROJECT_MAX_MM = 2500.0
PANEL_FRAMING_LAYERS = ("MUR_EXT", "MUR_INT", "TOITURE", "PLANCHER")
OPENING_HEADER_LAYERS = PANEL_FRAMING_LAYERS
PANEL_FRAMING_DIRECTIONS = {"auto", "vertical", "horizontal", "long", "short"}
LOAD_DISTRIBUTION_DIRECTIONS = {"x", "y", "two_way"}
FACADE_OPENING_MIN_WIDTH_MM = 900.0
FACADE_OPENING_MIN_HEIGHT_MM = 1200.0
FACADE_OPENING_MIN_AREA_MM2 = 2_000_000.0
FACADE_OPENING_COORD_TOL_MM = 35.0
FACADE_OPENING_BOUNDARY_RATIO = 0.55
PANEL_FRAMING_DIRECTION_ALIASES = {
    "length": "long",
    "longueur": "long",
    "largeur": "short",
    "width": "short",
    "rail": "auto",
    "rail bas": "auto",
    "lisse": "auto",
    "lisse basse": "auto",
}


def _default_panel_framing_settings() -> dict:
    return {
        "enabled": False,
        "spacing_mm": core.EXTERIOR_WALL_STUD_SPACING_MM,
        "direction": "long",
        "layers": list(PANEL_FRAMING_LAYERS),
        "midrail": True,
        "panel_ids": [],
        "panel_configs": [],
    }


def _default_opening_header_doubling_settings() -> dict:
    return {
        "enabled": False,
        "opening_ids": [],
        "offset_mm": 40.0,
    }


def _default_beam_doubling_settings() -> dict:
    return {
        "enabled": False,
        "beam_names": [],
        "offset_mm": 40.0,
    }


def _default_load_distribution_panel_settings() -> dict:
    return {
        "enabled": False,
        "load_direction": "x",
        "panel_configs": [],
        "wind_excluded_panel_ids": [],
    }


def _normalize_panel_framing_direction(value, default: str = "auto") -> str:
    direction = str(value or default or "auto").strip().lower()
    direction = PANEL_FRAMING_DIRECTION_ALIASES.get(direction, direction)
    return direction if direction in PANEL_FRAMING_DIRECTIONS else default


def _normalize_bool(value, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on", "oui"}:
            return True
        if normalized in {"0", "false", "no", "off", "non"}:
            return False
    return bool(value)


@dataclass
class Session:
    ifc_path: Path
    pm: core.ProcessedModel
    xml_def_source: Path | None = None
    disabled_panel_ids: set[str] = field(default_factory=set)
    adjustment_snapshots: dict[str, dict] = field(default_factory=dict)
    panel_framing: dict = field(default_factory=_default_panel_framing_settings)
    opening_header_doubling: dict = field(default_factory=_default_opening_header_doubling_settings)
    beam_doubling: dict = field(default_factory=_default_beam_doubling_settings)
    load_distribution_panels: dict = field(default_factory=_default_load_distribution_panel_settings)
    beam_doubling_original_sections: dict[str, str] = field(default_factory=dict)
    opening_header_double_count: int = 0
    opening_header_double_opening_count: int = 0
    beam_double_count: int = 0
    mur_ext_foot_releases: bool = False
    mur_ext_foot_release_count: int = 0
    mur_ext_foot_support_count: int = 0
    load_distribution_panel_count: int = 0


STATE: dict[str, Session] = {}   # single-user, only "current"
# Anthony Intra keeps two independent source slots so a SCIA IFC and a VERTEX
# IFC can stay loaded side by side (one per sub-tab). Each slot holds its own
# source_path / source_name for export + annotation saving.
INTRA_SOURCES = ("scia", "vertex")
INTRA_STATE: dict[str, dict] = {key: {} for key in INTRA_SOURCES}


def _intra_slot(source) -> dict:
    """Return the per-tab source slot ('scia' or 'vertex'), defaulting to scia."""
    key = str(source or "scia").strip().lower()
    if key not in INTRA_SOURCES:
        key = "scia"
    slot = INTRA_STATE.get(key)
    if not isinstance(slot, dict):
        slot = {}
        INTRA_STATE[key] = slot
    return slot


# The "current project" per tab: the folder of the saved project .json. History
# and the PowerPoint live next to that file. Until a project is saved/opened,
# there is no home and nothing is archived globally.
INTRA_PROJECT: dict[str, dict | None] = {key: None for key in INTRA_SOURCES}


def _project_key(source) -> str:
    key = str(source or "scia").strip().lower()
    return key if key in INTRA_SOURCES else "scia"


def _set_project_home(source, json_path) -> None:
    p = Path(str(json_path))
    INTRA_PROJECT[_project_key(source)] = {"dir": str(p.parent), "name": p.stem}


def _project_home(source):
    """(project_dir, project_stem) for this tab, or None if no project is set."""
    info = INTRA_PROJECT.get(_project_key(source))
    if not info:
        return None
    folder = Path(info["dir"])
    if not folder.is_dir():
        return None
    return folder, str(info["name"])


app = Flask(__name__,
            template_folder=str(BASE_DIR / "templates"),
            static_folder=str(BASE_DIR / "static"))
# Force-disable HTML/JS/CSS caching: pywebview / Edge WebView2 keeps stale
# copies for hours otherwise, and a "Ctrl+Shift+R" inside the pywebview
# window does not always bust them.
app.config["TEMPLATES_AUTO_RELOAD"] = True
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0

# Quiet console: drop the per-request access log lines and the dev-server
# banner -- they clutter the terminal and tell us nothing useful.
import logging as _logging
_logging.getLogger("werkzeug").setLevel(_logging.ERROR)
try:
    import flask.cli
    flask.cli.show_server_banner = lambda *args, **kwargs: None
except Exception:
    pass


def _safe_project_filename(name: str, fallback: str = "anthony_intra_projet") -> str:
    stem = Path(str(name or "")).stem.strip() or fallback
    cleaned = "".join(c if c.isalnum() or c in "._- " else "_" for c in stem).strip()
    return cleaned or fallback


@app.after_request
def _no_cache_headers(response):
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


class NativeDialogs:
    def _window(self):
        try:
            import webview
        except ImportError:
            return None
        return webview.windows[0] if webview.windows else None

    def choose_scia_folder(self) -> dict:
        window = self._window()
        if window is None:
            return {"ok": False, "error": "Dialogue natif indisponible en mode navigateur"}
        try:
            import webview
            default_dir = SCIA_SYSTEM_PATH.parent if SCIA_SYSTEM_PATH.parent.exists() else Path.home()
            result = window.create_file_dialog(
                webview.FOLDER_DIALOG,
                directory=str(default_dir),
            )
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        if not result:
            return {"ok": False, "cancelled": True}
        return {"ok": True, "path": str(Path(result[0]))}

    def choose_esa_file(self) -> dict:
        window = self._window()
        if window is None:
            return {"ok": False, "error": "Dialogue natif indisponible en mode navigateur"}
        try:
            import webview
            result = window.create_file_dialog(
                webview.OPEN_DIALOG,
                directory=str(Path.home()),
                allow_multiple=False,
                file_types=("Projet SCIA (*.esa)", "Tous les fichiers (*.*)"),
            )
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        if not result:
            return {"ok": False, "cancelled": True}
        return {"ok": True, "path": str(Path(result[0]))}

    def save_intra_original_ifc(self, source="scia") -> dict:
        window = self._window()
        if window is None:
            return {"ok": False, "error": "Dialogue natif indisponible en mode navigateur"}
        slot = _intra_slot(source)
        source_path = Path(str(slot.get("source_path") or ""))
        source_name = str(slot.get("source_name") or source_path.name or "modele.ifc")
        if not source_path.exists() or source_path.suffix.lower() != ".ifc":
            return {"ok": False, "error": "Charge d'abord un IFC source."}
        try:
            import webview
            default_dir = Path.home() / "Desktop"
            if not default_dir.exists():
                default_dir = Path.home()
            result = window.create_file_dialog(
                webview.SAVE_DIALOG,
                directory=str(default_dir),
                save_filename=source_name,
                file_types=("IFC (*.ifc)", "Tous les fichiers (*.*)"),
            )
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        if not result:
            return {"ok": False, "cancelled": True}
        raw_path = result[0] if isinstance(result, (list, tuple)) else result
        out_path = Path(str(raw_path))
        if out_path.suffix.lower() != ".ifc":
            out_path = out_path.with_suffix(".ifc")
        try:
            shutil.copyfile(source_path, out_path)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "path": str(out_path)}

    def save_intra_project_json(self, project, source="scia") -> dict:
        window = self._window()
        if window is None:
            return {"ok": False, "error": "Dialogue natif indisponible en mode navigateur"}
        if not isinstance(project, dict):
            return {"ok": False, "error": "Projet JSON invalide."}
        source_name = str(
            project.get("source_file")
            or _intra_slot(source).get("source_name")
            or project.get("project_name")
            or "anthony_intra"
        )
        try:
            import webview
            default_dir = APP_ROOT_DIR if APP_ROOT_DIR.exists() else BASE_DIR
            default_name = f"{_safe_project_filename(source_name)}{PROJECT_EXT}"
            result = window.create_file_dialog(
                webview.SAVE_DIALOG,
                directory=str(default_dir),
                save_filename=default_name,
                file_types=(f"Projet Anthony Intra (*{PROJECT_EXT})", "Tous les fichiers (*.*)"),
            )
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        if not result:
            return {"ok": False, "cancelled": True}
        raw_path = result[0] if isinstance(result, (list, tuple)) else result
        out_path = Path(str(raw_path))
        if out_path.suffix.lower() != PROJECT_EXT:
            out_path = out_path.with_suffix(PROJECT_EXT)
        payload = {
            **project,
            "saved_at": datetime.now().isoformat(timespec="seconds"),
            "app_root": str(APP_ROOT_DIR),
        }
        try:
            out_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        # This saved file becomes the project home: history + PowerPoint go here.
        _set_project_home(source, out_path)
        return {"ok": True, "path": str(out_path), "project_dir": str(out_path.parent),
                "project_name": out_path.stem}

    def open_intra_project(self, source="scia") -> dict:
        """Native open of a project .json. Sets it as the current project home so
        its history + PowerPoint are found, and returns the project to load."""
        window = self._window()
        if window is None:
            return {"ok": False, "error": "Dialogue natif indisponible en mode navigateur"}
        try:
            import webview
            default_dir = APP_ROOT_DIR if APP_ROOT_DIR.exists() else BASE_DIR
            result = window.create_file_dialog(
                webview.OPEN_DIALOG,
                directory=str(default_dir),
                allow_multiple=False,
                file_types=(f"Projet Anthony Intra (*{PROJECT_EXT})",
                            "Projet JSON (*.json)", "Tous les fichiers (*.*)"),
            )
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        if not result:
            return {"ok": False, "cancelled": True}
        raw_path = result[0] if isinstance(result, (list, tuple)) else result
        path = Path(str(raw_path))
        try:
            project = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            return {"ok": False, "error": f"Lecture projet: {exc}"}
        _set_project_home(source, path)
        return {"ok": True, "project": project, "path": str(path),
                "project_dir": str(path.parent), "project_name": path.stem}

    def save_intra_annotated_ifc(self, annotations, rows=None, source="scia") -> dict:
        window = self._window()
        if window is None:
            return {"ok": False, "error": "Dialogue natif indisponible en mode navigateur"}
        slot = _intra_slot(source)
        source_path = Path(str(slot.get("source_path") or ""))
        source_name = str(slot.get("source_name") or source_path.name or "modele.ifc")
        if not source_path.exists() or source_path.suffix.lower() != ".ifc":
            return {"ok": False, "error": "Charge d'abord un IFC source."}
        try:
            import webview
            default_dir = Path.home() / "Desktop"
            if not default_dir.exists():
                default_dir = Path.home()
            default_name = Path(source_name).stem + "_notes.ifc"
            result = window.create_file_dialog(
                webview.SAVE_DIALOG,
                directory=str(default_dir),
                save_filename=default_name,
                file_types=("IFC (*.ifc)", "Tous les fichiers (*.*)"),
            )
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        if not result:
            return {"ok": False, "cancelled": True}
        raw_path = result[0] if isinstance(result, (list, tuple)) else result
        out_path = Path(str(raw_path))
        if out_path.suffix.lower() != ".ifc":
            out_path = out_path.with_suffix(".ifc")
        try:
            import annotate_ifc
            annotate_ifc.add_annotations(source_path, annotations or [], out_path, rows=rows or [])
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "path": str(out_path)}


# ---------------------------------------------------------------------------
# IFC mesh extraction for the viewer
# ---------------------------------------------------------------------------

def _color_for_element(element) -> list[float]:
    for ifc_type, color in DEFAULT_COLORS.items():
        if element.is_a(ifc_type):
            return list(color)
    return [0.7, 0.7, 0.7]


def _color_for_layer(layer: str) -> list[float]:
    key = str(layer or "").strip().upper()
    return list(LAYER_COLORS.get(key, (0.72, 0.72, 0.78)))


def _unit_vector_or_none(value) -> np.ndarray | None:
    try:
        vec = np.asarray(value, dtype=float)
    except Exception:
        return None
    if vec.ndim == 0 or vec.size < 3:
        return None
    vec = vec[:3]
    length = float(np.linalg.norm(vec))
    if length < 1e-9:
        return None
    return vec / length


def _fallback_member_axes(axis_dir: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    up = np.array([0.0, 0.0, 1.0], dtype=float)
    if abs(float(np.dot(axis_dir, up))) > 0.9:
        up = np.array([0.0, 1.0, 0.0], dtype=float)
    y_dir = np.cross(up, axis_dir)
    y_dir = y_dir / float(np.linalg.norm(y_dir))
    z_dir = np.cross(axis_dir, y_dir)
    z_dir = z_dir / float(np.linalg.norm(z_dir))
    return y_dir, z_dir


def _member_mesh_axes(member: core.Member, axis_dir: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    y_dir = _unit_vector_or_none(member.lcs_y)
    if y_dir is not None:
        y_dir = y_dir - float(np.dot(y_dir, axis_dir)) * axis_dir
        y_len = float(np.linalg.norm(y_dir))
        y_dir = y_dir / y_len if y_len >= 1e-9 else None

    z_dir = _unit_vector_or_none(member.plane_normal)
    if z_dir is not None:
        z_dir = z_dir - float(np.dot(z_dir, axis_dir)) * axis_dir
        if y_dir is not None:
            z_dir = z_dir - float(np.dot(z_dir, y_dir)) * y_dir
        z_len = float(np.linalg.norm(z_dir))
        z_dir = z_dir / z_len if z_len >= 1e-9 else None

    if y_dir is None and z_dir is not None:
        y_dir = np.cross(z_dir, axis_dir)
        y_len = float(np.linalg.norm(y_dir))
        y_dir = y_dir / y_len if y_len >= 1e-9 else None
    if z_dir is None and y_dir is not None:
        z_dir = np.cross(axis_dir, y_dir)
        z_len = float(np.linalg.norm(z_dir))
        z_dir = z_dir / z_len if z_len >= 1e-9 else None

    if y_dir is None or z_dir is None:
        return _fallback_member_axes(axis_dir)
    return y_dir, z_dir


_BOX_PRISM_FACES = [
    0, 2, 1, 0, 3, 2,
    4, 5, 6, 4, 6, 7,
    0, 1, 5, 0, 5, 4,
    1, 2, 6, 1, 6, 5,
    2, 3, 7, 2, 7, 6,
    3, 0, 4, 3, 4, 7,
]

_PROFILE_MIN_THICKNESS_MM = 0.5
_PROFILE_FALLBACK_THICKNESS_MM = 4.0

# Standard IPE dimensions used only when an IFC/SAF source keeps the name but
# not the flange thickness. Values are millimetres: H, B, web t, flange t.
_IPE_DIMS_MM = {
    80: (80.0, 46.0, 3.8, 5.2),
    100: (100.0, 55.0, 4.1, 5.7),
    120: (120.0, 64.0, 4.4, 6.3),
    140: (140.0, 73.0, 4.7, 6.9),
    160: (160.0, 82.0, 5.0, 7.4),
    180: (180.0, 91.0, 5.3, 8.0),
    200: (200.0, 100.0, 5.6, 8.5),
    220: (220.0, 110.0, 5.9, 9.2),
    240: (240.0, 120.0, 6.2, 9.8),
    270: (270.0, 135.0, 6.6, 10.2),
    300: (300.0, 150.0, 7.1, 10.7),
    330: (330.0, 160.0, 7.5, 11.5),
    360: (360.0, 170.0, 8.0, 12.7),
    400: (400.0, 180.0, 8.6, 13.5),
    450: (450.0, 190.0, 9.4, 14.6),
    500: (500.0, 200.0, 10.2, 16.0),
    550: (550.0, 210.0, 11.1, 17.2),
    600: (600.0, 220.0, 12.0, 19.0),
}


def _positive_mm(value: object, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if not np.isfinite(number) or number <= 0:
        return default
    return number


def _profile_text(spec: core.ProfileSpec | None, section: str) -> str:
    if spec is None:
        return str(section or "")
    parts = [
        str(section or ""),
        str(getattr(spec, "family", "") or ""),
        str(getattr(spec, "designation", "") or ""),
        str(getattr(spec, "source", "") or ""),
    ]
    try:
        parts.append(spec.profile_designation("."))
    except Exception:
        pass
    return " ".join(part for part in parts if part)


def _profile_family_name(spec: core.ProfileSpec | None) -> str:
    if spec is None:
        return ""
    family = str(getattr(spec, "family", "") or "C").strip().upper()
    return "CD" if family in {"CD", "DC"} else family


def _append_box_prism(
    verts: list[float],
    faces: list[int],
    p1: np.ndarray,
    p2: np.ndarray,
    y_dir: np.ndarray,
    z_dir: np.ndarray,
    y0: float,
    y1: float,
    z0: float,
    z1: float,
) -> bool:
    if y1 < y0:
        y0, y1 = y1, y0
    if z1 < z0:
        z0, z1 = z1, z0
    if y1 - y0 < 1e-6 or z1 - z0 < 1e-6:
        return False
    base_index = len(verts) // 3
    offsets = [(y0, z0), (y1, z0), (y1, z1), (y0, z1)]
    for base in (p1, p2):
        for y_value, z_value in offsets:
            point = base + y_value * y_dir + z_value * z_dir
            verts.extend([float(point[0]), float(point[1]), float(point[2])])
    faces.extend(base_index + index for index in _BOX_PRISM_FACES)
    return True


def _append_centered_rect_profile(
    verts: list[float],
    faces: list[int],
    p1: np.ndarray,
    p2: np.ndarray,
    y_dir: np.ndarray,
    z_dir: np.ndarray,
    h_mm: float,
    b_mm: float,
) -> bool:
    h = max(h_mm / 1000.0, 0.03)
    b = max(b_mm / 1000.0, 0.03)
    return _append_box_prism(
        verts, faces, p1, p2, y_dir, z_dir,
        -b * 0.5, b * 0.5,
        -h * 0.5, h * 0.5,
    )


def _append_c_profile(
    verts: list[float],
    faces: list[int],
    p1: np.ndarray,
    p2: np.ndarray,
    y_dir: np.ndarray,
    z_dir: np.ndarray,
    h_mm: float,
    b_mm: float,
    lip_mm: float,
    t_mm: float,
    mirror_y: bool = False,
) -> bool:
    h = h_mm / 1000.0
    b = b_mm / 1000.0
    t = max(t_mm, _PROFILE_MIN_THICKNESS_MM) / 1000.0
    lip = max(lip_mm, t_mm) / 1000.0
    if h <= 2.0 * t or b <= t:
        return _append_centered_rect_profile(verts, faces, p1, p2, y_dir, z_dir, h_mm, b_mm)

    half_h = h * 0.5
    lip = min(lip, h - t)
    sign = -1.0 if mirror_y else 1.0

    def y(value: float) -> float:
        return sign * value

    added = False
    added |= _append_box_prism(verts, faces, p1, p2, y_dir, z_dir, y(0.0), y(t), -half_h, half_h)
    added |= _append_box_prism(verts, faces, p1, p2, y_dir, z_dir, y(t), y(b), half_h - t, half_h)
    added |= _append_box_prism(verts, faces, p1, p2, y_dir, z_dir, y(t), y(b), -half_h, -half_h + t)
    if lip > t:
        added |= _append_box_prism(
            verts, faces, p1, p2, y_dir, z_dir,
            y(b - t), y(b), half_h - lip, half_h - t,
        )
        added |= _append_box_prism(
            verts, faces, p1, p2, y_dir, z_dir,
            y(b - t), y(b), -half_h + t, -half_h + lip,
        )
    return added


def _append_rhs_profile(
    verts: list[float],
    faces: list[int],
    p1: np.ndarray,
    p2: np.ndarray,
    y_dir: np.ndarray,
    z_dir: np.ndarray,
    h_mm: float,
    b_mm: float,
    t_mm: float,
) -> bool:
    h = h_mm / 1000.0
    b = b_mm / 1000.0
    t = max(t_mm, _PROFILE_MIN_THICKNESS_MM) / 1000.0
    if h <= 2.0 * t or b <= 2.0 * t:
        return _append_centered_rect_profile(verts, faces, p1, p2, y_dir, z_dir, h_mm, b_mm)
    hy = b * 0.5
    hz = h * 0.5
    added = False
    added |= _append_box_prism(verts, faces, p1, p2, y_dir, z_dir, -hy, -hy + t, -hz, hz)
    added |= _append_box_prism(verts, faces, p1, p2, y_dir, z_dir, hy - t, hy, -hz, hz)
    added |= _append_box_prism(verts, faces, p1, p2, y_dir, z_dir, -hy + t, hy - t, hz - t, hz)
    added |= _append_box_prism(verts, faces, p1, p2, y_dir, z_dir, -hy + t, hy - t, -hz, -hz + t)
    return added


def _append_i_profile(
    verts: list[float],
    faces: list[int],
    p1: np.ndarray,
    p2: np.ndarray,
    y_dir: np.ndarray,
    z_dir: np.ndarray,
    h_mm: float,
    b_mm: float,
    web_t_mm: float,
    flange_t_mm: float,
) -> bool:
    h = h_mm / 1000.0
    b = b_mm / 1000.0
    tw = max(web_t_mm, _PROFILE_MIN_THICKNESS_MM) / 1000.0
    tf = max(flange_t_mm, _PROFILE_MIN_THICKNESS_MM) / 1000.0
    if h <= 2.0 * tf or b <= tw:
        return _append_centered_rect_profile(verts, faces, p1, p2, y_dir, z_dir, h_mm, b_mm)
    hy = b * 0.5
    hz = h * 0.5
    added = False
    added |= _append_box_prism(verts, faces, p1, p2, y_dir, z_dir, -tw * 0.5, tw * 0.5, -hz + tf, hz - tf)
    added |= _append_box_prism(verts, faces, p1, p2, y_dir, z_dir, -hy, hy, hz - tf, hz)
    added |= _append_box_prism(verts, faces, p1, p2, y_dir, z_dir, -hy, hy, -hz, -hz + tf)
    return added


def _append_round_profile(
    verts: list[float],
    faces: list[int],
    p1: np.ndarray,
    p2: np.ndarray,
    y_dir: np.ndarray,
    z_dir: np.ndarray,
    diameter_mm: float,
    segments: int = 20,
) -> bool:
    radius = max(diameter_mm / 2000.0, 0.001)
    if radius <= 0:
        return False
    segments = max(8, int(segments))
    base_index = len(verts) // 3
    for base in (p1, p2):
        for index in range(segments):
            angle = 2.0 * np.pi * index / segments
            point = base + radius * np.cos(angle) * y_dir + radius * np.sin(angle) * z_dir
            verts.extend([float(point[0]), float(point[1]), float(point[2])])
    center_1 = len(verts) // 3
    verts.extend([float(p1[0]), float(p1[1]), float(p1[2])])
    center_2 = len(verts) // 3
    verts.extend([float(p2[0]), float(p2[1]), float(p2[2])])
    for index in range(segments):
        nxt = (index + 1) % segments
        a = base_index + index
        b = base_index + nxt
        c = base_index + segments + nxt
        d = base_index + segments + index
        faces.extend([a, b, c, a, c, d])
        faces.extend([center_1, b, a])
        faces.extend([center_2, d, c])
    return True


def _ipe_dims_from_text(text: str) -> tuple[float, float, float, float] | None:
    match = re.search(r"\bIPE\s*[-_ ]?(\d{2,3})\b", text, re.IGNORECASE)
    if not match:
        return None
    return _IPE_DIMS_MM.get(int(match.group(1)))


def _rhs_dims_from_text(text: str) -> tuple[float, float, float] | None:
    match = re.search(
        r"\b(?:CF)?RHS\s*[-_ ]?(\d+(?:[.,]\d+)?)\s*[xX]"
        r"\s*(\d+(?:[.,]\d+)?)\s*[xX]\s*(\d+(?:[.,]\d+)?)",
        text,
        re.IGNORECASE,
    )
    if not match:
        return None
    b, h, t = (float(value.replace(",", ".")) for value in match.groups())
    return h, b, t


def _round_diameter_from_text(text: str) -> float | None:
    match = re.search(r"\b(?:RD|RND|CHS)\s*[-_ ]?(\d+(?:[.,]\d+)?)\b", text, re.IGNORECASE)
    if not match:
        return None
    return float(match.group(1).replace(",", "."))


def _append_profile_mesh(
    verts: list[float],
    faces: list[int],
    spec: core.ProfileSpec | None,
    section: str,
    p1: np.ndarray,
    p2: np.ndarray,
    y_dir: np.ndarray,
    z_dir: np.ndarray,
) -> bool:
    text = _profile_text(spec, section)
    family = _profile_family_name(spec)
    h_mm = _positive_mm(getattr(spec, "H", 0) if spec is not None else 0.0)
    b_mm = _positive_mm(getattr(spec, "B", 0) if spec is not None else 0.0)
    lip_mm = _positive_mm(getattr(spec, "lip", 0) if spec is not None else 0.0)
    t_mm = _positive_mm(getattr(spec, "t", 0) if spec is not None else 0.0)

    is_double_c = family in {"CD", "DC"} or re.search(
        r"\b(?:CS_)?(?:CD|DC)[-_]?\d",
        text,
        re.IGNORECASE,
    )
    is_single_c = (
        family == "C"
        and h_mm > 0
        and b_mm > 0
        and lip_mm > 0
        and t_mm > 0
    )
    if is_single_c or is_double_c:
        if h_mm <= 0:
            h_mm = 89.0
        if b_mm <= 0:
            b_mm = 51.0
        if lip_mm <= 0:
            lip_mm = 16.0
        if t_mm <= 0:
            t_mm = 1.2
        added = _append_c_profile(
            verts, faces, p1, p2, y_dir, z_dir,
            h_mm, b_mm, lip_mm, t_mm,
            mirror_y=False,
        )
        if is_double_c:
            added |= _append_c_profile(
                verts, faces, p1, p2, y_dir, z_dir,
                h_mm, b_mm, lip_mm, t_mm,
                mirror_y=True,
            )
        return added

    rhs_dims = _rhs_dims_from_text(text) if h_mm <= 0 or b_mm <= 0 or t_mm <= 0 else None
    if family in {"RHS", "SHS"} or rhs_dims is not None or "RHS" in text.upper():
        if rhs_dims is not None:
            h_mm, b_mm, t_mm = rhs_dims
        if h_mm <= 0:
            h_mm = b_mm or 80.0
        if b_mm <= 0:
            b_mm = h_mm
        if t_mm <= 0:
            t_mm = _PROFILE_FALLBACK_THICKNESS_MM
        return _append_rhs_profile(verts, faces, p1, p2, y_dir, z_dir, h_mm, b_mm, t_mm)

    ipe_dims = _ipe_dims_from_text(text)
    if family.startswith("I") or ipe_dims is not None:
        flange_t_mm = _positive_mm(getattr(spec, "flange_t", 0) if spec is not None else 0.0)
        if ipe_dims is not None:
            ipe_h, ipe_b, ipe_tw, ipe_tf = ipe_dims
            h_mm = h_mm or ipe_h
            b_mm = b_mm or ipe_b
            t_mm = t_mm or ipe_tw
            flange_t_mm = flange_t_mm or ipe_tf
        if h_mm <= 0:
            h_mm = 200.0
        if b_mm <= 0:
            b_mm = h_mm * 0.5
        if t_mm <= 0:
            t_mm = max(h_mm * 0.025, _PROFILE_FALLBACK_THICKNESS_MM)
        if flange_t_mm <= 0:
            flange_t_mm = max(t_mm * 1.5, h_mm * 0.04)
        return _append_i_profile(
            verts, faces, p1, p2, y_dir, z_dir,
            h_mm, b_mm, t_mm, flange_t_mm,
        )

    diameter_mm = _round_diameter_from_text(text)
    if family in {"RND", "RD", "CHS"} or diameter_mm is not None:
        if diameter_mm is None:
            diameter_mm = h_mm or b_mm or (2.0 * t_mm if t_mm > 0 else 20.0)
        return _append_round_profile(verts, faces, p1, p2, y_dir, z_dir, diameter_mm)

    return _append_centered_rect_profile(
        verts, faces, p1, p2, y_dir, z_dir,
        h_mm or 80.0,
        b_mm or 45.0,
    )


def lightweight_member_meshes(pm: core.ProcessedModel) -> list[dict]:
    """Fast prism view for IFCs that were converted from analytical bars.

    Full IFC tessellation can be very slow for Vertex/SCIA-style frame exports.
    The member axis still comes from the analytical graph, but the cross-section
    shape is reconstructed from ProfileSpec so C/DC/IPE/RHS/RD profiles remain
    recognizable in the calques-profils viewport.
    """
    nodes = {
        name: np.array([x, y, z], dtype=float) / 1000.0
        for name, x, y, z in pm.graph.nodes()
    }
    meshes: list[dict] = []
    for member in pm.graph.members():
        p1 = nodes.get(member.n1)
        p2 = nodes.get(member.n2)
        if p1 is None or p2 is None:
            continue
        visual_offset = np.asarray(
            getattr(member, "visual_offset", (0.0, 0.0, 0.0)),
            dtype=float,
        ) / 1000.0
        p1 = p1 + visual_offset
        p2 = p2 + visual_offset
        axis = p2 - p1
        length = float(np.linalg.norm(axis))
        if length < 1e-6:
            continue
        axis_dir = axis / length
        y_dir, z_dir = _member_mesh_axes(member, axis_dir)
        spec = pm.sections.get(member.section)
        verts: list[float] = []
        faces: list[int] = []
        if not _append_profile_mesh(
            verts, faces, spec, member.section,
            p1, p2, y_dir, z_dir,
        ):
            continue
        panel_ref = member.panel_ids[0] if member.panel_ids else ""
        guid = panel_ref.split(":", 1)[0] if panel_ref else f"BAR_{member.name}"
        label = member.panel_labels[0] if member.panel_labels else member.name
        meshes.append({
            "type": "AnalyticalMember",
            "name": label,
            "guid": guid,
            "layer": member.layer,
            "verts": verts,
            "faces": faces,
            "color": _color_for_layer(member.layer),
            "lightweight": True,
            "section": member.section,
            # Same readable name as the table (e.g. "C150x51x16x2"), so the
            # legend's per-section toggles match the profile column.
            "profile": _member_mesh_profile_label(spec, member.section),
        })
    return meshes


def _member_mesh_profile_label(spec, section: str) -> str:
    try:
        from layers_profiles_desktop import display_profile_name
        return display_profile_name(spec, section)
    except Exception:
        if spec is not None:
            return spec.profile_designation(".")
        return section


def _plane_from_report(report: core.ElementReport):
    if report.skipped or not report.rings or len(report.rings[0]) < 3:
        return None
    outer = [np.asarray(p, dtype=float) for p in report.rings[0]]
    normal = core._clean_plane_normal(core.polygon_normal(outer))
    offset = float(np.mean([float(np.dot(normal, p)) for p in outer]))
    return normal, offset


def _mesh_projection_context(pm: core.ProcessedModel | None) -> dict:
    if pm is None:
        return {
            "by_guid": {},
            "candidates": [],
            "opening_parent": {},
            "fill_parent": {},
            "aggregate_parent": {},
            "target_guids": set(),
        }
    by_guid: dict[str, list[tuple[np.ndarray, float]]] = {}
    candidates: list[tuple[np.ndarray, float]] = []
    target_guids = {report.guid for report in pm.elements if not report.skipped}
    for report in pm.elements:
        plane = _plane_from_report(report)
        if plane is None:
            continue
        by_guid.setdefault(report.guid, []).append(plane)
        candidates.append(plane)
        try:
            element = pm.model.by_guid(report.guid)
        except Exception:
            element = None
        if element is not None:
            parent = ifcopenshell.util.element.get_aggregate(element)
            if parent is not None:
                by_guid.setdefault(parent.GlobalId, []).append(plane)

    opening_parent = {
        rel.RelatedOpeningElement.GlobalId: rel.RelatingBuildingElement.GlobalId
        for rel in pm.model.by_type("IfcRelVoidsElement")
    }
    fill_parent = {}
    for rel in pm.model.by_type("IfcRelFillsElement"):
        opening_guid = rel.RelatingOpeningElement.GlobalId
        parent_guid = opening_parent.get(opening_guid)
        if parent_guid:
            fill_parent[rel.RelatedBuildingElement.GlobalId] = parent_guid
    aggregate_parent = {}
    for rel in pm.model.by_type("IfcRelAggregates"):
        parent_guid = rel.RelatingObject.GlobalId
        if parent_guid not in by_guid:
            continue
        for child in rel.RelatedObjects:
            if child.GlobalId not in target_guids:
                aggregate_parent[child.GlobalId] = parent_guid
    return {
        "by_guid": by_guid,
        "candidates": candidates,
        "opening_parent": opening_parent,
        "fill_parent": fill_parent,
        "aggregate_parent": aggregate_parent,
        "target_guids": target_guids,
    }


def _best_plane(
    planes: list[tuple[np.ndarray, float]],
    verts_mm: np.ndarray,
) -> tuple[np.ndarray, float] | None:
    if not planes:
        return None
    return min(
        planes,
        key=lambda plane: float(np.mean(np.abs(verts_mm @ plane[0] - plane[1]))),
    )


def _project_element_mesh_to_parent_plane(
    element,
    verts_m: np.ndarray,
    context: dict,
) -> tuple[np.ndarray, bool]:
    if element is None:
        return verts_m, False

    verts_mm = verts_m * 1000.0
    by_guid = context.get("by_guid", {})
    parent_guid = None
    if element.is_a("IfcOpeningElement"):
        parent_guid = context.get("opening_parent", {}).get(element.GlobalId)
    else:
        parent_guid = context.get("fill_parent", {}).get(element.GlobalId)
    if parent_guid is None:
        parent_guid = context.get("aggregate_parent", {}).get(element.GlobalId)

    can_project = (
        parent_guid is not None
        or element.is_a("IfcDoor")
        or element.is_a("IfcWindow")
        or element.is_a("IfcOpeningElement")
    )
    if not can_project or element.GlobalId in context.get("target_guids", set()):
        return verts_m, False

    plane = None
    if parent_guid:
        plane = _best_plane(by_guid.get(parent_guid, []), verts_mm)
    if plane is None:
        plane = _best_plane(context.get("candidates", []), verts_mm)
        if plane is not None:
            mean_distance = float(np.mean(np.abs(verts_mm @ plane[0] - plane[1])))
            if mean_distance > MESH_PARENT_PROJECT_MAX_MM:
                plane = None
    if plane is None:
        return verts_m, False

    normal, offset = plane
    projected_mm = np.asarray([
        core._project_to_plane(point, normal, offset) for point in verts_mm
    ], dtype=float)
    return projected_mm / 1000.0, True


def extract_meshes(model, pm: core.ProcessedModel | None = None) -> list[dict]:
    """Tessellate every product with geometry and return a list of dicts
    ready for Three.js BufferGeometry."""
    settings = ifcopenshell.geom.settings()
    settings.set("use-world-coords", True)
    projection_context = _mesh_projection_context(pm)
    try:
        it = ifcopenshell.geom.iterator(settings, model)
    except Exception:
        return []
    meshes: list[dict] = []
    if not it.initialize():
        return meshes
    while True:
        shape = it.get()
        try:
            element = model.by_id(shape.id)
        except Exception:
            element = None
        g = shape.geometry
        verts_np = np.asarray(g.verts, dtype=float).reshape(-1, 3)
        projected_to_parent = False
        if len(verts_np):
            verts_np, projected_to_parent = _project_element_mesh_to_parent_plane(
                element, verts_np, projection_context,
            )
        verts = verts_np.reshape(-1).tolist()  # flat [x,y,z,x,y,z,...]
        faces = list(g.faces)              # flat triangle indices
        color = _color_for_element(element) if element is not None else [0.7, 0.7, 0.7]
        if verts and faces:
            meshes.append({
                "type": element.is_a() if element else "Unknown",
                "name": (element.Name or "") if element else "",
                "guid": element.GlobalId if element else "",
                "verts": verts,
                "faces": faces,
                "color": color,
                "projected_to_parent": projected_to_parent,
            })
        if not it.next():
            break
    return meshes


def beam_segments(pm: core.ProcessedModel) -> list[dict]:
    """Return one entry per beam: endpoints in meters + layer + section + lcs."""
    out: list[dict] = []
    nodes = {name: (x, y, z) for name, x, y, z in pm.graph.nodes()}
    for mb in pm.graph.members():
        x1, y1, z1 = nodes[mb.n1]
        x2, y2, z2 = nodes[mb.n2]
        spec = pm.sections.get(mb.section)
        out.append({
            "name": mb.name,
            "p1": [x1 / 1000.0, y1 / 1000.0, z1 / 1000.0],
            "p2": [x2 / 1000.0, y2 / 1000.0, z2 / 1000.0],
            "layer": mb.layer,
            "section": mb.section,
            "profile": spec.saf_profile() if spec else mb.section,
            "profile_dims": ({
                "H": spec.H,
                "B": spec.B,
                "lip": spec.lip,
                "t": spec.t,
                "flange_t": getattr(spec, "flange_t", 0.0),
                "family": _profile_family_name(spec),
            } if spec else {}),
            "lcs_y": list(mb.lcs_y),         # inward dir (= opening direction)
            "normal": list(mb.plane_normal), # web direction
            "panel_id": mb.panel_ids[0] if mb.panel_ids else "",
            "panel_ids": list(mb.panel_ids),
            "panel_labels": list(mb.panel_labels),
            "release_ends": mb.release_ends,
            "visual_offset": [float(v) / 1000.0 for v in getattr(mb, "visual_offset", (0.0, 0.0, 0.0))],
        })
    return out


def point_supports(pm: core.ProcessedModel) -> list[dict]:
    nodes = {name: (x, y, z) for name, x, y, z in pm.graph.nodes()}
    out = []
    for support in pm.graph.supports():
        point = nodes.get(support.node)
        if point is None:
            continue
        x, y, z = point
        out.append({
            "name": support.name,
            "node": support.node,
            "p": [x / 1000.0, y / 1000.0, z / 1000.0],
            "type": support.support_type,
            "layer": support.layer,
            "ux": support.ux,
            "uy": support.uy,
            "uz": support.uz,
            "fix": support.fix,
            "fiy": support.fiy,
            "fiz": support.fiz,
        })
    return out


def _is_member_only_ifc(pm: core.ProcessedModel) -> bool:
    """Return true when the IFC was handled as an analytical member model.

    SCIA/Vertex frame exports can store bars as IfcMember/IfcBeam/IfcColumn
    solids. In that case the graph is the useful view and full tessellation is
    slow while adding little information.
    """
    if getattr(pm, "source_mode", "") == "ifc_members":
        return True
    model = getattr(pm, "model", None)
    if model is None:
        return False
    try:
        members = model.by_type("IfcMember")
        other_structural = []
        for type_name in (
            "IfcBeam", "IfcColumn", "IfcWall", "IfcWallStandardCase",
            "IfcSlab", "IfcRoof", "IfcPlate", "IfcDoor", "IfcWindow",
        ):
            other_structural.extend(model.by_type(type_name))
    except Exception:
        return False
    return bool(members) and not other_structural


def panel_boundaries(
    pm: core.ProcessedModel,
    disabled_panel_ids: set[str] | None = None,
) -> list[dict]:
    """Return active panel boundaries in meters for picking/highlighting."""
    disabled_panel_ids = disabled_panel_ids or set()
    panels: list[dict] = []
    for element_index, report in enumerate(pm.elements):
        if report.skipped:
            continue
        outer = [np.asarray(p, dtype=float) for p in report.rings[0]] if report.rings else []
        parent_normal = (
            core._clean_plane_normal(core.polygon_normal(outer))
            if len(outer) >= 3 else None
        )
        parent_offset = (
            float(np.mean([float(np.dot(parent_normal, p)) for p in outer]))
            if parent_normal is not None else 0.0
        )
        for ring_index, ring in enumerate(report.rings):
            if len(ring) < 3:
                continue
            panel_id = f"{report.guid}:{ring_index}"
            points_mm = [np.asarray(p, dtype=float) for p in ring]
            if ring_index > 0 and parent_normal is not None:
                points_mm = [
                    core._project_to_plane(p, parent_normal, parent_offset)
                    for p in points_mm
                ]
                normal = parent_normal
            else:
                normal = core._clean_plane_normal(core.polygon_normal(points_mm))
            centroid = core.polygon_centroid(points_mm)
            area_m2 = core._polygon_area_3d(points_mm) / 1_000_000.0
            pts = np.asarray(points_mm, dtype=float)
            panels.append({
                "id": panel_id,
                "display": f"P{len(panels) + 1}",
                "disabled": panel_id in disabled_panel_ids,
                "element_index": element_index,
                "ring_index": ring_index,
                "is_void": ring_index > 0,
                "guid": report.guid,
                "ifc_type": report.ifc_type,
                "name": report.name,
                "category": report.category,
                "layer": report.layer,
                "section": report.profile_section,
                "profile": report.profile_saf,
                "source": report.profile_source,
                "normal": normal.tolist(),
                "centroid": (centroid / 1000.0).tolist(),
                "area_m2": area_m2,
                "bbox": {
                    "min": (pts.min(axis=0) / 1000.0).tolist(),
                    "max": (pts.max(axis=0) / 1000.0).tolist(),
                },
                "points": [[p[0] / 1000.0, p[1] / 1000.0, p[2] / 1000.0]
                           for p in points_mm],
            })
    return panels


def _panel_ref(pm: core.ProcessedModel, panel_id: str):
    try:
        guid, ring_text = panel_id.rsplit(":", 1)
        ring_index = int(ring_text)
    except (ValueError, TypeError):
        return None
    for report in pm.elements:
        if report.guid == guid and not report.skipped and ring_index < len(report.rings):
            return report, ring_index
    return None


def _line_from_planes(n1: np.ndarray, b1: float,
                      n2: np.ndarray, b2: float):
    direction = np.cross(n1, n2)
    denom = float(np.dot(direction, direction))
    if denom < INTERFACE_PARALLEL_EPS:
        return None
    point = (np.cross(n2, direction) * b1 + np.cross(direction, n1) * b2) / denom
    direction = direction / np.sqrt(denom)
    return point, direction


def _checked_plane_from_ring(ring: list[np.ndarray]) -> tuple[np.ndarray, float]:
    normal = core._clean_plane_normal(core.polygon_normal(ring))
    offset = float(np.mean([float(np.dot(normal, p)) for p in ring]))
    residual = max(abs(float(np.dot(normal, p)) - offset) for p in ring)
    if residual > INTERFACE_PLANE_TOL_MM:
        raise ValueError(f"Panneau non planaire ({residual:.1f} mm)")
    return normal, offset


def _line_intervals_on_ring(
    ring: list[np.ndarray],
    normal: np.ndarray,
    line_point: np.ndarray,
    line_dir: np.ndarray,
) -> list[tuple[float, float]]:
    side = np.cross(normal, line_dir)
    side_norm = float(np.linalg.norm(side))
    if side_norm < 1e-9:
        return []
    side = side / side_norm
    hits: list[float] = []
    for i, a in enumerate(ring):
        b = ring[(i + 1) % len(ring)]
        da = float(np.dot(a - line_point, side))
        db = float(np.dot(b - line_point, side))
        if abs(da) <= INTERFACE_UNIQUE_TOL_MM and abs(db) <= INTERFACE_UNIQUE_TOL_MM:
            hits.append(float(np.dot(a - line_point, line_dir)))
            hits.append(float(np.dot(b - line_point, line_dir)))
            continue
        if (da > INTERFACE_UNIQUE_TOL_MM and db > INTERFACE_UNIQUE_TOL_MM) or (
            da < -INTERFACE_UNIQUE_TOL_MM and db < -INTERFACE_UNIQUE_TOL_MM
        ):
            continue
        denom = da - db
        if abs(denom) <= 1e-12:
            continue
        t = da / denom
        if t < -1e-9 or t > 1.0 + 1e-9:
            continue
        p = a + min(1.0, max(0.0, t)) * (b - a)
        hits.append(float(np.dot(p - line_point, line_dir)))

    hits.sort()
    unique: list[float] = []
    for value in hits:
        if not unique or abs(value - unique[-1]) > INTERFACE_UNIQUE_TOL_MM:
            unique.append(value)
    intervals: list[tuple[float, float]] = []
    for i in range(0, len(unique) - 1, 2):
        start, end = unique[i], unique[i + 1]
        if end - start > INTERFACE_MIN_LENGTH_MM:
            intervals.append((start, end))
    return intervals


def _overlap_intervals(
    a: list[tuple[float, float]],
    b: list[tuple[float, float]],
) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    for ia in a:
        for ib in b:
            start = max(ia[0], ib[0])
            end = min(ia[1], ib[1])
            if end - start > INTERFACE_MIN_LENGTH_MM:
                out.append((start, end))
    return out


def _check_line_is_common_to_planes(
    n_a: np.ndarray,
    b_a: float,
    n_b: np.ndarray,
    b_b: float,
    line_point: np.ndarray,
    line_dir: np.ndarray,
    segments: list[tuple[float, float]],
) -> dict:
    dir_residual = max(
        abs(float(np.dot(n_a, line_dir))),
        abs(float(np.dot(n_b, line_dir))),
    )
    point_residual = 0.0
    for start, end in segments:
        for t in (start, (start + end) * 0.5, end):
            p = line_point + t * line_dir
            point_residual = max(
                point_residual,
                abs(float(np.dot(n_a, p)) - b_a),
                abs(float(np.dot(n_b, p)) - b_b),
            )
    if dir_residual > 1e-6 or point_residual > INTERFACE_PLANE_TOL_MM:
        raise ValueError("La droite calculee n'est pas commune aux deux plans")
    return {
        "direction_residual": float(dir_residual),
        "point_residual_mm": float(point_residual),
    }


def _interface_segments_between_rings(
    ring_a_raw: list[list[float]],
    ring_b_raw: list[list[float]],
) -> dict:
    ring_a = [np.asarray(p, dtype=float) for p in ring_a_raw]
    ring_b = [np.asarray(p, dtype=float) for p in ring_b_raw]
    if len(ring_a) < 3 or len(ring_b) < 3:
        raise ValueError("Panneau invalide")
    n_a, b_a = _checked_plane_from_ring(ring_a)
    n_b, b_b = _checked_plane_from_ring(ring_b)
    line = _line_from_planes(n_a, b_a, n_b, b_b)
    if line is None:
        separation = abs(float(np.dot(n_b, ring_a[0])) - b_b)
        if separation <= INTERFACE_PLANE_TOL_MM:
            raise ValueError("Plans confondus: pas de droite unique")
        raise ValueError("Plans paralleles: pas de droite")
    line_point, line_dir = line
    intervals_a = _line_intervals_on_ring(ring_a, n_a, line_point, line_dir)
    intervals_b = _line_intervals_on_ring(ring_b, n_b, line_point, line_dir)
    overlaps = _overlap_intervals(intervals_a, intervals_b)
    length_mm = sum(end - start for start, end in overlaps)
    if length_mm <= INTERFACE_MIN_LENGTH_MM:
        if not intervals_a or not intervals_b:
            raise ValueError("La droite d'intersection est hors contour")
        raise ValueError("Les contours ne partagent pas de segment sur la droite")
    residuals = _check_line_is_common_to_planes(
        n_a, b_a, n_b, b_b, line_point, line_dir, overlaps,
    )
    return {
        "line_point": [float(x) for x in line_point],
        "line_direction": [float(x) for x in line_dir],
        "segments": [[float(s), float(e)] for s, e in overlaps],
        "length_mm": float(length_mm),
        "check": residuals,
    }


def _adjust_ring_to_panel_plane(
    moving_ring: list[list[float]],
    target_ring: list[list[float]],
) -> dict:
    """Move the nearest edge of ``moving_ring`` onto the target panel plane.

    The move stays inside the moving panel plane: the nearest edge is projected
    onto the analytical line where both planes meet. Units are millimetres.
    """
    ring = [np.asarray(p, dtype=float) for p in moving_ring]
    target = [np.asarray(p, dtype=float) for p in target_ring]
    if len(ring) < 3 or len(target) < 3:
        raise ValueError("Panneau invalide")
    n_moving, b_moving = _checked_plane_from_ring(ring)
    n_target, b_target = _checked_plane_from_ring(target)
    line = _line_from_planes(n_moving, b_moving, n_target, b_target)
    if line is None:
        raise ValueError("Plans parallèles")
    line_point, line_dir = line
    side = np.cross(n_moving, line_dir)
    side_norm = float(np.linalg.norm(side))
    if side_norm < 1e-9:
        raise ValueError("Intersection dégénérée")
    side = side / side_norm
    distances = [float(np.dot(p - line_point, side)) for p in ring]

    # If the line already crosses the contour, no geometric readjustment is
    # needed here. The interface validator can use the existing contour.
    if min(distances) <= 0.0 <= max(distances):
        return {"changed": False, "distance_mm": 0.0, "moved_vertices": []}

    best = None
    for i in range(len(ring)):
        j = (i + 1) % len(ring)
        score = (abs(distances[i]) + abs(distances[j])) * 0.5
        if best is None or score < best[0]:
            best = (score, i, j)
    if best is None:
        raise ValueError("Aucune arête à réajuster")
    _, i, j = best
    adjusted = [p.copy() for p in ring]
    moved_vertices = []
    for idx in (i, j):
        adjusted[idx] = adjusted[idx] - distances[idx] * side
        moved_vertices.append(idx)
    moving_ring[:] = [[float(c) for c in p] for p in adjusted]
    return {
        "changed": True,
        "distance_mm": float(best[0]),
        "moved_vertices": moved_vertices,
    }


def _normalize_panel_framing_settings(payload: dict | None) -> dict:
    base = _default_panel_framing_settings()
    payload = payload or {}
    enabled = bool(payload.get("enabled", base["enabled"]))
    try:
        spacing_mm = float(payload.get("spacing_mm", base["spacing_mm"]))
    except (TypeError, ValueError):
        spacing_mm = base["spacing_mm"]
    spacing_mm = max(50.0, min(3000.0, spacing_mm))
    direction = _normalize_panel_framing_direction(
        payload.get("direction", base["direction"]),
        "auto",
    )
    has_layers = "layers" in payload
    raw_layers = payload.get("layers", base["layers"])
    if isinstance(raw_layers, str):
        raw_layers = [raw_layers]
    layers = [
        layer for layer in PANEL_FRAMING_LAYERS
        if layer in {str(item).strip().upper() for item in (raw_layers or [])}
    ]
    if not layers and not has_layers:
        layers = list(base["layers"])
    midrail = bool(payload.get("midrail", base["midrail"]))
    raw_panel_ids = payload.get("panel_ids", base["panel_ids"])
    if isinstance(raw_panel_ids, str):
        raw_panel_ids = [raw_panel_ids]
    panel_ids = []
    seen_panel_ids = set()
    for item in raw_panel_ids or []:
        panel_id = str(item).strip()
        if panel_id and panel_id not in seen_panel_ids:
            panel_ids.append(panel_id)
            seen_panel_ids.add(panel_id)
    panel_configs = []
    raw_panel_configs = payload.get("panel_configs", base["panel_configs"])
    if isinstance(raw_panel_configs, dict):
        raw_panel_configs = [raw_panel_configs]
    seen_config_ids = set()
    for item in raw_panel_configs or []:
        if not isinstance(item, dict):
            continue
        panel_id = str(item.get("panel_id") or "").strip()
        if not panel_id or panel_id in seen_config_ids:
            continue
        try:
            config_spacing = float(item.get("spacing_mm", spacing_mm))
        except (TypeError, ValueError):
            config_spacing = spacing_mm
        config_spacing = max(50.0, min(3000.0, config_spacing))
        config_direction = _normalize_panel_framing_direction(
            item.get("direction", direction),
            direction,
        )
        raw_config_layers = item.get("layers", layers)
        if isinstance(raw_config_layers, str):
            raw_config_layers = [raw_config_layers]
        config_layers = [
            layer for layer in PANEL_FRAMING_LAYERS
            if layer in {
                str(layer_item).strip().upper()
                for layer_item in (raw_config_layers or [])
            }
        ] or list(PANEL_FRAMING_LAYERS)
        panel_configs.append({
            "panel_id": panel_id,
            "spacing_mm": config_spacing,
            "direction": config_direction,
            "layers": config_layers,
            "midrail": _normalize_bool(item.get("midrail"), midrail),
            "profile_flip": _normalize_bool(
                item.get("profile_flip", item.get("flip_profile")),
                False,
            ),
        })
        seen_config_ids.add(panel_id)
    if not panel_configs and panel_ids:
        panel_configs = [{
            "panel_id": panel_id,
            "spacing_mm": spacing_mm,
            "direction": direction,
            "layers": layers or list(PANEL_FRAMING_LAYERS),
            "midrail": midrail,
            "profile_flip": False,
        } for panel_id in panel_ids]
    panel_ids = [config["panel_id"] for config in panel_configs]
    enabled = enabled and bool(panel_configs)
    return {
        "enabled": enabled,
        "spacing_mm": spacing_mm,
        "direction": direction,
        "layers": layers,
        "midrail": midrail,
        "panel_ids": panel_ids,
        "panel_configs": panel_configs,
    }


def _opening_header_id(report: core.ElementReport, ring_index: int) -> str:
    return f"{report.guid}:{ring_index}"


def _normalize_opening_header_doubling_settings(payload: dict | None) -> dict:
    base = _default_opening_header_doubling_settings()
    payload = payload or {}
    raw_opening_ids = payload.get("opening_ids", base["opening_ids"])
    if isinstance(raw_opening_ids, str):
        raw_opening_ids = [raw_opening_ids]
    opening_ids = []
    seen = set()
    for item in raw_opening_ids or []:
        opening_id = str(item).strip()
        if opening_id and opening_id not in seen:
            opening_ids.append(opening_id)
            seen.add(opening_id)
    try:
        offset_mm = float(payload.get("offset_mm", base["offset_mm"]))
    except (TypeError, ValueError):
        offset_mm = base["offset_mm"]
    offset_mm = max(10.0, min(120.0, offset_mm))
    enabled = bool(payload.get("enabled", base["enabled"])) and bool(opening_ids)
    return {
        "enabled": enabled,
        "opening_ids": opening_ids,
        "offset_mm": offset_mm,
    }


def _available_opening_header_ids(
    pm: core.ProcessedModel,
    disabled_panel_ids: set[str] | None = None,
) -> list[str]:
    disabled_panel_ids = disabled_panel_ids or set()
    ids = []
    for report in pm.elements:
        if report.skipped or not report.rings:
            continue
        if (report.layer or "").strip().upper() not in OPENING_HEADER_LAYERS:
            continue
        parent_id = f"{report.guid}:0"
        if parent_id in disabled_panel_ids:
            continue
        for ring_index in range(1, len(report.rings)):
            opening_id = _opening_header_id(report, ring_index)
            if opening_id not in disabled_panel_ids:
                ids.append(opening_id)
    return ids


def _validate_opening_header_ids(
    session: Session,
    opening_ids: list[str],
) -> tuple[list[str], str | None]:
    available = set(_available_opening_header_ids(session.pm, session.disabled_panel_ids))
    valid = []
    for opening_id in opening_ids:
        ref = _panel_ref(session.pm, opening_id)
        if ref is None:
            return [], f"Ouverture inconnue: {opening_id}"
        report, ring_index = ref
        if ring_index == 0:
            return [], "Selectionne une ouverture, pas le contour du panneau"
        if opening_id not in available:
            return [], f"Ouverture desactivee ou calque non gere: {opening_id}"
        valid.append(opening_id)
    return valid, None


def _opening_header_side_span(
    coords: list[tuple[float, float]],
    side_v: float,
    tolerance_mm: float,
) -> tuple[float, float, float] | None:
    side_u_values: list[float] = []
    side_v_values: list[float] = []
    for i, (u1, v1) in enumerate(coords):
        u2, v2 = coords[(i + 1) % len(coords)]
        if abs(v1 - side_v) <= tolerance_mm and abs(v2 - side_v) <= tolerance_mm:
            side_u_values.extend([u1, u2])
            side_v_values.extend([v1, v2])
    if len(side_u_values) < 2:
        for u, v in coords:
            if abs(v - side_v) <= tolerance_mm:
                side_u_values.append(u)
                side_v_values.append(v)
    if len(side_u_values) < 2:
        return None
    u_start = min(side_u_values)
    u_end = max(side_u_values)
    if u_end - u_start < core.MIN_EDGE_LENGTH_MM:
        return None
    return u_start, u_end, sum(side_v_values) / len(side_v_values)


def _opening_header_double_segments(
    report: core.ElementReport,
    ring_index: int,
    offset_mm: float,
) -> list[dict]:
    if report.skipped or ring_index <= 0 or ring_index >= len(report.rings):
        return []
    layer_key = (report.layer or "").strip().upper()
    if layer_key not in OPENING_HEADER_LAYERS:
        return []
    outer = [np.asarray(p, dtype=float) for p in report.rings[0]]
    ring_raw = report.rings[ring_index]
    ring = [np.asarray(p, dtype=float) for p in ring_raw]
    if len(outer) < 3 or len(ring) < 3:
        return []
    normal = core._clean_plane_normal(core.polygon_normal(outer))
    parent_offset = float(np.mean([float(np.dot(normal, p)) for p in outer]))
    ring = [core._project_to_plane(p, normal, parent_offset) for p in ring]
    direction = "vertical" if layer_key in {"MUR_EXT", "MUR_INT"} else "long"
    axes = core._framing_axes_for_panel(outer, normal, report.layer, direction)
    if axes is None:
        return []
    span_axis, height_axis = axes
    origin = np.mean(np.asarray(outer, dtype=float), axis=0)

    def to_2d(point: np.ndarray) -> tuple[float, float]:
        rel = np.asarray(point, dtype=float) - origin
        return float(np.dot(rel, span_axis)), float(np.dot(rel, height_axis))

    def to_3d(u_value: float, v_value: float) -> np.ndarray:
        return origin + span_axis * float(u_value) + height_axis * float(v_value)

    outer_coords = [to_2d(p) for p in outer]
    ring_coords = [to_2d(p) for p in ring]
    outer_v_min = min(v for _, v in outer_coords)
    outer_v_max = max(v for _, v in outer_coords)
    ring_v_values = [v for _, v in ring_coords]
    ring_v_min = min(ring_v_values)
    ring_v_max = max(ring_v_values)
    opening_height = ring_v_max - ring_v_min
    if opening_height < core.MIN_EDGE_LENGTH_MM:
        return []
    tolerance_mm = max(10.0, min(80.0, opening_height * 0.03))
    plane_normal_tuple = tuple(float(v) for v in normal)
    visual_offset = tuple(float(v) for v in normal * offset_mm)
    opening_id = _opening_header_id(report, ring_index)
    panel_label = f"Doublage chevetre {report.name or report.guid[:8]} #{ring_index + 1}"
    segments = []
    side_specs = (
        ("bas", ring_v_min, height_axis, ring_v_min - outer_v_min > tolerance_mm),
        ("haut", ring_v_max, -height_axis, outer_v_max - ring_v_max > tolerance_mm),
    )
    for side_name, side_v, preferred_lcs, keep_side in side_specs:
        if not keep_side:
            continue
        span = _opening_header_side_span(ring_coords, side_v, tolerance_mm)
        if span is None:
            continue
        u_start, u_end, v_value = span
        p1 = to_3d(u_start, v_value)
        p2 = to_3d(u_end, v_value)
        lcs_y = core._preferred_lcs_y_for_bar(p1, p2, preferred_lcs, normal)
        segments.append({
            "p1": p1,
            "p2": p2,
            "lcs_y": lcs_y,
            "plane_normal": plane_normal_tuple,
            "visual_offset": visual_offset,
            "opening_id": opening_id,
            "panel_label": f"{panel_label} {side_name}",
        })
    return segments


def _apply_opening_header_doubling(
    graph: core.Graph,
    elements: list[core.ElementReport],
    disabled_panel_ids: set[str] | None,
    settings: dict | None,
) -> dict:
    settings = _normalize_opening_header_doubling_settings(settings)
    if not settings["enabled"]:
        return {"count": 0, "opening_count": 0}
    disabled_panel_ids = disabled_panel_ids or set()
    selected_ids = set(settings["opening_ids"])
    added = 0
    openings_with_doubles = set()
    for report in elements:
        if report.skipped or not report.rings:
            continue
        parent_id = f"{report.guid}:0"
        if parent_id in disabled_panel_ids:
            continue
        for ring_index in range(1, len(report.rings)):
            opening_id = _opening_header_id(report, ring_index)
            if opening_id not in selected_ids or opening_id in disabled_panel_ids:
                continue
            segments = _opening_header_double_segments(
                report,
                ring_index,
                settings["offset_mm"],
            )
            for segment in segments:
                name = graph.add_member(
                    segment["p1"],
                    segment["p2"],
                    report.profile_section,
                    report.layer,
                    lcs_y=segment["lcs_y"],
                    plane_normal=segment["plane_normal"],
                    panel_id=segment["opening_id"],
                    panel_label=segment["panel_label"],
                    allow_duplicate=True,
                    visual_offset=segment["visual_offset"],
                )
                if name:
                    added += 1
                    openings_with_doubles.add(opening_id)
    return {"count": added, "opening_count": len(openings_with_doubles)}


def _opening_header_doubling_payload(session: Session) -> dict:
    settings = _normalize_opening_header_doubling_settings(
        session.opening_header_doubling
    )
    return {
        **settings,
        "count": int(session.opening_header_double_count or 0),
        "opening_count": int(session.opening_header_double_opening_count or 0),
    }


def _normalize_beam_doubling_settings(payload: dict | None) -> dict:
    base = _default_beam_doubling_settings()
    payload = payload or {}
    raw_beam_names = payload.get("beam_names", base["beam_names"])
    if isinstance(raw_beam_names, str):
        raw_beam_names = [raw_beam_names]
    beam_names = []
    seen = set()
    for item in raw_beam_names or []:
        beam_name = str(item).strip()
        if beam_name and beam_name not in seen:
            beam_names.append(beam_name)
            seen.add(beam_name)
    try:
        offset_mm = float(payload.get("offset_mm", base["offset_mm"]))
    except (TypeError, ValueError):
        offset_mm = base["offset_mm"]
    offset_mm = max(10.0, min(120.0, offset_mm))
    enabled = bool(payload.get("enabled", base["enabled"])) and bool(beam_names)
    return {
        "enabled": enabled,
        "beam_names": beam_names,
        "offset_mm": offset_mm,
    }


def _double_section_name_for_member(
    pm: core.ProcessedModel,
    section_name: str,
) -> str | None:
    spec = pm.sections.get(section_name)
    if spec is None:
        return None
    if spec.normalized_family() == "CD":
        return section_name
    doubled = core.ProfileSpec(
        H=spec.H,
        B=spec.B,
        lip=spec.lip,
        t=spec.t,
        source=f"double of {section_name}",
        family="CD",
        designation="",
    )
    doubled = PROFILE_CATALOG.catalog_spec(doubled)
    existing_name = _find_matching_section_name(pm.sections, doubled)
    if existing_name:
        return existing_name
    doubled_name = _next_simple_section_name(pm.sections)
    pm.sections[doubled_name] = doubled
    return doubled_name


def _apply_beam_doubling(
    pm: core.ProcessedModel,
    graph: core.Graph,
    settings: dict | None,
) -> dict:
    settings = _normalize_beam_doubling_settings(settings)
    if not settings["enabled"]:
        return {"count": 0}
    selected_names = set(settings["beam_names"])
    changed = 0
    for mb in graph.members():
        if mb.name not in selected_names:
            continue
        doubled_section = _double_section_name_for_member(pm, mb.section)
        if not doubled_section:
            continue
        mb.section = doubled_section
        changed += 1
    return {"count": changed}


def _beam_doubling_payload(session: Session) -> dict:
    settings = _normalize_beam_doubling_settings(session.beam_doubling)
    return {
        **settings,
        "count": int(session.beam_double_count or 0),
    }


def _is_analytical_file_session(session: Session) -> bool:
    return session.pm.model is None


def _apply_beam_doubling_to_current_graph(
    session: Session,
    settings: dict | None,
) -> None:
    settings = _normalize_beam_doubling_settings(settings)
    target_names = set(settings["beam_names"] if settings["enabled"] else [])
    members_by_name = {mb.name: mb for mb in session.pm.graph.members()}

    for beam_name, original_section in list(session.beam_doubling_original_sections.items()):
        if beam_name in target_names:
            continue
        member = members_by_name.get(beam_name)
        if member is not None:
            member.section = original_section
        del session.beam_doubling_original_sections[beam_name]

    changed = 0
    for beam_name in target_names:
        member = members_by_name.get(beam_name)
        if member is None:
            continue
        original_section = session.beam_doubling_original_sections.setdefault(
            beam_name,
            member.section,
        )
        doubled_section = _double_section_name_for_member(
            session.pm,
            original_section,
        )
        if not doubled_section:
            continue
        member.section = doubled_section
        changed += 1

    session.beam_double_count = changed
    _prune_generated_double_sections(session.pm)


def _prune_generated_double_sections(pm: core.ProcessedModel) -> None:
    used_sections = {mb.section for mb in pm.graph.members()}
    for name, spec in list(pm.sections.items()):
        if name in used_sections:
            continue
        if str(getattr(spec, "source", "")).startswith("double of "):
            del pm.sections[name]


def _refresh_graph_member_lookup(graph: core.Graph) -> None:
    graph._edge_set = set()
    graph._edge_owner = {}
    for index, mb in enumerate(graph._members):
        edge_key = (mb.n1, mb.n2) if mb.n1 < mb.n2 else (mb.n2, mb.n1)
        graph._edge_set.add(edge_key)
        if edge_key not in graph._edge_owner:
            graph._edge_owner[edge_key] = index
    graph._support_nodes = {support.node for support in graph._supports}


def _release_has_position(release_ends: str, position: str) -> bool:
    release_ends = str(release_ends or "").strip().lower()
    position = str(position or "").strip().lower()
    return release_ends == "both" or release_ends == position


def _member_release_at_node(member: core.Member, node: str) -> str:
    if node == member.n1 and _release_has_position(member.release_ends, "begin"):
        return "begin"
    if node == member.n2 and _release_has_position(member.release_ends, "end"):
        return "end"
    return ""


def _point_line_distance(point: np.ndarray, line_point: np.ndarray, line_dir: np.ndarray) -> float:
    rel = point - line_point
    return float(np.linalg.norm(rel - np.dot(rel, line_dir) * line_dir))


def _merge_graph_members(
    graph: core.Graph,
    member_names: list[str],
    tolerance_mm: float = 5.0,
) -> dict:
    unique_names = []
    for name in member_names:
        if name not in unique_names:
            unique_names.append(name)
    if len(unique_names) < 2:
        raise ValueError("Selectionne au moins deux barres")

    members_by_name = {mb.name: mb for mb in graph.members()}
    members = [members_by_name.get(name) for name in unique_names]
    if any(mb is None for mb in members):
        raise ValueError("Barre inconnue")

    first_member = members[0]
    section = first_member.section
    if any(mb.section != section for mb in members):
        raise ValueError("Les barres doivent avoir le meme profil")

    nodes = {
        name: np.asarray((x, y, z), dtype=float)
        for name, x, y, z in graph.nodes()
    }
    endpoint_nodes = [node for mb in members for node in (mb.n1, mb.n2)]
    if any(node not in nodes for node in endpoint_nodes):
        raise ValueError("Noeud de barre introuvable")

    line_point = nodes[first_member.n1]
    first_axis = nodes[first_member.n2] - nodes[first_member.n1]
    first_length = float(np.linalg.norm(first_axis))
    if first_length < core.MIN_EDGE_LENGTH_MM:
        raise ValueError("Barre trop courte")
    line_dir = first_axis / first_length

    endpoint_records = []
    intervals = []
    for mb in members:
        p1 = nodes[mb.n1]
        p2 = nodes[mb.n2]
        member_length = float(np.linalg.norm(p2 - p1))
        if member_length < core.MIN_EDGE_LENGTH_MM:
            raise ValueError("Barre trop courte")
        t1 = float(np.dot(p1 - line_point, line_dir))
        t2 = float(np.dot(p2 - line_point, line_dir))
        endpoint_records.append((t1, mb, mb.n1, p1))
        endpoint_records.append((t2, mb, mb.n2, p2))
        intervals.append((min(t1, t2), max(t1, t2), mb.name))

    max_line_distance = max(
        _point_line_distance(point, line_point, line_dir)
        for _, _, _, point in endpoint_records
    )
    if max_line_distance > tolerance_mm:
        raise ValueError("Les barres ne sont pas sur la meme droite")

    intervals.sort(key=lambda item: item[0])
    covered_end = intervals[0][1]
    for start, end, _ in intervals[1:]:
        if start > covered_end + tolerance_mm:
            raise ValueError("Les barres selectionnees ne forment pas un segment continu")
        covered_end = max(covered_end, end)

    start_record = min(endpoint_records, key=lambda item: item[0])
    end_record = max(endpoint_records, key=lambda item: item[0])
    start_t, _, outer_1, p_outer_1 = start_record
    end_t, _, outer_2, p_outer_2 = end_record
    if outer_1 == outer_2:
        raise ValueError("Fusion impossible: extremites confondues")

    merged_axis = p_outer_2 - p_outer_1
    merged_length = float(np.linalg.norm(merged_axis))
    if merged_length < core.MIN_EDGE_LENGTH_MM:
        raise ValueError("Barre fusionnee trop courte")

    has_start_release = any(
        abs(t - start_t) <= tolerance_mm and bool(_member_release_at_node(mb, node))
        for t, mb, node, _ in endpoint_records
    )
    has_end_release = any(
        abs(t - end_t) <= tolerance_mm and bool(_member_release_at_node(mb, node))
        for t, mb, node, _ in endpoint_records
    )
    release_ends = ""
    if has_start_release and has_end_release:
        release_ends = "both"
    elif has_start_release:
        release_ends = "begin"
    elif has_end_release:
        release_ends = "end"

    panel_ids = []
    panel_labels = []
    for mb in members:
        for panel_id in mb.panel_ids:
            if panel_id not in panel_ids:
                panel_ids.append(panel_id)
        for panel_label in mb.panel_labels:
            if panel_label not in panel_labels:
                panel_labels.append(panel_label)

    merged_name = first_member.name
    merged_member = core.Member(
        merged_name,
        outer_1,
        outer_2,
        first_member.section,
        first_member.layer,
        first_member.lcs_y,
        first_member.plane_normal,
        tuple(panel_ids),
        tuple(panel_labels),
        release_ends,
        first_member.visual_offset,
    )

    removed_names = set(unique_names[1:])
    graph._members = [
        merged_member if mb.name == merged_name else mb
        for mb in graph._members
        if mb.name not in removed_names
    ]
    _refresh_graph_member_lookup(graph)
    return {
        "name": merged_name,
        "removed": unique_names[1:],
        "members": unique_names,
        "length_mm": merged_length,
    }


def _release_position_with_existing(existing: str, position: str) -> str:
    existing = str(existing or "").strip().lower()
    position = str(position or "").strip().lower()
    if not position:
        return existing
    if existing in {"both", position}:
        return existing
    if existing in {"begin", "end"} and position in {"begin", "end"}:
        return "both"
    return position


def _apply_mur_ext_top_releases_and_foot_supports(graph: core.Graph) -> dict:
    node_coords = {
        name: np.asarray([x, y, z], dtype=float)
        for name, x, y, z in graph.nodes()
    }
    world_z = np.asarray([0.0, 0.0, 1.0], dtype=float)
    released = 0
    supported = 0
    for mb in graph.members():
        if (mb.layer or "").strip().upper() != "MUR_EXT":
            continue
        p1 = node_coords.get(mb.n1)
        p2 = node_coords.get(mb.n2)
        if p1 is None or p2 is None:
            continue
        axis = p2 - p1
        length = float(np.linalg.norm(axis))
        if length < core.MIN_EDGE_LENGTH_MM:
            continue
        direction = axis / length
        if abs(float(np.dot(direction, world_z))) < 0.85:
            continue
        if abs(float(p2[2] - p1[2])) < core.MIN_EDGE_LENGTH_MM:
            continue
        if float(p1[2]) <= float(p2[2]):
            low_node = mb.n1
            position = "end"
        else:
            low_node = mb.n2
            position = "begin"
        mb.release_ends = _release_position_with_existing(mb.release_ends, position)
        released += 1
        if graph.add_point_support(low_node, layer=mb.layer):
            supported += 1
    return {"top_release_count": released, "foot_support_count": supported}


def _mur_ext_foot_release_payload(session: Session) -> dict:
    return {
        "enabled": bool(session.mur_ext_foot_releases),
        "count": int(session.mur_ext_foot_release_count or 0),
        "support_count": int(session.mur_ext_foot_support_count or 0),
    }


def _normalize_load_distribution_panel_settings(payload: dict | None) -> dict:
    base = _default_load_distribution_panel_settings()
    payload = payload or {}

    def normalize_direction(value, default: str = "x") -> str:
        raw_direction = str(value or default or "x").strip().lower()
        raw_direction = raw_direction.replace("-", "_").replace(" ", "_")
        direction_aliases = {
            "one_way_x": "x",
            "oneway_x": "x",
            "x_scl": "x",
            "x": "x",
            "one_way_y": "y",
            "oneway_y": "y",
            "y_scl": "y",
            "y": "y",
            "two_way": "two_way",
            "both": "two_way",
            "2": "two_way",
            "deux": "two_way",
            "deux_directions": "two_way",
        }
        direction = direction_aliases.get(raw_direction, raw_direction)
        return direction if direction in LOAD_DISTRIBUTION_DIRECTIONS else default

    # The global/default SCIA load direction stays X. Y and Two way are stored
    # only as per-panel exceptions so changing one panel never flips the whole
    # model.
    load_direction = "x"
    raw_panel_configs = payload.get(
        "panel_configs",
        payload.get("panel_directions", base["panel_configs"]),
    )
    if isinstance(raw_panel_configs, dict):
        raw_panel_configs = [raw_panel_configs]
    panel_configs: list[dict] = []
    seen_config_ids: set[str] = set()
    for item in raw_panel_configs or []:
        if not isinstance(item, dict):
            continue
        panel_id = str(item.get("panel_id") or item.get("id") or "").strip()
        if not panel_id or panel_id in seen_config_ids:
            continue
        config_direction = normalize_direction(
            item.get("load_direction", item.get("direction")),
            load_direction,
        )
        panel_configs.append({
            "panel_id": panel_id,
            "load_direction": config_direction,
        })
        seen_config_ids.add(panel_id)
    raw_ids = (
        payload.get("wind_excluded_panel_ids")
        if "wind_excluded_panel_ids" in payload
        else payload.get("excluded_wind_panel_ids", base["wind_excluded_panel_ids"])
    )
    if isinstance(raw_ids, str):
        raw_ids = [raw_ids]
    excluded_ids: list[str] = []
    seen_ids: set[str] = set()
    for item in raw_ids or []:
        panel_id = str(item or "").strip()
        if not panel_id or panel_id in seen_ids:
            continue
        excluded_ids.append(panel_id)
        seen_ids.add(panel_id)
    return {
        "enabled": _normalize_bool(payload.get("enabled"), base["enabled"]),
        "load_direction": load_direction,
        "panel_configs": panel_configs,
        "wind_excluded_panel_ids": excluded_ids,
    }


def _load_distribution_panel_layer(report: core.ElementReport) -> str:
    layer = str(report.layer or "").strip().upper()
    if layer in {"MUR_EXT", "MUR_INT"}:
        return layer
    if layer == "PLANCHER":
        return layer
    if layer == "TOITURE":
        return layer
    if layer == "FERME":
        return layer
    return ""


def _load_distribution_wind_excluded_ids(session: Session) -> set[str]:
    settings = _normalize_load_distribution_panel_settings(
        session.load_distribution_panels
    )
    return {
        str(panel_id).strip()
        for panel_id in settings.get("wind_excluded_panel_ids", [])
        if str(panel_id).strip()
    }


def _load_distribution_direction_for_panel(
    session: Session,
    panel_id: str,
) -> str:
    settings = _normalize_load_distribution_panel_settings(
        session.load_distribution_panels
    )
    direction = settings.get("load_direction", "x")
    parent_panel_id = (
        f"{str(panel_id).rsplit(':', 1)[0]}:0"
        if ":" in str(panel_id)
        else str(panel_id)
    )
    for config in settings.get("panel_configs", []):
        config_panel_id = str(config.get("panel_id") or "").strip()
        if config_panel_id in {panel_id, parent_panel_id}:
            return config.get("load_direction", direction)
    return direction


def _load_distribution_to_value(
    session: Session,
    is_opening: bool,
    panel_id: str,
) -> str:
    if is_opening:
        return "Two way"
    direction = _load_distribution_direction_for_panel(session, panel_id)
    if direction == "y":
        return "One way - Y"
    if direction == "two_way":
        return "Two way"
    return "One way - X"


def _load_distribution_panel_framing_direction(
    session: Session,
    panel_id: str,
    source_layer: str,
) -> str:
    layer_key = str(source_layer or "").strip().upper()
    settings = _normalize_panel_framing_settings(session.panel_framing)
    parent_panel_id = f"{str(panel_id).rsplit(':', 1)[0]}:0" if ":" in str(panel_id) else panel_id
    for config in settings.get("panel_configs", []):
        config_panel_id = str(config.get("panel_id") or "").strip()
        if config_panel_id not in {panel_id, parent_panel_id}:
            continue
        config_layers = {
            str(layer).strip().upper()
            for layer in config.get("layers", [])
            if str(layer).strip()
        }
        if config_layers and layer_key not in config_layers:
            continue
        return _normalize_panel_framing_direction(
            config.get("direction"),
            "auto" if layer_key in {"MUR_EXT", "MUR_INT"} else "long",
        )
    return "auto" if layer_key in {"MUR_EXT", "MUR_INT"} else "long"


def _load_distribution_structure_center(session: Session) -> np.ndarray:
    points: list[np.ndarray] = []
    for report in session.pm.elements:
        if report.skipped or not report.rings:
            continue
        for ring in report.rings[:1]:
            points.extend(np.asarray(point, dtype=float) for point in ring)
    if not points:
        nodes = [
            np.asarray((x, y, z), dtype=float)
            for _name, x, y, z in session.pm.graph.nodes()
        ]
        points.extend(nodes)
    if not points:
        return np.zeros(3, dtype=float)
    pts = np.asarray(points, dtype=float)
    return (pts.min(axis=0) + pts.max(axis=0)) * 0.5


def _dedupe_sorted_numbers(values: Iterable[float], tolerance: float) -> list[float]:
    clusters: list[list[float]] = []
    for value in sorted(float(item) for item in values):
        if not clusters or abs(value - clusters[-1][-1]) > tolerance:
            clusters.append([value])
        else:
            clusters[-1].append(value)
    return [sum(cluster) / len(cluster) for cluster in clusters]


def _nearest_value(value: float, candidates: list[float]) -> float:
    return min(candidates, key=lambda item: abs(item - value))


def _interval_overlap(a0: float, a1: float, b0: float, b1: float) -> float:
    return max(0.0, min(a1, b1) - max(a0, b0))


def _canonical_vertical_plane(
    normal: np.ndarray,
    point: np.ndarray,
) -> tuple[np.ndarray, float] | None:
    n = np.asarray(normal, dtype=float)
    n = n - float(n[2]) * np.array([0.0, 0.0, 1.0], dtype=float)
    norm = float(np.linalg.norm(n))
    if norm < 1e-9:
        return None
    n = n / norm
    for value in n:
        if abs(float(value)) > 1e-9:
            if value < 0:
                n = -n
            break
    return n, float(np.dot(n, point))


def _facade_opening_components(
    rects: list[dict],
    u_coords: list[float],
    z_coords: list[float],
) -> list[tuple[float, float, float, float]]:
    if len(u_coords) < 2 or len(z_coords) < 2:
        return []

    def cell_covered(i: int, j: int) -> bool:
        u_mid = 0.5 * (u_coords[i] + u_coords[i + 1])
        z_mid = 0.5 * (z_coords[j] + z_coords[j + 1])
        return any(
            rect["u0"] - FACADE_OPENING_COORD_TOL_MM <= u_mid <= rect["u1"] + FACADE_OPENING_COORD_TOL_MM
            and rect["z0"] - FACADE_OPENING_COORD_TOL_MM <= z_mid <= rect["z1"] + FACADE_OPENING_COORD_TOL_MM
            for rect in rects
        )

    empty_cells: set[tuple[int, int]] = set()
    for i in range(len(u_coords) - 1):
        for j in range(len(z_coords) - 1):
            if u_coords[i + 1] - u_coords[i] < 50.0:
                continue
            if z_coords[j + 1] - z_coords[j] < 50.0:
                continue
            if not cell_covered(i, j):
                empty_cells.add((i, j))

    components: list[set[tuple[int, int]]] = []
    while empty_cells:
        start = empty_cells.pop()
        component = {start}
        stack = [start]
        while stack:
            i, j = stack.pop()
            for neighbor in ((i - 1, j), (i + 1, j), (i, j - 1), (i, j + 1)):
                if neighbor in empty_cells:
                    empty_cells.remove(neighbor)
                    component.add(neighbor)
                    stack.append(neighbor)
        components.append(component)

    openings: list[tuple[float, float, float, float]] = []
    group_z_min = min(rect["z0"] for rect in rects)

    def has_vertical_boundary(side: str, u_value: float, z0: float, z1: float) -> bool:
        target_key = "u1" if side == "left" else "u0"
        required = (z1 - z0) * FACADE_OPENING_BOUNDARY_RATIO
        return any(
            abs(rect[target_key] - u_value) <= FACADE_OPENING_COORD_TOL_MM
            and _interval_overlap(z0, z1, rect["z0"], rect["z1"]) >= required
            for rect in rects
        )

    def has_horizontal_boundary(side: str, u0: float, u1: float, z_value: float) -> bool:
        target_key = "z0" if side == "top" else "z1"
        required = (u1 - u0) * FACADE_OPENING_BOUNDARY_RATIO
        return any(
            abs(rect[target_key] - z_value) <= FACADE_OPENING_COORD_TOL_MM
            and _interval_overlap(u0, u1, rect["u0"], rect["u1"]) >= required
            for rect in rects
        )

    for component in components:
        i_values = [item[0] for item in component]
        j_values = [item[1] for item in component]
        i0, i1 = min(i_values), max(i_values) + 1
        j0, j1 = min(j_values), max(j_values) + 1
        u0, u1 = u_coords[i0], u_coords[i1]
        z0, z1 = z_coords[j0], z_coords[j1]
        width = u1 - u0
        height = z1 - z0
        if width < FACADE_OPENING_MIN_WIDTH_MM:
            continue
        if height < FACADE_OPENING_MIN_HEIGHT_MM:
            continue
        if width * height < FACADE_OPENING_MIN_AREA_MM2:
            continue
        bbox_cells = {
            (i, j)
            for i in range(i0, i1)
            for j in range(j0, j1)
        }
        if any(cell_covered(i, j) for i, j in bbox_cells):
            continue
        left_ok = has_vertical_boundary("left", u0, z0, z1)
        right_ok = has_vertical_boundary("right", u1, z0, z1)
        top_ok = has_horizontal_boundary("top", u0, u1, z1)
        bottom_ok = (
            abs(z0 - group_z_min) <= FACADE_OPENING_COORD_TOL_MM
            or has_horizontal_boundary("bottom", u0, u1, z0)
        )
        if left_ok and right_ok and top_ok and bottom_ok:
            openings.append((u0, u1, z0, z1))
    return openings


def _virtual_facade_opening_load_panels(
    session: Session,
    structure_center: np.ndarray,
    existing_count: int,
) -> list[core.LoadDistributionPanel]:
    plane_groups: dict[tuple[int, int, int, int], dict] = {}
    disabled_ids = session.disabled_panel_ids
    for report in session.pm.elements:
        if report.skipped or not report.rings:
            continue
        if str(report.layer or "").strip().upper() != "MUR_EXT":
            continue
        panel_id = f"{report.guid}:0"
        if panel_id in disabled_ids:
            continue
        ring = [np.asarray(point, dtype=float) for point in report.rings[0]]
        if len(ring) < 3:
            continue
        normal = core._clean_plane_normal(core.polygon_normal(ring))
        plane = _canonical_vertical_plane(normal, ring[0])
        if plane is None:
            continue
        plane_normal, offset = plane
        key = (
            int(round(plane_normal[0] * 1000.0)),
            int(round(plane_normal[1] * 1000.0)),
            int(round(plane_normal[2] * 1000.0)),
            int(round(offset / FACADE_OPENING_COORD_TOL_MM)),
        )
        vertical = np.array([0.0, 0.0, 1.0], dtype=float)
        u_axis = np.cross(vertical, plane_normal)
        u_norm = float(np.linalg.norm(u_axis))
        if u_norm < 1e-9:
            continue
        u_axis = u_axis / u_norm
        group = plane_groups.setdefault(
            key,
            {
                "normal": plane_normal,
                "offset": offset,
                "u_axis": u_axis,
                "rects": [],
            },
        )
        u_values = [float(np.dot(point, u_axis)) for point in ring]
        z_values = [float(point[2]) for point in ring]
        u0, u1 = min(u_values), max(u_values)
        z0, z1 = min(z_values), max(z_values)
        if u1 - u0 < core.MIN_EDGE_LENGTH_MM or z1 - z0 < core.MIN_EDGE_LENGTH_MM:
            continue
        group["rects"].append({
            "u0": u0,
            "u1": u1,
            "z0": z0,
            "z1": z1,
            "panel_id": panel_id,
        })

    virtual_panels: list[core.LoadDistributionPanel] = []
    for group_index, group in enumerate(plane_groups.values(), start=1):
        rects = group["rects"]
        if len(rects) < 3:
            continue
        u_coords = _dedupe_sorted_numbers(
            [value for rect in rects for value in (rect["u0"], rect["u1"])],
            FACADE_OPENING_COORD_TOL_MM,
        )
        z_coords = _dedupe_sorted_numbers(
            [value for rect in rects for value in (rect["z0"], rect["z1"])],
            FACADE_OPENING_COORD_TOL_MM,
        )
        for rect in rects:
            rect["u0"] = _nearest_value(rect["u0"], u_coords)
            rect["u1"] = _nearest_value(rect["u1"], u_coords)
            rect["z0"] = _nearest_value(rect["z0"], z_coords)
            rect["z1"] = _nearest_value(rect["z1"], z_coords)
        openings = _facade_opening_components(rects, u_coords, z_coords)
        normal = np.asarray(group["normal"], dtype=float)
        offset = float(group["offset"])
        u_axis = np.asarray(group["u_axis"], dtype=float)
        vertical = np.array([0.0, 0.0, 1.0], dtype=float)
        origin = normal * offset
        for opening_index, (u0, u1, z0, z1) in enumerate(openings, start=1):
            points = [
                origin + u_axis * u0 + vertical * z0,
                origin + u_axis * u1 + vertical * z0,
                origin + u_axis * u1 + vertical * z1,
                origin + u_axis * u0 + vertical * z1,
            ]
            points, panel_normal, wind_enabled, exterior = _orient_load_distribution_panel_exterior(
                points,
                normal.copy(),
                "MUR_EXT",
                structure_center,
            )
            axes = core._framing_axes_for_panel(points, panel_normal, "MUR_EXT", "auto")
            if axes is None:
                lcs_x, purlin_dir = core._plane_basis_from_normal(panel_normal)
            else:
                lcs_x, purlin_dir = axes
            source_panel_id = f"FACADE_OPENING_{group_index}_{opening_index}:0"
            virtual_panels.append(core.LoadDistributionPanel(
                name=f"LP{existing_count + len(virtual_panels) + 1}",
                points=[tuple(float(c) for c in point) for point in points],
                layer="MUR_EXT",
                lcs_x=tuple(float(c) for c in lcs_x),
                distribution_to="Two way",
                source_layer="MUR_EXT",
                wind_enabled=wind_enabled,
                exterior=exterior,
                source_panel_id=source_panel_id,
                is_opening=True,
                ring_index=-1,
                distribution_dir=tuple(float(c) for c in lcs_x),
                purlin_dir=tuple(float(c) for c in purlin_dir),
            ))
    return virtual_panels


def _orient_load_distribution_panel_exterior(
    points: list[np.ndarray],
    normal: np.ndarray,
    layer: str,
    structure_center: np.ndarray,
) -> tuple[list[np.ndarray], np.ndarray, bool, bool]:
    """Orient wind-capable load panels with their local normal outside.

    SCIA's 3D wind generator relies on the panel normal pointing away from
    the building. SAF has no explicit "swap outer surface" flag, so the only
    portable way is to export the polygon node order in the correct direction.
    """
    layer_key = str(layer or "").strip().upper()
    wind_enabled = layer_key in {"MUR_EXT", "TOITURE"}
    exterior = False
    if len(points) < 3:
        return points, normal, wind_enabled, exterior

    outward = np.asarray(normal, dtype=float)
    if layer_key == "MUR_EXT":
        centroid = core.polygon_centroid(points)
        target = np.asarray(centroid, dtype=float) - structure_center
        target[2] = 0.0
        outward[2] = 0.0
        if float(np.linalg.norm(target)) > 1e-9 and float(np.linalg.norm(outward)) > 1e-9:
            exterior = True
            if float(np.dot(outward, target)) < 0.0:
                points = list(reversed(points))
                normal = -normal
    elif layer_key == "TOITURE":
        exterior = True
        if float(normal[2]) < 0.0:
            points = list(reversed(points))
            normal = -normal
    return points, core._clean_plane_normal(normal), wind_enabled, exterior


def _load_distribution_panels_for_session(
    session: Session,
    panel_ids: set[str] | None = None,
) -> list[core.LoadDistributionPanel]:
    panels: list[core.LoadDistributionPanel] = []
    structure_center = _load_distribution_structure_center(session)
    wind_excluded_ids = _load_distribution_wind_excluded_ids(session)
    for report in session.pm.elements:
        if report.skipped or not report.rings:
            continue
        layer = _load_distribution_panel_layer(report)
        if not layer:
            continue
        outer = [np.asarray(point, dtype=float) for point in report.rings[0]]
        if len(outer) < 3:
            continue
        normal = core._clean_plane_normal(core.polygon_normal(outer))
        outer, normal, wind_enabled, exterior = _orient_load_distribution_panel_exterior(
            outer,
            normal,
            report.layer,
            structure_center,
        )

        def load_axes(points: list[np.ndarray], panel_id: str) -> tuple[np.ndarray, np.ndarray]:
            layer_key = str(report.layer or "").strip().upper()
            direction = "auto" if layer_key in {"MUR_EXT", "MUR_INT"} else "long"
            axes = core._framing_axes_for_panel(points, normal, report.layer, direction)
            if axes is None:
                lcs_x, purlin_dir = core._plane_basis_from_normal(normal)
            else:
                lcs_x, purlin_dir = axes
            lcs_x = np.asarray(lcs_x, dtype=float)
            lcs_x = lcs_x - float(np.dot(lcs_x, normal)) * normal
            lcs_norm = float(np.linalg.norm(lcs_x))
            if lcs_norm < 1e-9:
                lcs_x, _ = core._plane_basis_from_normal(normal)
            else:
                lcs_x = lcs_x / lcs_norm
            purlin_dir = np.asarray(purlin_dir, dtype=float)
            purlin_dir = purlin_dir - float(np.dot(purlin_dir, normal)) * normal
            purlin_norm = float(np.linalg.norm(purlin_dir))
            if purlin_norm < 1e-9:
                purlin_dir = np.cross(normal, lcs_x)
                purlin_norm = float(np.linalg.norm(purlin_dir))
            if purlin_norm >= 1e-9:
                purlin_dir = purlin_dir / purlin_norm
            return lcs_x, purlin_dir

        parent_panel_id = f"{report.guid}:0"
        for ring_index, ring_data in enumerate(report.rings):
            panel_id = f"{report.guid}:{ring_index}"
            if panel_id in session.disabled_panel_ids:
                continue
            if ring_index > 0 and parent_panel_id in session.disabled_panel_ids:
                continue
            if wind_enabled and (
                panel_id in wind_excluded_ids
                or parent_panel_id in wind_excluded_ids
            ):
                continue
            if panel_ids is not None and panel_id not in panel_ids and parent_panel_id not in panel_ids:
                continue
            if ring_index == 0:
                points = [point.copy() for point in outer]
            else:
                raw_points = [np.asarray(point, dtype=float) for point in ring_data]
                if len(raw_points) < 3:
                    continue
                parent_offset = float(np.mean([float(np.dot(normal, p)) for p in outer]))
                points = [
                    core._project_to_plane(point, normal, parent_offset)
                    for point in raw_points
                ]
                if float(np.dot(core.polygon_normal(points), normal)) < 0.0:
                    points = list(reversed(points))
            if len(points) < 3:
                continue
            lcs_x, purlin_dir = load_axes(points, panel_id)
            is_opening = ring_index > 0
            panels.append(core.LoadDistributionPanel(
                name=f"LP{len(panels) + 1}",
                points=[tuple(float(c) for c in point) for point in points],
                layer=layer,
                lcs_x=tuple(float(c) for c in lcs_x),
                distribution_to=_load_distribution_to_value(session, is_opening, panel_id),
                source_layer=str(report.layer or "").strip().upper(),
                wind_enabled=wind_enabled,
                exterior=exterior,
                source_panel_id=panel_id,
                is_opening=is_opening,
                ring_index=ring_index,
                distribution_dir=tuple(float(c) for c in lcs_x),
                purlin_dir=tuple(float(c) for c in purlin_dir),
            ))
    if panel_ids is None:
        panels.extend(_virtual_facade_opening_load_panels(
            session,
            structure_center,
            len(panels),
        ))
    return panels


def _load_distribution_panel_view_payload(panel: core.LoadDistributionPanel) -> dict:
    points = [np.asarray(point, dtype=float) for point in panel.points]
    if len(points) >= 3:
        normal = core._clean_plane_normal(core.polygon_normal(points))
        centroid = core.polygon_centroid(points)
    else:
        normal = np.array([0.0, 0.0, 1.0], dtype=float)
        centroid = np.zeros(3, dtype=float)
    source_layer = str(panel.source_layer or "").strip().upper()
    distribution_dir = np.asarray(panel.distribution_dir or panel.lcs_x, dtype=float)
    if float(np.linalg.norm(distribution_dir)) < 1e-9:
        distribution_dir = np.asarray(panel.lcs_x, dtype=float)
    purlin_dir = np.asarray(panel.purlin_dir, dtype=float)
    distribution_key = str(panel.distribution_to or "").strip().lower()
    if distribution_key == "one way - y":
        load_direction = "y"
    elif distribution_key == "two way":
        load_direction = "two_way"
    else:
        load_direction = "x"
    return {
        "id": panel.source_panel_id or panel.name,
        "name": panel.name,
        "source_panel_id": panel.source_panel_id,
        "is_opening": bool(panel.is_opening),
        "ring_index": int(panel.ring_index),
        "layer": source_layer or panel.layer,
        "load_layer": panel.layer,
        "source_layer": source_layer,
        "points": [
            [float(point[0] / 1000.0), float(point[1] / 1000.0), float(point[2] / 1000.0)]
            for point in points
        ],
        "centroid": [
            float(centroid[0] / 1000.0),
            float(centroid[1] / 1000.0),
            float(centroid[2] / 1000.0),
        ],
        "normal": [float(value) for value in normal],
        "lcs_x": [float(value) for value in panel.lcs_x],
        "distribution_direction": [float(value) for value in distribution_dir],
        "purlin_direction": [float(value) for value in purlin_dir],
        "distribution_to": panel.distribution_to,
        "load_direction": load_direction,
        "wind_enabled": bool(panel.wind_enabled),
        "exterior": bool(panel.exterior),
    }


def _load_distribution_panel_payload(session: Session) -> dict:
    settings = _normalize_load_distribution_panel_settings(
        session.load_distribution_panels
    )
    panels = _load_distribution_panels_for_session(session) if settings["enabled"] else []
    session.load_distribution_panel_count = len(panels)
    return {
        **settings,
        "count": session.load_distribution_panel_count,
        "wind_count": sum(1 for panel in panels if panel.wind_enabled),
        "opening_count": sum(1 for panel in panels if panel.is_opening),
        "panel_configs": settings.get("panel_configs", []),
        "wind_excluded_panel_ids": settings.get("wind_excluded_panel_ids", []),
        "layers": [
            "MUR_EXT",
            "MUR_INT",
            "PLANCHER",
            "TOITURE",
            "FERME",
        ],
        "panels": [
            _load_distribution_panel_view_payload(panel)
            for panel in panels
        ],
    }


def _load_distribution_panels_for_export(
    session: Session,
    panel_ids: set[str] | None = None,
) -> list[core.LoadDistributionPanel]:
    settings = _normalize_load_distribution_panel_settings(
        session.load_distribution_panels
    )
    if not settings["enabled"]:
        return []
    panels = _load_distribution_panels_for_session(session, panel_ids)
    session.load_distribution_panel_count = len(panels)
    return panels


def _ignored_groups_for_export(session: Session) -> str:
    settings = _normalize_load_distribution_panel_settings(
        session.load_distribution_panels
    )
    return "" if settings["enabled"] else SAF_UPDATE_IGNORED_GROUPS


def _split_report_base(guid: str) -> str | None:
    base, sep, suffix = str(guid or "").rpartition("_")
    if not sep or suffix not in {"A", "B"}:
        return None
    return base


def _edge_coord_key(p1: np.ndarray, p2: np.ndarray) -> tuple[tuple[float, float, float], tuple[float, float, float]]:
    def key(point: np.ndarray) -> tuple[float, float, float]:
        return tuple(round(float(value), 3) for value in point)

    a = key(np.asarray(p1, dtype=float))
    b = key(np.asarray(p2, dtype=float))
    return (a, b) if a <= b else (b, a)


def _split_internal_edge_keys(elements: list[core.ElementReport]) -> set:
    """Edges shared only by the two child panels from Couper panneau.

    The split is a panel/selection operation, not a structural operation: the
    shared edge is a panel boundary only and must not create a beam.
    """
    groups: dict[str, list[core.ElementReport]] = {}
    for report in elements:
        if report.skipped or not report.rings:
            continue
        base = _split_report_base(report.guid)
        if base:
            groups.setdefault(base, []).append(report)

    internal: set = set()
    for reports in groups.values():
        if len(reports) < 2:
            continue
        owners_by_edge: dict[tuple, set[str]] = {}
        for report in reports:
            ring = [np.asarray(p, dtype=float) for p in report.rings[0]]
            for i, p1 in enumerate(ring):
                p2 = ring[(i + 1) % len(ring)]
                owners_by_edge.setdefault(_edge_coord_key(p1, p2), set()).add(report.guid)
        for edge_key, owners in owners_by_edge.items():
            if len(owners) >= 2:
                internal.add(edge_key)
    return internal


def _panel_label_for_report(report: core.ElementReport, ring_index: int) -> str:
    return f"{report.category.upper()} {report.name or report.guid[:8]} #{ring_index + 1}"


def _append_panel_ref(
    panel_ids: list[str],
    panel_labels: list[str],
    panel_id: str,
    panel_label: str,
) -> None:
    if panel_id and panel_id not in panel_ids:
        panel_ids.append(panel_id)
        panel_labels.append(panel_label or panel_id)


def _split_child_ids_for_segment(
    p1: np.ndarray,
    p2: np.ndarray,
    left_ring_2d: list[tuple[float, float]],
    right_ring_2d: list[tuple[float, float]],
    origin: np.ndarray,
    u_axis: np.ndarray,
    v_axis: np.ndarray,
    left_id: str,
    right_id: str,
) -> list[str]:
    assigned: list[str] = []

    def to_2d(point: np.ndarray) -> tuple[float, float]:
        rel = np.asarray(point, dtype=float) - origin
        return float(np.dot(rel, u_axis)), float(np.dot(rel, v_axis))

    for t in (0.0, 0.25, 0.5, 0.75, 1.0):
        point = p1 + (p2 - p1) * t
        point_2d = to_2d(point)
        if (
            left_id not in assigned
            and core._point_in_polygon_2d(point_2d, left_ring_2d, include_boundary=True)
        ):
            assigned.append(left_id)
        if (
            right_id not in assigned
            and core._point_in_polygon_2d(point_2d, right_ring_2d, include_boundary=True)
        ):
            assigned.append(right_id)
    return assigned or [left_id, right_id]


def _remap_graph_panel_refs_after_split(
    graph: core.Graph,
    old_report: core.ElementReport,
    new_a: core.ElementReport,
    new_b: core.ElementReport,
    hole_id_mapping: dict[str, str],
) -> None:
    old_outer_id = f"{old_report.guid}:0"
    old_prefix = f"{old_report.guid}:"
    new_a_id = f"{new_a.guid}:0"
    new_b_id = f"{new_b.guid}:0"
    label_by_id = {
        new_a_id: _panel_label_for_report(new_a, 0),
        new_b_id: _panel_label_for_report(new_b, 0),
    }
    for old_id in hole_id_mapping.values():
        owner = new_a if old_id.startswith(f"{new_a.guid}:") else new_b
        ring_index = int(old_id.rsplit(":", 1)[-1])
        label_by_id[old_id] = _panel_label_for_report(owner, ring_index)

    outer = [np.asarray(p, dtype=float) for p in old_report.rings[0]]
    normal = core._clean_plane_normal(core.polygon_normal(outer))
    origin = outer[0]
    u_axis, v_axis = core._plane_basis_from_normal(normal)

    def ring_to_2d(ring: list) -> list[tuple[float, float]]:
        out = []
        for point in ring:
            rel = np.asarray(point, dtype=float) - origin
            out.append((float(np.dot(rel, u_axis)), float(np.dot(rel, v_axis))))
        return out

    left_ring_2d = ring_to_2d(new_a.rings[0])
    right_ring_2d = ring_to_2d(new_b.rings[0])
    node_coords = {
        name: np.asarray([x, y, z], dtype=float)
        for name, x, y, z in graph.nodes()
    }

    for member in graph._members:
        if not member.panel_ids:
            continue
        p1 = node_coords.get(member.n1)
        p2 = node_coords.get(member.n2)
        panel_ids: list[str] = []
        panel_labels: list[str] = []
        changed = False

        for index, panel_id in enumerate(member.panel_ids):
            panel_label = (
                member.panel_labels[index]
                if index < len(member.panel_labels)
                else panel_id
            )
            if panel_id == old_outer_id:
                changed = True
                child_ids = (
                    _split_child_ids_for_segment(
                        p1,
                        p2,
                        left_ring_2d,
                        right_ring_2d,
                        origin,
                        u_axis,
                        v_axis,
                        new_a_id,
                        new_b_id,
                    )
                    if p1 is not None and p2 is not None
                    else [new_a_id, new_b_id]
                )
                for child_id in child_ids:
                    _append_panel_ref(
                        panel_ids,
                        panel_labels,
                        child_id,
                        label_by_id.get(child_id, child_id),
                    )
            elif panel_id in hole_id_mapping:
                changed = True
                new_id = hole_id_mapping[panel_id]
                _append_panel_ref(
                    panel_ids,
                    panel_labels,
                    new_id,
                    label_by_id.get(new_id, panel_label),
                )
            elif panel_id.startswith(old_prefix):
                changed = True
                continue
            else:
                _append_panel_ref(panel_ids, panel_labels, panel_id, panel_label)

        if changed:
            member.panel_ids = tuple(panel_ids)
            member.panel_labels = tuple(panel_labels)


def _rebuild_graph_from_reports(
    pm: core.ProcessedModel,
    disabled_panel_ids: set[str] | None = None,
    panel_framing: dict | None = None,
    opening_header_doubling: dict | None = None,
    beam_doubling: dict | None = None,
    mur_ext_foot_releases: bool = False,
) -> dict:
    disabled_panel_ids = disabled_panel_ids or set()
    panel_framing = _normalize_panel_framing_settings(panel_framing)
    opening_header_doubling = _normalize_opening_header_doubling_settings(
        opening_header_doubling
    )
    beam_doubling = _normalize_beam_doubling_settings(beam_doubling)
    graph = core.Graph()
    split_internal_edges = _split_internal_edge_keys(pm.elements)
    for report in pm.elements:
        if report.skipped or not report.rings:
            continue
        outer = [np.asarray(p, dtype=float) for p in report.rings[0]]
        if len(outer) < 3:
            continue
        parent_normal = core._clean_plane_normal(core.polygon_normal(outer))
        parent_offset = float(np.mean([
            float(np.dot(parent_normal, p)) for p in outer
        ]))
        for ring_index, ring_data in enumerate(report.rings):
            panel_id = f"{report.guid}:{ring_index}"
            if panel_id in disabled_panel_ids:
                continue
            ring = [np.asarray(p, dtype=float) for p in ring_data]
            if len(ring) < 3:
                continue
            is_void = ring_index > 0
            if is_void:
                ring = [
                    core._project_to_plane(p, parent_normal, parent_offset)
                    for p in ring
                ]
                report.rings[ring_index] = [
                    [float(c) for c in p] for p in ring
                ]
            normal = parent_normal
            centroid = core.polygon_centroid(ring)
            panel_label = f"{report.category.upper()} {report.name or report.guid[:8]} #{ring_index + 1}"
            for i in range(len(ring)):
                p1 = ring[i]
                p2 = ring[(i + 1) % len(ring)]
                inward = core.inward_direction(p1, p2, centroid, normal)
                if is_void:
                    inward = -inward
                edge_key = _edge_coord_key(p1, p2)
                if not is_void and edge_key in split_internal_edges:
                    continue
                graph.add_member(
                    p1, p2, report.profile_section, report.layer,
                    tuple(inward.tolist()), tuple(normal.tolist()),
                    panel_id=panel_id, panel_label=panel_label,
                    node_merge_tolerance_mm=(
                        core.VOID_NODE_MERGE_TOLERANCE_MM if is_void else None
                    ),
                )
    # NOTE: do NOT call graph.split_at_intermediate_nodes() here. Each
    # panel chord must stay as ONE continuous member -- splitting it at
    # every intermediate node would turn a 6 m chord into 4-5 short bars
    # in SCIA after import, which is what the user explicitly does NOT
    # want. The panel-framing studs/rails added below are placed with
    # endpoints coincident with the chord line, but the chord is left
    # intact.
    if panel_framing["enabled"]:
        for config in panel_framing.get("panel_configs", []):
            panel_id = str(config.get("panel_id") or "").strip()
            if not panel_id:
                continue
            core.add_panel_framing(
                graph,
                pm.elements,
                spacing_mm=config["spacing_mm"],
                disabled_panel_ids=disabled_panel_ids,
                panel_ids={panel_id},
                layers=config["layers"],
                direction=config["direction"],
                add_mid_rail=config["midrail"],
            )
    core.remove_priority_overlapping_members(graph)
    header_result = _apply_opening_header_doubling(
        graph,
        pm.elements,
        disabled_panel_ids,
        opening_header_doubling,
    )
    beam_double_result = _apply_beam_doubling(pm, graph, beam_doubling)
    foot_result = (
        _apply_mur_ext_top_releases_and_foot_supports(graph)
        if mur_ext_foot_releases else {"top_release_count": 0, "foot_support_count": 0}
    )
    _apply_panel_profile_flips(graph, panel_framing)
    pm.graph = graph
    return {
        "opening_header_double_count": int(header_result["count"]),
        "opening_header_double_opening_count": int(header_result["opening_count"]),
        "beam_double_count": int(beam_double_result["count"]),
        "mur_ext_foot_release_count": int(foot_result["top_release_count"]),
        "mur_ext_foot_support_count": int(foot_result["foot_support_count"]),
    }


def _apply_panel_profile_flips(
    graph: core.Graph,
    panel_framing: dict,
) -> None:
    flipped_panel_ids = {
        str(config.get("panel_id") or "").strip()
        for config in panel_framing.get("panel_configs", [])
        if _normalize_bool(config.get("profile_flip"), False)
    }
    flipped_panel_ids.discard("")
    if not flipped_panel_ids:
        return
    for member in graph.members():
        if not flipped_panel_ids.intersection(member.panel_ids):
            continue
        member.lcs_y = tuple(-float(value) for value in member.lcs_y)


def _rebuild_session_graph(session: Session) -> None:
    result = _rebuild_graph_from_reports(
        session.pm,
        session.disabled_panel_ids,
        session.panel_framing,
        session.opening_header_doubling,
        session.beam_doubling,
        session.mur_ext_foot_releases,
    )
    session.opening_header_double_count = int(
        result.get("opening_header_double_count", 0)
    )
    session.opening_header_double_opening_count = int(
        result.get("opening_header_double_opening_count", 0)
    )
    session.beam_double_count = int(result.get("beam_double_count", 0))
    session.mur_ext_foot_release_count = int(
        result.get("mur_ext_foot_release_count", 0)
    )
    session.mur_ext_foot_support_count = int(
        result.get("mur_ext_foot_support_count", 0)
    )
    _prune_generated_double_sections(session.pm)


def compute_bbox(meshes: list[dict], beams: list[dict]) -> dict:
    if not meshes and not beams:
        return {"min": [0, 0, 0], "max": [1, 1, 1]}
    mn = np.array([float("inf")] * 3)
    mx = np.array([float("-inf")] * 3)
    for m in meshes:
        v = np.asarray(m["verts"], dtype=float).reshape(-1, 3)
        if len(v) == 0:
            continue
        mn = np.minimum(mn, v.min(axis=0))
        mx = np.maximum(mx, v.max(axis=0))
    for b in beams:
        for p in (b["p1"], b["p2"]):
            mn = np.minimum(mn, p)
            mx = np.maximum(mx, p)
    return {"min": mn.tolist(), "max": mx.tolist()}


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.get("/")
def index():
    return render_template(
        "index.html",
        default_scia_system_path=str(SCIA_SYSTEM_PATH),
        layer_colors={k: "#%02x%02x%02x" % tuple(int(c * 255) for c in v)
                       for k, v in LAYER_COLORS.items()},
    )


@app.get("/calques-profils")
def layers_profiles_page():
    return render_template("layers_profiles.html")


@app.get("/png")
def png_plan_page():
    """2D tracing tool: trace walls/openings over a PNG floor plan, set a scale
    and a wall height, and generate a framed SAF (no IFC, no AI)."""
    return render_template(
        "png_plan.html",
        default_scia_system_path=str(SCIA_SYSTEM_PATH),
    )


def _add_opening_trusses(pm: core.ProcessedModel, levels: list, stud) -> None:
    """Add a Warren truss in the imposte above each opening, straight into the
    session graph (after framing). Each truss bar reuses its wall's section; the
    member's local axes are derived from the wall normal and the bar direction."""
    bars, specs = png_trace.opening_truss_bars(levels, stud=stud)
    if not bars:
        return
    for name, spec in specs.items():
        pm.sections.setdefault(name, spec)
    graph = pm.graph
    for bar in bars:
        p1 = np.asarray(bar["p1"], dtype=float)
        p2 = np.asarray(bar["p2"], dtype=float)
        direction = p2 - p1
        dn = float(np.linalg.norm(direction))
        if dn < core.MIN_EDGE_LENGTH_MM:
            continue
        direction /= dn
        normal = np.asarray(bar["normal"], dtype=float)
        nn = float(np.linalg.norm(normal))
        normal = normal / nn if nn > 1e-9 else np.array([0.0, 0.0, 1.0])
        lcs_y = np.cross(normal, direction)
        ly = float(np.linalg.norm(lcs_y))
        lcs_y = lcs_y / ly if ly > 1e-9 else normal
        graph.add_member(
            tuple(p1.tolist()), tuple(p2.tolist()),
            bar["section"], bar["layer"],
            tuple(lcs_y.tolist()), tuple(normal.tolist()),
            panel_label="treillis",
        )


@app.post("/api/png/frame")
def api_png_frame():
    """Build a framed wall model from traced 2D storeys, load it as the current
    session (so export / push reuse the normal pipeline), and write the SAF.

    Body: {levels:[{base_mm, height_mm, segments}], spacing_mm, stud, midrail,
    framing, project_name}. A legacy {segments, height_mm} body is accepted as a
    single level. Coordinates are millimetres, plan view (see png_trace)."""
    payload = request.get_json(silent=True) or {}
    levels = payload.get("levels")
    if not isinstance(levels, list) or not levels:
        # legacy single-level body
        segments = payload.get("segments") or []
        try:
            height_mm = float(payload.get("height_mm") or 0.0)
        except (TypeError, ValueError):
            height_mm = 0.0
        levels = [{"base_mm": 0.0, "height_mm": height_mm, "segments": segments}]
    if not any((lvl.get("segments") or lvl.get("floors") or lvl.get("planchers") or lvl.get("roofs") or lvl.get("toitures") or lvl.get("ferme") for lvl in levels)):
        return jsonify({"ok": False, "error": "Aucun mur tracé."}), 400
    try:
        spacing_mm = float(payload.get("spacing_mm") or core.EXTERIOR_WALL_STUD_SPACING_MM)
    except (TypeError, ValueError):
        spacing_mm = core.EXTERIOR_WALL_STUD_SPACING_MM
    midrail = _normalize_bool(payload.get("midrail"), True)
    # "juste les bords" by default: build only the wall edges, no studs, so the
    # perimeter can be validated in 3D before framing. Framing is added later.
    framing = _normalize_bool(payload.get("framing"), False)
    stud = payload.get("stud") if isinstance(payload.get("stud"), dict) else None
    project_name = _safe_filename_part(str(payload.get("project_name") or "plan_png")) or "plan_png"

    try:
        pm = png_trace.build_traced_model(
            levels, project_name=project_name, stud=stud,
        )
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:
        traceback.print_exc()
        return jsonify({"ok": False, "error": f"Construction du modèle: {exc}"}), 500

    session = Session(ifc_path=Path(f"{project_name}.png"), pm=pm)
    session.panel_framing = png_trace.panel_framing_settings(
        pm, spacing_mm=spacing_mm, midrail=midrail, enabled=framing,
    )
    try:
        _rebuild_session_graph(session)
    except Exception as exc:
        traceback.print_exc()
        return jsonify({"ok": False, "error": f"Framing: {exc}"}), 500
    # Opening trusses are MANUAL now (default off); auto generation disabled.
    if _normalize_bool(payload.get("trusses"), False):
        try:
            _add_opening_trusses(pm, levels, stud)
        except Exception as exc:
            traceback.print_exc()
            return jsonify({"ok": False, "error": f"Treillis: {exc}"}), 500
    STATE["current"] = session

    out_dir = _export_dir()
    out_path = out_dir / f"{project_name}.saf.xlsx"
    try:
        core.write_saf(
            out_path,
            pm.graph,
            pm.project_name,
            pm.sections,
            ignored_groups=_ignored_groups_for_export(session),
            include_load_model=True,  # PNG plan = fresh project, seed defaults
        )
    except Exception as exc:
        traceback.print_exc()
        return jsonify({"ok": False, "error": f"Écriture SAF: {exc}"}), 500

    return jsonify({
        "ok": True,
        "path": str(out_path),
        "name": out_path.name,
        "panels": len(pm.elements),
        "nodes": len(pm.graph.nodes()),
        "members": len(pm.graph.members()),
        "beams": beam_segments(pm),
    })


def _profile_table_info(
    pm: core.ProcessedModel,
    section: str,
    fallback_profile: str = "",
    fallback_source: str = "",
) -> tuple[str, str, str]:
    section = str(section or "").strip()
    spec = pm.sections.get(section)
    if spec is not None:
        return spec.profile_designation(","), spec.saf_profile(), spec.source
    profile = str(fallback_profile or section or "Inconnu").strip()
    source = str(fallback_source or "").strip()
    return profile, profile, source


def _layer_profile_table(pm: core.ProcessedModel) -> dict:
    from layers_profiles_desktop import build_layer_profile_rows

    rows, totals = build_layer_profile_rows(pm)
    return {
        "rows": rows,
        "totals": totals,
    }


@app.post("/api/calques-profils/upload")
def api_layers_profiles_upload():
    if "file" not in request.files:
        return jsonify({"error": "Aucun fichier recu"}), 400
    f = request.files["file"]
    if not f.filename:
        return jsonify({"error": "Nom de fichier vide"}), 400
    filename = f.filename
    filename_lower = filename.lower()
    source = request.form.get("source", "scia")
    suffix = Path(filename).suffix or ".ifc"
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
    tmp.close()
    tmp_path = Path(tmp.name)
    f.save(tmp_path)
    try:
        if filename_lower.endswith(".xml"):
            pm = core.read_scia_xml(tmp_path)
        elif filename_lower.endswith((".saf.xlsx", ".xlsx")):
            pm = core.read_saf(tmp_path)
        else:
            pm = core.process_ifc(tmp_path, log=lambda *_: None)
    except Exception as exc:
        traceback.print_exc()
        return jsonify({"error": f"Erreur de traitement: {exc}"}), 500
    if not pm.project_name or not filename_lower.endswith((".saf.xlsx", ".xlsx", ".xml")):
        pm.project_name = Path(filename).stem
    slot = _intra_slot(source)
    slot.clear()
    if filename_lower.endswith(".ifc"):
        slot["source_path"] = tmp_path
        slot["source_name"] = filename
    table = _layer_profile_table(pm)
    if pm.model is not None and _is_member_only_ifc(pm):
        meshes = lightweight_member_meshes(pm)
    elif pm.model is not None:
        import viewer_web
        meshes = viewer_web.extract_meshes(pm.model)
    else:
        meshes = []
    return jsonify({
        "ok": True,
        "filename": filename,
        "project_name": pm.project_name,
        "stats": pm.stats(),
        "meshes": meshes,
        "original_exportable": filename_lower.endswith(".ifc"),
        **table,
    })


@app.get("/api/calques-profils/export-original")
def api_layers_profiles_export_original():
    slot = _intra_slot(request.args.get("source", "scia"))
    source_path = Path(str(slot.get("source_path") or ""))
    source_name = str(slot.get("source_name") or source_path.name or "modele.ifc")
    if not source_path.exists() or source_path.suffix.lower() != ".ifc":
        return jsonify({"error": "Charge d'abord un IFC source."}), 400
    return send_file(
        source_path,
        as_attachment=True,
        download_name=source_name,
        mimetype="application/octet-stream",
    )


@app.post("/api/calques-profils/save-project-json")
def api_layers_profiles_save_project_json():
    project = request.get_json(silent=True) or {}
    if not isinstance(project, dict):
        return jsonify({"error": "Projet JSON invalide."}), 400
    source_name = str(
        project.get("source_file")
        or _intra_slot(project.get("source", "scia")).get("source_name")
        or project.get("project_name")
        or "anthony_intra"
    )
    payload = {
        **project,
        "saved_at": datetime.now().isoformat(timespec="seconds"),
        "app_root": str(APP_ROOT_DIR),
    }
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".json", mode="w", encoding="utf-8")
    tmp_path = Path(tmp.name)
    try:
        json.dump(payload, tmp, ensure_ascii=False, indent=2)
        tmp.close()
    except Exception as exc:
        try:
            tmp.close()
        except Exception:
            pass
        return jsonify({"error": f"Echec JSON: {exc}"}), 500
    return send_file(
        tmp_path,
        as_attachment=True,
        download_name=f"{_safe_project_filename(source_name)}_projet.json",
        mimetype="application/json",
    )


@app.post("/api/calques-profils/autosave")
def api_layers_profiles_autosave():
    """Auto-save the project JSON. If no project is set yet, create one in the
    app root named after the model -> that establishes the project home, so the
    history + PowerPoint start working without any manual Save."""
    data = request.get_json(silent=True) or {}
    source = _project_key(data.get("source"))
    project = data.get("project")
    if not isinstance(project, dict):
        return jsonify({"error": "Projet invalide."}), 400
    home = _project_home(source)
    if home is None:
        name = _safe_project_filename(
            project.get("project_name") or project.get("source_file") or "projet")
        APP_ROOT_DIR.mkdir(parents=True, exist_ok=True)
        _set_project_home(source, APP_ROOT_DIR / f"{name}{PROJECT_EXT}")
        home = _project_home(source)
    if home is None:
        return jsonify({"error": "Dossier projet indisponible."}), 500
    folder, name = home
    out_path = folder / f"{name}{PROJECT_EXT}"
    payload = {**project, "saved_at": datetime.now().isoformat(timespec="seconds"), "auto": True}
    try:
        folder.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except Exception as exc:
        traceback.print_exc()
        return jsonify({"error": f"Echec autosave: {exc}"}), 500
    return jsonify({"ok": True, "path": str(out_path), "project_name": name})


@app.get("/api/calques-profils/startup-project")
def api_layers_profiles_startup_project():
    """If the app was launched by double-clicking a .kaboom, return that project
    (and set it as the home) so the page loads it on startup. Consumed once."""
    raw = STARTUP_PROJECT.get("path")
    STARTUP_PROJECT["path"] = None
    if not raw:
        return jsonify({"ok": True, "project": None})
    path = Path(str(raw))
    if not path.exists():
        return jsonify({"ok": True, "project": None})
    try:
        project = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return jsonify({"ok": False, "error": f"Lecture projet: {exc}"}), 500
    source = _project_key(project.get("source"))
    _set_project_home(source, path)
    return jsonify({"ok": True, "project": project, "source": source,
                    "project_name": path.stem})


@app.post("/api/calques-profils/project-reset")
def api_layers_profiles_project_reset():
    """Forget the current project home for a tab, so the next auto-save starts a
    fresh project (used when a genuinely different IFC is loaded)."""
    data = request.get_json(silent=True) or {}
    INTRA_PROJECT[_project_key(data.get("source"))] = None
    return jsonify({"ok": True})


@app.get("/api/calques-profils/note-images")
def api_layers_profiles_note_images():
    names: list[str] = []
    if NOTES_IMAGES_DIR.is_dir():
        names = sorted(
            p.name for p in NOTES_IMAGES_DIR.iterdir()
            if p.is_file() and p.suffix.lower() in NOTES_IMAGE_EXTS
        )
    return jsonify({"images": names})


@app.get("/api/calques-profils/note-image/<path:name>")
def api_layers_profiles_note_image(name: str):
    if not NOTES_IMAGES_DIR.is_dir():
        return jsonify({"error": "Dossier d'images introuvable."}), 404
    return send_from_directory(NOTES_IMAGES_DIR, name)


@app.post("/api/calques-profils/save-annotated")
def api_layers_profiles_save_annotated():
    data = request.get_json(silent=True) or {}
    slot = _intra_slot(data.get("source", "scia"))
    source_path = Path(str(slot.get("source_path") or ""))
    source_name = str(slot.get("source_name") or source_path.name or "modele.ifc")
    if not source_path.exists() or source_path.suffix.lower() != ".ifc":
        return jsonify({"error": "Charge d'abord un IFC source."}), 400
    annotations = data.get("annotations") or []
    rows = data.get("rows") or []
    import annotate_ifc
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".ifc")
    tmp.close()
    out_path = Path(tmp.name)
    try:
        annotate_ifc.add_annotations(source_path, annotations, out_path, rows=rows)
    except Exception as exc:
        traceback.print_exc()
        return jsonify({"error": f"Echec annotation: {exc}"}), 500
    return send_file(
        out_path,
        as_attachment=True,
        download_name=f"{Path(source_name).stem}_notes.ifc",
        mimetype="application/octet-stream",
    )


# ---------------------------------------------------------------------------
# Note history (per source slot): keep old notes when a model is swapped/updated
# ---------------------------------------------------------------------------
def _history_source_dir(source):
    """Notes-history folder for this tab's project, or None if no project set."""
    home = _project_home(source)
    if home is None:
        return None
    folder, name = home
    return folder / f"{name}_historique"


def _history_entries(source) -> list[dict]:
    base = _history_source_dir(source)
    out: list[dict] = []
    if base is None or not base.is_dir():
        return out
    for entry in sorted(base.iterdir(), reverse=True):
        meta_path = entry / "meta.json"
        if not entry.is_dir() or not meta_path.exists():
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            meta = {}
        out.append({
            "id": entry.name,
            "timestamp": str(meta.get("timestamp") or entry.name),
            "project_name": str(meta.get("project_name") or ""),
            "source_name": str(meta.get("source_name") or ""),
            "note_count": int(meta.get("note_count") or 0),
        })
    return out


@app.post("/api/calques-profils/archive")
def api_layers_profiles_archive():
    """Snapshot the current slot (its notes + a copy of its source IFC) before
    the model is replaced, so previous notes are never lost."""
    data = request.get_json(silent=True) or {}
    source = data.get("source", "scia")
    project = data.get("project") or {}
    annotations = project.get("annotations") or []
    if not annotations:
        return jsonify({"ok": True, "skipped": "no notes"})
    base = _history_source_dir(source)
    if base is None:
        return jsonify({"ok": True, "skipped": "no project"})  # not saved yet
    slot = _intra_slot(source)
    source_path = Path(str(slot.get("source_path") or ""))
    source_name = str(slot.get("source_name") or source_path.name or "modele.ifc")
    stamp = datetime.now().strftime("%Y-%m-%d_%Hh%Mm%Ss")
    entry = base / stamp
    try:
        entry.mkdir(parents=True, exist_ok=True)
        (entry / "notes.json").write_text(
            json.dumps(project, ensure_ascii=False, indent=2), encoding="utf-8")
        if source_path.exists() and source_path.suffix.lower() == ".ifc":
            shutil.copyfile(source_path, entry / "modele.ifc")
        (entry / "meta.json").write_text(json.dumps({
            "timestamp": datetime.now().isoformat(timespec="seconds"),
            "project_name": str(project.get("project_name") or ""),
            "source_name": source_name,
            "note_count": len(annotations),
        }, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as exc:
        traceback.print_exc()
        return jsonify({"error": f"Echec archivage: {exc}"}), 500
    return jsonify({"ok": True, "id": stamp})


@app.get("/api/calques-profils/history")
def api_layers_profiles_history():
    source = request.args.get("source", "scia")
    home = _project_home(source)
    return jsonify({"ok": True, "entries": _history_entries(source),
                    "project": (home[1] if home else None)})


@app.get("/api/calques-profils/history-entry")
def api_layers_profiles_history_entry():
    source = request.args.get("source", "scia")
    entry_id = str(request.args.get("id") or "").strip()
    if not entry_id or any(sep in entry_id for sep in ("/", "\\", "..")):
        return jsonify({"error": "Entree d'historique invalide."}), 400
    base = _history_source_dir(source)
    if base is None:
        return jsonify({"error": "Aucun projet ouvert."}), 404
    entry = base / entry_id
    notes_path = entry / "notes.json"
    if not notes_path.exists():
        return jsonify({"error": "Entree d'historique introuvable."}), 404
    try:
        project = json.loads(notes_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return jsonify({"error": f"Lecture impossible: {exc}"}), 500
    ifc_path = entry / "modele.ifc"
    if ifc_path.exists():
        import base64
        project["source_ifc"] = {
            "name": project.get("source_file") or "modele.ifc",
            "type": "application/octet-stream",
            "data_base64": base64.b64encode(ifc_path.read_bytes()).decode("ascii"),
        }
    return jsonify({"ok": True, "project": project})


@app.post("/api/calques-profils/history-delete")
def api_layers_profiles_history_delete():
    data = request.get_json(silent=True) or {}
    source = data.get("source", "scia")
    entry_id = str(data.get("id") or "").strip()
    if not entry_id or any(sep in entry_id for sep in ("/", "\\", "..")):
        return jsonify({"error": "Entree d'historique invalide."}), 400
    base = _history_source_dir(source)
    if base is None:
        return jsonify({"ok": True})
    entry = base / entry_id
    if entry.is_dir():
        try:
            shutil.rmtree(entry)
        except Exception as exc:
            return jsonify({"error": f"Echec suppression: {exc}"}), 500
    return jsonify({"ok": True})


def _pptx_stamp_number(raw_bytes: bytes, shot_xy, number: int) -> "object":
    """Return a BytesIO of the screenshot with a red '#N' badge drawn at the
    marker position (shot_xy = {x, y} normalized 0..1). On any failure, returns
    the original image bytes unchanged."""
    import io as _io
    from PIL import Image, ImageDraw, ImageFont
    im = Image.open(_io.BytesIO(raw_bytes)).convert("RGB")
    width, height = im.size
    draw = ImageDraw.Draw(im)
    try:
        nx = float(shot_xy.get("x"))
        ny = float(shot_xy.get("y"))
    except Exception:
        nx, ny = 0.06, 0.08   # fall back to a top-left badge
    radius = max(18, int(min(width, height) * 0.04))
    cx = min(max(int(nx * width), radius), width - radius)
    cy = min(max(int(ny * height), radius), height - radius)
    draw.ellipse(
        [cx - radius, cy - radius, cx + radius, cy + radius],
        fill=(255, 90, 77), outline=(255, 255, 255), width=max(2, radius // 7),
    )
    text = f"#{number}"
    font = None
    for name in ("arialbd.ttf", "arial.ttf", "DejaVuSans-Bold.ttf"):
        try:
            font = ImageFont.truetype(name, int(radius * 0.95))
            break
        except Exception:
            continue
    if font is None:
        font = ImageFont.load_default()
    box = draw.textbbox((0, 0), text, font=font)
    tw, th = box[2] - box[0], box[3] - box[1]
    draw.text((cx - tw / 2 - box[0], cy - th / 2 - box[1]), text, fill=(255, 255, 255), font=font)
    out = _io.BytesIO()
    im.save(out, "JPEG", quality=88)
    out.seek(0)
    return out


def _pptx_place_image(slide, source, box_left, box_top, box_w, box_h):
    """Add a picture fitted inside a box (preserving ratio, centered)."""
    import io as _io
    from PIL import Image
    from pptx.util import Emu
    try:
        if hasattr(source, "seek"):
            source.seek(0)
            with Image.open(source) as im:
                px_w, px_h = im.size
            source.seek(0)
        else:
            with Image.open(source) as im:
                px_w, px_h = im.size
        ratio = min(box_w / px_w, box_h / px_h)
        pic_w, pic_h = int(px_w * ratio), int(px_h * ratio)
        left = int(box_left + (box_w - pic_w) / 2)
        top = int(box_top + (box_h - pic_h) / 2)
        slide.shapes.add_picture(source, Emu(left), Emu(top), width=Emu(pic_w), height=Emu(pic_h))
        return True
    except Exception:
        traceback.print_exc()
        return False


# --- Durable per-tab version store: the PowerPoint is always regenerated from
# these records, so deleting the .pptx loses nothing -- it is rebuilt in full. ---
def _pptx_store_dir(source):
    """Durable version store inside the project folder, or None if no project."""
    home = _project_home(source)
    if home is None:
        return None
    folder, name = home
    return folder / f"{name}_versions"


def _pptx_load_records(source) -> list[dict]:
    base = _pptx_store_dir(source)
    if base is None or not base.is_dir():
        return []
    records = []
    for fp in sorted(base.glob("v*.json")):
        try:
            records.append(json.loads(fp.read_text(encoding="utf-8")))
        except Exception:
            continue
    records.sort(key=lambda r: int(r.get("version") or 0))
    return records


def _pptx_write_record(source, record) -> None:
    base = _pptx_store_dir(source)
    base.mkdir(parents=True, exist_ok=True)
    (base / f"v{int(record['version']):03d}.json").write_text(
        json.dumps(record, ensure_ascii=False), encoding="utf-8")


def _pptx_out_path(source):
    """The .pptx lives next to the project file, or None if no project set."""
    home = _project_home(source)
    if home is None:
        return None
    folder, name = home
    return folder / f"{name}_notes.pptx"


def _pptx_table_path(source):
    """The saved profile table (first slide), or None if no project set."""
    home = _project_home(source)
    if home is None:
        return None
    folder, name = home
    return folder / f"{name}_table.json"


def _pptx_load_table(source):
    path = _pptx_table_path(source)
    if path is None or not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _render_deck(source) -> "Path | None":
    """Render the whole .pptx for a tab: saved table slide + every version."""
    out_path = _pptx_out_path(source)
    if out_path is None:
        return None
    _render_pptx_from_records(_pptx_load_records(source), out_path, _pptx_load_table(source))
    return out_path


def _pptx_add_table_slide(prs, blank, sw, table, Inches, Pt, RGBColor, PP_ALIGN, MSO_ANCHOR):
    """First slide: the profile table (Calque / Profilé / Entraxe / OSB / ...)."""
    rows = (table or {}).get("rows") or []
    if not rows:
        return
    headers = ["Calque", "Profilé", "Entraxe", "OSB", "Ép. OSB", "Panneau OSB"]
    keys = ["layer", "profile", "spacing", "osb", "osb_ep", "osb_panneau"]
    slide = prs.slides.add_slide(blank)
    title = slide.shapes.add_textbox(Inches(0.4), Inches(0.25), sw - Inches(0.8), Inches(0.6))
    title.text_frame.text = "Tableau des profilés"
    title.text_frame.paragraphs[0].font.size = Pt(28)
    title.text_frame.paragraphs[0].font.bold = True

    n = len(rows) + 1
    top, avail_h = Inches(1.0), Inches(6.0)
    row_h = min(Inches(0.42), int(avail_h / n))
    table_h = row_h * n
    shape = slide.shapes.add_table(n, len(headers), Inches(0.4), top,
                                   sw - Inches(0.8), table_h).table
    fsize = Pt(12) if len(rows) <= 16 else Pt(10)
    for j, h in enumerate(headers):
        cell = shape.cell(0, j)
        cell.text = h
        p = cell.text_frame.paragraphs[0]
        p.font.bold = True
        p.font.size = fsize
        p.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)
        cell.fill.solid()
        cell.fill.fore_color.rgb = RGBColor(0x2F, 0x6D, 0xB0)
    for i, r in enumerate(rows, start=1):
        for j, key in enumerate(keys):
            cell = shape.cell(i, j)
            cell.text = str(r.get(key) or "")
            cell.text_frame.paragraphs[0].font.size = fsize


def _render_pptx_from_records(records, out_path, table=None) -> None:
    """Rebuild the whole deck (table slide + every version block)."""
    import base64
    from pptx import Presentation
    from pptx.util import Inches, Pt
    from pptx.dml.color import RGBColor
    from pptx.enum.shapes import MSO_SHAPE
    from pptx.enum.text import PP_ALIGN, MSO_ANCHOR

    def fmt(iso):
        try:
            return datetime.fromisoformat(iso).strftime("%d/%m/%Y à %H:%M")
        except Exception:
            return str(iso or "")

    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)
    blank = prs.slide_layouts[6]
    sw = prs.slide_width
    content_top, content_h = Inches(0.95), Inches(5.3)

    _pptx_add_table_slide(prs, blank, sw, table, Inches, Pt, RGBColor, PP_ALIGN, MSO_ANCHOR)

    for rec in records:
        notes = rec.get("notes") or []
        existing_total = len(prs.slides)
        note_start = existing_total + 2
        note_end = existing_total + 1 + len(notes)
        created = rec.get("created") or ""
        updated = rec.get("updated") or created
        date_line = (f"Mis à jour le {fmt(updated)}" if updated and updated != created
                     else f"Créé le {fmt(created)}")

        sep = prs.slides.add_slide(blank)
        bg = sep.shapes.add_shape(MSO_SHAPE.RECTANGLE, 0, 0, sw, prs.slide_height)
        bg.fill.solid()
        bg.fill.fore_color.rgb = RGBColor(0x2F, 0x6D, 0xB0)
        bg.line.fill.background()
        sep_box = sep.shapes.add_textbox(Inches(0.6), Inches(2.4), sw - Inches(1.2), Inches(2.7))
        stf = sep_box.text_frame
        stf.word_wrap = True
        sep_lines = (
            (f"Version {rec.get('version')}", 54, True),
            (f"Modèle : {rec.get('model') or ''}", 24, False),
            (date_line, 22, False),
            (f"{len(notes)} note(s) · diapositives {note_start} à {note_end}", 20, False),
        )
        for idx, (text, size, bold) in enumerate(sep_lines):
            para = stf.paragraphs[0] if idx == 0 else stf.add_paragraph()
            para.text = text
            para.font.size = Pt(size)
            para.font.bold = bold
            para.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)
            para.alignment = PP_ALIGN.CENTER

        for i, note in enumerate(notes, start=1):
            slide = prs.slides.add_slide(blank)
            number = note.get("number") or i
            layer = str(note.get("layer") or "").strip()
            title_box = slide.shapes.add_textbox(Inches(0.4), Inches(0.18), sw - Inches(2.9), Inches(0.6))
            tf = title_box.text_frame
            tf.text = f"Note #{number}" + (f"   {layer}" if layer else "")
            tf.paragraphs[0].font.size = Pt(24)
            tf.paragraphs[0].font.bold = True

            done = bool(note.get("done"))
            badge = slide.shapes.add_shape(
                MSO_SHAPE.ROUNDED_RECTANGLE, sw - Inches(2.35), Inches(0.16), Inches(1.95), Inches(0.56))
            badge.fill.solid()
            badge.fill.fore_color.rgb = RGBColor(0x46, 0xC2, 0x65) if done else RGBColor(0xFF, 0x5A, 0x4D)
            badge.line.fill.background()
            try:
                badge.shadow.inherit = False
            except Exception:
                pass
            btf = badge.text_frame
            btf.word_wrap = False
            btf.vertical_anchor = MSO_ANCHOR.MIDDLE
            btf.text = "FAIT" if done else "À FAIRE"
            bpara = btf.paragraphs[0]
            bpara.font.size = Pt(16)
            bpara.font.bold = True
            bpara.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)
            bpara.alignment = PP_ALIGN.CENTER

            img_name = str(note.get("image") or "").strip()
            comment_img = NOTES_IMAGES_DIR / img_name if img_name else None
            has_comment_img = bool(comment_img and comment_img.exists())

            shot = str(note.get("screenshot") or "")
            if shot.startswith("data:") and "," in shot:
                shot = shot.split(",", 1)[1]
            if shot:
                try:
                    raw = base64.b64decode(shot)
                    stamped = _pptx_stamp_number(raw, note.get("shot_xy") or {}, number)
                    box_w = Inches(7.7) if has_comment_img else sw - Inches(0.8)
                    _pptx_place_image(slide, stamped, Inches(0.4), content_top, box_w, content_h)
                except Exception:
                    traceback.print_exc()

            if has_comment_img:
                _pptx_place_image(slide, str(comment_img), Inches(8.3), content_top,
                                  Inches(4.6), content_h)

            comment_box = slide.shapes.add_textbox(Inches(0.4), Inches(6.45), sw - Inches(0.8), Inches(0.9))
            cf = comment_box.text_frame
            cf.word_wrap = True
            comment_text = str(note.get("comment") or "").strip()
            if not comment_text and not has_comment_img:
                comment_text = "(sans commentaire)"
            cf.text = comment_text
            cf.paragraphs[0].font.size = Pt(16)

    prs.save(str(out_path))


@app.post("/api/calques-profils/export-pptx")
def api_layers_profiles_export_pptx():
    """Add / refresh the current notes as a version in this tab's deck. Versions
    live in a durable store and the .pptx is fully regenerated from it, so the
    .pptx can be deleted and is rebuilt with every previous version intact."""
    data = request.get_json(silent=True) or {}
    notes = data.get("notes") or []
    project_name = str(data.get("project_name") or "notes").strip() or "notes"
    source = str(data.get("source") or "scia").strip().lower()
    if source not in INTRA_SOURCES:
        source = "scia"
    if not notes:
        return jsonify({"error": "Aucune note a exporter."}), 400
    if _project_home(source) is None:
        # No saved project -> no version store. Tell the UI to prompt a Save.
        return jsonify({"ok": True, "skipped": "no project"})
    try:
        import pptx  # noqa: F401  (ensure the lib is present before doing work)
    except Exception as exc:
        return jsonify({"error": f"python-pptx indisponible: {exc}"}), 500

    update_only = bool(data.get("update_only"))
    mode = str(data.get("mode") or "append")
    target = data.get("target_version")

    fields = ("number", "layer", "name", "comment", "image", "done", "screenshot", "shot_xy")
    note_payload = [{k: n.get(k) for k in fields} for n in notes]
    now_iso = datetime.now().isoformat(timespec="seconds")

    records = _pptx_load_records(source)
    # 'update' targets an existing version (status refresh / edits of the loaded
    # model); otherwise a new version is appended (each loaded IFC = next slide
    # block). The deck keeps accumulating in the same project.
    rec = None
    if (mode == "update" or update_only) and target is not None:
        rec = next((r for r in records if int(r.get("version") or 0) == int(target)), None)
    if rec is not None:
        rec["notes"] = note_payload
        rec["updated"] = now_iso
        version = int(rec["version"])
    elif update_only:
        return jsonify({"ok": True, "skipped": "no version to update"})
    else:
        version = (max(int(r.get("version") or 0) for r in records) + 1) if records else 1
        rec = {"version": version, "model": project_name,
               "created": now_iso, "updated": now_iso, "notes": note_payload}
        records.append(rec)

    try:
        _pptx_write_record(source, rec)
        out_path = _render_deck(source)
    except Exception as exc:
        traceback.print_exc()
        return jsonify({"error": f"Echec PowerPoint: {exc}"}), 500
    return jsonify({"ok": True, "path": str(out_path), "count": len(notes),
                    "version": version, "versions": len(records)})


@app.post("/api/calques-profils/save-table")
def api_layers_profiles_save_table():
    """Save the profile table as the FIRST slide of this tab's PowerPoint. Only
    runs on an explicit click, so the table never changes on its own."""
    data = request.get_json(silent=True) or {}
    source = _project_key(data.get("source"))
    rows = data.get("rows") or []
    path = _pptx_table_path(source)
    if path is None:
        return jsonify({"ok": True, "skipped": "no project"})
    try:
        import pptx  # noqa: F401
    except Exception as exc:
        return jsonify({"error": f"python-pptx indisponible: {exc}"}), 500
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"rows": rows}, ensure_ascii=False), encoding="utf-8")
        out_path = _render_deck(source)
    except Exception as exc:
        traceback.print_exc()
        return jsonify({"error": f"Echec sauvegarde tableau: {exc}"}), 500
    return jsonify({"ok": True, "path": str(out_path), "rows": len(rows)})


@app.get("/api/calques-profils/pptx-ensure")
def api_layers_profiles_pptx_ensure():
    """Rebuild this tab's .pptx from the durable store if it was deleted."""
    source = request.args.get("source", "scia")
    out_path = _pptx_out_path(source)
    if out_path is None:
        return jsonify({"ok": True, "versions": 0, "rebuilt": False, "path": ""})
    records = _pptx_load_records(source)
    has_table = _pptx_load_table(source) is not None
    rebuilt = False
    if (records or has_table) and not out_path.exists():
        try:
            _render_deck(source)
            rebuilt = True
        except Exception as exc:
            traceback.print_exc()
            return jsonify({"error": f"Echec reconstruction: {exc}"}), 500
    return jsonify({"ok": True, "versions": len(records), "rebuilt": rebuilt,
                    "path": str(out_path) if (records or has_table) else ""})


@app.post("/api/upload")
def api_upload():
    if "file" not in request.files:
        return jsonify({"error": "Aucun fichier reçu"}), 400
    f = request.files["file"]
    if not f.filename:
        return jsonify({"error": "Nom de fichier vide"}), 400
    filename = f.filename
    filename_lower = filename.lower()
    suffix = Path(filename).suffix or ".ifc"
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
    tmp.close()
    tmp_path = Path(tmp.name)
    f.save(tmp_path)
    xml_def_source = None
    try:
        if filename_lower.endswith(".xml"):
            pm = core.read_scia_xml(tmp_path)
            candidate_def = BASE_DIR / f"{Path(filename).name}.def"
            if candidate_def.exists():
                xml_def_source = candidate_def
        elif filename_lower.endswith((".saf.xlsx", ".xlsx")):
            pm = core.read_saf(tmp_path)
        else:
            pm = core.process_ifc(tmp_path, log=lambda *_: None)
    except Exception as exc:
        traceback.print_exc()
        return jsonify({"error": f"Erreur de traitement: {exc}"}), 500
    if not pm.project_name:
        pm.project_name = Path(filename).stem
    if not filename_lower.endswith((".saf.xlsx", ".xlsx", ".xml")):
        pm.project_name = Path(filename).stem
        _normalize_section_profiles(pm)
        _simplify_section_names(pm)
    session = Session(ifc_path=tmp_path, pm=pm, xml_def_source=xml_def_source)
    session.panel_framing = _normalize_panel_framing_settings(session.panel_framing)
    session.opening_header_doubling = _normalize_opening_header_doubling_settings(
        session.opening_header_doubling
    )
    session.beam_doubling = _normalize_beam_doubling_settings(
        session.beam_doubling
    )
    session.load_distribution_panels = _normalize_load_distribution_panel_settings(
        session.load_distribution_panels
    )
    # SAF/XLSX/XML already contain the analytical graph. Rebuilding them from
    # inferred panel contours would drop inner generated bars, releases and
    # point supports that are stored in the file and import correctly in SCIA.
    if not filename_lower.endswith((".saf.xlsx", ".xlsx", ".xml")):
        _rebuild_session_graph(session)
    STATE["current"] = session
    warning = ""
    if filename_lower.endswith(".xml") and len(pm.elements) == 0:
        warning = (
            "Ce XML ne contient aucun cadre rectangulaire detecte. "
            "Si c'est un fichier *_diagonals.xml, charge plutot le XML "
            "du modele SCIA complet avant de generer les diagonales."
        )
    return jsonify({"ok": True, "stats": pm.stats(), "warning": warning,
                    "elements": _elements_dump(pm),
                    "sections": _sections_dump(pm),
                    "profiles": _profiles_dump(),
                    "panel_framing": session.panel_framing,
                    "opening_header_doubling": _opening_header_doubling_payload(session),
                    "beam_doubling": _beam_doubling_payload(session),
                    "load_distribution_panels": _load_distribution_panel_payload(session),
                    "mur_ext_foot_releases": _mur_ext_foot_release_payload(session)})


def _elements_dump(pm: core.ProcessedModel) -> list[dict]:
    return [{
        "guid": e.guid, "ifc_type": e.ifc_type, "name": e.name,
        "category": e.category, "layer": e.layer,
        "profile": e.profile_saf, "section": e.profile_section,
        "source": e.profile_source, "skipped": e.skipped,
        "rings": len(e.rings),
    } for e in pm.elements]


def _sections_dump(pm: core.ProcessedModel) -> list[dict]:
    section_usage = _section_usage(pm)
    return [{
        "name": name,
        "section": name,
        "profile": spec.saf_profile(),
        "designation": spec.profile_designation(","),
        "profile_key": PROFILE_CATALOG.key_for_spec(spec),
        "H": spec.H, "B": spec.B, "lip": spec.lip, "t": spec.t,
        "flange_t": getattr(spec, "flange_t", 0.0),
        "family": _profile_family_name(spec),
        "layers": section_usage.get(name, {}).get("layers", []),
        "member_count": section_usage.get(name, {}).get("member_count", 0),
    } for name, spec in sorted(pm.sections.items(), key=_section_sort_key)]


def _profiles_dump() -> list[dict]:
    return PROFILE_CATALOG.public_profiles()


def _section_usage(pm: core.ProcessedModel) -> dict[str, dict]:
    by_section: dict[str, dict] = {}
    layer_order = {name: index for index, name in enumerate(LAYER_COLORS)}
    for member in pm.graph.members():
        usage = by_section.setdefault(
            member.section,
            {"layers": set(), "member_count": 0},
        )
        usage["layers"].add(member.layer)
        usage["member_count"] += 1
    out = {}
    for section, usage in by_section.items():
        layers = sorted(
            usage["layers"],
            key=lambda name: (layer_order.get(name, len(layer_order)), name),
        )
        out[section] = {
            "layers": layers,
            "member_count": usage["member_count"],
        }
    return out


def _normalize_section_profiles(pm: core.ProcessedModel) -> None:
    for name, spec in list(pm.sections.items()):
        pm.sections[name] = PROFILE_CATALOG.catalog_spec(spec)
    _sync_element_profiles(pm)


def _sync_element_profiles(pm: core.ProcessedModel) -> None:
    for element in pm.elements:
        spec = pm.sections.get(element.profile_section)
        if spec is not None:
            element.profile_saf = spec.saf_profile()


def _simple_section_number(name: str) -> int | None:
    text = str(name or "").strip().upper()
    if len(text) > 1 and text[0] == "C" and text[1:].isdigit():
        return int(text[1:])
    return None


def _section_sort_key(item: tuple[str, core.ProfileSpec]) -> tuple:
    name, spec = item
    simple_number = _simple_section_number(name)
    if simple_number is not None:
        return (0, simple_number)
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


def _section_signature(spec: core.ProfileSpec) -> tuple:
    return (
        spec.normalized_family(),
        int(spec.H),
        int(spec.B),
        int(spec.lip),
        round(float(spec.t), 6),
    )


def _find_matching_section_name(
    sections: dict[str, core.ProfileSpec],
    target: core.ProfileSpec,
) -> str | None:
    target_signature = _section_signature(target)
    for name, spec in sorted(sections.items(), key=_section_sort_key):
        if _section_signature(spec) == target_signature:
            return name
    return None


def _next_simple_section_name(sections: dict[str, core.ProfileSpec]) -> str:
    used = {str(name).strip().upper() for name in sections}
    highest = max(
        (_simple_section_number(name) or 0 for name in sections),
        default=0,
    )
    candidate_number = highest + 1
    while f"C{candidate_number}" in used:
        candidate_number += 1
    return f"C{candidate_number}"


def _simplify_section_names(pm: core.ProcessedModel) -> None:
    if not pm.sections:
        return

    mapping: dict[str, str] = {}
    new_sections: dict[str, core.ProfileSpec] = {}
    signature_names: dict[tuple, str] = {}

    simple_items = [
        (name, spec)
        for name, spec in pm.sections.items()
        if _simple_section_number(name) is not None
    ]
    for name, spec in sorted(simple_items, key=_section_sort_key):
        signature = _section_signature(spec)
        if signature in signature_names:
            mapping[name] = signature_names[signature]
            continue
        signature_names[signature] = name
        mapping[name] = name
        new_sections[name] = spec

    for name, spec in sorted(pm.sections.items(), key=_section_sort_key):
        if name in mapping:
            continue
        signature = _section_signature(spec)
        existing_name = signature_names.get(signature)
        if existing_name is not None:
            mapping[name] = existing_name
            continue
        new_name = _next_simple_section_name(new_sections)
        signature_names[signature] = new_name
        mapping[name] = new_name
        new_sections[new_name] = spec

    if len(new_sections) == len(pm.sections) and all(
        old == new for old, new in mapping.items()
    ):
        return

    for member in pm.graph.members():
        member.section = mapping.get(member.section, member.section)
    for element in pm.elements:
        element.profile_section = mapping.get(
            element.profile_section,
            element.profile_section,
        )
    pm.sections = new_sections
    _sync_element_profiles(pm)


def _simplify_graph_sections(
    graph: core.Graph,
    sections: dict[str, core.ProfileSpec],
    base_sections: dict[str, core.ProfileSpec] | None = None,
) -> tuple[dict[str, core.ProfileSpec], dict[str, str]]:
    if not sections:
        return sections, {}

    base_sections = base_sections or {}
    allocated_sections = dict(base_sections)
    signature_names: dict[tuple, str] = {}
    for name, spec in sorted(base_sections.items(), key=_section_sort_key):
        signature_names.setdefault(_section_signature(spec), name)

    mapping: dict[str, str] = {}
    new_sections: dict[str, core.ProfileSpec] = {}
    for name, spec in sorted(sections.items(), key=_section_sort_key):
        signature = _section_signature(spec)
        new_name = signature_names.get(signature)
        if new_name is None:
            if (
                _simple_section_number(name) is not None
                and name not in allocated_sections
                and name not in new_sections
            ):
                new_name = name
            else:
                new_name = _next_simple_section_name({
                    **allocated_sections,
                    **new_sections,
                })
            signature_names[signature] = new_name
            allocated_sections[new_name] = spec
        mapping[name] = new_name
        new_sections.setdefault(new_name, allocated_sections.get(new_name, spec))

    for member in graph.members():
        member.section = mapping.get(member.section, member.section)
    return new_sections, mapping


def _remap_report_sections(report_or_reports, mapping: dict[str, str]) -> None:
    if not mapping:
        return
    reports = report_or_reports if isinstance(report_or_reports, list) else [report_or_reports]
    for report in reports:
        if isinstance(report, dict):
            section = report.get("section")
            if section in mapping:
                report["section"] = mapping[section]


def _bridge_env() -> dict:
    env = os.environ.copy()
    env["SCIA_SYSTEM_DIR"] = str(SCIA_SYSTEM_PATH)
    env["SCIA_OPENAPI_DIR"] = str(SCIA_OPENAPI_DIR)
    return env


def _ensure_scia_bridge_built() -> None:
    sources = [SCIA_BRIDGE_PROJECT, BASE_DIR / "scia_bridge" / "Program.cs"]
    if SCIA_BRIDGE_EXE.exists() and all(
        source.stat().st_mtime <= SCIA_BRIDGE_EXE.stat().st_mtime
        for source in sources
        if source.exists()
    ):
        return
    result = subprocess.run(
        ["dotnet", "build", str(SCIA_BRIDGE_PROJECT), "-c", "Release"],
        cwd=BASE_DIR,
        env=_bridge_env(),
        text=True,
        capture_output=True,
        timeout=120,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stdout + result.stderr)


def _json_from_bridge_stdout(stdout: str) -> dict:
    lines = stdout.splitlines()
    for start in range(len(lines)):
        text = "\n".join(lines[start:]).strip()
        if not text.startswith("{"):
            continue
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            continue
    return {"ok": False, "error": "Bridge JSON introuvable", "stdout": stdout}


def _with_friendly_scia_error(payload: dict) -> dict:
    detail = "\n".join(
        str(payload.get(key, ""))
        for key in ("error", "exception", "stdout", "stderr")
    )
    if "ESAApp isn't opened from this environment" in detail or "SCIA Engineer is open" in detail:
        payload["error"] = (
            "SCIA est deja ouvert hors de l'application. Ferme cette session SCIA, "
            "puis relance avec le bouton Ouvrir dans SCIA."
        )
    elif "SEHException" in detail and "Engineer26" in detail:
        payload["error"] = (
            "SCIA 26 est bien selectionne, mais son OpenAPI a plante pendant l'import SAF. "
            "Le SAF a ete genere; ferme SCIA et relance, ou importe ce SAF manuellement dans SCIA 26."
        )
    return payload


def _run_scia_bridge(args: list[str], timeout_s: int = 240) -> dict:
    _ensure_scia_bridge_built()
    result = subprocess.run(
        [str(SCIA_BRIDGE_EXE), *args],
        cwd=BASE_DIR,
        env=_bridge_env(),
        text=True,
        capture_output=True,
        timeout=timeout_s,
    )
    payload = _json_from_bridge_stdout(result.stdout)
    payload["returncode"] = result.returncode
    if result.stderr:
        payload["stderr"] = result.stderr
    if result.stdout:
        payload["stdout"] = result.stdout
    return _with_friendly_scia_error(payload)


@app.get("/api/profiles")
def api_profiles():
    return jsonify({"profiles": _profiles_dump()})


@app.post("/api/sections")
def api_update_section():
    session = STATE.get("current")
    if session is None:
        return jsonify({"error": "Aucun IFC chargÃ©"}), 400
    payload = request.get_json(silent=True) or {}
    section = str(payload.get("section") or "").strip()
    profile_key = str(payload.get("profile_key") or "").strip()
    if section not in session.pm.sections:
        return jsonify({"error": "Section inconnue"}), 404
    spec = PROFILE_CATALOG.spec_for_key(
        profile_key,
        source=f"user override: {profile_key}",
    )
    if spec is None:
        return jsonify({"error": "Profil inconnu"}), 400
    session.pm.sections[section] = spec
    _sync_element_profiles(session.pm)
    return jsonify({
        "ok": True,
        "sections": _sections_dump(session.pm),
        "profiles": _profiles_dump(),
    })


@app.get("/api/preview")
def api_preview():
    session = STATE.get("current")
    if session is None:
        return jsonify({"error": "Aucun IFC charge"}), 400
    meshes = [] if (
        session.pm.model is None or _is_member_only_ifc(session.pm)
    ) else extract_meshes(session.pm.model, session.pm)
    beams = beam_segments(session.pm)
    supports = point_supports(session.pm)
    panels = panel_boundaries(session.pm, session.disabled_panel_ids)
    for panel in panels:
        frame = _panel_chord_frame_for_truss(panel["id"])
        if frame is not None:
            panel["truss_frame"] = frame
    bbox = compute_bbox(meshes, beams)
    return jsonify({
        "meshes": meshes,
        "beams": beams,
        "supports": supports,
        "panels": panels,
        "bbox": bbox,
        "layer_colors": {k: list(v) for k, v in LAYER_COLORS.items()},
        "panel_framing": session.panel_framing,
        "opening_header_doubling": _opening_header_doubling_payload(session),
        "beam_doubling": _beam_doubling_payload(session),
        "load_distribution_panels": _load_distribution_panel_payload(session),
        "mur_ext_foot_releases": _mur_ext_foot_release_payload(session),
    })


@app.get("/api/scia/probe")
def api_scia_probe():
    scia_path = str(request.args.get("scia_path") or "").strip()
    openapi_dir = str(request.args.get("openapi_dir") or "").strip()
    args = ["probe"]
    if scia_path:
        args.extend(["--scia-path", scia_path])
    if openapi_dir:
        args.extend(["--openapi-dir", openapi_dir])
    try:
        payload = _run_scia_bridge(args, timeout_s=30)
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500
    return jsonify(payload), (200 if payload.get("ok") else 500)


@app.post("/api/scia/push")
def api_scia_push():
    session = STATE.get("current")
    if session is None:
        return jsonify({"error": "Aucun IFC chargÃ©"}), 400
    payload = request.get_json(silent=True) or {}
    esa_path = str(payload.get("esa_path") or "").strip()
    scia_path = str(payload.get("scia_path") or "").strip()
    openapi_dir = str(payload.get("openapi_dir") or "").strip()
    dry_run = bool(payload.get("dry_run"))
    visible = bool(payload.get("visible", True))
    close_project = bool(payload.get("close"))
    save_on_close = bool(payload.get("save"))

    sync_dir = Path(tempfile.gettempdir()) / "dap_scia_sync"
    sync_dir.mkdir(parents=True, exist_ok=True)
    saf_path = sync_dir / f"{session.pm.project_name}.saf.xlsx"
    core.write_saf(
        saf_path,
        session.pm.graph,
        session.pm.project_name,
        session.pm.sections,
        ignored_groups=_ignored_groups_for_export(session),
        load_distribution_panels=_load_distribution_panels_for_export(session),
        # Seed the default load model only for a fresh import (new project);
        # an update of an existing .esa must keep its own load model intact.
        include_load_model=not bool(esa_path),
    )

    args = ["update" if esa_path else "import", "--saf", str(saf_path)]
    if esa_path:
        args.extend(["--esa", esa_path])
    if scia_path:
        args.extend(["--scia-path", scia_path])
    if openapi_dir:
        args.extend(["--openapi-dir", openapi_dir])
    if dry_run:
        args.append("--dry-run")
    if visible:
        args.append("--visible")
    if close_project:
        args.append("--close")
    if save_on_close:
        args.append("--save")

    try:
        result = _run_scia_bridge(args)
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc), "saf": str(saf_path)}), 500
    result["saf"] = str(saf_path)
    return jsonify(result), (200 if result.get("ok") else 500)


@app.post("/api/panels/disable")
def api_disable_panel():
    session = STATE.get("current")
    if session is None:
        return jsonify({"error": "Aucun IFC chargé"}), 400
    payload = request.get_json(silent=True) or {}
    panel_id = str(payload.get("panel_id") or "").strip()
    disabled = bool(payload.get("disabled"))
    if _panel_ref(session.pm, panel_id) is None:
        return jsonify({"error": "Panneau inconnu"}), 404
    if disabled:
        session.disabled_panel_ids.add(panel_id)
        disabled_prefix = ""
        ref = _panel_ref(session.pm, panel_id)
        if ref is not None:
            report, ring_index = ref
            if ring_index == 0:
                disabled_prefix = f"{report.guid}:"
        panel_configs = [
            item for item in session.panel_framing.get("panel_configs", [])
            if item.get("panel_id") != panel_id
        ]
        session.panel_framing["panel_configs"] = panel_configs
        session.panel_framing["panel_ids"] = [
            item["panel_id"] for item in panel_configs
        ]
        if not panel_configs:
            session.panel_framing["enabled"] = False
        load_configs = [
            item for item in session.load_distribution_panels.get("panel_configs", [])
            if item.get("panel_id") != panel_id
            and not (
                disabled_prefix
                and str(item.get("panel_id") or "").startswith(disabled_prefix)
            )
        ]
        session.load_distribution_panels["panel_configs"] = load_configs
        wind_ids = [
            current_id for current_id in session.load_distribution_panels.get("wind_excluded_panel_ids", [])
            if current_id != panel_id
            and not (
                disabled_prefix
                and str(current_id).startswith(disabled_prefix)
            )
        ]
        session.load_distribution_panels["wind_excluded_panel_ids"] = wind_ids
        opening_ids = session.opening_header_doubling.get("opening_ids", [])
        opening_ids = [
            opening_id for opening_id in opening_ids
            if opening_id != panel_id
            and not (
                disabled_prefix
                and opening_id.startswith(disabled_prefix)
                and opening_id.rsplit(":", 1)[-1] != "0"
            )
        ]
        session.opening_header_doubling["opening_ids"] = opening_ids
        if not opening_ids:
            session.opening_header_doubling["enabled"] = False
    else:
        session.disabled_panel_ids.discard(panel_id)
    _rebuild_session_graph(session)
    beams = beam_segments(session.pm)
    supports = point_supports(session.pm)
    panels = panel_boundaries(session.pm, session.disabled_panel_ids)
    return jsonify({
        "ok": True,
        "stats": session.pm.stats(),
        "beams": beams,
        "supports": supports,
        "panels": panels,
        "opening_header_doubling": _opening_header_doubling_payload(session),
        "beam_doubling": _beam_doubling_payload(session),
        "load_distribution_panels": _load_distribution_panel_payload(session),
        "mur_ext_foot_releases": _mur_ext_foot_release_payload(session),
    })


@app.post("/api/panels/split")
def api_panel_split():
    """Split one panel polygon by a line defined by two world points.

    Request JSON: { panel_id, p1: [x,y,z], p2: [x,y,z] }   (points in METRES)
    The points are projected onto the panel's plane before the split.
    On success the original ElementReport is removed and replaced by two
    new ElementReports whose rings are the two half-polygons. The graph
    members are NOT modified — bars that cross the cut continue to
    belong to whichever half they geometrically fall in (or both if
    spanning the cut).
    """
    session = STATE.get("current")
    if session is None:
        return jsonify({"error": "Aucun fichier charge"}), 400
    payload = request.get_json(silent=True) or {}
    panel_id = str(payload.get("panel_id") or "").strip()
    beam_name = str(payload.get("beam_name") or "").strip()
    raw_p1 = payload.get("p1")
    raw_p2 = payload.get("p2")
    if not panel_id:
        return jsonify({"error": "panel_id requis"}), 400
    if beam_name:
        member = {mb.name: mb for mb in session.pm.graph.members()}.get(beam_name)
        if member is None:
            return jsonify({"error": f"Barre inconnue: {beam_name}"}), 404
        node_coords = {
            name: np.asarray([x, y, z], dtype=float)
            for name, x, y, z in session.pm.graph.nodes()
        }
        p1_mm = node_coords.get(member.n1)
        p2_mm = node_coords.get(member.n2)
        if p1_mm is None or p2_mm is None:
            return jsonify({"error": "Noeuds de la barre introuvables"}), 400
    else:
        if not isinstance(raw_p1, list) or not isinstance(raw_p2, list):
            return jsonify({"error": "Selectionne une barre de coupe"}), 400
        if len(raw_p1) != 3 or len(raw_p2) != 3:
            return jsonify({"error": "p1 et p2 doivent contenir 3 coordonnees"}), 400
        try:
            p1_mm = np.array([float(raw_p1[0]) * 1000.0,
                              float(raw_p1[1]) * 1000.0,
                              float(raw_p1[2]) * 1000.0])
            p2_mm = np.array([float(raw_p2[0]) * 1000.0,
                              float(raw_p2[1]) * 1000.0,
                              float(raw_p2[2]) * 1000.0])
        except (TypeError, ValueError):
            return jsonify({"error": "p1 et p2 invalides"}), 400
    ref = _panel_ref(session.pm, panel_id)
    if ref is None:
        return jsonify({"error": "Panneau inconnu"}), 404
    report, ring_index = ref
    if ring_index != 0:
        return jsonify({"error": "La coupe ne s'applique qu'au contour principal du panneau"}), 400
    ring = [np.asarray(p, dtype=float) for p in report.rings[ring_index]]
    if len(ring) < 3:
        return jsonify({"error": "Panneau invalide pour decoupe"}), 400
    normal = core._clean_plane_normal(core.polygon_normal(ring))
    split = core.split_polygon_by_line(ring, p1_mm, p2_mm, normal)
    if split is None:
        return jsonify({"error": "La droite ne coupe pas correctement ce panneau (besoin de 2 intersections sur le bord)"}), 400
    left_ring, right_ring = split
    if core._polygon_area_3d([np.asarray(p, float) for p in left_ring]) < 1.0 or \
       core._polygon_area_3d([np.asarray(p, float) for p in right_ring]) < 1.0:
        return jsonify({"error": "La coupe produirait un panneau d'aire nulle"}), 400
    plane_offset = float(np.dot(normal, ring[0]))
    left_np = [np.asarray(p, dtype=float) for p in left_ring]
    right_np = [np.asarray(p, dtype=float) for p in right_ring]
    origin = ring[0]
    u_axis, v_axis = core._plane_basis_from_normal(normal)

    def to_2d(points):
        return [
            (
                float(np.dot(np.asarray(point, dtype=float) - origin, u_axis)),
                float(np.dot(np.asarray(point, dtype=float) - origin, v_axis)),
            )
            for point in points
        ]

    left_2d = to_2d(left_np)
    right_2d = to_2d(right_np)
    cut_dir = p2_mm - p1_mm
    cut_dir = cut_dir - float(np.dot(cut_dir, normal)) * normal
    cut_len = float(np.linalg.norm(cut_dir))
    if cut_len < core.MIN_EDGE_LENGTH_MM:
        return jsonify({"error": "La barre choisie ne donne pas une droite de coupe dans le panneau"}), 400
    cut_dir = cut_dir / cut_len
    cut_side_normal = np.cross(normal, cut_dir)
    cut_side_normal = cut_side_normal / max(float(np.linalg.norm(cut_side_normal)), 1e-12)
    left_holes = []
    right_holes = []
    hole_id_mapping: dict[str, str] = {}
    for old_ring_index, void_ring in enumerate(report.rings[1:], start=1):
        if len(void_ring) < 3:
            continue
        projected_void = [
            core._project_to_plane(np.asarray(point, dtype=float), normal, plane_offset)
            for point in void_ring
        ]
        sides = [
            float(np.dot(np.asarray(point, dtype=float) - p1_mm, cut_side_normal))
            for point in projected_void
        ]
        if max(sides) > core.MERGE_TOLERANCE_MM and min(sides) < -core.MERGE_TOLERANCE_MM:
            return jsonify({
                "error": "La droite de coupe traverse une ouverture. Choisis une barre qui ne coupe pas une ouverture."
            }), 400
        centroid_2d = to_2d([core.polygon_centroid(projected_void)])[0]
        void_out = [[float(c) for c in point] for point in projected_void]
        if core._point_in_polygon_2d(centroid_2d, left_2d, include_boundary=True):
            left_holes.append(void_out)
            hole_id_mapping[f"{report.guid}:{old_ring_index}"] = (
                f"{report.guid}_A:{len(left_holes)}"
            )
        elif core._point_in_polygon_2d(centroid_2d, right_2d, include_boundary=True):
            right_holes.append(void_out)
            hole_id_mapping[f"{report.guid}:{old_ring_index}"] = (
                f"{report.guid}_B:{len(right_holes)}"
            )
        else:
            return jsonify({"error": "Impossible de rattacher une ouverture apres coupe"}), 400
    new_a = core.ElementReport(
        guid=f"{report.guid}_A",
        ifc_type=report.ifc_type,
        name=f"{report.name} (A)",
        category=report.category,
        profile_section=report.profile_section,
        profile_saf=report.profile_saf,
        profile_source=report.profile_source,
        layer=report.layer,
        rings=[left_ring, *left_holes],
        skipped=False,
    )
    new_b = core.ElementReport(
        guid=f"{report.guid}_B",
        ifc_type=report.ifc_type,
        name=f"{report.name} (B)",
        category=report.category,
        profile_section=report.profile_section,
        profile_saf=report.profile_saf,
        profile_source=report.profile_source,
        layer=report.layer,
        rings=[right_ring, *right_holes],
        skipped=False,
    )
    new_elements = []
    for el in session.pm.elements:
        if el.guid == report.guid:
            new_elements.append(new_a)
            new_elements.append(new_b)
        else:
            new_elements.append(el)
    session.pm.elements = new_elements
    old_prefix = f"{report.guid}:"
    session.disabled_panel_ids = {
        current_id for current_id in session.disabled_panel_ids
        if not current_id.startswith(old_prefix)
    }
    old_panel_id = f"{report.guid}:0"
    new_panel_ids = [f"{new_a.guid}:0", f"{new_b.guid}:0"]
    new_configs = []
    for config in session.panel_framing.get("panel_configs", []):
        current_id = str(config.get("panel_id") or "")
        if current_id == old_panel_id:
            for new_panel_id in new_panel_ids:
                new_configs.append({**config, "panel_id": new_panel_id})
        elif not current_id.startswith(old_prefix):
            new_configs.append(config)
    session.panel_framing["panel_configs"] = new_configs
    session.panel_framing["panel_ids"] = [
        config["panel_id"] for config in new_configs if config.get("panel_id")
    ]
    session.panel_framing["enabled"] = bool(new_configs) and bool(
        session.panel_framing.get("enabled")
    )
    load_configs = []
    for config in session.load_distribution_panels.get("panel_configs", []):
        current_id = str(config.get("panel_id") or "")
        mapped_id = hole_id_mapping.get(current_id)
        if current_id == old_panel_id:
            for new_panel_id in new_panel_ids:
                load_configs.append({**config, "panel_id": new_panel_id})
        elif mapped_id:
            load_configs.append({**config, "panel_id": mapped_id})
        elif not current_id.startswith(old_prefix):
            load_configs.append(config)
    deduped_load_configs = []
    seen_load_config_ids = set()
    for config in load_configs:
        config_panel_id = str(config.get("panel_id") or "")
        if not config_panel_id or config_panel_id in seen_load_config_ids:
            continue
        deduped_load_configs.append(config)
        seen_load_config_ids.add(config_panel_id)
    session.load_distribution_panels["panel_configs"] = deduped_load_configs
    wind_excluded_ids = []
    for current_id in session.load_distribution_panels.get("wind_excluded_panel_ids", []):
        current_id = str(current_id)
        mapped_id = hole_id_mapping.get(current_id)
        if current_id == old_panel_id:
            wind_excluded_ids.extend(new_panel_ids)
        elif mapped_id:
            wind_excluded_ids.append(mapped_id)
        elif not current_id.startswith(old_prefix):
            wind_excluded_ids.append(current_id)
    session.load_distribution_panels["wind_excluded_panel_ids"] = list(dict.fromkeys(wind_excluded_ids))
    opening_ids = []
    for opening_id in session.opening_header_doubling.get("opening_ids", []):
        opening_id = str(opening_id)
        mapped_id = hole_id_mapping.get(opening_id)
        if mapped_id:
            opening_ids.append(mapped_id)
        elif not opening_id.startswith(old_prefix):
            opening_ids.append(opening_id)
    session.opening_header_doubling["opening_ids"] = opening_ids
    session.opening_header_doubling["enabled"] = bool(opening_ids) and bool(
        session.opening_header_doubling.get("enabled")
    )
    _remap_graph_panel_refs_after_split(
        session.pm.graph,
        report,
        new_a,
        new_b,
        hole_id_mapping,
    )
    beams = beam_segments(session.pm)
    supports = point_supports(session.pm)
    panels = panel_boundaries(session.pm, session.disabled_panel_ids)
    return jsonify({
        "ok": True,
        "beams": beams,
        "supports": supports,
        "panels": panels,
        "sections": _sections_dump(session.pm),
        "profiles": _profiles_dump(),
        "panel_framing": session.panel_framing,
        "opening_header_doubling": _opening_header_doubling_payload(session),
        "beam_doubling": _beam_doubling_payload(session),
        "load_distribution_panels": _load_distribution_panel_payload(session),
        "mur_ext_foot_releases": _mur_ext_foot_release_payload(session),
        "new_panel_ids": new_panel_ids,
    })


@app.post("/api/panel-framing")
def api_panel_framing():
    session = STATE.get("current")
    if session is None:
        return jsonify({"error": "Aucun fichier charge"}), 400
    payload = request.get_json(silent=True) or {}
    settings = _normalize_panel_framing_settings(payload)
    if settings["enabled"]:
        if not settings["panel_ids"]:
            return jsonify({"error": "Selectionne au moins un panneau"}), 400
        valid_panel_ids = []
        for panel_id in settings["panel_ids"]:
            ref = _panel_ref(session.pm, panel_id)
            if ref is None:
                return jsonify({"error": f"Panneau inconnu: {panel_id}"}), 404
            _, ring_index = ref
            if ring_index != 0:
                return jsonify({
                    "error": "Le generateur s'applique au panneau principal, pas a une ouverture"
                }), 400
            if panel_id in session.disabled_panel_ids:
                return jsonify({"error": f"Panneau desactive: {panel_id}"}), 400
            valid_panel_ids.append(panel_id)
        settings["panel_ids"] = valid_panel_ids
    session.panel_framing = settings
    _rebuild_session_graph(session)
    beams = beam_segments(session.pm)
    supports = point_supports(session.pm)
    panels = panel_boundaries(session.pm, session.disabled_panel_ids)
    return jsonify({
        "ok": True,
        "settings": session.panel_framing,
        "stats": session.pm.stats(),
        "beams": beams,
        "supports": supports,
        "panels": panels,
        "opening_header_doubling": _opening_header_doubling_payload(session),
        "beam_doubling": _beam_doubling_payload(session),
        "load_distribution_panels": _load_distribution_panel_payload(session),
        "mur_ext_foot_releases": _mur_ext_foot_release_payload(session),
    })


@app.post("/api/opening-header-doubling")
def api_opening_header_doubling():
    session = STATE.get("current")
    if session is None:
        return jsonify({"error": "Aucun fichier charge"}), 400
    payload = request.get_json(silent=True) or {}
    if payload.get("all"):
        payload = {
            **payload,
            "enabled": True,
            "opening_ids": _available_opening_header_ids(
                session.pm,
                session.disabled_panel_ids,
            ),
        }
    settings = _normalize_opening_header_doubling_settings(payload)
    if settings["enabled"]:
        valid_opening_ids, error = _validate_opening_header_ids(
            session,
            settings["opening_ids"],
        )
        if error:
            return jsonify({"error": error}), 400
        settings["opening_ids"] = valid_opening_ids
        settings["enabled"] = bool(valid_opening_ids)
    session.opening_header_doubling = settings
    _rebuild_session_graph(session)
    beams = beam_segments(session.pm)
    supports = point_supports(session.pm)
    panels = panel_boundaries(session.pm, session.disabled_panel_ids)
    return jsonify({
        "ok": True,
        "settings": _opening_header_doubling_payload(session),
        "stats": session.pm.stats(),
        "beams": beams,
        "supports": supports,
        "panels": panels,
        "opening_header_doubling": _opening_header_doubling_payload(session),
        "beam_doubling": _beam_doubling_payload(session),
        "load_distribution_panels": _load_distribution_panel_payload(session),
        "mur_ext_foot_releases": _mur_ext_foot_release_payload(session),
    })


@app.post("/api/beam-doubling")
def api_beam_doubling():
    session = STATE.get("current")
    if session is None:
        return jsonify({"error": "Aucun fichier charge"}), 400
    payload = request.get_json(silent=True) or {}
    settings = _normalize_beam_doubling_settings(payload)
    if settings["enabled"]:
        members_by_name = {mb.name: mb for mb in session.pm.graph.members()}
        for beam_name in settings["beam_names"]:
            if beam_name not in members_by_name:
                return jsonify({"error": f"Barre inconnue: {beam_name}"}), 404
    session.beam_doubling = settings
    if _is_analytical_file_session(session):
        _apply_beam_doubling_to_current_graph(session, settings)
    else:
        _rebuild_session_graph(session)
    beams = beam_segments(session.pm)
    supports = point_supports(session.pm)
    panels = panel_boundaries(session.pm, session.disabled_panel_ids)
    return jsonify({
        "ok": True,
        "settings": _beam_doubling_payload(session),
        "stats": session.pm.stats(),
        "beams": beams,
        "supports": supports,
        "panels": panels,
        "sections": _sections_dump(session.pm),
        "profiles": _profiles_dump(),
        "opening_header_doubling": _opening_header_doubling_payload(session),
        "beam_doubling": _beam_doubling_payload(session),
        "load_distribution_panels": _load_distribution_panel_payload(session),
        "mur_ext_foot_releases": _mur_ext_foot_release_payload(session),
    })


@app.post("/api/beam-merge")
def api_beam_merge():
    session = STATE.get("current")
    if session is None:
        return jsonify({"error": "Aucun fichier charge"}), 400
    payload = request.get_json(silent=True) or {}
    beam_names = [
        str(name).strip()
        for name in payload.get("beam_names", [])
        if str(name).strip()
    ]
    try:
        result = _merge_graph_members(session.pm.graph, beam_names)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    original_sections = []
    for beam_name in result["members"]:
        original = session.beam_doubling_original_sections.pop(beam_name, None)
        if original:
            original_sections.append(original)
    if original_sections:
        session.beam_doubling_original_sections[result["name"]] = original_sections[0]

    active_names = set(session.beam_doubling.get("beam_names", []))
    touched = set(result["members"])
    if active_names.intersection(touched):
        active_names.difference_update(touched)
        merged_member = next(
            (mb for mb in session.pm.graph.members() if mb.name == result["name"]),
            None,
        )
        merged_spec = (
            session.pm.sections.get(merged_member.section)
            if merged_member is not None else None
        )
        if merged_spec is not None and merged_spec.normalized_family() == "CD":
            active_names.add(result["name"])
        session.beam_doubling["beam_names"] = [
            name for name in session.beam_doubling.get("beam_names", [])
            if name in active_names
        ] + [
            name for name in active_names
            if name not in session.beam_doubling.get("beam_names", [])
        ]
        session.beam_doubling["enabled"] = bool(active_names)

    available_names = {mb.name for mb in session.pm.graph.members()}
    session.beam_double_count = len([
        name for name in session.beam_doubling.get("beam_names", [])
        if name in available_names
    ])
    _prune_generated_double_sections(session.pm)

    beams = beam_segments(session.pm)
    supports = point_supports(session.pm)
    panels = panel_boundaries(session.pm, session.disabled_panel_ids)
    merged_beam = next((beam for beam in beams if beam["name"] == result["name"]), None)
    return jsonify({
        "ok": True,
        "merge": result,
        "merged_beam": merged_beam,
        "stats": session.pm.stats(),
        "beams": beams,
        "supports": supports,
        "panels": panels,
        "sections": _sections_dump(session.pm),
        "profiles": _profiles_dump(),
        "opening_header_doubling": _opening_header_doubling_payload(session),
        "beam_doubling": _beam_doubling_payload(session),
        "load_distribution_panels": _load_distribution_panel_payload(session),
        "mur_ext_foot_releases": _mur_ext_foot_release_payload(session),
    })


@app.post("/api/mur-ext-foot-releases")
def api_mur_ext_foot_releases():
    session = STATE.get("current")
    if session is None:
        return jsonify({"error": "Aucun fichier charge"}), 400
    payload = request.get_json(silent=True) or {}
    session.mur_ext_foot_releases = bool(payload.get("enabled"))
    _rebuild_session_graph(session)
    beams = beam_segments(session.pm)
    supports = point_supports(session.pm)
    panels = panel_boundaries(session.pm, session.disabled_panel_ids)
    return jsonify({
        "ok": True,
        "settings": _mur_ext_foot_release_payload(session),
        "stats": session.pm.stats(),
        "beams": beams,
        "supports": supports,
        "panels": panels,
        "opening_header_doubling": _opening_header_doubling_payload(session),
        "beam_doubling": _beam_doubling_payload(session),
        "load_distribution_panels": _load_distribution_panel_payload(session),
        "mur_ext_foot_releases": _mur_ext_foot_release_payload(session),
    })


@app.post("/api/load-distribution-panels")
def api_load_distribution_panels():
    session = STATE.get("current")
    if session is None:
        return jsonify({"error": "Aucun fichier charge"}), 400
    payload = request.get_json(silent=True) or {}
    settings = _normalize_load_distribution_panel_settings(payload)
    session.load_distribution_panels = settings
    generated = _load_distribution_panels_for_session(session) if settings["enabled"] else []
    session.load_distribution_panel_count = len(generated)
    return jsonify({
        "ok": True,
        "settings": _load_distribution_panel_payload(session),
    })


@app.post("/api/validate-interface")
def api_validate_interface():
    session = STATE.get("current")
    if session is None:
        return jsonify({"error": "Aucun IFC chargÃ©"}), 400
    payload = request.get_json(silent=True) or {}
    panel_a_id = str(payload.get("panel_a_id") or "").strip()
    panel_b_id = str(payload.get("panel_b_id") or "").strip()
    ref_a = _panel_ref(session.pm, panel_a_id)
    ref_b = _panel_ref(session.pm, panel_b_id)
    if ref_a is None or ref_b is None:
        return jsonify({"error": "Panneau inconnu"}), 404
    if panel_a_id in session.disabled_panel_ids or panel_b_id in session.disabled_panel_ids:
        return jsonify({"error": "Panneau dÃ©sactivÃ©"}), 400
    report_a, ring_a_index = ref_a
    report_b, ring_b_index = ref_b
    try:
        interface = _interface_segments_between_rings(
            report_a.rings[ring_a_index],
            report_b.rings[ring_b_index],
        )
    except Exception as exc:
        return jsonify({"error": f"Interface invalide: {exc}"}), 400
    return jsonify({
        "ok": True,
        "interface": interface,
    })


@app.post("/api/adjust-interface")
def api_adjust_interface():
    session = STATE.get("current")
    if session is None:
        return jsonify({"error": "Aucun IFC chargé"}), 400
    payload = request.get_json(silent=True) or {}
    moving_panel_id = str(payload.get("moving_panel_id") or "").strip()
    target_panel_id = str(payload.get("target_panel_id") or "").strip()
    moving_ref = _panel_ref(session.pm, moving_panel_id)
    target_ref = _panel_ref(session.pm, target_panel_id)
    if moving_ref is None or target_ref is None:
        return jsonify({"error": "Panneau inconnu"}), 404
    if moving_panel_id in session.disabled_panel_ids or target_panel_id in session.disabled_panel_ids:
        return jsonify({"error": "Panneau désactivé"}), 400
    moving_report, moving_ring_index = moving_ref
    target_report, target_ring_index = target_ref
    previous_ring = [list(p) for p in moving_report.rings[moving_ring_index]]
    adjustment_id = ""
    try:
        result = _adjust_ring_to_panel_plane(
            moving_report.rings[moving_ring_index],
            target_report.rings[target_ring_index],
        )
        interface = _interface_segments_between_rings(
            moving_report.rings[moving_ring_index],
            target_report.rings[target_ring_index],
        )
        if result.get("changed"):
            adjustment_id = str(uuid.uuid4())
            session.adjustment_snapshots[adjustment_id] = {
                "panel_id": moving_panel_id,
                "ring": previous_ring,
            }
        _rebuild_session_graph(session)
    except Exception as exc:
        moving_report.rings[moving_ring_index] = previous_ring
        return jsonify({"error": f"Réajustement impossible: {exc}"}), 400

    beams = beam_segments(session.pm)
    supports = point_supports(session.pm)
    panels = panel_boundaries(session.pm, session.disabled_panel_ids)
    return jsonify({
        "ok": True,
        "adjustment": result,
        "adjustment_id": adjustment_id,
        "interface": interface,
        "stats": session.pm.stats(),
        "beams": beams,
        "supports": supports,
        "panels": panels,
        "opening_header_doubling": _opening_header_doubling_payload(session),
        "beam_doubling": _beam_doubling_payload(session),
        "load_distribution_panels": _load_distribution_panel_payload(session),
        "mur_ext_foot_releases": _mur_ext_foot_release_payload(session),
    })


@app.post("/api/adjustments/undo")
def api_undo_adjustment():
    session = STATE.get("current")
    if session is None:
        return jsonify({"error": "Aucun IFC chargé"}), 400
    payload = request.get_json(silent=True) or {}
    adjustment_id = str(payload.get("adjustment_id") or "").strip()
    snapshot = session.adjustment_snapshots.pop(adjustment_id, None)
    if snapshot is None:
        return jsonify({"error": "Réajustement inconnu"}), 404
    ref = _panel_ref(session.pm, snapshot["panel_id"])
    if ref is None:
        return jsonify({"error": "Panneau introuvable"}), 404
    report, ring_index = ref
    report.rings[ring_index] = [list(p) for p in snapshot["ring"]]
    _rebuild_session_graph(session)
    return jsonify({
        "ok": True,
        "stats": session.pm.stats(),
        "beams": beam_segments(session.pm),
        "supports": point_supports(session.pm),
        "panels": panel_boundaries(session.pm, session.disabled_panel_ids),
        "opening_header_doubling": _opening_header_doubling_payload(session),
        "beam_doubling": _beam_doubling_payload(session),
        "load_distribution_panels": _load_distribution_panel_payload(session),
        "mur_ext_foot_releases": _mur_ext_foot_release_payload(session),
    })


def _export_dir() -> Path:
    """Where to write exported files. When packaged with PyInstaller the cwd is
    not always next to the .exe, so prefer the .exe folder if available."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path.cwd()


def _safe_filename_part(value: str) -> str:
    cleaned = []
    for ch in value:
        cleaned.append(ch if ch.isalnum() or ch in ("-", "_") else "_")
    text = "".join(cleaned).strip("_")
    return text or "selection"


def _default_xml_def_template() -> Path | None:
    for candidate in SCIA_XML_DEF_TEMPLATES:
        if candidate.exists():
            return candidate
    return None


def _is_scia_xml_session(session: Session | None = None) -> bool:
    session = session if session is not None else STATE.get("current")
    return session is not None and session.ifc_path.suffix.lower() == ".xml"


def _write_scia_xml_export(
    path: Path,
    graph: core.Graph,
    project_name: str,
    sections: dict[str, core.ProfileSpec],
    session: Session | None = None,
    name_prefix: str = "",
    object_id_start: int = 1,
) -> Path:
    def_template_path = session.xml_def_source if session is not None else None
    if def_template_path is None:
        def_template_path = _default_xml_def_template()
    core.write_scia_xml(
        path,
        graph,
        project_name,
        sections,
        def_template_path=def_template_path,
        name_prefix=name_prefix,
        object_id_start=object_id_start,
    )
    return path.with_name(f"{path.name}.def")


def _graph_for_selected_panels(
    pm: core.ProcessedModel,
    panel_ids: set[str],
) -> tuple[core.Graph, dict[str, core.ProfileSpec], int]:
    node_coords = {
        name: np.array([x, y, z], dtype=float)
        for name, x, y, z in pm.graph.nodes()
    }
    selected_members = [
        mb for mb in pm.graph.members()
        if panel_ids.intersection(mb.panel_ids)
    ]
    graph = core.Graph()
    selected_source_nodes: set[str] = set()
    for mb in selected_members:
        p1 = node_coords.get(mb.n1)
        p2 = node_coords.get(mb.n2)
        if p1 is None or p2 is None:
            continue
        selected_source_nodes.update((mb.n1, mb.n2))
        panel_id = mb.panel_ids[0] if mb.panel_ids else ""
        panel_label = mb.panel_labels[0] if mb.panel_labels else ""
        graph.add_member(
            p1, p2,
            section=mb.section,
            layer=mb.layer,
            lcs_y=mb.lcs_y,
            plane_normal=mb.plane_normal,
            panel_id=panel_id,
            panel_label=panel_label,
            release_ends=mb.release_ends,
            allow_duplicate=True,
            visual_offset=getattr(mb, "visual_offset", (0.0, 0.0, 0.0)),
        )
    for support in pm.graph.supports():
        if support.node not in selected_source_nodes:
            continue
        point = node_coords.get(support.node)
        if point is None:
            continue
        new_node = graph.add_node(point)
        graph.add_point_support(new_node, layer=support.layer)
    used_sections = {mb.section for mb in graph.members()}
    sections = {
        name: spec for name, spec in pm.sections.items()
        if name in used_sections
    }
    return graph, sections or pm.sections, len(selected_members)


@app.post("/api/export")
def api_export():
    """Export the loaded model AS-IS to a SAF .xlsx file. SAF natively
    stores per-member layer in its 'Layer' column, so MUR_EXT, PLANCHER,
    TOITURE, etc. round-trip correctly through SCIA Update from SAF."""
    session = STATE.get("current")
    if session is None:
        return jsonify({"error": "Aucun fichier charge"}), 400
    out_dir = _export_dir()
    out_path = out_dir / f"{session.pm.project_name}.saf.xlsx"
    core.write_saf(
        out_path,
        session.pm.graph,
        session.pm.project_name,
        session.pm.sections,
        ignored_groups=_ignored_groups_for_export(session),
        load_distribution_panels=_load_distribution_panels_for_export(session),
    )
    return jsonify({
        "ok": True,
        "path": str(out_path),
        "name": out_path.name,
        "format": "saf",
        "nodes": len(session.pm.graph.nodes()),
        "members": len(session.pm.graph.members()),
    })


@app.post("/api/export-update")
def api_export_update():
    session = STATE.get("current")
    if session is None:
        return jsonify({"error": "Aucun fichier charge"}), 400
    out_dir = _export_dir()
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = out_dir / f"{session.pm.project_name}_scia_update_full_{stamp}.saf.xlsx"
    core.write_saf(
        out_path,
        session.pm.graph,
        session.pm.project_name,
        session.pm.sections,
        ignored_groups=_ignored_groups_for_export(session),
        load_distribution_panels=_load_distribution_panels_for_export(session),
    )
    return jsonify({
        "ok": True,
        "path": str(out_path),
        "name": out_path.name,
        "members": len(session.pm.graph.members()),
        "format": "saf",
    })


@app.post("/api/export-selection")
def api_export_selection():
    session = STATE.get("current")
    if session is None:
        return jsonify({"error": "Aucun IFC chargé"}), 400
    payload = request.get_json(silent=True) or {}
    panel_ids = {
        str(panel_id).strip()
        for panel_id in payload.get("panel_ids", [])
        if str(panel_id).strip()
    }
    if not panel_ids:
        return jsonify({"error": "Selectionne au moins un panneau"}), 400
    unknown = [panel_id for panel_id in sorted(panel_ids) if _panel_ref(session.pm, panel_id) is None]
    if unknown:
        return jsonify({"error": f"Panneau inconnu: {unknown[0]}"}), 404
    disabled = sorted(panel_ids.intersection(session.disabled_panel_ids))
    if disabled:
        return jsonify({"error": f"Panneau desactive: {disabled[0]}"}), 400

    graph, sections, source_member_count = _graph_for_selected_panels(session.pm, panel_ids)
    member_count = len(graph.members())
    if member_count == 0:
        return jsonify({"error": "Aucune barre trouvee pour cette selection"}), 400

    out_dir = _export_dir()
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    label = _safe_filename_part("_".join(sorted(panel_ids))[:60])
    out_path = out_dir / f"{session.pm.project_name}_zone_{label}_{stamp}.saf.xlsx"
    core.write_saf(
        out_path,
        graph,
        f"{session.pm.project_name}_zone",
        sections,
        ignored_groups=_ignored_groups_for_export(session),
        load_distribution_panels=_load_distribution_panels_for_export(session, panel_ids),
    )
    return jsonify({
        "ok": True,
        "path": str(out_path),
        "name": out_path.name,
        "format": "saf",
        "panels": sorted(panel_ids),
        "members": member_count,
        "source_members": source_member_count,
        "format": "xml",
    })


def _truss_params_from_payload(payload: dict) -> truss_module.TrussParams:
    payload = _snap_truss_payload_to_loaded_panel(payload)

    def _float_field(*keys: str, default: float = 0.0) -> float:
        for key in keys:
            value = payload.get(key)
            if value not in (None, ""):
                return float(value)
        return default

    length_m = float(payload.get("length_m", 0.0))
    height_m = float(payload.get("height_m", 0.0))
    try:
        n_bays = int(float(payload.get("n_bays", 0) or 0))
    except (TypeError, ValueError):
        n_bays = 0
    truss_type = str(payload.get("type", "warren")).lower()
    orientation = str(payload.get("orientation", "horizontal")).lower()
    incline_deg = float(payload.get("incline_deg", 0.0))
    rot_x_deg = _float_field("rot_x_deg", default=0.0)
    rot_y_deg = _float_field("rot_y_deg", default=0.0)
    rot_z_deg = _float_field("rot_z_deg", "yaw_deg", default=0.0)
    origin_m = payload.get("origin_m") or [0.0, 0.0, 0.0]
    if not isinstance(origin_m, (list, tuple)) or len(origin_m) != 3:
        origin_m = [0.0, 0.0, 0.0]
    profile_key = str(payload.get("profile_key") or "").strip()

    def _parse_truss_profile(key: str) -> core.ProfileSpec:
        # 1) Try the official catalogue (returns canonical bp/section data).
        spec = PROFILE_CATALOG.spec_for_key(key, source="truss")
        if spec is not None:
            return spec
        # 2) Fallback: synthesise a ProfileSpec from the key dimensions
        #    (e.g. 'C:140x51x16x2' which is missing from the catalogue).
        family = "CD" if key.upper().startswith(("CD:", "DC:", "CD-", "DC-")) else "C"
        body = key.split(":", 1)[1] if ":" in key else key
        spec_parsed = core._parse_profile_string(
            body,
            core.WALL_DEFAULT_B_MM,
            core.WALL_DEFAULT_LIP_MM,
            core.WALL_DEFAULT_T_MM,
        )
        if spec_parsed is not None:
            return core.ProfileSpec(
                H=spec_parsed.H, B=spec_parsed.B, lip=spec_parsed.lip,
                t=spec_parsed.t, source=f"truss (synthesised {key})",
                family=family, designation="",
            )
        # 3) Last resort: default C89x51x16x1.2.
        return core.ProfileSpec(H=89, B=51, lip=16, t=1.2,
                                source="truss_default")

    if profile_key:
        spec = _parse_truss_profile(profile_key)
    else:
        spec = core.ProfileSpec(H=89, B=51, lip=16, t=1.2, source="truss_default")

    export_chords = bool(payload.get("export_chords", False))
    eccentricity_m = float(payload.get("eccentricity_m", 0.0) or 0.0)

    def _opt_vec3(key: str):
        v = payload.get(key)
        if isinstance(v, (list, tuple)) and len(v) == 3:
            try:
                return (float(v[0]), float(v[1]), float(v[2]))
            except (TypeError, ValueError):
                return None
        return None

    along_dir = _opt_vec3("along_dir")
    up_dir = _opt_vec3("up_dir")
    if str(payload.get("source_panel_id") or "").strip() or n_bays < 1:
        n_bays, _angle = truss_module.automatic_n_bays_for_diagonal_angle(
            length_m * 1000.0,
            height_m * 1000.0,
        )

    return truss_module.TrussParams(
        length_mm=length_m * 1000.0,
        height_mm=height_m * 1000.0,
        n_bays=n_bays,
        truss_type=truss_type,
        orientation=orientation,
        incline_deg=incline_deg,
        rot_x_deg=rot_x_deg,
        rot_y_deg=rot_y_deg,
        rot_z_deg=rot_z_deg,
        yaw_deg=rot_z_deg,
        origin_mm=(float(origin_m[0]) * 1000.0,
                   float(origin_m[1]) * 1000.0,
                   float(origin_m[2]) * 1000.0),
        profile=spec,
        export_chords=export_chords,
        eccentricity_mm=eccentricity_m * 1000.0,
        along_dir=along_dir,
        up_dir=up_dir,
    )


def _truss_params_list_from_payload(payload: dict) -> list[truss_module.TrussParams]:
    raw_list = payload.get("trusses")
    if not isinstance(raw_list, list) or not raw_list:
        raise ValueError("Aucun treillis dans la liste")
    return [_truss_params_from_payload(item) for item in raw_list]


def _require_ferme_contour_panel(panel_id: str):
    session = STATE.get("current")
    if session is None or session.pm is None:
        raise ValueError("Charge un modele SCIA avant de generer les diagonales")
    panel_id = str(panel_id or "").strip()
    if not panel_id:
        raise ValueError("Selectionne un contour FERME avant d ajouter un treillis")
    if panel_id in session.disabled_panel_ids:
        raise ValueError(f"Contour FERME desactive: {panel_id}")
    ref = _panel_ref(session.pm, panel_id)
    if ref is None:
        raise ValueError(f"Contour source inconnu: {panel_id}")
    report, ring_index = ref
    if (report.layer or "").strip().upper() != "FERME":
        raise ValueError("Les treillis ne peuvent etre ajoutes que sur le calque FERME")
    if ring_index != 0:
        raise ValueError("Selectionne le contour principal FERME, pas une ouverture")
    ring = report.rings[ring_index] if ring_index < len(report.rings) else []
    if len(ring) < 4:
        raise ValueError("Le contour FERME doit etre un contour ferme utilisable")
    return report, ring_index


def _generate_ferme_contour_diagonals(
    raw_trusses: list,
) -> tuple[core.Graph, dict[str, core.ProfileSpec], list[dict]]:
    if not raw_trusses:
        raise ValueError("Aucun treillis dans la liste")

    payloads = []
    for item in raw_trusses:
        if not isinstance(item, dict):
            raise ValueError("Treillis invalide")
        panel_id = str(item.get("source_panel_id") or "").strip()
        if not panel_id:
            raise ValueError("Selectionne un contour FERME avant d ajouter un treillis")
        _require_ferme_contour_panel(panel_id)
        payloads.append({**item, "export_chords": False})
    params_list = [_truss_params_from_payload(item) for item in payloads]
    graph, sections, reports = truss_module.generate_truss_list(params_list)
    for report, payload in zip(reports, payloads):
        report["type"] = "warren_diagonals"
        report["source_panel_id"] = payload.get("source_panel_id")
    return graph, sections, reports


def _order_bar_loop(edges: list) -> list:
    """Order undirected (n1, n2) edges into a single closed cycle of node names,
    or raise ValueError if they don't form one simple loop."""
    from collections import defaultdict
    adj = defaultdict(list)
    for a, b in edges:
        if a == b:
            continue
        adj[a].append(b)
        adj[b].append(a)
    if not adj:
        raise ValueError("Sélection vide.")
    for node, nbrs in adj.items():
        if len(nbrs) != 2:
            raise ValueError("Les barres sélectionnées ne forment pas un contour fermé.")
    start = next(iter(adj))
    loop = [start]
    prev, cur = None, start
    while True:
        nbrs = adj[cur]
        nxt = nbrs[0] if nbrs[0] != prev else nbrs[1]
        if nxt == start:
            break
        if nxt in loop or len(loop) > len(edges):
            raise ValueError("Contour non simple (croisements ?).")
        loop.append(nxt)
        prev, cur = cur, nxt
    if len(loop) != len(edges):
        raise ValueError("Les barres ne forment pas une boucle fermée unique.")
    return loop


def _truss_in_bar_loop(pm: core.ProcessedModel, names: list, n_pairs: int) -> int:
    """Fill the closed loop formed by the selected bars with a Warren web of
    diagonals (n_pairs bays). Adds the diagonals to pm.graph; returns the count."""
    graph = pm.graph
    nodes_by_name = {name: np.array([x, y, z], dtype=float)
                     for name, x, y, z in graph.nodes()}
    members_by_name = {m.name: m for m in graph.members()}
    selected = [members_by_name[n] for n in names if n in members_by_name]
    if len(selected) < 3:
        raise ValueError("Sélectionne au moins 3 barres formant un contour fermé.")
    loop = _order_bar_loop([(m.n1, m.n2) for m in selected])
    if len(loop) != 4:
        raise ValueError(f"Contour à 4 côtés requis (sélection : {len(loop)} coins).")
    P = [nodes_by_name[n] for n in loop]
    seg = lambda i, j: float(np.linalg.norm(P[i] - P[j]))
    # chords = the longer pair of opposite sides; the web spans along them
    if seg(0, 1) + seg(2, 3) >= seg(1, 2) + seg(3, 0):
        A0, A1, B1, B0 = P[0], P[1], P[2], P[3]
    else:
        A0, A1, B1, B0 = P[1], P[2], P[3], P[0]
    n = max(1, int(n_pairs))
    section = selected[0].section
    layer = selected[0].layer or core.LAYER_FALLBACK
    normal = core._clean_plane_normal(core.polygon_normal(P))
    lerp = lambda a, b, t: a + (b - a) * t
    added = 0
    for i in range(n):
        bl, br = lerp(A0, A1, i / n), lerp(A0, A1, (i + 1) / n)
        tl, tr = lerp(B0, B1, i / n), lerp(B0, B1, (i + 1) / n)
        p1, p2 = (bl, tr) if i % 2 == 0 else (tl, br)   # Warren zig-zag
        d = p2 - p1
        dn = float(np.linalg.norm(d))
        if dn < core.MIN_EDGE_LENGTH_MM:
            continue
        d /= dn
        lcs_y = np.cross(normal, d)
        ly = float(np.linalg.norm(lcs_y))
        lcs_y = lcs_y / ly if ly > 1e-9 else normal
        if graph.add_member(tuple(p1.tolist()), tuple(p2.tolist()), section, layer,
                            tuple(lcs_y.tolist()), tuple(normal.tolist()),
                            panel_label="treillis", allow_duplicate=True):
            added += 1
    return added


@app.post("/api/truss/from-bars")
def api_truss_from_bars():
    """Create a Warren truss inside the closed loop formed by the selected bars."""
    session = STATE.get("current")
    if session is None or session.pm is None:
        return jsonify({"ok": False, "error": "Aucun modèle chargé."}), 400
    payload = request.get_json(silent=True) or {}
    names = [str(n).strip() for n in (payload.get("beam_names") or []) if str(n).strip()]
    try:
        n_pairs = max(1, int(float(payload.get("n_pairs") or 4)))
    except (TypeError, ValueError):
        n_pairs = 4
    try:
        added = _truss_in_bar_loop(session.pm, names, n_pairs)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:
        traceback.print_exc()
        return jsonify({"ok": False, "error": str(exc)}), 500
    return jsonify({"ok": True, "added": added})


def _graph_overlay_payload(graph: core.Graph) -> dict:
    nodes_idx: dict[str, int] = {}
    coords: list[list[float]] = []
    for name, x, y, z in graph.nodes():
        nodes_idx[name] = len(coords)
        coords.append([float(x), float(y), float(z)])
    members = []
    for mb in graph.members():
        members.append({
            "name": mb.name,
            "n1": nodes_idx.get(mb.n1, -1),
            "n2": nodes_idx.get(mb.n2, -1),
            "section": mb.section,
            "layer": mb.layer,
        })
    return {"nodes": coords, "members": members}


def _unit_vector(vec: np.ndarray) -> np.ndarray | None:
    norm = float(np.linalg.norm(vec))
    if norm < 1e-12:
        return None
    return vec / norm


def _panel_chord_frame_for_truss(panel_id: str) -> dict | None:
    session = STATE.get("current")
    if session is None or session.pm is None:
        return None
    pm = session.pm
    ref_data = _panel_ref(pm, panel_id)
    if ref_data is None:
        return None
    report, ring_index = ref_data
    if (report.layer or "").strip().upper() != "FERME":
        return None
    ring = [np.asarray(p, dtype=float) for p in report.rings[ring_index]]
    if len(ring) < 3:
        return None

    members = [
        mb for mb in pm.graph.members()
        if panel_id in getattr(mb, "panel_ids", ())
    ]
    if len(members) < 2:
        return None
    node_coords = {
        name: np.asarray([x, y, z], dtype=float)
        for name, x, y, z in pm.graph.nodes()
    }
    points: list[np.ndarray] = []
    for mb in members:
        p1 = node_coords.get(mb.n1)
        p2 = node_coords.get(mb.n2)
        if p1 is not None and p2 is not None:
            points.extend([p1, p2])
    if len(points) < 4:
        return None

    normal = _unit_vector(core._clean_plane_normal(core.polygon_normal(ring)))
    if normal is None:
        return None

    world_z = np.asarray([0.0, 0.0, 1.0], dtype=float)
    up = world_z - float(np.dot(world_z, normal)) * normal
    along: np.ndarray | None = None
    if float(np.linalg.norm(up)) > 0.25:
        up = up / float(np.linalg.norm(up))
        if float(np.dot(up, world_z)) < 0.0:
            up = -up
        along = _unit_vector(np.cross(up, normal))
    else:
        best_dir: np.ndarray | None = None
        best_len = 0.0
        for mb in members:
            p1 = node_coords.get(mb.n1)
            p2 = node_coords.get(mb.n2)
            if p1 is None or p2 is None:
                continue
            direction = p2 - p1
            direction = direction - float(np.dot(direction, normal)) * normal
            length = float(np.linalg.norm(direction))
            if length > best_len:
                best_len = length
                best_dir = direction / length if length > 1e-12 else None
        if best_dir is None:
            return None
        along = best_dir
        up = np.cross(normal, along)
        up = up / float(np.linalg.norm(up))
    if along is None:
        return None
    along = along / float(np.linalg.norm(along))
    up = up - float(np.dot(up, along)) * along
    up_norm = float(np.linalg.norm(up))
    if up_norm < 1e-12:
        return None
    up = up / up_norm

    ref = points[0]
    rails: list[dict] = []
    for mb in members:
        p1 = node_coords.get(mb.n1)
        p2 = node_coords.get(mb.n2)
        if p1 is None or p2 is None:
            continue
        axis = p2 - p1
        axis = axis - float(np.dot(axis, normal)) * normal
        length = float(np.linalg.norm(axis))
        if length < core.MIN_EDGE_LENGTH_MM:
            continue
        direction = axis / length
        if abs(float(np.dot(direction, along))) < 0.92:
            continue
        u1 = float(np.dot(p1 - ref, along))
        u2 = float(np.dot(p2 - ref, along))
        v1 = float(np.dot(p1 - ref, up))
        v2 = float(np.dot(p2 - ref, up))
        if abs(v2 - v1) > max(2.0, 0.01 * length):
            continue
        rails.append({
            "u_min": min(u1, u2),
            "u_max": max(u1, u2),
            "u1": u1,
            "u2": u2,
            "v": (v1 + v2) * 0.5,
            "weight": length,
            "p1": p1,
            "p2": p2,
        })

    if len(rails) >= 2:
        rails.sort(key=lambda item: item["v"])

        def extreme_group(start_index: int, step: int) -> dict:
            base_v = rails[start_index]["v"]
            selected = []
            i = start_index
            while 0 <= i < len(rails):
                if abs(rails[i]["v"] - base_v) > 80.0:
                    break
                selected.append(rails[i])
                i += step
            weight = sum(item["weight"] for item in selected) or 1.0
            return {
                "v": sum(item["v"] * item["weight"] for item in selected) / weight,
                "u_min": min(item["u_min"] for item in selected),
                "u_max": max(item["u_max"] for item in selected),
                "rail": max(selected, key=lambda item: item["weight"]),
            }

        def point_on_rail(rail: dict, u_value: float) -> np.ndarray:
            denom = rail["u2"] - rail["u1"]
            if abs(float(denom)) < 1e-12:
                return (rail["p1"] + rail["p2"]) * 0.5
            t = (u_value - rail["u1"]) / denom
            return rail["p1"] + t * (rail["p2"] - rail["p1"])

        bottom = extreme_group(0, 1)
        top = extreme_group(len(rails) - 1, -1)
        u_start = max(bottom["u_min"], top["u_min"])
        u_end = min(bottom["u_max"], top["u_max"])
        if u_end - u_start < core.MIN_EDGE_LENGTH_MM:
            u_start = min(bottom["u_min"], top["u_min"])
            u_end = max(bottom["u_max"], top["u_max"])
        bottom_start = point_on_rail(bottom["rail"], u_start)
        bottom_end = point_on_rail(bottom["rail"], u_end)
        top_start = point_on_rail(top["rail"], u_start)
        exact_along = _unit_vector(bottom_end - bottom_start)
        if exact_along is None:
            exact_along = along
        exact_up = top_start - bottom_start
        exact_up = exact_up - float(np.dot(exact_up, exact_along)) * exact_along
        height = float(np.linalg.norm(exact_up))
        length = float(np.linalg.norm(bottom_end - bottom_start))
        if length >= core.MIN_EDGE_LENGTH_MM and height >= core.MIN_EDGE_LENGTH_MM:
            exact_up = exact_up / height
            return {
                "origin_m": (bottom_start / 1000.0).tolist(),
                "along_dir": exact_along.tolist(),
                "up_dir": exact_up.tolist(),
                "length_m": length / 1000.0,
                "height_m": height / 1000.0,
                "source": "chord_axes",
            }

    u_values = [float(np.dot(point - ref, along)) for point in points]
    v_values = [float(np.dot(point - ref, up)) for point in points]
    u_min, u_max = min(u_values), max(u_values)
    v_min, v_max = min(v_values), max(v_values)
    if u_max - u_min < core.MIN_EDGE_LENGTH_MM or v_max - v_min < core.MIN_EDGE_LENGTH_MM:
        return None
    origin = ref + along * u_min + up * v_min
    return {
        "origin_m": (origin / 1000.0).tolist(),
        "along_dir": along.tolist(),
        "up_dir": up.tolist(),
        "length_m": (u_max - u_min) / 1000.0,
        "height_m": (v_max - v_min) / 1000.0,
        "source": "panel_bbox",
    }


def _snap_truss_payload_to_loaded_panel(payload: dict) -> dict:
    panel_id = str(payload.get("source_panel_id") or "").strip()
    if not panel_id:
        return payload
    _require_ferme_contour_panel(panel_id)
    frame = _panel_chord_frame_for_truss(panel_id)
    if frame is None:
        raise ValueError("Le contour FERME selectionne ne permet pas de placer un treillis propre")
    snapped = dict(payload)
    snapped["origin_m"] = frame["origin_m"]
    snapped["along_dir"] = frame["along_dir"]
    snapped["up_dir"] = frame["up_dir"]
    snapped["length_m"] = frame["length_m"]
    snapped["height_m"] = frame["height_m"]
    n_bays, angle = truss_module.automatic_n_bays_for_diagonal_angle(
        frame["length_m"] * 1000.0,
        frame["height_m"] * 1000.0,
    )
    snapped["n_bays"] = n_bays
    snapped["diagonal_angle_deg"] = angle
    snapped["frame_source"] = frame["source"]
    return snapped


@app.post("/api/truss/preview")
def api_truss_preview():
    payload = request.get_json(silent=True) or {}
    session = STATE.get("current")
    try:
        if session is not None:
            graph, sections, reports = _generate_ferme_contour_diagonals([payload])
            report = reports[0]
        else:
            params = _truss_params_from_payload(payload)
            graph, sections, report = truss_module.generate_truss(params)
    except (ValueError, NotImplementedError) as exc:
        return jsonify({"error": str(exc)}), 400
    sections, section_mapping = _simplify_graph_sections(
        graph,
        sections,
        session.pm.sections if session is not None else None,
    )
    _remap_report_sections(report, section_mapping)
    overlay = _graph_overlay_payload(graph)
    section_meta = {
        name: {"profile": spec.saf_profile(), "section": name}
        for name, spec in sections.items()
    }
    return jsonify({"ok": True, "report": report,
                    "overlay": overlay, "sections": section_meta})


@app.post("/api/truss/export")
def api_truss_export():
    payload = request.get_json(silent=True) or {}
    session = STATE.get("current")
    try:
        if session is not None:
            graph, sections, reports = _generate_ferme_contour_diagonals([payload])
            report = reports[0]
            project_name = f"{session.pm.project_name}_diagonals" if session is not None else "diagonals"
        else:
            params = _truss_params_from_payload(payload)
            graph, sections, report = truss_module.generate_truss(params)
            project_name = truss_module.project_name_for(params)
    except (ValueError, NotImplementedError) as exc:
        return jsonify({"error": str(exc)}), 400
    sections, section_mapping = _simplify_graph_sections(
        graph,
        sections,
        session.pm.sections if session is not None else None,
    )
    _remap_report_sections(report, section_mapping)
    out_dir = _export_dir()
    out_path = out_dir / f"{project_name}.saf.xlsx"
    core.write_saf(
        out_path,
        graph,
        project_name,
        sections,
        ignored_groups=SAF_UPDATE_IGNORED_GROUPS,
    )
    return jsonify({
        "ok": True,
        "path": str(out_path),
        "name": out_path.name,
        "report": report,
        "format": "saf",
    })


def _merge_ifc_graph_into(graph: core.Graph,
                          sections: dict[str, core.ProfileSpec]) -> int:
    """If an IFC project is currently loaded, copy all of its bars into the
    given (truss-only) graph so the export contains both. Returns the count
    of IFC members merged. After the merge, callers should run
    ``graph.split_at_intermediate_nodes()`` to connect truss diagonal
    endpoints to coincident points on IFC edges."""
    session = STATE.get("current")
    if session is None or session.pm is None:
        return 0
    ifc_graph = session.pm.graph
    ifc_nodes = {name: (x, y, z) for name, x, y, z in ifc_graph.nodes()}
    added = 0
    for mb in ifc_graph.members():
        if mb.n1 not in ifc_nodes or mb.n2 not in ifc_nodes:
            continue
        p1 = ifc_nodes[mb.n1]
        p2 = ifc_nodes[mb.n2]
        graph.add_member(
            p1, p2, mb.section, mb.layer,
            lcs_y=mb.lcs_y, plane_normal=mb.plane_normal,
            panel_id=(mb.panel_ids[0] if mb.panel_ids else ""),
            panel_label=(mb.panel_labels[0] if mb.panel_labels else ""),
            release_ends=mb.release_ends,
            allow_duplicate=True,
            visual_offset=getattr(mb, "visual_offset", (0.0, 0.0, 0.0)),
        )
        added += 1
    for support in ifc_graph.supports():
        point = ifc_nodes.get(support.node)
        if point is None:
            continue
        node = graph.add_node(point)
        graph.add_point_support(node, layer=support.layer)
    # Merge sections too
    for name, spec in session.pm.sections.items():
        sections.setdefault(name, spec)
    return added


@app.post("/api/truss/preview-list")
def api_truss_preview_list():
    payload = request.get_json(silent=True) or {}
    session = STATE.get("current")
    try:
        if session is not None:
            raw_trusses = payload.get("trusses")
            if not isinstance(raw_trusses, list):
                raise ValueError("Aucun treillis dans la liste")
            graph, sections, reports = _generate_ferme_contour_diagonals(raw_trusses)
        else:
            params_list = _truss_params_list_from_payload(payload)
            graph, sections, reports = truss_module.generate_truss_list(params_list)
    except (ValueError, NotImplementedError) as exc:
        return jsonify({"error": str(exc)}), 400
    sections, section_mapping = _simplify_graph_sections(
        graph,
        sections,
        session.pm.sections if session is not None else None,
    )
    _remap_report_sections(reports, section_mapping)
    # Preview does NOT merge IFC bars: the IFC mesh is already drawn in the
    # viewer via the standard /api/preview overlay. The truss overlay only
    # needs to render the new (diagonal) members.
    overlay = _graph_overlay_payload(graph)
    return jsonify({"ok": True, "reports": reports, "overlay": overlay})


@app.post("/api/truss/export-list")
def api_truss_export_list():
    payload = request.get_json(silent=True) or {}
    raw_trusses = payload.get("trusses")
    if isinstance(raw_trusses, list):
        # Diagonals are emitted without chords: the chord bars of each
        # rectangle already exist in the loaded model and must not be
        # duplicated.
        payload = {
            **payload,
            "trusses": [
                {**item, "export_chords": False}
                if isinstance(item, dict) else item
                for item in raw_trusses
            ],
        }
    try:
        session = STATE.get("current")
        if session is not None:
            raw_trusses = payload.get("trusses")
            if not isinstance(raw_trusses, list):
                raise ValueError("Aucun treillis dans la liste")
            graph, sections, reports = _generate_ferme_contour_diagonals(raw_trusses)
            params_list = None
        else:
            params_list = _truss_params_list_from_payload(payload)
            graph, sections, reports = truss_module.generate_truss_list(params_list)
    except (ValueError, NotImplementedError) as exc:
        return jsonify({"error": str(exc)}), 400
    sections, section_mapping = _simplify_graph_sections(
        graph,
        sections,
        session.pm.sections if session is not None else None,
    )
    _remap_report_sections(reports, section_mapping)

    # ----- Merge the FULL loaded model into the export ---------------------
    # The user wants the SCIA-importable XML to contain the complete model
    # (loaded XML/IFC/SAF) PLUS the new diagonals — not a delta-only file.
    # Merging here re-uses the standard Graph.add_node tolerance so any
    # diagonal endpoint that coincides with an existing chord node is
    # silently glued onto it.
    merged = 0
    if session is not None and session.pm is not None:
        existing = session.pm.graph
        existing_nodes = {name: (x, y, z) for name, x, y, z in existing.nodes()}
        # Merge sections first so the diagonals can reference existing names.
        for name, spec in session.pm.sections.items():
            sections.setdefault(name, spec)
        for mb in existing.members():
            if mb.n1 not in existing_nodes or mb.n2 not in existing_nodes:
                continue
            p1 = existing_nodes[mb.n1]
            p2 = existing_nodes[mb.n2]
            graph.add_member(
                p1, p2, mb.section, mb.layer,
                lcs_y=mb.lcs_y, plane_normal=mb.plane_normal,
                panel_id=(mb.panel_ids[0] if mb.panel_ids else ""),
                panel_label=(mb.panel_labels[0] if mb.panel_labels else ""),
                release_ends=mb.release_ends,
                allow_duplicate=True,
                visual_offset=getattr(mb, "visual_offset", (0.0, 0.0, 0.0)),
            )
            merged += 1
        for support in existing.supports():
            point = existing_nodes.get(support.node)
            if point is None:
                continue
            node = graph.add_node(point)
            graph.add_point_support(node, layer=support.layer)
        # NOTE: do NOT call split_at_intermediate_nodes() here. The user
        # wants existing chord/contour bars (from IFC/SAF) to stay as
        # single bars after the export, not broken into a chain of small
        # sub-bars at every diagonal endpoint. The diagonal endpoints are
        # kept as separate graph nodes whose coordinates COINCIDE with
        # points on the chord line; SCIA can auto-connect them later via
        # "Connect Members / Nodes" if needed.

    if session is not None and session.pm is not None:
        project_name = f"{session.pm.project_name}_with_trusses"
    else:
        project_name = truss_module.project_name_for_list(params_list)
    out_dir = _export_dir()
    out_path = out_dir / f"{project_name}.saf.xlsx"
    # SAF export: per-member 'Layer' column natively preserves the layer
    # assignment on import (MUR_EXT / PLANCHER / TOITURE / FERME / ...).
    core.write_saf(
        out_path,
        graph,
        project_name,
        sections,
        ignored_groups=(
            _ignored_groups_for_export(session)
            if session is not None and session.pm is not None
            else SAF_UPDATE_IGNORED_GROUPS
        ),
        load_distribution_panels=(
            _load_distribution_panels_for_export(session)
            if session is not None and session.pm is not None
            else []
        ),
    )
    return jsonify({
        "ok": True, "path": str(out_path), "name": out_path.name,
        "format": "saf",
        "reports": reports,
        "total_members": len(graph.members()),
        "total_nodes": len(graph.nodes()),
        "merged_members": merged,
    })


@app.post("/api/truss/push")
def api_truss_push():
    """Push the generated truss directly into a SCIA project via the
    SciaBridge OpenAPI executable. SCIA then writes the result as .esa
    (native binary), which is what the user wanted. Same flow as
    /api/scia/push but with the truss as the source instead of an IFC."""
    payload = request.get_json(silent=True) or {}
    session = STATE.get("current")
    try:
        if session is not None:
            graph, sections, reports = _generate_ferme_contour_diagonals([payload])
            report = reports[0]
            project_name = f"{session.pm.project_name}_diagonals"
        else:
            params = _truss_params_from_payload(payload)
            graph, sections, report = truss_module.generate_truss(params)
            project_name = truss_module.project_name_for(params)
    except (ValueError, NotImplementedError) as exc:
        return jsonify({"error": str(exc)}), 400
    sections, section_mapping = _simplify_graph_sections(
        graph,
        sections,
        session.pm.sections if session is not None else None,
    )
    _remap_report_sections(report, section_mapping)

    esa_path = str(payload.get("esa_path") or "").strip()
    scia_path = str(payload.get("scia_path") or "").strip()
    openapi_dir = str(payload.get("openapi_dir") or "").strip()
    dry_run = bool(payload.get("dry_run"))
    visible = bool(payload.get("visible", True))
    close_project = bool(payload.get("close"))
    save_on_close = bool(payload.get("save", True))

    sync_dir = Path(tempfile.gettempdir()) / "dap_scia_sync"
    sync_dir.mkdir(parents=True, exist_ok=True)
    saf_path = sync_dir / f"{project_name}.saf.xlsx"
    # Seed the default load model only for a fresh import; updates keep the
    # load model already present in the target .esa.
    core.write_saf(saf_path, graph, project_name, sections,
                   include_load_model=not bool(esa_path))

    args = ["update" if esa_path else "import", "--saf", str(saf_path)]
    if esa_path:
        args.extend(["--esa", esa_path])
    if scia_path:
        args.extend(["--scia-path", scia_path])
    if openapi_dir:
        args.extend(["--openapi-dir", openapi_dir])
    if dry_run:
        args.append("--dry-run")
    if visible:
        args.append("--visible")
    if close_project:
        args.append("--close")
    if save_on_close:
        args.append("--save")

    try:
        result = _run_scia_bridge(args)
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc), "saf": str(saf_path)}), 500
    result["saf"] = str(saf_path)
    result["report"] = report
    return jsonify(result), (200 if result.get("ok") else 500)


@app.get("/api/health")
def api_health():
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def _can_bind_port(port: int) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind((HOST, port))
    except OSError:
        return False
    return True


def _select_port(preferred_port: int) -> int:
    for port in range(preferred_port, preferred_port + PORT_SCAN_LIMIT + 1):
        if _can_bind_port(port):
            return port
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((HOST, 0))
        return int(sock.getsockname()[1])


def _run_server(port: int) -> None:
    app.run(host=HOST, port=port, debug=False, use_reloader=False)


def main(argv: list[str]) -> int:
    browser_mode = "--browser" in argv
    # A project file passed via "--open <path>" (double-click on a .kaboom) is
    # loaded once the window is up.
    if "--open" in argv:
        i = argv.index("--open")
        if i + 1 < len(argv):
            STARTUP_PROJECT["path"] = argv[i + 1]
    # "--calques" opens the layers/profiles + 3D page directly (one window).
    page = "/calques-profils" if "--calques" in argv else ""
    title = "Anthony Intra" if page else "Anthony Build"
    port = _select_port(PORT)
    url = f"http://{HOST}:{port}{page}"
    if browser_mode:
        print(f"Serving on {url}")
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
        _run_server(port)
        return 0
    # pywebview window
    try:
        import webview
    except ImportError:
        print("pywebview not installed; falling back to --browser mode")
        return main(argv + ["--browser"])
    print(f"Serving {title} on {url}")
    threading.Thread(target=_run_server, args=(port,), daemon=True).start()
    webview.create_window(
        title,
        url,
        width=1500, height=950, min_size=(1100, 700),
        js_api=NativeDialogs(),
    )
    webview.start()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
