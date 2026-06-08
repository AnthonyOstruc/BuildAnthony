from __future__ import annotations

import queue
import re
import shutil
import subprocess
import sys
import threading
import traceback
from collections import Counter
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import numpy as np

import ifc_to_scia_saf as core

VIEWER_SCRIPT = Path(__file__).resolve().parent / "viewer_web.py"
IFC_SUFFIXES = (".ifc",)


COMMON_SPACINGS_MM = (400, 450, 500, 600, 625, 750, 833, 1000, 1250)
SPACING_SNAP_TOL_MM = 70.0
MIN_SPACING_MM = 250.0
MAX_SPACING_MM = 1400.0
PARALLEL_DOT = 0.94
GAP_CLUSTER_TOL_MM = 60.0

# Calques structurels (fermes / treillis) : assemblages de barres a angles
# multiples, l'entraxe entre barres d'une meme ferme n'a pas de sens.
NO_SPACING_LAYER_KEYWORDS = ("FERME", "FERM", "TRUSS")

TABLE_COLUMNS = (
    ("layer", "Calque", 170),
    ("profile", "Profile", 190),
    ("spacing", "Entraxe", 100),
    ("osb", "OSB", 70),
    ("osb_ep", "Ep. OSB", 90),
    ("osb_panneau", "Panneau OSB", 140),
)

TABLE_HINT = "Double-clic : modifier une cellule  ·  Clic droit / Suppr : supprimer"
SPACING_COLUMN = "spacing"

# Columns the user can edit by double-clicking (free text, formatted on commit).
MM_COLUMNS = ("spacing", "osb_ep")
PANEL_COLUMNS = ("osb_panneau",)
EDITABLE_COLUMNS = MM_COLUMNS + PANEL_COLUMNS
OSB_COLUMN = "osb"

# Default OSB sheathing per calque family (thickness + board format, mm).
# All values are defaults: the user can override or remove them in the table.
OSB_DEFAULTS = {
    "wall": ("Oui", "12 mm", "2800 x 1196"),
    "roof": ("Oui", "18 mm", "2440 x 1205"),
    "floor": ("Oui", "22 mm", "2440 x 1205"),
}
OSB_NONE = ("Non", "", "")


def osb_defaults_for_layer(layer: str) -> tuple[str, str, str]:
    """Default (OSB?, thickness, panel) for a calque name."""
    key = str(layer or "").strip().upper()
    if "MUR" in key:
        return OSB_DEFAULTS["wall"]
    if "TOIT" in key:
        return OSB_DEFAULTS["roof"]
    if "PLANCHER" in key or "DALLE" in key:
        return OSB_DEFAULTS["floor"]
    return OSB_NONE


def load_model(path: Path) -> core.ProcessedModel:
    suffix = path.name.lower()
    if suffix.endswith(".xml"):
        pm = core.read_scia_xml(path)
    elif suffix.endswith((".saf.xlsx", ".xlsx")):
        pm = core.read_saf(path)
    else:
        pm = core.process_ifc(path, log=lambda *_: None)
    if not pm.project_name or not suffix.endswith((".saf.xlsx", ".xlsx", ".xml")):
        pm.project_name = path.stem
    return pm


def profile_info(
    pm: core.ProcessedModel,
    section: str,
    fallback_profile: str = "",
    fallback_source: str = "",
) -> tuple[str, str, str]:
    section = str(section or "").strip()
    spec = pm.sections.get(section)
    if spec is not None:
        return display_profile_name(spec, section), spec.saf_profile(), spec.source
    profile = str(fallback_profile or section or "Inconnu").strip()
    profile = display_profile_name(None, profile)
    source = str(fallback_source or "").strip()
    return profile, profile, source


def _format_profile_number(value: float | int) -> str:
    number = float(value)
    if abs(number - round(number)) < 1e-9:
        return str(int(round(number)))
    return ("%g" % number).replace(",", ".")


def _c_profile_label(family: str, h: float, b: float, lip: float, t: float) -> str:
    prefix = "DC" if str(family or "").upper() in {"CD", "DC"} else "C"
    return (
        f"{prefix}{_format_profile_number(h)}x{_format_profile_number(b)}"
        f"x{_format_profile_number(lip)}x{_format_profile_number(t)}"
    )


def _c_profile_from_text(text: str, default_family: str = "C") -> str | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    cleaned = raw.strip()
    upper = cleaned.upper()
    family = "DC" if str(default_family or "").upper() in {"CD", "DC"} else "C"
    stripped_prefix = False
    for prefix in (
        "CS_CD_", "CS_DC_", "CD-SWEELCO", "DC-SWEELCO",
        "CD_SWEELCO", "DC_SWEELCO", "CD-", "DC-", "CD_", "DC_",
    ):
        if upper.startswith(prefix):
            family = "DC"
            cleaned = cleaned[len(prefix):]
            stripped_prefix = True
            break
    else:
        for prefix in ("CS_C_", "C-SWEELCO", "C_SWEELCO", "C-"):
            if upper.startswith(prefix):
                family = "C"
                cleaned = cleaned[len(prefix):]
                stripped_prefix = True
                break
        if not stripped_prefix and upper.startswith("C") and len(cleaned) > 1 and cleaned[1].isdigit():
            family = "C"
            cleaned = cleaned[1:]
    cleaned = cleaned.replace("_", ".").replace(",", ".")
    match = re.match(
        r"^\s*(\d+(?:\.\d+)?)\s*x\s*(\d+(?:\.\d+)?)\s*x\s*(\d+(?:\.\d+)?)\s*x\s*(\d+(?:\.\d+)?)",
        cleaned,
        re.IGNORECASE,
    )
    if not match:
        return None
    h, b, lip, t = (float(value) for value in match.groups())
    return _c_profile_label(family, h, b, lip, t)


def display_profile_name(spec: core.ProfileSpec | None, fallback: str = "") -> str:
    if spec is not None:
        family = str(spec.family or "").upper()
        if spec.designation:
            parsed = _c_profile_from_text(spec.designation, family)
            if parsed:
                return parsed
            return spec.designation.replace(",", ".")
        if family in {"C", "CD", "DC"} and spec.H and spec.B and spec.lip and spec.t:
            return _c_profile_label(family, spec.H, spec.B, spec.lip, spec.t)
    parsed = _c_profile_from_text(fallback)
    if parsed:
        return parsed
    text = str(fallback or "Inconnu").strip()
    return text.replace(",", ".")


def is_no_spacing_layer(layer: str) -> bool:
    """True for truss-like calques (FERME / TRUSS) that have no entraxe."""
    key = str(layer or "").strip().upper()
    return any(word in key for word in NO_SPACING_LAYER_KEYWORDS)


def snap_spacing_mm(value: float) -> int | None:
    if not np.isfinite(value) or value < MIN_SPACING_MM or value > MAX_SPACING_MM:
        return None
    nearest = min(COMMON_SPACINGS_MM, key=lambda item: (abs(item - value), item))
    if abs(nearest - value) <= SPACING_SNAP_TOL_MM:
        return int(nearest)
    return None


def canonical_direction(vector: np.ndarray) -> np.ndarray | None:
    norm = float(np.linalg.norm(vector))
    if norm < core.MIN_EDGE_LENGTH_MM:
        return None
    direction = vector / norm
    for value in direction:
        if abs(float(value)) > 1e-9:
            if value < 0:
                direction = -direction
            break
    return direction


def cluster_parallel_members(items: list[dict]) -> list[list[dict]]:
    clusters: list[list[dict]] = []
    directions: list[np.ndarray] = []
    for item in items:
        direction = item["direction"]
        for index, cluster_direction in enumerate(directions):
            if abs(float(np.dot(direction, cluster_direction))) >= PARALLEL_DOT:
                if float(np.dot(direction, cluster_direction)) < 0:
                    direction = -direction
                    item = {**item, "direction": direction}
                clusters[index].append(item)
                updated_direction = canonical_direction(
                    directions[index] * (len(clusters[index]) - 1) + direction
                )
                if updated_direction is not None:
                    directions[index] = updated_direction
                break
        else:
            clusters.append([item])
            directions.append(direction)
    return clusters


def neighbor_spacings(items: list[dict]) -> list[float]:
    """Entraxe candidates: perpendicular distance from each member to its
    closest parallel neighbour.

    A wall/roof/floor framing is a set of parallel members (montants, chevrons,
    solives). The entraxe is the gap between adjacent ones, measured
    perpendicular to their axis. We group members by direction, then for every
    member take the distance to the nearest parallel member -- which is, by
    construction, the neighbouring stud in the same wall. This is local, so it
    stays correct even with several walls at different orientations (unlike a
    single global projection axis).
    """
    spacings: list[float] = []
    for cluster in cluster_parallel_members(items):
        if len(cluster) < 2:
            continue
        direction = np.mean(np.array([c["direction"] for c in cluster], dtype=float), axis=0)
        norm = float(np.linalg.norm(direction))
        if norm < 1e-9:
            continue
        direction = direction / norm
        midpoints = [c["midpoint"] for c in cluster]
        for i, mi in enumerate(midpoints):
            best: float | None = None
            for j, mj in enumerate(midpoints):
                if i == j:
                    continue
                diff = mj - mi
                perp = float(np.linalg.norm(diff - direction * float(np.dot(diff, direction))))
                if perp < 1.0:
                    continue
                if best is None or perp < best:
                    best = perp
            if best is not None and MIN_SPACING_MM <= best <= MAX_SPACING_MM:
                spacings.append(best)
    return spacings


def _dominant_value(values: list[float], tol: float = GAP_CLUSTER_TOL_MM) -> float | None:
    """Centre of the most populated cluster of values (raw fallback)."""
    if not values:
        return None
    clusters: list[list[float]] = []
    for value in sorted(values):
        if clusters and abs(value - clusters[-1][-1]) <= tol:
            clusters[-1].append(value)
        else:
            clusters.append([value])
    best = max(clusters, key=len)
    return sum(best) / len(best)


def _spacing_from_distances(distances: list[float]) -> int | None:
    """Pick the entraxe from neighbour distances: the standard spacing that
    most distances snap onto (ties broken by closeness to the median),
    otherwise the dominant raw distance rounded to 5 mm."""
    if not distances:
        return None
    votes: Counter[int] = Counter()
    for distance in distances:
        snapped = snap_spacing_mm(distance)
        if snapped is not None:
            votes[snapped] += 1
    if votes:
        ranked = votes.most_common()
        top_count = ranked[0][1]
        candidates = [value for value, count in ranked if count == top_count]
        if len(candidates) == 1:
            return candidates[0]
        median = float(np.median(distances))
        return min(candidates, key=lambda value: abs(value - median))
    dominant = _dominant_value(distances)
    if dominant is None:
        return None
    return int(round(dominant / 5.0) * 5)


def estimate_spacing_for_members(pm: core.ProcessedModel, members: list[core.Member]) -> int | None:
    node_coords = {
        name: np.array([x, y, z], dtype=float)
        for name, x, y, z in pm.graph.nodes()
    }
    items: list[dict] = []
    for member in members:
        p1 = node_coords.get(member.n1)
        p2 = node_coords.get(member.n2)
        if p1 is None or p2 is None:
            continue
        vector = p2 - p1
        length = float(np.linalg.norm(vector))
        direction = canonical_direction(vector)
        if direction is None:
            continue
        items.append({
            "member": member,
            "length": length,
            "direction": direction,
            "midpoint": (p1 + p2) * 0.5,
        })

    if not items:
        return None

    # Primary signal: real geometric spacing between adjacent parallel members.
    spacing = _spacing_from_distances(neighbor_spacings(items))
    if spacing is not None:
        return spacing

    # Fallback (regular DAP framing without resolvable neighbours): the
    # blocking / connector bars that span one bay have a length equal to the
    # entraxe.
    votes: Counter[int] = Counter()
    for item in items:
        snapped = snap_spacing_mm(item["length"])
        if snapped is not None:
            votes[snapped] += 1
    if votes:
        return votes.most_common(1)[0][0]
    return None


def build_layer_profile_rows(pm: core.ProcessedModel) -> tuple[list[dict], dict]:
    rows_by_key: dict[tuple[str, str, str], dict] = {}

    def row_for(layer: str, section: str, profile: str = "", source: str = "") -> dict:
        layer_name = str(layer or "").strip() or "(sans calque)"
        profile_name, saf_profile, profile_source = profile_info(
            pm,
            section,
            profile,
            source,
        )
        key = (layer_name, profile_name, str(section or "").strip())
        row = rows_by_key.setdefault(
            key,
            {
                "layer": layer_name,
                "profile": profile_name,
                "section": str(section or "").strip(),
                "saf_profile": saf_profile,
                "source": profile_source,
                "members": 0,
                "objects": 0,
                "member_names": [],
            },
        )
        if not row.get("source") and profile_source:
            row["source"] = profile_source
        return row

    for member in pm.graph.members():
        row = row_for(member.layer, member.section)
        row["members"] += 1
        row["member_names"].append(member.name)

    for element in pm.elements:
        if element.skipped:
            continue
        row_for(
            element.layer,
            element.profile_section,
            element.profile_saf,
            element.profile_source,
        )["objects"] += 1

    rows = sorted(
        rows_by_key.values(),
        key=lambda item: (
            str(item["layer"]).upper(),
            str(item["profile"]).upper(),
            str(item["section"]).upper(),
        ),
    )
    # Entraxe is a property of the wall/floor/roof (the calque), not of an
    # individual profile: a single wall can mix two stud sections at the same
    # spacing. Compute it once per calque over all its members, then show that
    # value on every row of the calque.
    members_by_layer: dict[str, list[core.Member]] = {}
    for member in pm.graph.members():
        members_by_layer.setdefault(
            str(member.layer or "").strip() or "(sans calque)", []
        ).append(member)

    spacing_by_layer: dict[str, str] = {}
    for layer_name, layer_members in members_by_layer.items():
        if is_no_spacing_layer(layer_name):
            spacing_by_layer[layer_name] = ""  # fermes / treillis : pas d'entraxe
            continue
        spacing = estimate_spacing_for_members(pm, layer_members)
        spacing_by_layer[layer_name] = f"{spacing} mm" if spacing is not None else ""

    for row in rows:
        row["spacing"] = spacing_by_layer.get(row["layer"], "")
        osb, osb_ep, osb_panneau = osb_defaults_for_layer(row["layer"])
        row["osb"] = osb
        row["osb_ep"] = osb_ep
        row["osb_panneau"] = osb_panneau
        row.pop("member_names", None)
    totals = {
        "rows": len(rows),
        "members": sum(int(row["members"]) for row in rows),
        "objects": sum(int(row["objects"]) for row in rows),
        "sections": len(pm.sections),
    }
    return rows, totals


def analyze_file(path: Path) -> dict:
    pm = load_model(path)
    rows, totals = build_layer_profile_rows(pm)
    return {
        "path": str(path),
        "project_name": pm.project_name or path.stem,
        "rows": rows,
        "totals": totals,
        "stats": pm.stats(),
        "pm": pm,
    }


class LayersProfilesApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("Intra Anthony")
        self.geometry("760x560")
        self.minsize(620, 420)
        self.result_queue: queue.Queue[tuple[str, object]] = queue.Queue()
        self.worker: threading.Thread | None = None
        self.current_pm: core.ProcessedModel | None = None
        self.current_path: Path | None = None
        self._cell_editor: tk.Entry | None = None
        self._editor_item: str | None = None
        self._editor_column: str | None = None

        self._build_style()
        self._build_widgets()

    def _build_style(self) -> None:
        self.configure(bg="#1a1d23")
        style = ttk.Style(self)
        if "clam" in style.theme_names():
            style.theme_use("clam")
        style.configure("Root.TFrame", background="#1a1d23")
        style.configure("Panel.TFrame", background="#2c323b", relief="flat")
        style.configure("Title.TLabel", background="#1a1d23", foreground="#ffffff", font=("Segoe UI", 15, "bold"))
        style.configure("Muted.TLabel", background="#1a1d23", foreground="#9aa5b5", font=("Segoe UI", 9))
        style.configure("PanelMuted.TLabel", background="#2c323b", foreground="#9aa5b5", font=("Segoe UI", 9))
        style.configure("PanelText.TLabel", background="#2c323b", foreground="#ffffff", font=("Segoe UI", 10))
        style.configure("Action.TButton", font=("Segoe UI", 10))
        style.configure("Treeview", background="#20252d", foreground="#d8dde6", fieldbackground="#20252d", rowheight=28)
        style.configure("Treeview.Heading", background="#303743", foreground="#d8dde6", font=("Segoe UI", 9, "bold"))
        style.map("Treeview", background=[("selected", "#24445a")], foreground=[("selected", "#ffffff")])

    def _build_widgets(self) -> None:
        root = ttk.Frame(self, style="Root.TFrame", padding=14)
        root.pack(fill="both", expand=True)

        header = ttk.Frame(root, style="Root.TFrame")
        header.pack(fill="x", pady=(0, 12))
        ttk.Label(header, text="Intra Anthony", style="Title.TLabel").pack(anchor="w")

        toolbar = ttk.Frame(root, style="Panel.TFrame", padding=10)
        toolbar.pack(fill="x", pady=(0, 12))
        self.open_button = ttk.Button(
            toolbar,
            text="Charger IFC / SAF / XML",
            style="Action.TButton",
            command=self.choose_file,
        )
        self.open_button.pack(side="left")
        self.view3d_button = ttk.Button(
            toolbar,
            text="Vue 3D",
            style="Action.TButton",
            command=self.open_3d_view,
            state="disabled",
        )
        self.view3d_button.pack(side="left", padx=(8, 0))
        self.export_button = ttk.Button(
            toolbar,
            text="Copier IFC original",
            style="Action.TButton",
            command=self.export_ifc,
            state="disabled",
        )
        self.export_button.pack(side="left", padx=(8, 0))
        self.file_label = ttk.Label(toolbar, text="Aucun fichier charge", style="PanelMuted.TLabel")
        self.file_label.pack(side="left", padx=12)
        self.status_label = ttk.Label(toolbar, text="", style="PanelMuted.TLabel")
        self.status_label.pack(side="right")

        summary = ttk.Frame(root, style="Root.TFrame")
        summary.pack(fill="x", pady=(0, 8))
        self.project_label = ttk.Label(summary, text="Aucun modele", style="Muted.TLabel")
        self.project_label.pack(side="left")
        self.totals_label = ttk.Label(summary, text=TABLE_HINT, style="Muted.TLabel")
        self.totals_label.pack(side="right")

        table_frame = ttk.Frame(root, style="Panel.TFrame", padding=1)
        table_frame.pack(fill="both", expand=True)

        self.tree = ttk.Treeview(
            table_frame,
            columns=[column[0] for column in TABLE_COLUMNS],
            show="headings",
            selectmode="browse",
        )
        y_scroll = ttk.Scrollbar(table_frame, orient="vertical", command=self.tree.yview)
        x_scroll = ttk.Scrollbar(table_frame, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=y_scroll.set, xscrollcommand=x_scroll.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        y_scroll.grid(row=0, column=1, sticky="ns")
        x_scroll.grid(row=1, column=0, sticky="ew")
        table_frame.rowconfigure(0, weight=1)
        table_frame.columnconfigure(0, weight=1)

        for key, label, width in TABLE_COLUMNS:
            self.tree.heading(key, text=label)
            anchor = "e" if key in {"members", "objects"} else "w"
            self.tree.column(key, width=width, minwidth=60, anchor=anchor, stretch=True)

        self.tree.bind("<Double-1>", self.on_double_click)
        self.tree.bind("<Button-3>", self.on_right_click)
        self.tree.bind("<Delete>", lambda _event: self.delete_selected_row())

        self.row_menu = tk.Menu(self, tearoff=0)
        self.row_menu.add_command(
            label="Modifier l'entraxe...", command=self.edit_selected_spacing)
        self.row_menu.add_command(
            label="Supprimer l'entraxe", command=self.clear_selected_spacing)
        self.row_menu.add_separator()
        self.row_menu.add_command(
            label="OSB oui / non", command=self.toggle_selected_osb)
        self.row_menu.add_command(
            label="Modifier l'epaisseur OSB...", command=self.edit_selected_osb_ep)
        self.row_menu.add_command(
            label="Modifier le panneau OSB...", command=self.edit_selected_panel)
        self.row_menu.add_separator()
        self.row_menu.add_command(
            label="Supprimer la ligne", command=self.delete_selected_row)

    def choose_file(self) -> None:
        path = filedialog.askopenfilename(
            title="Charger un IFC issu de SCIA",
            filetypes=[
                ("IFC / SAF / XML", "*.ifc *.saf.xlsx *.xlsx *.xml"),
                ("IFC", "*.ifc"),
                ("SAF Excel", "*.saf.xlsx *.xlsx"),
                ("XML SCIA", "*.xml"),
                ("Tous les fichiers", "*.*"),
            ],
        )
        if not path:
            return
        self.start_analysis(Path(path))

    def start_analysis(self, path: Path) -> None:
        if self.worker and self.worker.is_alive():
            messagebox.showinfo("Analyse en cours", "Attends la fin de l'analyse actuelle.")
            return
        self.open_button.configure(state="disabled")
        self.export_button.configure(state="disabled")
        self.view3d_button.configure(state="disabled")
        self.current_pm = None
        self.current_path = path
        self.file_label.configure(text=path.name)
        self.status_label.configure(text="Analyse en cours...")
        self.project_label.configure(text="Analyse en cours...")
        self.totals_label.configure(text=TABLE_HINT)
        self.clear_table()

        def run() -> None:
            try:
                self.result_queue.put(("ok", analyze_file(path)))
            except Exception as exc:  # pragma: no cover - shown to the user
                self.result_queue.put(("error", (str(exc), traceback.format_exc())))

        self.worker = threading.Thread(target=run, daemon=True)
        self.worker.start()
        self.after(100, self.poll_result)

    def poll_result(self) -> None:
        try:
            status, payload = self.result_queue.get_nowait()
        except queue.Empty:
            self.after(100, self.poll_result)
            return
        self.open_button.configure(state="normal")
        if status == "ok":
            self.show_result(payload)  # type: ignore[arg-type]
        else:
            message, details = payload  # type: ignore[misc]
            self.status_label.configure(text="Erreur")
            self.project_label.configure(text="Erreur")
            messagebox.showerror("Erreur analyse", f"{message}\n\n{details}")

    def clear_table(self) -> None:
        self._destroy_editor()
        for item in self.tree.get_children():
            self.tree.delete(item)

    # ----- Table editing (entraxe, OSB, row removal) -----------------------
    @staticmethod
    def _format_mm(text: str) -> str:
        """'600' -> '600 mm'; blank stays blank; non-numeric kept as typed."""
        value = str(text or "").strip()
        if not value:
            return ""
        digits = value.replace("mm", "").strip()
        try:
            number = int(round(float(digits.replace(",", "."))))
            return f"{number} mm"
        except ValueError:
            return value

    @staticmethod
    def _format_panel(text: str) -> str:
        """'2800x1196' / '2800*1196' -> '2800 x 1196'; else kept as typed."""
        value = str(text or "").strip()
        if not value:
            return ""
        for sep in ("x", "X", "*"):
            if sep in value:
                parts = [p.strip() for p in value.split(sep)]
                if len(parts) == 2 and all(parts):
                    return f"{parts[0]} x {parts[1]}"
        return value

    def _format_cell(self, col_key: str, text: str) -> str:
        if col_key in MM_COLUMNS:
            return self._format_mm(text)
        if col_key in PANEL_COLUMNS:
            return self._format_panel(text)
        return str(text or "").strip()

    def _column_at(self, x: int) -> str | None:
        column = self.tree.identify_column(x)
        columns = list(self.tree["columns"])
        try:
            return columns[int(column.replace("#", "")) - 1]
        except (ValueError, IndexError):
            return None

    def on_double_click(self, event: tk.Event) -> None:
        if self.tree.identify_region(event.x, event.y) != "cell":
            return
        item = self.tree.identify_row(event.y)
        col_key = self._column_at(event.x)
        if not item or col_key is None:
            return
        if col_key == OSB_COLUMN:
            self._toggle_osb(item)
        elif col_key in EDITABLE_COLUMNS:
            self._open_editor(item, col_key)

    def on_right_click(self, event: tk.Event) -> None:
        item = self.tree.identify_row(event.y)
        if not item:
            return
        self.tree.selection_set(item)
        self.tree.focus(item)
        self.row_menu.tk_popup(event.x_root, event.y_root)

    def _toggle_osb(self, item: str) -> None:
        """Flip OSB Oui/Non. Turning it on restores the calque defaults for the
        thickness and panel; turning it off clears them."""
        current = self.tree.set(item, OSB_COLUMN).strip().lower()
        if current == "oui":
            self.tree.set(item, OSB_COLUMN, "Non")
            self.tree.set(item, "osb_ep", "")
            self.tree.set(item, "osb_panneau", "")
        else:
            _osb, ep, panneau = osb_defaults_for_layer(self.tree.set(item, "layer"))
            self.tree.set(item, OSB_COLUMN, "Oui")
            if ep:
                self.tree.set(item, "osb_ep", ep)
            if panneau:
                self.tree.set(item, "osb_panneau", panneau)

    def _open_editor(self, item: str, col_key: str) -> None:
        self._destroy_editor()
        bbox = self.tree.bbox(item, col_key)
        if not bbox:
            return
        x, y, width, height = bbox
        editor = tk.Entry(self.tree, relief="flat",
                          bg="#20252d", fg="#ffffff", insertbackground="#ffffff")
        editor.insert(0, self.tree.set(item, col_key))
        editor.select_range(0, "end")
        editor.focus_set()
        editor.place(x=x, y=y, width=width, height=height)
        editor.bind("<Return>", lambda _e: self._commit_editor())
        editor.bind("<Escape>", lambda _e: self._destroy_editor())
        editor.bind("<FocusOut>", lambda _e: self._commit_editor())
        self._cell_editor = editor
        self._editor_item = item
        self._editor_column = col_key

    def _commit_editor(self) -> None:
        if self._cell_editor is None:
            return
        item = self._editor_item
        col_key = self._editor_column
        value = self._format_cell(col_key, self._cell_editor.get())
        self._destroy_editor()
        if item and col_key and self.tree.exists(item):
            self.tree.set(item, col_key, value)

    def _destroy_editor(self) -> None:
        if self._cell_editor is not None:
            self._cell_editor.destroy()
            self._cell_editor = None
        self._editor_item = None
        self._editor_column = None

    def edit_selected_spacing(self) -> None:
        selection = self.tree.selection()
        if selection:
            self._open_editor(selection[0], SPACING_COLUMN)

    def clear_selected_spacing(self) -> None:
        for item in self.tree.selection():
            self.tree.set(item, SPACING_COLUMN, "")

    def toggle_selected_osb(self) -> None:
        for item in self.tree.selection():
            self._toggle_osb(item)

    def edit_selected_osb_ep(self) -> None:
        selection = self.tree.selection()
        if selection:
            self._open_editor(selection[0], "osb_ep")

    def edit_selected_panel(self) -> None:
        selection = self.tree.selection()
        if selection:
            self._open_editor(selection[0], "osb_panneau")

    def delete_selected_row(self) -> None:
        self._destroy_editor()
        for item in self.tree.selection():
            self.tree.delete(item)

    def show_result(self, data: dict) -> None:
        rows = data.get("rows") or []
        self.current_pm = data.get("pm")  # type: ignore[assignment]
        self.export_button.configure(
            state=("normal" if self._current_ifc_path() is not None else "disabled"))
        self.view3d_button.configure(
            state=("normal" if self._current_ifc_path() is not None else "disabled"))
        self.project_label.configure(text=str(data.get("project_name") or "Modele charge"))
        self.totals_label.configure(text=TABLE_HINT)
        self.status_label.configure(text="Pret")
        self.clear_table()
        for row in rows:
            self.tree.insert(
                "",
                "end",
                values=tuple(row.get(key, "") for key, _label, _width in TABLE_COLUMNS),
            )
    def _current_ifc_path(self) -> Path | None:
        """The loaded file if it is an IFC (the 3D view reads it as-is)."""
        path = self.current_path
        if path is not None and path.suffix.lower() in IFC_SUFFIXES and path.exists():
            return path
        return None

    def open_3d_view(self) -> None:
        ifc_path = self._current_ifc_path()
        if ifc_path is None:
            messagebox.showinfo(
                "Vue 3D", "La vue 3D n'est disponible que pour les fichiers IFC.")
            return
        title = (self.current_pm.project_name if self.current_pm else None) or ifc_path.stem
        try:
            subprocess.Popen(
                [sys.executable, str(VIEWER_SCRIPT), str(ifc_path), str(title)],
                cwd=str(VIEWER_SCRIPT.parent),
            )
        except Exception as exc:  # pragma: no cover - shown to the user
            messagebox.showerror("Vue 3D", f"Impossible d'ouvrir la vue 3D :\n{exc}")
            return
        self.status_label.configure(text="Vue 3D ouverte")

    def export_ifc(self) -> None:
        ifc_path = self._current_ifc_path()
        if ifc_path is None:
            messagebox.showinfo(
                "Exporter IFC",
                "Charge d'abord un IFC source. L'export exact n'est pas possible depuis SAF/XML.",
            )
            return
        default_name = ifc_path.name
        initial_dir = str(self.current_path.parent) if self.current_path else None
        out = filedialog.asksaveasfilename(
            title="Copier l'IFC original",
            defaultextension=".ifc",
            initialfile=default_name,
            initialdir=initial_dir,
            filetypes=[("IFC", "*.ifc"), ("Tous les fichiers", "*.*")],
        )
        if not out:
            return
        out_path = Path(out)
        self.status_label.configure(text="Export IFC...")
        self.update_idletasks()
        try:
            shutil.copyfile(ifc_path, out_path)
        except Exception as exc:  # pragma: no cover - shown to the user
            self.status_label.configure(text="Erreur export")
            messagebox.showerror(
                "Erreur export IFC", f"{exc}\n\n{traceback.format_exc()}")
            return
        self.status_label.configure(text="IFC original copie")
        messagebox.showinfo("Exporter IFC", f"Copie exacte ecrite :\n{out_path}")


def main() -> None:
    # The table + 3D now live in a single web window (same engine as Anthony
    # Build). Launching this file opens that single window directly. The old
    # tkinter UI (LayersProfilesApp) is kept only for its table-building
    # helpers, which app.py imports; pass --tk to still open it.
    if "--tk" in sys.argv:
        LayersProfilesApp().mainloop()
        return
    import app as web_app
    args = ["layers_profiles_desktop", "--calques"]
    # A project file passed by Windows (double-click on a .kaboom) -> open it.
    for arg in sys.argv[1:]:
        if arg.lower().endswith((".kaboom", ".json")) and Path(arg).exists():
            args += ["--open", str(Path(arg).resolve())]
            break
    raise SystemExit(web_app.main(args))


if __name__ == "__main__":
    main()
