/* Tool Asset Precipitation Governance Dashboard — frontend (T7.2–T7.4).
 *
 * XSS-safety rule enforced repo-wide for this file: NO innerHTML, NO
 * outerHTML, NO insertAdjacentHTML, NO document.write, NO eval. Every
 * user-generated string (tool names, namespaces, code, audit detail,
 * review payloads) is rendered exclusively through textContent /
 * createTextNode, so a malicious payload can never become markup. A unit
 * test (tests/test_dashboard.py::test_app_js_has_no_html_sinks) greps this
 * source for the banned sinks and fails the build if any appear.
 */
'use strict';

// ---------------------------------------------------------------------------
// Tiny DOM builders — text-only by construction.
// ---------------------------------------------------------------------------
function el(tag, attrs, children) {
  const node = document.createElement(tag);
  if (attrs) {
    for (const [k, v] of Object.entries(attrs)) {
      if (k === 'class') node.className = v;
      else if (k === 'text') node.textContent = String(v == null ? '' : v);
      else if (v != null) node.setAttribute(k, String(v));
    }
  }
  if (children) {
    for (const child of [].concat(children)) {
      if (child == null) continue;
      node.appendChild(typeof child === 'string' ? document.createTextNode(child) : child);
    }
  }
  return node;
}

function svgEl(tag, attrs) {
  const node = document.createElementNS('http://www.w3.org/2000/svg', tag);
  if (attrs) {
    for (const [k, v] of Object.entries(attrs)) {
      if (v != null) node.setAttribute(k, String(v));
    }
  }
  return node;
}

function clear(node) {
  while (node.firstChild) node.removeChild(node.firstChild);
}

// ---------------------------------------------------------------------------
// API client.
// ---------------------------------------------------------------------------
const state = {
  actor: 'demo',
  range: '7d',
  namespace: '',
  start: '',
  end: '',
};

function baseUrl() {
  return '/api/v1/dashboard';
}

async function apiGet(path, extra) {
  const params = new URLSearchParams(Object.assign({ actor: state.actor }, extra || {}));
  if (state.namespace) params.set('namespace', state.namespace);
  if (state.range === 'custom') {
    if (state.start) params.set('start', state.start);
    if (state.end) params.set('end', state.end);
  }
  const res = await fetch(`${baseUrl()}${path}?${params.toString()}`, {
    headers: { Accept: 'application/json' },
  });
  const body = await res.json().catch(() => ({}));
  if (!res.ok) {
    const err = new Error((body && body.message) || `HTTP ${res.status}`);
    err.status = res.status;
    err.code = body && body.error_code;
    throw err;
  }
  return body;
}

async function apiPost(path, payload) {
  const res = await fetch(`${baseUrl()}${path}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
    body: JSON.stringify(Object.assign({ actor: state.actor }, payload || {})),
  });
  const body = await res.json().catch(() => ({}));
  if (!res.ok) {
    const err = new Error((body && body.message) || `HTTP ${res.status}`);
    err.status = res.status;
    err.code = body && body.error_code;
    throw err;
  }
  return body;
}

// ---------------------------------------------------------------------------
// Banner + tooltip helpers.
// ---------------------------------------------------------------------------
function banner(text, kind) {
  const node = document.getElementById('banner');
  clear(node);
  node.textContent = text;
  node.className = 'banner' + (kind ? ' ' + kind : '');
  node.hidden = false;
}
function hideBanner() {
  const node = document.getElementById('banner');
  node.hidden = true;
}

let tooltipEl = null;
function showTooltip(x, y, text) {
  if (!tooltipEl) {
    tooltipEl = el('div', { class: 'tooltip' });
    document.body.appendChild(tooltipEl);
  }
  tooltipEl.textContent = text;
  tooltipEl.style.left = x + 12 + 'px';
  tooltipEl.style.top = y + 12 + 'px';
  tooltipEl.hidden = false;
}
function hideTooltip() {
  if (tooltipEl) tooltipEl.hidden = true;
}

// ---------------------------------------------------------------------------
// Skeleton + empty states.
// ---------------------------------------------------------------------------
function skeleton(count) {
  const grid = el('div', { class: 'grid kpis' });
  for (let i = 0; i < (count || 4); i += 1) grid.appendChild(el('div', { class: 'skeleton' }));
  return grid;
}

function emptyState(title, hint) {
  return el('div', { class: 'empty' }, [
    el('div', { text: title }),
    hint ? el('div', { class: 'hint', text: hint }) : null,
  ]);
}

// ---------------------------------------------------------------------------
// Charts (SVG, text-only labels).
// ---------------------------------------------------------------------------
const PALETTE = ['#5b8cff', '#37c98b', '#e8b34b', '#e86a6a', '#9b7cff', '#4bc4e8', '#e87cb0'];

function lineChart(points, opts) {
  // points: [{label, a, b}] — dual trend (new generations vs reuse).
  const w = opts.width || 640;
  const h = opts.height || 240;
  const pad = { l: 38, r: 12, t: 12, b: 26 };
  const svg = svgEl('svg', { viewBox: `0 0 ${w} ${h}`, width: '100%', height: h, role: 'img' });
  const maxV = Math.max(1, ...points.map((p) => Math.max(p.a, p.b)));
  const iw = w - pad.l - pad.r;
  const ih = h - pad.t - pad.b;
  const xAt = (i) => pad.l + (points.length <= 1 ? iw / 2 : (i / (points.length - 1)) * iw);
  const yAt = (v) => pad.t + ih - (v / maxV) * ih;

  // Gridlines + y labels.
  for (let g = 0; g <= 4; g += 1) {
    const v = (maxV / 4) * g;
    const y = yAt(v);
    svg.appendChild(svgEl('line', { x1: pad.l, y1: y, x2: w - pad.r, y2: y, stroke: '#2a3550', 'stroke-width': 1 }));
    svg.appendChild(svgEl('text', { x: pad.l - 6, y: y + 3, fill: '#93a0bd', 'font-size': 10, 'text-anchor': 'end', text: String(Math.round(v)) }));
  }

  const series = [
    { key: 'a', color: opts.colorA || '#5b8cff', label: opts.labelA || '新增生成' },
    { key: 'b', color: opts.colorB || '#37c98b', label: opts.labelB || '历史复用' },
  ];
  for (const s of series) {
    let d = '';
    points.forEach((p, i) => {
      d += `${i === 0 ? 'M' : 'L'}${xAt(i).toFixed(1)},${yAt(p[s.key]).toFixed(1)} `;
    });
    svg.appendChild(svgEl('path', { d: d.trim(), fill: 'none', stroke: s.color, 'stroke-width': 2 }));
  }

  // Hover targets (one per point) — tooltip via textContent only.
  points.forEach((p, i) => {
    const hit = svgEl('rect', { x: xAt(i) - 6, y: pad.t, width: 12, height: ih, fill: 'transparent' });
    hit.addEventListener('mousemove', (ev) => showTooltip(ev.clientX, ev.clientY, `${p.label}\n新增生成: ${p.a}\n历史复用: ${p.b}`));
    hit.addEventListener('mouseleave', hideTooltip);
    svg.appendChild(hit);
    svg.appendChild(svgEl('circle', { cx: xAt(i), cy: yAt(p.a), r: 2.5, fill: series[0].color }));
    svg.appendChild(svgEl('circle', { cx: xAt(i), cy: yAt(p.b), r: 2.5, fill: series[1].color }));
  });

  // X labels (thinned).
  const step = Math.max(1, Math.ceil(points.length / 8));
  points.forEach((p, i) => {
    if (i % step !== 0) return;
    svg.appendChild(svgEl('text', { x: xAt(i), y: h - 8, fill: '#93a0bd', 'font-size': 9, 'text-anchor': 'middle', text: p.label }));
  });
  return svg;
}

function donutChart(slices, opts) {
  const size = opts && opts.size ? opts.size : 180;
  const r = size / 2;
  const inner = r * 0.58;
  const svg = svgEl('svg', { viewBox: `0 0 ${size} ${size}`, width: size, height: size, role: 'img' });
  const total = slices.reduce((acc, s) => acc + s.count, 0);
  if (!total) {
    svg.appendChild(svgEl('circle', { cx: r, cy: r, r: (r + inner) / 2, fill: 'none', stroke: '#2a3550', 'stroke-width': r - inner }));
    return svg;
  }
  let angle = -Math.PI / 2;
  slices.forEach((s, idx) => {
    const frac = s.count / total;
    const end = angle + frac * Math.PI * 2;
    const large = frac > 0.5 ? 1 : 0;
    const x0 = r + r * Math.cos(angle);
    const y0 = r + r * Math.sin(angle);
    const x1 = r + r * Math.cos(end);
    const y1 = r + r * Math.sin(end);
    const xi1 = r + inner * Math.cos(end);
    const yi1 = r + inner * Math.sin(end);
    const xi0 = r + inner * Math.cos(angle);
    const yi0 = r + inner * Math.sin(angle);
    const d = [
      `M${x0.toFixed(2)},${y0.toFixed(2)}`,
      `A${r},${r} 0 ${large} 1 ${x1.toFixed(2)},${y1.toFixed(2)}`,
      `L${xi1.toFixed(2)},${yi1.toFixed(2)}`,
      `A${inner},${inner} 0 ${large} 0 ${xi0.toFixed(2)},${yi0.toFixed(2)}`,
      'Z',
    ].join(' ');
    const path = svgEl('path', { d, fill: PALETTE[idx % PALETTE.length], stroke: '#0f1420', 'stroke-width': 1 });
    path.addEventListener('mousemove', (ev) => showTooltip(ev.clientX, ev.clientY, `${s.key}\n${s.count} 个 (${Math.round(s.share * 100)}%)`));
    path.addEventListener('mouseleave', hideTooltip);
    svg.appendChild(path);
    angle = end;
  });
  return svg;
}

function legendFor(slices) {
  const wrap = el('div', { class: 'legend' });
  slices.forEach((s, idx) => {
    wrap.appendChild(
      el('span', null, [
        el('span', { class: 'swatch', style: `background:${PALETTE[idx % PALETTE.length]}` }),
        document.createTextNode(`${s.key} (${s.count})`),
      ])
    );
  });
  return wrap;
}

function scatterChart(rows, opts) {
  // rows: [{name, x: invoke_count, y: success_rate}] — quadrant matrix.
  const w = opts.width || 640;
  const h = opts.height || 320;
  const pad = { l: 42, r: 14, t: 14, b: 34 };
  const svg = svgEl('svg', { viewBox: `0 0 ${w} ${h}`, width: '100%', height: h, role: 'img' });
  const iw = w - pad.l - pad.r;
  const ih = h - pad.t - pad.b;
  const maxX = Math.max(1, ...rows.map((r) => r.x));
  const xAt = (v) => pad.l + (v / maxX) * iw;
  const yAt = (v) => pad.t + ih - v * ih; // v in [0,1]

  // Quadrant background + midlines (median split).
  const midX = xAt(maxX / 2);
  const midY = yAt(0.5);
  svg.appendChild(svgEl('line', { x1: midX, y1: pad.t, x2: midX, y2: pad.t + ih, stroke: '#2a3550', 'stroke-dasharray': '4 3' }));
  svg.appendChild(svgEl('line', { x1: pad.l, y1: midY, x2: w - pad.r, y2: midY, stroke: '#2a3550', 'stroke-dasharray': '4 3' }));
  const quadLabels = [
    { x: pad.l + 6, y: pad.t + 14, t: '高频·低成功（需修复）', c: '#e86a6a' },
    { x: w - pad.r - 6, y: pad.t + 14, t: '高频·高成功（核心资产）', c: '#37c98b' },
    { x: pad.l + 6, y: pad.t + ih - 8, t: '低频·低成功', c: '#93a0bd' },
    { x: w - pad.r - 6, y: pad.t + ih - 8, t: '低频·高成功（待推广）', c: '#5b8cff' },
  ];
  for (const q of quadLabels) {
    const anchor = q.x > w / 2 ? 'end' : 'start';
    svg.appendChild(svgEl('text', { x: q.x, y: q.y, fill: q.c, 'font-size': 10, 'text-anchor': anchor, text: q.t }));
  }
  // Axis labels.
  svg.appendChild(svgEl('text', { x: pad.l + iw / 2, y: h - 6, fill: '#93a0bd', 'font-size': 10, 'text-anchor': 'middle', text: '调用频次 →' }));
  svg.appendChild(svgEl('text', { x: 12, y: pad.t + ih / 2, fill: '#93a0bd', 'font-size': 10, text: '成功率 →', transform: `rotate(-90 12 ${pad.t + ih / 2})`, 'text-anchor': 'middle' }));

  rows.forEach((r) => {
    const cx = xAt(r.x);
    const cy = yAt(r.y == null ? 0 : r.y);
    const dot = svgEl('circle', { cx, cy, r: 5, fill: '#5b8cff', stroke: '#0f1420', 'stroke-width': 1 });
    dot.style.cursor = 'pointer';
    dot.addEventListener('click', () => { location.hash = `#/asset/${encodeURIComponent(r.tool_id)}`; });
    dot.addEventListener('mousemove', (ev) => showTooltip(ev.clientX, ev.clientY, `${r.name}\n频次: ${r.x}\n成功率: ${r.y == null ? '—' : Math.round(r.y * 100) + '%'}`));
    dot.addEventListener('mouseleave', hideTooltip);
    svg.appendChild(dot);
  });
  return svg;
}

// ---------------------------------------------------------------------------
// Page: Overview (T7.2).
// ---------------------------------------------------------------------------
function kpiCard(title, value, sub, pills) {
  const card = el('div', { class: 'card' }, [
    el('h3', { text: title }),
    el('div', { class: 'kpi-value', text: value }),
    sub ? el('div', { class: 'kpi-sub', text: sub }) : null,
    pills && pills.length
      ? el('div', { class: 'status-pills' }, pills.map((p) => el('span', { class: 'pill', text: p })))
      : null,
  ]);
  return card;
}

async function renderOverview() {
  const app = document.getElementById('app');
  clear(app);
  app.appendChild(skeleton(4));
  let data;
  try {
    data = await apiGet('/overview', { range: state.range });
  } catch (err) {
    clear(app);
    app.appendChild(emptyState('加载失败', err.message));
    return;
  }
  clear(app);
  const k = data.kpis;
  const NO_DATA = '-';
  const hasCalls = k.total_tool_calls > 0;
  const trends = data.trends || [];
  const newGenerations = trends.reduce((sum, t) => sum + (t.new_generations || 0), 0);
  const reuseEvents = trends.reduce((sum, t) => sum + (t.reuse_events || 0), 0);
  const dedupByLevel = k.dedup_by_level || {};
  const retrievalHits = k.retrieval_hits || 0;
  const captureFiltered = k.capture_filtered || 0;
  const hasData = k.cumulative_assets > 0
    || hasCalls
    || retrievalHits > 0
    || captureFiltered > 0
    || k.dedup_intercepts > 0
    || newGenerations > 0
    || reuseEvents > 0;

  app.appendChild(el('h2', { class: 'page-title', text: '全局效能总览' }));
  const grid = el('div', { class: 'grid kpis' });
  grid.appendChild(
    kpiCard(
      '累计沉淀工具数',
      String(k.cumulative_assets),
      `状态分布`,
      k.status_distribution.filter((s) => s.count > 0).map((s) => `${s.status}: ${s.count}`)
    )
  );
  grid.appendChild(
    kpiCard(
      '团队整体复用率',
      hasCalls && k.reuse_rate != null ? Math.round(k.reuse_rate * 100) + '%' : NO_DATA,
      hasCalls
        ? `复用成功 ${k.reuse_success_calls} / 总调用 ${k.total_tool_calls}`
        : '真实调用中复用已有资产的比例'
    )
  );
  grid.appendChild(
    kpiCard(
      '估算节省 Token',
      hasCalls ? k.tokens_saved.toLocaleString() : NO_DATA,
      hasCalls
        ? `≈ 折算工时 ${k.work_hours_saved} h`
        : '真实调用中因复用而避免的 token 消耗'
    )
  );
  grid.appendChild(
    kpiCard(
      '节省工时',
      hasCalls ? `${k.work_hours_saved} h` : NO_DATA,
      '按真实调用节省的 token 估算节省的人工时间'
    )
  );
  grid.appendChild(
    kpiCard(
      '三级去重拦截次数',
      String(k.dedup_intercepts),
      Object.keys(dedupByLevel).length
        ? Object.entries(dedupByLevel).map(([lvl, n]) => `L${lvl}: ${n}`).join('  ')
        : '无拦截记录'
    )
  );
  grid.appendChild(
    kpiCard(
      '复用成功',
      hasCalls ? `${k.reuse_success_calls} / ${k.total_tool_calls}` : NO_DATA,
      '复用成功次数 / 真实调用总数'
    )
  );
  grid.appendChild(
    kpiCard(
      '检索命中',
      String(retrievalHits),
      '搜索结果中推荐注入的次数（不代表实际调用）'
    )
  );
  grid.appendChild(
    kpiCard(
      '捕获过滤',
      String(captureFiltered),
      '未达阈值或非成功执行被过滤的次数'
    )
  );
  grid.appendChild(
    kpiCard(
      '新增生成',
      String(newGenerations),
      '统计窗口内新增沉淀的资产'
    )
  );
  grid.appendChild(
    kpiCard(
      '复用事件',
      hasCalls ? String(reuseEvents) : NO_DATA,
      '统计窗口内成功复用已有资产的真实调用'
    )
  );
  app.appendChild(grid);

  if (!hasData) {
    app.appendChild(emptyState('暂无统计数据', '完成一次工具沉淀后，这里会显示复用趋势与能力域分布。'));
    return;
  }

  // CSV export button.
  const exportBtn = el('button', { text: '导出 CSV 报表', type: 'button' });
  exportBtn.addEventListener('click', () => {
    const params = new URLSearchParams({ actor: state.actor, range: state.range });
    if (state.namespace) params.set('namespace', state.namespace);
    if (state.range === 'custom') {
      if (state.start) params.set('start', state.start);
      if (state.end) params.set('end', state.end);
    }
    window.open(`${baseUrl()}/overview/export.csv?${params.toString()}`, '_blank');
  });
  app.appendChild(el('div', { class: 'actions' }, [exportBtn]));

  const charts = el('div', { class: 'grid charts', style: 'margin-top:16px' });

  // Dual trend line.
  const trendCard = el('div', { class: 'card' }, [el('h3', { text: '新增生成 vs 历史复用 趋势' })]);
  const trendPoints = trends.map((t) => ({ label: t.bucket, a: t.new_generations, b: t.reuse_events }));
  if (trendPoints.length) trendCard.appendChild(lineChart(trendPoints, {}));
  else trendCard.appendChild(emptyState('无趋势数据'));
  charts.appendChild(trendCard);

  // Domain donut.
  const domainCard = el('div', { class: 'card' }, [el('h3', { text: '能力域 (Domain) 分布' })]);
  domainCard.appendChild(donutChart(data.domain_distribution || []));
  domainCard.appendChild(legendFor(data.domain_distribution || []));
  charts.appendChild(domainCard);

  // Protocol donut.
  const protoCard = el('div', { class: 'card' }, [el('h3', { text: '协议 (Protocol) 分布' })]);
  protoCard.appendChild(donutChart(data.protocol_distribution || []));
  protoCard.appendChild(legendFor(data.protocol_distribution || []));
  charts.appendChild(protoCard);

  app.appendChild(charts);
}

// ---------------------------------------------------------------------------
// Page: Leaderboard + quadrant matrix (T7.3).
// ---------------------------------------------------------------------------
let lbSort = { key: 'reuse_count', dir: -1 };

async function renderLeaderboard() {
  const app = document.getElementById('app');
  clear(app);
  app.appendChild(skeleton(2));
  let data;
  try {
    data = await apiGet('/leaderboard', { range: state.range, sort: lbSort.key, limit: '20' });
  } catch (err) {
    clear(app);
    app.appendChild(emptyState('加载失败', err.message));
    return;
  }
  clear(app);
  const rows = data.rows || [];
  app.appendChild(el('h2', { class: 'page-title', text: '资产排行榜与健康度矩阵' }));

  if (!rows.length) {
    app.appendChild(emptyState('暂无排行数据', '工具被复用后会在排行榜中出现。'));
    return;
  }

  const table = el('table', { class: 'data' });
  const thead = el('thead');
  const htr = el('tr');
  const cols = [
    { key: 'name', label: '工具', sortable: false },
    { key: 'namespace', label: '命名空间', sortable: false },
    { key: 'reuse_count', label: '复用次数', sortable: true },
    { key: 'success_rate', label: '成功率', sortable: true },
    { key: 'tokens_saved', label: '节省 Token', sortable: true },
    { key: 'invoke_count', label: '调用频次', sortable: false },
  ];
  for (const c of cols) {
    const th = el('th', { text: c.label + (lbSort.key === c.key ? (lbSort.dir === -1 ? ' ↓' : ' ↑') : '') });
    if (c.sortable) {
      th.className = lbSort.key === c.key ? 'sorted' : '';
      th.addEventListener('click', () => {
        if (lbSort.key === c.key) lbSort.dir *= -1;
        else lbSort = { key: c.key, dir: -1 };
        renderLeaderboard();
      });
    }
    htr.appendChild(th);
  }
  thead.appendChild(htr);
  table.appendChild(thead);

  const tbody = el('tbody');
  for (const r of rows) {
    const tr = el('tr', { class: 'rowlink' });
    tr.appendChild(el('td', { text: r.name }));
    tr.appendChild(el('td', { text: r.namespace }));
    tr.appendChild(el('td', { text: String(r.reuse_count) }));
    tr.appendChild(el('td', { text: r.success_rate == null ? '—' : Math.round(r.success_rate * 100) + '%' }));
    tr.appendChild(el('td', { text: String(r.tokens_saved) }));
    tr.appendChild(el('td', { text: String(r.invoke_count) }));
    tr.addEventListener('click', () => { location.hash = `#/asset/${encodeURIComponent(r.tool_id)}`; });
    tbody.appendChild(tr);
  }
  table.appendChild(tbody);
  app.appendChild(table);

  // Quadrant matrix.
  const matrixCard = el('div', { class: 'card', style: 'margin-top:16px' }, [
    el('h3', { text: '调用频次 × 执行成功率 四象限矩阵' }),
  ]);
  const points = rows.map((r) => ({ name: r.name, tool_id: r.tool_id, x: r.invoke_count, y: r.success_rate }));
  matrixCard.appendChild(scatterChart(points, {}));
  matrixCard.appendChild(
    el('div', { class: 'quadrant-legend' }, [
      el('span', null, [el('span', { class: 'dot', style: 'background:#37c98b' }), document.createTextNode('核心资产')]),
      el('span', null, [el('span', { class: 'dot', style: 'background:#5b8cff' }), document.createTextNode('待推广')]),
      el('span', null, [el('span', { class: 'dot', style: 'background:#e86a6a' }), document.createTextNode('需修复')]),
    ])
  );
  app.appendChild(matrixCard);
}

// ---------------------------------------------------------------------------
// Page: Asset detail / lineage (T7.3).
// ---------------------------------------------------------------------------
async function renderAsset(toolId) {
  const app = document.getElementById('app');
  clear(app);
  app.appendChild(skeleton(2));
  let data;
  try {
    data = await apiGet(`/assets/${encodeURIComponent(toolId)}/lineage`, {});
  } catch (err) {
    clear(app);
    app.appendChild(emptyState('加载失败', err.message));
    return;
  }
  clear(app);
  app.appendChild(el('h2', { class: 'page-title', text: `${data.name} · ${data.namespace}` }));

  // Lineage tree (roots first, non-trunk branches collapsed by default).
  const lineage = el('div', { class: 'lineage' });
  const nodes = data.nodes || [];
  const childrenOf = new Map();
  const hasParent = new Set();
  for (const edge of data.edges || []) {
    if (edge.parent) {
      if (!childrenOf.has(edge.parent)) childrenOf.set(edge.parent, []);
      childrenOf.get(edge.parent).push(edge.child);
      hasParent.add(edge.child);
    }
  }
  const roots = nodes.filter((n) => !hasParent.has(n.version)).map((n) => n.version);
  const rendered = new Set();
  function renderNode(version, depth) {
    if (rendered.has(version)) return;
    rendered.add(version);
    const node = nodes.find((n) => n.version === version);
    if (!node) return;
    const box = el('div', { class: 'lineage-node' + (depth === 0 ? ' root' : ''), style: `margin-left:${depth * 22}px` }, [
      el('span', { class: 'ver', text: 'v' + node.version }),
      el('span', { class: 'badge ' + node.status.toLowerCase(), text: node.status }),
      el('span', { class: 'meta', text: node.summary || '' }),
      node.required_env_vars && node.required_env_vars.length
        ? el('span', { class: 'meta', text: 'env: ' + node.required_env_vars.join(', ') })
        : null,
      node.smoke_report
        ? el('span', { class: 'meta', text: node.smoke_report.passed ? '冒烟: 通过' : '冒烟: 失败' })
        : null,
    ]);
    lineage.appendChild(box);
    for (const child of childrenOf.get(version) || []) renderNode(child, depth + 1);
  }
  for (const root of roots.length ? roots : nodes.map((n) => n.version)) renderNode(root, 0);
  app.appendChild(lineage);

  // Contracts + governance actions.
  const latest = nodes[nodes.length - 1];
  if (latest) {
    const contractCard = el('div', { class: 'card', style: 'margin-top:16px' }, [
      el('h3', { text: `契约 v${latest.version}（脱敏后）` }),
    ]);
    contractCard.appendChild(el('h4', { class: 'section-title', text: 'input_schema' }));
    contractCard.appendChild(el('pre', { class: 'code', text: JSON.stringify(latest.input_schema, null, 2) }));
    contractCard.appendChild(el('h4', { class: 'section-title', text: 'output_schema' }));
    contractCard.appendChild(el('pre', { class: 'code', text: JSON.stringify(latest.output_schema, null, 2) }));
    if (data.can_govern) {
      const actions = el('div', { class: 'actions' });
      const promote = el('button', { class: 'primary', text: '晋升 Recommended' });
      promote.addEventListener('click', async () => {
        try {
          await apiPost(`/assets/${encodeURIComponent(toolId)}/status`, { status: 'Recommended' });
          banner('已晋升为 Recommended', 'ok');
          renderAsset(toolId);
        } catch (err) { banner(err.message, 'error'); }
      });
      const quarantine = el('button', { class: 'danger', text: '强制隔离' });
      quarantine.addEventListener('click', async () => {
        try {
          await apiPost(`/assets/${encodeURIComponent(toolId)}/status`, { status: 'Quarantined' });
          banner('已强制隔离', 'ok');
          renderAsset(toolId);
        } catch (err) { banner(err.message, 'error'); }
      });
      actions.appendChild(promote);
      actions.appendChild(quarantine);
      contractCard.appendChild(actions);
    }
    app.appendChild(contractCard);
  }
}

// ---------------------------------------------------------------------------
// Page: Review workbench (T7.4).
// ---------------------------------------------------------------------------
const REVIEW_TYPE_LABELS = {
  NEW_TOOL_LABELS_PENDING: '新工具待补业务标签',
  MERGE_CANDIDATE_CONFIRM: '高相似度候选合并确认',
  REDACT_REVERT_REQUEST: '误脱敏回退申请',
  BREAKER_ALERT: '工具熔断隔离告警',
};

function diffView(oldCode, newCode) {
  const grid = el('div', { class: 'diff-grid' });
  const oldLines = (oldCode || '').split('\n');
  const newLines = (newCode || '').split('\n');
  const oldCol = el('div', null, [el('h4', { text: '现有工具代码' })]);
  const newCol = el('div', null, [el('h4', { text: '候选工具代码' })]);
  const oldPre = el('pre', { class: 'code' });
  const newPre = el('pre', { class: 'code' });
  const maxLen = Math.max(oldLines.length, newLines.length);
  for (let i = 0; i < maxLen; i += 1) {
    const o = oldLines[i] != null ? oldLines[i] : '';
    const n = newLines[i] != null ? newLines[i] : '';
    const changed = o !== n;
    oldPre.appendChild(el('span', { class: 'diff-line' + (changed ? ' changed' : ''), text: o || ' ' }));
    oldPre.appendChild(document.createTextNode('\n'));
    newPre.appendChild(el('span', { class: 'diff-line' + (changed ? ' changed' : ''), text: n || ' ' }));
    newPre.appendChild(document.createTextNode('\n'));
  }
  oldCol.appendChild(oldPre);
  newCol.appendChild(newPre);
  grid.appendChild(oldCol);
  grid.appendChild(newCol);
  return grid;
}

async function renderReviews() {
  const app = document.getElementById('app');
  clear(app);
  app.appendChild(skeleton(2));
  let data;
  try {
    data = await apiGet('/reviews', {});
  } catch (err) {
    clear(app);
    app.appendChild(emptyState('加载失败', err.message));
    return;
  }
  clear(app);
  const rows = data.rows || [];
  app.appendChild(el('h2', { class: 'page-title', text: '人工复核工作台' }));

  // Audit chain verify + search panel.
  app.appendChild(buildAuditPanel());

  if (!rows.length) {
    app.appendChild(emptyState('没有待复核事项', '当出现新工具待补标签、合并候选或误脱敏回退时，会在这里列出。'));
    return;
  }

  for (const row of rows) {
    const card = el('div', { class: 'card review-card' });
    const head = el('div', { class: 'review-head' }, [
      el('span', { class: 'badge ' + row.status, text: row.status }),
      el('strong', { text: REVIEW_TYPE_LABELS[row.event_type] || row.event_type }),
      row.tool_id ? el('a', { class: 'plain', href: `#/asset/${encodeURIComponent(row.tool_id)}`, text: row.tool_id }) : null,
      row.namespace ? el('span', { class: 'muted small', text: row.namespace }) : null,
    ]);
    card.appendChild(head);

    if (row.event_type === 'MERGE_CANDIDATE_CONFIRM' && row.old_code != null && row.new_code != null) {
      card.appendChild(diffView(row.old_code, row.new_code));
    } else if (row.event_type === 'NEW_TOOL_LABELS_PENDING') {
      card.appendChild(el('div', { class: 'muted small', text: '当前标签: ' + JSON.stringify((row.detail && row.detail.labels) || []) }));
    }

    if (row.can_review && row.status === 'open') {
      const actions = el('div', { class: 'actions' });
      const act = async (action, payload, okMsg) => {
        try {
          await apiPost(`/reviews/${encodeURIComponent(row.event_id)}/callback`, { action, payload: payload || {} });
          banner(okMsg, 'ok');
          renderReviews();
        } catch (err) {
          if (err.status === 409) {
            banner('该待办已被其他管理员处理', 'error');
            renderReviews();
          } else {
            banner(err.message, 'error');
          }
        }
      };
      if (row.event_type === 'MERGE_CANDIDATE_CONFIRM') {
        const confirm = el('button', { class: 'primary', text: '确认合并升级' });
        confirm.addEventListener('click', () => act('CONFIRM_MERGE', null, '已确认合并升级'));
        const keep = el('button', { text: '保持独立工具' });
        keep.addEventListener('click', () => act('REJECT_MERGE', null, '已保持独立'));
        actions.appendChild(confirm);
        actions.appendChild(keep);
      } else if (row.event_type === 'NEW_TOOL_LABELS_PENDING') {
        const input = el('input', { type: 'text', placeholder: '业务标签，逗号分隔' });
        const save = el('button', { class: 'primary', text: '保存标签' });
        save.addEventListener('click', () => {
          const labels = input.value.split(',').map((s) => s.trim()).filter(Boolean);
          act('ADD_LABELS', { labels }, '标签已保存');
        });
        actions.appendChild(input);
        actions.appendChild(save);
      } else if (row.event_type === 'REDACT_REVERT_REQUEST') {
        const approve = el('button', { class: 'primary', text: '批准回退' });
        approve.addEventListener('click', () => act('APPROVE_REVERT', null, '已批准误脱敏回退'));
        const deny = el('button', { class: 'danger', text: '驳回' });
        deny.addEventListener('click', () => act('DENY_REVERT', null, '已驳回回退申请'));
        actions.appendChild(approve);
        actions.appendChild(deny);
      } else if (row.event_type === 'BREAKER_ALERT') {
        const release = el('button', { text: '查看熔断详情' });
        release.addEventListener('click', () => { if (row.tool_id) location.hash = `#/asset/${encodeURIComponent(row.tool_id)}`; });
        actions.appendChild(release);
      }
      card.appendChild(actions);
    }
    app.appendChild(card);
  }
}

function buildAuditPanel() {
  const panel = el('div', { class: 'card', style: 'margin-bottom:16px' }, [
    el('h3', { text: '审计日志检索与哈希链核验' }),
  ]);
  const filters = el('div', { class: 'filters' });
  const taskId = el('input', { type: 'text', placeholder: '任务 ID' });
  const toolId = el('input', { type: 'text', placeholder: 'tool_id' });
  const userId = el('input', { type: 'text', placeholder: '操作人' });
  const search = el('button', { text: '检索' });
  const verify = el('button', { class: 'primary', text: '验证哈希链完整性' });
  filters.appendChild(taskId);
  filters.appendChild(toolId);
  filters.appendChild(userId);
  filters.appendChild(search);
  filters.appendChild(verify);
  panel.appendChild(filters);
  const results = el('div', { class: 'audit-results' });
  panel.appendChild(results);

  search.addEventListener('click', async () => {
    clear(results);
    try {
      const data = await apiGet('/audit/search', {
        task_id: taskId.value || undefined,
        tool_id: toolId.value || undefined,
        user_id: userId.value || undefined,
        limit: '50',
      });
      const rows = data.rows || [];
      if (!rows.length) {
        results.appendChild(emptyState('无匹配审计记录'));
        return;
      }
      const table = el('table', { class: 'data' });
      const thead = el('tr', null, [
        el('th', { text: '时间' }), el('th', { text: '事件' }), el('th', { text: '操作人' }),
        el('th', { text: 'tool_id' }), el('th', { text: '脱敏摘要' }),
      ]);
      table.appendChild(el('thead', null, [thead]));
      const tbody = el('tbody');
      for (const r of rows) {
        tbody.appendChild(el('tr', null, [
          el('td', { text: r.timestamp }),
          el('td', { text: r.event_type }),
          el('td', { text: r.actor_user_id }),
          el('td', { text: r.tool_id || '—' }),
          el('td', null, [el('pre', { class: 'code', text: JSON.stringify(r.sanitized_detail) })]),
        ]));
      }
      table.appendChild(tbody);
      results.appendChild(table);
    } catch (err) {
      results.appendChild(emptyState('检索失败', err.message));
    }
  });

  verify.addEventListener('click', async () => {
    clear(results);
    try {
      const data = await apiGet('/audit/verify', {});
      if (data.intact) {
        results.appendChild(el('div', { class: 'banner ok', text: `哈希链完整：${data.record_count} 条记录全部通过防篡改校验。` }));
      } else {
        results.appendChild(el('div', { class: 'banner error', text: `哈希链在索引 ${data.divergent_index} 处检测到篡改！共 ${data.record_count} 条记录。` }));
      }
    } catch (err) {
      results.appendChild(emptyState('核验失败', err.message));
    }
  });

  return panel;
}

// ---------------------------------------------------------------------------
// Router + bootstrap.
// ---------------------------------------------------------------------------
function setActiveTab(name) {
  for (const a of document.querySelectorAll('.tabs a')) {
    a.className = a.dataset.route === name ? 'active' : '';
  }
}

async function route() {
  hideBanner();
  hideTooltip();
  const hash = location.hash || '#/overview';
  const assetMatch = hash.match(/^#\/asset\/(.+)$/);
  if (hash.startsWith('#/leaderboard')) {
    setActiveTab('leaderboard');
    await renderLeaderboard();
  } else if (hash.startsWith('#/reviews')) {
    setActiveTab('reviews');
    await renderReviews();
  } else if (assetMatch) {
    setActiveTab('leaderboard');
    await renderAsset(decodeURIComponent(assetMatch[1]));
  } else {
    setActiveTab('overview');
    await renderOverview();
  }
}

function bindControls() {
  const actorInput = document.getElementById('actor-input');
  const rangeSelect = document.getElementById('range-select');
  const nsSelect = document.getElementById('namespace-select');
  const refresh = document.getElementById('refresh-btn');
  const startLabel = document.getElementById('start-label');
  const endLabel = document.getElementById('end-label');
  const startInput = document.getElementById('start-input');
  const endInput = document.getElementById('end-input');

  function syncCustomVisibility() {
    const isCustom = rangeSelect.value === 'custom';
    startLabel.hidden = !isCustom;
    endLabel.hidden = !isCustom;
  }

  actorInput.value = state.actor;
  actorInput.addEventListener('change', () => {
    state.actor = actorInput.value.trim() || 'demo';
    populateNamespaces();
    route();
  });
  rangeSelect.addEventListener('change', () => {
    state.range = rangeSelect.value;
    syncCustomVisibility();
    route();
  });
  startInput.addEventListener('change', () => {
    state.start = startInput.value;
    if (state.range === 'custom') route();
  });
  endInput.addEventListener('change', () => {
    state.end = endInput.value;
    if (state.range === 'custom') route();
  });
  nsSelect.addEventListener('change', () => { state.namespace = nsSelect.value; route(); });
  refresh.addEventListener('click', () => { populateNamespaces(); route(); });
  window.addEventListener('hashchange', route);
  syncCustomVisibility();
}

async function populateNamespaces() {
  // Fill the namespace filter from the visible-namespace list the overview
  // returns (stable across a single-namespace selection).
  const nsSelect = document.getElementById('namespace-select');
  if (!nsSelect) return;
  try {
    const data = await apiGet('/overview', { range: state.range });
    const current = state.namespace;
    while (nsSelect.options.length > 1) nsSelect.remove(1);
    for (const ns of data.namespaces || []) {
      const opt = document.createElement('option');
      opt.value = ns;
      opt.textContent = ns;
      nsSelect.appendChild(opt);
    }
    if (current) nsSelect.value = current;
  } catch (err) {
    /* fail-open: namespace filter keeps the static "全部" option */
  }
}

bindControls();
populateNamespaces();
route();
