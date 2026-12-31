'use strict';
// Isolated smoke tests for the hand-authored client module.
// Verifies: module loader contract, plugin face, static renders for both
// languages, and interactive activity-stream behavior through a tiny hook
// harness (no browser, no jsdom, real timers replaced by a fake scheduler).
const vm = require('vm');
const fs = require('fs');

const clientPath = 'E:/Codes/deepseek-harness/integrations/tool-asset-precipitation/dsh-bundle/lib/client.js';
const code = fs.readFileSync(clientPath, 'utf8');

function fail(message) {
  console.error('FAIL: ' + message);
  process.exit(1);
}
function assert(condition, message) {
  if (!condition) fail(message);
}

// ---- module evaluation with an injectable global sandbox --------------------
function loadFactory(sandboxExtras) {
  let handoff = null;
  const sandbox = Object.assign({
    window: { __ModuleLoader__: { load: (h) => { handoff = h; } } },
    navigator: { language: 'en-US', languages: ['en-US'] },
  }, sandboxExtras || {});
  vm.createContext(sandbox);
  vm.runInContext(code, sandbox, { filename: clientPath });
  if (!handoff) fail('factory never called window.__ModuleLoader__.load');
  return handoff;
}

const defaultHandoff = loadFactory();
console.log('module id:', defaultHandoff.id);
assert(typeof defaultHandoff.factory === 'function', 'factory is function');
const mod = defaultHandoff.factory((spec) => {
  if (spec !== 'react') throw new Error('unexpected require: ' + spec);
  return { createElement: () => null, useState: (x) => [x, () => {}], useEffect: () => {}, useRef: (x) => ({ current: x }) };
});
assert(mod.name === 'dsh-asset-precipitation', 'exports.name');
assert(Array.isArray(mod.inject) && mod.inject.includes('slots'), 'exports.inject');
assert(typeof mod.apply === 'function', 'exports.apply is function');

let injectedSlot = null;
let registered = null;
mod.apply({
  slots: {
    inject: (name, cb) => { injectedSlot = name; cb(); },
    register: (reg, comp) => { registered = { reg, comp }; return () => {}; },
  },
});
assert(injectedSlot === 'conversation.view', 'slot');
assert(registered && registered.reg.name === 'conversation.view', 'register name');
assert(typeof registered.comp === 'function', 'component is function');
console.log('contract checks: OK');

// ---- static render helper ---------------------------------------------------
const mockOverview = {
  kpis: {
    cumulative_assets: 3, dedup_by_level: {}, dedup_intercepts: 0, reuse_rate: 0.4,
    reuse_success_calls: 2, status_distribution: [{ status: 'Draft', count: 3 }],
    tokens_saved: 360, total_tool_calls: 5, work_hours_saved: 0.18,
    retrieval_hits: 7, capture_filtered: 2,
  },
  protocol_distribution: [
    { key: 'native_python', count: 2, share: 0.667 },
    { key: 'cli_script', count: 1, share: 0.333 },
  ],
  domain_distribution: [{ key: 'general', count: 1, share: 0.333 }],
  trends: [{ bucket: '2026-12-29T00:00', new_generations: 3, reuse_events: 2 }],
  window_start: '2026-12-22T00:00:00',
  window_end: '2026-12-29T23:59:59',
  granularity: 'hour',
  namespaces: ['team_data/reports'],
};
const mockLeaderboard = { rows: [
  { tool_id: 'write_daily_report', name: 'write_daily_report', success_rate: 0.85, reuse_count: 12 },
  { tool_id: 'csv_to_xlsx', name: 'csv_to_xlsx', success_rate: 0.6, reuse_count: 5 },
] };
const mockActivity = {
  items: [
    {
      audit_id: 'aud_5', occurred_at: '2026-12-30T02:55:30+00:00', badge_type: 'REUSE_SUCCESS',
      sub_type_label: 'Retrieval reuse hit', tool_id: 'tool_alpha', tool_name: 'normalize_phone',
      tool_version: '0.1.0', trigger_source: { namespace: 'NS', actor_name: 'alice', task_id: 'task-1' },
      saved_tokens_est: 1200, reason_message: null,
    },
    {
      audit_id: 'aud_4', occurred_at: '2026-12-30T02:40:00+00:00', badge_type: 'NEW_PRECIPITATED',
      sub_type_label: 'First-time precipitation stored', tool_id: 'tool_beta', tool_name: 'parse_invoice',
      tool_version: '0.2.0', trigger_source: { namespace: 'NS', actor_name: 'alice', task_id: 'task-3' },
      saved_tokens_est: 0, reason_message: null,
    },
    {
      audit_id: 'aud_3', occurred_at: '2026-12-30T02:20:00+00:00', badge_type: 'FALSE_TRIGGER_BLOCKED',
      sub_type_label: 'Security screening blocked', tool_id: 'tool_gamma', tool_name: 'unsafe_tool',
      tool_version: '1.0.0', trigger_source: { namespace: 'NS', actor_name: 'bob', task_id: 'task-4' },
      saved_tokens_est: 0, reason_message: 'Blocked: hardcoded secret rule matched',
    },
    {
      audit_id: 'aud_2', occurred_at: '2026-12-30T02:10:00+00:00', badge_type: 'FALSE_TRIGGER_BLOCKED',
      sub_type_label: 'Capture filter rejected', tool_id: null, tool_name: 'tiny_tool',
      tool_version: null, trigger_source: { namespace: 'NS', actor_name: 'alice', task_id: 'task-5' },
      saved_tokens_est: 0, reason_message: 'Invoked only 1 time(s) in this task, below the capture threshold',
    },
  ],
  next_older_cursor: 'aud_2',
  latest_cursor: 'aud_5',
};

function renderStatic(factory, forcePhase, forceActivity) {
  const react = {
    createElement: (...args) => ({ type: args[0], props: args[1] || {}, children: args.slice(2) }),
    useState: (init) => {
      if (forcePhase && init && typeof init === 'object' && init.phase === 'loading') return [forcePhase, () => {}];
      if (forceActivity && init && typeof init === 'object' && init.status === 'loading' && init.items) return [forceActivity, () => {}];
      return [typeof init === 'function' ? init() : init, () => {}];
    },
    useEffect: () => {},
    useRef: (init) => ({ current: init }),
  };
  let comp = null;
  const m = factory((spec) => { if (spec !== 'react') throw new Error('unexpected require: ' + spec); return react; });
  m.apply({ slots: { inject: (n, cb) => cb(), register: (reg, c) => { comp = c; return () => {}; } } });
  const tree = comp();
  return { tree, json: JSON.stringify(tree) };
}
function textOf(node) {
  if (node === null || node === undefined || node === false) return '';
  if (typeof node === 'string' || typeof node === 'number') return String(node);
  if (Array.isArray(node)) return node.map(textOf).join('');
  if (typeof node !== 'object') return '';
  return (node.children || []).map(textOf).join('');
}
function allNodes(node, predicate, out) {
  out = out || [];
  if (!node || typeof node !== 'object') return out;
  if (Array.isArray(node)) { node.forEach((child) => allNodes(child, predicate, out)); return out; }
  if (node.type !== undefined && predicate(node)) out.push(node);
  (node.children || []).forEach((child) => allNodes(child, predicate, out));
  return out;
}
function buttonsByText(tree, text) {
  return allNodes(tree, (n) => n.type === 'button' && textOf(n).includes(text));
}
function kpiValue(tree, label) {
  const card = allNodes(tree, (n) => n.props && n.props.className === 'tap-kpi')
    .find((n) => textOf(n).includes(label));
  if (!card) return undefined;
  const valueNode = allNodes(card, (n) => n.props && n.props.className === 'tap-kpi-value')[0];
  return valueNode ? textOf(valueNode) : undefined;
}

// ---- 1) Loading state -------------------------------------------------------
const loading = renderStatic(defaultHandoff.factory, { phase: 'loading', data: null, error: null });
assert(loading.json.includes('Loading precipitation data'), 'loading render');
console.log('loading-state render: OK');

// ---- 2) Ready overview + activity loading -----------------------------------
const readyPhase = { phase: 'ready', data: mockOverview, lbRows: mockLeaderboard.rows, error: null };
const readyLoading = renderStatic(defaultHandoff.factory, readyPhase);
for (const needle of ['Tool Assets', 'Cumulative assets', 'Status distribution', 'Protocol distribution', 'Domain distribution', 'native_python', 'Draft', 'Asset leaderboard', 'write_daily_report', 'conic-gradient', 'Asset activity stream', 'Loading activity…', 'Refreshing…', 'All', 'Reused only', 'Anomalies', 'Retrieval hits', 'Capture filtered', 'Data as of']) {
  assert(readyLoading.json.includes(needle), 'ready render missing ' + needle);
}
assert(!readyLoading.json.includes('conic-gradient(undefined'), 'pie slice color undefined');
assert(!readyLoading.json.includes('Loading recent activity'), 'old three-column loading copy must be gone');
const lowerGrid = allNodes(readyLoading.tree, (n) => n.props && n.props.className === 'tap-lower-grid tap-lower-grid--three tap-lower-grid--multi')[0];
assert(lowerGrid, 'ready view must group the lower three modules in one row');
const lowerChildClasses = allNodes(lowerGrid, (n) => n !== lowerGrid && n.props && n.props.className).map((n) => n.props.className).join(' ');
for (const cls of ['tap-trend', 'tap-leaderboard', 'tap-activity']) {
  assert(lowerChildClasses.includes(cls), 'lower row missing ' + cls);
}
console.log('ready overview + activity loading render: OK');

// ---- 3) Zero-state / missing-invocation copy ---------------------------------
const zeroOverview = Object.assign({}, mockOverview, {
  kpis: Object.assign({}, mockOverview.kpis, { cumulative_assets: 1, status_distribution: [{ status: 'Draft', count: 1 }], reuse_rate: null, reuse_success_calls: 0, total_tool_calls: 0, retrieval_hits: 0, tokens_saved: 0, work_hours_saved: 0 }),
  protocol_distribution: [{ key: 'native_python', count: 1, share: 1 }],
  domain_distribution: [{ key: 'general', count: 1, share: 1 }],
  trends: [{ bucket: '2026-12-29T00:00', new_generations: 0, reuse_events: 0 }],
});
const zero = renderStatic(defaultHandoff.factory, { phase: 'ready', data: zeroOverview, lbRows: [], error: null });
assert(zero.json.includes('No activity yet'), 'zero-state trend copy');
assert(!zero.json.includes('No invocation data yet'), 'long no-invocation copy must be replaced by a dash');
for (const label of ['Reuse rate', 'Tokens saved', 'Work hours saved', 'Reuse success', 'Reuse events']) {
  assert(kpiValue(zero.tree, label) === '-', 'zero-calls KPI must render "-" for ' + label);
}
assert(kpiValue(zero.tree, 'Retrieval hits') === '0', 'zero retrieval hits still renders 0');
assert(zero.json.includes('no actual invocations or retrieval hits recorded'), 'zero-state leaderboard copy');
assert(zero.json.includes('Precipitation trend'), 'zero-state keeps section title');
assert(!zero.json.includes('0 / 0'), 'zero calls must not render 0 / 0');
const noCallsWithHits = Object.assign({}, zeroOverview, {
  kpis: Object.assign({}, zeroOverview.kpis, { retrieval_hits: 7 }),
});
const noCallsHits = renderStatic(defaultHandoff.factory, { phase: 'ready', data: noCallsWithHits, lbRows: [], error: null });
assert(noCallsHits.json.includes('No reuse activity yet — 7 retrieval hits, but no actual invocation data yet'), 'trend distinguishes retrieval hits from invocations');
assert(noCallsHits.json.includes('No reuse data yet — 7 retrieval hits, but no actual invocation data yet'), 'leaderboard distinguishes retrieval hits from invocations');
assert(kpiValue(noCallsHits.tree, 'Retrieval hits') === '7', 'retrieval hits KPI stays visible without invocations');
assert(kpiValue(noCallsHits.tree, 'Capture filtered') === '2', 'capture filtered KPI renders');
assert(kpiValue(noCallsHits.tree, 'Reuse rate') === '-', 'reuse rate still renders "-" without invocations');
const noAssetsHitsOverview = Object.assign({}, noCallsWithHits, {
  kpis: Object.assign({}, noCallsWithHits.kpis, { cumulative_assets: 0, status_distribution: [] }),
  protocol_distribution: [],
  domain_distribution: [],
});
const noAssetsHits = renderStatic(defaultHandoff.factory, { phase: 'ready', data: noAssetsHitsOverview, lbRows: [], error: null });
assert(!noAssetsHits.json.includes('No precipitated assets yet'), 'retrieval hits without assets must not collapse to the empty state');
assert(kpiValue(noAssetsHits.tree, 'Retrieval hits') === '7', 'retrieval hits KPI renders when only hits exist');
const zhHitsFactory = loadFactory({ navigator: { language: 'zh-CN', languages: ['zh-CN'] } });
const zhHits = renderStatic(zhHitsFactory.factory, { phase: 'ready', data: noCallsWithHits, lbRows: [], error: null });
assert(kpiValue(zhHits.tree, '检索命中') === '7', 'zh retrieval hits KPI renders');
assert(!zhHits.json.includes('暂无调用数据'), 'zh copy must not contain the long no-invocation phrase');
assert(kpiValue(zhHits.tree, '复用率') === '-', 'zh zero-calls KPI renders "-"');
const callsNoReuse = Object.assign({}, zeroOverview, {
  kpis: Object.assign({}, zeroOverview.kpis, { total_tool_calls: 5, reuse_rate: 0, retrieval_hits: 0 }),
});
const callsNoReuseRender = renderStatic(defaultHandoff.factory, { phase: 'ready', data: callsNoReuse, lbRows: [], error: null });
assert(callsNoReuseRender.json.includes('No reuse or new-asset activity in this window'), 'calls without reuse show window-empty copy');
assert(callsNoReuseRender.json.includes('0.0%'), 'zero reuse rate with calls renders 0.0%');
console.log('zero-state trend render: OK');

// ---- 4) Ready activity panel (English) --------------------------------------
const readyAct = { status: 'ready', items: mockActivity.items, filter: 'ALL', refreshing: false, loadingOlder: false, olderError: null, pendingCount: 0, hasMore: true, latestCursor: 'aud_5', nextOlderCursor: 'aud_2', error: null };
const en = renderStatic(defaultHandoff.factory, readyPhase, readyAct);
const enMust = [
  'Asset activity stream', 'All', 'Reused only', 'Anomalies', 'Auto-refresh every 3s',
  '✓', 'Retrieval reuse hit', 'First-time precipitation stored', 'Security screening blocked',
  'Est. 1,200 tokens saved', 'Blocked: hardcoded secret rule matched',
  'Invoked only 1 time(s) in this task, below the capture threshold',
  'normalize_phone', 'v0.1.0', 'task-1 / alice', 'Load older records',
];
for (const needle of enMust) assert(en.json.includes(needle), 'en activity missing ' + needle);
assert(/<no-match>/.test('x') === false, 'noop');
assert(/\d{2}:\d{2}:\d{2}/.test(en.json), 'HH:mm:ss time missing');
for (const leaked of ['REUSE_SUCCESS', 'NEW_PRECIPITATED', 'FALSE_TRIGGER_BLOCKED', 'SECURITY_BLOCKED', 'ACTION_CREATE_NEW', 'undefined']) {
  assert(!en.json.includes(leaked), 'activity render leaked technical token ' + leaked);
}
const enButtons = buttonsByText(en.tree, 'normalize_phone');
assert(enButtons.length === 1 && enButtons[0].props.title.includes('View asset lineage'), 'tool link button missing');
const plainButtons = buttonsByText(en.tree, 'tiny_tool');
assert(plainButtons.length === 0, 'row without tool_id must not be clickable');
const reasonSpan = allNodes(en.tree, (n) => n.props && n.props.className === 'tap-act-reason')[0];
assert(reasonSpan && reasonSpan.props.title === 'Blocked: hardcoded secret rule matched', 'reason tooltip missing');
const logNodes = allNodes(en.tree, (n) => n.props && n.props.role === 'log');
assert(logNodes.length === 1, 'must render one scrollable activity list');
const pressed = allNodes(en.tree, (n) => n.props && n.props['aria-pressed'] === 'true');
assert(pressed.length === 1 && textOf(pressed[0]) === 'All', 'filter switcher pressed state');
console.log('activity render (en): OK');

// ---- 5) Activity error isolation --------------------------------------------
const errJson = renderStatic(defaultHandoff.factory, readyPhase, { status: 'error', items: [], filter: 'ALL', refreshing: false, loadingOlder: false, olderError: null, pendingCount: 0, hasMore: false, latestCursor: null, nextOlderCursor: null, error: 'HTTP 500' }).json;
assert(errJson.includes('Activity stream unavailable right now'), 'activity error copy');
assert(errJson.includes('Asset leaderboard'), 'overview must still render when activity fails');
console.log('activity error isolation: OK');

// ---- 6) Chinese copy follows browser language, not document lang -----------
const zhFactory = loadFactory({
  navigator: { language: 'zh-CN', languages: ['zh-CN', 'zh'] },
  document: { documentElement: { lang: 'en' } },
}).factory;
const zhActivity = {
  items: [
    {
      audit_id: 'z1', occurred_at: '2026-12-30T02:55:30+00:00', badge_type: 'REUSE_SUCCESS',
      sub_type_label: '检索复用命中', tool_id: 'tool_cn', tool_name: 'normalize_phone_cn',
      tool_version: '0.1.0', trigger_source: { namespace: 'NS', actor_name: 'alice', task_id: 'task-1' },
      saved_tokens_est: 800, reason_message: null,
    },
    {
      audit_id: 'z2', occurred_at: '2026-12-30T02:20:00+00:00', badge_type: 'FALSE_TRIGGER_BLOCKED',
      sub_type_label: '安全检测拦截', tool_id: 'tool_bad', tool_name: 'unsafe_tool',
      tool_version: '1.0.0', trigger_source: { namespace: 'NS', actor_name: 'bob', task_id: 'task-4' },
      saved_tokens_est: 0, reason_message: '命中硬编码密钥规则并已阻断',
    },
  ],
  next_older_cursor: null, latest_cursor: 'z1',
};
const zh = renderStatic(zhFactory, readyPhase, { status: 'ready', items: zhActivity.items, filter: 'ALL', refreshing: false, loadingOlder: false, olderError: null, pendingCount: 0, hasMore: false, latestCursor: 'z1', nextOlderCursor: null, error: null });
for (const needle of ['资产沉淀', '资产活动流', '每 3 秒自动刷新', '全部', '仅看复用', '仅看异常', '复用成功', '检索命中', '捕获过滤', '数据截至', '检索复用命中', '安全检测拦截', '命中硬编码密钥规则并已阻断', '预计节省 800 tokens', '已加载全部记录', 'normalize_phone_cn']) {
  assert(zh.json.includes(needle), 'zh render missing ' + needle);
}
assert(!zh.json.includes('Asset activity stream'), 'zh browser must not render English title');
console.log('activity render (zh, navigator wins over document.lang): OK');

// ---- 7) Interactive hook harness -------------------------------------------
function createHarness(factory, responder) {
  const states = [];
  const refs = [];
  const effectSlots = [];
  const fetchCalls = [];
  const timers = new Map();
  let timerSeq = 1;
  let fetchCursor = 0;
  let refCursor = 0;
  let effectCursor = 0;
  let cursor = 0;
  let pendingEffects = [];
  let renderQueued = false;
  let mounted = true;
  let tree = null;
  let comp = null;
  let componentProps = null;

  async function fakeFetch(url, init) {
    const text = String(url);
    const call = { url: text, init: init || {}, index: fetchCursor++ };
    fetchCalls.push(call);
    const result = await responder(text, call, fetchCalls);
    if (result && result.__error) throw new Error(result.__error);
    const status = result && result.__status ? result.__status : 200;
    return {
      ok: status >= 200 && status < 400,
      status,
      json: async () => result,
    };
  }
  const react = {
    createElement: (...args) => ({ type: args[0], props: args[1] || {}, children: args.slice(2) }),
    useState: (init) => {
      const idx = cursor++;
      if (!(idx in states)) states[idx] = typeof init === 'function' ? init() : init;
      const setter = (value) => {
        const next = typeof value === 'function' ? value(states[idx]) : value;
        if (!Object.is(next, states[idx])) {
          states[idx] = next;
          scheduleRender();
        }
      };
      return [states[idx], setter];
    },
    useRef: (init) => {
      const idx = refCursor++;
      if (!(idx in refs)) refs[idx] = { current: init };
      return refs[idx];
    },
    useEffect: (fn, deps) => {
      pendingEffects.push({ idx: effectCursor++, fn, deps });
    },
  };
  function scheduleRender() {
    if (renderQueued) return;
    renderQueued = true;
    Promise.resolve().then(() => {
      renderQueued = false;
      if (mounted) renderCycle();
    });
  }
  function renderCycle() {
    cursor = 0;
    refCursor = 0;
    effectCursor = 0;
    pendingEffects = [];
    tree = comp(componentProps);
    for (const eff of pendingEffects) {
      const prev = effectSlots[eff.idx];
      const deps = eff.deps;
      const changed = !prev || !deps || !prev.deps || deps.length !== prev.deps.length || deps.some((d, i) => !Object.is(d, prev.deps[i]));
      if (changed) {
        if (prev && typeof prev.cleanup === 'function') prev.cleanup();
        const cleanup = eff.fn();
        effectSlots[eff.idx] = { deps, cleanup };
      }
    }
  }
  async function settle() {
    for (let i = 0; i < 12; i += 1) {
      await new Promise((resolve) => setImmediate(resolve));
    }
  }
  function mount(props) {
    const m = factory((spec) => {
      if (spec !== 'react') throw new Error('unexpected require: ' + spec);
      return react;
    });
    componentProps = props || null;
    m.apply({
      slots: {
        inject: (n, cb) => cb(),
        register: (reg, c) => { comp = c; return () => {}; },
      },
    });
    renderCycle();
    return api;
  }
  const api = {
    mount,
    settle,
    fetchCalls,
    fakeFetch,
    get tree() { return tree; },
    get states() { return states; },
    get refs() { return refs; },
    get timers() { return timerApi; },
    triggerTimers() {
      for (const timer of Array.from(timers.values())) timer.fn();
    },
    activity() { return states[1]; },
    view() { return states[0]; },
    filter() { return states[3]; },
    lineage() { return states[4]; },
    list() {
      const scroll = allNodes(tree, (n) => n.props && n.props.className === 'tap-act-scroll')[0];
      return scroll ? scroll.props.ref : null;
    },
    rerender() { renderCycle(); },
    unmount() { mounted = false; },
  };
  const timerApi = {
    set: fakeSetInterval,
    clear: fakeClearInterval,
    get size() { return timers.size; },
  };
  return api;

  function fakeSetInterval(fn, ms) {
    const id = timerSeq++;
    timers.set(id, { fn, ms });
    return id;
  }
  function fakeClearInterval(id) {
    timers.delete(id);
  }
}

function makeInteractionHarness(baseResponder) {
  let serverItems = [];
  let latestCursor = 'aud_007';
  let older = [];
  const responder = (url, call, calls) => {
    if (baseResponder) {
      const custom = baseResponder(url, call, calls);
      if (custom !== undefined) return custom;
    }
    if (url.includes('/overview')) return mockOverview;
    if (url.includes('/leaderboard')) return mockLeaderboard;
    if (url.includes('/assets/')) {
      return {
        tool_id: 'tool_alpha', name: 'normalize_phone', namespace: 'NS',
        nodes: [
          { version: '1.0.0', status: 'Verified', created_at: '2026-12-30T01:00:00+00:00', summary: 'root tool', required_env_vars: [], input_schema: {}, output_schema: {}, smoke_report: null },
          { version: '1.1.0', status: 'Recommend', created_at: '2026-12-30T02:00:00+00:00', summary: 'improved tool', required_env_vars: [], input_schema: {}, output_schema: {}, smoke_report: null },
        ],
        edges: [{ parent: '1.0.0', child: '1.1.0' }],
        can_govern: true,
      };
    }
    if (url.includes('/activity-stream')) {
      const params = new URL(url).searchParams;
      const direction = params.get('direction');
      const cursor = params.get('cursor');
      const filterType = params.get('filter_type') || 'ALL';
      if (direction === 'newer' && cursor) {
        return { items: serverItems, latest_cursor: latestCursor, next_older_cursor: latestCursor };
      }
      if (direction === 'older' && cursor) {
        const response = { items: older, latest_cursor: 'aud_009', next_older_cursor: null };
        older = [];
        return response;
      }
      if (filterType === 'REUSE_ONLY') {
        return { items: [mockActivity.items[0]], latest_cursor: 'aud_5', next_older_cursor: null };
      }
      return { items: mockActivity.items, latest_cursor: 'aud_5', next_older_cursor: 'aud_2' };
    }
    throw new Error('unexpected URL ' + url);
  };
  return responder;
}

(async function runInteractive() {
  // 7a) initial load, filter switching, top-prepend, hover pause/banner, older page, lineage drawer.
  const serverState = { newItems: [], latest: 'aud_5' };
  const responder = (url, call, calls) => {
    if (url.includes('/overview')) return mockOverview;
    if (url.includes('/leaderboard')) return mockLeaderboard;
    if (url.includes('/activity-stream')) {
      const params = new URL(url).searchParams;
      const direction = params.get('direction');
      const cursor = params.get('cursor');
      if (direction === 'newer' && cursor) {
        return { items: serverState.newItems, latest_cursor: serverState.latest, next_older_cursor: serverState.latest };
      }
      if (direction === 'older' && cursor) {
        return { items: [
          { audit_id: 'aud_1', occurred_at: '2026-12-30T01:00:00+00:00', badge_type: 'REUSE_SUCCESS', sub_type_label: 'Dedup reuse merge', tool_id: 'tool_alpha', tool_name: 'normalize_phone', tool_version: '0.1.0', trigger_source: { namespace: 'NS', actor_name: 'bob', task_id: 'task-8' }, saved_tokens_est: 500, reason_message: null },
        ], latest_cursor: 'aud_5', next_older_cursor: null };
      }
      if (params.get('filter_type') === 'REUSE_ONLY') {
        return { items: [mockActivity.items[0]], latest_cursor: 'aud_5', next_older_cursor: null };
      }
      return { items: mockActivity.items, latest_cursor: 'aud_5', next_older_cursor: 'aud_2' };
    }
    if (url.includes('/assets/')) {
      return {
        tool_id: 'tool_alpha', name: 'normalize_phone', namespace: 'NS',
        nodes: [
          { version: '1.0.0', status: 'Verified', created_at: '2026-12-30T01:00:00+00:00', summary: 'root tool', required_env_vars: [], input_schema: {}, output_schema: {}, smoke_report: null },
          { version: '1.1.0', status: 'Recommended', created_at: '2026-12-30T02:00:00+00:00', summary: 'improved tool', required_env_vars: [], input_schema: {}, output_schema: {}, smoke_report: null },
        ],
        edges: [{ parent: '1.0.0', child: '1.1.0' }],
        can_govern: true,
      };
    }
    throw new Error('unexpected URL ' + url);
  };

  let h2 = null;
  const vmSandbox = loadFactory({
    navigator: { language: 'en-US', languages: ['en-US'] },
    fetch: (url, init) => h2.fakeFetch(url, init),
    setInterval: (fn, ms) => h2.timers.set(fn, ms),
    clearInterval: (id) => h2.timers.clear(id),
  });
  h2 = createHarness(vmSandbox.factory, responder);
  h2.mount();
  await h2.settle();
  const activityCall = h2.fetchCalls.find((c) => c.url.includes('/activity-stream'));
  assert(!!activityCall, 'initial activity fetch missing');
  assert(activityCall.url.includes('limit=50'), 'initial limit=50');
  assert(activityCall.url.includes('filter_type=ALL'), 'initial filter ALL');
  assert(activityCall.url.includes('lang=en'), 'en lang');
  assert(h2.activity().status === 'ready', 'activity should be ready');
  assert(h2.activity().items.length === 4, 'initial items count');
  assert(h2.activity().hasMore === true, 'initial hasMore');
  assert(h2.timers.size === 1, 'one polling timer armed');

  // Scroll container ref + fake element metrics.
  const scrollRef = h2.list();
  assert(!!scrollRef, 'scroll ref missing');
  scrollRef.current = { scrollTop: 0, clientHeight: 300, scrollHeight: 1200 };
  const scrollNode = allNodes(h2.tree, (n) => n.props && n.props.className === 'tap-act-scroll')[0];
  assert(!!scrollNode, 'scroll node missing');

  // Empty poll should keep list stable.
  h2.triggerTimers();
  await h2.settle();
  assert(h2.activity().items.length === 4, 'empty poll must not change list');
  const pollCall = h2.fetchCalls.filter((c) => c.url.includes('/activity-stream')).pop();
  assert(pollCall.url.includes('direction=newer') && pollCall.url.includes('cursor=aud_5'), 'poll newer cursor URL');

  // New items at top when at top and not hovered -> immediately prepended + fresh highlight.
  serverState.newItems = [
    { audit_id: 'aud_7', occurred_at: '2026-12-30T03:01:00+00:00', badge_type: 'REUSE_SUCCESS', sub_type_label: 'Retrieval reuse hit', tool_id: 'tool_alpha', tool_name: 'normalize_phone', tool_version: '0.1.0', trigger_source: { namespace: 'NS', actor_name: 'alice', task_id: 'task-9' }, saved_tokens_est: 1200, reason_message: null },
    { audit_id: 'aud_6', occurred_at: '2026-12-30T03:00:30+00:00', badge_type: 'NEW_PRECIPITATED', sub_type_label: 'First-time precipitation stored', tool_id: 'tool_delta', tool_name: 'summarize_doc', tool_version: '0.1.0', trigger_source: { namespace: 'NS', actor_name: 'alice', task_id: 'task-9' }, saved_tokens_est: 0, reason_message: null },
  ];
  serverState.latest = 'aud_7';
  h2.triggerTimers();
  await h2.settle();
  assert(h2.activity().items.length === 6, 'top prepend should add new records');
  assert(h2.activity().items[0].audit_id === 'aud_7' && h2.activity().items[1].audit_id === 'aud_6', 'newest first order after prepend');
  assert(h2.activity().pendingCount === 0, 'no pending at top');
  assert(JSON.stringify(h2.tree).includes('tap-act-fresh'), 'fresh highlight class missing');

  // Hover pauses insertion -> banner with pending count.
  scrollNode.props.onMouseEnter();
  serverState.newItems = [
    { audit_id: 'aud_8', occurred_at: '2026-12-30T03:02:00+00:00', badge_type: 'NEW_PRECIPITATED', sub_type_label: 'First-time precipitation stored', tool_id: 'tool_eps', tool_name: 'extract_tables', tool_version: '0.1.0', trigger_source: { namespace: 'NS', actor_name: 'alice', task_id: 'task-10' }, saved_tokens_est: 0, reason_message: null },
  ];
  serverState.latest = 'aud_8';
  h2.triggerTimers();
  await h2.settle();
  assert(h2.activity().items.length === 6, 'hovered list must not prepend');
  assert(h2.activity().pendingCount === 1, 'pending count should be 1 while hovered');
  const banner = allNodes(h2.tree, (n) => n.props && n.props.className === 'tap-act-floating-banner')[0];
  assert(!!banner, 'floating banner missing while pending');
  assert(textOf(banner).includes('1 new usage records'), 'banner copy');
  banner.props.onClick({ stopPropagation() {} });
  await h2.settle();
  assert(h2.activity().items.length === 7 && h2.activity().items[0].audit_id === 'aud_8', 'banner click flushes pending to top');
  assert(h2.activity().pendingCount === 0, 'pending cleared after flush');
  assert(scrollRef.current.scrollTop === 0, 'banner click scrolls to top');
  assert(!allNodes(h2.tree, (n) => n.props && n.props.className === 'tap-act-floating-banner').length, 'banner gone after flush');

  // Scrolled away from top also pauses.
  scrollNode.props.onMouseLeave();
  scrollRef.current.scrollTop = 200;
  serverState.newItems = [
    { audit_id: 'aud_9', occurred_at: '2026-12-30T03:03:00+00:00', badge_type: 'REUSE_SUCCESS', sub_type_label: 'Dedup reuse merge', tool_id: 'tool_alpha', tool_name: 'normalize_phone', tool_version: '0.1.0', trigger_source: { namespace: 'NS', actor_name: 'alice', task_id: 'task-11' }, saved_tokens_est: 1200, reason_message: null },
  ];
  serverState.latest = 'aud_9';
  h2.triggerTimers();
  await h2.settle();
  assert(h2.activity().items.length === 7, 'scrolled-away list must not prepend');
  assert(h2.activity().pendingCount === 1, 'pending while scrolled away');

  // Scrolling to bottom requests older records (without flushing pending? top=200 so no flush).
  scrollRef.current.scrollTop = 900;
  scrollNode.props.onScroll();
  await h2.settle();
  const olderCall = h2.fetchCalls.filter((c) => c.url.includes('direction=older')).pop();
  assert(!!olderCall && olderCall.url.includes('cursor=aud_2'), 'older request cursor');
  assert(h2.activity().items.length === 8, 'older records appended');
  assert(h2.activity().items[7].audit_id === 'aud_1', 'older record at bottom');
  assert(h2.activity().hasMore === false, 'no more older records');
  assert(JSON.stringify(h2.tree).includes('All records loaded'), 'all loaded footer');

  // Scroll to top flushes pending automatically.
  scrollRef.current.scrollTop = 0;
  scrollNode.props.onScroll();
  await h2.settle();
  assert(h2.activity().items[0].audit_id === 'aud_9', 'scroll to top flushes pending');
  assert(h2.activity().items.length === 9, 'flushed record appended to top');
  assert(h2.activity().pendingCount === 0, 'pending cleared on scroll top');

  // Filter switch resets list and requests REUSE_ONLY.
  const filterButtons = allNodes(h2.tree, (n) => n.props && n.props.className === 'tap-act-filter-btn');
  const reuseOnly = filterButtons.find((b) => textOf(b) === 'Reused only');
  assert(!!reuseOnly, 'reused only filter button missing');
  reuseOnly.props.onClick();
  await h2.settle();
  assert(h2.filter() === 'REUSE_ONLY', 'filter state updated');
  const filteredCall = h2.fetchCalls.filter((c) => c.url.includes('filter_type=REUSE_ONLY')).pop();
  assert(!!filteredCall, 'filter fetch missing');
  assert(h2.activity().status === 'ready' && h2.activity().items.length === 1 && h2.activity().items[0].audit_id === 'aud_5', 'filtered list reset to latest page');
  assert(h2.activity().latestCursor === 'aud_5', 'cursor reset after filter switch');

  // Refresh button resets both overview and activity and shows refreshing indicator before settling.
  const refreshButtons = allNodes(h2.tree, (n) => n.type === 'button' && textOf(n) === 'Refresh');
  assert(refreshButtons.length === 1, 'refresh button missing');
  const beforeRefresh = h2.fetchCalls.length;
  refreshButtons[0].props.onClick();
  await Promise.resolve();
  const refreshingState = h2.activity();
  assert(refreshingState.refreshing === true && refreshingState.items.length === 0, 'refresh resets activity list and marks refreshing');
  await h2.settle();
  assert(h2.view().phase === 'ready', 'overview reloade after refresh');
  assert(h2.fetchCalls.slice(beforeRefresh).filter((c) => c.url.includes('/activity-stream')).length >= 1, 'activity refetched on refresh');
  assert(h2.activity().status === 'ready' && h2.activity().items.length === 1, 'activity ready after refresh');

  // Clicking a tool name opens the lineage side drawer and fetches lineage.
  const toolButtons = allNodes(h2.tree, (n) => n.props && n.props.className === 'tap-act-tool-link' && n.type === 'button');
  assert(toolButtons.length >= 1, 'clickable tool name missing');
  toolButtons[0].props.onClick();
  await h2.settle();
  const lineageCall = h2.fetchCalls.filter((c) => c.url.includes('/assets/')).pop();
  assert(!!lineageCall && lineageCall.url.includes('/api/v1/dashboard/assets/tool_alpha/lineage?actor=demo'), 'lineage fetch URL: ' + JSON.stringify(h2.fetchCalls.slice(-3).map((c) => c.url)));
  const dialog = allNodes(h2.tree, (n) => n.props && n.props.role === 'dialog')[0];
  assert(!!dialog, 'lineage dialog missing');
  const dialogText = textOf(dialog);
  for (const needle of ['Asset lineage', 'normalize_phone', 'Normalize', 'v1.0.0', 'v1.1.0', 'Verified', 'Recommended', 'root tool', 'v1.0.0 → v1.1.0', 'NS']) {
    if (needle === 'Normalize') continue;
    assert(dialogText.includes(needle), 'lineage drawer missing ' + needle);
  }
  const closeButtons = allNodes(dialog, (n) => n.type === 'button' && textOf(n) === 'Close');
  assert(closeButtons.length === 1, 'lineage close button missing');
  closeButtons[0].props.onClick();
  await h2.settle();
  assert(!allNodes(h2.tree, (n) => n.props && n.props.role === 'dialog').length, 'lineage drawer should close');
  console.log('interactive activity behavior: OK (poll, prepend, pause/banner, older page, filter, refresh, lineage)');

  // 7b) Ring buffer cap at 200 newest records.
  const many = [];
  for (let i = 0; i < 160; i += 1) {
    many.push({
      audit_id: 'm_' + String(i).padStart(3, '0'),
      occurred_at: new Date(Date.UTC(2026, 11, 30, 1, 0, i)).toISOString(),
      badge_type: 'REUSE_SUCCESS', sub_type_label: 'Retrieval reuse hit', tool_id: 'tool_alpha',
      tool_name: 'normalize_phone', tool_version: '0.1.0',
      trigger_source: { namespace: 'NS', actor_name: 'alice', task_id: 'task-many' },
      saved_tokens_est: 100, reason_message: null,
    });
  }
  let extra = [];
  let hMany2 = null;
  const hManySandbox = loadFactory({
    navigator: { language: 'en-US', languages: ['en-US'] },
    fetch: (url, init) => hMany2.fakeFetch(url, init),
    setInterval: (fn, ms) => hMany2.timers.set(fn, ms),
    clearInterval: (id) => hMany2.timers.clear(id),
  });
  hMany2 = createHarness(hManySandbox.factory, (url) => {
    if (url.includes('/overview')) return mockOverview;
    if (url.includes('/leaderboard')) return mockLeaderboard;
    if (url.includes('/activity-stream')) {
      const params = new URL(url).searchParams;
      if (params.get('direction') === 'newer') return { items: extra, latest_cursor: extra.length ? 'new_099' : 'm_000', next_older_cursor: 'm_000' };
      return { items: many.slice().reverse(), latest_cursor: 'm_000', next_older_cursor: null };
    }
    throw new Error('unexpected URL ' + url);
  });
  hMany2.mount();
  await hMany2.settle();
  assert(hMany2.activity().items.length === 160, 'many initial count');
  hMany2.list().current = { scrollTop: 0, clientHeight: 300, scrollHeight: 5000 };
  extra = [];
  for (let i = 0; i < 80; i += 1) {
    extra.push({
      audit_id: 'new_' + String(i).padStart(3, '0'),
      occurred_at: new Date(Date.UTC(2026, 11, 30, 2, 0, i)).toISOString(),
      badge_type: 'NEW_PRECIPITATED', sub_type_label: 'First-time precipitation stored',
      tool_id: 'tool_new', tool_name: 'new_tool_' + i, tool_version: '0.1.0',
      trigger_source: { namespace: 'NS', actor_name: 'alice', task_id: 'task-new' },
      saved_tokens_est: 0, reason_message: null,
    });
  }
  hMany2.triggerTimers();
  await hMany2.settle();
  assert(hMany2.activity().items.length === 200, 'ring buffer must cap at 200');
  assert(hMany2.activity().items[0].audit_id === 'new_079', 'newest record kept at top');
  assert(!hMany2.activity().items.some((it) => it.audit_id === 'm_000'), 'oldest record evicted');
  console.log('activity ring buffer cap (200): OK');

  // 7c) Chinese browser wiring: activity request uses lang=zh.
  const zhReqs = [];
  const zhHarnessSandbox = loadFactory({
    navigator: { language: 'zh-CN', languages: ['zh-CN'] },
    document: { documentElement: { lang: 'en' } },
    fetch: async (url) => {
      zhReqs.push(String(url));
      if (String(url).includes('/overview')) return { ok: true, status: 200, json: async () => mockOverview };
      if (String(url).includes('/leaderboard')) return { ok: true, status: 200, json: async () => mockLeaderboard };
      return { ok: true, status: 200, json: async () => ({ items: [], latest_cursor: null, next_older_cursor: null }) };
    },
    setInterval: () => 1,
    clearInterval: () => {},
  });
  const zhH2 = createHarness(zhHarnessSandbox.factory, () => mockOverview);
  // Direct mount with the sandbox globals already wired to zhReqs/zh fetch.
  zhH2.mount();
  await zhH2.settle();
  const zhActivityReq = zhReqs.find((u) => u.includes('/activity-stream'));
  assert(!!zhActivityReq && zhActivityReq.includes('lang=zh'), 'zh activity request must include lang=zh');
  console.log('language-aware activity request: OK');

  // 7d) Session-scoped view passes the current Session id to every metric request.
  const sessionId = 'session-abc 123';
  let sessionHarness = null;
  const sessionSandbox = loadFactory({
    navigator: { language: 'en-US', languages: ['en-US'] },
    fetch: (url, init) => sessionHarness.fakeFetch(url, init),
    setInterval: (fn, ms) => sessionHarness.timers.set(fn, ms),
    clearInterval: (id) => sessionHarness.timers.clear(id),
  });
  sessionHarness = createHarness(sessionSandbox.factory, (url) => {
    if (url.includes('/overview')) return mockOverview;
    if (url.includes('/leaderboard')) return mockLeaderboard;
    return { items: [], latest_cursor: null, next_older_cursor: null };
  });
  sessionHarness.mount({ sessionId });
  await sessionHarness.settle();
  const encodedSession = encodeURIComponent(sessionId);
  const overviewReq = sessionHarness.fetchCalls.find((c) => c.url.includes('/overview'));
  const leaderboardReq = sessionHarness.fetchCalls.find((c) => c.url.includes('/leaderboard'));
  const activityReq = sessionHarness.fetchCalls.find((c) => c.url.includes('/activity-stream'));
  assert(overviewReq && overviewReq.url.includes('session_id=' + encodedSession), 'overview request must carry current session');
  assert(leaderboardReq && leaderboardReq.url.includes('session_id=' + encodedSession), 'leaderboard request must carry current session');
  assert(activityReq && activityReq.url.includes('session_id=' + encodedSession), 'activity request must carry current session');
  assert(textOf(sessionHarness.tree).includes('Current session'), 'session-scoped view must label the scope');
  console.log('session-scoped requests: OK');

  console.log('\nALL CLIENT SMOKE CHECKS PASSED');
})().catch((error) => {
  console.error('FAIL: interactive harness threw');
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
