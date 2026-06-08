import * as THREE from 'three';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';

// ---------------------------------------------------------------------------
// scene
// ---------------------------------------------------------------------------

// IFC and SCIA use a Z-up world. Tell Three.js to treat Z as the vertical
// axis everywhere (new objects, cameras, controls) so we render the building
// in its native orientation (no rotation of the model).
THREE.Object3D.DEFAULT_UP.set(0, 0, 1);

const canvas = document.getElementById('canvas');
const renderer = new THREE.WebGLRenderer({ canvas, antialias: true });
renderer.setPixelRatio(window.devicePixelRatio);
renderer.setClearColor(0x11141a);

const scene = new THREE.Scene();
scene.up.set(0, 0, 1);

const camera = new THREE.PerspectiveCamera(45, 1, 0.05, 1000);
camera.up.set(0, 0, 1);
camera.position.set(10, -10, 10);

const controls = new OrbitControls(camera, canvas);
controls.enableDamping = true;
controls.dampingFactor = 0.08;

// Lights -----
scene.add(new THREE.AmbientLight(0xffffff, 0.55));
const dir1 = new THREE.DirectionalLight(0xffffff, 0.7);
dir1.position.set(6, -4, 10); scene.add(dir1);
const dir2 = new THREE.DirectionalLight(0xc6d4ff, 0.35);
dir2.position.set(-8, 6, 4); scene.add(dir2);

// Ground grid (XY plane, since Z is up in IFC)
const grid = new THREE.GridHelper(40, 40, 0x2a2f37, 0x1d2128);
grid.rotation.x = Math.PI / 2;     // turn the XZ helper into an XY one
scene.add(grid);

// Axes (small)
const axes = new THREE.AxesHelper(1.2);
scene.add(axes);

// Groups for swap visibility
const ifcGroup = new THREE.Group(); scene.add(ifcGroup);
const beamGroup = new THREE.Group(); scene.add(beamGroup);
const nodeGroup = new THREE.Group(); scene.add(nodeGroup);
const panelGroup = new THREE.Group(); scene.add(panelGroup);
const loadPanelGroup = new THREE.Group(); scene.add(loadPanelGroup);
const highlightGroup = new THREE.Group(); scene.add(highlightGroup);
const interfaceGroup = new THREE.Group(); scene.add(interfaceGroup);
const validatedInterfaceGroup = new THREE.Group(); scene.add(validatedInterfaceGroup);
const profileGroup = new THREE.Group(); scene.add(profileGroup);
const releaseGroup = new THREE.Group(); scene.add(releaseGroup);
const supportGroup = new THREE.Group(); scene.add(supportGroup);

const beamPickables = [];
const panelPickables = [];
const INTERFACE_MIN_LENGTH = 0.01;      // 10 mm in model units (metres)
const PLANE_PARALLEL_EPS = 1e-8;
const PANEL_PLANARITY_TOL = 0.003;      // 3 mm

// ---------------------------------------------------------------------------
// resize / render loop
// ---------------------------------------------------------------------------

function resize() {
  const w = canvas.clientWidth, h = canvas.clientHeight;
  if (canvas.width !== w || canvas.height !== h) {
    renderer.setSize(w, h, false);
    camera.aspect = w / h;
    camera.updateProjectionMatrix();
  }
}
function loop() {
  resize();
  controls.update();
  renderer.render(scene, camera);
  requestAnimationFrame(loop);
}
loop();

// ---------------------------------------------------------------------------
// helpers
// ---------------------------------------------------------------------------

function clearGroup(group) {
  while (group.children.length > 0) {
    const child = group.children[0];
    group.remove(child);
    if (child.geometry) child.geometry.dispose();
    if (child.material) {
      if (Array.isArray(child.material)) child.material.forEach(m => m.dispose());
      else child.material.dispose();
    }
  }
}

function frameBox(box) {
  // box = {min: [x,y,z], max: [x,y,z]}
  // Z is up (IFC native). We approach the centre from a diagonal in the
  // horizontal XY plane and lift the camera vertically along +Z.
  const min = new THREE.Vector3(...box.min);
  const max = new THREE.Vector3(...box.max);
  const center = new THREE.Vector3().addVectors(min, max).multiplyScalar(0.5);
  const size = new THREE.Vector3().subVectors(max, min);
  const diag = Math.max(size.length(), 1.0);
  controls.target.copy(center);
  camera.up.set(0, 0, 1);
  camera.position.copy(center).add(new THREE.Vector3(diag * 0.9, -diag * 0.9, diag * 0.7));
  camera.near = Math.max(diag / 1000, 0.01);
  camera.far = diag * 100;
  camera.updateProjectionMatrix();
  controls.update();
}

function buildIfcMeshes(meshes) {
  clearGroup(ifcGroup);
  for (const m of meshes) {
    const geom = new THREE.BufferGeometry();
    geom.setAttribute('position', new THREE.Float32BufferAttribute(m.verts, 3));
    geom.setIndex(m.faces);
    geom.computeVertexNormals();
    const color = new THREE.Color(m.color[0], m.color[1], m.color[2]);
    const mat = new THREE.MeshStandardMaterial({
      color, roughness: 0.85, metalness: 0.0,
      transparent: true, opacity: 0.55, depthWrite: true,
      side: THREE.DoubleSide,
    });
    const mesh = new THREE.Mesh(geom, mat);
    mesh.userData = { type: m.type, name: m.name, guid: m.guid };
    ifcGroup.add(mesh);
  }
}

function releaseEndsForBeam(beam) {
  const value = String(beam.release_ends || '').trim().toLowerCase();
  if (value === 'both') return ['begin', 'end'];
  if (value === 'begin' || value === 'end') return [value];
  return [];
}

function releaseLabel(value) {
  const normalized = String(value || '').trim().toLowerCase();
  if (normalized === 'both') return 'Deux bouts';
  if (normalized === 'begin') return 'Debut';
  if (normalized === 'end') return 'Fin';
  return 'Non';
}

function updateReleaseCountLabel(count) {
  const label = document.getElementById('release-count-label');
  if (label) label.textContent = `(${count})`;
}

function updateSupportCountLabel(count) {
  const label = document.getElementById('support-count-label');
  if (label) label.textContent = `(${count})`;
}

function updateLoadPanelCountLabel(count) {
  const label = document.getElementById('load-panel-count-label');
  if (label) label.textContent = `(${count})`;
}

function beamVisualOffset(beam) {
  const offset = Array.isArray(beam?.visual_offset) ? beam.visual_offset : [0, 0, 0];
  return new THREE.Vector3(
    Number(offset[0]) || 0,
    Number(offset[1]) || 0,
    Number(offset[2]) || 0,
  );
}

function beamPoint(beam, key) {
  const point = Array.isArray(beam?.[key]) ? beam[key] : [0, 0, 0];
  return new THREE.Vector3(...point).add(beamVisualOffset(beam));
}

function releaseMarkerDirection(beam) {
  return new THREE.Vector3(0, 0, 1);
}

function buildReleaseMarkers(beams, markerSize) {
  clearGroup(releaseGroup);
  const markerPoints = new Map();
  for (const beam of beams) {
    for (const end of releaseEndsForBeam(beam)) {
      const point = beamPoint(beam, end === 'begin' ? 'p1' : 'p2');
      const key = point.toArray().map(v => Number(v).toFixed(4)).join(',');
      if (!markerPoints.has(key)) markerPoints.set(key, { point: point.toArray(), beam, end });
    }
  }

  const radius = markerSize * 0.42;
  const height = markerSize;
  const localTipToBody = new THREE.Vector3(0, -1, 0);
  for (const item of markerPoints.values()) {
    const p = new THREE.Vector3(...item.point);
    const markerDir = releaseMarkerDirection(item.beam);
    const geom = new THREE.ConeGeometry(radius, height, 3, 1, false);
    geom.translate(0, -height / 2, 0);
    const mat = new THREE.MeshBasicMaterial({
      color: 0xff405c,
      transparent: true,
      opacity: 0.98,
      depthTest: false,
      depthWrite: false,
      side: THREE.DoubleSide,
    });
    const mesh = new THREE.Mesh(geom, mat);
    mesh.position.copy(p);
    mesh.quaternion.setFromUnitVectors(localTipToBody, markerDir);
    mesh.renderOrder = 20;
    mesh.userData = { kind: 'release-marker', beam: item.beam, end: item.end };
    releaseGroup.add(mesh);

    const edgeGeom = new THREE.EdgesGeometry(geom);
    const edgeMat = new THREE.LineBasicMaterial({
      color: 0xffe56b,
      transparent: true,
      opacity: 1,
      depthTest: false,
      depthWrite: false,
    });
    const edges = new THREE.LineSegments(edgeGeom, edgeMat);
    edges.position.copy(p);
    edges.quaternion.copy(mesh.quaternion);
    edges.renderOrder = 22;
    releaseGroup.add(edges);

    const stemGeom = new THREE.BufferGeometry();
    stemGeom.setFromPoints([p, p.clone().addScaledVector(markerDir, height)]);
    const stemMat = new THREE.LineBasicMaterial({
      color: 0xffe56b,
      transparent: true,
      opacity: 1,
      depthTest: false,
      depthWrite: false,
    });
    const stem = new THREE.Line(stemGeom, stemMat);
    stem.renderOrder = 21;
    releaseGroup.add(stem);
  }
  updateReleaseCountLabel(markerPoints.size);
  const toggleReleases = document.getElementById('toggle-releases');
  releaseGroup.visible = !toggleReleases || toggleReleases.checked;
}

function buildSupportMarkers(supports, markerSize) {
  clearGroup(supportGroup);
  const list = Array.isArray(supports) ? supports : [];
  const radius = markerSize * 0.55;
  const height = markerSize * 1.05;
  const localTipToBody = new THREE.Vector3(0, -1, 0);
  const markerDir = new THREE.Vector3(0, 0, -1);
  for (const support of list) {
    if (!Array.isArray(support.p) || support.p.length < 3) continue;
    const p = new THREE.Vector3(...support.p);
    const geom = new THREE.ConeGeometry(radius, height, 3, 1, false);
    geom.translate(0, -height / 2, 0);
    const mat = new THREE.MeshBasicMaterial({
      color: 0x4fd2ff,
      transparent: true,
      opacity: 0.98,
      depthTest: false,
      depthWrite: false,
      side: THREE.DoubleSide,
    });
    const mesh = new THREE.Mesh(geom, mat);
    mesh.position.copy(p);
    mesh.quaternion.setFromUnitVectors(localTipToBody, markerDir);
    mesh.renderOrder = 18;
    mesh.userData = { kind: 'point-support', support };
    supportGroup.add(mesh);

    const edgeGeom = new THREE.EdgesGeometry(geom);
    const edgeMat = new THREE.LineBasicMaterial({
      color: 0xe9fbff,
      transparent: true,
      opacity: 1,
      depthTest: false,
      depthWrite: false,
    });
    const edges = new THREE.LineSegments(edgeGeom, edgeMat);
    edges.position.copy(p);
    edges.quaternion.copy(mesh.quaternion);
    edges.renderOrder = 19;
    supportGroup.add(edges);
  }
  updateSupportCountLabel(list.length);
  const toggleSupports = document.getElementById('toggle-supports');
  supportGroup.visible = !toggleSupports || toggleSupports.checked;
}

function buildBeams(beams, layerColors) {
  clearGroup(beamGroup);
  clearGroup(nodeGroup);
  clearGroup(releaseGroup);
  clearGroup(supportGroup);
  beamPickables.length = 0;
  const tickPos = [];
  const tickCol = [];
  const nodesSeen = new Map();
  // tick length = 8% of mean beam length, clamped
  let totalLen = 0;
  for (const b of beams) {
    const dx = b.p2[0]-b.p1[0], dy = b.p2[1]-b.p1[1], dz = b.p2[2]-b.p1[2];
    totalLen += Math.hypot(dx, dy, dz);
  }
  const meanLen = beams.length ? totalLen / beams.length : 1;
  const tickLen = Math.min(0.4, Math.max(0.05, meanLen * 0.12));
  const releaseMarkerSize = Math.min(0.22, Math.max(0.08, meanLen * 0.08));

  // Reuse a single thin cylinder geometry for every beam (translated +
  // oriented per instance). THREE.LineBasicMaterial linewidth is capped at
  // 1px on most GPUs, which makes 1D-bar viewports unreadable; small
  // cylinders give a real 3D presence to each member.
  const beamRadius = 0.012;  // 12 mm radius -> visible at building scale
  const beamCylGeom = new THREE.CylinderGeometry(beamRadius, beamRadius, 1, 6, 1, true);
  beamCylGeom.translate(0, 0.5, 0);  // origin at one end
  for (const b of beams) {
    const c = layerColors[b.layer] || [1.0, 0.85, 0.10];
    const p1v = beamPoint(b, 'p1');
    const p2v = beamPoint(b, 'p2');
    const axis = new THREE.Vector3().subVectors(p2v, p1v);
    const length = axis.length();
    if (length < 1e-6) continue;
    const mat = new THREE.MeshBasicMaterial({
      color: new THREE.Color(c[0], c[1], c[2]),
      transparent: true,
      opacity: 0.95,
    });
    const mesh = new THREE.Mesh(beamCylGeom, mat);
    mesh.position.copy(p1v);
    mesh.scale.set(1, length, 1);
    // align local +Y to the axis direction
    const up = new THREE.Vector3(0, 1, 0);
    mesh.quaternion.setFromUnitVectors(up, axis.clone().normalize());
    mesh.renderOrder = 2;
    mesh.userData = { kind: 'beam', beam: b };
    beamGroup.add(mesh);
    beamPickables.push(mesh);

    // Keep a thin 1px line on top so picking remains accurate at distance
    // and the colour stays crisp against the background.
    const geom = new THREE.BufferGeometry();
    geom.setFromPoints([p1v, p2v]);
    const lineMat = new THREE.LineBasicMaterial({
      color: new THREE.Color(c[0], c[1], c[2]),
      transparent: true,
      opacity: 1.0,
    });
    const line = new THREE.Line(geom, lineMat);
    line.renderOrder = 3;
    line.userData = { kind: 'beam', beam: b };
    beamGroup.add(line);
    beamPickables.push(line);

    const k1 = b.p1.map(v => v.toFixed(3)).join(',');
    const k2 = b.p2.map(v => v.toFixed(3)).join(',');
    if (!nodesSeen.has(k1)) nodesSeen.set(k1, b.p1);
    if (!nodesSeen.has(k2)) nodesSeen.set(k2, b.p2);

    // Opening-direction tick at midpoint
    if (b.lcs_y) {
      const mx = (p1v.x + p2v.x) / 2;
      const my = (p1v.y + p2v.y) / 2;
      const mz = (p1v.z + p2v.z) / 2;
      const tx = mx + b.lcs_y[0] * tickLen;
      const ty = my + b.lcs_y[1] * tickLen;
      const tz = mz + b.lcs_y[2] * tickLen;
      tickPos.push(mx, my, mz, tx, ty, tz);
      // brighter than beam color so it stands out
      tickCol.push(1.0, 1.0, 1.0, 1.0, 1.0, 0.0);
    }
  }
  if (tickPos.length > 0) {
    const geom = new THREE.BufferGeometry();
    geom.setAttribute('position', new THREE.Float32BufferAttribute(tickPos, 3));
    geom.setAttribute('color', new THREE.Float32BufferAttribute(tickCol, 3));
    const mat = new THREE.LineBasicMaterial({ vertexColors: true, linewidth: 1 });
    const ticks = new THREE.LineSegments(geom, mat);
    ticks.renderOrder = 4;
    ticks.userData.isTick = true;
    beamGroup.add(ticks);
  }
  // node spheres
  const nodeMat = new THREE.MeshBasicMaterial({ color: 0xffffff });
  const nodeGeom = new THREE.SphereGeometry(0.04, 8, 6);
  for (const [, p] of nodesSeen) {
    const s = new THREE.Mesh(nodeGeom, nodeMat);
    s.position.set(p[0], p[1], p[2]);
    s.renderOrder = 3;
    nodeGroup.add(s);
  }
  buildReleaseMarkers(beams, releaseMarkerSize);
  buildSupportMarkers(currentSupports, releaseMarkerSize);
}

function layerColor(layer, fallback = [1.0, 0.85, 0.10]) {
  const c = currentLayerColors[layer] || fallback;
  return new THREE.Color(c[0], c[1], c[2]);
}

function layerCssColor(layer) {
  const c = currentLayerColors[layer] || [1.0, 0.85, 0.10];
  const rgb = c.map(v => Math.max(0, Math.min(255, Math.round(v * 255))));
  return `rgb(${rgb[0]}, ${rgb[1]}, ${rgb[2]})`;
}

function panelBasis(panel) {
  const pts = panel.points.map(p => new THREE.Vector3(...p));
  const normal = new THREE.Vector3(...panel.normal).normalize();
  let u = null;
  for (let i = 0; i < pts.length; i++) {
    const edge = new THREE.Vector3().subVectors(pts[(i + 1) % pts.length], pts[i]);
    if (edge.length() > 1e-6) {
      u = edge.normalize();
      break;
    }
  }
  if (!u) u = Math.abs(normal.z) < 0.9 ? new THREE.Vector3(0, 0, 1) : new THREE.Vector3(1, 0, 0);
  let v = new THREE.Vector3().crossVectors(normal, u).normalize();
  if (v.lengthSq() < 1e-12) v = new THREE.Vector3(0, 1, 0);
  u = new THREE.Vector3().crossVectors(v, normal).normalize();
  return { pts, origin: pts[0], normal, u, v };
}

function offsetPanelPoint(point, offsetVector = null) {
  if (!offsetVector) return point;
  return [
    point[0] + offsetVector.x,
    point[1] + offsetVector.y,
    point[2] + offsetVector.z,
  ];
}

function panelReliefVector(panel, distance = 0.045) {
  const normal = new THREE.Vector3(...panel.normal).normalize();
  const centroid = new THREE.Vector3(...panel.centroid);
  const toCamera = new THREE.Vector3().subVectors(camera.position, centroid);
  if (normal.dot(toCamera) < 0) normal.multiplyScalar(-1);
  return normal.multiplyScalar(distance);
}

function makePanelOutline(panel, color, opacity = 0.35, renderOrder = 1, offsetVector = null) {
  const pos = [];
  for (let i = 0; i < panel.points.length; i++) {
    const a = offsetPanelPoint(panel.points[i], offsetVector);
    const b = offsetPanelPoint(panel.points[(i + 1) % panel.points.length], offsetVector);
    pos.push(...a, ...b);
  }
  const geom = new THREE.BufferGeometry();
  geom.setAttribute('position', new THREE.Float32BufferAttribute(pos, 3));
  const mat = new THREE.LineBasicMaterial({
    color,
    transparent: true,
    opacity,
    depthWrite: false,
    depthTest: false,
  });
  const line = new THREE.LineSegments(geom, mat);
  line.renderOrder = renderOrder;
  line.userData = { kind: 'panel-outline', panelId: panel.id };
  return line;
}

function panelVoidPanels(panel, panels = currentPanels) {
  if (!panel || panel.is_void) return [];
  return (Array.isArray(panels) ? panels : [])
    .filter(item => item.guid === panel.guid && item.is_void && !item.disabled);
}

function makePanelFill(panel, color, opacity = 0.18, offsetVector = null, renderOrder = 5, holes = []) {
  const basis = panelBasis(panel);
  if (offsetVector) {
    for (const p of basis.pts) p.add(offsetVector);
    basis.origin.add(offsetVector);
  }
  const project = (point) => {
    const p = Array.isArray(point) ? new THREE.Vector3(...point) : point.clone();
    if (offsetVector) p.add(offsetVector);
    return new THREE.Vector2(
      new THREE.Vector3().subVectors(p, basis.origin).dot(basis.u),
      new THREE.Vector3().subVectors(p, basis.origin).dot(basis.v),
    );
  };
  const contour = basis.pts.map(project);
  const holePanels = (holes || [])
    .filter(hole => Array.isArray(hole.points) && hole.points.length >= 3)
  const holeContours = holePanels.map(hole => hole.points.map(project));
  const triangles = THREE.ShapeUtils.triangulateShape(contour, holeContours);
  if (!triangles.length) return null;
  const allPoints = [
    ...basis.pts,
    ...holeContours.flatMap((hole, holeIndex) =>
      holePanels[holeIndex].points.map(point => {
        const p = new THREE.Vector3(...point);
        if (offsetVector) p.add(offsetVector);
        return p;
      })
    ),
  ];
  const pos = [];
  for (const tri of triangles) {
    for (const idx of tri) pos.push(...allPoints[idx].toArray());
  }
  const geom = new THREE.BufferGeometry();
  geom.setAttribute('position', new THREE.Float32BufferAttribute(pos, 3));
  geom.computeVertexNormals();
  const mat = new THREE.MeshBasicMaterial({
    color,
    transparent: true,
    opacity,
    side: THREE.DoubleSide,
    depthWrite: false,
    depthTest: false,
  });
  const mesh = new THREE.Mesh(geom, mat);
  mesh.renderOrder = renderOrder;
  return mesh;
}

function buildPanelOutlines(panels) {
  clearGroup(panelGroup);
  panelPickables.length = 0;
  for (const panel of panels) {
    if (panel.disabled) continue;
    const outline = makePanelOutline(panel, layerColor(panel.layer), 0.42, 1);
    panelGroup.add(outline);
    panelPickables.push(outline);
    const hit = makePanelFill(
      panel,
      new THREE.Color(0xffffff),
      0.0,
      null,
      0,
      panelVoidPanels(panel, panels),
    );
    if (hit) {
      hit.userData = { kind: 'panel-hit', panelId: panel.id };
      panelGroup.add(hit);
      panelPickables.push(hit);
    }
  }
  updateLoadDistributionPanelDisplay();
}

function loadDistributionPanelTargetPanels() {
  if (!currentLoadDistributionPanels.enabled) return [];
  if (Array.isArray(currentLoadDistributionPanels.panels)
      && currentLoadDistributionPanels.panels.length) {
    return currentLoadDistributionPanels.panels.filter(panel =>
      Array.isArray(panel.points) && panel.points.length >= 3
    );
  }
  const layers = new Set(['MUR_EXT', 'MUR_INT', 'PLANCHER', 'TOITURE', 'FERME']);
  return currentPanels.filter(panel =>
    !panel.disabled
    && Array.isArray(panel.points)
    && panel.points.length >= 3
    && layers.has(String(panel.layer || '').toUpperCase())
  );
}

function loadDistributionStructureCenter() {
  const points = [];
  for (const panel of currentPanels) {
    if (panel.disabled || panel.is_void || !Array.isArray(panel.points)) continue;
    for (const point of panel.points) points.push(new THREE.Vector3(...point));
  }
  if (!points.length) return new THREE.Vector3();
  const box = new THREE.Box3().setFromPoints(points);
  return box.getCenter(new THREE.Vector3());
}

function loadDistributionPanelIsWind(panel) {
  if (typeof panel?.wind_enabled === 'boolean') return panel.wind_enabled;
  const layer = String(panel?.source_layer || panel?.layer || '').toUpperCase();
  return layer === 'MUR_EXT' || layer === 'TOITURE';
}

function loadDistributionExteriorNormal(panel) {
  const normal = new THREE.Vector3(...(panel.normal || [0, 0, 1])).normalize();
  const layer = String(panel?.source_layer || panel?.layer || '').toUpperCase();
  if (layer === 'TOITURE') {
    if (normal.z < 0) normal.multiplyScalar(-1);
    return normal;
  }
  if (layer === 'MUR_EXT') {
    const center = loadDistributionStructureCenter();
    const centroid = new THREE.Vector3(...(panel.centroid || [0, 0, 0]));
    const outward = new THREE.Vector3().subVectors(centroid, center);
    outward.z = 0;
    const testNormal = normal.clone();
    testNormal.z = 0;
    if (outward.lengthSq() > 1e-10 && testNormal.lengthSq() > 1e-10 && testNormal.dot(outward) < 0) {
      normal.multiplyScalar(-1);
    }
  }
  return normal;
}

function makeLoadPanelNormalGlyph(panel, offsetVector) {
  const origin = new THREE.Vector3(...(panel.centroid || [0, 0, 0])).add(offsetVector);
  const normal = loadDistributionExteriorNormal(panel);
  const length = 0.28;
  const right = Math.abs(normal.z) < 0.9
    ? new THREE.Vector3(0, 0, 1).cross(normal).normalize()
    : new THREE.Vector3(1, 0, 0).cross(normal).normalize();
  const tip = origin.clone().addScaledVector(normal, length);
  const wingA = tip.clone().addScaledVector(normal, -length * 0.24).addScaledVector(right, length * 0.12);
  const wingB = tip.clone().addScaledVector(normal, -length * 0.24).addScaledVector(right, -length * 0.12);
  const geom = new THREE.BufferGeometry();
  geom.setAttribute('position', new THREE.Float32BufferAttribute([
    ...origin.toArray(), ...tip.toArray(),
    ...tip.toArray(), ...wingA.toArray(),
    ...tip.toArray(), ...wingB.toArray(),
  ], 3));
  const mat = new THREE.LineBasicMaterial({
    color: 0x9ffcff,
    transparent: true,
    opacity: 0.95,
    depthWrite: false,
    depthTest: false,
  });
  const glyph = new THREE.LineSegments(geom, mat);
  glyph.renderOrder = 10;
  glyph.userData = { kind: 'load-panel-wind-normal', panelId: panel.id };
  return glyph;
}

function normalizedPanelVector(panel, keys, normal = null) {
  for (const key of keys) {
    const value = panel?.[key];
    if (!Array.isArray(value) || value.length < 3) continue;
    const vector = new THREE.Vector3(
      Number(value[0]) || 0,
      Number(value[1]) || 0,
      Number(value[2]) || 0,
    );
    if (normal) vector.addScaledVector(normal, -vector.dot(normal));
    if (vector.lengthSq() > 1e-10) return vector.normalize();
  }
  return null;
}

function panelProjectedSpan(points, axis) {
  let min = Infinity;
  let max = -Infinity;
  for (const point of points) {
    const value = point.dot(axis);
    min = Math.min(min, value);
    max = Math.max(max, value);
  }
  return Number.isFinite(min) && Number.isFinite(max) ? Math.max(0, max - min) : 0;
}

function makeLoadPanelDistributionGlyph(panel, offsetVector) {
  const basis = panelBasis(panel);
  const direction = normalizedPanelVector(
    panel,
    ['distribution_direction', 'lcs_x'],
    basis.normal,
  );
  if (!direction) return null;
  let purlin = normalizedPanelVector(panel, ['purlin_direction'], basis.normal);
  if (!purlin || Math.abs(purlin.dot(direction)) > 0.92) {
    purlin = new THREE.Vector3().crossVectors(basis.normal, direction);
    if (purlin.lengthSq() < 1e-10) purlin = basis.u.clone();
    purlin.normalize();
  }

  const points = panel.points.map(point => new THREE.Vector3(...point));
  const spanDirection = panelProjectedSpan(points, direction);
  const spanPurlin = panelProjectedSpan(points, purlin);

  const origin = new THREE.Vector3(...(panel.centroid || [0, 0, 0])).add(offsetVector);
  const distributionTo = String(panel?.distribution_to || '').trim().toLowerCase();
  const twoWay = distributionTo === 'two way';
  const oneWayY = distributionTo === 'one way - y'
    || distributionTo === 'one way y'
    || (distributionTo.includes('one way') && distributionTo.includes('y'));
  const pos = [];

  function pushSegment(a, b) {
    pos.push(...a.toArray(), ...b.toArray());
  }

  function addArrowSet(axis, crossAxis, axisSpan, crossSpan) {
    if (axisSpan < 0.08) return;
    const arrowLength = Math.min(
      Math.max(axisSpan * 0.72, 0.08),
      Math.max(0.18, Math.min(0.95, axisSpan * 0.34)),
    );
    const wing = Math.min(0.16, Math.max(0.045, arrowLength * 0.18));
    const laneFactors = !twoWay && crossSpan > 1.2 ? [-0.28, 0, 0.28] : [0];
    for (const factor of laneFactors) {
      const center = origin.clone().addScaledVector(crossAxis, crossSpan * factor);
      const start = center.clone().addScaledVector(axis, -arrowLength * 0.5);
      const end = center.clone().addScaledVector(axis, arrowLength * 0.5);
      const endWingBase = end.clone().addScaledVector(axis, -wing);
      const startWingBase = start.clone().addScaledVector(axis, wing);
      pushSegment(start, end);
      pushSegment(end, endWingBase.clone().addScaledVector(crossAxis, wing * 0.55));
      pushSegment(end, endWingBase.clone().addScaledVector(crossAxis, -wing * 0.55));
      pushSegment(start, startWingBase.clone().addScaledVector(crossAxis, wing * 0.55));
      pushSegment(start, startWingBase.clone().addScaledVector(crossAxis, -wing * 0.55));
    }
  }

  if (oneWayY) {
    addArrowSet(purlin, direction, spanPurlin, spanDirection);
  } else {
    addArrowSet(direction, purlin, spanDirection, spanPurlin);
  }
  if (twoWay) {
    addArrowSet(purlin, direction, spanPurlin, spanDirection);
  }
  if (!pos.length) return null;

  const geom = new THREE.BufferGeometry();
  geom.setAttribute('position', new THREE.Float32BufferAttribute(pos, 3));
  const mat = new THREE.LineBasicMaterial({
    color: 0xffd447,
    transparent: true,
    opacity: 0.98,
    depthWrite: false,
    depthTest: false,
  });
  const glyph = new THREE.LineSegments(geom, mat);
  glyph.renderOrder = 11;
  glyph.userData = { kind: 'load-panel-distribution-direction', panelId: panel.id };
  return glyph;
}

function updateLoadDistributionPanelDisplay() {
  clearGroup(loadPanelGroup);
  const visible = !toggleLoadPanels || toggleLoadPanels.checked;
  loadPanelGroup.visible = visible;
  updateLoadPanelCountLabel(currentLoadDistributionPanels.enabled ? currentLoadDistributionPanels.count : 0);
  if (!visible || !currentLoadDistributionPanels.enabled) return;
  for (const panel of loadDistributionPanelTargetPanels()) {
    const isWindPanel = loadDistributionPanelIsWind(panel);
    const offset = isWindPanel
      ? loadDistributionExteriorNormal(panel).multiplyScalar(0.065)
      : panelReliefVector(panel, 0.065);
    const fill = makePanelFill(panel, 0x28d6c9, 0.16, offset, 8);
    if (fill) {
      fill.userData = { kind: 'load-panel-fill', panelId: panel.id };
      loadPanelGroup.add(fill);
    }
    const outline = makePanelOutline(panel, 0x58fff0, 0.95, 9, offset);
    outline.userData = { kind: 'load-panel-outline', panelId: panel.id };
    loadPanelGroup.add(outline);
    const distributionGlyph = makeLoadPanelDistributionGlyph(panel, offset);
    if (distributionGlyph) {
      loadPanelGroup.add(distributionGlyph);
    }
    if (isWindPanel) {
      loadPanelGroup.add(makeLoadPanelNormalGlyph(panel, offset));
    }
  }
}

function beamLocalAxes(beam) {
  const p1 = beamPoint(beam, 'p1');
  const p2 = beamPoint(beam, 'p2');
  const x = new THREE.Vector3().subVectors(p2, p1).normalize();
  let y = new THREE.Vector3(...(beam.lcs_y || [0, 1, 0]));
  y.addScaledVector(x, -y.dot(x));
  if (y.lengthSq() < 1e-10) y = Math.abs(x.z) < 0.9 ? new THREE.Vector3(0, 0, 1) : new THREE.Vector3(0, 1, 0);
  y.normalize();
  let z = new THREE.Vector3().crossVectors(x, y).normalize();
  const normal = new THREE.Vector3(...(beam.normal || [0, 0, 1])).normalize();
  if (z.dot(normal) < 0) z.multiplyScalar(-1);
  return { x, y, z };
}

function profileDims(beam) {
  const dims = beam.profile_dims || {};
  return {
    H: Math.max(Number(dims.H || 89) / 1000, 0.02),
    B: Math.max(Number(dims.B || 51) / 1000, 0.015),
    lip: Math.max(Number(dims.lip || 16) / 1000, 0.004),
  };
}

function addSegmentPoints(out, origin, yAxis, zAxis, a, b) {
  out.push(
    ...origin.clone().addScaledVector(yAxis, a[0]).addScaledVector(zAxis, a[1]).toArray(),
    ...origin.clone().addScaledVector(yAxis, b[0]).addScaledVector(zAxis, b[1]).toArray(),
  );
}

function makeProfileGlyph(beam, focused = false) {
  const p1 = beamPoint(beam, 'p1');
  const p2 = beamPoint(beam, 'p2');
  const origin = new THREE.Vector3().addVectors(p1, p2).multiplyScalar(0.5);
  const { y, z } = beamLocalAxes(beam);
  const dims = profileDims(beam);
  const scale = focused ? 2.2 : 1.55;
  const H = dims.H * scale;
  const B = dims.B * scale;
  const lip = Math.min(dims.lip * scale, H * 0.35);

  const cPos = [];
  // Centerline of the C profile. The open side points along local +Y.
  addSegmentPoints(cPos, origin, y, z, [0, -H / 2], [0, H / 2]);
  addSegmentPoints(cPos, origin, y, z, [0, H / 2], [B, H / 2]);
  addSegmentPoints(cPos, origin, y, z, [B, H / 2], [B, H / 2 - lip]);
  addSegmentPoints(cPos, origin, y, z, [0, -H / 2], [B, -H / 2]);
  addSegmentPoints(cPos, origin, y, z, [B, -H / 2], [B, -H / 2 + lip]);

  const group = new THREE.Group();
  const cGeom = new THREE.BufferGeometry();
  cGeom.setAttribute('position', new THREE.Float32BufferAttribute(cPos, 3));
  const cMat = new THREE.LineBasicMaterial({
    color: focused ? 0xffffff : 0xd8dde6,
    transparent: true,
    opacity: focused ? 1.0 : 0.72,
    depthWrite: false,
    depthTest: false,
  });
  const cLines = new THREE.LineSegments(cGeom, cMat);
  cLines.renderOrder = focused ? 13 : 6;
  group.add(cLines);

  const arrowPos = [];
  addSegmentPoints(arrowPos, origin, y, z, [B * 0.15, 0], [B * 1.35, 0]);
  addSegmentPoints(arrowPos, origin, y, z, [B * 1.35, 0], [B * 1.08, H * 0.10]);
  addSegmentPoints(arrowPos, origin, y, z, [B * 1.35, 0], [B * 1.08, -H * 0.10]);
  const arrowGeom = new THREE.BufferGeometry();
  arrowGeom.setAttribute('position', new THREE.Float32BufferAttribute(arrowPos, 3));
  const arrowMat = new THREE.LineBasicMaterial({
    color: 0xffd966,
    transparent: true,
    opacity: focused ? 1.0 : 0.82,
    depthWrite: false,
    depthTest: false,
  });
  const arrow = new THREE.LineSegments(arrowGeom, arrowMat);
  arrow.renderOrder = focused ? 14 : 7;
  group.add(arrow);

  group.userData = { kind: 'profile-glyph', beamName: beam.name };
  return group;
}

function beamMatchesSelection(beam, selectedSet) {
  if (selectedBeamNames.includes(beam.name)) return true;
  if (!selectedSet.size) return false;
  return (beam.panel_ids || []).some(id => selectedSet.has(id));
}

function buildProfileGlyphs() {
  clearGroup(profileGroup);
  if (!toggleProfiles || !toggleProfiles.checked) return;
  const selectedSet = new Set(selectedPanelIds);
  const hasFocus = Boolean(selectedBeamList().length || selectedSet.size);
  for (const beam of currentBeams) {
    const focused = beamMatchesSelection(beam, selectedSet);
    if (hasFocus && !focused) continue;
    profileGroup.add(makeProfileGlyph(beam, focused));
  }
}

function showSelectionHighlight(panelIds = [], beamSelection = null) {
  clearGroup(highlightGroup);
  const uniqueIds = [...new Set(panelIds)].filter(id => panelsById.has(id));
  for (const panelId of uniqueIds) {
    const panel = panelsById.get(panelId);
    const relief = panelReliefVector(panel);
    const color = uniqueIds.length > 1 ? layerColor(panel.layer) : new THREE.Color(0xffd966);
    const fill = makePanelFill(
      panel,
      color,
      uniqueIds.length > 1 ? 0.16 : 0.32,
      relief,
      7,
      panelVoidPanels(panel),
    );
    if (fill) highlightGroup.add(fill);
    highlightGroup.add(makePanelOutline(panel, new THREE.Color(0xffffff), 0.98, 8, relief));
    highlightGroup.add(makePanelOutline(panel, new THREE.Color(0xffd966), 0.85, 9, relief.clone().multiplyScalar(1.4)));
  }
  const beams = Array.isArray(beamSelection)
    ? beamSelection.filter(Boolean)
    : (beamSelection ? [beamSelection] : []);
  for (const beam of beams) {
    const p1 = beamPoint(beam, 'p1');
    const p2 = beamPoint(beam, 'p2');
    const axis = new THREE.Vector3().subVectors(p2, p1);
    const length = axis.length();
    if (length > 1e-6) {
      const direction = axis.clone().normalize();
      const baseRadius = Math.min(0.09, Math.max(0.035, length * 0.012));
      const up = new THREE.Vector3(0, 1, 0);

      const makeMarkerCylinder = (radius, color, opacity, order) => {
        const geom = new THREE.CylinderGeometry(radius, radius, 1, 16, 1, true);
        geom.translate(0, 0.5, 0);
        const mat = new THREE.MeshBasicMaterial({
          color,
          transparent: true,
          opacity,
          depthTest: false,
          depthWrite: false,
        });
        const marker = new THREE.Mesh(geom, mat);
        marker.position.copy(p1);
        marker.scale.set(1, length, 1);
        marker.quaternion.setFromUnitVectors(up, direction);
        marker.renderOrder = order;
        highlightGroup.add(marker);
      };

      makeMarkerCylinder(baseRadius * 1.55, 0x35d6ff, 0.34, 28);
      makeMarkerCylinder(baseRadius, 0xfff27a, 0.96, 29);

      for (const point of [p1, p2]) {
        const endGeom = new THREE.SphereGeometry(baseRadius * 2.0, 18, 12);
        const endMat = new THREE.MeshBasicMaterial({
          color: 0xffffff,
          transparent: true,
          opacity: 0.98,
          depthTest: false,
          depthWrite: false,
        });
        const marker = new THREE.Mesh(endGeom, endMat);
        marker.position.copy(point);
        marker.renderOrder = 30;
        highlightGroup.add(marker);
      }
    }
  }
}

function vectorText(values, precision = 3) {
  return values.map(v => Number(v).toFixed(precision)).join(', ');
}

function formatLength(meters) {
  return `${meters.toFixed(2)} m`;
}

function formatArea(area) {
  return `${area.toFixed(2)} m2`;
}

// ---------------------------------------------------------------------------
// UI bindings
// ---------------------------------------------------------------------------

const fileInput = document.getElementById('file-input');
const fileInfo = document.getElementById('file-info');
const statusEl = document.getElementById('status');
const exportBtn = document.getElementById('export-btn');
const overlay = document.getElementById('overlay-empty');
const toggleIfc = document.getElementById('toggle-ifc');
const toggleBeams = document.getElementById('toggle-beams');
const togglePanels = document.getElementById('toggle-panels');
const toggleProfiles = document.getElementById('toggle-profiles');
const toggleReleases = document.getElementById('toggle-releases');
const toggleSupports = document.getElementById('toggle-supports');
const toggleLoadPanels = document.getElementById('toggle-load-panels');
const sectionsEl = document.getElementById('sections');
const inspectionCard = document.getElementById('inspection-card');
const panelSummaryEl = document.getElementById('panel-summary');
const panelSelectedEl = document.getElementById('panel-selected');
const panelListEl = document.getElementById('panel-list');
const interfaceModeBtn = document.getElementById('interface-mode-btn');
const clearSelectionBtn = document.getElementById('clear-selection-btn');
const beamDoubleToggleBtn = document.getElementById('beam-double-toggle-btn');
const beamDoublingStatusEl = document.getElementById('beam-doubling-status');
const interfaceResultEl = document.getElementById('interface-result');
const validateInterfaceBtn = document.getElementById('validate-interface-btn');
const validatedInterfacesEl = document.getElementById('validated-interfaces');
const sciaCard = document.getElementById('scia-card');
const sciaPathInput = document.getElementById('scia-path');
const sciaEsaPathInput = document.getElementById('scia-esa-path');
const sciaBrowseBtn = document.getElementById('scia-browse-btn');
const sciaEsaBrowseBtn = document.getElementById('scia-esa-browse-btn');
const sciaProbeBtn = document.getElementById('scia-probe-btn');
const sciaPushBtn = document.getElementById('scia-push-btn');
const sciaUpdateExportBtn = document.getElementById('scia-update-export-btn');
const localExportBtn = document.getElementById('local-export-btn');
const sciaResultEl = document.getElementById('scia-result');
const panelGeneratorCard = document.getElementById('panel-generator-card');
const panelFramingEnabledInput = document.getElementById('panel-framing-enabled');
const panelFramingSpacingInput = document.getElementById('panel-framing-spacing');
const panelFramingDirectionSelect = document.getElementById('panel-framing-direction');
const panelFramingMidrailInput = document.getElementById('panel-framing-midrail');
const panelFramingLayerInputs = Array.from(document.querySelectorAll('.panel-framing-layer'));
const panelFramingApplyBtn = document.getElementById('panel-framing-apply-btn');
const panelFramingApplyLayersBtn = document.getElementById('panel-framing-apply-layers-btn');
const panelFramingRotateSelectedBtn = document.getElementById('panel-framing-rotate-selected-btn');
const panelFramingFlipCBtn = document.getElementById('panel-framing-flip-c-btn');
const panelFramingClearBtn = document.getElementById('panel-framing-clear-btn');
const panelFramingStatusEl = document.getElementById('panel-framing-status');
const panelFramingLayerRows = Array.from(document.querySelectorAll('.panel-layer-row'));
const openingHeaderApplyBtn = document.getElementById('opening-header-apply-btn');
const openingHeaderApplyAllBtn = document.getElementById('opening-header-apply-all-btn');
const openingHeaderRemoveBtn = document.getElementById('opening-header-remove-btn');
const openingHeaderClearBtn = document.getElementById('opening-header-clear-btn');
const openingHeaderStatusEl = document.getElementById('opening-header-status');
const murExtFootReleaseBtn = document.getElementById('mur-ext-foot-release-btn');
const loadDistributionPanelBtn = document.getElementById('load-distribution-panel-btn');
const loadPanelDirectionBtn = document.getElementById('load-panel-direction-btn');
const loadPanelWindToggleBtn = document.getElementById('load-panel-wind-toggle-btn');
const PANEL_FRAMING_LAYERS = ['MUR_EXT', 'MUR_INT', 'TOITURE', 'PLANCHER'];
const WALL_PANEL_LAYERS = ['MUR_EXT', 'MUR_INT'];
const WIND_PANEL_LAYERS = ['MUR_EXT', 'TOITURE'];
const LOAD_DISTRIBUTION_PANEL_LAYERS = ['MUR_EXT', 'MUR_INT', 'PLANCHER', 'TOITURE', 'FERME'];
const LOAD_PANEL_DIRECTION_LABELS = {
  x: 'X',
  y: 'Y',
  two_way: 'Deux directions',
};
const PANEL_DIRECTION_LABELS = {
  auto: { main: 'Rail bas', compact: 'Rail bas' },
  long: { main: 'Longueur panneau', compact: 'Longueur' },
  short: { main: 'Largeur panneau', compact: 'Largeur' },
};

const trussTypeSel = document.getElementById('truss-type');
const trussOrientationSel = document.getElementById('truss-orientation');
const trussInclineRow = document.getElementById('truss-incline-row');
const trussInclineInput = document.getElementById('truss-incline');
const trussLengthInput = document.getElementById('truss-length');
const trussHeightInput = document.getElementById('truss-height');
const trussBaysInput = document.getElementById('truss-bays');
const trussRotXInput = document.getElementById('truss-rot-x');
const trussRotYInput = document.getElementById('truss-rot-y');
const trussRotZInput = document.getElementById('truss-rot-z');
const trussProfileSelect = document.getElementById('truss-profile-select');
const trussExportChordsChk = document.getElementById('truss-export-chords');
const trussAddBtn = document.getElementById('truss-add-btn');
const trussClearBtn = document.getElementById('truss-clear-btn');
const trussListEl = document.getElementById('truss-list');
const trussExportListBtn = document.getElementById('truss-export-list-btn');
const trussStatusEl = document.getElementById('truss-status');

let trussList = [];
let trussEditingIndex = null;
let currentPanelFraming = null;
let currentOpeningHeaderDoubling = { enabled: false, opening_ids: [], count: 0, opening_count: 0, offset_mm: 40 };
let currentBeamDoubling = { enabled: false, beam_names: [], count: 0, offset_mm: 40 };
let currentMurExtFootReleases = { enabled: false, count: 0, supportCount: 0 };
let currentLoadDistributionPanels = {
  enabled: false,
  count: 0,
  windCount: 0,
  openingCount: 0,
  layers: [],
  panels: [],
  loadDirection: 'x',
  panelConfigs: [],
  windExcludedPanelIds: [],
};

async function populateTrussProfileSelect() {
  try {
    const resp = await fetch('/api/profiles');
    const data = await resp.json();
    const list = Array.isArray(data.profiles) ? data.profiles : [];
    trussProfileSelect.innerHTML = '';
    const preferredKey = list.find((p) =>
      /89.*51.*16.*1[\.,]?2/.test(p.designation || p.key || '')
    )?.key;
    for (const p of list) {
      const opt = document.createElement('option');
      opt.value = p.key;
      opt.textContent = p.designation || p.key;
      if (preferredKey ? p.key === preferredKey : p.designation.startsWith('C89'))
        opt.selected = true;
      trussProfileSelect.appendChild(opt);
    }
  } catch (e) {
    // Fallback: keep the select empty; backend will default to C89.
  }
}
populateTrussProfileSelect();

const trussGroup = new THREE.Group(); scene.add(trussGroup);

let currentSections = [];
let profileCatalog = [];
let currentPanels = [];
let currentBeams = [];
let currentSupports = [];
let currentLayerColors = {};
let panelsById = new Map();
let selectedPanelIds = [];
let selectedBeam = null;
let selectedBeamNames = [];
let interfaceMode = false;
let selectionMode = 'panel';   // 'panel' (default) or 'beam'
let panelCutTargetId = null;    // panel selected before picking the cut bar
const panelCutBtn = document.getElementById('panel-cut-btn');
function setPanelCutButtonEnabled() {
  if (!panelCutBtn) return;
  if (panelCutTargetId) {
    const panel = panelsById.get(panelCutTargetId);
    const beam = selectedBeamList()[0];
    panelCutBtn.disabled = !panel || !beam;
    panelCutBtn.textContent = 'Valider coupe';
    panelCutBtn.classList.toggle('active', !!panel);
    return;
  }
  const hasPanel = selectedPanelIds.length === 1;
  panelCutBtn.disabled = !hasPanel;
  panelCutBtn.textContent = 'Couper panneau';
  panelCutBtn.classList.remove('active');
}
if (panelCutBtn) {
  panelCutBtn.addEventListener('click', () => {
    if (panelCutTargetId) {
      const beam = selectedBeamList()[0];
      if (!beam) {
        setStatus('Selectionne la barre de coupe puis valide.', 'error');
        setPanelCutButtonEnabled();
        return;
      }
      postPanelCut(panelCutTargetId, beam.name);
      return;
    }
    if (selectedPanelIds.length !== 1) return;
    panelCutTargetId = selectedPanelIds[0];
    clearSelectedBeams();
    setSelectionMode('beam');
    setStatus('Coupe : selectionne la barre qui traverse le panneau, puis clique Valider coupe.');
    setPanelCutButtonEnabled();
  });
}
async function postPanelCut(panelId, beamName) {
  try {
    const resp = await fetch('/api/panels/split', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ panel_id: panelId, beam_name: beamName }),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || !data.ok) {
      throw new Error(data.error || 'Coupe panneau impossible');
    }
    currentBeams = data.beams || currentBeams;
    currentSupports = data.supports || currentSupports;
    currentPanels = data.panels || [];
    if (data.sections) renderSections(data.sections, data.profiles || profileCatalog);
    buildBeams(currentBeams, currentLayerColors);
    buildPanelOutlines(currentPanels);
    renderPanelInspector(currentPanels);
    if (data.panel_framing) populatePanelFramingForm(data.panel_framing);
    setOpeningHeaderDoublingState(data.opening_header_doubling || currentOpeningHeaderDoubling);
    setBeamDoublingState(data.beam_doubling || currentBeamDoubling);
    setMurExtFootReleaseState(data.mur_ext_foot_releases || currentMurExtFootReleases);
    setLoadDistributionPanelState(data.load_distribution_panels || currentLoadDistributionPanels);
    buildProfileGlyphs();
    selectedPanelIds = data.new_panel_ids ? [data.new_panel_ids[0]] : [];
    clearSelectedBeams();
    setSelectionMode('panel');
    renderSelection();
    setStatus(`Panneau scinde en 2 : ${(data.new_panel_ids || []).join(', ')}`, 'ok');
  } catch (e) {
    setStatus(`Erreur coupe : ${e.message}`, 'error');
  } finally {
    panelCutTargetId = null;
    setPanelCutButtonEnabled();
  }
}
const selectionModePanelBtn = document.getElementById('selection-mode-panel-btn');
const selectionModeBeamBtn = document.getElementById('selection-mode-beam-btn');

function selectedBeamList() {
  const names = selectedBeamNames.length
    ? selectedBeamNames
    : (selectedBeam ? [selectedBeam.name] : []);
  const byName = new Map(currentBeams.map(beam => [beam.name, beam]));
  return [...new Set(names)].map(name => byName.get(name)).filter(Boolean);
}

function setSelectedBeams(beams, focusedBeam = null) {
  const list = Array.isArray(beams) ? beams.filter(Boolean) : [];
  selectedBeamNames = [...new Set(list.map(beam => beam.name).filter(Boolean))];
  selectedBeam = focusedBeam || list[list.length - 1] || null;
}

function clearSelectedBeams() {
  selectedBeam = null;
  selectedBeamNames = [];
}

function setSelectionMode(mode) {
  const nextMode = (mode === 'beam') ? 'beam' : 'panel';
  if (nextMode === 'beam') {
    selectedPanelIds = [];
    interfaceMode = false;
    lastInterfaceCandidate = null;
    clearGroup(interfaceGroup);
  } else {
    panelCutTargetId = null;
    clearSelectedBeams();
  }
  selectionMode = nextMode;
  if (selectionModePanelBtn) selectionModePanelBtn.classList.toggle('active', selectionMode === 'panel');
  if (selectionModeBeamBtn) selectionModeBeamBtn.classList.toggle('active', selectionMode === 'beam');
  renderSelection();
}
if (selectionModePanelBtn) {
  selectionModePanelBtn.addEventListener('click', () => setSelectionMode('panel'));
}
if (selectionModeBeamBtn) {
  selectionModeBeamBtn.addEventListener('click', () => setSelectionMode('beam'));
}
let lastInterfaceCandidate = null;
let interfaceActionInProgress = false;
let validatedInterfaces = [];

function setStatus(text, kind = '') {
  statusEl.textContent = text || '';
  statusEl.className = `muted small ${kind}`;
}

function setSciaResult(text, kind = '') {
  if (!sciaResultEl) return;
  sciaResultEl.textContent = text || '';
  sciaResultEl.className = `interface-result muted ${kind}`;
}

function renderSections(sections, profiles = profileCatalog) {
  currentSections = Array.isArray(sections) ? sections : [];
  profileCatalog = Array.isArray(profiles) ? profiles : [];
  sectionsEl.innerHTML = '';
  for (const section of currentSections) {
    const row = document.createElement('div');
    row.className = 'section-row';

    const meta = document.createElement('div');
    meta.className = 'section-meta';

    const profile = document.createElement('div');
    profile.className = 'section-profile';
    profile.textContent = section.profile;

    const details = document.createElement('div');
    details.className = 'section-details';
    const layers = Array.isArray(section.layers) && section.layers.length
      ? section.layers.join(', ')
      : 'Aucun calque';
    details.textContent = `${layers} · ${section.member_count || 0} barres`;

    meta.appendChild(profile);
    meta.appendChild(details);

    const select = document.createElement('select');
    select.className = 'profile-select';
    select.dataset.section = section.section || section.name;
    select.setAttribute('aria-label', `Profil ${section.profile}`);

    if (!section.profile_key) {
      const option = document.createElement('option');
      option.value = '';
      option.textContent = section.designation || section.profile;
      option.selected = true;
      option.disabled = true;
      select.appendChild(option);
    }

    for (const candidate of profileCatalog) {
      const option = document.createElement('option');
      option.value = candidate.key;
      option.textContent = candidate.designation;
      option.selected = candidate.key === section.profile_key;
      select.appendChild(option);
    }

    row.appendChild(meta);
    row.appendChild(select);
    sectionsEl.appendChild(row);
  }
  document.getElementById('sections-card').classList.remove('hidden');
}

function setPanelFramingStatus(message, cls = '') {
  if (!panelFramingStatusEl) return;
  panelFramingStatusEl.textContent = message || '';
  panelFramingStatusEl.className = 'muted small' + (cls ? ` ${cls}` : '');
}

function setMurExtFootReleaseState(settings = {}) {
  currentMurExtFootReleases = {
    enabled: !!settings.enabled,
    count: Number.isFinite(Number(settings.count)) ? Number(settings.count) : 0,
    supportCount: Number.isFinite(Number(settings.support_count)) ? Number(settings.support_count) : 0,
  };
  if (!murExtFootReleaseBtn) return;
  const { enabled, count, supportCount } = currentMurExtFootReleases;
  murExtFootReleaseBtn.classList.toggle('active', enabled);
  murExtFootReleaseBtn.textContent = enabled
    ? `Appuis bas + rotules haut (${supportCount}/${count})`
    : 'Appuis bas + rotules haut';
  murExtFootReleaseBtn.title = enabled
    ? 'Retirer les appuis bas et les rotules haut des verticaux MUR_EXT'
    : 'Generer les appuis rotules en bas et les rotules en haut des verticaux MUR_EXT';
}

function normalizedIdList(value) {
  if (typeof value === 'string') return value.trim() ? [value.trim()] : [];
  if (!Array.isArray(value)) return [];
  return [...new Set(value.map(item => String(item || '').trim()).filter(Boolean))];
}

function normalizeLoadPanelDirection(value, fallback = 'x') {
  const raw = String(value || '').trim().toLowerCase().replace(/[\s-]+/g, '_');
  if (raw === 'y' || raw === 'one_way_y' || raw === 'oneway_y') return 'y';
  if (raw === 'two_way' || raw === 'both' || raw === 'deux' || raw === 'deux_directions' || raw === '2') return 'two_way';
  if (raw === 'x' || raw === 'one_way_x' || raw === 'oneway_x') return 'x';
  return fallback === 'y' || fallback === 'two_way' ? fallback : 'x';
}

function normalizeLoadPanelDirectionConfigs(value) {
  const list = Array.isArray(value) ? value : (value && typeof value === 'object' ? [value] : []);
  const seen = new Set();
  const configs = [];
  for (const item of list) {
    if (!item || typeof item !== 'object') continue;
    const panelId = String(item.panel_id || item.id || '').trim();
    if (!panelId || seen.has(panelId)) continue;
    configs.push({
      panel_id: panelId,
      load_direction: normalizeLoadPanelDirection(item.load_direction || item.direction, 'x'),
    });
    seen.add(panelId);
  }
  return configs;
}

function loadPanelDirectionConfigMap(settings = currentLoadDistributionPanels) {
  return new Map((settings.panelConfigs || []).map(item => [item.panel_id, item]));
}

function loadPanelDirectionForPanel(panelId, settings = currentLoadDistributionPanels) {
  const id = String(panelId || '').trim();
  if (!id) return normalizeLoadPanelDirection(settings.loadDirection, 'x');
  const config = loadPanelDirectionConfigMap(settings).get(id);
  return normalizeLoadPanelDirection(config?.load_direction, normalizeLoadPanelDirection(settings.loadDirection, 'x'));
}

function loadPanelDirectionEligible(panel) {
  return panel && !panel.disabled && !panel.is_void && panel.ring_index === 0
    && LOAD_DISTRIBUTION_PANEL_LAYERS.includes(String(panel.layer || '').toUpperCase());
}

function selectedLoadDirectionPanel() {
  if (selectedPanelIds.length !== 1) return null;
  const panel = panelsById.get(selectedPanelIds[0]);
  return loadPanelDirectionEligible(panel) ? panel : null;
}

function setLoadPanelDirectionConfig(panelId, direction) {
  const id = String(panelId || '').trim();
  if (!id) return currentLoadDistributionPanels.panelConfigs || [];
  const nextDirection = normalizeLoadPanelDirection(direction, 'x');
  const configs = (currentLoadDistributionPanels.panelConfigs || [])
    .filter(item => item.panel_id !== id);
  if (nextDirection !== 'x') {
    configs.push({ panel_id: id, load_direction: nextDirection });
  }
  return configs;
}

function loadDistributionPanelSettingsPayload(enabled = currentLoadDistributionPanels.enabled) {
  return {
    enabled,
    load_direction: 'x',
    panel_configs: currentLoadDistributionPanels.panelConfigs || [],
    wind_excluded_panel_ids: currentLoadDistributionPanels.windExcludedPanelIds || [],
  };
}

function updateLoadPanelDirectionButton() {
  if (!loadPanelDirectionBtn) return;
  const panel = selectedLoadDirectionPanel();
  const value = panel ? loadPanelDirectionForPanel(panel.id) : 'x';
  loadPanelDirectionBtn.disabled = !panel;
  loadPanelDirectionBtn.textContent = panel
    ? `Direction ${panel.display} : ${LOAD_PANEL_DIRECTION_LABELS[value]}`
    : 'Direction panneau : X';
  loadPanelDirectionBtn.classList.toggle('active', !!panel && value !== 'x');
  loadPanelDirectionBtn.title = panel
    ? 'Change uniquement Direction porteuse pour le panneau selectionne'
    : 'Selectionne un panneau MUR_EXT, MUR_INT, PLANCHER, TOITURE ou FERME';
}

function nextLoadPanelDirection(value) {
  const current = normalizeLoadPanelDirection(value, 'x');
  if (current === 'x') return 'y';
  if (current === 'y') return 'two_way';
  return 'x';
}

function setLoadDistributionPanelState(settings = {}) {
  currentLoadDistributionPanels = {
    enabled: !!settings.enabled,
    count: Number.isFinite(Number(settings.count)) ? Number(settings.count) : 0,
    windCount: Number.isFinite(Number(settings.wind_count)) ? Number(settings.wind_count) : 0,
    openingCount: Number.isFinite(Number(settings.opening_count)) ? Number(settings.opening_count) : 0,
    layers: Array.isArray(settings.layers) ? settings.layers : [],
    panels: Array.isArray(settings.panels) ? settings.panels : [],
    loadDirection: normalizeLoadPanelDirection(settings.load_direction || settings.distribution_direction, 'x'),
    panelConfigs: normalizeLoadPanelDirectionConfigs(settings.panel_configs || settings.panel_directions),
    windExcludedPanelIds: normalizedIdList(settings.wind_excluded_panel_ids || settings.excluded_wind_panel_ids),
  };
  if (!loadDistributionPanelBtn) return;
  const { enabled, count } = currentLoadDistributionPanels;
  const excludedCount = currentLoadDistributionPanels.windExcludedPanelIds.length;
  loadDistributionPanelBtn.classList.toggle('active', enabled);
  loadDistributionPanelBtn.textContent = enabled
    ? `Panneaux charges (${count})`
    : 'Panneaux charges';
  loadDistributionPanelBtn.title = enabled
    ? `Retirer les panneaux SAF de repartition des charges (${currentLoadDistributionPanels.windCount} vent exterieur, ${currentLoadDistributionPanels.openingCount} ouvertures bidirectionnelles, ${excludedCount} sans vent)`
    : 'Generer les panneaux SAF de repartition des charges en aire tributaire';
  if (toggleLoadPanels?.parentElement) {
    toggleLoadPanels.parentElement.title = `${currentLoadDistributionPanels.windCount} panneaux MUR_EXT/TOITURE orientes exterieur pour le vent, ${currentLoadDistributionPanels.openingCount} ouvertures en Two way, ${excludedCount} panneaux exclus du vent`;
  }
  updateLoadDistributionPanelDisplay();
  updateLoadPanelDirectionButton();
  updateLoadPanelWindControls();
}

async function toggleLoadDistributionPanels() {
  if (!loadDistributionPanelBtn) return;
  const enabled = !currentLoadDistributionPanels.enabled;
  loadDistributionPanelBtn.disabled = true;
  setPanelFramingStatus(enabled ? 'Generation panneaux de charges SAF...' : 'Suppression panneaux de charges SAF...');
  try {
    const resp = await fetch('/api/load-distribution-panels', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(loadDistributionPanelSettingsPayload(enabled)),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || !data.ok) {
      throw new Error(data.error || 'Generation panneaux de charges impossible');
    }
    setLoadDistributionPanelState(data.settings || { enabled, count: 0 });
    setPanelFramingStatus(
      enabled
        ? `${currentLoadDistributionPanels.count} panneaux de charges SAF generes, dont ${currentLoadDistributionPanels.openingCount} ouvertures bidirectionnelles.`
        : 'Panneaux de charges SAF retires.',
      'ok',
    );
  } catch (error) {
    setPanelFramingStatus(error.message || 'Generation panneaux de charges impossible', 'error');
  } finally {
    loadDistributionPanelBtn.disabled = false;
  }
}

async function toggleLoadPanelDirection() {
  if (!loadPanelDirectionBtn) return;
  const panel = selectedLoadDirectionPanel();
  if (!panel) {
    setPanelFramingStatus('Selectionne un panneau avant de changer sa direction porteuse.', 'error');
    updateLoadPanelDirectionButton();
    return;
  }
  const previousConfigs = currentLoadDistributionPanels.panelConfigs || [];
  const nextDirection = nextLoadPanelDirection(loadPanelDirectionForPanel(panel.id));
  currentLoadDistributionPanels.panelConfigs = setLoadPanelDirectionConfig(panel.id, nextDirection);
  loadPanelDirectionBtn.disabled = true;
  setPanelFramingStatus(`Mise a jour direction ${panel.display} ${LOAD_PANEL_DIRECTION_LABELS[nextDirection]}...`);
  try {
    const resp = await fetch('/api/load-distribution-panels', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(loadDistributionPanelSettingsPayload(currentLoadDistributionPanels.enabled)),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || !data.ok) {
      throw new Error(data.error || 'Modification direction porteuse impossible');
    }
    setLoadDistributionPanelState(data.settings || {
      enabled: currentLoadDistributionPanels.enabled,
      load_direction: 'x',
      panel_configs: currentLoadDistributionPanels.panelConfigs,
    });
    renderSelection();
    setPanelFramingStatus(
      `Direction ${panel.display} : ${LOAD_PANEL_DIRECTION_LABELS[nextDirection]}.`,
      'ok',
    );
  } catch (error) {
    currentLoadDistributionPanels.panelConfigs = previousConfigs;
    setPanelFramingStatus(error.message || 'Modification direction porteuse impossible', 'error');
    updateLoadPanelDirectionButton();
  } finally {
    loadPanelDirectionBtn.disabled = false;
  }
}

function loadPanelWindParentId(panelId) {
  const raw = String(panelId || '').trim();
  if (!raw.includes(':')) return raw;
  return `${raw.slice(0, raw.lastIndexOf(':'))}:0`;
}

function loadPanelWindEligible(panel) {
  return panel && !panel.disabled
    && WIND_PANEL_LAYERS.includes(String(panel.layer || '').toUpperCase());
}

function selectedLoadWindPanel() {
  if (selectedPanelIds.length !== 1) return null;
  const panel = panelsById.get(selectedPanelIds[0]);
  return loadPanelWindEligible(panel) ? panel : null;
}

function loadPanelWindExcluded(panelId) {
  const excluded = new Set(currentLoadDistributionPanels.windExcludedPanelIds || []);
  const id = String(panelId || '').trim();
  if (!id) return false;
  return excluded.has(id) || excluded.has(loadPanelWindParentId(id));
}

function updateLoadPanelWindControls() {
  if (!loadPanelWindToggleBtn) return;
  const panel = selectedLoadWindPanel();
  const enabled = !!currentLoadDistributionPanels.enabled;
  const canToggle = enabled && !!panel;
  const excluded = panel ? loadPanelWindExcluded(panel.id) : false;
  loadPanelWindToggleBtn.disabled = !canToggle;
  loadPanelWindToggleBtn.textContent = excluded ? 'Remettre vent panneau' : 'Retirer vent panneau';
  loadPanelWindToggleBtn.classList.toggle('active', canToggle && !excluded);
  loadPanelWindToggleBtn.title = !panel
    ? 'Selectionne un panneau MUR_EXT ou TOITURE'
    : (!enabled
      ? 'Genere les panneaux charges avant de regler le vent'
      : (excluded
        ? 'Remettre ce panneau dans les panneaux de vent'
        : 'Retirer uniquement ce panneau des panneaux de vent'));
}

async function toggleSelectedLoadPanelWind() {
  const panel = selectedLoadWindPanel();
  if (!panel) {
    setPanelFramingStatus('Selectionne un panneau MUR_EXT ou TOITURE.', 'error');
    updateLoadPanelWindControls();
    return;
  }
  if (!currentLoadDistributionPanels.enabled) {
    setPanelFramingStatus('Genere les panneaux charges avant de regler le vent.', 'error');
    updateLoadPanelWindControls();
    return;
  }
  const excluded = new Set(currentLoadDistributionPanels.windExcludedPanelIds || []);
  const parentId = loadPanelWindParentId(panel.id);
  const currentlyExcluded = loadPanelWindExcluded(panel.id);
  if (currentlyExcluded) {
    if (excluded.has(panel.id)) excluded.delete(panel.id);
    else excluded.delete(parentId);
  } else {
    excluded.add(panel.id);
  }
  const nextIds = [...excluded];
  if (loadPanelWindToggleBtn) loadPanelWindToggleBtn.disabled = true;
  setPanelFramingStatus(currentlyExcluded ? 'Remise du panneau au vent...' : 'Retrait du panneau du vent...');
  try {
    const resp = await fetch('/api/load-distribution-panels', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        ...loadDistributionPanelSettingsPayload(true),
        wind_excluded_panel_ids: nextIds,
      }),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || !data.ok) {
      throw new Error(data.error || 'Modification vent panneau impossible');
    }
    setLoadDistributionPanelState(data.settings || {
      enabled: true,
      load_direction: 'x',
      panel_configs: currentLoadDistributionPanels.panelConfigs,
      wind_excluded_panel_ids: nextIds,
    });
    renderSelection();
    setPanelFramingStatus(
      currentlyExcluded
        ? `${panel.display} reprend le vent.`
        : `${panel.display} ne prend plus le vent.`,
      'ok',
    );
  } catch (error) {
    setPanelFramingStatus(error.message || 'Modification vent panneau impossible', 'error');
  } finally {
    updateLoadPanelWindControls();
  }
}

async function toggleMurExtFootReleases() {
  if (!murExtFootReleaseBtn) return;
  const enabled = !currentMurExtFootReleases.enabled;
  murExtFootReleaseBtn.disabled = true;
  setPanelFramingStatus(enabled ? 'Generation appuis bas + rotules haut MUR_EXT...' : 'Suppression appuis/rotules MUR_EXT...');
  try {
    const resp = await fetch('/api/mur-ext-foot-releases', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled }),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || !data.ok) {
      throw new Error(data.error || 'Modification rotules impossible');
    }
    setMurExtFootReleaseState(data.settings || { enabled, count: 0 });
    currentBeams = data.beams || [];
    currentSupports = data.supports || [];
    currentPanels = data.panels || [];
    buildBeams(currentBeams, currentLayerColors);
    buildPanelOutlines(currentPanels);
    renderPanelInspector(currentPanels);
    if (data.sections) renderSections(data.sections, data.profiles || profileCatalog);
    setOpeningHeaderDoublingState(data.opening_header_doubling || currentOpeningHeaderDoubling);
    setBeamDoublingState(data.beam_doubling || currentBeamDoubling);
    setLoadDistributionPanelState(data.load_distribution_panels || currentLoadDistributionPanels);
    buildProfileGlyphs();
    if (enabled && currentMurExtFootReleases.count === 0) {
      setPanelFramingStatus('Aucun vertical MUR_EXT trouve.', 'error');
    } else {
      setPanelFramingStatus(
        enabled
          ? `${currentMurExtFootReleases.count} rotules haut, ${currentMurExtFootReleases.supportCount} appuis bas.`
          : 'Appuis bas et rotules haut MUR_EXT retires.',
        'ok',
      );
    }
  } catch (error) {
    setPanelFramingStatus(error.message || 'Modification rotules impossible', 'error');
  } finally {
    murExtFootReleaseBtn.disabled = false;
  }
}

function selectedPanelIdsForFraming() {
  return selectedPanelIds.filter(id => {
    const panel = panelsById.get(id);
    return panel && !panel.disabled && !panel.is_void && panel.ring_index === 0;
  });
}

function setOpeningHeaderStatus(message, cls = '') {
  if (!openingHeaderStatusEl) return;
  openingHeaderStatusEl.textContent = message || '';
  openingHeaderStatusEl.className = 'muted small' + (cls ? ` ${cls}` : '');
}

function openingHeaderEligiblePanel(panel) {
  return panel && !panel.disabled && panel.is_void && panel.ring_index > 0
    && PANEL_FRAMING_LAYERS.includes(String(panel.layer || '').toUpperCase());
}

function selectedOpeningIdsForDoubling() {
  return selectedPanelIds.filter(id => openingHeaderEligiblePanel(panelsById.get(id)));
}

function allOpeningIdsForDoubling() {
  return currentPanels
    .filter(openingHeaderEligiblePanel)
    .map(panel => panel.id);
}

function openingHeaderDoublingIds(settings = currentOpeningHeaderDoubling) {
  const ids = Array.isArray(settings?.opening_ids) ? settings.opening_ids : [];
  return ids.filter(id => openingHeaderEligiblePanel(panelsById.get(id)));
}

function openingHeaderLabel(ids) {
  const labels = ids.map(id => panelDisplay(id));
  if (!labels.length) return '';
  if (labels.length > 8) return `${labels.slice(0, 8).join(', ')} +${labels.length - 8}`;
  return labels.join(', ');
}

function setOpeningHeaderDoublingState(settings = {}) {
  const ids = Array.isArray(settings.opening_ids) ? settings.opening_ids : [];
  currentOpeningHeaderDoubling = {
    enabled: !!settings.enabled,
    opening_ids: ids,
    count: Number.isFinite(Number(settings.count)) ? Number(settings.count) : 0,
    opening_count: Number.isFinite(Number(settings.opening_count)) ? Number(settings.opening_count) : 0,
    offset_mm: Number.isFinite(Number(settings.offset_mm)) ? Number(settings.offset_mm) : 40,
  };
  const activeIds = openingHeaderDoublingIds(currentOpeningHeaderDoubling);
  if (activeIds.length) {
    setOpeningHeaderStatus(
      `${currentOpeningHeaderDoubling.count} barres doublees: ${openingHeaderLabel(activeIds)}`,
      'ok',
    );
  } else if (openingHeaderStatusEl) {
    setOpeningHeaderStatus('Selectionne une ouverture puis applique.');
  }
  updateOpeningHeaderControls();
}

function updateOpeningHeaderControls() {
  const selectedIds = selectedOpeningIdsForDoubling();
  const activeIds = openingHeaderDoublingIds();
  const activeSet = new Set(activeIds);
  const selectedActive = selectedIds.some(id => activeSet.has(id));
  if (openingHeaderApplyBtn) openingHeaderApplyBtn.disabled = selectedIds.length === 0;
  if (openingHeaderApplyAllBtn) openingHeaderApplyAllBtn.disabled = allOpeningIdsForDoubling().length === 0;
  if (openingHeaderRemoveBtn) openingHeaderRemoveBtn.disabled = !selectedActive;
  if (openingHeaderClearBtn) openingHeaderClearBtn.disabled = activeIds.length === 0;
}

function openingHeaderPayload(ids, enabled = true) {
  return {
    enabled: enabled && ids.length > 0,
    opening_ids: ids,
    offset_mm: currentOpeningHeaderDoubling.offset_mm || 40,
  };
}

async function postOpeningHeaderDoubling(payload, busyButton, busyText) {
  if (busyButton) busyButton.disabled = true;
  setOpeningHeaderStatus(busyText || 'Application doublage...');
  try {
    const resp = await fetch('/api/opening-header-doubling', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || !data.ok) {
      throw new Error(data.error || 'Doublage chevetres impossible');
    }
    currentBeams = data.beams || [];
    currentSupports = data.supports || [];
    currentPanels = data.panels || [];
    buildBeams(currentBeams, currentLayerColors);
    buildPanelOutlines(currentPanels);
    renderPanelInspector(currentPanels);
    setOpeningHeaderDoublingState(data.settings || data.opening_header_doubling || payload);
    setBeamDoublingState(data.beam_doubling || currentBeamDoubling);
    setMurExtFootReleaseState(data.mur_ext_foot_releases || currentMurExtFootReleases);
    setLoadDistributionPanelState(data.load_distribution_panels || currentLoadDistributionPanels);
    buildProfileGlyphs();
    renderSelection();
    const activeIds = openingHeaderDoublingIds();
    setOpeningHeaderStatus(
      activeIds.length
        ? `${currentOpeningHeaderDoubling.count} barres doublees: ${openingHeaderLabel(activeIds)}`
        : 'Doublage chevetres vide.',
      activeIds.length ? 'ok' : '',
    );
  } catch (error) {
    setOpeningHeaderStatus(error.message || 'Doublage chevetres impossible', 'error');
  } finally {
    updateOpeningHeaderControls();
  }
}

async function applyOpeningHeaderDoublingToSelection() {
  const selectedIds = selectedOpeningIdsForDoubling();
  if (!selectedIds.length) {
    setOpeningHeaderStatus('Selectionne une ouverture avant d appliquer.', 'error');
    updateOpeningHeaderControls();
    return;
  }
  const merged = [...new Set([...openingHeaderDoublingIds(), ...selectedIds])];
  await postOpeningHeaderDoubling(
    openingHeaderPayload(merged, true),
    openingHeaderApplyBtn,
    'Doublage de la selection...',
  );
}

async function applyOpeningHeaderDoublingToAll() {
  const ids = allOpeningIdsForDoubling();
  if (!ids.length) {
    setOpeningHeaderStatus('Aucune ouverture active trouvee.', 'error');
    updateOpeningHeaderControls();
    return;
  }
  await postOpeningHeaderDoubling(
    { ...openingHeaderPayload(ids, true), all: true },
    openingHeaderApplyAllBtn,
    'Doublage de toutes les ouvertures...',
  );
}

async function removeOpeningHeaderDoublingFromSelection() {
  const selectedSet = new Set(selectedOpeningIdsForDoubling());
  if (!selectedSet.size) {
    setOpeningHeaderStatus('Selectionne une ouverture doublee a retirer.', 'error');
    updateOpeningHeaderControls();
    return;
  }
  const remaining = openingHeaderDoublingIds().filter(id => !selectedSet.has(id));
  await postOpeningHeaderDoubling(
    openingHeaderPayload(remaining, remaining.length > 0),
    openingHeaderRemoveBtn,
    'Retrait du doublage selection...',
  );
}

async function clearOpeningHeaderDoubling() {
  await postOpeningHeaderDoubling(
    openingHeaderPayload([], false),
    openingHeaderClearBtn,
    'Suppression des doublages...',
  );
}

function setBeamDoublingStatus(message, cls = '') {
  if (!beamDoublingStatusEl) return;
  beamDoublingStatusEl.textContent = message || '';
  beamDoublingStatusEl.className = 'interface-result muted' + (cls ? ` ${cls}` : '');
}

function beamDoublingNames(settings = currentBeamDoubling) {
  const names = Array.isArray(settings?.beam_names) ? settings.beam_names : [];
  const available = new Set(currentBeams.map(beam => beam.name));
  return names.filter(name => available.has(name));
}

function beamHasVisualOffset(beam) {
  const offset = Array.isArray(beam?.visual_offset) ? beam.visual_offset : [];
  return offset.some(value => Math.abs(Number(value) || 0) > 1e-9);
}

function pointsClose(a, b, tolerance = 1e-6) {
  if (!Array.isArray(a) || !Array.isArray(b) || a.length < 3 || b.length < 3) return false;
  return Math.abs(a[0] - b[0]) <= tolerance
    && Math.abs(a[1] - b[1]) <= tolerance
    && Math.abs(a[2] - b[2]) <= tolerance;
}

function sameBeamGeometry(a, b) {
  if (!a || !b) return false;
  if ((a.layer || '') !== (b.layer || '')) return false;
  if ((a.section || '') !== (b.section || '')) return false;
  return (
    pointsClose(a.p1, b.p1) && pointsClose(a.p2, b.p2)
  ) || (
    pointsClose(a.p1, b.p2) && pointsClose(a.p2, b.p1)
  );
}

function sourceBeamNameForDoubling(beam) {
  if (!beam) return '';
  if (!beamHasVisualOffset(beam)) return beam.name || '';
  const source = currentBeams.find(candidate =>
    candidate.name !== beam.name
    && !beamHasVisualOffset(candidate)
    && sameBeamGeometry(candidate, beam)
  );
  return source?.name || beam.name || '';
}

function selectedBeamDoublingNames() {
  return [...new Set(
    selectedBeamList()
      .map(sourceBeamNameForDoubling)
      .filter(Boolean)
  )];
}

function selectedBeamDoublingName() {
  return selectedBeamDoublingNames()[0] || '';
}

function selectedBeamIsDoubled() {
  const targetNames = selectedBeamDoublingNames();
  const activeNames = beamDoublingNames();
  return targetNames.length > 0 && targetNames.every(name => activeNames.includes(name));
}

function beamDoublingLabel(names) {
  if (!names.length) return '';
  if (names.length > 8) return `${names.slice(0, 8).join(', ')} +${names.length - 8}`;
  return names.join(', ');
}

function refreshSelectedBeam() {
  const selectedNames = selectedBeamNames.length
    ? selectedBeamNames
    : (selectedBeam ? [selectedBeam.name] : []);
  const byName = new Map(currentBeams.map(beam => [beam.name, beam]));
  selectedBeamNames = [...new Set(selectedNames)].filter(name => byName.has(name));
  selectedBeam = selectedBeamNames.length
    ? byName.get(selectedBeamNames[selectedBeamNames.length - 1])
    : null;
}

function setBeamDoublingState(settings = {}) {
  const names = Array.isArray(settings.beam_names) ? settings.beam_names : [];
  currentBeamDoubling = {
    enabled: !!settings.enabled,
    beam_names: names,
    count: Number.isFinite(Number(settings.count)) ? Number(settings.count) : 0,
    offset_mm: Number.isFinite(Number(settings.offset_mm)) ? Number(settings.offset_mm) : 40,
  };
  const activeNames = beamDoublingNames();
  if (activeNames.length) {
    setBeamDoublingStatus(
      `${currentBeamDoubling.count} barres en profil DC: ${beamDoublingLabel(activeNames)}`,
      'ok',
    );
  } else {
    setBeamDoublingStatus('');
  }
  updateBeamDoublingControls();
}

function updateBeamDoublingControls() {
  if (!beamDoubleToggleBtn) return;
  const targetNames = selectedBeamDoublingNames();
  const active = selectedBeamIsDoubled();
  beamDoubleToggleBtn.disabled = targetNames.length === 0;
  beamDoubleToggleBtn.classList.toggle('active', active);
  const suffix = targetNames.length > 1 ? ` (${targetNames.length})` : '';
  beamDoubleToggleBtn.textContent = active
    ? `Retirer profil DC${suffix}`
    : `Doubler barre${suffix}`;
}

function beamDoublingPayload(names, enabled = true) {
  return {
    enabled: enabled && names.length > 0,
    beam_names: names,
    offset_mm: currentBeamDoubling.offset_mm || 40,
  };
}

async function postBeamDoubling(payload, busyText) {
  if (beamDoubleToggleBtn) beamDoubleToggleBtn.disabled = true;
  setBeamDoublingStatus(busyText || 'Modification doublage barre...');
  try {
    const resp = await fetch('/api/beam-doubling', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || !data.ok) {
      throw new Error(data.error || 'Doublage barre impossible');
    }
    currentBeams = data.beams || [];
    currentSupports = data.supports || [];
    currentPanels = data.panels || [];
    refreshSelectedBeam();
    buildBeams(currentBeams, currentLayerColors);
    buildPanelOutlines(currentPanels);
    renderPanelInspector(currentPanels);
    setOpeningHeaderDoublingState(data.opening_header_doubling || currentOpeningHeaderDoubling);
    setBeamDoublingState(data.settings || data.beam_doubling || payload);
    setMurExtFootReleaseState(data.mur_ext_foot_releases || currentMurExtFootReleases);
    setLoadDistributionPanelState(data.load_distribution_panels || currentLoadDistributionPanels);
    buildProfileGlyphs();
    renderSelection();
  } catch (error) {
    setBeamDoublingStatus(error.message || 'Doublage barre impossible', 'error');
  } finally {
    updateBeamDoublingControls();
  }
}

async function trussFromSelectedBars() {
  const names = selectedBeamList().map((beam) => beam.name).filter(Boolean);
  if (names.length < 3) {
    setBeamDoublingStatus('Mode "Sélection barre" : clique les barres d\'un contour fermé.', 'error');
    return;
  }
  const pairsEl = document.getElementById('truss-from-bars-pairs');
  const nPairs = Math.max(1, parseInt(pairsEl ? pairsEl.value : '4', 10) || 4);
  setBeamDoublingStatus('Création du treillis…');
  try {
    const resp = await fetch('/api/truss/from-bars', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ beam_names: names, n_pairs: nPairs }),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || !data.ok) throw new Error(data.error || 'Treillis impossible');
    // re-render from the updated session graph
    const pv = await fetch('/api/preview');
    const p = await pv.json().catch(() => ({}));
    if (pv.ok) {
      currentBeams = p.beams || currentBeams;
      currentSupports = p.supports || currentSupports;
      currentPanels = p.panels || currentPanels;
      buildBeams(currentBeams, currentLayerColors);
      buildPanelOutlines(currentPanels);
      renderPanelInspector(currentPanels);
      buildProfileGlyphs();
      renderSelection();
    }
    setBeamDoublingStatus(`Treillis créé (${data.added} diagonales).`, 'ok');
  } catch (error) {
    setBeamDoublingStatus(error.message || 'Treillis impossible', 'error');
  }
}
const trussFromBarsBtn = document.getElementById('truss-from-bars-btn');
if (trussFromBarsBtn) trussFromBarsBtn.addEventListener('click', trussFromSelectedBars);

async function toggleSelectedBeamDoubling() {
  const targetNames = selectedBeamDoublingNames();
  if (!targetNames.length) {
    setBeamDoublingStatus('Selectionne une barre avant de doubler.', 'error');
    updateBeamDoublingControls();
    return;
  }
  const activeNames = beamDoublingNames();
  const active = targetNames.every(name => activeNames.includes(name));
  const targetSet = new Set(targetNames);
  const nextNames = active
    ? activeNames.filter(name => !targetSet.has(name))
    : [...new Set([...activeNames, ...targetNames])];
  await postBeamDoubling(
    beamDoublingPayload(nextNames, nextNames.length > 0),
    active ? 'Retrait du profil DC...' : 'Passage en profil DC...',
  );
}

async function mergeSelectedBeams() {
  const selectedBeams = selectedBeamList();
  if (selectedBeams.length < 2) {
    setBeamDoublingStatus('Selectionne au moins deux barres a fusionner.', 'error');
    return;
  }
  const names = selectedBeams.map(beam => beam.name);
  setBeamDoublingStatus(`Fusion de ${names.length} barres...`);
  try {
    const resp = await fetch('/api/beam-merge', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ beam_names: names }),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || !data.ok) {
      throw new Error(data.error || 'Fusion impossible');
    }
    currentBeams = data.beams || [];
    currentSupports = data.supports || [];
    currentPanels = data.panels || [];
    const mergedBeam = data.merged_beam
      || currentBeams.find(beam => beam.name === data.merge?.name)
      || null;
    setSelectedBeams(mergedBeam ? [mergedBeam] : [], mergedBeam);
    buildBeams(currentBeams, currentLayerColors);
    buildPanelOutlines(currentPanels);
    renderPanelInspector(currentPanels);
    if (data.sections) renderSections(data.sections, data.profiles || profileCatalog);
    setOpeningHeaderDoublingState(data.opening_header_doubling || currentOpeningHeaderDoubling);
    setBeamDoublingState(data.beam_doubling || currentBeamDoubling);
    setMurExtFootReleaseState(data.mur_ext_foot_releases || currentMurExtFootReleases);
    setLoadDistributionPanelState(data.load_distribution_panels || currentLoadDistributionPanels);
    renderSelection();
    setBeamDoublingStatus(`Barres fusionnees: ${names.join(' + ')}`, 'ok');
  } catch (error) {
    setBeamDoublingStatus(error.message || 'Fusion impossible', 'error');
  }
}

function clampPanelFramingSpacing(value, fallback = 600) {
  const number = Number.parseFloat(value);
  if (!Number.isFinite(number)) return fallback;
  return Math.max(50, Math.min(3000, number));
}

function normalizePanelDirection(value, fallback = 'long') {
  const raw = String(value || '').trim().toLowerCase();
  if (raw === 'auto' || raw === 'rail' || raw === 'rail bas' || raw === 'lisse' || raw === 'lisse basse') return 'auto';
  if (raw === 'short' || raw === 'width' || raw === 'largeur') return 'short';
  if (raw === 'long' || raw === 'length' || raw === 'longueur') return 'long';
  return fallback === 'auto' ? 'auto' : (fallback === 'short' ? 'short' : 'long');
}

function panelDirectionValue(control, fallback = 'long') {
  return normalizePanelDirection(control?.dataset?.direction || control?.value, fallback);
}

function setPanelDirectionControl(control, direction, compact = false) {
  if (!control) return;
  const value = normalizePanelDirection(direction, 'long');
  control.dataset.direction = value;
  control.value = value;
  control.textContent = PANEL_DIRECTION_LABELS[value][compact ? 'compact' : 'main'];
  control.title = value === 'auto'
    ? 'Montants perpendiculaires au rail bas'
    : 'Cliquer pour tourner le sens de 90 degres';
  control.setAttribute('aria-label', control.title);
}

function togglePanelDirectionControl(control, compact = false) {
  const current = panelDirectionValue(control, 'long');
  setPanelDirectionControl(control, current === 'long' ? 'short' : 'long', compact);
}

function isWallPanelLayer(layer) {
  return WALL_PANEL_LAYERS.includes(String(layer || '').toUpperCase());
}

function defaultPanelDirectionForLayer(layer) {
  return isWallPanelLayer(layer) ? 'auto' : 'long';
}

function panelFramingConfigs(settings = currentPanelFraming) {
  if (Array.isArray(settings?.panel_configs)) {
    return settings.panel_configs.filter(item => item?.panel_id && panelsById.has(item.panel_id));
  }
  if (Array.isArray(settings?.panel_ids)) {
    return settings.panel_ids
      .filter(id => panelsById.has(id))
      .map(id => ({ panel_id: id }));
  }
  return [];
}

function panelFramingConfigMap(settings = currentPanelFraming) {
  return new Map(panelFramingConfigs(settings).map(item => [item.panel_id, item]));
}

function panelFramingConfigForPanel(panelId, settings = currentPanelFraming) {
  return panelFramingConfigMap(settings).get(panelId) || null;
}

function panelFramingPanelIds(settings = currentPanelFraming) {
  return panelFramingConfigs(settings).map(item => item.panel_id);
}

function panelFramingPanelLabel(ids) {
  const labels = ids.map(id => panelDisplay(id));
  if (!labels.length) return '';
  if (labels.length > 8) return `${labels.slice(0, 8).join(', ')} +${labels.length - 8}`;
  return labels.join(', ');
}

function panelFramingLayerRow(layer) {
  const key = String(layer || '').toUpperCase();
  return panelFramingLayerRows.find(row => row.dataset.layer === key) || null;
}

function panelLayerSettingFromRow(row) {
  if (!row) return null;
  const layer = row.dataset.layer;
  const enabled = !!row.querySelector('.panel-layer-enabled')?.checked;
  const spacingInput = row.querySelector('.panel-layer-spacing');
  const directionSelect = row.querySelector('.panel-layer-direction');
  const midrailInput = row.querySelector('.panel-layer-midrail');
  const wallLayer = isWallPanelLayer(layer);
  return {
    layer,
    enabled,
    spacing_mm: clampPanelFramingSpacing(spacingInput?.value, 600),
    direction: wallLayer ? 'auto' : panelDirectionValue(directionSelect, 'long'),
    midrail: midrailInput ? !!midrailInput.checked : true,
  };
}

function panelLayerSettingForLayer(layer) {
  const row = panelFramingLayerRow(layer);
  const setting = panelLayerSettingFromRow(row);
  if (setting) return setting;
  return {
    layer,
    enabled: true,
    spacing_mm: clampPanelFramingSpacing(panelFramingSpacingInput?.value, 600),
    direction: defaultPanelDirectionForLayer(layer),
    midrail: panelFramingMidrailInput ? !!panelFramingMidrailInput.checked : true,
  };
}

function framingEligiblePanel(panel) {
  return panel && !panel.disabled && !panel.is_void && panel.ring_index === 0
    && PANEL_FRAMING_LAYERS.includes(String(panel.layer || '').toUpperCase());
}

function layerFramingTargetPanels() {
  const enabledLayers = new Set(panelFramingLayerRows
    .map(panelLayerSettingFromRow)
    .filter(setting => setting?.enabled)
    .map(setting => setting.layer));
  return currentPanels.filter(panel =>
    framingEligiblePanel(panel) && enabledLayers.has(String(panel.layer || '').toUpperCase())
  );
}

function allLayerControlledPanelIds() {
  return currentPanels
    .filter(framingEligiblePanel)
    .map(panel => panel.id);
}

function setPanelLayerRowValues(layer, config, enabled = true) {
  const row = panelFramingLayerRow(layer);
  if (!row) return;
  const wallLayer = isWallPanelLayer(layer);
  const enabledInput = row.querySelector('.panel-layer-enabled');
  const spacingInput = row.querySelector('.panel-layer-spacing');
  const directionSelect = row.querySelector('.panel-layer-direction');
  const midrailInput = row.querySelector('.panel-layer-midrail');
  if (enabledInput) enabledInput.checked = enabled;
  if (spacingInput && config?.spacing_mm !== undefined) spacingInput.value = config.spacing_mm;
  if (directionSelect) {
    setPanelDirectionControl(directionSelect, wallLayer ? 'auto' : (config?.direction || 'long'), true);
    directionSelect.disabled = wallLayer;
    directionSelect.classList.toggle('locked', wallLayer);
  }
  if (midrailInput && config?.midrail !== undefined) midrailInput.checked = config.midrail !== false;
  row.classList.toggle('disabled', !enabled);
}

function syncLayerRowDisabledStates() {
  for (const row of panelFramingLayerRows) {
    const enabled = !!row.querySelector('.panel-layer-enabled')?.checked;
    row.classList.toggle('disabled', !enabled);
  }
}

function applyPanelConfigToMainInputs(config, layer = null) {
  if (!config) return;
  const wallLayer = isWallPanelLayer(layer);
  if (panelFramingSpacingInput && config.spacing_mm !== undefined) {
    panelFramingSpacingInput.value = config.spacing_mm;
  }
  setPanelDirectionControl(
    panelFramingDirectionSelect,
    wallLayer ? 'auto' : (config.direction || 'long'),
    false,
  );
  if (panelFramingDirectionSelect) {
    panelFramingDirectionSelect.disabled = wallLayer;
    panelFramingDirectionSelect.classList.toggle('locked', wallLayer);
  }
  if (panelFramingMidrailInput && config.midrail !== undefined) {
    panelFramingMidrailInput.checked = config.midrail !== false;
  }
}

function syncPanelFramingInputsFromSelection() {
  const ids = selectedPanelIdsForFraming();
  if (ids.length !== 1) {
    if (panelFramingDirectionSelect) {
      panelFramingDirectionSelect.disabled = false;
      panelFramingDirectionSelect.classList.remove('locked');
    }
    return;
  }
  const panel = panelsById.get(ids[0]);
  const existing = panelFramingConfigForPanel(ids[0]);
  if (existing) {
    applyPanelConfigToMainInputs(existing, panel?.layer);
    return;
  }
  const layerSetting = panelLayerSettingForLayer(panel.layer);
  applyPanelConfigToMainInputs(layerSetting, panel.layer);
}

function updatePanelFramingControls() {
  const selectedFramingIds = selectedPanelIdsForFraming();
  const hasSelection = selectedFramingIds.length > 0;
  const hasGeneratedPanels = panelFramingPanelIds().length > 0;
  const hasLayerTargets = layerFramingTargetPanels().length > 0;
  if (panelFramingApplyBtn) panelFramingApplyBtn.disabled = !hasSelection;
  if (panelFramingApplyLayersBtn) panelFramingApplyLayersBtn.disabled = !hasLayerTargets;
  const singleSelectedId = selectedFramingIds.length === 1 ? selectedFramingIds[0] : '';
  const selectedPanel = panelsById.get(singleSelectedId);
  const selectedConfig = singleSelectedId ? panelFramingConfigForPanel(singleSelectedId) : null;
  const hasGeneratedSelection = !!selectedConfig;
  const wallLayer = isWallPanelLayer(selectedPanel?.layer);
  if (panelFramingRotateSelectedBtn) {
    panelFramingRotateSelectedBtn.disabled = !hasGeneratedSelection || wallLayer;
  }
  if (panelFramingFlipCBtn) {
    panelFramingFlipCBtn.disabled = !hasGeneratedSelection;
    panelFramingFlipCBtn.textContent = selectedConfig?.profile_flip
      ? 'Retablir sens C'
      : 'Inverser sens C';
  }
  if (panelFramingClearBtn) panelFramingClearBtn.disabled = !hasGeneratedPanels;
  updateOpeningHeaderControls();
}

function panelFramingConfigFromInputs(panelId) {
  const panel = panelsById.get(panelId);
  const layer = String(panel?.layer || '').toUpperCase();
  const existing = panelFramingConfigForPanel(panelId);
  const layers = panelFramingLayerInputs
    .filter(input => input.checked)
    .map(input => input.value);
  return {
    panel_id: panelId,
    spacing_mm: panelFramingSpacingInput
      ? clampPanelFramingSpacing(panelFramingSpacingInput.value, 600)
      : 600,
    direction: isWallPanelLayer(layer) ? 'auto' : panelDirectionValue(panelFramingDirectionSelect, 'long'),
    midrail: panelFramingMidrailInput ? !!panelFramingMidrailInput.checked : true,
    layers: layer ? [layer] : (layers.length ? layers : PANEL_FRAMING_LAYERS),
    profile_flip: !!existing?.profile_flip,
  };
}

function panelFramingFormPayload(configs = [], enabled = true) {
  const panelIds = configs.map(item => item.panel_id).filter(Boolean);
  return {
    enabled: enabled && configs.length > 0,
    spacing_mm: panelFramingSpacingInput
      ? clampPanelFramingSpacing(panelFramingSpacingInput.value, 600)
      : 600,
    direction: panelDirectionValue(panelFramingDirectionSelect, 'long'),
    midrail: panelFramingMidrailInput ? !!panelFramingMidrailInput.checked : true,
    layers: PANEL_FRAMING_LAYERS,
    panel_ids: panelIds,
    panel_configs: configs,
  };
}

function populatePanelFramingForm(settings) {
  const s = settings || {};
  currentPanelFraming = s;
  if (panelFramingEnabledInput) panelFramingEnabledInput.checked = s.enabled !== false;
  if (panelFramingSpacingInput) panelFramingSpacingInput.value = s.spacing_mm ?? 600;
  setPanelDirectionControl(panelFramingDirectionSelect, s.direction || 'long', false);
  if (panelFramingMidrailInput) panelFramingMidrailInput.checked = s.midrail !== false;
  const layers = new Set(Array.isArray(s.layers) ? s.layers : PANEL_FRAMING_LAYERS);
  for (const input of panelFramingLayerInputs) {
    input.checked = layers.has(input.value);
  }
  const configs = panelFramingConfigs(s);
  const configsByLayer = new Map();
  for (const config of configs) {
    const panel = panelsById.get(config.panel_id);
    const layer = String(panel?.layer || config.layers?.[0] || '').toUpperCase();
    if (layer && !configsByLayer.has(layer)) configsByLayer.set(layer, config);
  }
  for (const layer of PANEL_FRAMING_LAYERS) {
    const config = configsByLayer.get(layer) || {
      spacing_mm: s.spacing_mm ?? 600,
      direction: defaultPanelDirectionForLayer(layer),
      midrail: s.midrail !== false,
    };
    const enabled = configs.length ? configsByLayer.has(layer) : true;
    setPanelLayerRowValues(layer, config, enabled);
  }
  syncPanelFramingInputsFromSelection();
  syncLayerRowDisabledStates();
  if (panelGeneratorCard) panelGeneratorCard.classList.remove('hidden');
  const framedIds = panelFramingPanelIds(s);
  setPanelFramingStatus(
    framedIds.length
      ? `Generateur applique: ${panelFramingPanelLabel(framedIds)}`
      : 'Selectionne un panneau puis applique.',
    framedIds.length ? 'ok' : '',
  );
  updatePanelFramingControls();
}

async function applyPanelFramingSettings() {
  if (!panelFramingApplyBtn) return;
  const selectedIds = selectedPanelIdsForFraming();
  if (!selectedIds.length) {
    setPanelFramingStatus('Selectionne un panneau avant d appliquer.', 'error');
    updatePanelFramingControls();
    return;
  }
  const existingConfigs = panelFramingConfigs()
    .filter(item => !selectedIds.includes(item.panel_id));
  const selectedConfigs = selectedIds.map(id => panelFramingConfigFromInputs(id));
  const payload = panelFramingFormPayload([...existingConfigs, ...selectedConfigs], true);
  panelFramingApplyBtn.disabled = true;
  setPanelFramingStatus('Application...');
  try {
    const resp = await fetch('/api/panel-framing', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || !data.ok) {
      throw new Error(data.error || 'Generation panneaux impossible');
    }
    currentPanelFraming = data.settings || payload;
    currentBeams = data.beams || [];
    currentSupports = data.supports || [];
    currentPanels = data.panels || [];
    buildBeams(currentBeams, currentLayerColors);
    buildPanelOutlines(currentPanels);
    renderPanelInspector(currentPanels);
    populatePanelFramingForm(currentPanelFraming);
    setOpeningHeaderDoublingState(data.opening_header_doubling || currentOpeningHeaderDoubling);
    setBeamDoublingState(data.beam_doubling || currentBeamDoubling);
    setMurExtFootReleaseState(data.mur_ext_foot_releases || currentMurExtFootReleases);
    setLoadDistributionPanelState(data.load_distribution_panels || currentLoadDistributionPanels);
    // Drop the panel selection so the orange highlight doesn't hide the
    // newly generated studs/rails behind a semi-transparent overlay. The
    // user can re-select the panel any time to add more framing.
    selectedPanelIds = [];
    clearSelectedBeams();
    renderSelection();
    buildProfileGlyphs();
    const framedIds = panelFramingPanelIds(currentPanelFraming);
    setPanelFramingStatus(
      `Generateur applique: ${panelFramingPanelLabel(framedIds)}`,
      'ok',
    );
  } catch (error) {
    setPanelFramingStatus(error.message || 'Generation panneaux impossible', 'error');
  } finally {
    updatePanelFramingControls();
  }
}

async function applyLayerPanelFramingSettings() {
  if (!panelFramingApplyLayersBtn) return;
  const targetPanels = layerFramingTargetPanels();
  if (!targetPanels.length) {
    setPanelFramingStatus('Aucun panneau actif dans les calques coches.', 'error');
    updatePanelFramingControls();
    return;
  }
  const controlledIds = new Set(allLayerControlledPanelIds());
  const existingConfigs = panelFramingConfigs()
    .filter(item => !controlledIds.has(item.panel_id));
  const targetConfigs = targetPanels.map(panel => {
    const setting = panelLayerSettingForLayer(panel.layer);
    return {
      panel_id: panel.id,
      spacing_mm: setting.spacing_mm,
      direction: setting.direction,
      midrail: setting.midrail,
      layers: [String(panel.layer || '').toUpperCase()],
      profile_flip: false,
    };
  });
  const payload = panelFramingFormPayload([...existingConfigs, ...targetConfigs], true);
  panelFramingApplyLayersBtn.disabled = true;
  setPanelFramingStatus('Generation des calques...');
  try {
    const resp = await fetch('/api/panel-framing', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || !data.ok) {
      throw new Error(data.error || 'Generation calques impossible');
    }
    currentPanelFraming = data.settings || payload;
    currentBeams = data.beams || [];
    currentSupports = data.supports || [];
    currentPanels = data.panels || [];
    buildBeams(currentBeams, currentLayerColors);
    buildPanelOutlines(currentPanels);
    renderPanelInspector(currentPanels);
    populatePanelFramingForm(currentPanelFraming);
    setOpeningHeaderDoublingState(data.opening_header_doubling || currentOpeningHeaderDoubling);
    setBeamDoublingState(data.beam_doubling || currentBeamDoubling);
    setMurExtFootReleaseState(data.mur_ext_foot_releases || currentMurExtFootReleases);
    setLoadDistributionPanelState(data.load_distribution_panels || currentLoadDistributionPanels);
    buildProfileGlyphs();
    const framedIds = panelFramingPanelIds(currentPanelFraming);
    setPanelFramingStatus(
      `${targetConfigs.length} panneaux generes: ${panelFramingPanelLabel(framedIds)}`,
      'ok',
    );
  } catch (error) {
    setPanelFramingStatus(error.message || 'Generation calques impossible', 'error');
  } finally {
    updatePanelFramingControls();
  }
}

async function clearPanelFramingSettings() {
  if (!panelFramingClearBtn) return;
  const payload = panelFramingFormPayload([], false);
  panelFramingClearBtn.disabled = true;
  setPanelFramingStatus('Suppression...');
  try {
    const resp = await fetch('/api/panel-framing', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || !data.ok) {
      throw new Error(data.error || 'Suppression impossible');
    }
    currentPanelFraming = data.settings || payload;
    currentBeams = data.beams || [];
    currentSupports = data.supports || [];
    currentPanels = data.panels || [];
    buildBeams(currentBeams, currentLayerColors);
    buildPanelOutlines(currentPanels);
    renderPanelInspector(currentPanels);
    populatePanelFramingForm(currentPanelFraming);
    setOpeningHeaderDoublingState(data.opening_header_doubling || currentOpeningHeaderDoubling);
    setBeamDoublingState(data.beam_doubling || currentBeamDoubling);
    setMurExtFootReleaseState(data.mur_ext_foot_releases || currentMurExtFootReleases);
    setLoadDistributionPanelState(data.load_distribution_panels || currentLoadDistributionPanels);
    buildProfileGlyphs();
    setPanelFramingStatus('Generateur de panneaux vide.');
  } catch (error) {
    setPanelFramingStatus(error.message || 'Suppression impossible', 'error');
  } finally {
    updatePanelFramingControls();
  }
}

async function updateSelectedPanelFramingConfig(transformConfig, pendingMessage, doneMessage) {
  const selectedIds = selectedPanelIdsForFraming();
  if (selectedIds.length !== 1) {
    setPanelFramingStatus('Selectionne un panneau genere.', 'error');
    updatePanelFramingControls();
    return;
  }
  const panelId = selectedIds[0];
  const existing = panelFramingConfigForPanel(panelId);
  if (!existing) {
    setPanelFramingStatus('Genere ce panneau avant de changer son sens.', 'error');
    updatePanelFramingControls();
    return;
  }
  const panel = panelsById.get(panelId);
  const layer = String(panel?.layer || '').toUpperCase();
  const baseConfig = {
    panel_id: panelId,
    spacing_mm: clampPanelFramingSpacing(existing.spacing_mm, panelFramingSpacingInput?.value || 600),
    direction: normalizePanelDirection(existing.direction, defaultPanelDirectionForLayer(layer)),
    midrail: existing.midrail !== false,
    layers: Array.isArray(existing.layers) && existing.layers.length
      ? existing.layers
      : (layer ? [layer] : PANEL_FRAMING_LAYERS),
    profile_flip: !!existing.profile_flip,
  };
  const nextConfig = transformConfig(baseConfig, panel);
  if (!nextConfig) return;
  const configs = panelFramingConfigs()
    .filter(item => item.panel_id !== panelId)
    .concat(nextConfig);
  const payload = panelFramingFormPayload(configs, true);
  const actionButtons = [
    panelFramingRotateSelectedBtn,
    panelFramingFlipCBtn,
    panelFramingApplyBtn,
    panelFramingApplyLayersBtn,
    panelFramingClearBtn,
  ].filter(Boolean);
  actionButtons.forEach(button => { button.disabled = true; });
  setPanelFramingStatus(pendingMessage);
  try {
    const resp = await fetch('/api/panel-framing', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || !data.ok) {
      throw new Error(data.error || 'Changement de sens impossible');
    }
    currentPanelFraming = data.settings || payload;
    currentBeams = data.beams || [];
    currentSupports = data.supports || [];
    currentPanels = data.panels || [];
    buildBeams(currentBeams, currentLayerColors);
    buildPanelOutlines(currentPanels);
    renderPanelInspector(currentPanels);
    populatePanelFramingForm(currentPanelFraming);
    setOpeningHeaderDoublingState(data.opening_header_doubling || currentOpeningHeaderDoubling);
    setBeamDoublingState(data.beam_doubling || currentBeamDoubling);
    setMurExtFootReleaseState(data.mur_ext_foot_releases || currentMurExtFootReleases);
    setLoadDistributionPanelState(data.load_distribution_panels || currentLoadDistributionPanels);
    selectedPanelIds = panelsById.has(panelId) ? [panelId] : [];
    clearSelectedBeams();
    renderSelection();
    buildProfileGlyphs();
    setPanelFramingStatus(
      typeof doneMessage === 'function' ? doneMessage(nextConfig, panel) : doneMessage,
      'ok',
    );
  } catch (error) {
    setPanelFramingStatus(error.message || 'Changement de sens impossible', 'error');
  } finally {
    updatePanelFramingControls();
  }
}

function rotateSelectedPanelFramingDirection() {
  updateSelectedPanelFramingConfig((config, panel) => {
    const layer = String(panel?.layer || '').toUpperCase();
    if (isWallPanelLayer(layer)) {
      setPanelFramingStatus('Les murs restent en sens rail bas. Utilise Inverser sens C.', 'error');
      return null;
    }
    const direction = normalizePanelDirection(config.direction, 'long') === 'long' ? 'short' : 'long';
    return { ...config, direction };
  }, 'Rotation du panneau...', (config) =>
    `Sens panneau ${config.direction === 'short' ? 'largeur' : 'longueur'} applique a ${panelDisplay(config.panel_id)}.`
  );
}

function flipSelectedPanelCProfileDirection() {
  updateSelectedPanelFramingConfig((config) => ({
    ...config,
    profile_flip: !config.profile_flip,
  }), 'Inversion du sens C...', (config) =>
    `${config.profile_flip ? 'Sens C inverse' : 'Sens C retabli'} pour ${panelDisplay(config.panel_id)}.`
  );
}

function panelDisplay(id) {
  const panel = panelsById.get(id);
  return panel ? panel.display : 'P?';
}

function renderPanelInspector(panels) {
  currentPanels = Array.isArray(panels) ? panels : [];
  panelsById = new Map(currentPanels.map(panel => [panel.id, panel]));
  const activeCount = currentPanels.filter(panel => !panel.disabled).length;
  const disabledCount = currentPanels.length - activeCount;
  panelSummaryEl.textContent = disabledCount
    ? `${activeCount} panneaux actifs · ${disabledCount} désactivés`
    : `${activeCount} panneaux actifs`;
  panelListEl.innerHTML = '';
  for (const panel of currentPanels) {
    const row = document.createElement('button');
    row.type = 'button';
    row.className = panel.disabled ? 'panel-row disabled' : 'panel-row';
    row.dataset.panelId = panel.id;

    const chip = document.createElement('span');
    chip.className = 'panel-chip';
    chip.textContent = panel.display;

    const name = document.createElement('span');
    name.className = 'panel-name';
    name.textContent = panel.name || panel.ifc_type || panel.category;

    const layer = document.createElement('span');
    layer.className = 'panel-layer';
    const layerDot = document.createElement('span');
    layerDot.className = 'panel-layer-dot';
    layerDot.style.background = layerCssColor(panel.layer);
    const layerText = document.createElement('span');
    layerText.textContent = panel.disabled ? 'DÉSACTIVÉ' : panel.layer;
    layer.appendChild(layerDot);
    layer.appendChild(layerText);

    const toggle = document.createElement('button');
    toggle.type = 'button';
    toggle.className = panel.disabled ? 'panel-toggle on' : 'panel-toggle off';
    toggle.textContent = panel.disabled ? 'ON' : 'OFF';
    toggle.title = panel.disabled ? 'Réactiver ce panneau' : 'Désactiver ce panneau';
    toggle.addEventListener('click', event => {
      event.stopPropagation();
      setPanelDisabled(panel.id, !panel.disabled);
    });

    row.appendChild(chip);
    row.appendChild(name);
    row.appendChild(layer);
    row.appendChild(toggle);
    row.addEventListener('click', () => {
      if (!panel.disabled) selectPanel(panel.id);
    });
    panelListEl.appendChild(row);
  }
  inspectionCard.classList.remove('hidden');
  renderSelection();
}

function selectPanel(panelId) {
  const panel = panelsById.get(panelId);
  if (!panel || panel.disabled) return;
  clearSelectedBeams();
  if (interfaceMode) {
    if (selectedPanelIds.includes(panelId)) {
      selectedPanelIds = selectedPanelIds.filter(id => id !== panelId);
    } else if (selectedPanelIds.length < 2) {
      selectedPanelIds = [...selectedPanelIds, panelId];
    } else {
      selectedPanelIds = [selectedPanelIds[1], panelId];
    }
  } else {
    selectedPanelIds = [panelId];
    // Outside interface mode: a single-panel click auto-fills the truss
    // form (length, height, n_bays for ~45° diagonals).
    if (isTrussEligiblePanel(panel)) {
      autoFillTrussFromPanel(panel);
    } else if (openingHeaderEligiblePanel(panel)) {
      trussSourcePanelFrame = null;
      activeTrussFrame = null;
      setOpeningHeaderStatus('Ouverture selectionnee: applique ou retire le doublage.');
    } else {
      trussSourcePanelFrame = null;
      activeTrussFrame = null;
      setTrussStatus('Seuls les contours fermes du calque FERME acceptent des treillis.', 'error');
    }
  }
  renderSelection();
}

// Snapshot of the geometry of the LAST clicked panel, used by the truss
// "Add" handler to place the diagonals in that panel's plane.
let trussSourcePanelFrame = null;
let activeTrussFrame = null;

// Debug overlay: the OBB that panelRectangleFrame computed for the last
// clicked panel. Drawn in cyan so the user can verify it matches the
// actual IFC panel boundary.
const trussDebugGroup = new THREE.Group();
scene.add(trussDebugGroup);

function clearTrussDebug() {
  while (trussDebugGroup.children.length) {
    const c = trussDebugGroup.children.pop();
    if (c.geometry) c.geometry.dispose();
    if (c.material) c.material.dispose();
  }
}

function drawTrussDebugRect(origin, along, up, L, H) {
  clearTrussDebug();
  const o = new THREE.Vector3(origin[0], origin[1], origin[2]);
  const a = new THREE.Vector3(along[0], along[1], along[2]).multiplyScalar(L);
  const u = new THREE.Vector3(up[0], up[1], up[2]).multiplyScalar(H);
  const p1 = o.clone();
  const p2 = o.clone().add(a);
  const p3 = o.clone().add(a).add(u);
  const p4 = o.clone().add(u);
  const mat = new THREE.LineBasicMaterial({ color: 0x33ddff, linewidth: 3 });
  const geom = new THREE.BufferGeometry().setFromPoints([p1, p2, p3, p4, p1]);
  trussDebugGroup.add(new THREE.Line(geom, mat));
  // Mark the origin with a bright sphere so we know which corner is "0,0"
  const originMat = new THREE.MeshBasicMaterial({ color: 0x66ff66 });
  const originGeom = new THREE.SphereGeometry(0.05, 8, 8);
  const originMesh = new THREE.Mesh(originGeom, originMat);
  originMesh.position.copy(o);
  trussDebugGroup.add(originMesh);
}

function formatExactMeterInput(value) {
  const number = Number(value);
  if (!Number.isFinite(number)) return '0';
  const text = number.toPrecision(15);
  return text.includes('e') ? text : text.replace(/\.?0+$/, '');
}

const TRUSS_TARGET_ANGLE_DEG = 45;
const TRUSS_ANGLE_TOLERANCE_DEG = 10;
const TRUSS_MAX_BAYS = 40;

function computeAutoTrussBays(lengthM, heightM) {
  const L = Number(lengthM);
  const H = Number(heightM);
  if (!Number.isFinite(L) || !Number.isFinite(H) || L <= 0 || H <= 0) {
    return { ok: false, error: 'Dimensions de treillis invalides' };
  }
  let best = null;
  for (let n = 1; n <= TRUSS_MAX_BAYS; n += 1) {
    const angle = Math.atan2(H, L / (2 * n)) * 180 / Math.PI;
    const delta = Math.abs(angle - TRUSS_TARGET_ANGLE_DEG);
    if (!best || delta < best.delta || (Math.abs(delta - best.delta) < 1e-9 && n < best.n)) {
      best = { n, angle, delta, diagonals: 2 * n };
    }
  }
  if (!best || (best.n !== 1 && best.delta > TRUSS_ANGLE_TOLERANCE_DEG)) {
    return {
      ok: false,
      n: best ? best.n : 0,
      angle: best ? best.angle : 0,
      error: best
        ? `Aucune repartition ne garde les diagonales entre 35 et 55 deg (meilleur N=${best.n}, angle=${best.angle.toFixed(1)} deg)`
        : 'Dimensions de treillis invalides',
    };
  }
  return {
    ok: true,
    forcedSinglePair: best.n === 1 && best.delta > TRUSS_ANGLE_TOLERANCE_DEG,
    ...best,
  };
}

function syncAutoTrussBaysFromInputs() {
  if (!trussBaysInput || !trussLengthInput || !trussHeightInput) return null;
  const auto = computeAutoTrussBays(
    parseFloat(trussLengthInput.value),
    parseFloat(trussHeightInput.value),
  );
  if (auto.ok) trussBaysInput.value = auto.n;
  return auto;
}

function trussFrameFromPanelBeams(panel) {
  const beams = currentBeams.filter((beam) =>
    (beam.panel_ids || []).includes(panel.id)
  );
  if (beams.length < 2) return null;

  const points = [];
  for (const beam of beams) {
    points.push(new THREE.Vector3(...beam.p1));
    points.push(new THREE.Vector3(...beam.p2));
  }
  const normal = new THREE.Vector3(...(panel.normal || [0, 0, 1])).normalize();
  if (normal.lengthSq() < 1e-12) return null;

  const worldZ = new THREE.Vector3(0, 0, 1);
  let up = worldZ.clone().addScaledVector(normal, -worldZ.dot(normal));
  let along = null;

  if (up.length() > 0.25) {
    up.normalize();
    if (up.dot(worldZ) < 0) up.multiplyScalar(-1);
    along = new THREE.Vector3().crossVectors(up, normal).normalize();
  } else {
    let bestDir = null;
    let bestLen = 0;
    for (const beam of beams) {
      const dir = new THREE.Vector3(...beam.p2).sub(new THREE.Vector3(...beam.p1));
      dir.addScaledVector(normal, -dir.dot(normal));
      const len = dir.length();
      if (len > bestLen) {
        bestLen = len;
        bestDir = dir.normalize();
      }
    }
    if (!bestDir || bestLen < 1e-6) return null;
    along = bestDir;
    up = new THREE.Vector3().crossVectors(normal, along).normalize();
  }

  if (!along || along.lengthSq() < 1e-12 || up.lengthSq() < 1e-12) return null;
  along.normalize();
  up.addScaledVector(along, -up.dot(along)).normalize();

  const ref = points[0];
  const rails = [];
  for (const beam of beams) {
    const p1 = new THREE.Vector3(...beam.p1);
    const p2 = new THREE.Vector3(...beam.p2);
    const axis = new THREE.Vector3().subVectors(p2, p1);
    axis.addScaledVector(normal, -axis.dot(normal));
    const len = axis.length();
    if (len < 0.005) continue;
    const dir = axis.clone().normalize();
    if (Math.abs(dir.dot(along)) < 0.92) continue;
    const d1 = p1.clone().sub(ref);
    const d2 = p2.clone().sub(ref);
    const u1 = d1.dot(along);
    const u2 = d2.dot(along);
    const v1 = d1.dot(up);
    const v2 = d2.dot(up);
    if (Math.abs(v2 - v1) > Math.max(0.002, len * 0.01)) continue;
    rails.push({
      uMin: Math.min(u1, u2),
      uMax: Math.max(u1, u2),
      u1,
      u2,
      v: (v1 + v2) * 0.5,
      weight: len,
      p1,
      p2,
    });
  }

  if (rails.length >= 2) {
    rails.sort((a, b) => a.v - b.v);
    const extremeGroup = (startIndex, step) => {
      const baseV = rails[startIndex].v;
      const selected = [];
      for (let i = startIndex; i >= 0 && i < rails.length; i += step) {
        if (Math.abs(rails[i].v - baseV) > 0.08) break;
        selected.push(rails[i]);
      }
      const weight = selected.reduce((sum, item) => sum + item.weight, 0) || 1;
      return {
        v: selected.reduce((sum, item) => sum + item.v * item.weight, 0) / weight,
        uMin: Math.min(...selected.map(item => item.uMin)),
        uMax: Math.max(...selected.map(item => item.uMax)),
        rail: selected.reduce((best, item) =>
          item.weight > best.weight ? item : best, selected[0]),
      };
    };
    const pointOnRail = (rail, uValue) => {
      const denom = rail.u2 - rail.u1;
      if (Math.abs(denom) < 1e-12) {
        return rail.p1.clone().add(rail.p2).multiplyScalar(0.5);
      }
      const t = (uValue - rail.u1) / denom;
      return rail.p1.clone().add(rail.p2.clone().sub(rail.p1).multiplyScalar(t));
    };
    const bottom = extremeGroup(0, 1);
    const top = extremeGroup(rails.length - 1, -1);
    let uMin = Math.max(bottom.uMin, top.uMin);
    let uMax = Math.min(bottom.uMax, top.uMax);
    if (uMax - uMin < 0.005) {
      uMin = Math.min(bottom.uMin, top.uMin);
      uMax = Math.max(bottom.uMax, top.uMax);
    }
    const bottomStart = pointOnRail(bottom.rail, uMin);
    const bottomEnd = pointOnRail(bottom.rail, uMax);
    const topStart = pointOnRail(top.rail, uMin);
    const exactAlong = bottomEnd.clone().sub(bottomStart);
    const L = exactAlong.length();
    if (L > 0) exactAlong.normalize();
    const exactUp = topStart.clone().sub(bottomStart);
    exactUp.addScaledVector(exactAlong, -exactUp.dot(exactAlong));
    const H = exactUp.length();
    if (L >= 0.005 && H >= 0.005) {
      exactUp.normalize();
      return {
        L,
        H,
        origin: bottomStart.toArray(),
        along: exactAlong.toArray(),
        up: exactUp.toArray(),
        source: 'chord_axes',
      };
    }
  }

  let uMin = Infinity, uMax = -Infinity, vMin = Infinity, vMax = -Infinity;
  for (const point of points) {
    const d = point.clone().sub(ref);
    const u = d.dot(along);
    const v = d.dot(up);
    uMin = Math.min(uMin, u);
    uMax = Math.max(uMax, u);
    vMin = Math.min(vMin, v);
    vMax = Math.max(vMax, v);
  }

  const L = uMax - uMin;
  const H = vMax - vMin;
  if (L < 0.1 || H < 0.1) return null;

  const origin = ref.clone()
    .addScaledVector(along, uMin)
    .addScaledVector(up, vMin);
  return {
    L,
    H,
    origin: origin.toArray(),
    along: along.toArray(),
    up: up.toArray(),
    source: 'beam_bbox',
  };
}

function trussFrameFromServer(panel) {
  const frame = panel && panel.truss_frame;
  if (!frame || !Array.isArray(frame.origin_m) ||
      !Array.isArray(frame.along_dir) || !Array.isArray(frame.up_dir)) {
    return null;
  }
  const L = Number(frame.length_m);
  const H = Number(frame.height_m);
  if (!Number.isFinite(L) || !Number.isFinite(H) || L <= 0 || H <= 0) {
    return null;
  }
  return {
    L,
    H,
    origin: [...frame.origin_m],
    along: [...frame.along_dir],
    up: [...frame.up_dir],
    source: frame.source || 'server',
  };
}

function trussFrameForPanel(panel) {
  return trussFrameFromServer(panel) || trussFrameFromPanelBeams(panel) || panelRectangleFrame(panel);
}

function isFermePanel(panel) {
  return String(panel?.layer || '').trim().toUpperCase() === 'FERME';
}

function isTrussEligiblePanel(panel) {
  return !!panel &&
    !panel.disabled &&
    isFermePanel(panel) &&
    !panel.is_void &&
    Array.isArray(panel.points) &&
    panel.points.length >= 4;
}

function normalizeTrussFrame(frame) {
  if (!frame || !frame.origin_m || !frame.along_dir || !frame.up_dir) return null;
  return {
    origin_m: [...frame.origin_m],
    along_dir: [...frame.along_dir],
    up_dir: [...frame.up_dir],
    source_panel_id: frame.source_panel_id || frame.panel_id || null,
    L_m: frame.L_m || null,
    H_m: frame.H_m || null,
  };
}

function selectTrussProfileMatchingPanel(panel) {
  // Find a truss-profile dropdown option whose key/label matches the
  // panel's chord profile so newly generated diagonals inherit it.
  // If no match is found, ADD a new option to the dropdown with the
  // panel's profile signature and select it.
  if (!trussProfileSelect || !panel) return;
  const candidates = [
    String(panel.profile || '').trim(),
    String(panel.section || '').trim(),
  ].filter(Boolean);
  if (!candidates.length) return;
  const numericSig = (s) => {
    const m = String(s || '').toUpperCase()
      .match(/(\d+)\D+(\d+)\D+(\d+)\D+(\d+(?:[.,_]\d+)?)/);
    if (!m) return null;
    return {
      sig: `${m[1]}X${m[2]}X${m[3]}X${m[4].replace(/[,_]/, '.')}`,
      H: parseInt(m[1], 10),
      B: parseInt(m[2], 10),
      lip: parseInt(m[3], 10),
      t: m[4].replace(/[,_]/, '.'),
    };
  };
  const targets = candidates.map(numericSig).filter(Boolean);
  if (!targets.length) return;
  // Try to find a matching option
  for (const opt of Array.from(trussProfileSelect.options)) {
    const optSigs = [numericSig(opt.value), numericSig(opt.textContent)]
      .filter(Boolean).map((x) => x.sig);
    if (targets.some((t) => optSigs.includes(t.sig))) {
      trussProfileSelect.value = opt.value;
      return;
    }
  }
  // No match: synthesize a new option from the panel's profile signature.
  // Backend will parse dimensions from the key when it's not in the catalog.
  const tgt = targets[0];
  const family = candidates.some((c) =>
    /^(?:CD|DC)-SWEELCO/i.test(c)
    || /^(?:C-SWEELCO)?(?:CD|DC)/i.test(c)) ? 'CD' : 'C';
  const desig = `${tgt.H}x${tgt.B}x${tgt.lip}x${tgt.t.replace('.', ',')}`;
  const key = `${family}:${desig}`;
  const opt = document.createElement('option');
  opt.value = key;
  opt.textContent = (family === 'CD' ? 'DC-' : '') + desig;
  trussProfileSelect.appendChild(opt);
  trussProfileSelect.value = key;
}

function autoFillTrussFromPanel(panel) {
  if (!isTrussEligiblePanel(panel)) {
    trussSourcePanelFrame = null;
    activeTrussFrame = null;
    setTrussStatus('Selectionne un contour ferme du calque FERME pour ajouter un treillis.', 'error');
    return false;
  }
  const frame = trussFrameForPanel(panel);
  if (!frame) return false;
  const { L, H, origin, along, up } = frame;
  if (L <= 0 || H <= 0) return false;
  const auto = computeAutoTrussBays(L, H);
  if (!auto.ok) {
    trussSourcePanelFrame = null;
    activeTrussFrame = null;
    setTrussStatus(auto.error, 'error');
    return false;
  }
  clearTrussDebug();
  if (trussLengthInput) trussLengthInput.value = formatExactMeterInput(L);
  if (trussHeightInput) trussHeightInput.value = formatExactMeterInput(H);
  if (trussOrientationSel) trussOrientationSel.value = 'horizontal';
  if (trussInclineRow) trussInclineRow.style.display = 'none';
  if (trussRotXInput) trussRotXInput.value = 0;
  if (trussRotYInput) trussRotYInput.value = 0;
  if (trussRotZInput) trussRotZInput.value = 0;
  if (trussExportChordsChk) trussExportChordsChk.checked = false;
  if (trussBaysInput) trussBaysInput.value = auto.n;
  // Match the panel's chord profile in the truss profile dropdown so the
  // generated diagonals use the SAME C section as the existing contour
  // (e.g. panel in C89 -> diagonals in C89).
  selectTrussProfileMatchingPanel(panel);
  trussSourcePanelFrame = {
    panel_id: panel.id,
    source_panel_id: panel.id,
    origin_m: origin,
    along_dir: along,
    up_dir: up,
    L_m: L,
    H_m: H,
  };
  activeTrussFrame = normalizeTrussFrame(trussSourcePanelFrame);
  const angleNote = auto.forcedSinglePair ? ', 1 paire hors plage acceptee' : '';
  setTrussStatus(
    `Panneau ${panel.display}: L=${L.toFixed(3)}m H=${H.toFixed(3)}m -> `
    + `N=${auto.n}, ${auto.diagonals} diagonales, angle=${auto.angle.toFixed(1)} deg${angleNote}`,
    'ok'
  );
  return true;
}

function panelRectangleFrame(panel) {
  // Compute the oriented frame of the panel rectangle. Two modes:
  //   1. Exactly 4 corner points (typical SCIA closed contour): take the
  //      longest perimeter edge as the "along" axis and the adjacent edge
  //      as the "up" axis. Bit-exact alignment with the panel's nodes.
  //   2. More than 4 points (intermediate vertices from IFC inserts): PCA
  //      of the points projected to the panel plane.
  // Returns { L, H, origin, along, up } where:
  //   L, H : long / short dimensions in metres
  //   along, up : in-plane unit vectors (along the long axis, perp in plane)
  //   origin : world point at the (u_min, v_min) corner (m)
  const pts = panel && panel.points;
  if (!Array.isArray(pts) || pts.length < 3) return null;

  // ---- Mode 1: exactly 4 corners ----
  if (pts.length === 4) {
    let bestIdx = 0, bestLen = 0;
    const edgeLen = [];
    for (let i = 0; i < 4; i++) {
      const a = pts[i], b = pts[(i + 1) % 4];
      const dx = b[0] - a[0], dy = b[1] - a[1], dz = b[2] - a[2];
      const l = Math.sqrt(dx * dx + dy * dy + dz * dz);
      edgeLen.push(l);
      if (l > bestLen) { bestLen = l; bestIdx = i; }
    }
    const i0 = bestIdx;             // start of longest edge
    const i1 = (i0 + 1) % 4;        // end of longest edge
    const iPrev = (i0 + 3) % 4;     // previous corner -> adjacent edge from i0
    const L = edgeLen[i0];
    const H = edgeLen[iPrev];
    const a0 = pts[i0], a1 = pts[i1], aPrev = pts[iPrev];
    const along_v = [a1[0] - a0[0], a1[1] - a0[1], a1[2] - a0[2]];
    const along = [along_v[0] / L, along_v[1] / L, along_v[2] / L];
    const up_v = [aPrev[0] - a0[0], aPrev[1] - a0[1], aPrev[2] - a0[2]];
    const up = [up_v[0] / H, up_v[1] / H, up_v[2] / H];
    const origin = [a0[0], a0[1], a0[2]];
    console.log('panelRectangleFrame[4-corner]:',
      { L, H, origin, along, up, edgeLen, bestIdx });
    return { L, H, origin, along, up };
  }

  console.log('panelRectangleFrame[PCA-fallback]: pts.length=', pts.length);
  // Normalize panel normal
  const nRaw = panel.normal || [0, 0, 1];
  let n_norm = Math.sqrt(nRaw[0] ** 2 + nRaw[1] ** 2 + nRaw[2] ** 2);
  if (n_norm < 1e-9) return null;
  const n = [nRaw[0] / n_norm, nRaw[1] / n_norm, nRaw[2] / n_norm];
  // Build an arbitrary in-plane basis (tx, ty) so we can express each pt
  // as (u, v). Use the world axis least aligned with n to seed tx.
  let seed = Math.abs(n[0]) < Math.abs(n[1])
    ? (Math.abs(n[0]) < Math.abs(n[2]) ? [1, 0, 0] : [0, 0, 1])
    : (Math.abs(n[1]) < Math.abs(n[2]) ? [0, 1, 0] : [0, 0, 1]);
  let tx = [
    seed[0] - (seed[0] * n[0] + seed[1] * n[1] + seed[2] * n[2]) * n[0],
    seed[1] - (seed[0] * n[0] + seed[1] * n[1] + seed[2] * n[2]) * n[1],
    seed[2] - (seed[0] * n[0] + seed[1] * n[1] + seed[2] * n[2]) * n[2],
  ];
  let tx_len = Math.sqrt(tx[0] ** 2 + tx[1] ** 2 + tx[2] ** 2);
  if (tx_len < 1e-9) return null;
  tx = [tx[0] / tx_len, tx[1] / tx_len, tx[2] / tx_len];
  // ty = n cross tx
  const ty = [
    n[1] * tx[2] - n[2] * tx[1],
    n[2] * tx[0] - n[0] * tx[2],
    n[0] * tx[1] - n[1] * tx[0],
  ];
  // Project each point to (u, v) in the (tx, ty) basis with origin pts[0]
  const ref = pts[0];
  const uv = pts.map((p) => {
    const dx = p[0] - ref[0], dy = p[1] - ref[1], dz = p[2] - ref[2];
    return [
      dx * tx[0] + dy * tx[1] + dz * tx[2],
      dx * ty[0] + dy * ty[1] + dz * ty[2],
    ];
  });
  // PCA: find the principal direction in 2D
  let cx = 0, cy = 0;
  for (const p of uv) { cx += p[0]; cy += p[1]; }
  cx /= uv.length; cy /= uv.length;
  let sxx = 0, sxy = 0, syy = 0;
  for (const p of uv) {
    const dx = p[0] - cx, dy = p[1] - cy;
    sxx += dx * dx; sxy += dx * dy; syy += dy * dy;
  }
  const trace = sxx + syy;
  const det = sxx * syy - sxy * sxy;
  const disc = Math.sqrt(Math.max(0, (trace * trace) / 4 - det));
  const lambda1 = trace / 2 + disc;  // larger eigenvalue
  let ex, ey;
  if (Math.abs(sxy) > 1e-12) {
    ex = lambda1 - syy;
    ey = sxy;
  } else if (sxx >= syy) {
    ex = 1; ey = 0;
  } else {
    ex = 0; ey = 1;
  }
  const elen = Math.sqrt(ex * ex + ey * ey);
  if (elen < 1e-9) return null;
  ex /= elen; ey /= elen;
  // Re-project each point onto the PCA-aligned 2D frame to get bbox
  let u_min = Infinity, u_max = -Infinity, v_min = Infinity, v_max = -Infinity;
  for (const p of uv) {
    const du = p[0] - 0, dv = p[1] - 0;   // relative to ref (uv already is)
    const u = du * ex + dv * ey;
    const v = du * (-ey) + dv * ex;       // rotate -90 deg for perpendicular
    if (u < u_min) u_min = u;
    if (u > u_max) u_max = u;
    if (v < v_min) v_min = v;
    if (v > v_max) v_max = v;
  }
  const L = u_max - u_min;
  const H = v_max - v_min;
  // Back to 3D: along = ex * tx + ey * ty; up = -ey * tx + ex * ty
  const along = [
    ex * tx[0] + ey * ty[0],
    ex * tx[1] + ey * ty[1],
    ex * tx[2] + ey * ty[2],
  ];
  const up = [
    -ey * tx[0] + ex * ty[0],
    -ey * tx[1] + ex * ty[1],
    -ey * tx[2] + ex * ty[2],
  ];
  let origin = [
    ref[0] + u_min * along[0] + v_min * up[0],
    ref[1] + u_min * along[1] + v_min * up[1],
    ref[2] + u_min * along[2] + v_min * up[2],
  ];
  let outL = L;
  let outH = H;
  let outAlong = along;
  let outUp = up;

  // For walls and frames, use the most vertical in-plane axis as local "up"
  // and force it to point toward global +Z. This keeps the diagonals inside
  // the frame instead of starting from the top chord and projecting outside.
  if (Math.max(Math.abs(along[2]), Math.abs(up[2])) > 0.35) {
    if (Math.abs(along[2]) > Math.abs(up[2])) {
      outAlong = up;
      outUp = along;
      outL = H;
      outH = L;
    }
    if (outUp[2] < 0) {
      origin = [
        origin[0] + outUp[0] * outH,
        origin[1] + outUp[1] * outH,
        origin[2] + outUp[2] * outH,
      ];
      outUp = [-outUp[0], -outUp[1], -outUp[2]];
    }
  }
  return { L: outL, H: outH, origin, along: outAlong, up: outUp };
}

function scoreTrussTargetPanel(panel) {
  if (!isTrussEligiblePanel(panel)) return null;
  const frame = trussFrameForPanel(panel);
  if (!frame || frame.L < 0.05 || frame.H < 0.05) return null;
  const auto = computeAutoTrussBays(frame.L, frame.H);
  if (!auto.ok) return null;
  const label = `${panel.layer || ''} ${panel.name || ''} ${panel.category || ''}`.toLowerCase();
  let score = frame.L * frame.H;
  if (/mur|wall/.test(label)) score *= 2.0;
  if (/plancher|floor|slab|roof|toit/.test(label)) score *= 0.8;
  return { panel, frame, score };
}

function findTrussTargetPanels(panels) {
  const candidates = (Array.isArray(panels) ? panels : [])
    .map(scoreTrussTargetPanel)
    .filter(Boolean)
    .sort((a, b) => b.score - a.score);
  return candidates.map(({ panel }) => panel);
}

async function autoInsertTrussesInDetectedFrames(panels) {
  if (trussList.length > 0) return;
  const targetPanels = findTrussTargetPanels(panels);
  if (!targetPanels.length) return;
  trussList = [];
  for (const panel of targetPanels) {
    selectedPanelIds = [panel.id];
    if (!autoFillTrussFromPanel(panel)) {
      trussSourcePanelFrame = null;
      continue;
    }
    const p = trussFormPayload(trussList.length);
    p.export_chords = false;
    trussList.push(p);
    trussSourcePanelFrame = null;
  }
  if (!trussList.length) return;
  selectedPanelIds = [trussList[0].source_panel_id || targetPanels[0].id];
  activeTrussFrame = normalizeTrussFrame(trussList[0]);
  populateTrussForm(trussList[0]);
  setTrussEditingIndex(0);
  renderSelection();
  renderTrussList();
  await refreshTrussPreview();
  setTrussStatus(
    `${trussList.length} treillis ajoutés : un par contour rectangulaire`,
    'ok'
  );
}

function selectBeam(beam, additive = false) {
  if (!beam) return;
  if (selectionMode === 'beam' && additive) {
    const names = new Set(selectedBeamNames);
    if (names.has(beam.name)) {
      names.delete(beam.name);
      selectedBeamNames = [...names];
      const remaining = selectedBeamList();
      selectedBeam = remaining[remaining.length - 1] || null;
    } else {
      selectedBeamNames = [...names, beam.name];
      selectedBeam = beam;
    }
  } else {
    setSelectedBeams([beam], beam);
  }
  const ids = (beam.panel_ids || []).filter(id => panelsById.has(id));
  if (interfaceMode) {
    const next = ids.find(id => !selectedPanelIds.includes(id));
    if (next) {
      selectedPanelIds = selectedPanelIds.length < 2
        ? [...selectedPanelIds, next]
        : [selectedPanelIds[1], next];
    }
  } else if (selectionMode === 'beam') {
    // In bar-selection mode, do NOT auto-select the parent panel — the user
    // wants the bar isolated. The selection card will still describe the bar
    // via selectedBeam.
    selectedPanelIds = [];
  } else {
    selectedPanelIds = ids.length ? ids : [];
    if (selectedPanelIds.length === 1) {
      const panel = panelsById.get(selectedPanelIds[0]);
      if (isTrussEligiblePanel(panel)) autoFillTrussFromPanel(panel);
      else {
        trussSourcePanelFrame = null;
        activeTrussFrame = null;
      }
    }
  }
  renderSelection();
}

function renderSelection() {
  selectedPanelIds = selectedPanelIds.filter(id => {
    const panel = panelsById.get(id);
    return panel && !panel.disabled;
  });
  refreshSelectedBeam();
  showSelectionHighlight(selectedPanelIds, selectedBeamList());
  for (const row of panelListEl.querySelectorAll('.panel-row')) {
    const id = row.dataset.panelId;
    row.classList.toggle('active', selectedPanelIds.includes(id));
    row.classList.toggle('interface-a', interfaceMode && selectedPanelIds[0] === id);
    row.classList.toggle('interface-b', interfaceMode && selectedPanelIds[1] === id);
  }
  interfaceModeBtn.classList.toggle('active', interfaceMode);
  renderSelectedPanelInfo();
  setPanelCutButtonEnabled();
  updateInterfacePreview();
  updateInterfaceModeButton();
  updateLocalExportButton();
  updateSciaUpdateExportButton();
  syncPanelFramingInputsFromSelection();
  updatePanelFramingControls();
  updateLoadPanelDirectionButton();
  updateLoadPanelWindControls();
  updateBeamDoublingControls();
  buildProfileGlyphs();
}

function updateInterfaceModeButton() {
  if (!interfaceModeBtn) return;
  if (interfaceActionInProgress) {
    interfaceModeBtn.textContent = 'Validation...';
    return;
  }
  if (interfaceMode && lastInterfaceCandidate) {
    interfaceModeBtn.textContent = 'Valider';
    return;
  }
  interfaceModeBtn.textContent = interfaceMode ? 'Interface ON' : 'Interface';
}

function updateLocalExportButton() {
  if (!localExportBtn) return;
  const hasBeamPanel = selectedBeamList().some(beam => (beam.panel_ids || []).length > 0);
  localExportBtn.disabled = currentBeams.length === 0
    || (selectedPanelIds.length === 0 && !hasBeamPanel);
}

function updateSciaUpdateExportButton() {
  if (!sciaUpdateExportBtn) return;
  sciaUpdateExportBtn.disabled = currentBeams.length === 0;
}

function renderSelectedPanelInfo() {
  panelSelectedEl.innerHTML = '';
  const selectedBeams = selectedBeamList();
  panelSelectedEl.classList.toggle('selected-beam', !selectedPanelIds.length && selectedBeams.length > 0);
  panelSelectedEl.classList.toggle('selected-panel', selectedPanelIds.length > 0);
  if (!selectedPanelIds.length) {
    if (!selectedBeams.length) {
      panelSelectedEl.textContent = 'Aucune sélection';
      return;
    }
    const firstBeam = selectedBeams[0];
    const title = document.createElement('div');
    title.className = 'panel-title';
    const chip = document.createElement('span');
    chip.className = 'panel-chip';
    chip.textContent = selectedBeams.length === 1 ? (firstBeam.name || 'Barre') : `${selectedBeams.length}x`;
    title.appendChild(chip);
    title.appendChild(document.createTextNode(
      selectedBeams.length === 1
        ? `Barre selectionnee - ${firstBeam.layer || 'Barre'}`
        : 'Barres selectionnees',
    ));
    panelSelectedEl.appendChild(title);

    const data = document.createElement('div');
    data.className = 'panel-data';
    const layers = [...new Set(selectedBeams.map(beam => beam.layer || '').filter(Boolean))];
    const profiles = [...new Set(selectedBeams.map(beam => beam.profile || beam.section || '').filter(Boolean))];
    const releaseLabels = [...new Set(selectedBeams.map(beam => releaseLabel(beam.release_ends)))];
    const activeNames = new Set(beamDoublingNames());
    const doubledCount = selectedBeamDoublingNames().filter(name => activeNames.has(name)).length;
    const rows = [
      ['Nombre', String(selectedBeams.length)],
      ['Calque', layers.length === 1 ? layers[0] : `${layers.length} calques`],
      ['Profil', profiles.length === 1 ? profiles[0] : `${profiles.length} profils`],
      ['Rotule', releaseLabels.length === 1 ? releaseLabels[0] : 'Mixte'],
      ['Doublee', doubledCount === selectedBeams.length ? 'Oui' : (doubledCount ? `${doubledCount}/${selectedBeams.length}` : 'Non')],
    ];
    for (const [label, value] of rows) {
      const k = document.createElement('span');
      k.textContent = label;
      const v = document.createElement('span');
      v.textContent = value;
      data.appendChild(k);
      data.appendChild(v);
    }
    panelSelectedEl.appendChild(data);
    return;
  }
  const panels = selectedPanelIds.map(id => panelsById.get(id)).filter(Boolean);
  if (!panels.length) {
    panelSelectedEl.textContent = 'Aucune sélection';
    return;
  }
  const first = panels[0];
  const title = document.createElement('div');
  title.className = 'panel-title';
  const chip = document.createElement('span');
  chip.className = 'panel-chip';
  chip.textContent = panels.map(panel => panel.display).join(' + ');
  title.appendChild(chip);
  title.appendChild(document.createTextNode(first.name || first.ifc_type || first.category));
  panelSelectedEl.appendChild(title);

  const data = document.createElement('div');
  data.className = 'panel-data';
  const rows = [
    ['Calque', first.layer],
    ['Profil', first.profile],
  ];
  const panelFramingConfig = panelFramingConfigForPanel(first.id);
  if (panelFramingConfig) {
    const direction = normalizePanelDirection(
      panelFramingConfig.direction,
      defaultPanelDirectionForLayer(first.layer),
    );
    rows.push([
      'Sens pannes',
      direction === 'short' ? 'Largeur' : (direction === 'auto' ? 'Rail bas' : 'Longueur'),
    ]);
    rows.push(['Sens C', panelFramingConfig.profile_flip ? 'Inverse' : 'Normal']);
  }
  if (openingHeaderEligiblePanel(first)) {
    rows.push([
      'Chevetre double',
      openingHeaderDoublingIds().includes(first.id) ? 'Oui' : 'Non',
    ]);
  }
  if (loadPanelWindEligible(first)) {
    rows.push([
      'Vent',
      currentLoadDistributionPanels.enabled
        ? (loadPanelWindExcluded(first.id) ? 'Non' : 'Oui')
        : 'Inactif',
    ]);
  }
  if (loadPanelDirectionEligible(first)) {
    rows.push([
      'Direction charge',
      LOAD_PANEL_DIRECTION_LABELS[loadPanelDirectionForPanel(first.id)],
    ]);
  }
  if (selectedBeam) {
    rows.push(['Barre', selectedBeam.name || '']);
    rows.push(['Rotule', releaseLabel(selectedBeam.release_ends)]);
    rows.push(['Doublee', selectedBeamIsDoubled() ? 'Oui' : 'Non']);
  }
  for (const [label, value] of rows) {
    const k = document.createElement('span');
    k.textContent = label;
    const v = document.createElement('span');
    v.textContent = value;
    data.appendChild(k);
    data.appendChild(v);
  }
  panelSelectedEl.appendChild(data);
}

async function setPanelDisabled(panelId, disabled) {
  setStatus(disabled ? 'Désactivation du panneau…' : 'Réactivation du panneau…');
  try {
    const resp = await fetch('/api/panels/disable', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ panel_id: panelId, disabled }),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || !data.ok) {
      throw new Error(data.error || 'Modification panneau impossible');
    }
    currentBeams = data.beams || [];
    currentSupports = data.supports || [];
    currentPanels = data.panels || [];
    if (disabled) {
      selectedPanelIds = selectedPanelIds.filter(id => id !== panelId);
      clearSelectedBeams();
    }
    buildBeams(currentBeams, currentLayerColors);
    buildPanelOutlines(currentPanels);
    renderPanelInspector(currentPanels);
    setOpeningHeaderDoublingState(data.opening_header_doubling || currentOpeningHeaderDoubling);
    setBeamDoublingState(data.beam_doubling || currentBeamDoubling);
    setMurExtFootReleaseState(data.mur_ext_foot_releases || currentMurExtFootReleases);
    setLoadDistributionPanelState(data.load_distribution_panels || currentLoadDistributionPanels);
    buildProfileGlyphs();
    setStatus(disabled ? 'Panneau désactivé.' : 'Panneau réactivé.', 'ok');
  } catch (error) {
    setStatus(error.message || 'Modification panneau impossible', 'error');
  }
}

function planeForPanel(panel) {
  const normal = new THREE.Vector3(...panel.normal).normalize();
  const point = new THREE.Vector3(...panel.points[0]);
  return { normal, offset: normal.dot(point) };
}

function panelPlanarityError(panel) {
  const plane = planeForPanel(panel);
  let maxError = 0;
  for (const point of panel.points) {
    const p = new THREE.Vector3(...point);
    maxError = Math.max(maxError, Math.abs(plane.normal.dot(p) - plane.offset));
  }
  return maxError;
}

function intersectionLine(panelA, panelB) {
  const a = planeForPanel(panelA);
  const b = planeForPanel(panelB);
  const direction = new THREE.Vector3().crossVectors(a.normal, b.normal);
  const denom = direction.lengthSq();
  if (denom < PLANE_PARALLEL_EPS) {
    const separation = Math.abs(b.normal.dot(new THREE.Vector3(...panelA.points[0])) - b.offset);
    return {
      error: separation <= PANEL_PLANARITY_TOL
        ? 'Plans confondus : pas de droite unique'
        : 'Plans paralleles : pas de droite',
    };
  }
  const term1 = new THREE.Vector3().crossVectors(b.normal, direction).multiplyScalar(a.offset);
  const term2 = new THREE.Vector3().crossVectors(direction, a.normal).multiplyScalar(b.offset);
  const point = term1.add(term2).multiplyScalar(1 / denom);
  const dot = Math.min(1, Math.abs(a.normal.dot(b.normal)));
  return { point, direction: direction.normalize(), angle: THREE.MathUtils.radToDeg(Math.acos(dot)) };
}

function intervalsOnPanel(panel, linePoint, lineDir) {
  const basis = panelBasis(panel);
  const side = new THREE.Vector3().crossVectors(basis.normal, lineDir).normalize();
  if (side.lengthSq() < 1e-12) return [];
  const hits = [];
  const eps = 1e-6;
  for (let i = 0; i < basis.pts.length; i++) {
    const a = basis.pts[i];
    const b = basis.pts[(i + 1) % basis.pts.length];
    const da = new THREE.Vector3().subVectors(a, linePoint).dot(side);
    const db = new THREE.Vector3().subVectors(b, linePoint).dot(side);
    if (Math.abs(da) <= eps && Math.abs(db) <= eps) {
      hits.push(new THREE.Vector3().subVectors(a, linePoint).dot(lineDir));
      hits.push(new THREE.Vector3().subVectors(b, linePoint).dot(lineDir));
      continue;
    }
    if ((da > eps && db > eps) || (da < -eps && db < -eps)) continue;
    const denom = da - db;
    if (Math.abs(denom) <= eps) continue;
    const t = da / denom;
    if (t < -eps || t > 1 + eps) continue;
    const p = new THREE.Vector3().lerpVectors(a, b, Math.min(1, Math.max(0, t)));
    hits.push(new THREE.Vector3().subVectors(p, linePoint).dot(lineDir));
  }
  hits.sort((x, y) => x - y);
  const unique = [];
  for (const value of hits) {
    if (!unique.length || Math.abs(value - unique[unique.length - 1]) > 1e-4) unique.push(value);
  }
  const intervals = [];
  for (let i = 0; i + 1 < unique.length; i += 2) {
    if (unique[i + 1] - unique[i] > INTERFACE_MIN_LENGTH) intervals.push([unique[i], unique[i + 1]]);
  }
  return intervals;
}

function overlapIntervals(intervalsA, intervalsB) {
  const overlaps = [];
  for (const ia of intervalsA) {
    for (const ib of intervalsB) {
      const start = Math.max(ia[0], ib[0]);
      const end = Math.min(ia[1], ib[1]);
      if (end - start > INTERFACE_MIN_LENGTH) overlaps.push([start, end]);
    }
  }
  return overlaps;
}

function intervalLength(intervals) {
  return intervals.reduce((sum, [start, end]) => sum + end - start, 0);
}

function isWallPanel(panel) {
  return panel.category === 'wall' || String(panel.layer || '').startsWith('MUR');
}

function adjustedPanelToLine(panel, line) {
  const adjusted = { ...panel, points: panel.points.map(p => [...p]) };
  const basis = panelBasis(panel);
  const side = new THREE.Vector3().crossVectors(basis.normal, line.direction).normalize();
  if (side.lengthSq() < 1e-12) return null;
  const distances = basis.pts.map(p => new THREE.Vector3().subVectors(p, line.point).dot(side));
  if (Math.min(...distances) <= 0 && Math.max(...distances) >= 0) return null;
  let best = null;
  for (let i = 0; i < basis.pts.length; i++) {
    const j = (i + 1) % basis.pts.length;
    const score = (Math.abs(distances[i]) + Math.abs(distances[j])) * 0.5;
    if (!best || score < best.score) best = { score, i, j };
  }
  if (!best) return null;
  for (const idx of [best.i, best.j]) {
    const p = new THREE.Vector3(...adjusted.points[idx]);
    p.addScaledVector(side, -distances[idx]);
    adjusted.points[idx] = p.toArray();
  }
  return { panel: adjusted, distance: best.score, moved: [best.i, best.j] };
}

function buildAdjustmentCandidate(a, b, line, intervalsA, intervalsB) {
  const options = [];
  if (isWallPanel(a)) options.push({ moving: a, target: b, movingIntervals: intervalsA, targetIntervals: intervalsB });
  if (isWallPanel(b)) options.push({ moving: b, target: a, movingIntervals: intervalsB, targetIntervals: intervalsA });
  if (!options.length) options.push({ moving: a, target: b, movingIntervals: intervalsA, targetIntervals: intervalsB });

  for (const option of options) {
    if (!option.targetIntervals.length) continue;
    const adjusted = adjustedPanelToLine(option.moving, line);
    if (!adjusted) continue;
    const movingIntervals = intervalsOnPanel(adjusted.panel, line.point, line.direction);
    const overlaps = overlapIntervals(movingIntervals, option.targetIntervals);
    const total = intervalLength(overlaps);
    if (total > 0) {
      return {
        movingPanelId: option.moving.id,
        targetPanelId: option.target.id,
        distance: adjusted.distance,
        overlaps,
        total,
      };
    }
  }
  return null;
}

function drawInterfaceSegments(line, segments) {
  clearGroup(interfaceGroup);
  const positions = [];
  for (const [start, end] of segments) {
    positions.push(
      ...line.point.clone().add(line.direction.clone().multiplyScalar(start)).toArray(),
      ...line.point.clone().add(line.direction.clone().multiplyScalar(end)).toArray(),
    );
  }
  if (!positions.length) return;
  const geom = new THREE.BufferGeometry();
  geom.setAttribute('position', new THREE.Float32BufferAttribute(positions, 3));
  const mat = new THREE.LineBasicMaterial({ color: 0xffd966, depthWrite: false });
  const obj = new THREE.LineSegments(geom, mat);
  obj.renderOrder = 9;
  interfaceGroup.add(obj);
}

function interfaceKey(panelIds) {
  return [...panelIds].sort().join('|');
}

function positionsFromInterface(candidate) {
  const linePoint = new THREE.Vector3(...candidate.linePoint);
  const lineDirection = new THREE.Vector3(...candidate.lineDirection);
  const positions = [];
  for (const [start, end] of candidate.segments) {
    positions.push(
      ...linePoint.clone().add(lineDirection.clone().multiplyScalar(start)).toArray(),
      ...linePoint.clone().add(lineDirection.clone().multiplyScalar(end)).toArray(),
    );
  }
  return positions;
}

function applyServerInterface(candidate, iface) {
  if (!iface || !Array.isArray(iface.line_point) || !Array.isArray(iface.line_direction)) {
    throw new Error('Validation serveur incomplète');
  }
  candidate.linePoint = iface.line_point.map(value => value / 1000);
  candidate.lineDirection = [...iface.line_direction];
  candidate.segments = (iface.segments || []).map(([start, end]) => [start / 1000, end / 1000]);
  candidate.length = (iface.length_mm || 0) / 1000;
  if (!candidate.segments.length || candidate.length <= 0) {
    throw new Error('Aucune droite commune exploitable');
  }
  return candidate;
}

function renderValidatedInterfaces() {
  clearGroup(validatedInterfaceGroup);
  if (!validatedInterfacesEl) return;
  validatedInterfacesEl.innerHTML = '';
  validatedInterfaces.forEach((item, index) => {
    const row = document.createElement('div');
    row.className = 'interface-row';

    const chip = document.createElement('span');
    chip.className = 'panel-chip';
    chip.textContent = `I${index + 1}`;

    const name = document.createElement('span');
    name.className = 'interface-name';
    name.textContent = item.labels.join(' x ');

    const length = document.createElement('span');
    length.className = 'interface-length';
    length.textContent = formatLength(item.length);

    const remove = document.createElement('button');
    remove.type = 'button';
    remove.className = 'interface-remove';
    remove.textContent = '×';
    remove.title = item.adjustmentId
      ? 'Supprimer et restaurer le réajustement'
      : 'Supprimer cette interface';
    remove.addEventListener('click', event => {
      event.stopPropagation();
      removeValidatedInterface(index);
    });

    row.appendChild(chip);
    row.appendChild(name);
    row.appendChild(length);
    row.appendChild(remove);
    row.addEventListener('click', () => {
      clearSelectedBeams();
      selectedPanelIds = [...item.panelIds];
      interfaceMode = true;
      renderSelection();
    });
    validatedInterfacesEl.appendChild(row);

    const positions = positionsFromInterface(item);
    if (!positions.length) return;
    const geom = new THREE.BufferGeometry();
    geom.setAttribute('position', new THREE.Float32BufferAttribute(positions, 3));
    const mat = new THREE.LineBasicMaterial({
      color: 0x6ed18a,
      depthWrite: false,
      depthTest: false,
    });
    const obj = new THREE.LineSegments(geom, mat);
    obj.renderOrder = 10;
    validatedInterfaceGroup.add(obj);
  });
}

async function validateCurrentInterface() {
  if (!lastInterfaceCandidate || lastInterfaceCandidate.length <= 0) {
    interfaceResultEl.textContent = 'Aucune interface valide a valider';
    interfaceResultEl.className = 'interface-result error';
    return;
  }
  if (interfaceActionInProgress) return;
  interfaceActionInProgress = true;
  if (interfaceModeBtn) interfaceModeBtn.disabled = true;
  if (validateInterfaceBtn) validateInterfaceBtn.disabled = true;
  updateInterfaceModeButton();
  const candidate = { ...lastInterfaceCandidate };
  interfaceResultEl.textContent = 'Validation en cours...';
  interfaceResultEl.className = 'interface-result muted';
  setStatus(candidate.adjusted ? 'Verification et reajustement...' : 'Verification de la droite commune...');
  try {
    const resp = candidate.adjusted
      ? await fetch('/api/adjust-interface', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            moving_panel_id: candidate.movingPanelId,
            target_panel_id: candidate.targetPanelId,
          }),
        })
      : await fetch('/api/validate-interface', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            panel_a_id: candidate.panelIds[0],
            panel_b_id: candidate.panelIds[1],
          }),
        });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || !data.ok) {
      const message = data.error || 'Interface invalide';
      interfaceResultEl.textContent = message;
      interfaceResultEl.className = 'interface-result error';
      setStatus(message, 'error');
      interfaceActionInProgress = false;
      if (interfaceModeBtn) interfaceModeBtn.disabled = false;
      if (validateInterfaceBtn) validateInterfaceBtn.disabled = false;
      updateInterfaceModeButton();
      return;
    }
    applyServerInterface(candidate, data.interface);
    if (candidate.adjusted) {
      currentBeams = data.beams || [];
      currentSupports = data.supports || [];
      currentPanels = data.panels || [];
      candidate.adjustmentId = data.adjustment_id || '';
      buildBeams(currentBeams, currentLayerColors);
      buildPanelOutlines(currentPanels);
      renderPanelInspector(currentPanels);
      setOpeningHeaderDoublingState(data.opening_header_doubling || currentOpeningHeaderDoubling);
      setBeamDoublingState(data.beam_doubling || currentBeamDoubling);
      setMurExtFootReleaseState(data.mur_ext_foot_releases || currentMurExtFootReleases);
      setLoadDistributionPanelState(data.load_distribution_panels || currentLoadDistributionPanels);
      buildProfileGlyphs();
    }
  } catch (error) {
    const message = error.message || 'Interface invalide';
    interfaceResultEl.textContent = message;
    interfaceResultEl.className = 'interface-result error';
    setStatus(message, 'error');
    interfaceActionInProgress = false;
    if (interfaceModeBtn) interfaceModeBtn.disabled = false;
    if (validateInterfaceBtn) validateInterfaceBtn.disabled = false;
    updateInterfaceModeButton();
    return;
  }
  const verifiedKey = interfaceKey(candidate.panelIds);
  const verifiedItem = { ...candidate, key: verifiedKey };
  const verifiedExistingIndex = validatedInterfaces.findIndex(existing => existing.key === verifiedKey);
  if (verifiedExistingIndex >= 0) validatedInterfaces[verifiedExistingIndex] = verifiedItem;
  else validatedInterfaces.push(verifiedItem);
  renderValidatedInterfaces();
  interfaceResultEl.textContent = `Interface validee - ${formatLength(candidate.length)}`;
  interfaceResultEl.className = 'interface-result ok';
  setStatus('Interface validee : droite commune aux deux plans.', 'ok');
  interfaceActionInProgress = false;
  if (interfaceModeBtn) interfaceModeBtn.disabled = false;
  if (validateInterfaceBtn) validateInterfaceBtn.disabled = false;
  updateInterfaceModeButton();
  return;
  if (candidate.adjusted) {
    setStatus('Réajustement du panneau…');
    const resp = await fetch('/api/adjust-interface', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        moving_panel_id: candidate.movingPanelId,
        target_panel_id: candidate.targetPanelId,
      }),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || !data.ok) {
      setStatus(data.error || 'Réajustement impossible', 'error');
      return;
    }
    currentBeams = data.beams || [];
    currentSupports = data.supports || [];
    currentPanels = data.panels || [];
    candidate.adjustmentId = data.adjustment_id || '';
    buildBeams(currentBeams, currentLayerColors);
    buildPanelOutlines(currentPanels);
    renderPanelInspector(currentPanels);
    buildProfileGlyphs();
    setStatus('Interface réajustée.', 'ok');
  }
  const key = interfaceKey(candidate.panelIds);
  const item = { ...candidate, key };
  const existingIndex = validatedInterfaces.findIndex(existing => existing.key === key);
  if (existingIndex >= 0) validatedInterfaces[existingIndex] = item;
  else validatedInterfaces.push(item);
  renderValidatedInterfaces();
}

async function removeValidatedInterface(index) {
  const item = validatedInterfaces[index];
  if (!item) return;
  try {
    if (item.adjustmentId) {
      setStatus('Annulation du réajustement…');
      const resp = await fetch('/api/adjustments/undo', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ adjustment_id: item.adjustmentId }),
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok || !data.ok) {
        throw new Error(data.error || 'Annulation impossible');
      }
      currentBeams = data.beams || [];
      currentSupports = data.supports || [];
      currentPanels = data.panels || [];
      clearSelectedBeams();
      buildBeams(currentBeams, currentLayerColors);
      buildPanelOutlines(currentPanels);
      renderPanelInspector(currentPanels);
      setOpeningHeaderDoublingState(data.opening_header_doubling || currentOpeningHeaderDoubling);
      setBeamDoublingState(data.beam_doubling || currentBeamDoubling);
      setMurExtFootReleaseState(data.mur_ext_foot_releases || currentMurExtFootReleases);
      setLoadDistributionPanelState(data.load_distribution_panels || currentLoadDistributionPanels);
      buildProfileGlyphs();
    }
    validatedInterfaces.splice(index, 1);
    renderValidatedInterfaces();
    setStatus('Interface supprimée.', 'ok');
  } catch (error) {
    setStatus(error.message || 'Annulation impossible', 'error');
  }
}

async function chooseSciaFolder() {
  if (!sciaPathInput) return;
  const api = window.pywebview?.api;
  if (!api?.choose_scia_folder) {
    setSciaResult('En mode navigateur, colle le chemin du dossier SCIA.', 'error');
    return;
  }
  setSciaResult('Selection du dossier SCIA...');
  try {
    const data = await api.choose_scia_folder();
    if (data?.ok && data.path) {
      sciaPathInput.value = data.path;
      setSciaResult(`SCIA: ${data.path}`, 'ok');
    } else if (!data?.cancelled) {
      throw new Error(data?.error || 'Selection SCIA impossible');
    } else {
      setSciaResult('Selection annulee.');
    }
  } catch (err) {
    setSciaResult(err.message || 'Selection SCIA impossible', 'error');
  }
}

async function chooseSciaProject() {
  if (!sciaEsaPathInput) return;
  const api = window.pywebview?.api;
  if (!api?.choose_esa_file) {
    setSciaResult('En mode navigateur, colle le chemin du projet .esa.', 'error');
    return;
  }
  setSciaResult('Selection du projet SCIA...');
  try {
    const data = await api.choose_esa_file();
    if (data?.ok && data.path) {
      sciaEsaPathInput.value = data.path;
      setSciaResult(`Projet cible: ${data.path}`, 'ok');
    } else if (!data?.cancelled) {
      throw new Error(data?.error || 'Selection du projet impossible');
    } else {
      setSciaResult('Selection annulee.');
    }
  } catch (err) {
    setSciaResult(err.message || 'Selection du projet impossible', 'error');
  }
}

async function probeScia() {
  if (!sciaProbeBtn) return;
  const sciaPath = (sciaPathInput?.value || '').trim();
  const params = new URLSearchParams();
  if (sciaPath) params.set('scia_path', sciaPath);
  sciaProbeBtn.disabled = true;
  setSciaResult('Test SCIA en cours...');
  try {
    const resp = await fetch(`/api/scia/probe?${params.toString()}`);
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || !data.ok) {
      throw new Error(data.error || 'SCIA OpenAPI indisponible');
    }
    setSciaResult(`OK: ${data.scia_system_path}`, 'ok');
  } catch (err) {
    setSciaResult(err.message || 'Erreur SCIA', 'error');
  } finally {
    sciaProbeBtn.disabled = false;
  }
}

async function pushToScia() {
  if (!sciaPushBtn) return;
  const sciaPath = (sciaPathInput?.value || '').trim();
  const esaPath = (sciaEsaPathInput?.value || '').trim();
  sciaPushBtn.disabled = true;
  exportBtn.disabled = true;
  setSciaResult(esaPath ? 'Mise a jour du projet SCIA...' : 'Ouverture dans SCIA...');
  setStatus('Envoi vers SCIA...');
  try {
    const resp = await fetch('/api/scia/push', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        scia_path: sciaPath,
        esa_path: esaPath,
        visible: true,
      }),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || !data.ok) {
      throw new Error(data.error || 'Envoi SCIA impossible');
    }
    const projectText = data.project_id ? `Projet ${data.project_id}` : 'Modele envoye';
    setSciaResult(`${projectText} via ${data.scia_system_path || 'SCIA'}`, 'ok');
    setStatus(`SCIA synchronise: ${data.saf}`, 'ok');
  } catch (err) {
    setSciaResult(err.message || 'Erreur SCIA', 'error');
    setStatus(err.message || 'Erreur SCIA', 'error');
  } finally {
    sciaPushBtn.disabled = currentBeams.length === 0;
    exportBtn.disabled = currentBeams.length === 0;
  }
}

async function exportSelectionForOpenScia() {
  if (!localExportBtn) return;
  const panelIds = selectedPanelIds.length
    ? [...selectedPanelIds]
    : [...new Set(selectedBeamList().flatMap(beam => beam.panel_ids || []))];
  if (!panelIds.length) {
    setSciaResult('Selectionne un panneau ou une zone.', 'error');
    updateLocalExportButton();
    return;
  }
  localExportBtn.disabled = true;
  setSciaResult('Export SAF de la zone...');
  setStatus('Export local de la zone...');
  try {
    const resp = await fetch('/api/export-selection', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ panel_ids: panelIds }),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || !data.ok) {
      throw new Error(data.error || 'Export de zone impossible');
    }
    setSciaResult(`${data.members} barres exportees: ${data.path}`, 'ok');
    setStatus(`Zone SAF exportee: ${data.path}`, 'ok');
  } catch (err) {
    setSciaResult(err.message || 'Erreur export zone', 'error');
    setStatus(err.message || 'Erreur export zone', 'error');
  } finally {
    updateLocalExportButton();
  }
}

async function exportFullUpdateForOpenScia() {
  if (!sciaUpdateExportBtn) return;
  sciaUpdateExportBtn.disabled = true;
  setSciaResult('Export SAF complet pour mise a jour...');
  setStatus('Export SAF complet pour SCIA...');
  try {
    const resp = await fetch('/api/export-update', { method: 'POST' });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || !data.ok) {
      throw new Error(data.error || 'Export complet impossible');
    }
    setSciaResult(`${data.members} barres exportees: ${data.path}`, 'ok');
    setStatus(`SAF complet pour mise a jour: ${data.path}`, 'ok');
  } catch (err) {
    setSciaResult(err.message || 'Erreur export complet', 'error');
    setStatus(err.message || 'Erreur export complet', 'error');
  } finally {
    updateSciaUpdateExportButton();
  }
}

function updateInterfacePreview() {
  clearGroup(interfaceGroup);
  lastInterfaceCandidate = null;
  if (validateInterfaceBtn) validateInterfaceBtn.classList.add('hidden');
  interfaceResultEl.className = 'interface-result muted';
  if (!interfaceMode) {
    interfaceResultEl.textContent = '';
    return;
  }
  if (selectedPanelIds.length < 2) {
    interfaceResultEl.textContent = `${selectedPanelIds.length}/2 panneaux`;
    return;
  }
  const a = panelsById.get(selectedPanelIds[0]);
  const b = panelsById.get(selectedPanelIds[1]);
  if (!a || !b) return;
  const planarityA = panelPlanarityError(a);
  const planarityB = panelPlanarityError(b);
  if (planarityA > PANEL_PLANARITY_TOL || planarityB > PANEL_PLANARITY_TOL) {
    const panel = planarityA > PANEL_PLANARITY_TOL ? a : b;
    const error = Math.max(planarityA, planarityB);
    interfaceResultEl.textContent = `${panelDisplay(panel.id)} non planaire (${(error * 1000).toFixed(1)} mm)`;
    interfaceResultEl.className = 'interface-result error';
    return;
  }
  const line = intersectionLine(a, b);
  if (!line || line.error) {
    interfaceResultEl.textContent = 'Plans parallèles';
    interfaceResultEl.className = 'interface-result error';
    if (line?.error) interfaceResultEl.textContent = line.error;
    return;
  }
  const intervalsA = intervalsOnPanel(a, line.point, line.direction);
  const intervalsB = intervalsOnPanel(b, line.point, line.direction);
  let overlaps = overlapIntervals(intervalsA, intervalsB);
  let total = intervalLength(overlaps);
  let adjusted = null;
  if (total <= 0) {
    adjusted = buildAdjustmentCandidate(a, b, line, intervalsA, intervalsB);
    if (adjusted) {
      overlaps = adjusted.overlaps;
      total = adjusted.total;
    }
  }
  drawInterfaceSegments(line, overlaps);
  interfaceResultEl.textContent = total > 0
    ? `${panelDisplay(a.id)} × ${panelDisplay(b.id)} · ${line.angle.toFixed(1)}° · ${formatLength(total)}`
    : `${panelDisplay(a.id)} × ${panelDisplay(b.id)} · ${line.angle.toFixed(1)}° · hors contours`;
  if (total <= 0) {
    const failure = (!intervalsA.length || !intervalsB.length) ? 'droite hors contour' : 'pas de segment commun';
    interfaceResultEl.textContent = `${panelDisplay(a.id)} x ${panelDisplay(b.id)} - ${line.angle.toFixed(1)} deg - ${failure}`;
  }
  interfaceResultEl.className = total > 0 ? 'interface-result ok' : 'interface-result error';
  if (total > 0 && adjusted) {
    interfaceResultEl.textContent = `${panelDisplay(adjusted.movingPanelId)} -> ${panelDisplay(adjusted.targetPanelId)} · réajuster ${formatLength(adjusted.distance)} · ${formatLength(total)}`;
  } else if (total > 0) {
    interfaceResultEl.textContent = `${panelDisplay(a.id)} x ${panelDisplay(b.id)} · ${line.angle.toFixed(1)}° · ${formatLength(total)}`;
  }
  if (total > 0) {
    lastInterfaceCandidate = {
      panelIds: [a.id, b.id],
      labels: [panelDisplay(a.id), panelDisplay(b.id)],
      angle: line.angle,
      length: total,
      adjusted: Boolean(adjusted),
      movingPanelId: adjusted ? adjusted.movingPanelId : '',
      targetPanelId: adjusted ? adjusted.targetPanelId : '',
      adjustmentDistance: adjusted ? adjusted.distance : 0,
      linePoint: line.point.toArray(),
      lineDirection: line.direction.toArray(),
      segments: overlaps.map(([start, end]) => [start, end]),
    };
    if (validateInterfaceBtn) validateInterfaceBtn.textContent = 'Valider';
    if (validateInterfaceBtn) validateInterfaceBtn.classList.remove('hidden');
  }
}

async function updateSectionProfile(section, profileKey) {
  if (!section || !profileKey) return;
  exportBtn.disabled = true;
  setStatus('Mise à jour du profil…');
  try {
    const resp = await fetch('/api/sections', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ section, profile_key: profileKey }),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || !data.ok) {
      throw new Error(data.error || 'Erreur de mise à jour');
    }
    renderSections(data.sections, data.profiles || profileCatalog);
    const preview = await fetch('/api/preview');
    const previewData = await preview.json().catch(() => ({}));
    if (preview.ok) {
      currentLayerColors = previewData.layer_colors || currentLayerColors;
      currentBeams = previewData.beams || currentBeams;
      currentSupports = previewData.supports || currentSupports;
      currentPanels = previewData.panels || currentPanels;
      buildBeams(currentBeams, currentLayerColors);
      buildPanelOutlines(currentPanels);
      renderPanelInspector(currentPanels);
      if (previewData.panel_framing) populatePanelFramingForm(previewData.panel_framing);
      setOpeningHeaderDoublingState(previewData.opening_header_doubling || currentOpeningHeaderDoubling);
      setBeamDoublingState(previewData.beam_doubling || currentBeamDoubling);
      setMurExtFootReleaseState(previewData.mur_ext_foot_releases || currentMurExtFootReleases);
      setLoadDistributionPanelState(previewData.load_distribution_panels || currentLoadDistributionPanels);
      buildProfileGlyphs();
    }
    setStatus('Profil mis à jour.', 'ok');
  } catch (error) {
    renderSections(currentSections, profileCatalog);
    setStatus(error.message || 'Erreur de mise à jour', 'error');
  } finally {
    exportBtn.disabled = false;
  }
}

sectionsEl.addEventListener('change', (event) => {
  const select = event.target;
  if (!(select instanceof HTMLSelectElement) || !select.classList.contains('profile-select')) {
    return;
  }
  updateSectionProfile(select.dataset.section, select.value);
});

toggleIfc.addEventListener('change', () => { ifcGroup.visible = toggleIfc.checked; });
toggleBeams.addEventListener('change', () => {
  beamGroup.visible = toggleBeams.checked;
  nodeGroup.visible = toggleBeams.checked;
});
togglePanels.addEventListener('change', () => {
  panelGroup.visible = togglePanels.checked;
});
if (toggleProfiles) {
  toggleProfiles.addEventListener('change', () => {
    profileGroup.visible = toggleProfiles.checked;
    buildProfileGlyphs();
  });
}
if (toggleReleases) {
  toggleReleases.addEventListener('change', () => {
    releaseGroup.visible = toggleReleases.checked;
  });
}
if (toggleSupports) {
  toggleSupports.addEventListener('change', () => {
    supportGroup.visible = toggleSupports.checked;
  });
}
if (toggleLoadPanels) {
  toggleLoadPanels.addEventListener('change', () => {
    updateLoadDistributionPanelDisplay();
  });
}
const toggleTicks = document.getElementById('toggle-ticks');
toggleTicks.addEventListener('change', () => {
  for (const ch of beamGroup.children) {
    if (ch.userData && ch.userData.isTick) ch.visible = toggleTicks.checked;
  }
});

interfaceModeBtn.addEventListener('click', () => {
  if (interfaceMode && lastInterfaceCandidate && lastInterfaceCandidate.length > 0) {
    validateCurrentInterface();
    return;
  }
  interfaceMode = !interfaceMode;
  if (!interfaceMode && selectedPanelIds.length > 1) {
    selectedPanelIds = selectedPanelIds.slice(0, 1);
  }
  renderSelection();
});

clearSelectionBtn.addEventListener('click', () => {
  selectedPanelIds = [];
  clearSelectedBeams();
  renderSelection();
});

if (beamDoubleToggleBtn) {
  beamDoubleToggleBtn.addEventListener('click', () => {
    toggleSelectedBeamDoubling();
  });
}

if (validateInterfaceBtn) {
  validateInterfaceBtn.addEventListener('click', () => {
    validateCurrentInterface();
  });
}

if (sciaBrowseBtn) {
  sciaBrowseBtn.addEventListener('click', () => {
    chooseSciaFolder();
  });
}

if (sciaEsaBrowseBtn) {
  sciaEsaBrowseBtn.addEventListener('click', () => {
    chooseSciaProject();
  });
}

if (sciaProbeBtn) {
  sciaProbeBtn.addEventListener('click', () => {
    probeScia();
  });
}

if (sciaPushBtn) {
  sciaPushBtn.addEventListener('click', () => {
    pushToScia();
  });
}

if (localExportBtn) {
  localExportBtn.addEventListener('click', () => {
    exportSelectionForOpenScia();
  });
}

if (sciaUpdateExportBtn) {
  sciaUpdateExportBtn.addEventListener('click', () => {
    exportFullUpdateForOpenScia();
  });
}

if (panelFramingApplyBtn) {
  panelFramingApplyBtn.addEventListener('click', () => {
    applyPanelFramingSettings();
  });
}

if (panelFramingDirectionSelect) {
  setPanelDirectionControl(panelFramingDirectionSelect, panelFramingDirectionSelect.value || 'long', false);
  panelFramingDirectionSelect.addEventListener('click', () => {
    if (panelFramingDirectionSelect.disabled) return;
    togglePanelDirectionControl(panelFramingDirectionSelect, false);
  });
}

if (panelFramingApplyLayersBtn) {
  panelFramingApplyLayersBtn.addEventListener('click', () => {
    applyLayerPanelFramingSettings();
  });
}

if (panelFramingRotateSelectedBtn) {
  panelFramingRotateSelectedBtn.addEventListener('click', () => {
    rotateSelectedPanelFramingDirection();
  });
}

if (panelFramingFlipCBtn) {
  panelFramingFlipCBtn.addEventListener('click', () => {
    flipSelectedPanelCProfileDirection();
  });
}

if (panelFramingClearBtn) {
  panelFramingClearBtn.addEventListener('click', () => {
    clearPanelFramingSettings();
  });
}

if (openingHeaderApplyBtn) {
  openingHeaderApplyBtn.addEventListener('click', () => {
    applyOpeningHeaderDoublingToSelection();
  });
}

if (openingHeaderApplyAllBtn) {
  openingHeaderApplyAllBtn.addEventListener('click', () => {
    applyOpeningHeaderDoublingToAll();
  });
}

if (openingHeaderRemoveBtn) {
  openingHeaderRemoveBtn.addEventListener('click', () => {
    removeOpeningHeaderDoublingFromSelection();
  });
}

if (openingHeaderClearBtn) {
  openingHeaderClearBtn.addEventListener('click', () => {
    clearOpeningHeaderDoubling();
  });
}

if (murExtFootReleaseBtn) {
  murExtFootReleaseBtn.addEventListener('click', () => {
    toggleMurExtFootReleases();
  });
}

if (loadDistributionPanelBtn) {
  loadDistributionPanelBtn.addEventListener('click', () => {
    toggleLoadDistributionPanels();
  });
}

if (loadPanelDirectionBtn) {
  loadPanelDirectionBtn.addEventListener('click', () => {
    toggleLoadPanelDirection();
  });
}

if (loadPanelWindToggleBtn) {
  loadPanelWindToggleBtn.addEventListener('click', () => {
    toggleSelectedLoadPanelWind();
  });
}

for (const row of panelFramingLayerRows) {
  const directionButton = row.querySelector('.panel-layer-direction');
  if (directionButton) {
    const wallLayer = isWallPanelLayer(row.dataset.layer);
    setPanelDirectionControl(directionButton, wallLayer ? 'auto' : (directionButton.value || 'long'), true);
    directionButton.disabled = wallLayer;
    directionButton.classList.toggle('locked', wallLayer);
    directionButton.addEventListener('click', (event) => {
      if (event.currentTarget.disabled) return;
      togglePanelDirectionControl(event.currentTarget, true);
      updatePanelFramingControls();
    });
  }
  row.addEventListener('change', () => {
    syncLayerRowDisabledStates();
    updatePanelFramingControls();
  });
}

const raycaster = new THREE.Raycaster();
raycaster.params.Line.threshold = 0.08;
const pointer = new THREE.Vector2();
let pointerDown = null;

function updatePointer(event) {
  const rect = canvas.getBoundingClientRect();
  pointer.x = ((event.clientX - rect.left) / rect.width) * 2 - 1;
  pointer.y = -((event.clientY - rect.top) / rect.height) * 2 + 1;
}

canvas.addEventListener('pointerdown', event => {
  if (event.button !== 0) return;
  pointerDown = { x: event.clientX, y: event.clientY };
});

canvas.addEventListener('pointerup', event => {
  if (event.button !== 0 || !pointerDown) return;
  const moved = Math.hypot(event.clientX - pointerDown.x, event.clientY - pointerDown.y);
  pointerDown = null;
  if (moved > 4) return;
  updatePointer(event);
  raycaster.setFromCamera(pointer, camera);
  // Selection priority depends on the user's mode:
  //  - "panel" (default): panels first, fall back to beam if no panel
  //  - "beam"           : beams first, fall back to panel if no beam
  const tryBeam = (additive = false) => {
    if (!toggleBeams.checked || !beamPickables.length) return false;
    const beamHits = raycaster.intersectObjects(beamPickables, false);
    if (!beamHits.length) return false;
    const beam = beamHits[0].object.userData.beam;
    if (!beam) return false;
    selectBeam(beam, additive);
    return true;
  };
  const tryPanel = () => {
    if (!togglePanels.checked || !panelPickables.length) return false;
    const panelHits = raycaster.intersectObjects(panelPickables, false);
    if (!panelHits.length) return false;
    const panelId = panelHits[0].object.userData.panelId;
    if (!panelId) return false;
    selectPanel(panelId);
    return true;
  };
  if (selectionMode === 'beam') {
    tryBeam(event.ctrlKey || event.metaKey);
  } else {
    if (!tryPanel()) tryBeam();
  }
});

canvas.addEventListener('contextmenu', event => {
  if (selectionMode !== 'beam') return;
  event.preventDefault();
  if (selectedBeamList().length >= 2) {
    mergeSelectedBeams();
  } else {
    setBeamDoublingStatus('Selectionne au moins deux barres puis clic droit.', 'error');
  }
});

// upload --------------------------------------------------------------------

async function uploadFile(file) {
  fileInfo.textContent = `${file.name}  (${(file.size/1024).toFixed(1)} KB)`;
  setStatus('Analyse en cours…');
  exportBtn.disabled = true;
  if (sciaPushBtn) sciaPushBtn.disabled = true;
  if (localExportBtn) localExportBtn.disabled = true;
  if (sciaUpdateExportBtn) sciaUpdateExportBtn.disabled = true;
  document.getElementById('sections-card').classList.add('hidden');
  inspectionCard.classList.add('hidden');
  if (panelGeneratorCard) panelGeneratorCard.classList.add('hidden');
  setPanelFramingStatus('');
  setOpeningHeaderDoublingState({ enabled: false, opening_ids: [], count: 0, opening_count: 0 });
  setBeamDoublingState({ enabled: false, beam_names: [], count: 0 });
  setMurExtFootReleaseState({ enabled: false, count: 0 });
  setLoadDistributionPanelState({ enabled: false, count: 0 });
  if (sciaCard) sciaCard.classList.add('hidden');
  setSciaResult('');
  sectionsEl.innerHTML = '';
  selectedPanelIds = [];
  clearSelectedBeams();
  interfaceMode = false;
  lastInterfaceCandidate = null;
  validatedInterfaces = [];
  if (validateInterfaceBtn) validateInterfaceBtn.classList.add('hidden');
  currentPanels = [];
  currentBeams = [];
  currentSupports = [];
  panelsById = new Map();
  beamPickables.length = 0;
  panelPickables.length = 0;
  clearGroup(panelGroup);
  clearGroup(loadPanelGroup);
  clearGroup(highlightGroup);
  clearGroup(interfaceGroup);
  clearGroup(validatedInterfaceGroup);
  clearGroup(profileGroup);
  clearGroup(releaseGroup);
  clearGroup(supportGroup);
  updateReleaseCountLabel(0);
  updateSupportCountLabel(0);
  updateLoadPanelCountLabel(0);
  renderValidatedInterfaces();
  trussList = [];
  setTrussEditingIndex(null);
  activeTrussFrame = null;
  trussSourcePanelFrame = null;
  clearTrussGroup();
  clearTrussDebug();
  renderTrussList();

  try {
    const fd = new FormData();
    fd.append('file', file);
    let resp = await fetch('/api/upload', { method: 'POST', body: fd });
    let data = await resp.json().catch(() => ({}));
    const uploadWarning = data.warning || '';
    if (!resp.ok) { setStatus(data.error || 'Erreur', 'error'); return; }

  renderSections(data.sections, data.profiles);

  setStatus('Chargement du viewer 3D…');
  resp = await fetch('/api/preview');
  data = await resp.json().catch(() => ({}));
  if (!resp.ok) { setStatus(data.error || 'Erreur viewer', 'error'); return; }

  currentLayerColors = data.layer_colors || {};
  currentBeams = data.beams || [];
  currentSupports = data.supports || [];
  currentPanels = data.panels || [];
  buildIfcMeshes(data.meshes || []);
  buildBeams(currentBeams, currentLayerColors);
  buildPanelOutlines(currentPanels);
  renderPanelInspector(currentPanels);
  populatePanelFramingForm(data.panel_framing || {});
  setOpeningHeaderDoublingState(data.opening_header_doubling || {});
  setBeamDoublingState(data.beam_doubling || {});
  setMurExtFootReleaseState(data.mur_ext_foot_releases || {});
  setLoadDistributionPanelState(data.load_distribution_panels || {});
  buildProfileGlyphs();
  frameBox(data.bbox);
  overlay.classList.add('hidden');
  await autoInsertTrussesInDetectedFrames(currentPanels);

  exportBtn.disabled = false;
  if (sciaPushBtn) sciaPushBtn.disabled = false;
  updateLocalExportButton();
  updateSciaUpdateExportButton();
  if (sciaCard) sciaCard.classList.remove('hidden');
  if (uploadWarning) {
    setStatus(uploadWarning, 'error');
    return;
  }
    setStatus(`Pret. ${(data.meshes || []).length} maillages, ${(data.beams || []).length} barres, ${(data.panels || []).length} panneaux.`, 'ok');
  } catch (error) {
    setStatus(error.message || 'Erreur pendant le chargement', 'error');
  }
}

fileInput.addEventListener('change', (e) => {
  const f = e.target.files[0];
  if (f) uploadFile(f);
});

// Drag & drop ---
const dropTarget = document.getElementById('viewer');
['dragenter','dragover'].forEach(ev => dropTarget.addEventListener(ev, e => {
  e.preventDefault(); e.stopPropagation();
}));
dropTarget.addEventListener('drop', e => {
  e.preventDefault();
  const f = e.dataTransfer.files[0];
  if (f) uploadFile(f);
});

// Export ---
async function exportTrussListXml() {
  if (trussList.length === 0) return null;
  const resp = await fetch('/api/truss/export-list', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      trusses: trussList.map((p) => ({ ...p, export_chords: false })),
    }),
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok || !data.ok) {
    throw new Error(data.error || 'Erreur export treillis');
  }
  return data;
}

exportBtn.addEventListener('click', async () => {
  setStatus('Generation du SAF...');
  exportBtn.disabled = true;
  try {
    if (trussList.length > 0) {
      const data = await exportTrussListXml();
      setStatus(`Exporte treillis : ${data.path}`, 'ok');
      setTrussStatus(`Exporte : ${data.name} + ${data.def_name}`, 'ok');
      return;
    }
    const resp = await fetch('/api/export', { method: 'POST' });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || !data.ok) {
      throw new Error(data.error || 'Erreur export');
    }
    setStatus(`Exporte : ${data.path}`, 'ok');
  } catch (e) {
    setStatus(e.message || 'Erreur export', 'error');
  } finally {
    exportBtn.disabled = false;
  }
});

// ---------------------------------------------------------------------------
// Truss generator
// ---------------------------------------------------------------------------
function clearTrussGroup() {
  while (trussGroup.children.length) {
    const c = trussGroup.children.pop();
    if (c.geometry) c.geometry.dispose();
    if (c.material) c.material.dispose();
  }
}

function setTrussStatus(msg, cls = '') {
  trussStatusEl.textContent = msg;
  trussStatusEl.className = 'muted small' + (cls ? ` ${cls}` : '');
}

function renderTrussOverlay(overlay) {
  clearTrussGroup();
  if (!overlay || !overlay.nodes || !overlay.members) return;
  // Coords are in mm in the backend Graph; convert to metres for Three.js
  const nodesM = overlay.nodes.map(([x, y, z]) => new THREE.Vector3(
    x / 1000, y / 1000, z / 1000
  ));
  const memberMat = new THREE.LineBasicMaterial({ color: 0xffd966, linewidth: 2 });
  for (const m of overlay.members) {
    const p1 = nodesM[m.n1]; const p2 = nodesM[m.n2];
    if (!p1 || !p2) continue;
    const geom = new THREE.BufferGeometry().setFromPoints([p1, p2]);
    trussGroup.add(new THREE.Line(geom, memberMat));
  }
  // Node markers
  const nodeMat = new THREE.MeshBasicMaterial({ color: 0xff5555 });
  const nodeGeom = new THREE.SphereGeometry(0.03, 6, 6);
  for (const p of nodesM) {
    const mesh = new THREE.Mesh(nodeGeom, nodeMat);
    mesh.position.copy(p);
    trussGroup.add(mesh);
  }
  // Frame & focus the camera
  const box = new THREE.Box3().setFromObject(trussGroup);
  if (!box.isEmpty()) {
    const center = box.getCenter(new THREE.Vector3());
    const size = box.getSize(new THREE.Vector3());
    const maxDim = Math.max(size.x, size.y, size.z) || 1;
    controls.target.copy(center);
    camera.position.copy(center.clone().add(new THREE.Vector3(
      maxDim * 1.5, -maxDim * 1.5, maxDim * 1.2
    )));
    controls.update();
  }
  overlay && overlay.nodes && overlay.nodes.length && document
    .getElementById('overlay-empty').classList.add('hidden');
}

// Placement defaults: first truss at (0, 0, -5) m, then each subsequent
// truss is shifted by +5 m along Y.
const TRUSS_BASE_Z = -5;
const TRUSS_Y_STEP = 5;

const trussEccentricityInput = document.getElementById('truss-eccentricity');

function trussFormPayload(slotIndex, originOverride = null, frameOverride = null) {
  const idx = (typeof slotIndex === 'number') ? slotIndex : trussList.length;
  const rotX = trussRotXInput ? (parseFloat(trussRotXInput.value) || 0) : 0;
  const rotY = trussRotYInput ? (parseFloat(trussRotYInput.value) || 0) : 0;
  const rotZ = trussRotZInput ? (parseFloat(trussRotZInput.value) || 0) : 0;
  // When the form was just auto-filled from a clicked panel, place the
  // truss exactly inside that panel's plane (origin + in-plane axes).
  // Otherwise fall back to the slot-based default Y-stack at z = -5 m.
  let origin = Array.isArray(originOverride) && originOverride.length === 3
    ? originOverride
    : [0, idx * TRUSS_Y_STEP, TRUSS_BASE_Z];
  let along_dir = null;
  let up_dir = null;
  let panel_id = null;
  if (trussSourcePanelFrame) {
    origin = trussSourcePanelFrame.origin_m;
    along_dir = trussSourcePanelFrame.along_dir;
    up_dir = trussSourcePanelFrame.up_dir;
    panel_id = trussSourcePanelFrame.panel_id;
  } else if (frameOverride && frameOverride.along_dir && frameOverride.up_dir) {
    along_dir = frameOverride.along_dir;
    up_dir = frameOverride.up_dir;
    panel_id = frameOverride.source_panel_id || null;
  } else if (activeTrussFrame && activeTrussFrame.along_dir && activeTrussFrame.up_dir) {
    origin = activeTrussFrame.origin_m || origin;
    along_dir = activeTrussFrame.along_dir;
    up_dir = activeTrussFrame.up_dir;
    panel_id = activeTrussFrame.source_panel_id || null;
  }
  const length_m = trussLengthInput ? (parseFloat(trussLengthInput.value) || 0) : 0;
  const height_m = trussHeightInput ? (parseFloat(trussHeightInput.value) || 0) : 0;
  const auto = computeAutoTrussBays(length_m, height_m);
  const n_bays = auto.ok
    ? auto.n
    : (trussBaysInput ? (parseInt(trussBaysInput.value, 10) || 0) : 0);
  if (auto.ok && trussBaysInput) trussBaysInput.value = auto.n;
  return {
    type: trussTypeSel ? trussTypeSel.value : 'warren',
    orientation: trussOrientationSel ? trussOrientationSel.value : 'horizontal',
    incline_deg: trussInclineInput ? (parseFloat(trussInclineInput.value) || 0) : 0,
    length_m,
    height_m,
    n_bays,
    eccentricity_m: trussEccentricityInput
      ? (parseFloat(trussEccentricityInput.value) || 0)
      : 0,
    profile_key: trussProfileSelect ? (trussProfileSelect.value || '') : '',
    export_chords: trussExportChordsChk ? !!trussExportChordsChk.checked : false,
    rot_x_deg: rotX,
    rot_y_deg: rotY,
    rot_z_deg: rotZ,
    yaw_deg: rotZ,
    origin_m: origin,
    along_dir,
    up_dir,
    source_panel_id: panel_id,
  };
}

function setTrussEditingIndex(idx) {
  trussEditingIndex = (Number.isInteger(idx) && idx >= 0 && idx < trussList.length)
    ? idx
    : null;
  if (trussAddBtn) {
    trussAddBtn.textContent = trussEditingIndex === null
      ? '+ Ajouter à la liste'
      : 'Mettre à jour';
  }
}

function populateTrussForm(p) {
  if (!p) return;
  const frame = normalizeTrussFrame(p);
  if (frame) activeTrussFrame = frame;
  if (trussTypeSel) trussTypeSel.value = p.type || 'warren';
  if (trussOrientationSel) trussOrientationSel.value = p.orientation || 'horizontal';
  if (trussInclineInput) trussInclineInput.value = p.incline_deg ?? 0;
  if (trussLengthInput) trussLengthInput.value = p.length_m ?? 0;
  if (trussHeightInput) trussHeightInput.value = p.height_m ?? 0;
  if (trussBaysInput) trussBaysInput.value = p.n_bays ?? 1;
  syncAutoTrussBaysFromInputs();
  if (trussEccentricityInput) trussEccentricityInput.value = p.eccentricity_m ?? 0;
  if (trussRotXInput) trussRotXInput.value = p.rot_x_deg ?? 0;
  if (trussRotYInput) trussRotYInput.value = p.rot_y_deg ?? 0;
  if (trussRotZInput) trussRotZInput.value = p.rot_z_deg ?? p.yaw_deg ?? 0;
  if (trussProfileSelect && p.profile_key !== undefined) trussProfileSelect.value = p.profile_key || '';
  if (trussExportChordsChk) trussExportChordsChk.checked = p.export_chords !== false;
  if (trussInclineRow && trussOrientationSel) {
    trussInclineRow.style.display =
      trussOrientationSel.value === 'inclined' ? '' : 'none';
  }
}

function formatRotationValue(value) {
  const n = Number(value) || 0;
  if (Math.abs(n - Math.round(n)) < 1e-9) return `${Math.round(n)}deg`;
  return `${n.toFixed(2).replace(/\.?0+$/, '')}deg`;
}

function describeTruss(p) {
  const ori = p.orientation === 'horizontal' ? 'H'
    : p.orientation === 'vertical' ? 'V' : `I${p.incline_deg}°`;
  const chords = p.export_chords ? ' +chords' : '';
  let prof = '';
  if (trussProfileSelect) {
    const opt = Array.from(trussProfileSelect.options)
      .find((o) => o.value === p.profile_key);
    if (opt) prof = ` ${opt.textContent}`;
  }
  const ox = (p.origin_m && p.origin_m[0]) || 0;
  const oy = (p.origin_m && p.origin_m[1]) || 0;
  const oz = (p.origin_m && p.origin_m[2]) || 0;
  const ecc = p.eccentricity_m ? ` ecc=${p.eccentricity_m}m` : '';
  const rx = Number(p.rot_x_deg || 0);
  const ry = Number(p.rot_y_deg || 0);
  const rz = Number((p.rot_z_deg ?? p.yaw_deg) || 0);
  const rot = (Math.abs(rx) > 1e-9 || Math.abs(ry) > 1e-9 || Math.abs(rz) > 1e-9)
    ? ` R=(${formatRotationValue(rx)},${formatRotationValue(ry)},${formatRotationValue(rz)})`
    : '';
  return `${p.type.toUpperCase()} ${ori} L=${p.length_m}m H=${p.height_m}m N=${p.n_bays}${ecc}${rot}`
    + ` @(${ox},${oy},${oz})` + chords + prof;
}

function renderTrussList() {
  trussListEl.innerHTML = '';
  if (trussExportListBtn) trussExportListBtn.disabled = trussList.length === 0;
  trussList.forEach((p, idx) => {
    const row = document.createElement('div');
    row.className = 'truss-item';
    if (idx === trussEditingIndex) row.classList.add('active');
    row.title = 'Cliquer pour modifier ce treillis';
    row.addEventListener('click', () => {
      populateTrussForm(p);
      setTrussEditingIndex(idx);
      renderTrussList();
      setTrussStatus(`Treillis #${idx + 1} chargé pour modification`, 'ok');
    });
    const i = document.createElement('span');
    i.className = 'truss-idx'; i.textContent = `${idx + 1}`;
    const d = document.createElement('span');
    d.className = 'truss-desc'; d.textContent = describeTruss(p);
    const rm = document.createElement('button');
    rm.className = 'truss-remove'; rm.type = 'button'; rm.textContent = '×';
    rm.addEventListener('click', (event) => {
      event.stopPropagation();
      trussList.splice(idx, 1);
      if (trussEditingIndex === idx) setTrussEditingIndex(null);
      else if (trussEditingIndex !== null && trussEditingIndex > idx) {
        setTrussEditingIndex(trussEditingIndex - 1);
      }
      renderTrussList();
      refreshTrussPreview();
    });
    row.append(i, d, rm);
    trussListEl.appendChild(row);
  });
}

async function refreshTrussPreview() {
  if (trussList.length === 0) {
    clearTrussGroup();
    return;
  }
  try {
    const resp = await fetch('/api/truss/preview-list', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        trusses: trussList.map((p) => ({ ...p, export_chords: false })),
      }),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || !data.ok) {
      setTrussStatus(data.error || 'Erreur preview', 'error');
      return;
    }
    renderTrussOverlay(data.overlay);
    const totalM = data.reports.reduce((s, r) => s + r.n_members, 0);
    const totalN = data.reports.reduce((s, r) => s + r.n_nodes, 0);
    setTrussStatus(
      `${trussList.length} treillis : ${totalN} nœuds, ${totalM} barres (avant fusion)`,
      'ok'
    );
  } catch (e) {
    setTrussStatus(`Erreur : ${e.message}`, 'error');
  }
}

trussOrientationSel.addEventListener('change', () => {
  trussInclineRow.style.display =
    trussOrientationSel.value === 'inclined' ? '' : 'none';
});

if (trussLengthInput) trussLengthInput.addEventListener('input', syncAutoTrussBaysFromInputs);
if (trussHeightInput) trussHeightInput.addEventListener('input', syncAutoTrussBaysFromInputs);

if (trussAddBtn) {
  trussAddBtn.addEventListener('click', () => {
    try {
      const editing = trussEditingIndex !== null &&
        trussEditingIndex >= 0 &&
        trussEditingIndex < trussList.length;
      const existing = editing ? trussList[trussEditingIndex] : null;
      const p = editing
        ? trussFormPayload(trussEditingIndex, existing.origin_m, existing)
        : trussFormPayload();
      const sourcePanel = p.source_panel_id ? panelsById.get(p.source_panel_id) : null;
      if (!isTrussEligiblePanel(sourcePanel)) {
        setTrussStatus('Selectionne un contour ferme du calque FERME avant d ajouter un treillis.', 'error');
        return;
      }
      const auto = computeAutoTrussBays(p.length_m, p.height_m);
      if (!auto.ok) {
        setTrussStatus(auto.error, 'error');
        return;
      }
      p.n_bays = auto.n;
      if (p.length_m <= 0 || p.height_m <= 0 || p.n_bays < 1) {
        setTrussStatus('Longueur / hauteur / paires invalides', 'error');
        return;
      }
      if (editing) {
        trussList[trussEditingIndex] = p;
        setTrussStatus(`Treillis #${trussEditingIndex + 1} mis à jour`, 'ok');
        setTrussEditingIndex(null);
      } else {
        trussList.push(p);
        setTrussStatus(`Treillis #${trussList.length} ajouté`, 'ok');
      }
      // Consume the source-panel frame: any further "Add" without a new
      // panel click falls back to the manual XZ stack.
      trussSourcePanelFrame = null;
      renderTrussList();
      refreshTrussPreview();
    } catch (e) {
      console.error('truss add/update failed', e);
      setTrussStatus(`Erreur treillis : ${e.message}`, 'error');
    }
  });
} else {
  console.warn('truss-add-btn introuvable dans le DOM');
}

trussClearBtn.addEventListener('click', () => {
  trussList = [];
  setTrussEditingIndex(null);
  activeTrussFrame = null;
  trussSourcePanelFrame = null;
  renderTrussList();
  refreshTrussPreview();
  setTrussStatus('Liste vidée');
});

// On startup, render any model already loaded server-side (e.g. one built by
// the PNG tracing tool, which sets STATE["current"] before redirecting here).
// If no session exists, /api/preview returns 400 and we keep the empty overlay.
async function bootFromExistingSession() {
  try {
    const resp = await fetch('/api/preview');
    if (!resp.ok) return;
    const data = await resp.json().catch(() => ({}));
    if (!data || data.error) return;
    currentLayerColors = data.layer_colors || {};
    currentBeams = data.beams || [];
    currentSupports = data.supports || [];
    currentPanels = data.panels || [];
    buildIfcMeshes(data.meshes || []);
    buildBeams(currentBeams, currentLayerColors);
    buildPanelOutlines(currentPanels);
    renderPanelInspector(currentPanels);
    populatePanelFramingForm(data.panel_framing || {});
    setOpeningHeaderDoublingState(data.opening_header_doubling || {});
    setBeamDoublingState(data.beam_doubling || {});
    setMurExtFootReleaseState(data.mur_ext_foot_releases || {});
    setLoadDistributionPanelState(data.load_distribution_panels || {});
    buildProfileGlyphs();
    frameBox(data.bbox);
    overlay.classList.add('hidden');
    exportBtn.disabled = false;
    if (sciaPushBtn) sciaPushBtn.disabled = false;
    updateLocalExportButton();
    updateSciaUpdateExportButton();
    if (sciaCard) sciaCard.classList.remove('hidden');
    setStatus(
      `Modèle chargé. ${(data.beams || []).length} barres, ${(data.panels || []).length} panneaux.`,
      'ok'
    );
  } catch (e) {
    /* no current session — stay on the empty overlay */
  }
}
bootFromExistingSession();

if (trussExportListBtn) {
  trussExportListBtn.addEventListener('click', async () => {
    if (trussList.length === 0) return;
    setTrussStatus('Export SAF...');
    trussExportListBtn.disabled = true;
    try {
      const data = await exportTrussListXml();
      const exportName = data.def_name ? `${data.name} + ${data.def_name}` : data.name;
      setTrussStatus(
        `Exporte : ${exportName} (${data.total_nodes} noeuds, ${data.total_members} barres)`,
        'ok'
      );
    } catch (e) {
      setTrussStatus(`Erreur : ${e.message}`, 'error');
    } finally {
      trussExportListBtn.disabled = trussList.length === 0;
    }
  });
}
