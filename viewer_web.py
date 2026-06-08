"""Fluid 3D IFC viewer (Three.js in a native window via pywebview).

Renders the loaded IFC *as it is* with the same engine as "Anthony Build":
WebGL / Three.js, GPU-accelerated, smooth OrbitControls. A tiny local Flask
server feeds the page the tessellated meshes (world coordinates) and the local
three.js library, then a pywebview window displays it.

Run standalone (this is what the desktop app spawns):
    python viewer_web.py "<model.ifc>" "<title>"
"""
from __future__ import annotations

import colorsys
import socket
import sys
import threading
from pathlib import Path

import numpy as np
import ifcopenshell
import ifcopenshell.geom
from flask import Flask, Response, jsonify, send_file

BASE_DIR = Path(__file__).resolve().parent
LIB_DIR = BASE_DIR / "static" / "lib"

_LAYER_COLORS = {
    "MUR_EXT": (0.30, 0.62, 0.92),
    "MUR_INT": (0.55, 0.80, 0.98),
    "TOITURE": (0.92, 0.52, 0.34),
    "PLANCHER": (0.93, 0.82, 0.45),
    "FERME": (0.55, 0.85, 0.50),
}
_DEFAULT_COLOR = (0.72, 0.72, 0.78)


def _layer_color(layer: str) -> list[float]:
    key = str(layer or "").strip().upper()
    if key in _LAYER_COLORS:
        return list(_LAYER_COLORS[key])
    hue = (hash(key) % 360) / 360.0
    return list(colorsys.hsv_to_rgb(hue, 0.45, 0.85))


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


def _ifc_color(geometry) -> list[float] | None:
    """The element's own colour as stored in the IFC (material diffuse)."""
    materials = getattr(geometry, "materials", None)
    if materials:
        diffuse = materials[0].diffuse
        try:
            return [float(diffuse.r()), float(diffuse.g()), float(diffuse.b())]
        except Exception:
            return None
    return None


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


def extract_meshes(model) -> list[dict]:
    """Tessellate every element to Three.js-ready buffers, in world coords,
    coloured per IFC presentation layer."""
    rep_to_layer = _presentation_layer_map(model)
    settings = ifcopenshell.geom.settings()
    settings.set("use-world-coords", True)
    try:
        iterator = ifcopenshell.geom.iterator(settings, model)
    except Exception:
        return []
    meshes: list[dict] = []
    if not iterator.initialize():
        return meshes
    while True:
        shape = iterator.get()
        geometry = shape.geometry
        verts = list(geometry.verts)
        faces = list(geometry.faces)
        if verts and faces:
            try:
                element = model.by_guid(shape.guid)
            except Exception:
                element = None
            layer = _element_layer(element, rep_to_layer) if element else "Autres"
            color = _ifc_color(geometry) or _layer_color(layer)
            meshes.append({
                "layer": layer,
                "name": (element.Name or "") if element else "",
                "guid": shape.guid,
                "type": element.is_a() if element else "",
                "verts": verts,
                "faces": faces,
                "color": color,
            })
        if not iterator.next():
            break
    return meshes


_PAGE = """<!doctype html>
<html lang="fr"><head><meta charset="utf-8"/>
<title>__TITLE__</title>
<style>
  html,body{margin:0;height:100%;background:#11141a;overflow:hidden;
            font-family:Segoe UI,system-ui,sans-serif;color:#cfd6e0}
  #c{width:100vw;height:100vh;display:block}
  #legend{position:fixed;top:12px;left:12px;background:rgba(28,33,42,.85);
          padding:10px 12px;border-radius:8px;font-size:12px;line-height:1.7}
  #legend .sw{display:inline-block;width:12px;height:12px;border-radius:2px;
              margin-right:7px;vertical-align:middle}
  #hint{position:fixed;bottom:10px;left:12px;font-size:11px;color:#79828f}
</style>
<script type="importmap">
{"imports":{"three":"/three.module.min.js","three/addons/":"/addons/"}}
</script></head>
<body>
<canvas id="c"></canvas>
<div id="legend"></div>
<div id="hint">Clic gauche : tourner · molette : zoom · clic droit : deplacer</div>
<script type="module">
import * as THREE from 'three';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';

const canvas = document.getElementById('c');
const renderer = new THREE.WebGLRenderer({ canvas, antialias:true });
renderer.setPixelRatio(window.devicePixelRatio);
renderer.setClearColor(0x11141a);
const scene = new THREE.Scene();
const camera = new THREE.PerspectiveCamera(45, 1, 0.1, 1e7);
camera.up.set(0,0,1);
const controls = new OrbitControls(camera, canvas);
controls.enableDamping = true; controls.dampingFactor = 0.08;

scene.add(new THREE.AmbientLight(0xffffff, 0.6));
const d1 = new THREE.DirectionalLight(0xffffff, 0.75); d1.position.set(1,-1,2); scene.add(d1);
const d2 = new THREE.DirectionalLight(0xc6d4ff, 0.4); d2.position.set(-1,1,1); scene.add(d2);

function resize(){
  const w = canvas.clientWidth, h = canvas.clientHeight;
  if (canvas.width!==w || canvas.height!==h){
    renderer.setSize(w,h,false); camera.aspect=w/h; camera.updateProjectionMatrix();
  }
}
function loop(){ resize(); controls.update(); renderer.render(scene,camera); requestAnimationFrame(loop); }

fetch('/meshes').then(r=>r.json()).then(data=>{
  const box = new THREE.Box3();
  const counts = {}; const colors = {};
  for (const m of data.meshes){
    const g = new THREE.BufferGeometry();
    g.setAttribute('position', new THREE.Float32BufferAttribute(m.verts,3));
    g.setIndex(m.faces);
    g.computeVertexNormals();
    const col = new THREE.Color(m.color[0], m.color[1], m.color[2]);
    const mat = new THREE.MeshStandardMaterial({color:col, roughness:0.85, metalness:0.0,
      transparent:true, opacity:0.55, depthWrite:true, side:THREE.DoubleSide});
    const mesh = new THREE.Mesh(g, mat);
    mesh.userData = {layer:m.layer, name:m.name, guid:m.guid, type:m.type};
    scene.add(mesh);
    box.expandByObject(mesh);
    counts[m.layer] = (counts[m.layer]||0)+1;
    colors[m.layer] = m.color;
  }
  // Ground grid sized to the model footprint, on the XY plane (Z up).
  const size = new THREE.Vector3(); box.getSize(size);
  const center = new THREE.Vector3(); box.getCenter(center);
  const span = Math.max(size.x, size.y, 1) * 1.6;
  const grid = new THREE.GridHelper(span, 24, 0x2a2f37, 0x1d2128);
  grid.rotation.x = Math.PI/2;
  grid.position.set(center.x, center.y, box.min.z);
  scene.add(grid);

  const diag = size.length() || 1;
  controls.target.copy(center);
  camera.near = Math.max(diag/1000, 0.1); camera.far = diag*100;
  camera.position.copy(center).add(new THREE.Vector3(diag*0.7, -diag*0.9, diag*0.6));
  camera.updateProjectionMatrix();

  const legend = document.getElementById('legend');
  legend.innerHTML = Object.keys(counts).sort().map(l=>{
    const c = colors[l].map(v=>Math.round(v*255));
    return `<div><span class="sw" style="background:rgb(${c[0]},${c[1]},${c[2]})"></span>${l} (${counts[l]})</div>`;
  }).join('');
  loop();
});
</script></body></html>
"""


def build_app(meshes: list[dict], title: str) -> Flask:
    app = Flask(__name__)
    page = _PAGE.replace("__TITLE__", title or "Vue 3D")

    @app.route("/")
    def index() -> Response:
        return Response(page, mimetype="text/html")

    @app.route("/three.module.min.js")
    def three_lib():
        return send_file(LIB_DIR / "three.module.min.js", mimetype="text/javascript")

    @app.route("/addons/<path:sub>")
    def addons(sub: str):
        return send_file(LIB_DIR / "addons" / sub, mimetype="text/javascript")

    @app.route("/meshes")
    def meshes_route() -> Response:
        return jsonify({"meshes": meshes, "title": title})

    return app


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def launch(ifc_path: Path, title: str) -> None:
    import webview  # imported here so the desktop app need not depend on it

    model = ifcopenshell.open(str(ifc_path))
    meshes = extract_meshes(model)
    if not meshes:
        raise ValueError("Aucune geometrie a afficher dans cet IFC.")

    app = build_app(meshes, title)
    port = _free_port()
    threading.Thread(
        target=lambda: app.run(host="127.0.0.1", port=port,
                               debug=False, use_reloader=False),
        daemon=True,
    ).start()
    webview.create_window(title or "Vue 3D", f"http://127.0.0.1:{port}/",
                          width=1100, height=760)
    webview.start()


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("usage: viewer_web.py <model.ifc> [title]")
        return 2
    ifc_path = Path(argv[1])
    title = argv[2] if len(argv) > 2 else ifc_path.stem
    launch(ifc_path, title)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
