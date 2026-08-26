import { drawLine, drawScatter, bindResponsive, fmtHKT } from './chart.js';

const REFRESH_MS = 10_000;

const state = {
  base: 'K',
  ccy: 'krw',
  range: 'recent',
  notional: 500000,
  data: { recent: null, long: null },
};

const $ = (id) => document.getElementById(id);
const cur = () => state.data[state.range];
const fmt = (v, n = 1) => (v == null || !isFinite(v) ? '—' : v.toFixed(n));
const sign = (v) => (v == null || !isFinite(v) ? '' : v > 0 ? 'pos' : v < 0 ? 'neg' : '');

const REGIME_LABEL = {
  both: '双开',
  pre_hk: '正股开 / 7709 未开',
  hk_lunch: 'HK 午休 / 正股开',
  hk_solo: '正股收 / 7709 裸奔',
  closed: '均休市',
};

async function fetchData(which) {
  const file = which === 'long' ? 'data_long.json' : 'data.json';
  const r = await fetch(`${file}?_=${Date.now()}`, { cache: 'no-store' });
  if (!r.ok) throw new Error(`${file} ${r.status}`);
  return r.json();
}

// ------------------------------------------------------------------ 渲染

// 结论横幅固定用长窗口的 β，不随时间范围翻转。
// 短窗口里 r_fx 几乎不动，β₂ 与 r_krw 共线，点估计会跳到 0.5 且看似显著。
function renderVerdict(d) {
  const b = d.beta_long || d.beta || {};
  if (b.beta1 == null) {
    $('verdict-main').textContent = `β 回归样本不足（n=${b.n ?? 0}），继续采集中。`;
    $('verdict-why').textContent = '';
    return;
  }
  const se1 = b.se_beta1, se2 = b.se_beta2;
  const pm = (v, se, n = 3) =>
    `${v >= 0 ? '+' : ''}${v.toFixed(n)}${se ? ` ± ${se.toFixed(n)}` : ''}`;
  const ident = b.fx_identified === true;
  const hedged = ident && se2 != null && Math.abs(b.beta2) < 2 * se2;
  const fxVerdict = !ident ? '汇率敞口尚不可识别'
                           : (hedged ? '产品对冲了汇率' : '存在裸汇率敞口');
  $('verdict-main').innerHTML =
    `实测 <b>β₁ = ${pm(b.beta1, se1)}</b>（名义杠杆 ${d.leverage}）、`
    + `<b>β₂ = ${pm(b.beta2, se2)}</b>（汇率敞口）、`
    + `R² = ${b.r2 == null ? '—' : b.r2.toFixed(4)}　→　`
    + `杠杆倍数已确认，<b>${fxVerdict}</b>`;
  $('verdict-why').innerHTML =
    `回归式 r₇₇₀₉ = α + β₁·r正股(KRW) + β₂·r汇率，仅用双开且两腿新鲜的行，`
    + `固定取最近 ${b.window_days ?? 14} 天窗口 n=${b.n}，`
    + `标准误<b>按交易日聚类</b>（G=${b.n_days ?? '?'} 天）——日内残差自相关极强，`
    + `把上千个点当独立样本会把 σ 压到真实值的 1/5。`
    + (ident
        ? `β₂ ${hedged ? '与 0 无显著差异，说明汇率已被对冲，因此 KRW 口径才是正确口径。'
                       : '显著非零，HKD 口径才反映真实敞口。'}`
        : `β₁ 由<b>日内</b>变异识别，样本充足；但 r汇率 的变异几乎全部来自<b>跨日</b>，`
          + `β₂ 的有效样本量是交易日数而不是数据点数 —— 目前只有 ${b.n_days ?? '?'} 天，`
          + `不足以判断产品是否对冲汇率。继续采集，满 ${b.min_days_for_fx ?? 20} 个交易日后此处会给出结论。`);
}

function renderCards(d) {
  const L = d.latest || {};
  const key = `basis_${state.base}_${state.ccy}`;
  const band = (d.costs || []).find((c) => c.notional === state.notional);
  const basis = L[key];
  const over = band && basis != null ? Math.abs(basis) - band.single_bps : null;
  const items = [
    ['当前基差', `${fmt(basis, 1)}`, 'bps', sign(basis)],
    ['往返成本带', `±${fmt(band?.single_bps, 1)}`, `bps · ${(state.notional / 10000).toFixed(0)}万名义`, ''],
    ['超出成本', over == null ? '—' : `${over > 0 ? '+' : ''}${fmt(over, 1)}`, 'bps', sign(over)],
    ['7709 中价', fmt(L.mid_7709, 3), 'HKD', ''],
    ['正股', L.hynix_krw == null ? '—' : Math.round(L.hynix_krw).toLocaleString(), 'KRW', ''],
    ['7709 价差', fmt(L.spread_7709, 1), 'bps', ''],
    ['当前时段', REGIME_LABEL[L.regime] || '—', '', ''],
    ['正股报价停滞', L.hynix_stale == null ? '—' : `${Math.round(L.hynix_stale)}`, '秒', ''],
  ];
  $('cards').innerHTML = items.map(([k, v, u, cls]) =>
    `<div class="card"><div class="k">${k}</div>`
    + `<div class="v ${cls}">${v}</div><div class="d">${u}</div></div>`).join('');
}

function renderBasis(d) {
  const key = `${state.base}_${state.ccy}`;
  const data = (d.basis || {})[key];
  const label = (d.labels || {})[key] || ['基差', 'var(--accent)'];
  const band = (d.costs || []).find((c) => c.notional === state.notional);
  const host = $('c-basis');
  if (!data) { host.innerHTML = '<div class="empty">该口径暂无数据</div>'; return; }

  drawLine(host, {
    t: d.t,
    series: [{ label: label[0], color: label[1], data }],
    band: band ? { lo: -band.single_bps, hi: band.single_bps } : null,
    regime: d.regime,
    spans: d.origin_spans,
    dec: 0,
    unit: ' bps',
    zero: true,
  });

  $('lg-basis').innerHTML =
    `<span><i style="background:${label[1]}"></i>${label[0]}</span>`
    + (band ? `<span><span class="sw" style="background:var(--band)"></span>`
      + `往返成本带 ±${band.single_bps.toFixed(1)}bps</span>` : '')
    + `<span><span class="sw" style="background:var(--shade-solo)"></span>裸奔段 14:30–16:00</span>`
    + `<span><span class="sw" style="background:var(--shade-pre)"></span>正股开/7709 未开</span>`
    + `<span><svg width="22" height="8" style="vertical-align:-1px"><line x1="0" y1="4" x2="22" y2="4"`
    + ` stroke="var(--dim)" stroke-width="1.6" stroke-dasharray="4 3"/></svg> 虚线 = Yahoo 回补</span>`;

  const spans = d.origin_spans || [];
  const yahoo = spans.filter((s) => s.origin && s.origin.startsWith('yahoo'))
    .reduce((a, s) => a + s.n, 0);
  const live = spans.filter((s) => s.origin === 'live').reduce((a, s) => a + s.n, 0);
  $('note-basis').innerHTML =
    `数据点 ${d.n_slots}：回补 ${yahoo}（Yahoo 1 分钟成交收盘）· 自采 ${live}（富途 10 秒盘口中价）。`
    + `两者分辨率与价格类型不同，回补段的波动含时间戳错配噪声，应视为上界。`;
}

function renderLegs(d) {
  const host = $('c-legs');
  if (!d.r_7709_K || !d.r_hynix_K) {
    host.innerHTML = '<div class="empty">暂无数据</div>';
    $('lg-legs').innerHTML = '';
    return;
  }
  const lev = d.leverage || 2;
  const a = d.r_7709_K.map((v) => (v == null ? null : v * 100));
  const b = d.r_hynix_K.map((v) => (v == null ? null : v * lev * 100));
  drawLine(host, {
    t: d.t,
    series: [
      { label: '7709 日内收益', color: '#3b82f6', data: a },
      { label: `${lev} × 正股日内收益`, color: '#f59e0b', data: b },
    ],
    regime: d.regime,
    spans: d.origin_spans,
    dec: 1,
    unit: '%',
    zero: true,
  });
  $('lg-legs').innerHTML =
    `<span><i style="background:#3b82f6"></i>7709 日内收益</span>`
    + `<span><i style="background:#f59e0b"></i>${lev} × 正股日内收益</span>`
    + `<span>口径 K（韩国日对齐）</span>`;
}

function renderSolo(d) {
  const rows = (d.solo_scatter || []).filter((r) => r.next_gap != null);
  const host = $('c-solo');
  drawScatter(host, {
    points: rows.map((r) => ({ x: r.drift, y: r.next_gap, label: r.date })),
  });
  if (!rows.length) { $('note-solo').textContent = ''; return; }
  const big = rows.reduce((m, r) => (Math.abs(r.drift) > Math.abs(m.drift) ? r : m), rows[0]);
  $('note-solo').innerHTML =
    `共 ${rows.length} 个成对样本。最极端一天 <b>${big.date}</b>：`
    + `韩国收盘后 7709 独自 ${big.drift > 0 ? '涨' : '跌'} <b>${Math.abs(big.drift).toFixed(2)}%</b>`
    + `（隐含正股 ${(big.drift / (d.leverage || 2)).toFixed(2)}%），`
    + `次一交易日正股<b>开盘跳空 ${big.next_gap > 0 ? '+' : ''}${big.next_gap.toFixed(2)}%</b>`
    + (big.next_close == null ? '' : `（当日收盘 ${big.next_close > 0 ? '+' : ''}${big.next_close.toFixed(2)}%）`)
    + `。样本量还很小，回归线仅供看形态。`;
}

function renderTables(d) {
  const st = d.stats || {};
  const keys = ['K_krw', 'K_hkd', 'O_krw', 'O_hkd'];
  $('t-stats').innerHTML =
    '<tr><th>口径</th><th>n</th><th>mean</th><th>σ</th>'
    + '<th class="col-optional">p5</th><th>p50</th>'
    + '<th class="col-optional">p95</th><th class="col-optional">|max|</th></tr>'
    + keys.filter((k) => st[k]).map((k) => {
      const s = st[k];
      return `<tr><td>${s.label}</td><td>${s.n}</td>`
        + `<td class="${sign(s.mean)}">${fmt(s.mean)}</td><td>${fmt(s.std)}</td>`
        + `<td class="col-optional">${fmt(s.p5)}</td><td>${fmt(s.p50)}</td>`
        + `<td class="col-optional">${fmt(s.p95)}</td>`
        + `<td class="col-optional">${fmt(s.absmax)}</td></tr>`;
    }).join('');

  const by = d.by_regime || {};
  const order = ['pre_hk', 'both', 'hk_lunch', 'hk_solo'];
  $('t-regime').innerHTML =
    '<tr><th>时段</th><th>n</th><th>mean</th><th>σ</th><th class="col-optional">|max|</th></tr>'
    + order.filter((g) => by[g]).map((g) => {
      const s = by[g];
      return `<tr><td>${REGIME_LABEL[g]}</td><td>${s.n}</td>`
        + `<td class="${sign(s.mean)}">${fmt(s.mean)}</td><td>${fmt(s.std)}</td>`
        + `<td class="col-optional">${fmt(s.absmax)}</td></tr>`;
    }).join('');

  $('t-costs').innerHTML =
    '<tr><th>名义 (HKD)</th><th>单腿往返</th><th>双腿往返</th>'
    + '<th class="col-optional">倍数</th></tr>'
    + (d.costs || []).map((c) =>
      `<tr><td>${c.notional.toLocaleString()}</td>`
      + `<td>${c.single_bps.toFixed(1)} bps</td>`
      + `<td class="neg">${c.two_leg_bps.toFixed(1)} bps</td>`
      + `<td class="col-optional">${(c.two_leg_bps / c.single_bps).toFixed(1)}×</td></tr>`).join('');
}

function renderAll() {
  const d = cur();
  if (!d) return;
  renderVerdict(d);
  renderCards(d);
  renderBasis(d);
  renderLegs(d);
  renderSolo(d);
  renderTables(d);
}

// ---------------------------------------------------------------- 控件

function seg(id, key, onChange) {
  $(id).addEventListener('click', (e) => {
    const btn = e.target.closest('button');
    if (!btn) return;
    for (const b of $(id).querySelectorAll('button')) b.classList.toggle('on', b === btn);
    const raw = btn.dataset.v;
    state[key] = key === 'notional' ? Number(raw) : raw;
    onChange ? onChange() : renderAll();
  });
}

function buildNotionalSeg(tiers) {
  $('seg-notional').innerHTML = tiers.map((n) =>
    `<button data-v="${n}"${n === state.notional ? ' class="on"' : ''}>`
    + `${(n / 10000).toFixed(0)}万</button>`).join('');
}

async function switchRange() {
  if (!state.data[state.range]) {
    $('status').textContent = '加载中…';
    try {
      state.data[state.range] = await fetchData(state.range);
    } catch (e) {
      $('status').textContent = `加载失败：${e.message}`;
      return;
    }
  }
  renderAll();
  updateStatus();
}

function updateStatus() {
  const d = cur();
  if (!d) return;
  // 指示灯反映的是数据管道活没活，始终看高频刷新的 recent。
  // 看 cur() 的话，切到"最近 14 天"后 data_long 不再刷新，灯 120 秒必红。
  const pulse = state.data.recent || d;
  $('live').classList.toggle('on', Date.now() / 1000 - pulse.updated < 120);
  $('status').textContent =
    `7709.HK 南方东英 SK 海力士每日杠杆最多 2x　vs　000660.KS SK hynix（KOSPI）`
    + `　·　更新于 ${fmtHKT(d.updated, 'full').slice(-8)} HKT`
    + `　·　${d.full_res ? '全分辨率' : '1 分钟降采样'}　·　${d.n_slots} 点`;
}

// ------------------------------------------------------------------ 启动

async function boot() {
  seg('seg-base', 'base');
  seg('seg-ccy', 'ccy');
  seg('seg-notional', 'notional');
  seg('seg-range', 'range', switchRange);

  try {
    state.data.recent = await fetchData('recent');
  } catch (e) {
    $('status').textContent = `加载失败：${e.message}`;
    return;
  }
  buildNotionalSeg(state.data.recent.notional_tiers || [500000]);
  renderAll();
  updateStatus();

  // 容器宽度变化时重绘。这是移动端正确显示的关键——
  // 图按容器真实像素宽绘制，而不是撑一个固定 min-width 让容器横向滚。
  for (const id of ['c-basis', 'c-legs', 'c-solo']) {
    bindResponsive($(id), () => {
      const d = cur();
      if (!d) return;
      if (id === 'c-basis') renderBasis(d);
      else if (id === 'c-legs') renderLegs(d);
      else renderSolo(d);
    });
  }

  setInterval(async () => {
    try {
      state.data.recent = await fetchData('recent');
      if (state.range === 'recent') { renderAll(); }
      updateStatus();
    } catch { /* 单次刷新失败不打断页面 */ }
  }, REFRESH_MS);
}

boot();
