// 原生 SVG 绘图原语。零依赖，不走 CDN。
//
// 移动端的根本做法：**按容器真实像素宽绘制**，而不是给 SVG 设 min-width
// 再让容器横向滚。gold-basis-monitor 的页面就是后者（svg{min-width:560px}
// 配 overflow-x:auto），结果 375px 的手机上图被撑到 560px，只能拖着看。
// 这里读 getBoundingClientRect().width 作为 viewBox 宽度，所有坐标都是真实 px，
// 字号不随缩放变形；窄屏另外降低刻度密度。

// 容器宽度量不到（隐藏 tab、display:none 祖先、首帧未布局）时，
// 若照常按 fallback 宽度画图，CSS 的 width:100% 会把整张图连同字号一起拉伸，
// 坐标轴文字会变成巨大的一坨。宁可先不画，等 ResizeObserver 拿到真实宽度再画。
const MIN_DRAWABLE_W = 200;

function measure(host) {
  const w = host.getBoundingClientRect().width || host.clientWidth || 0;
  return Math.round(w);
}

export function layout(w) {
  const narrow = w < 480;
  return {
    W: Math.max(240, w),
    H: narrow ? 178 : 232,
    ML: narrow ? 36 : 48,
    MR: narrow ? 8 : 12,
    MT: 10,
    MB: narrow ? 26 : 30,
    xTicks: narrow ? 3 : 6,
    yTicks: narrow ? 4 : 5,
    fs: narrow ? 9.5 : 10.5,
    narrow,
  };
}

const esc = (s) => String(s).replace(/[&<>"]/g, (c) =>
  ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

function niceTicks(lo, hi, n) {
  if (!isFinite(lo) || !isFinite(hi)) return [];
  if (lo === hi) { lo -= 1; hi += 1; }
  const raw = (hi - lo) / Math.max(1, n);
  const mag = Math.pow(10, Math.floor(Math.log10(raw)));
  const norm = raw / mag;
  const step = (norm <= 1 ? 1 : norm <= 2 ? 2 : norm <= 5 ? 5 : 10) * mag;
  const out = [];
  for (let v = Math.ceil(lo / step) * step; v <= hi + step * 1e-9; v += step) out.push(v);
  return out;
}

// 全站时间一律按香港时间显示。regime 底纹、锚点、14:30 交接都是服务端
// 按 HKT 算好的；若这里用浏览器本地时区，非 HKT 用户看到的底纹和轴标签会错位。
export const HKT_TZ = 'Asia/Hong_Kong';
const _fmt = (opts) => new Intl.DateTimeFormat('zh-CN',
  { timeZone: HKT_TZ, hour12: false, ...opts });
const _hm = _fmt({ hour: '2-digit', minute: '2-digit' });
const _md = _fmt({ month: '2-digit', day: '2-digit' });
const _full = _fmt({ year: 'numeric', month: '2-digit', day: '2-digit',
                     hour: '2-digit', minute: '2-digit', second: '2-digit' });

export function fmtHKT(ts, kind) {
  const d = new Date(ts * 1000);
  if (kind === 'md') return _md.format(d);
  if (kind === 'full') return _full.format(d);
  return _hm.format(d);
}

function fmtTime(ts, spanSec) {
  // 跨度超过 2 天时给日期，否则给时分。X 轴必须按真实时间映射而不是索引——
  // 采样频率变化或有采集缺口时，索引等距会把时间轴压扭。
  return fmtHKT(ts, spanSec > 2 * 86400 ? 'md' : 'hm');
}

// 时段底纹配色：hk_solo 是正股收盘后 7709 独自裸奔的 1.5 小时
const REGIME_SHADE = {
  hk_solo: 'var(--shade-solo)',
  pre_hk: 'var(--shade-pre)',
  hk_lunch: 'var(--shade-lunch)',
};

/**
 * cfg = {
 *   t: number[]                      unix 秒
 *   series: [{label, color, data: (number|null)[], dashed?}]
 *   band?: {lo, hi, label}           水平成本带
 *   regime?: string[]                逐点时段标签，用于竖向底纹
 *   spans?: [{origin, from, to}]     数据来源区间；origin 以 yahoo 开头的画虚线
 *   dec?: number                     Y 轴小数位
 *   unit?: string
 *   zero?: boolean                   是否强制包含 0 线
 * }
 */
export function drawLine(host, cfg) {
  const width = measure(host);
  if (width < MIN_DRAWABLE_W) { host.dataset.pending = '1'; return; }
  delete host.dataset.pending;
  const L = layout(width);
  const { t, series } = cfg;
  host.innerHTML = '';
  if (!t || !t.length) {
    host.innerHTML = '<div class="empty">暂无数据</div>';
    return;
  }

  const PW = L.W - L.ML - L.MR;
  const PH = L.H - L.MT - L.MB;
  const t0 = t[0], t1 = t[t.length - 1];
  const tspan = Math.max(1, t1 - t0);
  const X = (ts) => L.ML + (ts - t0) / tspan * PW;

  let lo = Infinity, hi = -Infinity;
  for (const s of series) {
    for (const v of s.data) {
      if (v == null || !isFinite(v)) continue;
      if (v < lo) lo = v;
      if (v > hi) hi = v;
    }
  }
  if (cfg.band) { lo = Math.min(lo, cfg.band.lo); hi = Math.max(hi, cfg.band.hi); }
  if (cfg.zero) { lo = Math.min(lo, 0); hi = Math.max(hi, 0); }
  if (!isFinite(lo) || !isFinite(hi)) {
    host.innerHTML = '<div class="empty">暂无数据</div>';
    return;
  }
  const pad = (hi - lo) * 0.08 || 1;
  lo -= pad; hi += pad;
  const Y = (v) => L.MT + (hi - v) / (hi - lo) * PH;

  const g = [];

  // 时段底纹：逐点扫描出连续区间
  if (cfg.regime && cfg.regime.length === t.length) {
    let i = 0;
    while (i < t.length) {
      const r = cfg.regime[i];
      let j = i;
      while (j + 1 < t.length && cfg.regime[j + 1] === r) j++;
      if (REGIME_SHADE[r]) {
        const x0 = X(t[i]), x1 = X(t[j]);
        if (x1 - x0 > 0.5) {
          g.push(`<rect x="${x0.toFixed(1)}" y="${L.MT}" width="${(x1 - x0).toFixed(1)}"`
            + ` height="${PH}" fill="${REGIME_SHADE[r]}"/>`);
        }
      }
      i = j + 1;
    }
  }

  // 成本带
  if (cfg.band) {
    const yTop = Y(cfg.band.hi), yBot = Y(cfg.band.lo);
    g.push(`<rect x="${L.ML}" y="${yTop.toFixed(1)}" width="${PW}"`
      + ` height="${Math.max(0, yBot - yTop).toFixed(1)}" fill="var(--band)"/>`);
    for (const v of [cfg.band.lo, cfg.band.hi]) {
      g.push(`<line x1="${L.ML}" y1="${Y(v).toFixed(1)}" x2="${L.ML + PW}"`
        + ` y2="${Y(v).toFixed(1)}" stroke="var(--band-line)" stroke-width="1"`
        + ` stroke-dasharray="3 3"/>`);
    }
  }

  // Y 轴
  for (const v of niceTicks(lo, hi, L.yTicks)) {
    const y = Y(v);
    if (y < L.MT - 1 || y > L.MT + PH + 1) continue;
    const isZero = Math.abs(v) < 1e-9;
    g.push(`<line x1="${L.ML}" y1="${y.toFixed(1)}" x2="${L.ML + PW}" y2="${y.toFixed(1)}"`
      + ` stroke="${isZero ? 'var(--axis-zero)' : 'var(--grid)'}" stroke-width="1"/>`);
    g.push(`<text x="${L.ML - 6}" y="${(y + 3.5).toFixed(1)}" text-anchor="end"`
      + ` font-size="${L.fs}" fill="var(--dim)">${v.toFixed(cfg.dec ?? 0)}</text>`);
  }

  // X 轴：真实时间映射
  const nx = L.xTicks;
  for (let i = 0; i <= nx; i++) {
    const ts = t0 + tspan * i / nx;
    const x = X(ts);
    g.push(`<text x="${x.toFixed(1)}" y="${L.H - 9}" text-anchor="${
      i === 0 ? 'start' : i === nx ? 'end' : 'middle'}" font-size="${L.fs}"`
      + ` fill="var(--dim)">${fmtTime(ts, tspan)}</text>`);
  }

  // 逐点标出是否为回补数据。回补是 Yahoo 1 分钟成交收盘、自采是富途 10 秒
  // 盘口中价，分辨率与价格类型都不同，必须在图上可分辨，不能只写在说明里。
  const isBackfill = new Array(t.length).fill(false);
  if (cfg.spans && cfg.spans.length) {
    for (const sp of cfg.spans) {
      if (!sp.origin || !sp.origin.startsWith('yahoo')) continue;
      for (let i = 0; i < t.length; i++) {
        if (t[i] >= sp.from && t[i] <= sp.to) isBackfill[i] = true;
      }
    }
  }

  // 曲线：null 断线不连；来源切换处断开另起一段，回补段画虚线
  for (const s of series) {
    let d = '', pen = false, mode = null;
    // 必须同时重置 mode：否则 null 缺口之后紧跟来源切换时，
    // 会走进"先连到当前点"的分支而 d 还是空串，拼出以 L 开头的 path。
    // SVG 规范要求 path 必须以 moveto 开头，整条 path 会不渲染。
    const flush = () => {
      if (d) {
        g.push(`<path d="${d}" fill="none" stroke="${s.color}" stroke-width="1.6"`
          + ` stroke-linejoin="round" stroke-linecap="round"`
          + (mode || s.dashed ? ' stroke-dasharray="4 3"' : '')
          + (mode ? ' opacity="0.85"' : '') + '/>');
      }
      d = '';
      mode = null;
    };
    for (let i = 0; i < t.length; i++) {
      const v = s.data[i];
      if (v == null || !isFinite(v)) { flush(); pen = false; continue; }
      if (pen && mode !== null && isBackfill[i] !== mode) {
        // 来源切换：先把上一段连到当前点，保证曲线不断口，再起新段
        d += `L${X(t[i]).toFixed(1)},${Y(v).toFixed(1)}`;
        flush();
        pen = false;
      }
      mode = isBackfill[i];
      d += `${pen ? 'L' : 'M'}${X(t[i]).toFixed(1)},${Y(v).toFixed(1)}`;
      pen = true;
    }
    flush();
  }

  g.push(`<line class="cursor" x1="0" y1="${L.MT}" x2="0" y2="${L.MT + PH}"`
    + ` stroke="var(--dim)" stroke-width="1" opacity="0"/>`);

  host.innerHTML =
    `<svg viewBox="0 0 ${L.W} ${L.H}" width="${L.W}" height="${L.H}"`
    + ` preserveAspectRatio="xMidYMid meet" role="img">${g.join('')}</svg>`;

  bindTooltip(host, { t, series, X, L, PW, PH, dec: cfg.dec ?? 1, unit: cfg.unit || '' });
}

// Pointer Events 一套代码同时覆盖鼠标与触屏。
// gold-basis-monitor 的页面用 mousemove，手机上完全不触发。
function bindTooltip(host, ctx) {
  const svg = host.querySelector('svg');
  if (!svg) return;
  const cursor = svg.querySelector('.cursor');
  let tip = host.querySelector('.tip');
  if (!tip) {
    tip = document.createElement('div');
    tip.className = 'tip';
    host.appendChild(tip);
  }
  let hideTimer = null;

  const show = (ev) => {
    const r = svg.getBoundingClientRect();
    const px = (ev.clientX - r.left) / r.width * ctx.L.W;
    let best = 0, bestD = Infinity;
    for (let i = 0; i < ctx.t.length; i++) {
      const d = Math.abs(ctx.X(ctx.t[i]) - px);
      if (d < bestD) { bestD = d; best = i; }
    }
    const x = ctx.X(ctx.t[best]);
    cursor.setAttribute('x1', x); cursor.setAttribute('x2', x);
    cursor.setAttribute('opacity', '0.5');

    let html = `<div class="tt">${fmtHKT(ctx.t[best], 'full')} HKT</div>`;
    for (const s of ctx.series) {
      const v = s.data[best];
      html += `<div class="tr"><i style="background:${s.color}"></i>${esc(s.label)}`
        + `<b>${v == null || !isFinite(v) ? '—' : v.toFixed(ctx.dec) + ctx.unit}</b></div>`;
    }
    tip.innerHTML = html;
    tip.style.opacity = '1';
    const hostW = host.getBoundingClientRect().width;
    const tw = tip.offsetWidth || 150;
    // 贴边时翻到另一侧，窄屏尤其重要
    let left = (x / ctx.L.W) * hostW + 12;
    if (left + tw > hostW - 4) left = (x / ctx.L.W) * hostW - tw - 12;
    tip.style.left = Math.max(4, left) + 'px';
    tip.style.top = '6px';
  };

  const hide = () => {
    tip.style.opacity = '0';
    cursor.setAttribute('opacity', '0');
  };

  svg.addEventListener('pointerdown', (e) => {
    clearTimeout(hideTimer); show(e);
  });
  svg.addEventListener('pointermove', (e) => {
    // 触屏上只在按住时跟随，避免误触；鼠标则始终跟随
    if (e.pointerType === 'touch' && e.buttons === 0) return;
    clearTimeout(hideTimer); show(e);
  });
  // 触屏上 pointerup 之后规范要求立即派发 pointerleave（touch pointer 被销毁），
  // 所以 leave 里不能无条件 hide，否则抬手就消失，2.5 秒延时根本没机会生效。
  svg.addEventListener('pointerleave', (e) => {
    if (e.pointerType === 'touch') return;
    hide();
  });
  svg.addEventListener('pointerup', (e) => {
    if (e.pointerType === 'touch') hideTimer = setTimeout(hide, 2500);
  });
  svg.addEventListener('pointercancel', hide);
}

/** 散点图：裸奔段漂移 vs 次日韩国跳空，含 OLS 回归线。 */
export function drawScatter(host, cfg) {
  const width = measure(host);
  if (width < MIN_DRAWABLE_W) { host.dataset.pending = '1'; return; }
  delete host.dataset.pending;
  const L = layout(width);
  const pts = (cfg.points || []).filter((p) => p.x != null && p.y != null);
  host.innerHTML = '';
  if (!pts.length) {
    host.innerHTML = '<div class="empty">暂无成对样本</div>';
    return;
  }
  const PW = L.W - L.ML - L.MR;
  const PH = L.H - L.MT - L.MB;
  const xs = pts.map((p) => p.x), ys = pts.map((p) => p.y);
  let xlo = Math.min(...xs, 0), xhi = Math.max(...xs, 0);
  let ylo = Math.min(...ys, 0), yhi = Math.max(...ys, 0);
  const xp = (xhi - xlo) * 0.12 || 1, yp = (yhi - ylo) * 0.12 || 1;
  xlo -= xp; xhi += xp; ylo -= yp; yhi += yp;
  const X = (v) => L.ML + (v - xlo) / (xhi - xlo) * PW;
  const Y = (v) => L.MT + (yhi - v) / (yhi - ylo) * PH;

  const g = [];
  for (const v of niceTicks(ylo, yhi, L.yTicks)) {
    const y = Y(v);
    if (y < L.MT - 1 || y > L.MT + PH + 1) continue;
    g.push(`<line x1="${L.ML}" y1="${y.toFixed(1)}" x2="${L.ML + PW}" y2="${y.toFixed(1)}"`
      + ` stroke="${Math.abs(v) < 1e-9 ? 'var(--axis-zero)' : 'var(--grid)'}" stroke-width="1"/>`);
    g.push(`<text x="${L.ML - 6}" y="${(y + 3.5).toFixed(1)}" text-anchor="end"`
      + ` font-size="${L.fs}" fill="var(--dim)">${v.toFixed(0)}</text>`);
  }
  for (const v of niceTicks(xlo, xhi, L.xTicks)) {
    const x = X(v);
    if (x < L.ML - 1 || x > L.ML + PW + 1) continue;
    if (Math.abs(v) < 1e-9) {
      g.push(`<line x1="${x.toFixed(1)}" y1="${L.MT}" x2="${x.toFixed(1)}"`
        + ` y2="${L.MT + PH}" stroke="var(--axis-zero)" stroke-width="1"/>`);
    }
    g.push(`<text x="${x.toFixed(1)}" y="${L.H - 9}" text-anchor="middle"`
      + ` font-size="${L.fs}" fill="var(--dim)">${v.toFixed(0)}</text>`);
  }

  // OLS 回归线：只有 3 个点以上才画，否则是自欺欺人
  if (pts.length >= 3) {
    const n = pts.length;
    const mx = xs.reduce((a, b) => a + b, 0) / n;
    const my = ys.reduce((a, b) => a + b, 0) / n;
    let sxy = 0, sxx = 0;
    for (let i = 0; i < n; i++) { sxy += (xs[i] - mx) * (ys[i] - my); sxx += (xs[i] - mx) ** 2; }
    if (sxx > 0) {
      const b = sxy / sxx, a = my - b * mx;
      g.push(`<line x1="${X(xlo).toFixed(1)}" y1="${Y(a + b * xlo).toFixed(1)}"`
        + ` x2="${X(xhi).toFixed(1)}" y2="${Y(a + b * xhi).toFixed(1)}"`
        + ` stroke="var(--accent)" stroke-width="1.4" stroke-dasharray="5 3"/>`);
    }
  }

  for (const p of pts) {
    g.push(`<circle cx="${X(p.x).toFixed(1)}" cy="${Y(p.y).toFixed(1)}" r="${L.narrow ? 4 : 5}"`
      + ` fill="var(--accent)" fill-opacity="0.75" stroke="var(--panel)" stroke-width="1"><title>`
      + `${esc(p.label || '')}  漂移 ${p.x.toFixed(2)}% → 次日 ${p.y.toFixed(2)}%</title></circle>`);
  }

  host.innerHTML = `<svg viewBox="0 0 ${L.W} ${L.H}" width="${L.W}" height="${L.H}"`
    + ` preserveAspectRatio="xMidYMid meet" role="img">${g.join('')}</svg>`;
}

/** 容器宽度变化时防抖重绘。这是移动端正确显示的关键。 */
export function bindResponsive(host, render) {
  let timer = null;
  let lastW = -1;
  const run = () => {
    const w = measure(host);
    // 还没拿到可用宽度就继续等；已画过但宽度没变则不重画
    if (w < MIN_DRAWABLE_W) return;
    if (w === lastW && !host.dataset.pending) return;
    lastW = w;
    render();
  };
  const ro = new ResizeObserver(() => {
    clearTimeout(timer);
    timer = setTimeout(run, 90);
  });
  ro.observe(host);
  run();
  return () => ro.disconnect();
}
