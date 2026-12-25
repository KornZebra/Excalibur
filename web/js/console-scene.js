/* ============================================================================
 * console-scene.js — 主控制台动态背景（three.js，主题感知）
 * ----------------------------------------------------------------------------
 * 与登录页一脉相承的视觉语言：铺满全屏的「静态线条城市」+ 唯一动态层
 * 「纯点粒子群」在各网络基站间蔓延汇聚，缓慢呼吸循环，作为控制台氛围背景。
 *   · 城市背景：LineSegments，构造时固定顶点，仅整体淡入淡出，不做逐帧位移；
 *   · 粒子群：单一 THREE.Points，约 300 颗克制粒子，循环「蔓延 → 汇聚 → 散开」；
 *   · 主题感知：跟随 <html data-theme> 在 light / dark 两套配色间切换；
 *   · 低对比度、无泛光、无地平线光带，透明度由 CSS 控制，不干扰卡片可读性。
 * 降级：WebGL 不可用静默返回 null；prefers-reduced-motion 渲染静止帧；
 *       document.hidden 暂停；窗口缩放自适应。
 * 导出：mountConsoleScene(canvas) → 控制器；WebGL 创建失败返回 null。
 * ========================================================================== */

import * as THREE from 'three';

const TAU = Math.PI * 2;
const LOOP = 22;

/* ------------------------------ 两套主题配色 ------------------------------ */
/* 与 css/style.css 的两套主题呼应；仅控制线条与粒子，底色由 body 提供。 */
const THEMES = {
  dark: {
    additive: 1,
    line: {
      wire: [0.44, 0.54, 0.78],
      dim: [0.22, 0.28, 0.42],
      ember: [0.96, 0.30, 0.24],
      beacon: [0.98, 0.36, 0.28],
    },
    particle: { crest: [0.82, 0.90, 1.0], ember: [0.98, 0.34, 0.26] },
    hot: [1.0, 0.96, 0.90],
  },
  light: {
    additive: 0,
    line: {
      wire: [0.30, 0.38, 0.52],
      dim: [0.62, 0.68, 0.78],
      ember: [0.80, 0.18, 0.18],
      beacon: [0.82, 0.20, 0.18],
    },
    particle: { crest: [0.22, 0.30, 0.46], ember: [0.80, 0.18, 0.18] },
    hot: [0.80, 0.18, 0.18],
  },
};

/* ------------------------------- 数学工具 ------------------------------- */
function clamp(v, a, b) { return v < a ? a : v > b ? b : v; }
function lerp(a, b, t) { return a + (b - a) * t; }
function smoothstep(a, b, x) {
  const t = clamp((x - a) / (b - a || 1e-6), 0, 1);
  return t * t * (3 - 2 * t);
}
function mulberry32(seed) {
  let a = seed >>> 0;
  return function next() {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

/* ------------------------------- 着色器 -------------------------------- */
const LINE_VERT = /* glsl */ `
  attribute vec3 aColor;
  attribute float aAlpha;
  uniform float uOpacity;
  varying vec3 vColor;
  varying float vAlpha;
  void main() {
    vec4 mv = modelViewMatrix * vec4(position, 1.0);
    gl_Position = projectionMatrix * mv;
    vColor = aColor;
    vAlpha = aAlpha * uOpacity;
  }
`;
const LINE_FRAG = /* glsl */ `
  uniform float uAdditive;
  varying vec3 vColor;
  varying float vAlpha;
  void main() {
    if (vAlpha <= 0.002) discard;
    vec3 col = mix(vColor, vColor * 1.10, uAdditive);
    gl_FragColor = vec4(col, uAdditive > 0.5 ? vAlpha : vAlpha * 0.88);
  }
`;
const POINT_VERT = /* glsl */ `
  attribute vec3 aColor;
  attribute float aSize;
  attribute float aAlpha;
  uniform float uPixelRatio;
  uniform float uFovScale;
  varying vec3 vColor;
  varying float vAlpha;
  void main() {
    vec4 mv = modelViewMatrix * vec4(position, 1.0);
    gl_Position = projectionMatrix * mv;
    float dist = max(0.1, -mv.z);
    gl_PointSize = clamp(aSize * uPixelRatio * uFovScale / dist, 1.0, 30.0);
    vColor = aColor;
    vAlpha = aAlpha;
  }
`;
const POINT_FRAG = /* glsl */ `
  uniform float uAdditive;
  varying vec3 vColor;
  varying float vAlpha;
  void main() {
    vec2 p = gl_PointCoord - 0.5;
    float d = length(p) * 2.0;
    if (d > 1.0) discard;
    float core = pow(max(0.0, 1.0 - smoothstep(0.0, 0.72, d)), 1.05);
    float edge = pow(max(0.0, 1.0 - d), 2.8) * 0.22;
    float a = clamp((core + edge) * vAlpha, 0.0, 1.0);
    gl_FragColor = vec4(vColor, uAdditive > 0.5 ? a : a * 0.92);
  }
`;

/* ============================== 主入口 ================================= */
export function mountConsoleScene(canvas) {
  let renderer;
  try {
    renderer = new THREE.WebGLRenderer({
      canvas, antialias: false, alpha: true, stencil: false, depth: false,
      powerPreference: 'low-power',
    });
  } catch (err) {
    return null;
  }
  renderer.setClearColor(0x000000, 0);
  renderer.toneMapping = THREE.NoToneMapping;
  renderer.outputColorSpace = THREE.SRGBColorSpace;
  renderer.autoClear = true;

  const stage = canvas.parentElement || canvas;
  const scene = new THREE.Scene();
  const camera = new THREE.PerspectiveCamera(44, 1, 0.1, 520);
  const rng = mulberry32(0x2f19c03);
  const reducedMotion = Boolean(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);

  let theme = 'dark';
  let pal = THEMES.dark;

  /* ==================== 静态背景：铺满全屏的线条城市 ==================== */
  const citySegs = [];
  const pushC = (ax, ay, az, bx, by, bz, kind, alpha) => citySegs.push({ ax, ay, az, bx, by, bz, kind, alpha });
  const BX = 10.6;
  const BZ = 11.4;
  const buildings = [];
  for (let gx = -96; gx <= 96; gx += BX) {
    for (let gz = -156; gz <= -14; gz += BZ) {
      if (rng() < 0.34) continue;
      const x0 = gx + (rng() - 0.5) * 1.0;
      const z0 = gz + (rng() - 0.5) * 1.0;
      const w = BX * (0.42 + rng() * 0.30);
      const d = BZ * (0.42 + rng() * 0.30);
      const h = 2.4 + Math.pow(rng(), 1.5) * 24.0;
      const y0 = -(0.8 + rng() * 4.0);
      const red = rng() < 0.045;
      const a = red ? 0.30 : 0.08 + 0.11 * rng();
      const kind = red ? 2 : 2;
      buildings.push({ x0, z0, x1: x0 + w, z1: z0 + d, h, y0, red, seed: rng() });
      const x1 = x0 + w;
      const z1 = z0 + d;
      pushC(x0, h, z0, x1, h, z0, kind, a);
      pushC(x1, h, z0, x1, h, z1, kind, a);
      pushC(x1, h, z1, x0, h, z1, kind, a);
      pushC(x0, h, z1, x0, h, z0, kind, a);
      // 仅保留面向镜头的 2 条竖边，降低线密度
      pushC(x1, y0, z1, x1, h, z1, kind, a * 1.05);
      pushC(x0, y0, z1, x0, h, z1, kind, a * 1.05);
    }
  }
  // 路网（低处，稀疏克制）
  for (let gx = -96; gx <= 96; gx += 24.0) pushC(gx, -18, -156, gx, -18, -14, 3, 0.035);
  for (let gz = -156; gz <= -14; gz += 26.0) pushC(-96, -18, gz, 96, -18, gz, 3, 0.035);

  // 网络基站：视野内高度适中、最远点采样保证分散
  const candidates = buildings
    .filter((b) => b.h > 10.0 && b.z0 > -100 && b.z0 < -24 && Math.abs((b.x0 + b.x1) * 0.5) < 60)
    .sort((a, b) => Math.abs(b.h - 15) - Math.abs(a.h - 15))
    .slice(0, 80)
    .map((b) => ({
      x: (b.x0 + b.x1) * 0.5, y: b.h + 3.0, z: (b.z0 + b.z1) * 0.5,
      baseY: b.h, seed: b.seed,
    }));
  const beacons = [];
  for (const c of candidates) {
    if (beacons.length >= 8) break;
    if (beacons.every((k) => (k.x - c.x) ** 2 + (k.z - c.z) ** 2 > 420)) beacons.push(c);
  }
  for (const c of candidates) {
    if (beacons.length >= 8) break;
    if (!beacons.includes(c)) beacons.push(c);
  }
  for (const bc of beacons) {
    pushC(bc.x, bc.baseY, bc.z, bc.x, bc.y, bc.z, 2, 0.42);
    const r = 1.05;
    for (let k = 0; k < 10; k += 1) {
      const a0 = (k / 10) * TAU;
      const a1 = ((k + 1) / 10) * TAU;
      pushC(bc.x + Math.cos(a0) * r, bc.y, bc.z + Math.sin(a0) * r,
            bc.x + Math.cos(a1) * r, bc.y, bc.z + Math.sin(a1) * r, 4, 0.58);
    }
    pushC(bc.x - 1.6, bc.y, bc.z, bc.x + 1.6, bc.y, bc.z, 4, 0.36);
    pushC(bc.x, bc.y - 0.8, bc.z, bc.x, bc.y + 0.8, bc.z, 4, 0.36);
  }

  const lineMat = new THREE.ShaderMaterial({
    uniforms: { uOpacity: { value: 1 }, uAdditive: { value: 1 } },
    vertexShader: LINE_VERT,
    fragmentShader: LINE_FRAG,
    transparent: true,
    depthWrite: false,
    depthTest: false,
    blending: THREE.AdditiveBlending,
  });
  const lineGeo = new THREE.BufferGeometry();
  const nSeg = citySegs.length;
  const linePos = new Float32Array(nSeg * 6);
  const lineCol = new Float32Array(nSeg * 6);
  const lineAlp = new Float32Array(nSeg * 2);
  for (let i = 0; i < nSeg; i += 1) {
    const s = citySegs[i];
    const o = i * 6;
    linePos[o] = s.ax; linePos[o + 1] = s.ay; linePos[o + 2] = s.az;
    linePos[o + 3] = s.bx; linePos[o + 4] = s.by; linePos[o + 5] = s.bz;
  }
  lineGeo.setAttribute('position', new THREE.BufferAttribute(linePos, 3));
  lineGeo.setAttribute('aColor', new THREE.BufferAttribute(lineCol, 3));
  lineGeo.setAttribute('aAlpha', new THREE.BufferAttribute(lineAlp, 1));
  lineGeo.boundingSphere = new THREE.Sphere(new THREE.Vector3(), 1e5);
  const cityLines = new THREE.LineSegments(lineGeo, lineMat);
  cityLines.frustumCulled = false;
  scene.add(cityLines);

  /* ==================== 动态层：纯点粒子群蔓延汇聚 ==================== */
  const N = 300;
  const parts = [];
  for (let i = 0; i < N; i += 1) {
    const bc = beacons[Math.floor(rng() * beacons.length)];
    parts.push({
      bx: bc.x, by: bc.baseY * (0.22 + rng() * 0.62), bz: bc.z,
      spreadR: 0.8 + Math.pow(rng(), 0.7) * 5.0,
      spreadAng: rng() * TAU,
      spreadH: (rng() - 0.45) * 5.0,
      delay: rng() * 1.8,
      seed: rng(), seed2: rng(),
      spinDir: rng() < 0.5 ? -1 : 1,
      cr: 0.8, cg: 0.88, cb: 1.0,
      lr: 1, lg: 1, lb: 1,
    });
  }
  const pointMat = new THREE.ShaderMaterial({
    uniforms: { uPixelRatio: { value: 1 }, uFovScale: { value: 1200 }, uAdditive: { value: 1 } },
    vertexShader: POINT_VERT,
    fragmentShader: POINT_FRAG,
    transparent: true,
    depthWrite: false,
    depthTest: false,
    blending: THREE.AdditiveBlending,
  });
  const pGeo = new THREE.BufferGeometry();
  const pPos = new Float32Array(N * 3);
  const pCol = new Float32Array(N * 3);
  const pSize = new Float32Array(N);
  const pAlp = new Float32Array(N);
  pGeo.setAttribute('position', new THREE.BufferAttribute(pPos, 3));
  pGeo.setAttribute('aColor', new THREE.BufferAttribute(pCol, 3));
  pGeo.setAttribute('aSize', new THREE.BufferAttribute(pSize, 1));
  pGeo.setAttribute('aAlpha', new THREE.BufferAttribute(pAlp, 1));
  pGeo.boundingSphere = new THREE.Sphere(new THREE.Vector3(), 1e5);
  const points = new THREE.Points(pGeo, pointMat);
  points.frustumCulled = false;
  scene.add(points);

  /* --------------------------- 主题相关配色 --------------------------- */
  function paintLines() {
    const map = [pal.line.wire, pal.line.dim, pal.line.wire, pal.line.dim, pal.line.ember, pal.line.beacon];
    for (let i = 0; i < nSeg; i += 1) {
      const s = citySegs[i];
      const rgb = map[s.kind] || pal.line.wire;
      const o = i * 6;
      lineCol[o] = rgb[0]; lineCol[o + 1] = rgb[1]; lineCol[o + 2] = rgb[2];
      lineCol[o + 3] = rgb[0]; lineCol[o + 4] = rgb[1]; lineCol[o + 5] = rgb[2];
      lineAlp[i * 2] = s.alpha;
      lineAlp[i * 2 + 1] = s.alpha;
    }
    lineGeo.attributes.aColor.needsUpdate = true;
    lineGeo.attributes.aAlpha.needsUpdate = true;
  }
  function applyTheme(name) {
    theme = name === 'light' ? 'light' : 'dark';
    pal = THEMES[theme];
    // 整体压低背景线条亮度作为氛围层，避免干扰主区文字
    lineMat.uniforms.uOpacity.value = theme === 'light' ? 0.55 : 0.62;
    const blending = pal.additive > 0.5 ? THREE.AdditiveBlending : THREE.NormalBlending;
    lineMat.blending = blending;
    lineMat.uniforms.uAdditive.value = pal.additive;
    lineMat.needsUpdate = true;
    pointMat.blending = blending;
    pointMat.uniforms.uAdditive.value = pal.additive;
    pointMat.needsUpdate = true;
    for (const p of parts) {
      const ember = p.seed2 < 0.16;
      p.cr = ember ? pal.particle.ember[0] : pal.particle.crest[0];
      p.cg = ember ? pal.particle.ember[1] : pal.particle.crest[1];
      p.cb = ember ? pal.particle.ember[2] : pal.particle.crest[2];
      const k = 0.88 + p.seed2 * 0.20;
      p.lr = Math.min(1, pal.hot[0] * k);
      p.lg = Math.min(1, pal.hot[1] * k);
      p.lb = Math.min(1, pal.hot[2] * k);
    }
    paintLines();
  }
  function readTheme() {
    return document.documentElement.getAttribute('data-theme') || 'dark';
  }

  /* ------------------------------ 每帧更新 ---------------------------- */
  let simT = 0;
  let viewW = 1;
  let viewH = 1;
  let pixelRatio = 1;

  function update(tt) {
    // 缓慢呼吸运镜：轻微横移 + 俯仰，10 秒级周期，不抢内容
    camera.position.set(
      Math.sin(tt * 0.13) * 4.0,
      13.0 + Math.sin(tt * 0.09) * 2.2,
      40.0 + Math.cos(tt * 0.11) * 2.0
    );
    camera.fov = 44;
    camera.updateProjectionMatrix();
    camera.lookAt(Math.sin(tt * 0.07) * 3.0, 6.5, -40.0);

    // 循环：蔓延(0–9) → 汇聚(9–15) → 散开(15–22)
    const spread = smoothstep(0.6, 9.0, tt);
    const gather = smoothstep(9.0, 15.0, tt);
    const release = smoothstep(15.0, LOOP, tt);
    const converge = gather * (1 - release);
    const cx = Math.sin(tt * 0.07) * 3.0;
    const cz = -40.0;

    for (let i = 0; i < N; i += 1) {
      const p = parts[i];
      const sp = smoothstep(p.delay, p.delay + 2.4, tt) * (1 - release * 0.55);
      const rad = p.spreadR * sp * (1 - converge * 0.75);
      const spin = tt * 0.18 * p.spinDir + p.spreadAng;
      const bx = lerp(p.bx, cx, converge * 0.85);
      const by = lerp(p.by, 6.5, converge * 0.85);
      const bz = lerp(p.bz, cz, converge * 0.85);
      const x = bx + Math.cos(spin) * rad;
      const y = by + p.spreadH * sp * (1 - converge * 0.6) + Math.sin(tt * 0.8 + p.seed * 20) * 0.22;
      const z = bz + Math.sin(spin) * rad * 0.85;
      pPos[i * 3] = x; pPos[i * 3 + 1] = y; pPos[i * 3 + 2] = z;
      const hot = converge * (0.35 + 0.25 * Math.sin(tt * 1.2 + p.seed * 30));
      pCol[i * 3] = lerp(p.cr, p.lr, hot);
      pCol[i * 3 + 1] = lerp(p.cg, p.lg, hot);
      pCol[i * 3 + 2] = lerp(p.cb, p.lb, hot);
      pSize[i] = (p.seed2 < 0.16 ? 0.62 : 0.52) * (1 + converge * 0.18);
      pAlp[i] = clamp((0.80 + 0.18 * Math.sin(tt * 1.4 + p.seed * 26)) * (0.55 + 0.45 * sp), 0, 1);
    }
    pGeo.attributes.position.needsUpdate = true;
    pGeo.attributes.aColor.needsUpdate = true;
    pGeo.attributes.aSize.needsUpdate = true;
    pGeo.attributes.aAlpha.needsUpdate = true;
  }

  function renderFrame() {
    const tt = ((simT % LOOP) + LOOP) % LOOP;
    update(tt);
    const fovScale = viewH / (2 * Math.tan((camera.fov * Math.PI) / 360));
    pointMat.uniforms.uFovScale.value = fovScale;
    pointMat.uniforms.uPixelRatio.value = pixelRatio;
    renderer.render(scene, camera);
  }

  function resize() {
    const rect = stage.getBoundingClientRect();
    viewW = Math.max(1, Math.round(rect.width));
    viewH = Math.max(1, Math.round(rect.height));
    pixelRatio = Math.min(window.devicePixelRatio || 1, 1.35, Math.sqrt(1.4e6 / (viewW * viewH)));
    renderer.setPixelRatio(pixelRatio);
    renderer.setSize(viewW, viewH, false);
    camera.aspect = viewW / viewH;
    camera.updateProjectionMatrix();
    renderFrame();
  }

  /* ------------------------------- 渲染循环 ---------------------------- */
  let raf = 0;
  let lastNow = 0;
  let disposed = false;

  function frame(now) {
    raf = 0;
    if (disposed) return;
    const dt = Math.min(0.05, Math.max(0.001, (now - lastNow) / 1000));
    lastNow = now;
    if (!document.hidden) {
      simT += dt * 0.55; // 氛围背景，慢速
      renderFrame();
    }
    if (!reducedMotion) schedule();
  }
  function schedule() {
    if (disposed || reducedMotion || raf) return;
    raf = requestAnimationFrame(frame);
  }
  let resizeRaf = 0;
  const onResize = () => {
    if (resizeRaf) return;
    resizeRaf = requestAnimationFrame(() => { resizeRaf = 0; if (!disposed) resize(); });
  };
  window.addEventListener('resize', onResize, { passive: true });

  const observer = typeof MutationObserver !== 'undefined'
    ? new MutationObserver(() => applyTheme(readTheme()))
    : null;
  if (observer) observer.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });

  applyTheme(readTheme());
  resize();
  if (!reducedMotion) {
    lastNow = performance.now();
    schedule();
  }

  return {
    setTheme: applyTheme,
    refresh() { renderFrame(); },
    dispose() {
      if (disposed) return;
      disposed = true;
      if (raf) cancelAnimationFrame(raf);
      if (resizeRaf) cancelAnimationFrame(resizeRaf);
      window.removeEventListener('resize', onResize);
      if (observer) observer.disconnect();
      lineGeo.dispose(); lineMat.dispose();
      pGeo.dispose(); pointMat.dispose();
      renderer.dispose();
    },
  };
}
