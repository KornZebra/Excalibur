/* ============================================================================
 * login-logo-data.js — 湖中剑像素 logo（32×32）的色彩分区网格
 * ----------------------------------------------------------------------------
 * 数据来源：web/logo.png（32×32 像素剑：剑尖在左上、剑柄在右下）。
 * 每个字符代表一个不透明像素的色彩类别（'.' = 透明）：
 *   k 深靛刃身   s 钢灰     w 浅灰     W 纯白高光
 *   B 钴蓝       C 青蓝     R 朱红     O 橙     Y 金     G 翠绿     P 紫
 * 登录页粒子场景据此生成「成剑」阶段的目标点阵与配色，不依赖运行时读取图片。
 * ========================================================================== */

export const LOGO_SIZE = 32;

/** 32 行 × 32 列；行序自上而下，列序自左向右。 */
export const LOGO_GRID = [
  'BBssB...........................',
  'BCWWRBB.........................',
  'BWWWWWWss.......................',
  'BWWWCCRRRss.....................',
  'BCWCCBRRRRWs....................',
  '.BWCBBkkkBRRss..................',
  '.BWCBkkkkkBBRWss................',
  '..BCBkkkskkBBBRWB...............',
  '..BWCkksksRskBBBCB..............',
  '...BWBkksRWRsksBBCB.............',
  '...BWYskssRkkkkksBCBk...........',
  '....BWBskskkkkkkkskWWk..........',
  '.....RYsskkkkkkkkkskBGk.........',
  '.....RWBkskkkkkkkkkkkBGk........',
  '......RYsksCkkkkkkYkkkssk.......',
  '......RYBsCWCkkkkYWYksYsYR......',
  '.......RYssCskkkkkYkkkYssYR.....',
  '........RYBskskkkkkkkkYkksYs....',
  '.........BCBkkkkkkkkkkWkkksYs...',
  '..........BCskkkkkkkYOWRWkssBs..',
  '..........BCBskkkkkWOYWYYWkBWss.',
  '...........BCkskkkkCYWWWORRsWWs.',
  '............kskCCCWWWWWWWWRRRWs.',
  '.............kssskkBCWWWGRRksss.',
  '..............kGsskWBGWGGkk.....',
  '...............kGkkkCCGskkkk....',
  '................kGskksGskkskk...',
  '.................sGBskGk.kkssk..',
  '..................sWWBGs..ksssk.',
  '...................sWWWs...kBWWs',
  '....................ssss....sWWs',
  '.............................sss',
];

/** 各类别在深/浅主题下的粒子配色（sRGB，0..1）。 */
export const LOGO_PALETTE = {
  dark: {
    k: [0.18, 0.24, 0.56],
    s: [0.46, 0.54, 0.80],
    w: [0.66, 0.72, 0.86],
    W: [0.98, 0.99, 1.00],
    B: [0.24, 0.50, 1.00],
    C: [0.26, 0.86, 1.00],
    R: [1.00, 0.22, 0.18],
    O: [1.00, 0.46, 0.16],
    Y: [1.00, 0.84, 0.36],
    G: [0.40, 0.92, 0.40],
    P: [0.72, 0.50, 1.00],
  },
  light: {
    k: [0.10, 0.15, 0.30],
    s: [0.26, 0.33, 0.46],
    w: [0.36, 0.42, 0.52],
    W: [0.10, 0.16, 0.28],
    B: [0.10, 0.32, 0.78],
    C: [0.05, 0.55, 0.72],
    R: [0.80, 0.16, 0.16],
    O: [0.84, 0.36, 0.08],
    Y: [0.82, 0.58, 0.08],
    G: [0.20, 0.60, 0.26],
    P: [0.48, 0.28, 0.78],
  },
};

/* ============================================================================
 * 逐像素精确 RGB（高还原度成剑）
 * ----------------------------------------------------------------------------
 * 从 web/logo.png 的 472 个不透明像素按 LOGO_GRID 行优先顺序直接提取，
 * 每像素 6 位 hex（RRGGBB），共 472 × 6 = 2832 字符。成剑阶段据此以原图精确
 * 色彩落位，而非 9 类近似色分类，保证最终 logo 还原度 ≥ 90%。
 * ========================================================================== */
export const LOGO_RGB_HEX = [
  '124e89124e896f1d366f1d36124e89124e892ce8f5fffffffffffff49e99124e89124e89124e89ffffffffffffffffff',
  'ffffffffffffffffff6f1d366f1d36124e89ffffffffffffffffff2ce8f52ce8f5f49e99f49e99f49e996f1d366f1d36',
  '124e892ce8f5ffffff2ce8f52ce8f50095e9f6757af6757af49e99f49e99ffffff6f1d36124e89ffffff2ce8f50095e9',
  '124e89262b44262b44262b44124e89f6757af49e996f1d366f1d36124e89ffffff2ce8f5124e89262b44181425181425',
  '262b44262b44124e89124e89f49e99ffffff6f1d366f1d36124e892ce8f5124e89262b44181425262b443a4466262b44',
  '262b44124e89124e890095e9f49e99ffffff124e89124e89ffffff2ce8f5262b44262b443a4466262b443a4466f49e99',
  '3a4466262b44124e89124e890095e92ce8f5124e89124e89ffffff124e89262b44262b443a4466f49e99fffffff49e99',
  '3a4466262b443a4466124e890095e92ce8f5124e89124e89fffffffee7613a4466262b443a44663a4466f49e99262b44',
  '181425262b44262b44262b443a4466124e892ce8f5124e89193c3e124e89ffffff124e893a4466262b443a4466262b44',
  '181425262b44181425262b44181425262b443a4466262b44ffffffffffff193c3ebe4a2ffee7613a44663a4466262b44',
  '181425262b44181425181425181425262b44181425262b443a4466262b44124e8963c74d193c3ebe4a2fffffff124e89',
  '262b443a4466262b44181425262b44181425181425181425262b44262b44262b44181425262b44124e8963c74d193c3e',
  'be4a2ffee7613a4466262b443a44662ce8f5262b44262b44181425262b44262b44262b44fee761262b44181425262b44',
  '3a44663e8948193c3ebe4a2ffee761124e893a44662ce8f5ffffff2ce8f5262b44262b44181425262b44fee761ffffff',
  'fee761262b443a4466fee7615a6988fee761be4a2fbe4a2ffee7613a44663a44662ce8f53a4466262b44181425262b44',
  '181425262b44fee761262b44181425181425fee7613a44665a6988fee761be4a2fbe4a2ffee761124e893a4466262b44',
  '3a4466262b44181425181425181425262b44181425181425181425fee761181425262b443a4466fee761743f39124e89',
  '2ce8f5124e89262b44262b44181425181425181425181425181425181425181425181425ffffff181425181425262b44',
  '3a4466fee7613a4466124e892ce8f53a4466262b44262b44181425181425181425181425181425fee761feae34ffffff',
  'f49e99ffffff1814253a44665a69888b9bb43a4466124e892ce8f5124e893a4466181425262b44181425181425181425',
  'fffffffeae34fee761fffffffee761fee761ffffff1814258b9bb4c0cbdc5a69883a4466124e892ce8f5262b443a4466',
  '262b44262b441814251814252ce8f5fee761fffffffffffffffffffeae34f49e99f49e993a4466c0cbdcffffff3a4466',
  '193c3e3e8948262b442ce8f52ce8f52ce8f5ffffffffffffffffffffffffffffffffffffffffffffffffe43b44f49e99',
  'f49e99ffffff3a4466193c3e3e89483a44663a4466262b441814250095e92ce8f5ffffffffffffffffff63c74de43b44',
  '9e28351814253a44663a44663a4466193c3e63c74d3a44663a4466181425ffffff0095e963c74dffffff63c74d63c74d',
  '181425181425193c3e63c74d262b44262b441814252ce8f52ce8f563c74d3e8948181425181425262b44181425193c3e',
  '63c74d3a4466262b441814253e894863c74d3e8948181425262b443a4466262b441814253a446663c74d8b9bb45a6988',
  '18142563c74d181425181425262b445a69883a44661814253a4466c0cbdcc0cbdc8b9bb463c74d3a44661814253a4466',
  '5a69885a69881814253a4466c0cbdcffffffffffff3a44661814258b9bb4c0cbdcffffff3a44663a44663a44663a4466',
  '3a44663a4466ffffffffffff3a44663a44663a44663a4466',
].join("");

/** 返回第 index 个不透明像素的精确 sRGB（0..1），与 LOGO_GRID 行优先序一一对应。 */
export function logoPixelRGB(index) {
  const o = index * 6;
  return [
    parseInt(LOGO_RGB_HEX.slice(o, o + 2), 16) / 255,
    parseInt(LOGO_RGB_HEX.slice(o + 2, o + 4), 16) / 255,
    parseInt(LOGO_RGB_HEX.slice(o + 4, o + 6), 16) / 255,
  ];
}
