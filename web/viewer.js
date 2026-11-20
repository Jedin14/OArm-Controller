// Live URDF viewer (three.js). Builds a robot from web/models/<name>.json,
// eases joints toward the latest values and renders only when something moved.

import * as THREE from 'three';
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';

const loader = new GLTFLoader();
const gltfCache = new Map();
const loadGltf = (url) => {
  if (!gltfCache.has(url)) gltfCache.set(url, loader.loadAsync(url).then((g) => g.scene));
  return gltfCache.get(url);
};
const reduceMotion = matchMedia('(prefers-reduced-motion: reduce)');

function cssColor(name, fallback) {
  const v = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  try { return new THREE.Color(v || fallback); } catch { return new THREE.Color(fallback); }
}

function rpyQuat([r, p, y]) {
  return new THREE.Quaternion().setFromEuler(new THREE.Euler(r, p, y, 'ZYX'));
}

function primitive(v, ghostMat) {
  let geom = null;
  if (v.box) geom = new THREE.BoxGeometry(...v.box);
  else if (v.cylinder) { geom = new THREE.CylinderGeometry(v.cylinder[0], v.cylinder[0], v.cylinder[1], 40); geom.rotateX(Math.PI / 2); }
  else if (v.sphere) geom = new THREE.SphereGeometry(v.sphere, 24, 16);
  if (!geom) return null;
  const c = v.color || [0.55, 0.55, 0.57, 1];
  const mat = ghostMat || new THREE.MeshStandardMaterial({
    color: new THREE.Color(c[0], c[1], c[2]), transparent: c[3] < 1, opacity: c[3], depthWrite: c[3] >= 1,
    roughness: 0.45, metalness: 0.35,
  });
  return new THREE.Mesh(geom, mat);
}

/** Build one robot instance. `ghost` renders a translucent copy (commanded pose). */
async function buildRobot(model, base, { ghost = false, tint = null } = {}) {
  const links = {};
  for (const name of Object.keys(model.links)) {
    const g = new THREE.Group();
    g.name = name;
    links[name] = g;
  }
  const ghostMat = ghost ? new THREE.MeshStandardMaterial({
    color: tint || 0x0a84ff, emissive: tint || 0x0a84ff, emissiveIntensity: 0.35,
    transparent: true, opacity: 0.3, depthWrite: false, roughness: 0.6, metalness: 0,
  }) : null;

  const pending = [];
  for (const [name, visuals] of Object.entries(model.links)) {
    for (const v of visuals) {
      const holder = new THREE.Group();
      holder.position.set(...v.xyz);
      holder.quaternion.copy(rpyQuat(v.rpy));
      if (v.scale) holder.scale.set(...v.scale);
      links[name].add(holder);
      (links[name].userData.visuals ||= []).push(holder);
      const colorOverride = v.color ? new THREE.Color(v.color[0], v.color[1], v.color[2]) : null;
      const alpha = v.color ? v.color[3] : 1;
      if (v.mesh) {
        pending.push(loadGltf(base + v.mesh).then((scene) => {
          const obj = scene.clone(true);
          obj.traverse((o) => {
            if (!o.isMesh) return;
            if (ghostMat) { o.material = ghostMat; return; }
            if (colorOverride || alpha < 1) {
              o.material = o.material.clone();
              if (colorOverride) o.material.color.copy(colorOverride);
              if (alpha < 1) { o.material.transparent = true; o.material.opacity = alpha; o.material.depthWrite = false; }
            }
          });
          holder.add(obj);
        }));
      } else {
        const mesh = primitive(v, ghostMat);
        if (mesh) holder.add(mesh);
      }
    }
  }

  const joints = {};
  for (const j of model.joints) {
    const frame = new THREE.Group();
    frame.position.set(...j.xyz);
    frame.quaternion.copy(rpyQuat(j.rpy));
    const motion = new THREE.Group();
    frame.add(motion);
    motion.add(links[j.child]);
    links[j.parent]?.add(frame);
    joints[j.name] = {
      ...j, frame, motion, axis: new THREE.Vector3(...j.axis).normalize(),
      value: 0, target: 0, apply(q) {
        if (this.type === 'revolute' || this.type === 'continuous') this.motion.quaternion.setFromAxisAngle(this.axis, q);
        else if (this.type === 'prismatic') this.motion.position.copy(this.axis).multiplyScalar(q);
      },
    };
  }
  await Promise.all(pending);
  return { root: links[model.root], joints, links, ghostMat, variant: null };
}

function applyVariant(robot, def) {
  // Undo the previous variant.
  const prev = robot.variant;
  if (prev) {
    prev.added.forEach((g) => g.parent?.remove(g));
    prev.hidden.forEach((g) => { g.visible = true; });
    prev.moved.forEach(([j, xyz]) => j.frame.position.set(...xyz));
  }
  robot.variant = null;
  if (!def) return;
  const state = { added: [], hidden: [], moved: [] };
  for (const name of def.hide || []) {
    for (const g of robot.links[name]?.userData.visuals || []) { g.visible = false; state.hidden.push(g); }
  }
  for (const [name, visuals] of Object.entries(def.add || {})) {
    const link = robot.links[name];
    if (!link) continue;
    for (const v of visuals) {
      const holder = new THREE.Group();
      holder.position.set(...(v.xyz || [0, 0, 0]));
      holder.quaternion.copy(rpyQuat(v.rpy || [0, 0, 0]));
      const mesh = primitive(v, robot.ghostMat);
      if (mesh) holder.add(mesh);
      link.add(holder);
      state.added.push(holder);
    }
  }
  for (const [name, o] of Object.entries(def.joints || {})) {
    const j = robot.joints[name];
    if (!j || !o.xyz) continue;
    state.moved.push([j, j.frame.position.toArray()]);
    j.frame.position.set(...o.xyz);
  }
  robot.variant = state;
}

export class RobotViewer {
  /**
   * @param {HTMLElement} host   element the canvas fills
   * @param {string} modelUrl    e.g. 'models/openarm.json'
   * @param {object} opts        { view: [az, el, distScale], ghost: bool, ghostTint }
   */
  constructor(host, modelUrl, opts = {}) {
    this.host = host;
    this.opts = opts;
    this.dirty = true;
    this.visible = true;
    this.ready = false;
    this.ghost = null;
    this.ghostVisible = false;
    this.labels = [];
    this._v = new THREE.Vector3();

    this.renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true, powerPreference: 'high-performance' });
    this.renderer.setPixelRatio(Math.min(devicePixelRatio, 2));
    this.renderer.outputColorSpace = THREE.SRGBColorSpace;
    this.renderer.toneMapping = THREE.ACESFilmicToneMapping;
    this.renderer.toneMappingExposure = 1.05;
    host.prepend(this.renderer.domElement);
    this.renderer.domElement.className = 'viewer-canvas';

    this.scene = new THREE.Scene();
    this.camera = new THREE.PerspectiveCamera(32, 1, 0.01, 50);
    this.camera.up.set(0, 0, 1);   // ROS convention: Z up

    this.scene.add(new THREE.HemisphereLight(0xffffff, 0x8a8f99, 1.6));
    const key = new THREE.DirectionalLight(0xffffff, 2.2);
    key.position.set(1.5, -1.2, 2.5);
    this.scene.add(key);
    const rim = new THREE.DirectionalLight(0xffffff, 0.8);
    rim.position.set(-2, 1.5, 1);
    this.scene.add(rim);

    this.grid = new THREE.GridHelper(2, 20);
    this.grid.rotation.x = Math.PI / 2;  // lie in the XY plane
    this.grid.material.transparent = true;
    this.scene.add(this.grid);
    this.applyTheme();

    this.controls = new OrbitControls(this.camera, this.renderer.domElement);
    this.controls.enableDamping = !reduceMotion.matches;
    this.controls.dampingFactor = 0.12;
    this.controls.screenSpacePanning = true;
    this.controls.addEventListener('change', () => { this.dirty = true; });

    this.ro = new ResizeObserver(() => this.resize());
    this.ro.observe(host);
    this.io = new IntersectionObserver(([e]) => { this.visible = e.isIntersecting; if (this.visible) this.dirty = true; });
    this.io.observe(host);
    this.themeObs = new MutationObserver(() => this.applyTheme());
    this.themeObs.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });
    matchMedia('(prefers-color-scheme: dark)').addEventListener('change', () => this.applyTheme());

    this.last = performance.now();
    this.loop = this.loop.bind(this);
    this.raf = requestAnimationFrame(this.loop);

    this.loaded = this.load(modelUrl);
  }

  async load(url) {
    const model = await (await fetch(url)).json();
    const base = url.slice(0, url.lastIndexOf('/') + 1);
    const robot = await buildRobot(model, base);
    this.robot = robot;
    this.scene.add(robot.root);
    if (this.opts.ghost) {
      this.ghost = await buildRobot(model, base, { ghost: true, tint: this.opts.ghostTint });
      this.ghost.root.visible = false;
      this.scene.add(this.ghost.root);
    }
    if (this.variantDef) applyVariant(robot, this.variantDef);
    if (this.ghost && this.variantDef) applyVariant(this.ghost, this.variantDef);
    this.applyAll(robot, true);
    this.frame();
    this.ready = true;
    this.dirty = true;
    return this;
  }

  /** Frame the model: view = [azimuth°, elevation°, distance scale]. */
  frame() {
    const box = new THREE.Box3().setFromObject(this.robot.root);
    let center = box.getCenter(new THREE.Vector3());
    let size = box.getSize(new THREE.Vector3()).length();
    let floor = box.min.z;
    if (this.opts.radius) {
      // Frame the reach sphere instead of the rest pose, so a moving model stays in view.
      center = this.opts.center ? new THREE.Vector3(...this.opts.center)
        : this.robot.root.getWorldPosition(new THREE.Vector3());
      size = 2 * this.opts.radius;
      floor = this.opts.center ? box.min.z : center.z - this.opts.radius;
    }
    const [az, el, k] = this.opts.view || [-35, 18, 1.15];
    const dist = (size * k) / (2 * Math.tan((this.camera.fov * Math.PI) / 360));
    const a = (az * Math.PI) / 180, e = (el * Math.PI) / 180;
    this.home = {
      target: center.clone(),
      pos: center.clone().add(new THREE.Vector3(Math.cos(e) * Math.cos(a), Math.cos(e) * Math.sin(a), Math.sin(e)).multiplyScalar(dist)),
    };
    this.grid.position.set(center.x, center.y, floor);
    const gs = Math.max(1, Math.ceil(size * 1.6));
    this.grid.scale.setScalar(gs / 2);
    this.resetView(false);
  }

  resetView(animate = true) {
    if (!this.home) return;
    if (!animate || reduceMotion.matches) {
      this.camera.position.copy(this.home.pos);
      this.controls.target.copy(this.home.target);
      this.controls.update();
      this.dirty = true;
      return;
    }
    const p0 = this.camera.position.clone(), t0 = this.controls.target.clone();
    const start = performance.now(), dur = 420;
    const step = (now) => {
      const t = Math.min(1, (now - start) / dur);
      const e = t * t * (3 - 2 * t);
      this.camera.position.lerpVectors(p0, this.home.pos, e);
      this.controls.target.lerpVectors(t0, this.home.target, e);
      this.controls.update();
      this.dirty = true;
      if (t < 1) requestAnimationFrame(step);
    };
    requestAnimationFrame(step);
  }

  applyTheme() {
    const line = cssColor('--text-3', '#8e8e93');
    this.grid.material.color = line;
    this.grid.material.vertexColors = false;
    this.grid.material.opacity = document.documentElement.dataset.theme === 'dark'
      || (!document.documentElement.dataset.theme && matchMedia('(prefers-color-scheme: dark)').matches) ? 0.28 : 0.35;
    this.grid.material.needsUpdate = true;
    this.dirty = true;
  }

  /**
   * Swap a tool in or out, e.g. the vacuum rod on the left arm.
   * def = { hide: [link], add: { link: [visual] }, joints: { name: { xyz } } } or null for stock.
   */
  setVariant(def) {
    this.variantDef = def || null;
    for (const r of [this.robot, this.ghost]) if (r) applyVariant(r, this.variantDef);
    this.dirty = true;
  }

  /** Pin a small DOM tag (e.g. "L") to a link; it follows the link on screen. */
  addLabel(linkName, text) {
    const el = document.createElement('span');
    el.className = 'viewer-tag';
    el.textContent = text;
    this.host.append(el);
    this.labels.push({ linkName, el, obj: null });
    this.dirty = true;
  }

  updateLabels() {
    if (!this.robot || !this.labels.length) return;
    const w = this.host.clientWidth, h = this.host.clientHeight;
    for (const l of this.labels) {
      l.obj ||= this.robot.root.getObjectByName(l.linkName);
      if (!l.obj) continue;
      const p = l.obj.getWorldPosition(this._v).project(this.camera);
      const off = p.z > 1 || Math.abs(p.x) > 1.1 || Math.abs(p.y) > 1.1;
      l.el.style.opacity = off ? '0' : '';
      l.el.style.transform = `translate(${((p.x + 1) / 2) * w}px, ${((1 - p.y) / 2) * h}px) translate(-50%, -150%)`;
    }
  }

  /** values: { jointName: position } — missing joints keep their target. */
  setJoints(values) {
    if (!this.robot) return;
    for (const [n, q] of Object.entries(values)) {
      const j = this.robot.joints[n];
      if (j && Number.isFinite(q)) j.target = q;
    }
  }

  setGhost(values) {
    if (!this.ghost) return;
    const show = !!values && this.ghostVisible;
    if (this.ghost.root.visible !== show) { this.ghost.root.visible = show; this.dirty = true; }
    if (!values) return;
    for (const [n, q] of Object.entries(values)) {
      const j = this.ghost.joints[n];
      if (j && Number.isFinite(q)) j.target = q;
    }
  }

  showGhost(on) {
    this.ghostVisible = !!on;
    if (this.ghost && !on) { this.ghost.root.visible = false; this.dirty = true; }
  }

  applyAll(robot, snap) {
    let moving = false;
    const k = snap || reduceMotion.matches ? 1 : 1 - Math.exp(-this.dt * 22);   // ~45 ms time constant
    for (const j of Object.values(robot.joints)) {
      if (j.mimic) continue;
      const d = j.target - j.value;
      if (Math.abs(d) > 1e-5) { j.value += d * k; moving = true; } else j.value = j.target;
      j.apply(j.value);
    }
    for (const j of Object.values(robot.joints)) {
      if (!j.mimic) continue;
      const m = robot.joints[j.mimic.joint];
      j.value = (m ? m.value : 0) * j.mimic.multiplier + j.mimic.offset;
      j.apply(j.value);
    }
    return moving;
  }

  resize() {
    const w = this.host.clientWidth, h = this.host.clientHeight;
    if (!w || !h) return;
    this.renderer.setSize(w, h, false);
    this.camera.aspect = w / h;
    this.camera.updateProjectionMatrix();
    this.dirty = true;
  }

  loop(now) {
    this.raf = requestAnimationFrame(this.loop);
    this.dt = Math.min(0.1, (now - this.last) / 1000);
    this.last = now;
    if (!this.visible || document.hidden) return;
    if (this.controls.enableDamping) this.controls.update();
    if (this.robot && this.applyAll(this.robot)) this.dirty = true;
    if (this.ghost && this.ghost.root.visible && this.applyAll(this.ghost)) this.dirty = true;
    if (!this.dirty) return;
    this.dirty = false;
    this.renderer.render(this.scene, this.camera);
    this.updateLabels();
  }
}
