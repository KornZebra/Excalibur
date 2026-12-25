/* ============================================================================
 * login-scene.js — 登录页 3D 场景（three.js，静态线条背景 + 粒子群蔓延汇聚）
 * ----------------------------------------------------------------------------
 * 背景与粒子分工明确：
 *   · 群山 / 城市是「静态画好的线条背景」（LineSegments，构造时固定顶点，仅整体
 *     淡入淡出切换），铺满全屏、层叠壮观，不做逐帧顶点位移；
 *   · 唯一动态运动的是「纯点粒子群」（THREE.Points，约 944 颗，克制），依次在
 *     群山山脊蔓延汇聚、在城市各网络基站间蔓延汇聚，最后汇聚成 logo.png 轮廓。
 * 纯暗背景，无泛光、无地平线光带。28 秒闭环：
 *   01 沿脊 0.0–6.5s   粒子沿铺满的群山山脊自左向右逐颗蔓延、向上聚拢
 *   02 入城 6.5–10.5s  群山背景淡出、城市背景淡入，粒子迁移至各基站核心
 *   03 蔓延 10.5–17.5s 粒子自各网络基站向外蔓延铺开，再逐步向中心汇聚
 *   04 成剑 17.5–22.6s 城市背景淡出，全部粒子螺旋汇聚、点火冷却为 logo 原色
 *   05 归山 22.6–28s   粒子散回群山，背景切回群山线条，闭环复原
 *
 * 降级：prefers-reduced-motion 渲染「成剑定帧」；WebGL 不可用时返回 null（由页面切 CSS 舞台）。
 * 导出：mountExcaliburScene(canvas, options) → 控制器；WebGL 创建失败返回 null。
 * ========================================================================== */

import * as THREE from 'three';
import { LOGO_GRID, LOGO_PALETTE, LOGO_SIZE, logoPixelRGB } from './login-logo-data.js';
import { WORD, WORD_GLYPHS, WORD_COLS, WORD_ROWS, WORD_GAP } from './login-word-data.js';

const LOOP = 28;
const TAU = Math.PI * 2;
const STILL_T = 20.6;
const CELL = 0.26;
const PER_CELL = 2;
// 3D 剑体厚度：每格双粒子沿 Z 轴挤出为正面 / 背面两层，配合剑体绕长轴滚转显出立体
const LOGO_THICK = 0.55;
const LOGO_CX = 0;
const LOGO_CY = 0.1;
const LOGO_CZ = 0;
// 单词 EXCALIBUR 布局（在城市背景下于成剑之前汇聚成形）
const WORD_CELL = 0.29;
const WORD_CX = LOGO_CX;
const WORD_CY = LOGO_CY;
const WORD_CZ = LOGO_CZ;

/** 内部编排分幕（仅用于镜头 / 时间计算，不在页面展示）。 */
const ACTS = [
  { key: 'ridge', name: '沿脊', start: 0.0, end: 6.5 },
  { key: 'city', name: '入城', start: 6.5, end: 10.5 },
  { key: 'relay', name: '蔓延', start: 10.5, end: 12.8 },
  { key: 'word', name: '拼字', start: 12.8, end: 17.5 },
  { key: 'forge', name: '成剑', start: 17.5, end: 22.6 },
  { key: 'return', name: '归山', start: 22.6, end: 28.0 },
];

const ENTER_CITY = 6.5;
const CITY_SETTLED = 10.5;
const WORD_START = 12.8;   // 粒子自基站向 EXCALIBUR 逐字汇聚
const WORD_HOLD = 17.0;    // 单词完整定格
const GATHER_START = 17.5; // 单词 → logo 螺旋汇聚
const IGNITE_START = 18.2;
const IGNITE_SPAN = 2.0;
const DISSOLVE_START = 22.7;

/* ------------------------------ 主题配色板 ------------------------------ */
/* 纯暗背景，无任何光带 / 泛光；浅色主题为纸上墨线，同样无光。 */
const THEMES = {
  dark: {
    additive: 1,
    ink: 0,
    bgCore: [0.011, 0.013, 0.020],
    bgEdge: [0.003, 0.004, 0.008],
    vignette: 0.56,
    grain: 0.011,
    hot: [1.0, 0.97, 0.92],
    line: {
      crest: [0.66, 0.74, 0.90],   // 山脊主轮廓
      contour: [0.30, 0.37, 0.54], // 山体等高线
      wire: [0.46, 0.55, 0.76],    // 建筑线框
      dim: [0.20, 0.26, 0.40],     // 地面网格 / 暗面
      ember: [0.96, 0.28, 0.22],   // 朱红点缀
      beacon: [1.0, 0.34, 0.26],   // 基站信标
    },
    particle: {
      crest: [0.86, 0.91, 1.0],
      wire: [0.76, 0.84, 0.98],
      ember: [1.0, 0.34, 0.26],
    },
    logo: LOGO_PALETTE.dark,
  },
  light: {
    additive: 0,
    ink: 1,
    bgCore: [0.985, 0.988, 0.994],
    bgEdge: [0.900, 0.916, 0.940],
    vignette: 0.06,
    grain: 0.005,
    hot: [0.78, 0.14, 0.12],
    line: {
      crest: [0.16, 0.22, 0.34],
      contour: [0.42, 0.48, 0.60],
      wire: [0.28, 0.35, 0.48],
      dim: [0.60, 0.66, 0.75],
      ember: [0.80, 0.16, 0.16],
      beacon: [0.82, 0.16, 0.16],
    },
    particle: {
      crest: [0.14, 0.20, 0.32],
      wire: [0.20, 0.27, 0.40],
      ember: [0.82, 0.16, 0.16],
    },
    logo: LOGO_PALETTE.light,
  },
};

/* --------------------------- 群山等高线剖面 ----------------------------- */
/** 尖锐山脊剖面：|sin| 叠加出山形，再乘中心包络。 */
function ridgeY(x, seed, amp, base) {
  const n =
    0.56 * Math.abs(Math.sin(x * 0.042 + seed)) +
    0.28 * Math.abs(Math.sin(x * 0.098 + seed * 2.3)) +
    0.16 * Math.abs(Math.sin(x * 0.24 + seed * 4.1));
  const env = 0.70 + 0.38 * Math.exp(-(x * x) / 11000);
  return base + amp * Math.pow(n, 1.32) * env;
}

/* ------------------------------ 运镜关键帧 ------------------------------ */
/* 位置/目标/视角/滚转共用关键帧时刻，Catmull-Rom 插值，首尾重合 → 闭环。 */
const CAM_KEYS = [
  { t: 0.0, pos: [0.0, 11.0, 34.0], tgt: [0.0, 8.0, -52.0], fov: 46.0, roll: 0.0 },
  { t: 5.0, pos: [3.0, 12.0, 31.0], tgt: [0.0, 8.5, -50.0], fov: 46.0, roll: -0.6 },
  { t: 8.6, pos: [5.0, 16.0, 36.0], tgt: [0.0, 5.0, -34.0], fov: 46.0, roll: 1.2 },
  { t: 11.5, pos: [-7.0, 18.0, 38.0], tgt: [0.0, 7.0, -30.0], fov: 45.0, roll: 2.0 },
  { t: 14.6, pos: [-3.0, 3.4, 28.0], tgt: [0.0, 0.4, -4.0], fov: 36.0, roll: 0.7 },
  { t: 16.6, pos: [0.0, 0.65, 26.2], tgt: [0.0, 0.10, 0.0], fov: 34.0, roll: 0.0 },
  // 成剑定帧：相机回正保证剑形轮廓清晰，立体感由剑体绕长轴滚转呈现
  { t: 17.8, pos: [0.3, 0.48, 26.0], tgt: [0.0, 0.10, 0.0], fov: 33.6, roll: 0.0 },
  { t: 19.8, pos: [1.2, 0.70, 25.8], tgt: [0.0, 0.10, 0.0], fov: 33.5, roll: 0.0 },
  { t: 22.2, pos: [1.6, 0.55, 25.2], tgt: [0.0, 0.02, 0.0], fov: 33.0, roll: 0.0 },
  { t: 24.8, pos: [-1.2, 4.5, 32.0], tgt: [0.0, 4.0, -34.0], fov: 40.0, roll: -0.5 },
  { t: 28.0, pos: [0.0, 11.0, 34.0], tgt: [0.0, 8.0, -52.0], fov: 46.0, roll: 0.0 },
];

/** Catmull-Rom（非均匀时刻）取某条轨道在 t 处的值；标量写进 out.value，向量写进 out[0..n]。 */
function sampleTrack(keys, field, t, out) {
  const n = keys.length;
  let i = n - 2;
  for (let k = 0; k < n - 1; k += 1) {
    if (t >= keys[k].t && t <= keys[k + 1].t) {
      i = k;
      break;
    }
  }
  const k0 = keys[Math.max(0, i - 1)];
  const k1 = keys[i];
  const k2 = keys[i + 1];
  const k3 = keys[Math.min(n - 1, i + 2)];
  const h = k2.t - k1.t;
  const u = h > 0 ? (t - k1.t) / h : 0;
  const u2 = u * u;
  const u3 = u2 * u;
  const h00 = 2 * u3 - 3 * u2 + 1;
  const h10 = u3 - 2 * u2 + u;
  const h01 = -2 * u3 + 3 * u2;
  const h11 = u3 - u2;
  const v1 = k1[field];
  const v2 = k2[field];
  const dt0 = k1.t - k0.t;
  const dt2 = k3.t - k2.t;
  if (!Array.isArray(v1)) {
    const m1 = dt0 > 0 ? (v2 - k0[field]) / (k1.t - k0.t) : 0;
    const m2 = dt2 > 0 ? (k3[field] - v1) / (k3.t - k1.t) : 0;
    out.value = h00 * v1 + h10 * h * m1 + h01 * v2 + h11 * h * m2;
    return out.value;
  }
  for (let c = 0; c < v1.length; c += 1) {
    const m1 = dt0 > 0 ? (v2[c] - k0[field][c]) / (k1.t - k0.t) : 0;
    const m2 = dt2 > 0 ? (k3[field][c] - v1[c]) / (k3.t - k1.t) : 0;
    out[c] = h00 * v1[c] + h10 * h * m1 + h01 * v2[c] + h11 * h * m2;
  }
  return out;
}

/* ------------------------------- 数学工具 ------------------------------- */
function clamp(v, a, b) {
  return v < a ? a : v > b ? b : v;
}
function lerp(a, b, t) {
  return a + (b - a) * t;
}
function smoothstep(a, b, x) {
  const t = clamp((x - a) / (b - a || 1e-6), 0, 1);
  return t * t * (3 - 2 * t);
}
function smootherstep(x) {
  const t = clamp(x, 0, 1);
  return t * t * t * (t * (t * 6 - 15) + 10);
}
function fract(x) {
  return x - Math.floor(x);
}

/** 确定性 PRNG（mulberry32）：每次刷新分布一致。 */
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
    gl_PointSize = clamp(aSize * uPixelRatio * uFovScale / dist, 1.0, 42.0);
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
    float edge = pow(max(0.0, 1.0 - d), 2.8) * 0.24;
    float a = clamp((core + edge) * vAlpha, 0.0, 1.0);
    vec3 col = mix(vColor, vColor * (0.90 + core * 0.28), uAdditive);
    gl_FragColor = vec4(col, uAdditive > 0.5 ? a : a * 0.94);
  }
`;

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
    vec3 col = mix(vColor, vColor * 1.12, uAdditive);
    gl_FragColor = vec4(col, uAdditive > 0.5 ? vAlpha : vAlpha * 0.90);
  }
`;

const QUAD_VERT = /* glsl */ `
  varying vec2 vUv;
  void main() {
    vUv = uv;
    gl_Position = vec4(position.xy, 0.0, 1.0);
  }
`;

const COMPOSITE_FRAG = /* glsl */ `
  uniform sampler2D tScene;
  uniform vec3 uBgCore;
  uniform vec3 uBgEdge;
  uniform float uVignette;
  uniform float uInk;
  uniform float uFlash;
  uniform vec3 uFlashColor;
  uniform float uGrain;
  uniform float uAspect;
  uniform float uTime;
  varying vec2 vUv;

  float hash(vec2 p) {
    p = fract(p * vec2(123.34, 456.21));
    p += dot(p, p + 45.32);
    return fract(p.x * p.y);
  }

  void main() {
    vec2 p = (vUv - 0.5) * vec2(uAspect, 1.0);
    float r = length(p * vec2(0.86, 1.0));
    vec3 bg = mix(uBgCore, uBgEdge, smoothstep(0.0, 0.88, r));
    vec4 sc = texture2D(tScene, vUv);
    vec3 col = mix(bg + sc.rgb, bg * (1.0 - sc.a) + sc.rgb, uInk);
    float vg = smoothstep(0.34, 1.0, length(p));
    col *= 1.0 - uVignette * vg;
    col = mix(col, uFlashColor, uFlash);
    float n = hash(gl_FragCoord.xy + fract(uTime) * 91.7) - 0.5;
    col += n * uGrain;
    gl_FragColor = vec4(clamp(col, 0.0, 1.0), 1.0);
  }
`;

/* ------------------------------ 几何构造 ------------------------------- */
/** 静态线段背景：顶点构造时固定，仅通过 uOpacity 淡入淡出。 */
function createLineBg(segments, material) {
  const count = segments.length;
  const positions = new Float32Array(count * 2 * 3);
  const colors = new Float32Array(count * 2 * 3);
  for (let i = 0; i < count; i += 1) {
    const s = segments[i];
    const o = i * 6;
    positions[o] = s.ax; positions[o + 1] = s.ay; positions[o + 2] = s.az;
    positions[o + 3] = s.bx; positions[o + 4] = s.by; positions[o + 5] = s.bz;
  }
  const geometry = new THREE.BufferGeometry();
  geometry.setAttribute('position', new THREE.BufferAttribute(positions, 3));
  geometry.setAttribute('aColor', new THREE.BufferAttribute(colors, 3));
  geometry.setAttribute('aAlpha', new THREE.BufferAttribute(new Float32Array(count * 2), 1));
  geometry.boundingSphere = new THREE.Sphere(new THREE.Vector3(), 1e5);
  const lines = new THREE.LineSegments(geometry, material);
  lines.frustumCulled = false;
  return { lines, geometry, material, colors, alphas: geometry.attributes.aAlpha.array, segments, count };
}

function makeLineMaterial() {
  return new THREE.ShaderMaterial({
    uniforms: { uOpacity: { value: 1 }, uAdditive: { value: 1 } },
    vertexShader: LINE_VERT,
    fragmentShader: LINE_FRAG,
    transparent: true,
    depthWrite: false,
    depthTest: false,
    blending: THREE.AdditiveBlending,
  });
}

function createCloud(count, material) {
  const geometry = new THREE.BufferGeometry();
  const positions = new Float32Array(count * 3);
  const colors = new Float32Array(count * 3);
  const sizes = new Float32Array(count);
  const alphas = new Float32Array(count);
  geometry.setAttribute('position', new THREE.BufferAttribute(positions, 3));
  geometry.setAttribute('aColor', new THREE.BufferAttribute(colors, 3));
  geometry.setAttribute('aSize', new THREE.BufferAttribute(sizes, 1));
  geometry.setAttribute('aAlpha', new THREE.BufferAttribute(alphas, 1));
  geometry.boundingSphere = new THREE.Sphere(new THREE.Vector3(), 1e5);
  const points = new THREE.Points(geometry, material);
  points.frustumCulled = false;
  return {
    points, geometry, material, positions, colors, sizes, alphas, count,
    flush() {
      geometry.attributes.position.needsUpdate = true;
      geometry.attributes.aColor.needsUpdate = true;
      geometry.attributes.aSize.needsUpdate = true;
      geometry.attributes.aAlpha.needsUpdate = true;
    },
  };
}

function makePointMaterial() {
  return new THREE.ShaderMaterial({
    uniforms: {
      uPixelRatio: { value: 1 },
      uFovScale: { value: 1200 },
      uAdditive: { value: 1 },
    },
    vertexShader: POINT_VERT,
    fragmentShader: POINT_FRAG,
    transparent: true,
    depthWrite: false,
    depthTest: false,
    blending: THREE.AdditiveBlending,
  });
}

/* ============================== 主入口 ================================= */
/**
 * @param {HTMLCanvasElement} canvas
 * @param {{
 *   reducedMotion?: boolean,
 *   onLost?: () => void,
 *   onStage?: (index: number, name: string) => void,
 *   onTick?: (t: number, total: number) => void,
 * }} [options]
 * @returns 控制器对象；WebGL 创建失败返回 null。
 */
export function mountExcaliburScene(canvas, options = {}) {
  const reducedMotion = Boolean(options.reducedMotion);
  let renderer;
  try {
    renderer = new THREE.WebGLRenderer({
      canvas, antialias: false, alpha: false, stencil: false, depth: false,
      powerPreference: 'high-performance',
    });
  } catch (err) {
    return null;
  }
  renderer.setClearColor(0x000000, 1);
  renderer.toneMapping = THREE.NoToneMapping;
  renderer.outputColorSpace = THREE.SRGBColorSpace;
  renderer.autoClear = false;

  const stage = canvas.parentElement || canvas;
  const scene = new THREE.Scene();
  const camera = new THREE.PerspectiveCamera(46, 1, 0.1, 620);

  let theme = 'dark';
  let pal = THEMES.dark;

  const rng = mulberry32(0x51a7e11);

  /* ==================== 静态背景 1：铺满全屏的群山 ==================== */
  /* 8 层山脊，横向 -128..128，每层山脊主轮廓 + 5 条山体等高线，壮观铺满。 */
  const mountainSegs = [];
  const pushM = (ax, ay, az, bx, by, bz, kind, alpha) => {
    mountainSegs.push({ ax, ay, az, bx, by, bz, kind, alpha });
  };
  const M_LAYERS = 8;
  const mountainLayers = [];
  for (let li = 0; li < M_LAYERS; li += 1) {
    const t = li / (M_LAYERS - 1); // 0 远 → 1 近
    const z = lerp(-175, -12, t);
    const range = lerp(128, 42, t);
    const amp = lerp(34, 5.5, t);
    const base = lerp(9, 0.5, t);
    const seed = 1.1 + li * 2.63;
    const bright = 0.40 + 0.60 * t;
    mountainLayers.push({ z, range, amp, base, seed, bright });
    const step = range / 96;
    const bands = [1.0, 0.80, 0.60, 0.40, 0.20, 0.06];
    for (let bi = 0; bi < bands.length; bi += 1) {
      const factor = bands[bi];
      const bandAlpha = (bi === 0 ? 0.66 : 0.12 + (5 - bi) * 0.022) * bright;
      const kind = bi === 0 ? (li % 3 === 0 && rng() < 0.12 ? 2 : 0) : 1;
      let prev = null;
      for (let x = -range; x <= range; x += step) {
        const y = ridgeY(x, seed, amp, base) * factor;
        if (prev) pushM(prev[0], prev[1], z, x, y, z, kind, bandAlpha);
        prev = [x, y];
      }
    }
  }
  // 稀疏山体竖向网格线，增强地形纵深感
  for (let li = 0; li < M_LAYERS; li += 1) {
    const L = mountainLayers[li];
    const step = L.range / 26;
    for (let x = -L.range; x <= L.range; x += step) {
      const crest = ridgeY(x, L.seed, L.amp, L.base);
      pushM(x, 0, L.z, x, crest * 0.96, L.z, 3, 0.07 * L.bright);
    }
  }
  const mountainMat = makeLineMaterial();
  const mountainBg = createLineBg(mountainSegs, mountainMat);
  scene.add(mountainBg.lines);

  /* ==================== 静态背景 2：铺满全屏的城市 ==================== */
  /* 密集建筑线框网格 + 地面路网 + 若干网络基站（塔状线框 + 信标环）。 */
  const citySegs = [];
  const pushC = (ax, ay, az, bx, by, bz, kind, alpha) => {
    citySegs.push({ ax, ay, az, bx, by, bz, kind, alpha });
  };
  const BX = 9.4;
  const BZ = 10.2;
  const buildings = [];
  for (let gx = -88; gx <= 88; gx += BX) {
    for (let gz = -148; gz <= -12; gz += BZ) {
      if (rng() < 0.30) continue; // 街道 / 空地
      const x0 = gx + (rng() - 0.5) * 1.0;
      const z0 = gz + (rng() - 0.5) * 1.0;
      const w = BX * (0.44 + rng() * 0.30);
      const d = BZ * (0.44 + rng() * 0.30);
      const h = 2.6 + Math.pow(rng(), 1.55) * 24.0;
      // 错落负基底：楼体竖线向下延伸，消除成剑低机位下 y=0 的贯通地平线
      const y0 = -(1.0 + rng() * 5.0);
      const red = rng() < 0.055;
      const a = red ? 0.52 : 0.14 + 0.18 * rng();
      const kind = red ? 2 : 2;
      buildings.push({ x0, z0, x1: x0 + w, z1: z0 + d, h, y0, red, seed: rng() });
      const x1 = x0 + w;
      const z1 = z0 + d;
      // 顶面 4 边
      pushC(x0, h, z0, x1, h, z0, kind, a);
      pushC(x1, h, z0, x1, h, z1, kind, a);
      pushC(x1, h, z1, x0, h, z1, kind, a);
      pushC(x0, h, z1, x0, h, z0, kind, a);
      // 仅保留面向镜头的 2 条竖边（前侧 z1），去掉背侧竖线，大幅降低线密度
      pushC(x1, y0, z1, x1, h, z1, kind, a * 1.05);
      pushC(x0, y0, z1, x0, h, z1, kind, a * 1.05);
    }
  }
  // 地面路网（下移至低处，稀疏克制）
  for (let gx = -88; gx <= 88; gx += 22.0) {
    pushC(gx, -18, -148, gx, -18, -12, 3, 0.04);
  }
  for (let gz = -148; gz <= -12; gz += 24.0) {
    pushC(-88, -18, gz, 88, -18, gz, 3, 0.04);
  }
  // 网络基站：在镜头视野内挑选高度适中的建筑，做最远点采样保证分散，塔顶加信标环与十字
  const candidates = buildings
    .filter((b) => b.h > 10.0 && b.z0 > -95 && b.z0 < -22 && Math.abs((b.x0 + b.x1) * 0.5) < 55)
    .sort((a, b) => Math.abs(b.h - 15) - Math.abs(a.h - 15))
    .slice(0, 80)
    .map((b) => ({
      x: (b.x0 + b.x1) * 0.5,
      y: b.h + 3.2,
      z: (b.z0 + b.z1) * 0.5,
      baseY: b.h,
      seed: b.seed,
    }));
  const beacons = [];
  for (const c of candidates) {
    if (beacons.length >= 8) break;
    if (beacons.every((k) => (k.x - c.x) ** 2 + (k.z - c.z) ** 2 > 340)) beacons.push(c);
  }
  for (const c of candidates) {
    if (beacons.length >= 8) break;
    if (!beacons.includes(c)) beacons.push(c);
  }
  for (const bc of beacons) {
    // 塔身竖线
    pushC(bc.x, bc.baseY, bc.z, bc.x, bc.y, bc.z, 2, 0.55);
    // 信标环（八边形）
    const r = 1.15;
    for (let k = 0; k < 10; k += 1) {
      const a0 = (k / 10) * TAU;
      const a1 = ((k + 1) / 10) * TAU;
      pushC(bc.x + Math.cos(a0) * r, bc.y, bc.z + Math.sin(a0) * r,
            bc.x + Math.cos(a1) * r, bc.y, bc.z + Math.sin(a1) * r, 4, 0.72);
    }
    // 十字信标
    pushC(bc.x - 1.8, bc.y, bc.z, bc.x + 1.8, bc.y, bc.z, 4, 0.45);
    pushC(bc.x, bc.y - 0.9, bc.z, bc.x, bc.y + 0.9, bc.z, 4, 0.45);
  }
  const cityMat = makeLineMaterial();
  const cityBg = createLineBg(citySegs, cityMat);
  scene.add(cityBg.lines);

  const lineMaterials = [mountainMat, cityMat];

  /* ==================== 动态层：纯点粒子群（蔓延汇聚） ==================== */
  const cells = [];
  let pixIndex = 0;
  for (let y = 0; y < LOGO_SIZE; y += 1) {
    for (let x = 0; x < LOGO_SIZE; x += 1) {
      const ch = LOGO_GRID[y][x];
      if (ch === '.') continue;
      cells.push({
        x, y, ch, pixIndex,
        rgb: logoPixelRGB(pixIndex),
        order: clamp((x + y) / (2 * (LOGO_SIZE - 1)), 0, 1),
      });
      pixIndex += 1;
    }
  }
  const N = cells.length * PER_CELL; // 944

  /* -------------------- "EXCALIBUR" 单词点阵 -------------------- */
  /* 逐字读取 5×7 字模，# 为点亮像素，按列序排布，用于逐字汇聚延迟。 */
  const wordCells = [];
  const wordTotalCols = WORD.length * WORD_COLS + (WORD.length - 1) * WORD_GAP;
  for (let li = 0; li < WORD.length; li += 1) {
    const glyph = WORD_GLYPHS[WORD[li]];
    if (!glyph) continue;
    const colOff = li * (WORD_COLS + WORD_GAP);
    for (let r = 0; r < WORD_ROWS; r += 1) {
      for (let c = 0; c < WORD_COLS; c += 1) {
        if (glyph[r][c] !== '#') continue;
        const col = colOff + c;
        wordCells.push({
          col,
          row: r,
          order: (li + c / WORD_COLS) / WORD.length,
        });
      }
    }
  }
  const wordPos = (cell) => ({
    x: (cell.col + 0.5 - wordTotalCols / 2) * WORD_CELL + WORD_CX,
    y: (WORD_ROWS / 2 - cell.row - 0.5) * WORD_CELL + WORD_CY,
  });
  const wordOrder = (cell) => cell.order;

  // 粒子在山脊上的蔓延锚点（沿近处几层山脊采样，铺展于群山）
  const LAYER_W = [0.28, 0.28, 0.24, 0.20];
  const pickLayer = () => {
    let r = rng();
    for (let i = 0; i < LAYER_W.length; i += 1) {
      r -= LAYER_W[i];
      if (r <= 0) return i;
    }
    return LAYER_W.length - 1;
  };
  const ridgeAnchors = [];
  for (let i = 0; i < N; i += 1) {
    const li = pickLayer() + 4; // 取近处 4 层（index 4..7）
    const L = mountainLayers[li];
    const u = (i + rng() * 0.8) / N;
    const x = (u * 2 - 1) * L.range * 0.92;
    const crest = ridgeY(x, L.seed, L.amp, L.base);
    const onSlope = rng() < 0.32;
    const y = onSlope ? crest * (0.45 + 0.5 * rng()) : crest + (rng() - 0.5) * 0.4;
    // 蔓延次序：沿 x 从左到右 + 高度，形成「沿山脊蔓延」
    const mDelay = clamp(u * 3.0 + (y / 30) * 0.8 + rng() * 0.5, 0, 4.4);
    ridgeAnchors.push({ x, y, z: L.z + (rng() - 0.5) * 0.8, mDelay, li, seed: rng() });
  }
  ridgeAnchors.sort((a, b) => a.mDelay - b.mDelay);

  const parts = [];
  for (let i = 0; i < N; i += 1) {
    const cell = cells[Math.floor(i / PER_CELL)];
    const ra = ridgeAnchors[i];
    const twin = i % PER_CELL === 1;
    const baseX = (cell.x + 0.5 - LOGO_SIZE / 2) * CELL + LOGO_CX;
    const baseY = (LOGO_SIZE / 2 - cell.y - 0.5) * CELL + LOGO_CY;
    // 3D 浮雕：剑身沿网格对角线 x=y 延展，距剑轴越近「剑脊」凸起越高、刃部越薄
    const diag = (cell.x - cell.y) / Math.SQRT2;
    const ridge = Math.exp(-(diag * diag) / (3.4 * 3.4));
    const halfT = LOGO_THICK * (0.26 + 0.74 * ridge);
    const baseZ = LOGO_CZ + (twin ? -halfT * 0.55 : halfT) + (rng() - 0.5) * 0.06;

    // 城市阶段归属的网络基站 + 局部蔓延偏移（锚点落在建筑中上部，穿梭于楼群之间）
    const bc = beacons[Math.floor(rng() * beacons.length)];
    const anchorY = bc.baseY * (0.20 + rng() * 0.62);
    const spreadR = 1.0 + Math.pow(rng(), 0.7) * 4.2;
    const spreadAng = rng() * TAU;
    const spreadH = (rng() - 0.45) * 5.0;

    // 单词目标点：按粒子索引均匀铺到 EXCALIBUR 点阵上，逐字延迟
    const wc = wordCells[Math.floor(i * wordCells.length / N)];
    const wp = wordPos(wc);
    const wDelay = wordOrder(wc) * 2.0 + rng() * 0.30;

    parts.push({
      ch: cell.ch,
      order: clamp(cell.order + (rng() - 0.5) * 0.04, 0, 1),
      // 山脊锚点
      fx: ra.x, fy: ra.y, fz: ra.z,
      mDelay: ra.mDelay,
      fSeed: ra.seed,
      // 基站锚点
      bcx: bc.x, bcy: anchorY, bcz: bc.z,
      spreadR, spreadAng, spreadH,
      cDelay: rng() * 1.6,
      // 单词点（EXCALIBUR）
      wx: wp.x + (rng() - 0.5) * WORD_CELL * 0.28,
      wy: wp.y + (rng() - 0.5) * WORD_CELL * 0.28,
      wz: WORD_CZ + (rng() - 0.5) * 0.10,
      wDelay,
      // logo 3D 点：格内微抖动 + 正反两层 Z 厚度（剑脊浮雕），沿用上一版柔光粒子配色
      lx: baseX + (rng() - 0.5) * CELL * 0.16,
      ly: baseY + (rng() - 0.5) * CELL * 0.16,
      lz: baseZ,
      ridge,
      twin,
      seed: rng(),
      seed2: rng(),
      spinDir: rng() < 0.5 ? -1 : 1,
      cr: 0.6, cg: 0.68, cb: 0.9,
      // 原图逐像素精确 RGB：柔光圆点呈现 logo 鲜艳原色；剑脊微亮、背面层压暗呈现 3D
      lr0: Math.min(1, cell.rgb[0] * (0.92 + 0.16 * ridge) * (twin ? 0.72 : 1)),
      lg0: Math.min(1, cell.rgb[1] * (0.92 + 0.16 * ridge) * (twin ? 0.72 : 1)),
      lb0: Math.min(1, cell.rgb[2] * (0.92 + 0.16 * ridge) * (twin ? 0.72 : 1)),
      lr: 1, lg: 1, lb: 1,
    });
  }

  const mainMat = makePointMaterial();
  const mainCloud = createCloud(N, mainMat);
  scene.add(mainCloud.points);
  const pointMaterials = [mainMat];

  /* --------------------------- 后处理管线（无泛光） --------------------------- */
  const quadGeo = new THREE.BufferGeometry();
  quadGeo.setAttribute('position', new THREE.BufferAttribute(new Float32Array([-1, -1, 0, 3, -1, 0, -1, 3, 0]), 3));
  quadGeo.setAttribute('uv', new THREE.BufferAttribute(new Float32Array([0, 0, 2, 0, 0, 2]), 2));
  quadGeo.boundingSphere = new THREE.Sphere(new THREE.Vector3(), 1e5);
  const quadCam = new THREE.OrthographicCamera(-1, 1, 1, -1, 0, 1);
  const quadScene = new THREE.Scene();

  const compositePass = new THREE.ShaderMaterial({
    uniforms: {
      tScene: { value: null },
      uBgCore: { value: new THREE.Color() },
      uBgEdge: { value: new THREE.Color() },
      uVignette: { value: 0.56 },
      uInk: { value: 0 },
      uFlash: { value: 0 },
      uFlashColor: { value: new THREE.Color(1, 1, 1) },
      uGrain: { value: 0.011 },
      uAspect: { value: 1 },
      uTime: { value: 0 },
    },
    vertexShader: QUAD_VERT,
    fragmentShader: COMPOSITE_FRAG,
    depthTest: false,
    depthWrite: false,
    blending: THREE.NoBlending,
  });
  const quadMesh = new THREE.Mesh(quadGeo, compositePass);
  quadMesh.frustumCulled = false;

  let sceneRT = null;
  function makeRT(w, h) {
    return new THREE.WebGLRenderTarget(Math.max(1, Math.round(w)), Math.max(1, Math.round(h)), {
      minFilter: THREE.LinearFilter, magFilter: THREE.LinearFilter,
      format: THREE.RGBAFormat, type: THREE.UnsignedByteType,
      depthBuffer: false, stencilBuffer: false, generateMipmaps: false,
    });
  }
  function buildRTs(w, h, dpr) {
    if (sceneRT) sceneRT.dispose();
    sceneRT = makeRT(Math.max(1, Math.round(w * dpr)), Math.max(1, Math.round(h * dpr)));
  }
  function renderFrame() {
    renderer.setRenderTarget(sceneRT);
    renderer.setClearColor(0x000000, 0);
    renderer.clear(true, false, false);
    renderer.render(scene, camera);
    compositePass.uniforms.tScene.value = sceneRT.texture;
    quadScene.clear();
    quadScene.add(quadMesh);
    renderer.setRenderTarget(null);
    renderer.render(quadScene, quadCam);
  }

  /* --------------------------- 主题相关配色 --------------------------- */
  function paintBg(bg, palette) {
    const col = bg.colors;
    const alp = bg.alphas;
    const map = [
      palette.line.crest, palette.line.contour, palette.line.wire,
      palette.line.dim, palette.line.ember, palette.line.beacon,
    ];
    for (let i = 0; i < bg.segments.length; i += 1) {
      const s = bg.segments[i];
      const rgb = map[s.kind] || palette.line.wire;
      const o = i * 6;
      col[o] = rgb[0]; col[o + 1] = rgb[1]; col[o + 2] = rgb[2];
      col[o + 3] = rgb[0]; col[o + 4] = rgb[1]; col[o + 5] = rgb[2];
      alp[i * 2] = s.alpha;
      alp[i * 2 + 1] = s.alpha;
    }
    bg.geometry.attributes.aColor.needsUpdate = true;
    bg.geometry.attributes.aAlpha.needsUpdate = true;
  }

  function rebuildColors() {
    const P = pal.particle;
    // 浅色主题（正常混合、白底）下对亮色像素轻微加深，保证点阵剑对比可读；深色保持原色
    const dim = pal.additive > 0.5 ? 1 : 0.84;
    for (const p of parts) {
      const ember = p.seed2 < 0.14;
      p.cr = ember ? P.ember[0] : P.crest[0];
      p.cg = ember ? P.ember[1] : P.crest[1];
      p.cb = ember ? P.ember[2] : P.crest[2];
      p.lr = Math.min(1, p.lr0 * dim);
      p.lg = Math.min(1, p.lg0 * dim);
      p.lb = Math.min(1, p.lb0 * dim);
    }
    paintBg(mountainBg, pal);
    paintBg(cityBg, pal);
  }

  function applyTheme(next) {
    theme = next === 'light' ? 'light' : 'dark';
    pal = THEMES[theme];
    const blending = pal.additive > 0.5 ? THREE.AdditiveBlending : THREE.NormalBlending;
    mainMat.blending = blending;
    mainMat.uniforms.uAdditive.value = pal.additive;
    mainMat.needsUpdate = true;
    for (const m of lineMaterials) {
      m.blending = blending;
      m.uniforms.uAdditive.value = pal.additive;
      m.needsUpdate = true;
    }
    const cu = compositePass.uniforms;
    cu.uBgCore.value.setRGB(pal.bgCore[0], pal.bgCore[1], pal.bgCore[2]);
    cu.uBgEdge.value.setRGB(pal.bgEdge[0], pal.bgEdge[1], pal.bgEdge[2]);
    cu.uVignette.value = pal.vignette;
    cu.uInk.value = pal.ink;
    cu.uGrain.value = pal.grain;
    rebuildColors();
  }

  /* --------------------------- 状态 / 节奏变量 ------------------------- */
  let simT = reducedMotion ? STILL_T : 0.0;
  let speed = 1;
  let speedTarget = 1;
  let paused = false;
  let keyPulse = 0;
  let errorPulse = 0;
  let successPulse = 0;
  let flash = 0;
  let flashColor = [1, 1, 1];
  let stageIndex = -1;
  let tickClock = 0;

  const camPos = [0, 0, 0];
  const camTgt = [0, 0, 0];
  const camPosTmp = [0, 0, 0];
  const camTgtTmp = [0, 0, 0];
  const scalarA = { value: 0 };
  const scalarB = { value: 0 };

  /* ------------------------------ 运镜 -------------------------------- */
  function applyCamera(tt) {
    sampleTrack(CAM_KEYS, 'pos', tt, camPosTmp);
    sampleTrack(CAM_KEYS, 'tgt', tt, camTgtTmp);
    const fov = sampleTrack(CAM_KEYS, 'fov', tt, scalarA);
    const roll = sampleTrack(CAM_KEYS, 'roll', tt, scalarB);
    const shake = errorPulse;
    camPos[0] = camPosTmp[0] + Math.sin(simT * 61.0) * 0.08 * shake;
    camPos[1] = camPosTmp[1] + Math.cos(simT * 73.0) * 0.06 * shake;
    camPos[2] = camPosTmp[2];
    camTgt[0] = camTgtTmp[0];
    camTgt[1] = camTgtTmp[1] + Math.sin(simT * 47.0) * 0.05 * shake;
    camTgt[2] = camTgtTmp[2];
    camera.position.set(camPos[0], camPos[1], camPos[2]);
    camera.fov = fov;
    camera.updateProjectionMatrix();
    camera.up.set(0, 1, 0);
    camera.lookAt(camTgt[0], camTgt[1], camTgt[2]);
    camera.rotateZ((roll * Math.PI) / 180);
  }

  /** 由城市形态 (sx,sy,sz) 向 logo (p.lx,p.ly,p.lz) 螺旋汇聚（e ∈ [0,1]）。 */
  function cylPos(p, sx, sy, sz, e, bulge, out) {
    const se = Math.sin(Math.PI * e);
    const x = lerp(sx, p.lx, e);
    const y = lerp(sy, p.ly, e) + se * bulge * 0.30;
    const z = lerp(sz, p.lz, e);
    const ang = p.spinDir * se * (0.65 + p.seed * 1.0);
    const cs = Math.cos(ang);
    const sn = Math.sin(ang);
    out.x = LOGO_CX + (x - LOGO_CX) * cs - (z - LOGO_CZ) * sn;
    out.y = y;
    out.z = LOGO_CZ + (x - LOGO_CX) * sn + (z - LOGO_CZ) * cs;
  }

  /**
   * 3D 剑体滚转：绕剑长轴（世界系对角线方向 (1,-1,0)/√2）缓慢自转。
   * w 为权重（成剑汇聚渐入、归山渐出），角度由 tt 决定保证 seek() 幂等。
   * 剑脊浮雕随滚转流动，厚度与明暗共同呈现立体剑条；轴向轮廓长度不变，剑形始终可辨。
   */
  const spinTmp = [0, 0, 0];
  function spinBlade(x, y, z, w, tt, out) {
    const ang = w * (0.10 + 0.10 * Math.sin((tt - GATHER_START) * 0.55));
    const dx = x - LOGO_CX;
    const dy = y - LOGO_CY;
    const dz = z - LOGO_CZ;
    const u = (dx - dy) / Math.SQRT2;   // 沿剑轴
    const v = (dx + dy) / Math.SQRT2;   // 垂直剑轴（宽度方向）
    const cs = Math.cos(ang);
    const sn = Math.sin(ang);
    const v2 = v * cs - dz * sn;
    const z2 = v * sn + dz * cs;
    out.x = LOGO_CX + ((u + v2) / Math.SQRT2);
    out.y = LOGO_CY + ((v2 - u) / Math.SQRT2);
    out.z = LOGO_CZ + z2;
  }

  /* ------------------------------ 每帧更新 ----------------------------- */
  const posTmp = [0, 0, 0];
  const igniteFront = (tt) => (tt - IGNITE_START) / IGNITE_SPAN;

  /** 山脊蔓延形态在时刻 tt 的位置与亮度（供沿脊 / 入城 / 归山共用，保证边界连续）。 */
  function ridgeState(p, tt, out) {
    const grow = smoothstep(p.mDelay, p.mDelay + 1.4, tt);
    const gather = smoothstep(4.2, ENTER_CITY, tt);
    // 沿山脊向上聚拢
    const x = lerp(p.fx, p.fx * 0.52, gather) + Math.sin(tt * 0.5 + p.fSeed * 20) * 0.08;
    const y = lerp(p.fy - 2.8 - p.fSeed * 3.5, p.fy + gather * 1.6, grow);
    const z = lerp(p.fz, p.fz * 0.7, gather);
    out.x = x; out.y = y; out.z = z;
    out.alpha = grow * (0.82 + 0.18 * Math.sin(tt * 1.5 + p.fSeed * 40));
    out.size = 0.17 * (0.85 + grow * 0.28);
  }

  /** 基站蔓延形态在时刻 tt 的位置与亮度（粒子在楼群各基站间蔓延铺开，不向中心收成光斑）。 */
  function cityState(p, tt, out) {
    const spread = smoothstep(CITY_SETTLED + p.cDelay, CITY_SETTLED + p.cDelay + 1.8, tt);
    const rad = p.spreadR * spread;
    const spin = tt * 0.22 * p.spinDir + p.spreadAng;
    const x = p.bcx + Math.cos(spin) * rad;
    const y = p.bcy + p.spreadH * spread + Math.sin(tt * 0.9 + p.seed * 20) * 0.25;
    const z = p.bcz + Math.sin(spin) * rad * 0.85;
    out.x = x; out.y = y; out.z = z;
    out.alpha = (0.90 + 0.10 * Math.sin(tt * 1.7 + p.seed * 30)) * (0.65 + 0.35 * spread);
    out.size = p.seed2 < 0.14 ? 0.52 : 0.44;
  }

  /** 单词形态：自基站蔓延态逐字汇聚成 EXCALIBUR，form=1 时精确落位。 */
  function wordState(p, tt, out) {
    const form = smoothstep(WORD_START + p.wDelay, WORD_START + p.wDelay + 1.6, tt);
    cityState(p, tt, out);
    const sx = out.x; const sy = out.y; const sz = out.z;
    // 轻微螺旋收束到单词点，form=1 时 sin(π·1)=0 → 精确落位
    const se = Math.sin(Math.PI * form);
    const ang = p.spinDir * se * 0.55;
    const cs = Math.cos(ang); const sn = Math.sin(ang);
    const dx = lerp(sx, p.wx, form) - WORD_CX;
    const dz = lerp(sz, p.wz, form) - WORD_CZ;
    out.x = WORD_CX + dx * cs - dz * sn;
    out.y = lerp(sy, p.wy, form) + se * (0.6 + p.seed * 0.8);
    out.z = WORD_CZ + dx * sn + dz * cs;
    // 每格多颗粒子：副粒子淡出 + 收敛点尺寸，避免单词笔画过曝糊成光斑
    const twinFade = p.twin ? 1 - form * 0.92 : 1;
    out.alpha = lerp(0.88, 0.62, form) * twinFade;
    out.size = lerp(0.44, 0.135, form) * (p.twin ? 1 - form * 0.35 : 1);
  }

  function updateParticles(tt) {
    const pos = mainCloud.positions;
    const col = mainCloud.colors;
    const siz = mainCloud.sizes;
    const alp = mainCloud.alphas;

    const toCity = smootherstep((tt - ENTER_CITY) / (CITY_SETTLED - ENTER_CITY));
    const gather = smootherstep((tt - GATHER_START) / 2.4);
    const forge = smoothstep(GATHER_START + 2.0, IGNITE_START + IGNITE_SPAN + 0.2, tt);
    const dissolve = smootherstep((tt - DISSOLVE_START) / 4.2);
    const fBand = igniteFront(tt);

    const camX = camPos[0];
    const camY = camPos[1];
    const camZ = camPos[2];

    for (let i = 0; i < N; i += 1) {
      const p = parts[i];
      let x; let y; let z; let r; let g; let b; let size; let alpha;

      ridgeState(p, tt, posTmp);
      const rx = posTmp.x; const ry = posTmp.y; const rz = posTmp.z;
      const rAlpha = posTmp.alpha; const rSize = posTmp.size;

      cityState(p, tt, posTmp);
      const cx = posTmp.x; const cy = posTmp.y; const cz = posTmp.z;
      const cAlpha = posTmp.alpha; const cSize = posTmp.size;

      wordState(p, tt, posTmp);
      const wx = posTmp.x; const wy = posTmp.y; const wz = posTmp.z;
      const wAlpha = posTmp.alpha; const wSize = posTmp.size;

      if (tt < ENTER_CITY) {
        // 01 沿脊蔓延
        x = rx; y = ry; z = rz;
        r = p.cr; g = p.cg; b = p.cb;
        size = rSize; alpha = rAlpha;
      } else if (tt < CITY_SETTLED) {
        // 02 入城：山脊汇聚态 → 基站核心（连续过渡）
        const e = toCity;
        const lift = Math.sin(Math.PI * e) * (2.0 + p.seed * 2.5);
        x = lerp(rx, cx, e); y = lerp(ry, cy, e) + lift; z = lerp(rz, cz, e);
        r = p.cr; g = p.cg; b = p.cb;
        size = lerp(rSize, cSize, e); alpha = lerp(rAlpha, cAlpha, e);
      } else if (tt < WORD_START) {
        // 03 城市基站蔓延
        x = cx; y = cy; z = cz;
        r = p.cr; g = p.cg; b = p.cb;
        size = cSize; alpha = cAlpha;
      } else if (tt < GATHER_START) {
        // 04 拼字：在城市背景下逐字汇聚成 EXCALIBUR
        x = wx; y = wy; z = wz;
        r = p.cr; g = p.cg; b = p.cb;
        size = wSize; alpha = wAlpha;
      } else if (tt < DISSOLVE_START) {
        // 05 成剑：由 EXCALIBUR 单词螺旋汇聚并点亮为 3D 浮雕剑（绕长轴缓慢滚转）
        const bulge = 2.2 + p.seed * 3.0;
        cylPos(p, p.wx, p.wy, p.wz, gather, bulge, posTmp);
        spinBlade(posTmp.x, posTmp.y, posTmp.z, gather, tt, posTmp);
        x = posTmp.x; y = posTmp.y; z = posTmp.z;
        const band = fBand >= -0.05 && fBand <= 1.05
          ? Math.exp(-Math.pow((p.order - fBand) * 9, 2))
          : 0;
        const hot = band * 0.35 * (1 - smoothstep(IGNITE_START + IGNITE_SPAN, IGNITE_START + IGNITE_SPAN + 0.8, tt));
        r = lerp(lerp(p.cr, p.lr, forge), pal.hot[0], Math.min(1, hot));
        g = lerp(lerp(p.cg, p.lg, forge), pal.hot[1], Math.min(1, hot));
        b = lerp(lerp(p.cb, p.lb, forge), pal.hot[2], Math.min(1, hot));
        // 3D 浮雕双粒子：正面层为主、背面层（twin）保留并压暗，滚转中显出厚度
        const twinFade = p.twin ? 1 - forge * 0.30 : 1;
        size = lerp(0.135, 0.168, gather) * (1 + band * 0.30) * (p.twin ? 1 - forge * 0.20 : 1);
        alpha = (lerp(0.62, 0.90, forge) + band * 0.03) * twinFade;
      } else {
        // 06 归山：3D 剑滚转渐出 → 山脊起始态（与成剑末态连续）
        const e = dissolve;
        spinBlade(p.lx, p.ly, p.lz, 1 - smoothstep(0.0, 1.0, e), tt, spinTmp);
        const sx = lerp(spinTmp.x, p.fx, e);
        const sy = lerp(spinTmp.y, p.fy - 2.8 - p.fSeed * 3.5, e);
        const sz = lerp(spinTmp.z, p.fz, e);
        const se = Math.sin(Math.PI * e);
        x = sx + Math.cos(p.spinDir * se * 1.4) * se * 0.4;
        y = sy + se * (1.5 + p.seed * 2.0);
        z = sz + Math.sin(p.spinDir * se * 1.4) * se * 0.4;
        r = lerp(p.lr, p.cr, e);
        g = lerp(p.lg, p.cg, e);
        b = lerp(p.lb, p.cb, e);
        const twinRecover = p.twin ? 0.70 + 0.30 * smoothstep(0.0, 0.35, e) : 1;
        size = lerp(0.168, rSize, e) * (p.twin ? 1 - (1 - e) * 0.20 : 1);
        alpha = lerp(0.90, 0, smoothstep(0.72, 1.0, e)) * twinRecover;
      }

      const ddx = x - camX;
      const ddy = y - camY;
      const ddz = z - camZ;
      alpha *= smoothstep(1.6, 4.5, Math.sqrt(ddx * ddx + ddy * ddy + ddz * ddz));
      alpha = clamp(alpha, 0, 1);

      pos[i * 3] = x; pos[i * 3 + 1] = y; pos[i * 3 + 2] = z;
      col[i * 3] = r; col[i * 3 + 1] = g; col[i * 3 + 2] = b;
      siz[i] = size; alp[i] = alpha;
    }
    mainCloud.flush();
  }

  /** 背景线条淡入淡出（静态背景，仅改 uOpacity）。 */
  function updateBackground(tt) {
    // 群山：0–6.5 全显；6.5–8.6 淡出；23.5–27.0 淡入复原
    let mOp = 1;
    if (tt >= ENTER_CITY && tt < 8.6) mOp = 1 - smoothstep(ENTER_CITY, 8.6, tt);
    else if (tt >= 8.6 && tt < 23.5) mOp = 0;
    else if (tt >= 23.5) mOp = smoothstep(23.5, 27.0, tt);
    // 城市：7.4–10.2 淡入；14.6–16.6 降至柔和亮度以突出 EXCALIBUR 单词；成剑/定帧保留城市线条；归山淡出
    const FORGE_BG = 0.42;
    let cOp = 0;
    if (tt >= 7.4 && tt < 10.2) cOp = smoothstep(7.4, 10.2, tt);
    else if (tt >= 10.2 && tt < 14.6) cOp = 1;
    else if (tt >= 14.6 && tt < 16.6) cOp = lerp(1, FORGE_BG, smoothstep(14.6, 16.6, tt));
    else if (tt >= 16.6 && tt < DISSOLVE_START) cOp = FORGE_BG;
    else if (tt >= DISSOLVE_START && tt < 24.0) cOp = FORGE_BG * (1 - smoothstep(DISSOLVE_START, 24.0, tt));
    mountainMat.uniforms.uOpacity.value = mOp;
    cityMat.uniforms.uOpacity.value = cOp;
  }

  function refreshAll(tt) {
    applyCamera(tt);
    updateBackground(tt);
    updateParticles(tt);
  }

  /* ------------------------------- 单步推进 ---------------------------- */
  function step(dt) {
    speed += (speedTarget - speed) * (1 - Math.exp(-dt / 0.5));
    simT += dt * speed;
    keyPulse *= Math.exp(-dt * 4.2);
    errorPulse *= Math.exp(-dt * 2.4);
    successPulse *= Math.exp(-dt * 2.8);
    flash *= Math.exp(-dt * 4.6);
    if (keyPulse < 0.001) keyPulse = 0;
    if (errorPulse < 0.001) errorPulse = 0;
    if (successPulse < 0.001) successPulse = 0;
    if (flash < 0.002) flash = 0;

    const tt = ((simT % LOOP) + LOOP) % LOOP;
    refreshAll(tt);

    const fovScale = viewH / (2 * Math.tan((camera.fov * Math.PI) / 360));
    for (const m of pointMaterials) {
      m.uniforms.uFovScale.value = fovScale;
      m.uniforms.uPixelRatio.value = pixelRatio;
    }

    const cu = compositePass.uniforms;
    cu.uFlash.value = clamp(flash, 0, 1);
    cu.uFlashColor.value.setRGB(flashColor[0], flashColor[1], flashColor[2]);
    cu.uTime.value = simT;

    let idx = ACTS.length - 1;
    for (let k = 0; k < ACTS.length; k += 1) {
      if (tt >= ACTS[k].start && tt < ACTS[k].end) {
        idx = k;
        break;
      }
    }
    if (idx !== stageIndex) {
      stageIndex = idx;
      if (typeof options.onStage === 'function') {
        try {
          options.onStage(idx, ACTS[idx].name);
        } catch (err) {
          /* ignore */
        }
      }
    }
    tickClock += dt;
    if (tickClock >= 0.08) {
      tickClock = 0;
      if (typeof options.onTick === 'function') {
        try {
          options.onTick(tt, LOOP);
        } catch (err) {
          /* ignore */
        }
      }
    }
  }

  /* ------------------------------- 渲染循环 ---------------------------- */
  let raf = 0;
  let lastNow = 0;
  let onScreen = true;
  let disposed = false;
  let viewW = 1;
  let viewH = 1;
  let pixelRatio = 1;

  function frame(now) {
    raf = 0;
    if (disposed) return;
    const dt = Math.min(0.05, Math.max(0.001, (now - lastNow) / 1000));
    lastNow = now;
    if (onScreen && !document.hidden) {
      if (!paused) step(dt);
      renderFrame();
    }
    schedule();
  }

  function schedule() {
    if (disposed || reducedMotion || raf) return;
    raf = requestAnimationFrame(frame);
  }

  /* ------------------------------- 尺寸适配 ---------------------------- */
  function resize() {
    const rect = stage.getBoundingClientRect();
    viewW = Math.max(1, Math.round(rect.width));
    viewH = Math.max(1, Math.round(rect.height));
    pixelRatio = Math.min(window.devicePixelRatio || 1, 1.75, Math.sqrt(2.4e6 / (viewW * viewH)));
    renderer.setPixelRatio(pixelRatio);
    renderer.setSize(viewW, viewH, false);
    camera.aspect = viewW / viewH;
    camera.updateProjectionMatrix();
    buildRTs(viewW, viewH, pixelRatio);
    compositePass.uniforms.uAspect.value = viewW / viewH;
    if (reducedMotion || paused) {
      refreshAll(((simT % LOOP) + LOOP) % LOOP);
      renderFrame();
    }
  }

  /* ------------------------------- 事件接线 ---------------------------- */
  let resizeRaf = 0;
  const onResize = () => {
    if (resizeRaf) return;
    resizeRaf = requestAnimationFrame(() => {
      resizeRaf = 0;
      if (!disposed) resize();
    });
  };
  window.addEventListener('resize', onResize, { passive: true });

  let observer = null;
  if (typeof IntersectionObserver !== 'undefined') {
    observer = new IntersectionObserver(
      (entries) => { onScreen = entries.some((entry) => entry.isIntersecting); },
      { threshold: 0.01 }
    );
    observer.observe(stage);
  }

  const onContextLost = (event) => {
    event.preventDefault();
    disposed = true;
    if (raf) cancelAnimationFrame(raf);
    raf = 0;
    if (typeof options.onLost === 'function') {
      try {
        options.onLost();
      } catch (err) {
        /* ignore */
      }
    }
  };
  canvas.addEventListener('webglcontextlost', onContextLost);

  /* ------------------------------- 初始化 ------------------------------ */
  applyTheme(theme);
  resize();
  {
    refreshAll(((simT % LOOP) + LOOP) % LOOP);
    renderFrame();
  }
  if (!reducedMotion) {
    lastNow = performance.now();
    schedule();
  }

  /* ------------------------------- 控制器 ------------------------------ */
  const controller = {
    setTheme(next) {
      if (disposed) return;
      applyTheme(next);
      if (reducedMotion || paused) {
        refreshAll(((simT % LOOP) + LOOP) % LOOP);
        renderFrame();
      }
    },
    setMood(mood) {
      speedTarget = mood === 'focus' ? 0.55 : mood === 'busy' ? 1.35 : 1.0;
    },
    pulse(kind) {
      if (disposed) return;
      const tt = ((simT % LOOP) + LOOP) % LOOP;
      if (kind === 'key') {
        keyPulse = Math.min(1, keyPulse + 0.7);
      } else if (kind === 'error') {
        errorPulse = 1;
        flash = 0.36;
        flashColor = [1.0, 0.22, 0.2];
      } else if (kind === 'success') {
        successPulse = 1;
        flash = 0.42;
        flashColor = pal.hot;
      }
      if (reducedMotion || paused) {
        refreshAll(tt);
        renderFrame();
      }
    },
    seek(seconds) {
      if (disposed) return;
      paused = true;
      simT = ((seconds % LOOP) + LOOP) % LOOP;
      const tt = ((simT % LOOP) + LOOP) % LOOP;
      step(0);
      refreshAll(tt);
      if (typeof options.onTick === 'function') {
        try {
          options.onTick(tt, LOOP);
        } catch (err) {
          /* ignore */
        }
      }
      renderFrame();
    },
    pause() { paused = true; },
    resume() { paused = false; lastNow = performance.now(); },
    get time() { return ((simT % LOOP) + LOOP) % LOOP; },
    get duration() { return LOOP; },
    get acts() { return ACTS; },
    debugShow(only) {
      mainCloud.points.visible = only === 'all' || only === 'main';
      mountainBg.lines.visible = only === 'all' || only === 'mountain';
      cityBg.lines.visible = only === 'all' || only === 'city';
      refreshAll(((simT % LOOP) + LOOP) % LOOP);
      renderFrame();
    },
    debug() {
      return {
        counts: {
          main: mainCloud.count,
          mountainBg: mountainBg.count,
          cityBg: cityBg.count,
          beacons: beacons.length,
        },
        cam: camPos.map((v) => Math.round(v * 100) / 100),
      };
    },
    resize,
    dispose() {
      if (disposed) return;
      disposed = true;
      if (raf) cancelAnimationFrame(raf);
      if (resizeRaf) cancelAnimationFrame(resizeRaf);
      raf = 0;
      window.removeEventListener('resize', onResize);
      if (observer) observer.disconnect();
      canvas.removeEventListener('webglcontextlost', onContextLost);
      mainCloud.geometry.dispose();
      mainCloud.material.dispose();
      mountainBg.geometry.dispose();
      cityBg.geometry.dispose();
      for (const m of lineMaterials) m.dispose();
      compositePass.dispose();
      quadGeo.dispose();
      if (sceneRT) sceneRT.dispose();
      renderer.dispose();
    },
  };

  return controller;
}
