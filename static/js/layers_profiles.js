import * as THREE from 'three';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';

const fileInput = document.getElementById('profile-file-input');
const fileInfo = document.getElementById('profile-file-info');
const statusEl = document.getElementById('profile-status');
const projectEl = document.getElementById('profile-project');
const totalsEl = document.getElementById('profile-totals');
const tableBody = document.getElementById('profile-table-body');
const saveProjectBtn = document.getElementById('profile-save-project-btn');
const fileBtnLabel = document.getElementById('profile-file-btn-label');
const sourceTabButtons = Array.from(document.querySelectorAll('.lp-source-tab'));

// Two independent source slots (sub-tabs): a SCIA IFC and a VERTEX IFC can
// stay loaded side by side. Each slot snapshots its full UI state so switching
// tabs restores that model's table + 3D view + notes without re-uploading.
const SOURCE_LABELS = { scia: 'Charger IFC SCIA...', vertex: 'Charger IFC VERTEX...' };
let activeSource = 'scia';
function emptySlot() {
  return {
    project: null, sourceFile: null, originalLoaded: false,
    rows: [], meshes: [], annotations: [],
    fileInfo: 'aucun fichier charge', projectText: 'Aucun modele', totalsText: '',
    loaded: false,
  };
}
const slots = { scia: emptySlot(), vertex: emptySlot() };
let currentMeshes = [];
const leftTabButtons = Array.from(document.querySelectorAll('.lp-left-tab'));
const leftTabPanels = {
  table: document.getElementById('lp-left-tab-table'),
  notes: document.getElementById('lp-left-tab-notes'),
  history: document.getElementById('lp-left-tab-history'),
};
const historyListEl = document.getElementById('lp-history-list');
const historyCountEl = document.getElementById('lp-history-count');
const historySrcEl = document.getElementById('lp-history-src');

function setLeftTab(tab) {
  const key = leftTabPanels[tab] ? tab : 'table';
  for (const btn of leftTabButtons) {
    btn.classList.toggle('active', btn.dataset.tab === key);
  }
  for (const [name, panel] of Object.entries(leftTabPanels)) {
    if (panel) panel.classList.toggle('hidden', name !== key);
  }
}

for (const btn of leftTabButtons) {
  btn.addEventListener('click', () => setLeftTab(btn.dataset.tab));
}

let currentProject = null;
let currentSourceFile = null;

// --- Source sub-tabs (SCIA / VERTEX): snapshot + restore -------------------
function snapshotActiveSlot() {
  const s = slots[activeSource];
  s.project = currentProject;
  s.sourceFile = currentSourceFile;
  s.originalLoaded = originalLoaded;
  s.rows = readTableRows();
  s.meshes = currentMeshes;
  s.annotations = projectAnnotationsPayload();
  s.fileInfo = fileInfo.textContent;
  s.projectText = projectEl.textContent;
  s.totalsText = totalsEl.textContent;
  s.loaded = !!currentProject;
}

function restoreSlot(source) {
  const s = slots[source];
  currentProject = s.project;
  currentSourceFile = s.sourceFile;
  originalLoaded = s.originalLoaded;
  fileInfo.textContent = s.fileInfo || 'aucun fichier charge';
  projectEl.textContent = s.projectText || 'Aucun modele';
  totalsEl.textContent = s.totalsText || '';
  currentMeshes = s.meshes || [];
  render3D(currentMeshes);
  if (s.rows && s.rows.length) renderTable(s.rows);
  else setEmptyTable('Charge un fichier pour afficher le tableau.');
  restoreProjectAnnotations(s.annotations || [], false);
  if (saveProjectBtn) saveProjectBtn.disabled = !currentProject;
  if (noteSaveBtn) noteSaveBtn.disabled = !originalLoaded;
}

function markSlotLoaded(source) {
  const btn = sourceTabButtons.find((b) => b.dataset.source === source);
  if (btn) btn.classList.toggle('loaded', !!slots[source].loaded);
}

function setSourceTab(source) {
  const target = slots[source] ? source : 'scia';
  if (target === activeSource) return;
  snapshotActiveSlot();
  markSlotLoaded(activeSource);
  activeSource = target;
  for (const btn of sourceTabButtons) {
    btn.classList.toggle('active', btn.dataset.source === target);
  }
  if (fileBtnLabel) fileBtnLabel.textContent = SOURCE_LABELS[target] || 'Charger IFC...';
  restoreSlot(target);
  markSlotLoaded(target);
  loadHistoryList();   // show this tab's archived versions
  ensurePptxDeck();    // rebuild this tab's .pptx from the store if deleted
  setStatus('');
}

for (const btn of sourceTabButtons) {
  btn.addEventListener('click', () => setSourceTab(btn.dataset.source));
}

// ---------------------------------------------------------------------------
// Table (editable: entraxe, OSB, row removal)
// ---------------------------------------------------------------------------
function setStatus(message, kind = '') {
  statusEl.textContent = message || '';
  statusEl.className = `muted small ${kind}`;
}

function setEmptyTable(message) {
  tableBody.innerHTML =
    `<tr><td colspan="7" class="empty-cell">${message}</td></tr>`;
}

function formatMm(text) {
  const value = String(text || '').trim();
  if (!value) return '';
  const num = parseFloat(value.replace('mm', '').replace(',', '.').trim());
  return Number.isFinite(num) ? `${Math.round(num)} mm` : value;
}

function formatPanel(text) {
  const value = String(text || '').trim();
  if (!value) return '';
  const m = value.match(/^(\d+)\s*[xX*]\s*(\d+)$/);
  return m ? `${m[1]} x ${m[2]}` : value;
}

function makeEditableCell(value, formatter) {
  const cell = document.createElement('td');
  cell.className = 'editable';
  cell.textContent = value || '';
  cell.title = 'Double-clic pour modifier';
  cell.addEventListener('dblclick', () => {
    cell.contentEditable = 'true';
    cell.focus();
    const range = document.createRange();
    range.selectNodeContents(cell);
    const sel = window.getSelection();
    sel.removeAllRanges();
    sel.addRange(range);
  });
  const commit = () => {
    cell.contentEditable = 'false';
    cell.textContent = formatter(cell.textContent);
  };
  cell.addEventListener('blur', commit);
  cell.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { e.preventDefault(); cell.blur(); }
    if (e.key === 'Escape') { cell.blur(); }
  });
  return cell;
}

function renderTable(rows) {
  tableBody.innerHTML = '';
  if (!rows.length) {
    setEmptyTable('Aucun calque/profile detecte.');
    return;
  }
  for (const item of rows) {
    const tr = document.createElement('tr');

    const trim = (t) => String(t || '').trim();
    tr.appendChild(makeEditableCell(item.layer, trim));
    tr.appendChild(makeEditableCell(item.profile, trim));
    tr.appendChild(makeEditableCell(item.spacing, formatMm));

    const osb = document.createElement('td');
    osb.className = 'osb-cell';
    osb.textContent = item.osb || 'Non';
    osb.title = 'Clic : OSB oui / non';
    const epCell = makeEditableCell(item.osb_ep, formatMm);
    const panCell = makeEditableCell(item.osb_panneau, formatPanel);
    osb.addEventListener('click', () => {
      if (osb.textContent.trim().toLowerCase() === 'oui') {
        osb.textContent = 'Non';
        epCell.textContent = '';
        panCell.textContent = '';
      } else {
        osb.textContent = 'Oui';
        if (!epCell.textContent) epCell.textContent = item.osb_ep || '';
        if (!panCell.textContent) panCell.textContent = item.osb_panneau || '';
      }
    });
    tr.appendChild(osb);
    tr.appendChild(epCell);
    tr.appendChild(panCell);

    const del = document.createElement('td');
    del.className = 'del-cell';
    const btn = document.createElement('button');
    btn.className = 'row-del';
    btn.textContent = '✕';
    btn.title = 'Supprimer la ligne';
    btn.addEventListener('click', () => tr.remove());
    del.appendChild(btn);
    tr.appendChild(del);

    tableBody.appendChild(tr);
  }
}

// ---------------------------------------------------------------------------
// 3D view (Three.js) -- the IFC as it is, with its own colours
// ---------------------------------------------------------------------------
const canvas = document.getElementById('lp-canvas');
const legendEl = document.getElementById('lp-legend');
const renderer = new THREE.WebGLRenderer({ canvas, antialias: true });
renderer.setPixelRatio(window.devicePixelRatio);
renderer.setClearColor(0x11141a);
const scene = new THREE.Scene();
const camera = new THREE.PerspectiveCamera(45, 1, 0.1, 1e7);
camera.up.set(0, 0, 1);
camera.position.set(10, -10, 10);
const controls = new OrbitControls(camera, canvas);
controls.enableDamping = true;
controls.dampingFactor = 0.08;

scene.add(new THREE.AmbientLight(0xffffff, 0.6));
const d1 = new THREE.DirectionalLight(0xffffff, 0.75); d1.position.set(1, -1, 2); scene.add(d1);
const d2 = new THREE.DirectionalLight(0xc6d4ff, 0.4); d2.position.set(-1, 1, 1); scene.add(d2);

const modelGroup = new THREE.Group(); scene.add(modelGroup);
let gridHelper = null;
let modelDiag = 1;
const hiddenLayers = new Set();
const hiddenSections = new Set();   // keys: `${layer} ${section}`
const sectionKey = (layer, section) => `${layer} ${section || ''}`;
const escHtml = (s) => String(s).replace(/[&<>]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' }[c]));
const escAttr = (s) => String(s).replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

function resize() {
  const w = canvas.clientWidth, h = canvas.clientHeight;
  if (w && h && (canvas.width !== w || canvas.height !== h)) {
    renderer.setSize(w, h, false);
    camera.aspect = w / h;
    camera.updateProjectionMatrix();
  }
}
function loop() {
  resize();
  controls.update();
  updateLabels();
  renderer.render(scene, camera);
  requestAnimationFrame(loop);
}
// NB: loop() is started at the very end of the module, after the annotation
// state (annotations, labels…) is initialized — calling it earlier would hit
// those `let` bindings in their temporal dead zone and abort the script.

function clearGroup(group) {
  for (let i = group.children.length - 1; i >= 0; i--) {
    const child = group.children[i];
    if (child.geometry) child.geometry.dispose();
    if (child.material) child.material.dispose();
    group.remove(child);
  }
}

function applyLayerVisibility() {
  for (const mesh of modelGroup.children) {
    const ud = mesh.userData || {};
    const layerHidden = hiddenLayers.has(ud.layer);
    const secHidden = hiddenSections.has(sectionKey(ud.layer, ud.section));
    mesh.visible = !layerHidden && !secHidden;
  }
  for (const item of legendEl.querySelectorAll('[data-layer-toggle]')) {
    item.classList.toggle('off', hiddenLayers.has(item.dataset.layerToggle));
  }
  for (const item of legendEl.querySelectorAll('[data-section]')) {
    const layer = item.dataset.layer;
    const off = hiddenLayers.has(layer)
      || hiddenSections.has(sectionKey(layer, item.dataset.section));
    item.classList.toggle('off', off);
  }
}

function allLegendLayers() {
  return Array.from(legendEl.querySelectorAll('[data-layer-toggle]'))
    .map((b) => b.dataset.layerToggle);
}

// Right-click: show/hide just this calque (additive).
function toggleLayer(layer) {
  if (hiddenLayers.has(layer)) hiddenLayers.delete(layer);
  else hiddenLayers.add(layer);
  applyLayerVisibility();
}

// Left-click: isolate this calque (only it stays on). Clicking the already
// isolated calque restores all calques.
function isolateLayer(layer) {
  const layers = allLegendLayers();
  const alreadyIsolated = !hiddenLayers.has(layer)
    && layers.every((l) => l === layer || hiddenLayers.has(l));
  hiddenLayers.clear();
  hiddenSections.clear();
  if (!alreadyIsolated) {
    for (const l of layers) if (l !== layer) hiddenLayers.add(l);
  }
  applyLayerVisibility();
}

function allLegendSections() {
  return Array.from(legendEl.querySelectorAll('[data-section]'))
    .map((b) => ({ layer: b.dataset.layer, section: b.dataset.section }));
}

// Right-click: show/hide just this section (additive).
function toggleSection(layer, section) {
  const key = sectionKey(layer, section);
  if (hiddenSections.has(key)) hiddenSections.delete(key);
  else hiddenSections.add(key);
  applyLayerVisibility();
}

// Left-click: isolate this section across the whole model (only it stays on).
// Clicking the already isolated section restores everything.
function isolateSection(layer, section) {
  const layers = allLegendLayers();
  const sections = allLegendSections();
  const target = sectionKey(layer, section);
  const alreadyIsolated = !hiddenLayers.has(layer)
    && !hiddenSections.has(target)
    && layers.every((l) => l === layer || hiddenLayers.has(l))
    && sections.every((s) => sectionKey(s.layer, s.section) === target
      || hiddenSections.has(sectionKey(s.layer, s.section)));
  hiddenLayers.clear();
  hiddenSections.clear();
  if (!alreadyIsolated) {
    for (const l of layers) if (l !== layer) hiddenLayers.add(l);
    for (const s of sections) {
      const key = sectionKey(s.layer, s.section);
      if (key !== target) hiddenSections.add(key);
    }
  }
  applyLayerVisibility();
}

function render3D(meshes) {
  clearGroup(modelGroup);
  clearAnnotations();
  hiddenLayers.clear();
  hiddenSections.clear();
  if (gridHelper) { scene.remove(gridHelper); gridHelper = null; }
  legendEl.innerHTML = '';
  if (!meshes || !meshes.length) return;

  const box = new THREE.Box3();
  // layer -> { count, color, sections: Map(section -> { count, profile }) }
  const layerInfo = new Map();
  for (const m of meshes) {
    const geom = new THREE.BufferGeometry();
    geom.setAttribute('position', new THREE.Float32BufferAttribute(m.verts, 3));
    geom.setIndex(m.faces);
    geom.computeVertexNormals();
    const col = new THREE.Color(m.color[0], m.color[1], m.color[2]);
    const mat = new THREE.MeshStandardMaterial({
      color: col, roughness: 0.85, metalness: 0.0, side: THREE.DoubleSide,
    });
    const mesh = new THREE.Mesh(geom, mat);
    const section = m.section || '';
    mesh.userData = { layer: m.layer, name: m.name, guid: m.guid, type: m.type, section };
    modelGroup.add(mesh);
    box.expandByObject(mesh);
    let info = layerInfo.get(m.layer);
    if (!info) { info = { count: 0, color: m.color, sections: new Map() }; layerInfo.set(m.layer, info); }
    info.count += 1;
    if (section) {
      let s = info.sections.get(section);
      if (!s) { s = { count: 0, profile: m.profile || section }; info.sections.set(section, s); }
      s.count += 1;
    }
  }

  const size = new THREE.Vector3(); box.getSize(size);
  const center = new THREE.Vector3(); box.getCenter(center);
  const span = Math.max(size.x, size.y, 1) * 1.6;
  gridHelper = new THREE.GridHelper(span, 24, 0x2a2f37, 0x1d2128);
  gridHelper.rotation.x = Math.PI / 2;
  gridHelper.position.set(center.x, center.y, box.min.z);
  scene.add(gridHelper);

  const diag = size.length() || 1;
  modelDiag = diag;
  controls.target.copy(center);
  camera.near = Math.max(diag / 1000, 0.1);
  camera.far = diag * 100;
  camera.position.copy(center).add(new THREE.Vector3(diag * 0.7, -diag * 0.9, diag * 0.6));
  camera.updateProjectionMatrix();
  markerSize = Math.min(Math.max(diag * 0.01, 60), 400);  // clamped: robust to outliers

  legendEl.innerHTML = Array.from(layerInfo.keys()).sort().map((l) => {
    const info = layerInfo.get(l);
    const c = info.color.map((v) => Math.round(v * 255));
    const sw = `<span class="sw" style="background:rgb(${c[0]},${c[1]},${c[2]})"></span>`;
    const secEntries = Array.from(info.sections.entries())
      .sort((a, b) => a[1].profile.localeCompare(b[1].profile));
    const arrow = secEntries.length
      ? `<button type="button" class="lp-leg-exp" title="Voir les sections">▸</button>`
      : `<span class="lp-leg-exp-spacer"></span>`;
    const secHtml = secEntries.map(([sec, s]) =>
      `<button type="button" class="lp-leg-sec" data-layer="${escAttr(l)}" data-section="${escAttr(sec)}" `
      + `title="Clic gauche : afficher / cacher · clic droit : isoler ${escAttr(s.profile)}">`
      + `${sw}${escHtml(s.profile)} (${s.count})</button>`
    ).join('');
    return `<div class="lp-leg-layer">`
      + `<div class="lp-leg-row">${arrow}`
      + `<button type="button" class="lp-leg-toggle" data-layer-toggle="${escAttr(l)}" `
      + `title="Clic gauche : afficher / cacher · clic droit : isoler ${escAttr(l)}">`
      + `${sw}${escHtml(l)} (${info.count})</button></div>`
      + `<div class="lp-leg-sections" hidden>${secHtml}</div></div>`;
  }).join('');

  for (const item of legendEl.querySelectorAll('[data-layer-toggle]')) {
    item.addEventListener('click', () => toggleLayer(item.dataset.layerToggle));
    item.addEventListener('contextmenu', (e) => {
      e.preventDefault();
      isolateLayer(item.dataset.layerToggle);
    });
  }
  for (const arrow of legendEl.querySelectorAll('.lp-leg-exp')) {
    arrow.addEventListener('click', () => {
      const panel = arrow.closest('.lp-leg-layer').querySelector('.lp-leg-sections');
      if (!panel) return;
      const show = panel.hasAttribute('hidden');
      if (show) panel.removeAttribute('hidden'); else panel.setAttribute('hidden', '');
      arrow.classList.toggle('open', show);
    });
  }
  for (const item of legendEl.querySelectorAll('[data-section]')) {
    item.addEventListener('click', () => toggleSection(item.dataset.layer, item.dataset.section));
    item.addEventListener('contextmenu', (e) => {
      e.preventDefault();
      isolateSection(item.dataset.layer, item.dataset.section);
    });
  }
  applyLayerVisibility();
}

// ---------------------------------------------------------------------------
// Upload
// ---------------------------------------------------------------------------
async function uploadFile(file, restoreProject = null) {
  // A PowerPoint version is added ONLY when a genuinely different IFC is loaded
  // (new file name or size). Reloading / re-working the SAME file stays the same
  // version and must not re-import the existing notes.
  const outgoingName = currentProject?.project_name || '';
  // The project/deck stays the same (it keeps accumulating). Loading a new IFC
  // finalizes the outgoing model as its own version block; the incoming model
  // then gets the NEXT version on its first push.
  if (!restoreProject) {
    await archiveCurrentNotes();
    if (currentProject && annotations.length) {
      await pushPptxVersion(outgoingName).catch(() => {});
    }
  }
  sessionVersion[activeSource] = null;   // incoming model has no version yet
  fileInfo.textContent = `${file.name} (${(file.size / 1024).toFixed(1)} KB)`;
  projectEl.textContent = 'Analyse en cours...';
  totalsEl.textContent = '';
  setEmptyTable('Analyse en cours...');
  setStatus('Lecture du fichier...');
  fileInput.disabled = true;
  if (saveProjectBtn) saveProjectBtn.disabled = true;
  try {
    const formData = new FormData();
    formData.append('file', file);
    formData.append('source', activeSource);
    const resp = await fetch('/api/calques-profils/upload', { method: 'POST', body: formData });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || !data.ok) throw new Error(data.error || 'Analyse impossible');
    const rows = Array.isArray(data.rows) ? data.rows : [];
    const totals = data.totals || {};
    projectEl.textContent = data.project_name || data.filename || 'Modele charge';
    totalsEl.textContent = `${totals.rows || 0} lignes - ${totals.sections || 0} profiles detectes`;
    originalLoaded = !!data.original_exportable;
    currentSourceFile = file;
    currentMeshes = data.meshes || [];
    currentProject = {
      filename: restoreProject?.source_file || data.filename || file.name,
      project_name: restoreProject?.project_name || data.project_name || data.filename || file.name,
      stats: data.stats || {},
      totals,
    };
    projectEl.textContent = currentProject.project_name;
    renderTable(Array.isArray(restoreProject?.rows) ? restoreProject.rows : rows);
    render3D(currentMeshes);
    if (restoreProject) restoreProjectAnnotations(restoreProject.annotations || []);
    if (saveProjectBtn) saveProjectBtn.disabled = false;
    slots[activeSource].loaded = true;
    markSlotLoaded(activeSource);
    autoSaveProject();   // persist + activate this project's history/PowerPoint
    loadHistoryList();
    ensurePptxDeck();    // rebuild the .pptx from the store if it was deleted
    setStatus(restoreProject ? 'Projet JSON charge.' : 'Tableau et vue 3D prets.', 'ok');
  } catch (error) {
    projectEl.textContent = 'Erreur';
    totalsEl.textContent = '';
    setEmptyTable(error.message || 'Analyse impossible');
    setStatus(error.message || 'Analyse impossible', 'error');
    currentProject = null;
    currentSourceFile = null;
    currentMeshes = [];
  } finally {
    fileInput.disabled = false;
  }
}

fileInput.addEventListener('change', (event) => {
  const file = event.target.files[0];
  if (!file) return;
  if (file.name.toLowerCase().endsWith('.json')) loadProjectJsonFile(file);
  else uploadFile(file);
});

// ---------------------------------------------------------------------------
// Note history (per source tab): archive on model change + browse/reopen
// ---------------------------------------------------------------------------
function fmtHistoryWhen(ts) {
  const d = new Date(ts);
  if (Number.isNaN(d.getTime())) return String(ts || '');
  const p = (n) => String(n).padStart(2, '0');
  return `${p(d.getDate())}/${p(d.getMonth() + 1)}/${d.getFullYear()} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

async function archiveCurrentNotes() {
  try {
    if (!currentProject) return;
    const annotations = projectAnnotationsPayload();
    if (!annotations.length) return;   // nothing to keep -> no archive entry
    const project = {
      project_name: currentProject.project_name || '',
      source_file: currentProject.filename || '',
      rows: readTableRows(),
      annotations,
    };
    await fetch('/api/calques-profils/archive', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ source: activeSource, project }),
    });
  } catch (err) {
    // Archiving must never block loading a new model.
  }
}

async function loadHistoryList() {
  try {
    const resp = await fetch(`/api/calques-profils/history?source=${encodeURIComponent(activeSource)}`);
    const data = await resp.json().catch(() => ({}));
    renderHistoryList((data && data.entries) || [], data && data.project);
  } catch {
    renderHistoryList([], null);
  }
}

function renderHistoryList(entries, project) {
  const list = Array.isArray(entries) ? entries : [];
  if (historyCountEl) historyCountEl.textContent = `(${list.length})`;
  if (historySrcEl) {
    historySrcEl.textContent = project ? `· ${project}` : (activeSource === 'vertex' ? '· VERTEX' : '· SCIA');
  }
  if (!historyListEl) return;
  if (!project) {
    historyListEl.innerHTML = '<div class="lp-hist-empty">Aucun projet ouvert.<br>'
      + 'Enregistre (Save) ou ouvre un projet pour activer son historique.</div>';
    return;
  }
  if (!list.length) {
    historyListEl.innerHTML = '<div class="lp-hist-empty">Aucune version archivée pour ce projet.</div>';
    return;
  }
  historyListEl.innerHTML = '';
  for (const e of list) {
    const item = document.createElement('div');
    item.className = 'lp-hist-item';
    const n = Number(e.note_count) || 0;
    item.innerHTML =
      `<div class="hd"><span class="when">${escHtml(fmtHistoryWhen(e.timestamp))}</span>`
      + `<span class="cnt">${n} note${n > 1 ? 's' : ''}</span></div>`
      + `<div class="model">${escHtml(e.project_name || e.source_name || '')}</div>`
      + `<div class="acts"><button type="button" class="open">Ouvrir</button>`
      + `<button type="button" class="sec del">Supprimer</button></div>`;
    item.querySelector('.open').addEventListener('click', () => openHistoryEntry(e.id));
    item.querySelector('.del').addEventListener('click', () => deleteHistoryEntry(e.id, e));
    historyListEl.appendChild(item);
  }
}

async function openHistoryEntry(id) {
  setStatus('Chargement de la version archivée...');
  try {
    const resp = await fetch(
      `/api/calques-profils/history-entry?source=${encodeURIComponent(activeSource)}&id=${encodeURIComponent(id)}`,
    );
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || !data.ok) throw new Error(data.error || 'Historique illisible');
    const project = data.project || {};
    const src = project.source_ifc || {};
    if (!src.data_base64) throw new Error('IFC manquant dans cette archive.');
    const ifcFile = fileFromBase64(src.data_base64, src.name || project.source_file || 'modele.ifc', src.type);
    await uploadFile(ifcFile, project);   // restores the archived notes too
  } catch (err) {
    setStatus(err.message || 'Echec chargement historique', 'error');
  }
}

async function deleteHistoryEntry(id, entry) {
  const label = entry ? fmtHistoryWhen(entry.timestamp) : '';
  if (!window.confirm(`Supprimer définitivement la version archivée du ${label} ?`)) return;
  try {
    await fetch('/api/calques-profils/history-delete', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ source: activeSource, id }),
    });
  } catch {
    /* ignore */
  }
  loadHistoryList();
}

loadHistoryList();   // initial fill for the default (scia) tab

function fileToDataBase64(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.addEventListener('load', () => {
      const text = String(reader.result || '');
      resolve(text.includes(',') ? text.split(',', 2)[1] : text);
    });
    reader.addEventListener('error', () => reject(reader.error || new Error('Lecture fichier impossible')));
    reader.readAsDataURL(file);
  });
}

function fileFromBase64(dataBase64, name, type = 'application/octet-stream') {
  const binary = atob(String(dataBase64 || ''));
  const chunks = [];
  for (let offset = 0; offset < binary.length; offset += 8192) {
    const slice = binary.slice(offset, offset + 8192);
    const bytes = new Uint8Array(slice.length);
    for (let i = 0; i < slice.length; i++) bytes[i] = slice.charCodeAt(i);
    chunks.push(bytes);
  }
  return new File(chunks, name || 'modele.ifc', { type });
}

async function loadProjectObject(project) {
  const src = project.source_ifc || {};
  if (!src.data_base64) {
    throw new Error('Projet JSON sans IFC integre. Sauvegarde a nouveau le projet avec cette version.');
  }
  const ifcFile = fileFromBase64(
    src.data_base64,
    src.name || project.source_file || 'modele.ifc',
    src.type || 'application/octet-stream',
  );
  await uploadFile(ifcFile, project);
}

async function loadProjectJsonFile(file) {
  fileInfo.textContent = `${file.name} (${(file.size / 1024).toFixed(1)} KB)`;
  setStatus('Lecture projet JSON...');
  try {
    await loadProjectObject(JSON.parse(await file.text()));
  } catch (err) {
    projectEl.textContent = 'Erreur';
    totalsEl.textContent = '';
    setEmptyTable(err.message || 'Projet JSON impossible a charger');
    setStatus(err.message || 'Projet JSON impossible a charger', 'error');
    currentProject = null;
    currentSourceFile = null;
    if (saveProjectBtn) saveProjectBtn.disabled = true;
  }
}

// "Ouvrir projet": native dialog (desktop) sets the project home so its history
// + PowerPoint are found, then loads it. Falls back to the file picker in a
// plain browser (where no project home can be established).
const openProjectBtn = document.getElementById('profile-open-project-btn');
async function openProjectNative() {
  if (window.pywebview?.api?.open_intra_project) {
    setStatus('Ouverture du projet...');
    try {
      const res = await window.pywebview.api.open_intra_project(activeSource);
      if (!res?.ok) {
        if (res?.cancelled) { setStatus(''); return; }
        throw new Error(res?.error || 'Ouverture impossible');
      }
      await loadProjectObject(res.project || {});
      setStatus(`Projet ouvert : ${res.project_name || ''}`, 'ok');
      loadHistoryList();
      ensurePptxDeck();
    } catch (err) {
      setStatus(err.message || 'Ouverture impossible', 'error');
    }
    return;
  }
  // Browser fallback: pick a .json from disk (no project-scoped history).
  const picker = document.createElement('input');
  picker.type = 'file';
  picker.accept = '.json';
  picker.addEventListener('change', () => {
    const f = picker.files[0];
    if (f) loadProjectJsonFile(f);
  });
  picker.click();
}
if (openProjectBtn) openProjectBtn.addEventListener('click', openProjectNative);

function projectAnnotationsPayload() {
  return annotations.map((a, idx) => ({
    number: idx + 1,
    x: a.x,
    y: a.y,
    z: a.z,
    comment: a.comment || '',
    image: a.image || '',
    done: !!a.done,
    guid: a.guid || '',
    guids: a.guids || [],
    layer: a.layer || '',
    name: a.name || '',
    screenshot: a.screenshot || '',   // 3D view captured when the note was added
    shot_xy: a.shotXY || null,        // marker position in that screenshot (0..1)
  }));
}

async function buildProjectPayload() {
  const payload = {
    app: 'Anthony Intra',
    version: 1,
    source: activeSource,
    source_file: currentProject?.filename || '',
    project_name: currentProject?.project_name || projectEl.textContent.trim() || '',
    stats: currentProject?.stats || {},
    totals: currentProject?.totals || {},
    rows: readTableRows(),
    annotations: projectAnnotationsPayload(),
  };
  if (currentSourceFile) {
    payload.source_ifc = {
      name: currentSourceFile.name,
      type: currentSourceFile.type || 'application/octet-stream',
      size: currentSourceFile.size,
      data_base64: await fileToDataBase64(currentSourceFile),
    };
  }
  return payload;
}

async function saveProjectJson() {
  if (!currentProject) {
    setStatus('Charge d abord un modele.', 'error');
    return;
  }
  const project = await buildProjectPayload();
  saveProjectBtn.disabled = true;
  setStatus('Sauvegarde projet JSON...');
  try {
    if (window.pywebview?.api?.save_intra_project_json) {
      const res = await window.pywebview.api.save_intra_project_json(project, activeSource);
      if (!res?.ok) {
        if (res?.cancelled) {
          setStatus('Sauvegarde projet annulee.');
          return;
        }
        throw new Error(res?.error || 'Echec sauvegarde projet');
      }
      setStatus(`Projet enregistre : ${res.path} — historique actif pour ce projet.`, 'ok');
      lastPptxFingerprint[activeSource] = '';   // a new project home: allow first export
      loadHistoryList();   // now scoped to this project
      ensurePptxDeck();
      return;
    }
    const resp = await fetch('/api/calques-profils/save-project-json', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(project),
    });
    if (!resp.ok) {
      const e = await resp.json().catch(() => ({}));
      throw new Error(e.error || 'Echec sauvegarde projet');
    }
    const blob = await resp.blob();
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = `${(project.project_name || 'anthony_intra').replace(/[\\/:*?"<>|]+/g, '_')}_projet.json`;
    link.click();
    URL.revokeObjectURL(url);
    setStatus('Projet JSON telecharge.', 'ok');
  } catch (err) {
    setStatus(err.message || 'Echec sauvegarde projet', 'error');
  } finally {
    saveProjectBtn.disabled = !currentProject;
  }
}

if (saveProjectBtn) {
  saveProjectBtn.addEventListener('click', saveProjectJson);
}

// Auto-save: the project is written to the .exe root the moment a model is
// loaded (which also activates its history/PowerPoint) and again every 5 min.
let autoSaveBusy = false;
async function autoSaveProject(showStatus = false) {
  if (!currentProject || autoSaveBusy) return null;
  autoSaveBusy = true;
  try {
    const project = await buildProjectPayload();
    const resp = await fetch('/api/calques-profils/autosave', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ source: activeSource, project }),
    });
    const data = await resp.json().catch(() => ({}));
    if (data && data.ok) {
      loadHistoryList();   // history is now active for this auto-saved project
      ensurePptxDeck();
      if (showStatus) {
        const t = new Date().toLocaleTimeString('fr-FR', { hour: '2-digit', minute: '2-digit' });
        setStatus(`Projet auto-sauvegardé (${t}).`, 'ok');
      }
    }
    return data;
  } catch {
    return null;
  } finally {
    autoSaveBusy = false;
  }
}

setInterval(() => { autoSaveProject(true); }, 5 * 60 * 1000);   // every 5 minutes

// ---------------------------------------------------------------------------
// 3D annotations (notes) + save into the IFC
// ---------------------------------------------------------------------------
const noteToggle = document.getElementById('lp-note-toggle');
const noteSaveBtn = document.getElementById('lp-note-save');
const notePptxBtn = document.getElementById('lp-note-pptx');
const notesPanel = document.getElementById('lp-notes-panel');
const notesList = document.getElementById('lp-notes-list');
const notesCount = document.getElementById('lp-notes-count');
const noteForm = document.getElementById('lp-note-form');
const noteText = document.getElementById('lp-note-text');
const noteImg = document.getElementById('lp-note-img');
const noteRepeat = document.getElementById('lp-note-repeat');
const imgList = document.getElementById('lp-img-list');
const noteOk = document.getElementById('lp-note-ok');
const noteCancel = document.getElementById('lp-note-cancel');
const tooltip = document.getElementById('lp-tooltip');
const imgViewer = document.getElementById('lp-img-viewer');

let availableImages = [];
const noteImageUrl = (name) => `/api/calques-profils/note-image/${encodeURIComponent(name)}`;

async function loadNoteImages() {
  try {
    const resp = await fetch('/api/calques-profils/note-images');
    const data = await resp.json().catch(() => ({}));
    availableImages = Array.isArray(data.images) ? data.images : [];
  } catch { availableImages = []; }
}
loadNoteImages();

// Turn a plain text input into a clean, dark, searchable dropdown with image
// thumbnails. Keeps the input's value semantics (the chosen file name), so the
// rest of the note code is unchanged. Returns the wrapper for cleanup if needed.
function attachImageDropdown(input, onPick) {
  const wrap = document.createElement('div');
  wrap.className = 'lp-imgdd';
  input.parentNode.insertBefore(wrap, input);
  wrap.appendChild(input);
  const panel = document.createElement('div');
  panel.className = 'lp-imgdd-panel';
  panel.hidden = true;
  wrap.appendChild(panel);

  let kbdIndex = -1;
  let shown = [];

  function render() {
    const f = input.value.trim().toLowerCase();
    shown = availableImages.filter((n) => n.toLowerCase().includes(f));
    kbdIndex = -1;
    if (!shown.length) {
      panel.innerHTML = '<div class="lp-imgdd-empty">Aucune image trouvée</div>';
      return;
    }
    panel.innerHTML = shown.map((n) =>
      `<button type="button" class="lp-imgdd-opt" data-name="${escAttr(n)}">`
      + `<img loading="lazy" src="${noteImageUrl(n)}" alt=""><span>${escHtml(n)}</span></button>`
    ).join('');
    for (const b of panel.querySelectorAll('.lp-imgdd-opt')) {
      // mousedown (not click) so the choice registers before the input blurs.
      b.addEventListener('mousedown', (e) => {
        e.preventDefault();
        choose(b.dataset.name);
      });
    }
  }
  function open() { render(); panel.hidden = false; }
  function close() { panel.hidden = true; }
  function choose(name) {
    input.value = name;
    close();
    if (onPick) onPick(name);
  }
  input.addEventListener('focus', open);
  input.addEventListener('input', open);
  input.addEventListener('blur', () => setTimeout(close, 150));
  input.addEventListener('keydown', (e) => {
    if (panel.hidden) return;
    const opts = Array.from(panel.querySelectorAll('.lp-imgdd-opt'));
    if (e.key === 'Escape') { close(); return; }
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault();
      if (!opts.length) return;
      kbdIndex = (kbdIndex + (e.key === 'ArrowDown' ? 1 : -1) + opts.length) % opts.length;
      opts.forEach((o, i) => o.classList.toggle('kbd', i === kbdIndex));
      opts[kbdIndex].scrollIntoView({ block: 'nearest' });
    } else if (e.key === 'Enter' && kbdIndex >= 0) {
      e.preventDefault();
      choose(opts[kbdIndex].dataset.name);
    }
  });
  return wrap;
}

if (noteImg) attachImageDropdown(noteImg);

if (imgViewer) {
  imgViewer.addEventListener('click', () => imgViewer.classList.add('hidden'));
}
function showImageFull(name) {
  if (!imgViewer) return;
  imgViewer.querySelector('img').src = noteImageUrl(name);
  imgViewer.classList.remove('hidden');
}

const markerGroup = new THREE.Group();
scene.add(markerGroup);
const raycaster = new THREE.Raycaster();
const pointer = new THREE.Vector2();
let annotations = [];
let markerSize = 150;
let placing = false;
let pending = null;          // { point, guid, name, layer }
let multiNoteTemplate = null;
let originalLoaded = false;
let noteSeq = 0;
let downPos = null;
let selectedGuid = null;
let selectedGuids = new Set();
let intersectionFirst = null;
let pendingMarker = null;
let activeNoteId = null;

// HTML balloon labels overlay, projected onto the 3D anchors each frame.
const labelsContainer = document.createElement('div');
labelsContainer.id = 'lp-labels';
labelsContainer.style.cssText = 'position:absolute;inset:0;pointer-events:none;overflow:hidden;';
canvas.parentElement.appendChild(labelsContainer);

const HL_NONE = 0x000000;
const HL_NOTED = 0x3a1d00;
const HL_SELECT = 0x9a4d00;

function setPointer(ev) {
  const r = canvas.getBoundingClientRect();
  pointer.x = ((ev.clientX - r.left) / r.width) * 2 - 1;
  pointer.y = -((ev.clientY - r.top) / r.height) * 2 + 1;
}

function refreshHighlights() {
  const noted = new Set();
  for (const a of annotations) {
    const guids = Array.isArray(a.guids) && a.guids.length ? a.guids : [a.guid];
    for (const guid of guids) {
      if (guid) noted.add(guid);
    }
  }
  for (const mesh of modelGroup.children) {
    const g = mesh.userData && mesh.userData.guid;
    let hex = HL_NONE;
    if (g && selectedGuids.has(g)) hex = HL_SELECT;
    else if (g && noted.has(g)) hex = HL_NOTED;
    if (mesh.material && mesh.material.emissive) mesh.material.emissive.setHex(hex);
  }
}

function setSelected(guidOrGuids) {
  const values = Array.isArray(guidOrGuids) ? guidOrGuids : [guidOrGuids];
  selectedGuids = new Set(values.filter(Boolean));
  selectedGuid = values.find(Boolean) || null;
  refreshHighlights();
}

function applyActiveNoteStyles(reveal = false) {
  for (const a of annotations) {
    if (a.label) a.label.classList.toggle('active', a.id === activeNoteId);
  }
  if (!notesList) return;
  let activeItem = null;
  for (const item of notesList.querySelectorAll('.lp-note-item')) {
    const isActive = Number(item.dataset.noteId || 0) === activeNoteId;
    item.classList.toggle('active', isActive);
    if (isActive) activeItem = item;
  }
  if (reveal && activeItem) {
    setLeftTab('notes');
    activeItem.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
  }
}

function setActiveNote(id, reveal = true) {
  activeNoteId = id || null;
  const active = annotations.find((a) => a.id === activeNoteId);
  if (active) setSelected(active.guids || active.guid);
  applyActiveNoteStyles(reveal);
}

function clearAnnotations() {
  for (let i = markerGroup.children.length - 1; i >= 0; i--) {
    const c = markerGroup.children[i];
    if (c.geometry) c.geometry.dispose();
    if (c.material) c.material.dispose();
    markerGroup.remove(c);
  }
  annotations = [];
  noteSeq = 0;
  selectedGuid = null;
  selectedGuids = new Set();
  intersectionFirst = null;
  pendingMarker = null;
  activeNoteId = null;
  labelsContainer.innerHTML = '';
  if (notesList) renderNotesList();
}

function clearPendingMarker() {
  if (!pendingMarker) return;
  if (pendingMarker.geometry) pendingMarker.geometry.dispose();
  if (pendingMarker.material) pendingMarker.material.dispose();
  markerGroup.remove(pendingMarker);
  pendingMarker = null;
}

function showPendingMarker(target, color = 0x4aa3ff, emissive = 0x123a66) {
  clearPendingMarker();
  if (!target || !target.point) return;
  const p = target.point;
  pendingMarker = new THREE.Mesh(
    new THREE.SphereGeometry(markerSize * 1.25, 24, 16),
    new THREE.MeshStandardMaterial({
      color,
      emissive,
      roughness: 0.35,
      transparent: true,
      opacity: 0.96,
      depthTest: false,
      depthWrite: false,
    }),
  );
  pendingMarker.position.set(p.x, p.y, p.z);
  pendingMarker.renderOrder = 999;
  pendingMarker.userData.pendingMarker = true;
  markerGroup.add(pendingMarker);
}

// Grab the current 3D view as a JPEG data URL (rendered synchronously so the
// WebGL buffer is still readable even without preserveDrawingBuffer).
function captureScreenshot() {
  try {
    renderer.render(scene, camera);
    return canvas.toDataURL('image/jpeg', 0.82);
  } catch {
    return '';
  }
}

// Normalized (0..1) position of a 3D point in the current view, so the export
// can stamp the note number right on the marker.
function projectPoint(p) {
  const v = new THREE.Vector3(p.x, p.y, p.z).project(camera);
  return { x: (v.x + 1) / 2, y: (1 - v.y) / 2 };
}

function addNote(target, comment, image, screenshot, shotXY) {
  noteSeq += 1;
  const id = noteSeq;
  const p = target.point;
  // marker sphere sitting on the bar
  const sphere = new THREE.Mesh(
    new THREE.SphereGeometry(markerSize * 0.7, 16, 12),
    new THREE.MeshStandardMaterial({ color: 0xff5a4d, emissive: 0x551410, roughness: 0.5 }),
  );
  sphere.position.set(p.x, p.y, p.z);
  sphere.userData.noteId = id;
  markerGroup.add(sphere);
  // floating balloon (#N) anchored right at the marker (screen-space offset)
  const label = document.createElement('div');
  label.className = 'lp-balloon';
  label.style.pointerEvents = 'auto';
  const targetGuids = Array.isArray(target.guids) && target.guids.length
    ? target.guids
    : (target.guid ? [target.guid] : []);
  label.dataset.noteId = String(id);
  label.addEventListener('click', () => {
    setActiveNote(id, true);
    controls.target.set(p.x, p.y, p.z);
  });
  label.addEventListener('mouseenter', () => setSelected(targetGuids));
  label.addEventListener('mouseleave', () => { if (activeNoteId !== id) setSelected(null); });
  labelsContainer.appendChild(label);

  // New notes capture the live view now; restored notes reuse the stored shot.
  const isNew = screenshot === undefined;
  const note = {
    id, guid: target.guid || '', name: target.name || '', layer: target.layer || '',
    guids: targetGuids,
    x: p.x, y: p.y, z: p.z, comment: comment || '', image: image || '', done: false,
    screenshot: isNew ? captureScreenshot() : (screenshot || ''),
    shotXY: isNew ? projectPoint(p) : (shotXY || null),
    sphere, label,
  };
  annotations.push(note);
  renderNotesList();
  setActiveNote(id, true);
  refreshHighlights();
  return note;
}

function restoreProjectAnnotations(items, switchTab = true) {
  clearAnnotations();
  const list = Array.isArray(items) ? items : [];
  for (const item of list) {
    const x = Number(item.x);
    const y = Number(item.y);
    const z = Number(item.z);
    if (!Number.isFinite(x) || !Number.isFinite(y) || !Number.isFinite(z)) continue;
    const note = addNote(
      {
        point: new THREE.Vector3(x, y, z),
        guid: item.guid || '',
        guids: Array.isArray(item.guids) ? item.guids : [],
        name: item.name || '',
        layer: item.layer || '',
      },
      item.comment || '',
      item.image || '',
      item.screenshot || '',
      item.shot_xy || null,
    );
    if (note) note.done = !!item.done;
  }
  renderNotesList();
  refreshHighlights();
  if (switchTab && list.length) setLeftTab('notes');
}

// Red = a faire, vert = pris en compte / fait.
function updateNoteVisual(a) {
  if (a.label) a.label.classList.toggle('done', !!a.done);
  if (a.sphere && a.sphere.material) {
    a.sphere.material.color.setHex(a.done ? 0x46c265 : 0xff5a4d);
    a.sphere.material.emissive.setHex(a.done ? 0x14401f : 0x551410);
  }
}

function removeAnnotation(id) {
  const i = annotations.findIndex((a) => a.id === id);
  if (i < 0) return;
  const a = annotations[i];
  if (a.sphere) {
    if (a.sphere.geometry) a.sphere.geometry.dispose();
    if (a.sphere.material) a.sphere.material.dispose();
    markerGroup.remove(a.sphere);
  }
  if (a.label) a.label.remove();
  annotations.splice(i, 1);
  if (activeNoteId === id) activeNoteId = null;
  renderNotesList();
  refreshHighlights();
}

function elementLabel(a) {
  return [a.layer, a.name].filter(Boolean).join(' · ') || '(element)';
}

function renderNotesList() {
  notesCount.textContent = `(${annotations.length})`;
  noteSaveBtn.disabled = !originalLoaded;
  if (notePptxBtn) notePptxBtn.disabled = !annotations.length;
  notesList.innerHTML = '';
  if (!annotations.length) {
    notesList.innerHTML = '<div class="lp-note-empty">Aucune note pour ce modele.</div>';
    return;
  }
  annotations.forEach((a, idx) => {
    if (a.label) a.label.textContent = `#${idx + 1}`;
    updateNoteVisual(a);
    const item = document.createElement('div');
    item.className = 'lp-note-item';
    item.dataset.noteId = String(a.id);
    item.classList.toggle('done', !!a.done);
    item.classList.toggle('active', a.id === activeNoteId);
    item.addEventListener('click', () => setActiveNote(a.id, false));
    item.addEventListener('mouseenter', () => setSelected(a.guids || a.guid));
    item.addEventListener('mouseleave', () => { if (activeNoteId !== a.id) setSelected(null); });
    const head = document.createElement('div');
    head.innerHTML = `<span class="num">#${idx + 1}</span><span class="el">${elementLabel(a)}</span>`;
    const txt = document.createElement('div');
    txt.className = 'txt';
    txt.contentEditable = 'true';
    txt.textContent = a.comment;
    txt.addEventListener('blur', () => { a.comment = txt.textContent.trim(); });

    // image thumbnail (click to zoom)
    const thumb = document.createElement('img');
    thumb.className = 'note-img';
    thumb.style.display = a.image ? 'block' : 'none';
    if (a.image) thumb.src = noteImageUrl(a.image);
    thumb.addEventListener('click', () => { if (a.image) showImageFull(a.image); });
    // searchable image picker (custom dropdown) to set / change the image
    const pick = document.createElement('input');
    pick.className = 'img-pick';
    pick.setAttribute('autocomplete', 'off');
    pick.placeholder = 'Image : rechercher un nom…';
    pick.value = a.image || '';
    const applyPick = (name) => {
      a.image = name.trim();
      thumb.style.display = a.image ? 'block' : 'none';
      if (a.image) thumb.src = noteImageUrl(a.image);
    };
    pick.addEventListener('change', () => applyPick(pick.value));

    const acts = document.createElement('div');
    acts.className = 'acts';
    const done = document.createElement('button');
    done.className = 'note-done';
    done.textContent = a.done ? '↩ A refaire' : '+ Fait';
    done.addEventListener('click', () => {
      a.done = !a.done;
      updateNoteVisual(a);
      renderNotesList();
      refreshPptxStatus();   // flip the badge in the PowerPoint if a version exists
    });
    const del = document.createElement('button');
    del.textContent = '✕ Suppr';
    del.addEventListener('click', () => removeAnnotation(a.id));
    acts.appendChild(done);
    acts.appendChild(del);
    item.appendChild(head);
    item.appendChild(txt);
    item.appendChild(thumb);
    item.appendChild(pick);
    attachImageDropdown(pick, applyPick);
    item.appendChild(acts);
    notesList.appendChild(item);
  });
  applyActiveNoteStyles(false);
}

function updateLabels() {
  if (!annotations.length) return;
  const r = canvas.getBoundingClientRect();
  const v = new THREE.Vector3();
  for (const a of annotations) {
    if (!a.label) continue;
    v.set(a.x, a.y, a.z).project(camera);
    if (v.z > 1) { a.label.style.display = 'none'; continue; }  // behind camera
    a.label.style.display = 'block';
    a.label.style.left = `${(v.x * 0.5 + 0.5) * r.width}px`;
    a.label.style.top = `${(-v.y * 0.5 + 0.5) * r.height - 22}px`;  // just above the marker
  }
}

function axisFromObject(object) {
  if (!object) return null;
  if (object.userData.axis) return object.userData.axis;
  const pos = object.geometry && object.geometry.attributes && object.geometry.attributes.position;
  if (!pos || pos.count < 2) return null;

  const points = [];
  const center = new THREE.Vector3();
  const box = new THREE.Box3();
  const p = new THREE.Vector3();
  for (let i = 0; i < pos.count; i++) {
    p.fromBufferAttribute(pos, i);
    object.localToWorld(p);
    const q = p.clone();
    points.push(q);
    center.add(q);
    box.expandByPoint(q);
  }
  center.multiplyScalar(1 / points.length);

  let xx = 0, xy = 0, xz = 0, yy = 0, yz = 0, zz = 0;
  for (const q of points) {
    const x = q.x - center.x;
    const y = q.y - center.y;
    const z = q.z - center.z;
    xx += x * x; xy += x * y; xz += x * z;
    yy += y * y; yz += y * z; zz += z * z;
  }

  const size = new THREE.Vector3();
  box.getSize(size);
  let dir = new THREE.Vector3(1, 0, 0);
  if (size.y >= size.x && size.y >= size.z) dir.set(0, 1, 0);
  else if (size.z >= size.x && size.z >= size.y) dir.set(0, 0, 1);

  for (let i = 0; i < 12; i++) {
    const x = xx * dir.x + xy * dir.y + xz * dir.z;
    const y = xy * dir.x + yy * dir.y + yz * dir.z;
    const z = xz * dir.x + yz * dir.y + zz * dir.z;
    dir.set(x, y, z);
    if (dir.lengthSq() < 1e-12) return null;
    dir.normalize();
  }

  let minT = Infinity;
  let maxT = -Infinity;
  for (const q of points) {
    const t = q.clone().sub(center).dot(dir);
    minT = Math.min(minT, t);
    maxT = Math.max(maxT, t);
  }
  const p1 = center.clone().addScaledVector(dir, minT);
  const p2 = center.clone().addScaledVector(dir, maxT);
  const axis = { p1, p2, dir, length: p1.distanceTo(p2) };
  object.userData.axis = axis;
  return axis;
}

function closestSegmentPoints(a0, a1, b0, b1) {
  const d1 = a1.clone().sub(a0);
  const d2 = b1.clone().sub(b0);
  const r = a0.clone().sub(b0);
  const a = d1.dot(d1);
  const e = d2.dot(d2);
  const f = d2.dot(r);
  const eps = 1e-12;
  let s = 0;
  let t = 0;

  if (a <= eps && e <= eps) {
    return { c1: a0.clone(), c2: b0.clone(), distance: a0.distanceTo(b0), s, t };
  }
  if (a <= eps) {
    t = THREE.MathUtils.clamp(f / e, 0, 1);
  } else {
    const c = d1.dot(r);
    if (e <= eps) {
      s = THREE.MathUtils.clamp(-c / a, 0, 1);
    } else {
      const b = d1.dot(d2);
      const denom = a * e - b * b;
      if (denom !== 0) s = THREE.MathUtils.clamp((b * f - c * e) / denom, 0, 1);
      t = (b * s + f) / e;
      if (t < 0) {
        t = 0;
        s = THREE.MathUtils.clamp(-c / a, 0, 1);
      } else if (t > 1) {
        t = 1;
        s = THREE.MathUtils.clamp((b - c) / a, 0, 1);
      }
    }
  }

  const c1 = a0.clone().addScaledVector(d1, s);
  const c2 = b0.clone().addScaledVector(d2, t);
  return { c1, c2, distance: c1.distanceTo(c2), s, t };
}

function intersectionTarget(first, second) {
  if (!first || !second || first.object === second.object) return null;
  const a = axisFromObject(first.object);
  const b = axisFromObject(second.object);
  if (!a || !b || !a.length || !b.length) return null;
  const near = closestSegmentPoints(a.p1, a.p2, b.p1, b.p2);
  const tolerance = Math.max(modelDiag * 0.005, Math.min(a.length, b.length) * 0.03);
  if (near.distance > tolerance) return null;
  const point = near.c1.clone().add(near.c2).multiplyScalar(0.5);
  const sameLayer = (first.layer || '') === (second.layer || '');
  return {
    point,
    guid: first.guid || second.guid || '',
    guids: [first.guid, second.guid].filter(Boolean),
    name: [first.name, second.name].filter(Boolean).join(' / '),
    layer: sameLayer ? (first.layer || second.layer || '') : [first.layer, second.layer].filter(Boolean).join(' + '),
  };
}

function pickElement(ev) {
  setPointer(ev);
  raycaster.setFromCamera(pointer, camera);
  const hits = raycaster.intersectObjects(modelGroup.children, true);
  if (!hits.length) return null;
  const ud = hits[0].object.userData || {};
  return { point: hits[0].point.clone(), guid: ud.guid, name: ud.name, layer: ud.layer, object: hits[0].object };
}

function setPlacing(on) {
  placing = on;
  if (!placing) {
    pending = null;
    intersectionFirst = null;
    multiNoteTemplate = null;
    clearPendingMarker();
    noteForm.classList.add('hidden');
  }
  noteToggle.classList.toggle('active', placing);
  noteToggle.textContent = placing
    ? (multiNoteTemplate ? 'Meme remarque active...' : 'Cliquez une barre...')
    : 'Ajouter une note';
}

noteToggle.addEventListener('click', () => setPlacing(!placing));

function openNoteForm(target) {
  pending = target;
  setSelected(target.guids || target.guid);
  showPendingMarker(target);
  setStatus('Point choisi. Ajoute la remarque.', 'ok');
  noteText.value = multiNoteTemplate?.comment || '';
  if (noteImg) noteImg.value = multiNoteTemplate?.image || '';
  if (noteRepeat) noteRepeat.checked = !!multiNoteTemplate;
  noteForm.classList.remove('hidden');
  noteText.focus();
}

function handleIntersectionPick(target) {
  if (!intersectionFirst) {
    intersectionFirst = target;
    setSelected(target.guid);
    showPendingMarker(target, 0xffc857, 0x5a3a00);
    setStatus('Premier element choisi. Ctrl + clic sur le deuxieme element.');
    return;
  }
  const hit = intersectionTarget(intersectionFirst, target);
  if (!hit) {
    intersectionFirst = null;
    setSelected(null);
    clearPendingMarker();
    setStatus('Pas d intersection trouvee entre les deux elements.', 'error');
    return;
  }
  intersectionFirst = null;
  setStatus('Intersection trouvee. Ajoute la remarque.', 'ok');
  openNoteForm(hit);
}

canvas.addEventListener('pointerdown', (ev) => { downPos = { x: ev.clientX, y: ev.clientY }; });
canvas.addEventListener('pointerup', (ev) => {
  const start = downPos;
  downPos = null;
  if (ev.button !== 0 || !start) return;
  if (Math.hypot(ev.clientX - start.x, ev.clientY - start.y) > 5) return; // drag = orbit
  if (!noteForm.classList.contains('hidden')) return;
  const target = pickElement(ev);
  if (placing) {
    if (!target) return;
    intersectionFirst = null;
    if (multiNoteTemplate) {
      addNote(target, multiNoteTemplate.comment, multiNoteTemplate.image);
      setStatus('Remarque ajoutee. Clique un autre profile ou desactive le mode note.', 'ok');
      return;
    }
    openNoteForm(target);
  } else {
    // simple selection of a bar (no note)
    setSelected(target ? target.guid : null);
    if (target) {
      const r = canvas.getBoundingClientRect();
      tooltip.textContent = [target.layer, target.name].filter(Boolean).join(' · ') || '(element)';
      tooltip.style.left = `${ev.clientX - r.left + 12}px`;
      tooltip.style.top = `${ev.clientY - r.top + 12}px`;
      tooltip.classList.remove('hidden');
    }
  }
});

noteOk.addEventListener('click', () => {
  const comment = noteText.value.trim();
  const image = noteImg ? noteImg.value.trim() : '';
  const repeat = !!(noteRepeat && noteRepeat.checked);
  const target = pending;
  pending = null;
  intersectionFirst = null;
  clearPendingMarker();            // drop the blue placement marker before capture
  noteForm.classList.add('hidden');
  multiNoteTemplate = repeat ? { comment, image } : null;
  if (target) addNote(target, comment, image);   // captures a clean screenshot
  setPlacing(true);
  if (multiNoteTemplate) {
    setStatus('Meme remarque active. Clique les autres profiles a annoter.', 'ok');
  }
});
noteCancel.addEventListener('click', () => {
  pending = null;
  intersectionFirst = null;
  multiNoteTemplate = null;
  clearPendingMarker();
  noteForm.classList.add('hidden');
  setPlacing(true);
});

canvas.addEventListener('pointermove', (ev) => {
  if (placing) { tooltip.classList.add('hidden'); return; }
  setPointer(ev);
  raycaster.setFromCamera(pointer, camera);
  const hits = raycaster.intersectObjects(markerGroup.children, true);
  if (hits.length && hits[0].object.userData.noteId != null) {
    const a = annotations.find((x) => x.id === hits[0].object.userData.noteId);
    if (a) {
      const r = canvas.getBoundingClientRect();
      tooltip.textContent = `${elementLabel(a)} — ${a.comment || '(vide)'}`;
      tooltip.style.left = `${ev.clientX - r.left + 12}px`;
      tooltip.style.top = `${ev.clientY - r.top + 12}px`;
      tooltip.classList.remove('hidden');
      return;
    }
  }
  tooltip.classList.add('hidden');
});

function readTableRows() {
  const rows = [];
  for (const tr of tableBody.querySelectorAll('tr')) {
    const c = tr.querySelectorAll('td');
    if (c.length < 6) continue; // skip the "empty" placeholder row
    rows.push({
      layer: c[0].textContent.trim(),
      profile: c[1].textContent.trim(),
      spacing: c[2].textContent.trim(),
      osb: c[3].textContent.trim(),
      osb_ep: c[4].textContent.trim(),
      osb_panneau: c[5].textContent.trim(),
    });
  }
  return rows;
}

// Save the profile table as the FIRST slide of the PowerPoint -- only on this
// explicit click, so the table never changes by itself.
const saveTableBtn = document.getElementById('lp-save-table-btn');
async function saveTableToPptx() {
  const rows = readTableRows();
  if (!rows.length) { setStatus('Aucun tableau à sauvegarder.', 'error'); return; }
  if (saveTableBtn) saveTableBtn.disabled = true;
  setStatus('Sauvegarde du tableau...');
  try {
    const resp = await fetch('/api/calques-profils/save-table', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ source: activeSource, rows }),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || !data.ok) throw new Error(data.error || 'Echec sauvegarde tableau');
    if (data.skipped === 'no project') {
      setStatus('Charge un modèle d abord (le projet s auto-enregistre) pour activer le PowerPoint.', 'error');
    } else {
      setStatus(`Tableau enregistré en 1ʳᵉ slide (${data.rows} lignes).`, 'ok');
    }
  } catch (err) {
    setStatus(err.message || 'Echec sauvegarde tableau', 'error');
  } finally {
    if (saveTableBtn) saveTableBtn.disabled = false;
  }
}
if (saveTableBtn) saveTableBtn.addEventListener('click', saveTableToPptx);

async function saveAnnotatedIfc() {
  if (!originalLoaded) return;
  const list = annotations.map((a) => ({
    x: a.x, y: a.y, z: a.z, comment: a.comment, size: markerSize,
    guid: a.guid, guids: a.guids || [], layer: a.layer,
  }));
  const rows = readTableRows();
  noteSaveBtn.disabled = true;
  setStatus('Sauvegarde IFC + infos...');
  try {
    if (window.pywebview?.api?.save_intra_annotated_ifc) {
      const res = await window.pywebview.api.save_intra_annotated_ifc(list, rows, activeSource);
      if (!res?.ok) {
        if (res?.cancelled) { setStatus('Sauvegarde annulee.'); return; }
        throw new Error(res?.error || 'Echec sauvegarde');
      }
      setStatus(`IFC enregistre : ${res.path}`, 'ok');
    } else {
      const resp = await fetch('/api/calques-profils/save-annotated', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ annotations: list, rows, source: activeSource }),
      });
      if (!resp.ok) {
        const e = await resp.json().catch(() => ({}));
        throw new Error(e.error || 'Echec sauvegarde');
      }
      const blob = await resp.blob();
      const url = URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = url;
      link.download = 'modele_notes.ifc';
      link.click();
      URL.revokeObjectURL(url);
      setStatus('IFC + notes telecharge.', 'ok');
    }
  } catch (err) {
    setStatus(err.message || 'Echec sauvegarde', 'error');
  } finally {
    noteSaveBtn.disabled = !originalLoaded;
  }
}
noteSaveBtn.addEventListener('click', saveAnnotatedIfc);

// Each note -> the payload sent to the PowerPoint export (screenshot taken when
// the note was added, its position, comment, and any attached image).
function buildNotesPptxPayload() {
  return annotations.map((a, idx) => ({
    number: idx + 1,
    comment: a.comment || '',
    layer: a.layer || '',
    name: a.name || '',
    done: !!a.done,
    screenshot: a.screenshot || '',
    shot_xy: a.shotXY || null,
    image: a.image || '',   // optional reusable image attached to the comment
  }));
}

// Fingerprint of the last version written per tab, so we never write the exact
// same notes twice (e.g. manual export right after an auto-version).
const lastPptxFingerprint = { scia: '', vertex: '' };

function notesFingerprint(projectName, payload) {
  return JSON.stringify({
    p: projectName || '',
    n: payload.map((x) => `${x.number}|${x.layer}|${x.name}|${x.comment}|${x.image}|${x.done ? 1 : 0}`),
  });
}

// The version number of the model currently loaded in each tab (null until its
// first push). Loading a new IFC resets it -> the next push appends a NEW
// version; edits/status of the loaded model update THAT version in place.
const sessionVersion = { scia: null, vertex: null };

async function pushPptxVersion(projectName, opts = {}) {
  const name = projectName || currentProject?.project_name || 'notes';
  const payload = buildNotesPptxPayload();
  const sv = sessionVersion[activeSource];
  const fp = `${sv}|${notesFingerprint(name, payload)}`;
  if (lastPptxFingerprint[activeSource] === fp) {
    return { ok: true, skipped: true };
  }
  const body = { source: activeSource, project_name: name, notes: payload };
  if (opts.updateOnly) {
    body.update_only = true;
    body.target_version = sv;       // null -> backend skips (no version yet)
  } else if (sv != null) {
    body.mode = 'update';
    body.target_version = sv;       // refresh the loaded model's version
  } else {
    body.mode = 'append';           // first push for this loaded model
  }
  const resp = await fetch('/api/calques-profils/export-pptx', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok || !data.ok) throw new Error(data.error || 'Echec export PowerPoint');
  if (!data.skipped) {
    lastPptxFingerprint[activeSource] = fp;
    if (data.version != null) sessionVersion[activeSource] = data.version;
  }
  return data;
}

// Clicking "Fait" / "A refaire" refreshes the badges of the current model's
// existing version in place (no new version, silent).
function refreshPptxStatus() {
  pushPptxVersion(undefined, { updateOnly: true }).catch(() => {});
}

// If the .pptx was deleted, rebuild it from the durable version store so no
// previous version is ever lost (fired on load and tab switch).
function ensurePptxDeck() {
  fetch(`/api/calques-profils/pptx-ensure?source=${encodeURIComponent(activeSource)}`).catch(() => {});
}

async function exportNotesPptx() {
  if (!annotations.length) {
    setStatus('Aucune note a exporter.', 'error');
    return;
  }
  if (notePptxBtn) notePptxBtn.disabled = true;
  setStatus('Generation du PowerPoint...');
  try {
    const data = await pushPptxVersion();
    if (data.skipped === 'no project') {
      setStatus('Enregistre d abord le projet (Save) pour activer le PowerPoint et l historique.', 'error');
    } else if (data.skipped) {
      setStatus('PowerPoint deja a jour (aucun changement depuis le dernier export).', 'ok');
    } else {
      setStatus(`Version ${data.version || ''} ajoutee au PowerPoint : ${data.path}`, 'ok');
    }
  } catch (err) {
    setStatus(err.message || 'Echec export PowerPoint', 'error');
  } finally {
    if (notePptxBtn) notePptxBtn.disabled = !annotations.length;
  }
}
if (notePptxBtn) notePptxBtn.addEventListener('click', exportNotesPptx);

// If the app was opened by double-clicking a .kaboom project, load it now.
async function loadStartupProject() {
  try {
    const resp = await fetch('/api/calques-profils/startup-project');
    const data = await resp.json().catch(() => ({}));
    if (!data || !data.ok || !data.project) return;
    if (data.source && data.source !== activeSource) setSourceTab(data.source);
    setStatus('Ouverture du projet...');
    await loadProjectObject(data.project);
    setStatus(`Projet ouvert : ${data.project_name || ''}`, 'ok');
    loadHistoryList();
    ensurePptxDeck();
  } catch {
    /* ignore */
  }
}
loadStartupProject();

// Start the render loop now that all state is initialized.
loop();
