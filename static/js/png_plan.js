/* PNG → SAF tracing tool.
 *
 * Trace wall centerlines over a floor-plan image, calibrate the scale on one
 * known dimension, set a wall height, and POST the geometry (in mm) to
 * /api/png/frame which extrudes + frames it and writes the SAF.
 *
 * Coordinate systems
 *   world  = a SHARED coordinate space (px) common to every storey, so floors
 *            stack/overlap. Walls/openings/cotes are stored in world px.
 *   screen = world * view.scale + (view.tx, view.ty).   (view is GLOBAL)
 *   image  = each level's background image is PLACED in world space via its own
 *            placement {x, y, scale}; world = place.xy + imagePx * place.scale.
 *            The user aligns a new floor's image onto the ghost of the others.
 * mm conversion: x_mm = x_px * mmPerPx ; y_mm = -y_px * mmPerPx (mmPerPx GLOBAL,
 * calibrated once; flip so the plan is not upside-down once extruded in 3D).
 */

const SNAP_PX = 12;        // endpoint snap radius (screen px)
const AXIS_SNAP_PX = 10;   // orthogonal snap tolerance (screen px)
const RIGHT_ANGLE_TOL_DEG = 5;   // on closing, edges within ±5° of an axis snap square
const LAYER_COLORS = { MUR_EXT: "#33cc4d", MUR_INT: "#66ccff", PLANCHER: "#ffd11a", TOITURE: "#b359f2", FERME: "#cc66ff" };
const OPENING_WALL_LAYERS = new Set(["MUR_EXT", "MUR_INT"]);
const OPENING_COLOR = "#ff8c1a";

const canvas = document.getElementById("png-canvas");
const ctx = canvas.getContext("2d");
const hud = document.getElementById("png-hud");

const state = {
  img: null,               // decoded Image of the ACTIVE level
  view: { scale: 1, tx: 0, ty: 0 },   // GLOBAL world->screen (shared by levels)
  mmPerPx: null,           // GLOBAL world px -> mm scale (calibrated once)
  place: { x: 0, y: 0, scale: 1 },    // ACTIVE level's image placement (world)
  draggingImg: null,       // { sx, sy, x0, y0 } while moving the image (align mode)
  crop: null,              // ACTIVE level image crop in source pixels: {x,y,w,h}
  dragCrop: null,          // { edges, crop, offset } while cropping the image
  mode: "idle",            // idle|scale|cote|wall-ext|wall-int|floor|roof|opening|edit|align-img|copy-wall|pan
  walls: [],               // { layer, pts:[[x,y],...] }   (world px)
  openings: [],            // { wall, seg, s0, s1, z0, z1 }   s in px, z in mm
  current: null,           // { layer, pts:[...] } in-progress polyline
  scalePts: [],            // up to 2 world points during calibration
  cotes: [],               // user dimension annotations: { a:[x,y], b:[x,y] }
  cotePts: [],             // first point while drawing a cote
  openingPick: null,       // { wall, seg, s0 } first click of a 2-click opening
  openingWidthMode: "manual",   // manual|points
  openingRepeatWidthMm: null,   // measured 2-click width reused when repeat is enabled
  copyGhostHover: null,    // nearest wall from another storey while copy-wall is active
  copyGhostPending: null,  // { hit, sx, sy } until mouseup confirms click vs drag
  cursor: null,            // world point under mouse (for rubber band)
  shift: false,
  profiles: [],            // profile catalog from /api/profiles
  currentProfile: null,    // chosen profile for NEW walls {H,B,lip,t,family,designation}
  fermeType: "horizontal", // current FERME truss type while tracing (vertical|horizontal)
  closeOrtho: false,       // optional clean 90-degree closure for rectangular traces
  dragging: false,
  dragStart: null,
  selection: null,         // { type:'wall'|'opening'|'cote', index } in edit mode
  dragVertex: null,        // { wall, pt } while dragging a vertex
  levels: [],              // storeys; the fields above mirror the ACTIVE level
  active: 0,
};

/* ---------- transforms ---------- */
function toScreen(p) {
  return [p[0] * state.view.scale + state.view.tx, p[1] * state.view.scale + state.view.ty];
}
function toWorld(sx, sy) {
  return [(sx - state.view.tx) / state.view.scale, (sy - state.view.ty) / state.view.scale];
}
function dist(a, b) { return Math.hypot(a[0] - b[0], a[1] - b[1]); }
function setFileInfo(text) { const el = document.getElementById("png-file-info"); if (el) el.textContent = text; }

function isWallLocked(w) { return !!(w && w.locked); }

// Move the WHOLE active storey (walls + openings + cotes) so the tracing stays
// glued to its image while aligning, and to register it onto another floor.
function translateActiveGeometry(dx, dy) {
  for (const w of state.walls) {
    if (isWallLocked(w)) continue;
    for (const p of w.pts) { p[0] += dx; p[1] += dy; }
  }
  for (const c of state.cotes) { c.a[0] += dx; c.a[1] += dy; c.b[0] += dx; c.b[1] += dy; }
}
function scaleActiveGeometry(px, py, f) {
  for (const w of state.walls) {
    if (isWallLocked(w)) continue;
    for (const p of w.pts) {
      p[0] = px + (p[0] - px) * f; p[1] = py + (p[1] - py) * f;
    }
  }
  for (const c of state.cotes) {
    c.a[0] = px + (c.a[0] - px) * f; c.a[1] = py + (c.a[1] - py) * f;
    c.b[0] = px + (c.b[0] - px) * f; c.b[1] = py + (c.b[1] - py) * f;
  }
  for (const o of state.openings) {
    if (isWallLocked(state.walls[o.wall])) continue;
    o.s0 *= f; o.s1 *= f;  // openings run along the walls
  }
}

/* ---------- canvas sizing ---------- */
function resize() {
  const dpr = window.devicePixelRatio || 1;
  const r = canvas.getBoundingClientRect();
  canvas.width = Math.round(r.width * dpr);
  canvas.height = Math.round(r.height * dpr);
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  draw();
}
window.addEventListener("resize", resize);

/* ---------- formatting ---------- */
function mmLabel(px) {
  if (state.mmPerPx == null) return `${Math.round(px)} px`;
  const mm = px * state.mmPerPx;
  return mm >= 1000 ? `${(mm / 1000).toFixed(2)} m` : `${Math.round(mm)} mm`;
}

/* ---------- snapping ---------- */
function allVertices() {
  const v = [];
  for (const w of state.walls) for (const p of w.pts) v.push(p);
  if (state.current) for (const p of state.current.pts) v.push(p);
  return v;
}
// Corners of the OTHER storeys' walls — snap targets so floors coincide 100%.
function ghostVertices() {
  const v = [];
  for (let i = 0; i < state.levels.length; i++) {
    if (i === state.active) continue;
    for (const w of state.levels[i].walls || []) for (const p of w.pts) v.push(p);
  }
  return v;
}
// Closest wall segment from another storey (within snap tolerance).
function nearestGhostWall(world, extraScreenPx = 0) {
  let best = null, bestD = (SNAP_PX + extraScreenPx) / state.view.scale;   // world-space tolerance
  for (let i = 0; i < state.levels.length; i++) {
    if (i === state.active) continue;
    for (let wi = 0; wi < (state.levels[i].walls || []).length; wi++) {
      const w = state.levels[i].walls[wi];
      if (!w.pts || w.pts.length < 2) continue;
      for (let k = 0; k < w.pts.length - 1; k++) {
        const pr = projectOnSeg(world, w.pts[k], w.pts[k + 1]);
        if (pr.dist < bestD) {
          bestD = pr.dist;
          best = {
            level: i, wall: wi, seg: k, source: w,
            a: w.pts[k], b: w.pts[k + 1], foot: pr.foot, dist: pr.dist,
          };
        }
      }
    }
  }
  return best;
}
// Closest point lying ON another storey's wall edge (within snap tolerance).
function nearestGhostEdgePoint(world) {
  const hit = nearestGhostWall(world);
  return hit ? [hit.foot[0], hit.foot[1]] : null;
}

function snapPoint(world) {
  const s = toScreen(world);
  // 1) snap to a CORNER: this level's vertices OR another storey's wall corners
  let best = null, bestD = SNAP_PX;
  for (const v of allVertices().concat(ghostVertices())) {
    const d = dist(s, toScreen(v));
    if (d < bestD) { bestD = d; best = v; }
  }
  if (best) return [best[0], best[1]];
  // 2) snap ONTO another storey's wall edge so the walls coincide exactly
  const onGhost = nearestGhostEdgePoint(world);
  if (onGhost) return onGhost;
  // 3) orthogonal snap to the previous vertex (auto, or forced with Shift)
  const prev = state.current && state.current.pts.length
    ? state.current.pts[state.current.pts.length - 1] : null;
  if (prev) {
    const dx = Math.abs(world[0] - prev[0]) * state.view.scale;
    const dy = Math.abs(world[1] - prev[1]) * state.view.scale;
    if (state.shift || Math.min(dx, dy) < AXIS_SNAP_PX) {
      if (dx < dy) return [prev[0], world[1]];   // vertical
      return [world[0], prev[1]];                 // horizontal
    }
  }
  return world;
}

// Square up a (nearly closed) wall loop: any edge within ±RIGHT_ANGLE_TOL_DEG
// of horizontal/vertical is snapped axis-aligned, so near-90° corners become
// exactly 90°. Edges that are deliberately diagonal (> tol) are left alone.
function orthogonalizeWall(wall) {
  let pts = wall.pts.map((p) => [p[0], p[1]]);
  const closed = pts.length >= 2 && dist(pts[0], pts[pts.length - 1]) < 1e-6;
  if (closed) pts.pop();
  const n = pts.length;
  if (n < 3) return;
  const tol = RIGHT_ANGLE_TOL_DEG * Math.PI / 180;
  const kind = [];
  for (let i = 0; i < n; i++) {
    const a = pts[i], b = pts[(i + 1) % n];
    const ang = Math.atan2(b[1] - a[1], b[0] - a[0]);
    const toH = Math.min(Math.abs(ang), Math.abs(Math.abs(ang) - Math.PI));   // to 0/180
    const toV = Math.abs(Math.abs(ang) - Math.PI / 2);                         // to 90/270
    if (toH < tol && toH <= toV) kind.push("h");
    else if (toV < tol) kind.push("v");
    else kind.push(null);
  }
  for (let iter = 0; iter < 8; iter++) {
    for (let i = 0; i < n; i++) {
      const j = (i + 1) % n;
      if (kind[i] === "h") { const y = (pts[i][1] + pts[j][1]) / 2; pts[i][1] = y; pts[j][1] = y; }
      else if (kind[i] === "v") { const x = (pts[i][0] + pts[j][0]) / 2; pts[i][0] = x; pts[j][0] = x; }
    }
  }
  wall.pts = pts.concat([[pts[0][0], pts[0][1]]]);   // re-close
}

/* project world point onto segment a-b -> { t, foot, dist } (t clamped 0..1) */
function projectOnSeg(p, a, b) {
  const abx = b[0] - a[0], aby = b[1] - a[1];
  const len2 = abx * abx + aby * aby || 1;
  let t = ((p[0] - a[0]) * abx + (p[1] - a[1]) * aby) / len2;
  t = Math.max(0, Math.min(1, t));
  const foot = [a[0] + abx * t, a[1] + aby * t];
  return { t, foot, dist: dist(p, foot) };
}
function nearestSegment(world, layers = null) {
  let best = null, bestD = SNAP_PX / state.view.scale + 8 / state.view.scale;
  state.walls.forEach((w, wi) => {
    if (layers && !layers.has(w.layer)) return;
    for (let i = 0; i < w.pts.length - 1; i++) {
      const pr = projectOnSeg(world, w.pts[i], w.pts[i + 1]);
      if (pr.dist < bestD) { bestD = pr.dist; best = { wall: wi, seg: i, t: pr.t, a: w.pts[i], b: w.pts[i + 1] }; }
    }
  });
  return best;
}

function nearestVertex(world) {
  let best = null, bestD = SNAP_PX;
  const s = toScreen(world);
  state.walls.forEach((w, wi) => w.pts.forEach((p, pi) => {
    const d = dist(s, toScreen(p));
    if (d < bestD) { bestD = d; best = { wall: wi, pt: pi }; }
  }));
  return best;
}

function clonePoint(p) { return [p[0], p[1]]; }
function samePoint(a, b, tol = 1e-6) {
  return Math.abs(a[0] - b[0]) <= tol && Math.abs(a[1] - b[1]) <= tol;
}
function samePolyline(aPts, bPts) {
  if (!Array.isArray(aPts) || !Array.isArray(bPts) || aPts.length !== bPts.length) return false;
  let direct = true, reverse = true;
  for (let i = 0; i < aPts.length; i++) {
    if (!samePoint(aPts[i], bPts[i])) direct = false;
    if (!samePoint(aPts[i], bPts[bPts.length - 1 - i])) reverse = false;
  }
  return direct || reverse;
}
function findMatchingActiveSegment(a, b) {
  for (let wi = 0; wi < state.walls.length; wi++) {
    const w = state.walls[wi];
    for (let i = 0; i < w.pts.length - 1; i++) {
      const p0 = w.pts[i], p1 = w.pts[i + 1];
      if ((samePoint(a, p0) && samePoint(b, p1)) || (samePoint(a, p1) && samePoint(b, p0))) return wi;
    }
  }
  return null;
}
function findMatchingActivePolyline(pts) {
  for (let wi = 0; wi < state.walls.length; wi++) {
    if (samePolyline(pts, state.walls[wi].pts)) return wi;
  }
  return null;
}
function copyGhostWallIntoActive(hit, wholeWall = false) {
  if (!hit || !hit.source) return false;
  const sourceLayer = String(hit.source.layer || "").toUpperCase();
  const layer = sourceLayer === "MUR_INT" ? "MUR_INT"
    : sourceLayer === "PLANCHER" ? "PLANCHER"
      : sourceLayer === "TOITURE" ? "TOITURE"
        : "MUR_EXT";
  const pts = wholeWall && hit.source.pts && hit.source.pts.length >= 2
    ? hit.source.pts.map(clonePoint)
    : [clonePoint(hit.a), clonePoint(hit.b)];
  if (pts.length < 2 || (pts.length === 2 && dist(pts[0], pts[1]) < 1e-6)) return false;

  const existing = wholeWall ? findMatchingActivePolyline(pts) : findMatchingActiveSegment(pts[0], pts[1]);
  if (existing != null) {
    state.walls[existing].locked = true;
    state.walls[existing].copiedFrom = { level: hit.level, wall: hit.wall, seg: hit.seg };
    state.selection = { type: "wall", index: existing };
    refreshTraceReadout();
    draw();
    saveTrace();
    return false;
  }

  state.walls.push({ layer, pts, profile: state.currentProfile, locked: true, copiedFrom: { level: hit.level, wall: hit.wall, seg: hit.seg } });
  state.selection = { type: "wall", index: state.walls.length - 1 };
  refreshTraceReadout();
  draw();
  saveTrace();
  return true;
}

function isCloseToCurrentStart(world) {
  if (!state.current || !state.current.pts || state.current.pts.length < 3) return false;
  return dist(toScreen(world), toScreen(state.current.pts[0])) <= SNAP_PX * 1.5;
}
function closeCurrentWallAtRightAngle() {
  if (!state.current || !state.current.pts || state.current.pts.length < 3) return false;
  const pts = state.current.pts;
  const start = pts[0];
  if (pts.length === 3) {
    // Three clicked corners of an orthogonal rectangle: add the missing fourth corner.
    const p1 = pts[1];
    const p2 = pts[2];
    const firstHorizontal = Math.abs(p1[0] - start[0]) >= Math.abs(p1[1] - start[1]);
    const corner = firstHorizontal ? [start[0], p2[1]] : [p2[0], start[1]];
    if (dist(corner, p2) > 1e-6 && dist(corner, start) > 1e-6) pts.push(corner);
  } else {
    // Last corner already exists: move it onto the axis that gives a 90-degree closure.
    const prev = pts[pts.length - 2];
    const last = pts[pts.length - 1];
    const lastSideHorizontal = Math.abs(last[0] - prev[0]) >= Math.abs(last[1] - prev[1]);
    if (lastSideHorizontal) last[0] = start[0];
    else last[1] = start[1];
  }
  if (!samePoint(pts[pts.length - 1], start)) pts.push(clonePoint(start));
  finishCurrentWall();
  draw();
  return true;
}

function nearestOpeningHit(world) {
  let best = null, bestD = (SNAP_PX + 4) / state.view.scale;
  state.openings.forEach((o, oi) => {
    const w = state.walls[o.wall]; if (!w) return;
    const a = w.pts[o.seg], b = w.pts[o.seg + 1]; if (!a || !b) return;
    const L = dist(a, b) || 1;
    const p0 = lerpSeg(a, b, o.s0 / L), p1 = lerpSeg(a, b, o.s1 / L);
    const pr = projectOnSeg(world, p0, p1);
    if (pr.dist < bestD) { bestD = pr.dist; best = oi; }
  });
  return best;
}

function nearestCoteHit(world) {
  let best = null, bestD = (SNAP_PX + 4) / state.view.scale;
  state.cotes.forEach((c, i) => {
    const pr = projectOnSeg(world, c.a, c.b);
    if (pr.dist < bestD) { bestD = pr.dist; best = i; }
  });
  return best;
}

// Snap a dragged vertex to other vertices (endpoint) or orthogonally to its
// polyline neighbours (Shift, or when already close to axis-aligned).
function editSnap(world, dv) {
  const w = state.walls[dv.wall];
  const s = toScreen(world);
  let best = null, bestD = SNAP_PX;
  state.walls.forEach((ow, wi) => ow.pts.forEach((p, pi) => {
    if (wi === dv.wall && pi === dv.pt) return;
    const d = dist(s, toScreen(p));
    if (d < bestD) { bestD = d; best = p; }
  }));
  if (best) return [best[0], best[1]];
  const neigh = [w.pts[dv.pt - 1], w.pts[dv.pt + 1]].filter(Boolean);
  for (const n of neigh) {
    const dx = Math.abs(world[0] - n[0]) * state.view.scale;
    const dy = Math.abs(world[1] - n[1]) * state.view.scale;
    if (state.shift || Math.min(dx, dy) < AXIS_SNAP_PX) {
      return dx < dy ? [n[0], world[1]] : [world[0], n[1]];
    }
  }
  return world;
}

function deleteWall(i) {
  if (i < 0 || i >= state.walls.length) return;
  state.walls.splice(i, 1);
  // drop openings on this wall; shift indices of openings on later walls
  state.openings = state.openings
    .filter((o) => o.wall !== i)
    .map((o) => (o.wall > i ? { ...o, wall: o.wall - 1 } : o));
  refreshTraceReadout(); draw(); saveTrace();
}

function deleteOpening(i) {
  if (i < 0 || i >= state.openings.length) return;
  state.openings.splice(i, 1);
  refreshTraceReadout(); draw(); saveTrace();
}

function deleteSelection() {
  if (!state.selection) return;
  const { type, index } = state.selection;
  state.selection = null;
  if (type === "wall") deleteWall(index);
  else if (type === "opening") deleteOpening(index);
  else if (type === "cote") deleteCote(index);
}

function wallLengthPx(w) {
  let total = 0;
  for (let i = 1; i < w.pts.length; i++) total += dist(w.pts[i - 1], w.pts[i]);
  return total;
}

function renderElementList() {
  const el = document.getElementById("elem-list");
  if (!el) return;
  const rows = [];
  state.walls.forEach((w, i) => {
    const sel = state.selection && state.selection.type === "wall" && state.selection.index === i;
    const len = mmLabel(wallLengthPx(w));
    const ferme = w.layer === "FERME";
    const floor = w.layer === "PLANCHER";
    const roof = w.layer === "TOITURE";
    const lock = isWallLocked(w) ? " · verrouillé" : "";
    let name = ferme
      ? `Treillis ${i + 1} · ${w.fermeType === "vertical" ? "vert." : "horiz."} · ${w.pts.length} pts · ${len}`
      : `Mur ${i + 1} · ${w.layer} · ${w.pts.length} pts · ${len}${lock}`;
    const layerBtn = ferme ? "" : `<button class="elem-layer" data-i="${i}" title="Basculer ext./int.">⇄</button>`;
    if (floor) name = `Plancher ${i + 1} - ${w.pts.length} pts - ${len}${lock}`;
    if (roof) name = `Toiture ${i + 1} - ${w.pts.length} pts - ${len}${lock}`;
    rows.push(`<div class="elem-row${sel ? " sel" : ""}" data-type="wall" data-i="${i}">
      <span class="elem-swatch" style="background:${LAYER_COLORS[w.layer] || "#ccc"}"></span>
      <span class="elem-name">${name}</span>
      ${layerBtn}
      <button class="elem-del" data-type="wall" data-i="${i}" title="Supprimer">🗑</button>
    </div>`);
  });
  state.openings.forEach((o, i) => {
    const sel = state.selection && state.selection.type === "opening" && state.selection.index === i;
    const wmm = state.mmPerPx ? `${Math.round((o.s1 - o.s0) * state.mmPerPx)}×${Math.round(o.z1 - o.z0)} mm` : "";
    rows.push(`<div class="elem-row${sel ? " sel" : ""}" data-type="opening" data-i="${i}">
      <span class="elem-swatch" style="background:${OPENING_COLOR}"></span>
      <span class="elem-name">Ouverture ${i + 1} · sur Mur ${o.wall + 1} · ${wmm}</span>
      <button class="elem-del" data-type="opening" data-i="${i}" title="Supprimer">🗑</button>
    </div>`);
  });
  state.cotes.forEach((c, i) => {
    const sel = state.selection && state.selection.type === "cote" && state.selection.index === i;
    rows.push(`<div class="elem-row${sel ? " sel" : ""}" data-type="cote" data-i="${i}">
      <span class="elem-swatch" style="background:${COTE_COLOR}"></span>
      <span class="elem-name">Cote ${i + 1} · ${mmLabel(dist(c.a, c.b))}</span>
      <button class="elem-del" data-type="cote" data-i="${i}" title="Supprimer">🗑</button>
    </div>`);
  });
  el.innerHTML = rows.join("") || '<div class="muted small">aucun élément</div>';
}

function deleteCote(i) {
  if (i < 0 || i >= state.cotes.length) return;
  state.cotes.splice(i, 1);
  refreshTraceReadout(); draw(); saveTrace();
}

document.getElementById("elem-list").addEventListener("click", (e) => {
  const del = e.target.closest(".elem-del");
  const lay = e.target.closest(".elem-layer");
  const row = e.target.closest(".elem-row");
  if (del) {
    const i = +del.dataset.i;
    if (del.dataset.type === "wall") deleteWall(i);
    else if (del.dataset.type === "opening") deleteOpening(i);
    else if (del.dataset.type === "cote") deleteCote(i);
    state.selection = null; renderElementList();
    return;
  }
  if (lay) {
    const w = state.walls[+lay.dataset.i];
    if (w) {
      const order = ["MUR_EXT", "MUR_INT", "PLANCHER", "TOITURE"];
      const next = order[(order.indexOf(w.layer) + 1) % order.length];
      w.layer = next || "MUR_EXT";
      saveTrace(); renderElementList(); draw();
    }
    return;
  }
  if (row) {
    state.selection = { type: row.dataset.type, index: +row.dataset.i };
    renderElementList(); draw();
  }
});

document.getElementById("btn-del-sel").onclick = deleteSelection;

/* ---------- drawing ---------- */
function draw() {
  const r = canvas.getBoundingClientRect();
  ctx.clearRect(0, 0, r.width, r.height);
  ctx.fillStyle = "#1c1f24";
  ctx.fillRect(0, 0, r.width, r.height);

  // While aligning, show the OTHER storeys' images underneath (onion-skin) so
  // the current floor's photo can be registered onto the floor below.
  if (state.mode === "align-img" || state.mode === "copy-wall") drawGhostImages();
  if (state.img) {
    drawPlacedImage(state.img, state.place, state.mode === "align-img" ? 0.55 : 0.95, state.crop);
    if (state.mode === "align-img") drawImageCropFrame();
  }

  // ghost: the other storeys' walls, as an alignment reference
  drawGhostLevels();
  // committed walls (active level)
  for (const w of state.walls) drawPolyline(w.pts, LAYER_COLORS[w.layer] || "#ccc", true);
  // in-progress wall (rubber band to cursor)
  if (state.current && state.current.pts.length) {
    const pts = state.cursor ? state.current.pts.concat([state.cursor]) : state.current.pts;
    drawPolyline(pts, LAYER_COLORS[state.current.layer] || "#ccc", false);
  }
  // openings
  for (const o of state.openings) drawOpening(o);
  drawCotes();
  drawCopyGhostHover();
  drawSelection();
  if (state.openingPick) {
    const w = state.walls[state.openingPick.wall];
    const a = w.pts[state.openingPick.seg], b = w.pts[state.openingPick.seg + 1];
    const L = dist(a, b) || 1;
    const foot = lerpSeg(a, b, state.openingPick.s0 / L);
    const s0 = toScreen(foot);
    dot(s0, OPENING_COLOR, 5);
    if (state.cursor) {
      const seg = nearestSegment(state.cursor);
      if (seg && seg.wall === state.openingPick.wall && seg.seg === state.openingPick.seg) {
        const foot2 = lerpSeg(a, b, (seg.t * dist(seg.a, seg.b)) / L);
        const s1 = toScreen(foot2);
        ctx.strokeStyle = OPENING_COLOR; ctx.lineWidth = 4;
        ctx.beginPath(); ctx.moveTo(s0[0], s0[1]); ctx.lineTo(s1[0], s1[1]); ctx.stroke();
      }
    }
  }
  // scale calibration
  if (state.scalePts.length) {
    ctx.strokeStyle = "#ffd11a"; ctx.lineWidth = 2;
    ctx.beginPath();
    const s0 = toScreen(state.scalePts[0]); ctx.moveTo(s0[0], s0[1]);
    const end = state.scalePts[1] || state.cursor || state.scalePts[0];
    const s1 = toScreen(end); ctx.lineTo(s1[0], s1[1]); ctx.stroke();
    for (const p of state.scalePts) dot(toScreen(p), "#ffd11a", 4);
  }
}

function drawPlacedImage(img, place, alpha, crop = null) {
  const c = normalizedCrop(crop, img);
  const dpr = window.devicePixelRatio || 1;
  ctx.save();
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.translate(state.view.tx, state.view.ty);
  ctx.scale(state.view.scale, state.view.scale);
  ctx.translate(place.x, place.y);
  ctx.scale(place.scale, place.scale);
  ctx.globalAlpha = alpha;
  ctx.drawImage(img, c.x, c.y, c.w, c.h, c.x, c.y, c.w, c.h);
  ctx.restore();
}

const MIN_CROP_PX = 20;
function normalizedCrop(crop, img) {
  const iw = Math.max(1, img ? img.width || img.naturalWidth || 1 : 1);
  const ih = Math.max(1, img ? img.height || img.naturalHeight || 1 : 1);
  if (!crop || !isFinite(crop.x) || !isFinite(crop.y) || !isFinite(crop.w) || !isFinite(crop.h)) {
    return { x: 0, y: 0, w: iw, h: ih };
  }
  let x0 = Math.max(0, Math.min(iw, +crop.x || 0));
  let y0 = Math.max(0, Math.min(ih, +crop.y || 0));
  let x1 = Math.max(0, Math.min(iw, x0 + (+crop.w || iw)));
  let y1 = Math.max(0, Math.min(ih, y0 + (+crop.h || ih)));
  if (x1 - x0 < 1) { x0 = 0; x1 = iw; }
  if (y1 - y0 < 1) { y0 = 0; y1 = ih; }
  return { x: x0, y: y0, w: x1 - x0, h: y1 - y0 };
}
function fullCropForImage(img) {
  return { x: 0, y: 0, w: img.width || img.naturalWidth || 1, h: img.height || img.naturalHeight || 1 };
}
function imageToWorld(ix, iy, place = state.place) {
  return [place.x + ix * place.scale, place.y + iy * place.scale];
}
function screenToImage(sx, sy) {
  const w = toWorld(sx, sy);
  const s = state.place.scale || 1;
  return [(w[0] - state.place.x) / s, (w[1] - state.place.y) / s];
}
function drawImageCropFrame() {
  if (!state.img) return;
  const c = normalizedCrop(state.crop, state.img);
  const corners = [
    imageToWorld(c.x, c.y),
    imageToWorld(c.x + c.w, c.y),
    imageToWorld(c.x + c.w, c.y + c.h),
    imageToWorld(c.x, c.y + c.h),
  ].map(toScreen);
  ctx.save();
  ctx.strokeStyle = "#ffd11a";
  ctx.lineWidth = 2;
  ctx.setLineDash([7, 4]);
  ctx.beginPath();
  corners.forEach((p, i) => { i ? ctx.lineTo(p[0], p[1]) : ctx.moveTo(p[0], p[1]); });
  ctx.closePath();
  ctx.stroke();
  ctx.setLineDash([]);
  ctx.fillStyle = "#ffd11a";
  for (const p of corners) ctx.fillRect(p[0] - 4, p[1] - 4, 8, 8);
  for (const p of [
    [(corners[0][0] + corners[1][0]) / 2, (corners[0][1] + corners[1][1]) / 2],
    [(corners[1][0] + corners[2][0]) / 2, (corners[1][1] + corners[2][1]) / 2],
    [(corners[2][0] + corners[3][0]) / 2, (corners[2][1] + corners[3][1]) / 2],
    [(corners[3][0] + corners[0][0]) / 2, (corners[3][1] + corners[0][1]) / 2],
  ]) ctx.fillRect(p[0] - 3, p[1] - 3, 6, 6);
  ctx.restore();
}

// Decode + cache background images of non-active levels for the onion-skin.
const imageCache = new Map();   // dataUrl -> HTMLImageElement
function getCachedImage(dataUrl) {
  if (!dataUrl) return null;
  let img = imageCache.get(dataUrl);
  if (img) return img.complete && img.naturalWidth ? img : null;
  img = new Image();
  img.onload = () => draw();    // redraw once it is ready
  img.src = dataUrl;
  imageCache.set(dataUrl, img);
  return img.complete && img.naturalWidth ? img : null;
}

function drawGhostImages() {
  state.levels.forEach((L, i) => {
    if (i === state.active || !L.imgDataUrl) return;
    const img = getCachedImage(L.imgDataUrl);
    if (img) drawPlacedImage(img, L.place, 0.45, L.crop);
  });
}

function cropHitTest(sx, sy) {
  if (!state.img) return null;
  const c = normalizedCrop(state.crop, state.img);
  const p = screenToImage(sx, sy);
  const tol = Math.max(4, 10 / ((state.view.scale || 1) * (state.place.scale || 1)));
  const x0 = c.x, x1 = c.x + c.w, y0 = c.y, y1 = c.y + c.h;
  const withinX = p[0] >= x0 - tol && p[0] <= x1 + tol;
  const withinY = p[1] >= y0 - tol && p[1] <= y1 + tol;
  const left = Math.abs(p[0] - x0) <= tol && withinY;
  const right = Math.abs(p[0] - x1) <= tol && withinY;
  const top = Math.abs(p[1] - y0) <= tol && withinX;
  const bottom = Math.abs(p[1] - y1) <= tol && withinX;
  if (!(left || right || top || bottom)) return null;
  return { left, right, top, bottom };
}
function startCropDrag(edges, sx, sy) {
  if (!state.img || !edges) return false;
  const c = normalizedCrop(state.crop, state.img);
  const p = screenToImage(sx, sy);
  state.crop = c;
  state.dragCrop = {
    edges,
    crop: c,
    offset: {
      left: p[0] - c.x,
      right: p[0] - (c.x + c.w),
      top: p[1] - c.y,
      bottom: p[1] - (c.y + c.h),
    },
  };
  canvas.classList.add("dragging");
  return true;
}
function updateCropDrag(sx, sy) {
  if (!state.dragCrop || !state.img) return;
  const p = screenToImage(sx, sy);
  const c = state.dragCrop.crop;
  const e = state.dragCrop.edges;
  const o = state.dragCrop.offset;
  let x0 = c.x, x1 = c.x + c.w, y0 = c.y, y1 = c.y + c.h;
  const iw = state.img.width || state.img.naturalWidth || 1;
  const ih = state.img.height || state.img.naturalHeight || 1;
  const minW = Math.min(MIN_CROP_PX, iw);
  const minH = Math.min(MIN_CROP_PX, ih);
  if (e.left) x0 = Math.max(0, Math.min(x1 - minW, p[0] - o.left));
  if (e.right) x1 = Math.min(iw, Math.max(x0 + minW, p[0] - o.right));
  if (e.top) y0 = Math.max(0, Math.min(y1 - minH, p[1] - o.top));
  if (e.bottom) y1 = Math.min(ih, Math.max(y0 + minH, p[1] - o.bottom));
  state.crop = { x: x0, y: y0, w: x1 - x0, h: y1 - y0 };
  draw();
}

function drawGhostLevels() {
  ctx.save();
  // While aligning, the other storeys' walls are the reference to match, so
  // make them clearly visible (bright dashed + marked corners); otherwise faint.
  const activeRef = state.mode === "align-img" || state.mode === "copy-wall";
  const color = activeRef ? "rgba(255,170,40,0.95)" : "rgba(170,190,220,0.30)";
  ctx.lineWidth = activeRef ? 2 : 1.5;
  ctx.strokeStyle = color;
  if (activeRef) ctx.setLineDash([6, 4]);
  for (let i = 0; i < state.levels.length; i++) {
    if (i === state.active) continue;
    for (const w of state.levels[i].walls || []) {
      if (!w.pts || w.pts.length < 2) continue;
      ctx.beginPath();
      w.pts.forEach((p, k) => { const s = toScreen(p); k ? ctx.lineTo(s[0], s[1]) : ctx.moveTo(s[0], s[1]); });
      ctx.stroke();
      if (activeRef) for (const p of w.pts) dot(toScreen(p), color, 3);
    }
  }
  ctx.setLineDash([]);
  ctx.restore();
}

function drawCopyGhostHover() {
  if (state.mode !== "copy-wall" || !state.copyGhostHover) return;
  const h = state.copyGhostHover;
  const pts = state.shift && h.source && h.source.pts && h.source.pts.length >= 2
    ? h.source.pts
    : [h.a, h.b];
  ctx.save();
  ctx.setLineDash([]);
  ctx.lineWidth = 7;
  ctx.strokeStyle = "rgba(255,255,255,.45)";
  ctx.beginPath();
  pts.forEach((p, i) => { const s = toScreen(p); i ? ctx.lineTo(s[0], s[1]) : ctx.moveTo(s[0], s[1]); });
  ctx.stroke();
  ctx.lineWidth = 3;
  ctx.strokeStyle = LAYER_COLORS[h.source.layer] || "#ffd11a";
  ctx.beginPath();
  pts.forEach((p, i) => { const s = toScreen(p); i ? ctx.lineTo(s[0], s[1]) : ctx.moveTo(s[0], s[1]); });
  ctx.stroke();
  for (const p of pts) dot(toScreen(p), "#fff", 4);
  ctx.restore();
}

function drawPolyline(pts, color, committed) {
  if (pts.length < 1) return;
  ctx.lineWidth = committed ? 3 : 2;
  ctx.strokeStyle = color;
  ctx.beginPath();
  pts.forEach((p, i) => { const s = toScreen(p); i ? ctx.lineTo(s[0], s[1]) : ctx.moveTo(s[0], s[1]); });
  ctx.stroke();
  for (const p of pts) dot(toScreen(p), color, 3);
  // segment length labels (mm)
  ctx.fillStyle = "#e9eef5";
  ctx.font = "12px system-ui, sans-serif";
  for (let i = 0; i < pts.length - 1; i++) {
    const a = toScreen(pts[i]), b = toScreen(pts[i + 1]);
    const mid = [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2];
    const label = mmLabel(dist(pts[i], pts[i + 1]));
    ctx.save();
    ctx.fillStyle = "rgba(0,0,0,.55)";
    const w = ctx.measureText(label).width + 6;
    ctx.fillRect(mid[0] - w / 2, mid[1] - 16, w, 14);
    ctx.fillStyle = "#e9eef5";
    ctx.textAlign = "center";
    ctx.fillText(label, mid[0], mid[1] - 5);
    ctx.restore();
  }
}

function lerpSeg(a, b, t) { return [a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t]; }

function drawOpening(o) {
  const w = state.walls[o.wall];
  if (!w) return;
  const a = w.pts[o.seg], b = w.pts[o.seg + 1];
  const L = dist(a, b) || 1;
  const p0 = lerpSeg(a, b, o.s0 / L), p1 = lerpSeg(a, b, o.s1 / L);
  ctx.strokeStyle = OPENING_COLOR; ctx.lineWidth = 5;
  const s0 = toScreen(p0), s1 = toScreen(p1);
  ctx.beginPath(); ctx.moveTo(s0[0], s0[1]); ctx.lineTo(s1[0], s1[1]); ctx.stroke();
  const mid = toScreen(lerpSeg(a, b, (o.s0 + o.s1) / (2 * L)));
  ctx.fillStyle = OPENING_COLOR; ctx.font = "11px system-ui";
  ctx.textAlign = "center";
  ctx.fillText(`${Math.round((o.s1 - o.s0) * (state.mmPerPx || 0))}×${Math.round(o.z1 - o.z0)}`, mid[0], mid[1] + 16);
}

function dot(s, color, r) {
  ctx.fillStyle = color;
  ctx.beginPath(); ctx.arc(s[0], s[1], r, 0, Math.PI * 2); ctx.fill();
}

const COTE_COLOR = "#ffd11a";
function drawCote(a, b) {
  const sa = toScreen(a), sb = toScreen(b);
  ctx.strokeStyle = COTE_COLOR; ctx.lineWidth = 1.5;
  ctx.beginPath(); ctx.moveTo(sa[0], sa[1]); ctx.lineTo(sb[0], sb[1]); ctx.stroke();
  const dx = sb[0] - sa[0], dy = sb[1] - sa[1], len = Math.hypot(dx, dy) || 1;
  const px = -dy / len * 5, py = dx / len * 5;   // perpendicular end ticks
  ctx.beginPath();
  ctx.moveTo(sa[0] - px, sa[1] - py); ctx.lineTo(sa[0] + px, sa[1] + py);
  ctx.moveTo(sb[0] - px, sb[1] - py); ctx.lineTo(sb[0] + px, sb[1] + py);
  ctx.stroke();
  const mid = [(sa[0] + sb[0]) / 2, (sa[1] + sb[1]) / 2];
  const label = mmLabel(dist(a, b));
  ctx.font = "12px system-ui, sans-serif";
  const w = ctx.measureText(label).width + 6;
  ctx.fillStyle = "rgba(0,0,0,.6)"; ctx.fillRect(mid[0] - w / 2, mid[1] - 16, w, 14);
  ctx.fillStyle = COTE_COLOR; ctx.textAlign = "center"; ctx.fillText(label, mid[0], mid[1] - 5);
}
function drawCotes() {
  for (const c of state.cotes) drawCote(c.a, c.b);
  if (state.cotePts.length === 1 && state.cursor) drawCote(state.cotePts[0], state.cursor);
}

function drawSelection() {
  if (!state.selection) return;
  if (state.selection.type === "wall") {
    const w = state.walls[state.selection.index];
    if (!w) return;
    ctx.lineWidth = 6; ctx.strokeStyle = "rgba(255,255,255,.45)";
    ctx.beginPath();
    w.pts.forEach((p, i) => { const s = toScreen(p); i ? ctx.lineTo(s[0], s[1]) : ctx.moveTo(s[0], s[1]); });
    ctx.stroke();
    if (isWallLocked(w)) return;
    for (const p of w.pts) {     // draggable vertex handles
      const s = toScreen(p);
      ctx.fillStyle = "#fff"; ctx.strokeStyle = "#1c1f24"; ctx.lineWidth = 2;
      ctx.beginPath(); ctx.arc(s[0], s[1], 5, 0, Math.PI * 2); ctx.fill(); ctx.stroke();
    }
  } else if (state.selection.type === "opening") {
    const o = state.openings[state.selection.index];
    const w = o && state.walls[o.wall];
    if (!w) return;
    const a = w.pts[o.seg], b = w.pts[o.seg + 1];
    if (!a || !b) return;
    const L = dist(a, b) || 1;
    const s0 = toScreen(lerpSeg(a, b, o.s0 / L)), s1 = toScreen(lerpSeg(a, b, o.s1 / L));
    ctx.lineWidth = 8; ctx.strokeStyle = "rgba(255,255,255,.5)";
    ctx.beginPath(); ctx.moveTo(s0[0], s0[1]); ctx.lineTo(s1[0], s1[1]); ctx.stroke();
  } else if (state.selection.type === "cote") {
    const c = state.cotes[state.selection.index];
    if (!c) return;
    const sa = toScreen(c.a), sb = toScreen(c.b);
    ctx.lineWidth = 6; ctx.strokeStyle = "rgba(255,255,255,.55)";
    ctx.beginPath(); ctx.moveTo(sa[0], sa[1]); ctx.lineTo(sb[0], sb[1]); ctx.stroke();
  }
}

/* ---------- mode / UI ---------- */
const buttons = {
  scale: document.getElementById("btn-scale"),
  cote: document.getElementById("btn-cote"),
  "wall-ext": document.getElementById("btn-ext"),
  "wall-int": document.getElementById("btn-int"),
  floor: document.getElementById("btn-floor"),
  roof: document.getElementById("btn-roof"),
  opening: document.getElementById("btn-open"),
  edit: document.getElementById("btn-edit"),
  "align-img": document.getElementById("btn-align"),
  "copy-wall": document.getElementById("btn-copy-wall"),
  pan: document.getElementById("btn-pan"),
};
function setMode(mode) {
  finishCurrentWall();
  state.mode = mode;
  state.scalePts = [];
  state.cotePts = [];
  state.openingPick = null;
  state.copyGhostHover = null;
  state.copyGhostPending = null;
  state.dragCrop = null;
  for (const [m, btn] of Object.entries(buttons)) btn.classList.toggle("active", m === mode);
  const fv = document.getElementById("btn-ferme-v"), fh = document.getElementById("btn-ferme-h");
  if (fv) fv.classList.toggle("active", mode === "ferme" && state.fermeType === "vertical");
  if (fh) fh.classList.toggle("active", mode === "ferme" && state.fermeType === "horizontal");
  canvas.classList.toggle("pan", mode === "pan" || mode === "align-img");
  canvas.classList.toggle("edit", mode === "edit");
  canvas.style.cursor = "";
  updateHud();
  draw();
}
// Clicking the already-active tool toggles it off (back to neutral "Déplacer").
function toggleMode(m) { setMode(state.mode === m ? "pan" : m); }
buttons.scale.onclick = () => toggleMode("scale");
buttons.cote.onclick = () => toggleMode("cote");
buttons["wall-ext"].onclick = () => toggleMode("wall-ext");
buttons["wall-int"].onclick = () => toggleMode("wall-int");
buttons.floor.onclick = () => toggleMode("floor");
buttons.roof.onclick = () => toggleMode("roof");
buttons.opening.onclick = () => toggleMode("opening");
buttons.edit.onclick = () => toggleMode("edit");
buttons["align-img"].onclick = () => toggleMode("align-img");
buttons["copy-wall"].onclick = () => toggleMode("copy-wall");
buttons.pan.onclick = () => setMode("pan");

// FERME truss layer: two buttons pick the type (vertical/horizontal) + enter ferme mode.
function pickFerme(type) {
  if (state.mode === "ferme" && state.fermeType === type) { setMode("pan"); return; }
  state.fermeType = type;
  setMode("ferme");
}
document.getElementById("btn-ferme-v").onclick = () => pickFerme("vertical");
document.getElementById("btn-ferme-h").onclick = () => pickFerme("horizontal");

function updateCloseOrthoButton() {
  document.getElementById("btn-close-ortho").classList.toggle("active", !!state.closeOrtho);
}
document.getElementById("btn-close-ortho").onclick = () => {
  state.closeOrtho = !state.closeOrtho;
  updateCloseOrthoButton();
  saveTrace();
};

const OPENING_PRESETS = {
  door: { width: 900, sill: 0, head: 2100 },
  window: { width: 1200, sill: 1000, head: 2200 },
};
function setOpeningWidthMode(mode, persist = true) {
  state.openingWidthMode = mode === "points" ? "points" : "manual";
  state.openingPick = null;
  if (state.openingWidthMode === "manual") state.openingRepeatWidthMm = null;
  updateOpeningModeButtons();
  updateHud();
  draw();
  if (persist) saveTrace();
}
function updateOpeningModeButtons() {
  document.getElementById("op-mode-manual").classList.toggle("active", state.openingWidthMode === "manual");
  document.getElementById("op-mode-points").classList.toggle("active", state.openingWidthMode === "points");
}
function openingValues() {
  return {
    width: parseFloat(document.getElementById("op-width").value) || 0,
    sill: parseFloat(document.getElementById("op-sill").value) || 0,
    head: parseFloat(document.getElementById("op-head").value) || 0,
  };
}
function sameOpeningPreset(values, preset) {
  return Math.abs(values.width - preset.width) < 1e-6
    && Math.abs(values.sill - preset.sill) < 1e-6
    && Math.abs(values.head - preset.head) < 1e-6;
}
function updateOpeningPresetButtons() {
  const values = openingValues();
  document.getElementById("op-preset-door").classList.toggle("active", sameOpeningPreset(values, OPENING_PRESETS.door));
  document.getElementById("op-preset-window").classList.toggle("active", sameOpeningPreset(values, OPENING_PRESETS.window));
}
function openingRepeatSame() {
  return !!document.getElementById("op-repeat-same").checked;
}
function openingHeightsOrAlert() {
  const z0 = Math.max(0, parseFloat(document.getElementById("op-sill").value) || 0);
  const z1 = parseFloat(document.getElementById("op-head").value) || 0;
  if (z1 <= z0) {
    alert("Le haut (linteau) doit être supérieur au bas (allège).");
    return null;
  }
  return { z0, z1 };
}
function addOpeningOnSegment(seg, s0, s1, z0, z1) {
  const L = dist(seg.a, seg.b);
  s0 = Math.max(0, Math.min(L, s0));
  s1 = Math.max(0, Math.min(L, s1));
  if (s1 < s0) [s0, s1] = [s1, s0];
  if (s1 - s0 < Math.max(10, 50 / (state.mmPerPx || 1))) return false;
  state.openings.push({ wall: seg.wall, seg: seg.seg, s0, s1, z0, z1 });
  refreshTraceReadout();
  draw();
  saveTrace();
  return true;
}
function addCenteredOpening(seg, widthMm, z0, z1) {
  const L = dist(seg.a, seg.b);
  const widthPx = Math.min(Math.max(50, widthMm) / state.mmPerPx, L);
  let s0 = seg.t * L - widthPx / 2, s1 = s0 + widthPx;
  if (s0 < 0) { s1 -= s0; s0 = 0; }
  if (s1 > L) { s0 -= (s1 - L); s1 = L; }
  return addOpeningOnSegment(seg, s0, s1, z0, z1);
}
function setOpeningPreset(width, sill, head) {
  document.getElementById("op-width").value = width;
  document.getElementById("op-sill").value = sill;
  document.getElementById("op-head").value = head;
  updateOpeningPresetButtons();
  saveTrace();
}
document.getElementById("op-preset-door").onclick = () => {
  const p = OPENING_PRESETS.door;
  setOpeningPreset(p.width, p.sill, p.head);
  setMode("opening");
};
document.getElementById("op-preset-window").onclick = () => {
  const p = OPENING_PRESETS.window;
  setOpeningPreset(p.width, p.sill, p.head);
  setMode("opening");
};
document.getElementById("op-mode-manual").onclick = () => setOpeningWidthMode("manual");
document.getElementById("op-mode-points").onclick = () => setOpeningWidthMode("points");
document.getElementById("op-repeat-same").addEventListener("change", () => {
  state.openingPick = null;
  if (!openingRepeatSame()) state.openingRepeatWidthMm = null;
  saveTrace();
  updateHud();
  draw();
});
document.getElementById("op-width").addEventListener("input", () => {
  state.openingPick = null;
  state.openingRepeatWidthMm = null;
  updateOpeningPresetButtons();
  updateHud();
  saveTrace();
});
for (const id of ["op-sill", "op-head"]) {
  document.getElementById(id).addEventListener("input", () => { updateOpeningPresetButtons(); saveTrace(); });
}

function updateHud() {
  const labels = {
    idle: "Choisis un outil", scale: "Clique 2 points d'une cote connue",
    cote: "Clique 2 points pour poser une cote",
    "wall-ext": "Trace le mur extérieur (Entrée = terminer)",
    "wall-int": "Trace le mur intérieur (Entrée = terminer)",
    floor: "Trace le panneau PLANCHER (Entree = terminer, clic depart = fermer)",
    roof: "Trace le panneau TOITURE (Entree = terminer, clic depart = fermer)",
    opening: "Clique sur un mur pour poser une ouverture",
    edit: "Clique pour sélectionner · glisse un sommet · Suppr pour effacer",
    "align-img": "Cale ce niveau · glisse dedans = déplacer · glisse les bords jaunes = rogner · molette = zoomer",
    "copy-wall": "Clique un mur fantôme pour le reprendre ici · XY verrouillé · Shift = mur complet",
    ferme: "Treillis FERME · trace le contour (Entrée = terminer, clic départ = fermer)",
    pan: "Glisse pour déplacer",
  };
  let text = labels[state.mode] || "";
  if (state.mode === "ferme") {
    text = state.fermeType === "vertical"
      ? "Treillis vertical · trace une ligne (Entrée = terminer)"
      : "Treillis horizontal · trace le contour, clique le départ pour fermer";
  }
  if (state.mode === "opening") {
    if (state.openingWidthMode === "manual") text = "Ouverture manuelle · clique le centre sur un mur";
    else if (openingRepeatSame() && state.openingRepeatWidthMm) {
      text = `Même fenêtre · clique les centres (${Math.round(state.openingRepeatWidthMm)} mm)`;
    } else if (state.openingPick) text = "Ouverture 2 clics · clique le deuxième bord";
    else text = "Ouverture 2 clics · clique le premier bord";
  }
  if ((state.mode === "wall-ext" || state.mode === "wall-int" || state.mode === "floor" || state.mode === "roof") && state.closeOrtho) {
    text += " · clique près du départ pour fermer à 90°";
  }
  hud.textContent = text;
}

function refreshTraceReadout() {
  const anyWalls = state.walls.length > 0 ||
    (state.levels || []).some((L, i) => i !== state.active && (L.walls || []).length > 0);
  document.getElementById("btn-generate").disabled = !(state.mmPerPx != null && anyWalls);
  renderElementList();
}

/* ---------- wall building ---------- */
function finishCurrentWall() {
  let pushed = false;
  if (state.current && state.current.pts.length >= 2) {
    // drop a trailing duplicate (from dblclick)
    const p = state.current.pts;
    if (p.length >= 2 && dist(p[p.length - 1], p[p.length - 2]) < 1e-6) p.pop();
    if (state.current.pts.length >= 2) { state.walls.push(state.current); pushed = true; }
  }
  state.current = null;
  refreshTraceReadout();
  if (pushed) saveTrace();
}

/* ---------- pointer events ---------- */
canvas.addEventListener("mousedown", (e) => {
  const rect = canvas.getBoundingClientRect();
  const sx = e.clientX - rect.left, sy = e.clientY - rect.top;
  const world = toWorld(sx, sy);

  if (state.mode === "pan" || e.button === 1) {
    state.dragging = true; state.dragStart = [sx, sy, state.view.tx, state.view.ty];
    canvas.classList.add("dragging");
    return;
  }

  if (state.mode === "align-img") {
    const cropHit = cropHitTest(sx, sy);
    if (cropHit && startCropDrag(cropHit, sx, sy)) return;
    state.draggingImg = { lastSx: sx, lastSy: sy };
    canvas.classList.add("dragging");
    return;
  }

  if (state.mode === "edit") {
    const v = nearestVertex(world);
    if (v) {                      // grab a vertex to drag it
      state.selection = { type: "wall", index: v.wall };
      if (!isWallLocked(state.walls[v.wall])) state.dragVertex = v;
      renderElementList(); draw(); return;
    }
    const op = nearestOpeningHit(world);
    if (op != null) { state.selection = { type: "opening", index: op }; renderElementList(); draw(); return; }
    const ci = nearestCoteHit(world);
    if (ci != null) { state.selection = { type: "cote", index: ci }; renderElementList(); draw(); return; }
    const seg = nearestSegment(world);
    state.selection = seg ? { type: "wall", index: seg.wall } : null;
    renderElementList(); draw();
    return;
  }

  if (state.mode === "copy-wall") {
    const hit = nearestGhostWall(world, 10);
    state.copyGhostHover = hit;
    if (hit) {
      state.copyGhostPending = { hit, sx, sy };
    } else {
      draw();
    }
    return;
  }

  if (!state.img) return;

  if (state.mode === "scale") {
    state.scalePts.push(world);
    if (state.scalePts.length === 2) {
      const px = dist(state.scalePts[0], state.scalePts[1]);
      const val = prompt("Distance réelle entre les 2 points (mm) :", "1500");
      const mm = parseFloat((val || "").replace(",", "."));
      if (px > 1 && mm > 0) {
        state.mmPerPx = mm / px;
        updateScaleReadout();
        saveTrace();
      }
      state.scalePts = [];
      setMode("idle");
    }
    draw();
    return;
  }

  if (state.mode === "cote") {
    state.cotePts.push(world);
    if (state.cotePts.length === 2) {
      state.cotes.push({ a: state.cotePts[0], b: state.cotePts[1] });
      state.cotePts = [];
      refreshTraceReadout();
      saveTrace();
    }
    draw();
    return;
  }

  if (state.mode === "wall-ext" || state.mode === "wall-int" || state.mode === "floor" || state.mode === "roof" || state.mode === "ferme") {
    const layer = state.mode === "ferme" ? "FERME"
      : state.mode === "floor" ? "PLANCHER"
        : state.mode === "roof" ? "TOITURE"
      : (state.mode === "wall-ext" ? "MUR_EXT" : "MUR_INT");
    if (!state.current) {
      state.current = { layer, pts: [], profile: state.currentProfile };
      if (layer === "FERME") {
        state.current.fermeType = state.fermeType || "horizontal";
        state.current.depth = parseFloat(gv("fe-depth")) || 500;
        state.current.z = parseFloat(gv("fe-z")) || 0;
      }
    }
    const snapped = snapPoint(world);
    if (isCloseToCurrentStart(snapped)) {
      if (state.closeOrtho) { closeCurrentWallAtRightAngle(); return; }
      // default closure: close on the start point, then square only the corners
      // within ±5° of a right angle (intentional diagonals are left as drawn).
      const start = state.current.pts[0];
      if (!samePoint(state.current.pts[state.current.pts.length - 1], start)) {
        state.current.pts.push(clonePoint(start));
      }
      orthogonalizeWall(state.current);
      finishCurrentWall();
      draw();
      return;
    }
    state.current.pts.push(snapped);
    refreshTraceReadout();
    draw();
    return;
  }

  if (state.mode === "opening") {
    if (state.mmPerPx == null) { alert("Cale d'abord l'échelle (étape 2)."); return; }
    const seg = nearestSegment(world, OPENING_WALL_LAYERS);
    if (!seg) return;   // click was not close enough to a wall
    const heights = openingHeightsOrAlert();
    if (!heights) return;
    const L = dist(seg.a, seg.b);

    if (state.openingWidthMode === "points") {
      if (openingRepeatSame() && state.openingRepeatWidthMm && !state.openingPick) {
        addCenteredOpening(seg, state.openingRepeatWidthMm, heights.z0, heights.z1);
        return;
      }
      const s = seg.t * L;
      if (!state.openingPick || state.openingPick.wall !== seg.wall || state.openingPick.seg !== seg.seg) {
        state.openingPick = { wall: seg.wall, seg: seg.seg, s0: s };
        updateHud();
        draw();
        return;
      }
      const widthMm = Math.abs(s - state.openingPick.s0) * state.mmPerPx;
      if (widthMm < 50) { state.openingPick = { wall: seg.wall, seg: seg.seg, s0: s }; draw(); return; }
      if (addOpeningOnSegment(seg, state.openingPick.s0, s, heights.z0, heights.z1)) {
        document.getElementById("op-width").value = Math.round(widthMm);
        state.openingRepeatWidthMm = openingRepeatSame() ? widthMm : null;
        updateOpeningPresetButtons();
      }
      state.openingPick = null;
      updateHud();
      draw();
      return;
    }

    state.openingPick = null;
    state.openingRepeatWidthMm = null;
    const widthMm = Math.max(50, parseFloat(document.getElementById("op-width").value) || 900);
    addCenteredOpening(seg, widthMm, heights.z0, heights.z1);
    return;   // stay in opening mode -> click again to place another identical one
  }
});

canvas.addEventListener("mousemove", (e) => {
  const rect = canvas.getBoundingClientRect();
  const sx = e.clientX - rect.left, sy = e.clientY - rect.top;
  if (state.dragging && state.dragStart) {
    state.view.tx = state.dragStart[2] + (sx - state.dragStart[0]);
    state.view.ty = state.dragStart[3] + (sy - state.dragStart[1]);
    draw();
    return;
  }
  if (state.dragCrop) {
    updateCropDrag(sx, sy);
    return;
  }
  if (state.copyGhostPending) {
    const moved = Math.hypot(sx - state.copyGhostPending.sx, sy - state.copyGhostPending.sy);
    if (moved > 5) {
      state.copyGhostPending = null;
    }
    draw();
    return;
  }
  if (state.draggingImg) {
    const dx = (sx - state.draggingImg.lastSx) / state.view.scale;
    const dy = (sy - state.draggingImg.lastSy) / state.view.scale;
    state.place.x += dx; state.place.y += dy;   // move the image…
    translateActiveGeometry(dx, dy);            // …and its tracing together
    state.draggingImg.lastSx = sx; state.draggingImg.lastSy = sy;
    draw();
    return;
  }
  if (state.dragVertex) {
    const w = state.walls[state.dragVertex.wall];
    if (w) { w.pts[state.dragVertex.pt] = editSnap(toWorld(sx, sy), state.dragVertex); draw(); }
    return;
  }
  const world = toWorld(sx, sy);
  if (state.mode === "copy-wall") {
    state.copyGhostHover = nearestGhostWall(world, 10);
    draw();
    return;
  }
  if (state.mode === "align-img") {
    const hit = cropHitTest(sx, sy);
    if (hit) canvas.style.cursor = (hit.left || hit.right) && (hit.top || hit.bottom) ? "nwse-resize"
      : (hit.left || hit.right) ? "ew-resize" : "ns-resize";
    else canvas.style.cursor = "";
    draw();
    return;
  }
  state.cursor = (state.mode === "wall-ext" || state.mode === "wall-int" || state.mode === "floor" || state.mode === "roof" || state.mode === "ferme") ? snapPoint(world) : world;
  if (state.mode === "scale" || state.mode === "cote" || state.current || state.mode === "opening") draw();
});

window.addEventListener("mouseup", () => {
  if (state.copyGhostPending) {
    copyGhostWallIntoActive(state.copyGhostPending.hit, state.shift);
    state.copyGhostPending = null;
  }
  state.dragging = false; state.dragStart = null;
  canvas.classList.remove("dragging");
  if (state.dragCrop) { state.dragCrop = null; saveTrace(); }
  if (state.dragVertex) { state.dragVertex = null; refreshTraceReadout(); saveTrace(); }
  if (state.draggingImg) { state.draggingImg = null; saveTrace(); }
});

canvas.addEventListener("dblclick", () => {
  if (state.current) { finishCurrentWall(); draw(); }
});

canvas.addEventListener("wheel", (e) => {
  e.preventDefault();
  const rect = canvas.getBoundingClientRect();
  const sx = e.clientX - rect.left, sy = e.clientY - rect.top;
  const factor = e.deltaY < 0 ? 1.1 : 1 / 1.1;
  if (state.mode === "align-img") {
    // zoom the WHOLE storey (image + tracing) around the cursor's world point
    const w = toWorld(sx, sy);
    const newScale = Math.max(0.01, Math.min(200, state.place.scale * factor));
    const f = newScale / state.place.scale;   // actual factor after clamping
    state.place.x = w[0] + (state.place.x - w[0]) * f;
    state.place.y = w[1] + (state.place.y - w[1]) * f;
    state.place.scale = newScale;
    scaleActiveGeometry(w[0], w[1], f);
    draw();
    saveTrace();
    return;
  }
  const before = toWorld(sx, sy);
  state.view.scale = Math.max(0.02, Math.min(50, state.view.scale * factor));
  const after = toWorld(sx, sy);
  state.view.tx += (after[0] - before[0]) * state.view.scale;
  state.view.ty += (after[1] - before[1]) * state.view.scale;
  draw();
}, { passive: false });

window.addEventListener("keydown", (e) => {
  if (e.key === "Shift") {
    state.shift = true;
    if (state.mode === "copy-wall") draw();
  }
  if (e.target.tagName === "INPUT" || e.target.tagName === "TEXTAREA") return;
  if (e.key === "Enter") { finishCurrentWall(); draw(); }
  else if (e.key === "Escape") { state.selection = null; setMode("pan"); renderElementList(); }   // finishes the wall (setMode commits it), then neutral mode
  else if (e.key === "Delete") { deleteSelection(); }
  else if (e.key === "Backspace" || (e.ctrlKey && e.key.toLowerCase() === "z")) { undo(); }
});
window.addEventListener("keyup", (e) => {
  if (e.key === "Shift") {
    state.shift = false;
    if (state.mode === "copy-wall") draw();
  }
});

function undo() {
  if (state.current && state.current.pts.length) state.current.pts.pop();
  else if (state.openings.length) state.openings.pop();
  else if (state.walls.length) state.walls.pop();
  refreshTraceReadout(); draw();
}

/* ---------- load image (file picker OR Ctrl+V paste) ---------- */
function loadImageBlob(blob, name) {
  const reader = new FileReader();
  reader.onload = () => setImageDataUrl(reader.result, name);
  reader.readAsDataURL(blob);   // dataURL so the image can be persisted locally
}

// Place a freshly-loaded image so it sits centred in the current viewport,
// regardless of the global view. The user then drags/zooms it (Aligner image)
// to register it onto the ghost of the other storeys.
function placeImageInView(imgW, imgH) {
  const r = canvas.getBoundingClientRect();
  const center = toWorld(r.width / 2, r.height / 2);
  const targetW = (r.width * 0.7) / state.view.scale;
  const targetH = (r.height * 0.7) / state.view.scale;
  const scale = Math.min(targetW / imgW, targetH / imgH) || 1;
  return { x: center[0] - (imgW * scale) / 2, y: center[1] - (imgH * scale) / 2, scale };
}

function setImageDataUrl(dataUrl, name) {
  const img = new Image();
  img.onload = () => {
    state.img = img;
    state.imgDataUrl = dataUrl;
    state.imgName = name;
    state.place = placeImageInView(img.width, img.height);
    state.crop = fullCropForImage(img);
    setFileInfo(`${name} — ${img.width}×${img.height} px`);
    commitActiveLevel();
    draw();
    saveTrace();
  };
  img.src = dataUrl;
}

// Drag & drop an image file onto the plan.
canvas.addEventListener("dragover", (e) => { e.preventDefault(); });
canvas.addEventListener("drop", (e) => {
  e.preventDefault();
  const file = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
  if (file && file.type.startsWith("image/")) loadImageBlob(file, file.name);
});

// Paste a screenshot of the plan straight from the clipboard (Ctrl+V).
window.addEventListener("paste", (e) => {
  const items = (e.clipboardData || window.clipboardData || {}).items || [];
  for (const item of items) {
    if (item.type && item.type.startsWith("image/")) {
      const blob = item.getAsFile();
      if (blob) { e.preventDefault(); loadImageBlob(blob, "capture (presse-papiers)"); }
      return;
    }
  }
});

/* ---------- generate ---------- */
// Convert one level's walls+openings (shared world px) into backend segments
// (mm), using the GLOBAL scale so every storey lands in the same coordinates.
function segmentsForLevel(L) {
  const mm = state.mmPerPx;
  if (mm == null) return [];
  const segs = [];
  L.walls.forEach((w, wi) => {
    if (w.layer === "FERME" || w.layer === "PLANCHER" || w.layer === "TOITURE") return;   // dedicated exporters below
    for (let i = 0; i < w.pts.length - 1; i++) {
      const a = w.pts[i], b = w.pts[i + 1];
      const ops = L.openings
        .filter((o) => o.wall === wi && o.seg === i)
        .map((o) => ({ s0: o.s0 * mm, s1: o.s1 * mm, z0: o.z0, z1: o.z1 }));
      segs.push({
        a: [a[0] * mm, -a[1] * mm],
        b: [b[0] * mm, -b[1] * mm],
        layer: w.layer,
        profile: w.profile || state.currentProfile || null,
        openings: ops,
      });
    }
  });
  return segs;
}

// PLANCHER contours -> horizontal slab panels at the active level base (mm).
function floorsForLevel(L) {
  const mm = state.mmPerPx;
  if (mm == null) return [];
  const out = [];
  for (const w of L.walls) {
    if (w.layer !== "PLANCHER" || w.pts.length < 3) continue;
    out.push({
      pts: w.pts.map((p) => [p[0] * mm, -p[1] * mm]),
      z: w.z || 0,
      profile: w.profile || state.currentProfile || null,
    });
  }
  return out;
}

// TOITURE contours -> horizontal roof panels at the active level top (mm).
function roofsForLevel(L) {
  const mm = state.mmPerPx;
  if (mm == null) return [];
  const out = [];
  for (const w of L.walls) {
    if (w.layer !== "TOITURE" || w.pts.length < 3) continue;
    const z = Number.isFinite(+w.z) ? +w.z : (+L.heightMm || 0);
    out.push({
      pts: w.pts.map((p) => [p[0] * mm, -p[1] * mm]),
      z,
      profile: w.profile || state.currentProfile || null,
    });
  }
  return out;
}

// FERME truss contours (traced as walls with layer FERME) -> ferme elements (mm).
function fermeForLevel(L) {
  const mm = state.mmPerPx;
  if (mm == null) return [];
  const out = [];
  for (const w of L.walls) {
    if (w.layer !== "FERME" || w.pts.length < 2) continue;
    out.push({
      type: w.fermeType || "horizontal",
      pts: w.pts.map((p) => [p[0] * mm, -p[1] * mm]),
      depth: w.depth || 500,
      z: w.z || 0,
      profile: w.profile || state.currentProfile || null,
    });
  }
  return out;
}

function buildLevelsPayload() {
  commitActiveLevel();
  if (state.mmPerPx == null) return [];
  return state.levels
    .filter((L) => L.walls.length)
    .map((L) => ({
      base_mm: L.baseMm, height_mm: L.heightMm,
      segments: segmentsForLevel(L), floors: floorsForLevel(L), roofs: roofsForLevel(L), ferme: fermeForLevel(L),
    }));
}

document.getElementById("btn-generate").onclick = async () => {
  finishCurrentWall();
  const levels = buildLevelsPayload();
  if (!levels.length) { document.getElementById("png-status").textContent = "Trace au moins un niveau avec une échelle calée."; return; }
  const status = document.getElementById("png-status");
  status.textContent = "Génération en cours…";
  // The "Paramètres" panel is hidden for now: use sensible defaults (bords only,
  // i.e. no studs — matches the current "juste les bords" validation focus).
  const body = {
    levels,
    spacing_mm: 600,
    framing: false,
    midrail: true,
    trusses: false,            // opening trusses are manual now
    project_name: "plan_png",
    stud: { H: 89, B: 51, lip: 16, t: 1.2 },
  };
  try {
    const res = await fetch("/api/png/frame", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const d = await res.json();
    if (!d.ok) { status.textContent = "Erreur : " + (d.error || res.status); return; }
    status.textContent = "✅ Modèle généré — ouverture dans Anthony Build…";
    document.getElementById("png-result").classList.remove("hidden");
    document.getElementById("png-result-stats").innerHTML =
      `<b>${d.panels}</b> panneaux · <b>${d.members}</b> barres · <b>${d.nodes}</b> nœuds<br>` +
      `SAF : <code>${d.path}</code>`;
    // The model is now the current session server-side; open the main 3D viewer
    // (Anthony Build) so the user can validate before continuing.
    openAnthonyBuild();
  } catch (err) {
    status.textContent = "Erreur réseau : " + err;
  }
};

function openAnthonyBuild() {
  // Stay inside the single pywebview window: persist the trace, then navigate
  // this window to the main 3D app (a new window would spawn the OS browser).
  saveTrace();
  window.location.href = "/";
}
document.getElementById("btn-open-3d").onclick = openAnthonyBuild;

document.getElementById("btn-push").onclick = async () => {
  const ps = document.getElementById("png-push-status");
  ps.textContent = "Envoi vers SCIA…";
  try {
    const res = await fetch("/api/scia/push", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ visible: true }),
    });
    const d = await res.json();
    ps.textContent = d.ok ? "✅ Importé dans SCIA." : "Erreur : " + (d.error || res.status);
  } catch (err) { ps.textContent = "Erreur : " + err; }
};

/* ---------- levels (storeys) + local persistence ---------- */
const STORE_KEY = "pngTrace.v2";
const OLD_KEY = "pngTrace.v1";
// Null-safe field helpers: a removed field reads as "" / false and ignores sets.
const gv = (id) => { const el = document.getElementById(id); return el ? el.value : ""; };
const gc = (id) => { const el = document.getElementById(id); return el ? el.checked : false; };
const sv = (id, v) => { const el = document.getElementById(id); if (el && v !== undefined && v !== null) el.value = v; };
const sc = (id, v) => { const el = document.getElementById(id); if (el && v !== undefined) el.checked = !!v; };

function blankLevel(name, baseMm, heightMm) {
  return {
    name, baseMm: +baseMm || 0, heightMm: +heightMm || 2700,
    walls: [], openings: [], cotes: [],
    imgDataUrl: "", imgName: "",
    place: { x: 0, y: 0, scale: 1 },   // image placement in shared world space
    crop: null,                         // image source crop in pixels
  };
}
function normalizeWalls(walls) {
  if (!Array.isArray(walls)) return [];
  return walls.map((w) => ({ ...w, locked: !!(w.locked || w.copiedFrom) }));
}
function normalizeLevel(L) {
  const place = (L.place && typeof L.place.scale === "number")
    ? { x: +L.place.x || 0, y: +L.place.y || 0, scale: +L.place.scale || 1 }
    : { x: 0, y: 0, scale: 1 };
  return {
    name: L.name || "Niveau",
    baseMm: +L.baseMm || 0,
    heightMm: +L.heightMm || 2700,
    walls: normalizeWalls(L.walls),
    openings: Array.isArray(L.openings) ? L.openings : [],
    cotes: Array.isArray(L.cotes) ? L.cotes : [],
    imgDataUrl: L.imgDataUrl || "",
    imgName: L.imgName || "",
    place,
    crop: L.crop && typeof L.crop === "object"
      ? { x: +L.crop.x || 0, y: +L.crop.y || 0, w: +L.crop.w || 0, h: +L.crop.h || 0 }
      : null,
  };
}
function initLevels() { state.levels = [blankLevel("RDC", 0, 2700)]; state.active = 0; }

function updateScaleReadout() {
  const el = document.getElementById("scale-readout");
  if (el) el.textContent =
    state.mmPerPx != null ? `échelle : 1 px = ${state.mmPerPx.toFixed(3)} mm` : "échelle : non calée";
}

// Flush the working state + per-level form fields into the active level.
// (view and mmPerPx are GLOBAL, persisted separately.)
function commitActiveLevel() {
  const L = state.levels[state.active];
  if (!L) return;
  L.walls = state.walls; L.openings = state.openings; L.cotes = state.cotes;
  L.imgDataUrl = state.imgDataUrl || ""; L.imgName = state.imgName || "";
  L.place = state.place;
  L.crop = state.crop;
  L.baseMm = parseFloat(gv("p-base")) || 0;
  L.heightMm = parseFloat(gv("p-height")) || 2700;
}

// Load a level into the working state. The global view/scale are kept so the
// floors stay overlaid on screen; only the level's own walls + image change.
function loadActiveLevel() {
  const L = state.levels[state.active];
  state.walls = L.walls; state.openings = L.openings; state.cotes = L.cotes;
  state.imgDataUrl = L.imgDataUrl || ""; state.imgName = L.imgName || "";
  state.place = L.place || { x: 0, y: 0, scale: 1 };
  state.crop = L.crop || null;
  state.selection = null; state.current = null;
  state.cotePts = []; state.scalePts = []; state.openingPick = null;
  state.dragVertex = null; state.draggingImg = null; state.dragCrop = null;
  sv("p-base", L.baseMm); sv("p-height", L.heightMm);
  updateScaleReadout();
  state.img = null;
  if (L.imgDataUrl) {
    const img = new Image();
    img.onload = () => {
      if (state.levels[state.active] === L) {
        state.img = img;
        state.crop = normalizedCrop(state.crop, img);
        draw();
      }
    };
    img.src = L.imgDataUrl;
    setFileInfo((L.imgName || "image") + " (niveau)");
  } else {
    setFileInfo("aucune image — colle avec Ctrl+V");
  }
  renderLevelTabs();
  refreshTraceReadout();
  draw();
}

function switchLevel(i) {
  if (i === state.active || i < 0 || i >= state.levels.length) return;
  commitActiveLevel();
  state.active = i;
  loadActiveLevel();
  saveTrace();
}
function addLevel() {
  commitActiveLevel();
  const prev = state.levels[state.active];
  const base = prev ? prev.baseMm + prev.heightMm : 0;
  state.levels.push(blankLevel(`Niveau ${state.levels.length + 1}`, base, prev ? prev.heightMm : 2700));
  state.active = state.levels.length - 1;
  loadActiveLevel();
  saveTrace();
}
function renameLevel() {
  const L = state.levels[state.active];
  const name = prompt("Nom du niveau :", L.name);
  if (name) { L.name = name; renderLevelTabs(); saveTrace(); }
}
function deleteLevelAt(i) {
  if (i == null) i = state.active;
  if (state.levels.length <= 1) { alert("Au moins un niveau est requis."); return; }
  if (i < 0 || i >= state.levels.length) return;
  if (!confirm(`Supprimer le niveau « ${state.levels[i].name} » ?`)) return;
  commitActiveLevel();
  state.levels.splice(i, 1);
  if (state.active > i) state.active -= 1;
  else if (state.active >= state.levels.length) state.active = state.levels.length - 1;
  loadActiveLevel();
  saveTrace();
}
function escapeHtml(s) {
  return String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
}
function renderLevelTabs() {
  const el = document.getElementById("level-tabbar");
  if (!el) return;
  const tabs = state.levels.map((L, i) => {
    const close = state.levels.length > 1
      ? `<button class="ltab-close" data-close="${i}" title="Supprimer ce niveau">×</button>` : "";
    return `<div class="ltab${i === state.active ? " active" : ""}" data-i="${i}" title="Double-clic = renommer">` +
      `<span class="ltab-name">${escapeHtml(L.name)}</span>` +
      `<span class="ltab-base">${Math.round(L.baseMm)}mm</span>${close}</div>`;
  }).join("");
  el.innerHTML = tabs + `<button class="ltab-add" title="Ajouter un niveau">＋</button>`;
}
document.getElementById("level-tabbar").addEventListener("click", (e) => {
  const close = e.target.closest(".ltab-close");
  if (close) { e.stopPropagation(); deleteLevelAt(+close.dataset.close); return; }
  if (e.target.closest(".ltab-add")) { addLevel(); return; }
  const tab = e.target.closest(".ltab");
  if (tab) switchLevel(+tab.dataset.i);
});
document.getElementById("level-tabbar").addEventListener("dblclick", (e) => {
  const tab = e.target.closest(".ltab");
  if (tab) { switchLevel(+tab.dataset.i); renameLevel(); }
});
document.getElementById("p-base").addEventListener("change", () => { commitActiveLevel(); renderLevelTabs(); saveTrace(); });
document.getElementById("p-height").addEventListener("change", () => { commitActiveLevel(); saveTrace(); });

function globalsObject() {
  return {
    active: state.active,
    mmPerPx: state.mmPerPx,
    view: state.view,
    ow: gv("op-width"), os: gv("op-sill"), oh: gv("op-head"),
    om: state.openingWidthMode,
    ors: gc("op-repeat-same"),
    orw: state.openingRepeatWidthMm,
    co: state.closeOrtho,
  };
}
function restoreGlobals(d) {
  if (typeof d.mmPerPx === "number") state.mmPerPx = d.mmPerPx;
  if (d.view && typeof d.view.scale === "number") state.view = d.view;
  sv("op-width", d.ow); sv("op-sill", d.os); sv("op-head", d.oh);
  state.openingWidthMode = d.om === "points" ? "points" : "manual";
  state.openingRepeatWidthMm = typeof d.orw === "number" ? d.orw : null;
  sc("op-repeat-same", d.ors);
  updateOpeningModeButtons();
  updateOpeningPresetButtons();
  state.closeOrtho = !!d.co;
  updateCloseOrthoButton();
}

function saveTrace() {
  commitActiveLevel();
  const g = globalsObject();
  // Try with the per-level background images; if it blows the quota, keep vectors only.
  try { localStorage.setItem(STORE_KEY, JSON.stringify({ levels: state.levels, ...g })); return; }
  catch (e) { /* fall through */ }
  const slim = state.levels.map((L) => ({ ...L, imgDataUrl: "" }));
  try { localStorage.setItem(STORE_KEY, JSON.stringify({ levels: slim, ...g })); } catch (e) { /* ignore */ }
}

function readStore(key) {
  try { const raw = localStorage.getItem(key); return raw ? JSON.parse(raw) : null; }
  catch (e) { return null; }
}

function restoreTrace() {
  const d = readStore(STORE_KEY);
  if (d && Array.isArray(d.levels) && d.levels.length) {
    state.levels = d.levels.map(normalizeLevel);
    state.active = Math.min(Math.max(0, d.active | 0), state.levels.length - 1);
    restoreGlobals(d);
    loadActiveLevel();
    return;
  }
  const old = readStore(OLD_KEY);   // migrate a v1 single-level trace into one level
  if (old && Array.isArray(old.walls)) {
    const p = old.params || {};
    state.levels = [normalizeLevel({
      name: "RDC", baseMm: 0, heightMm: parseFloat(p.height) || 2700,
      walls: old.walls, openings: old.openings, cotes: old.cotes,
      imgDataUrl: old.imgDataUrl, imgName: old.imgName,
      place: { x: 0, y: 0, scale: 1 },
    })];
    state.active = 0;
    if (typeof old.mmPerPx === "number") state.mmPerPx = old.mmPerPx;  // global now
    restoreGlobals({ ow: p.ow, os: p.os, oh: p.oh });
    loadActiveLevel();
    return;
  }
  initLevels();
  loadActiveLevel();
}

function fitToWalls() {
  const pts = [];
  for (const w of state.walls) for (const p of w.pts) pts.push(p);
  if (!pts.length) return;
  const xs = pts.map((p) => p[0]), ys = pts.map((p) => p[1]);
  const minX = Math.min(...xs), maxX = Math.max(...xs);
  const minY = Math.min(...ys), maxY = Math.max(...ys);
  const r = canvas.getBoundingClientRect();
  const s = Math.min(r.width / (maxX - minX || 1), r.height / (maxY - minY || 1)) * 0.85;
  state.view.scale = s;
  state.view.tx = (r.width - (maxX + minX) * s) / 2;
  state.view.ty = (r.height - (maxY + minY) * s) / 2;
}

/* ---------- profile library (per-wall section) ---------- */
function profileOf(p) {
  return { H: p.H, B: p.B, lip: p.lip, t: p.t, family: p.family || "C", designation: p.designation || "" };
}
async function loadProfiles() {
  const sel = document.getElementById("png-profile");
  try {
    const res = await fetch("/api/profiles");
    const d = await res.json();
    state.profiles = (d.profiles || []).filter((p) => p && p.H);
  } catch (e) { state.profiles = []; }
  if (!sel) return;
  if (!state.profiles.length) {
    sel.innerHTML = '<option>C89x51x16x1.2 (défaut)</option>';
    if (!state.currentProfile) {
      state.currentProfile = { H: 89, B: 51, lip: 16, t: 1.2, family: "C", designation: "89x51x16x1,2" };
    }
    return;
  }
  sel.innerHTML = state.profiles
    .map((p, i) => `<option value="${i}">${escapeHtml(p.label || p.designation || p.profile)}</option>`)
    .join("");
  let def = state.profiles.findIndex((p) =>
    (p.family || "C") !== "CD" && p.H === 89 && p.B === 51 && p.lip === 16 && Math.abs(p.t - 1.2) < 1e-6);
  if (def < 0) def = 0;
  sel.value = String(def);
  state.currentProfile = profileOf(state.profiles[def]);
}
document.getElementById("png-profile").addEventListener("change", (e) => {
  const i = +e.target.value;
  if (i >= 0 && state.profiles[i]) state.currentProfile = profileOf(state.profiles[i]);
  // if a wall is selected (edit mode), retag it with the chosen profile
  if (state.selection && state.selection.type === "wall") {
    const w = state.walls[state.selection.index];
    if (w) { w.profile = state.currentProfile; saveTrace(); renderElementList(); }
  }
});

window.addEventListener("beforeunload", saveTrace);

/* ---------- init ---------- */
resize();
updateHud();
restoreTrace();
loadProfiles();
updateOpeningModeButtons();
updateOpeningPresetButtons();
updateCloseOrthoButton();
