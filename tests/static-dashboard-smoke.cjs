/* Static dashboard render smoke: runs dashboard/static/app.js against a tiny
 * fake DOM and asserts that the top KPI cards stay visible when audit log
 * hits exist but no real tool invocation was recorded.
 *
 * Run: node tests/static-dashboard-smoke.cjs
 */
'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

class DomNode {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.attrs = {};
    this.className = '';
    this.style = {};
    this.hidden = false;
    this._text = '';
  }
  appendChild(child) {
    this.children.push(child);
    return child;
  }
  removeChild(child) {
    const idx = this.children.indexOf(child);
    if (idx >= 0) this.children.splice(idx, 1);
    return child;
  }
  get firstChild() {
    return this.children[0] || null;
  }
  setAttribute(key, value) {
    this.attrs[key] = value;
  }
  addEventListener() {}
  get textContent() {
    return this._text + this.children.map((child) => child.textContent).join('');
  }
  set textContent(value) {
    this._text = String(value);
    this.children = [];
  }
}

function loadApp() {
  const nodesById = new Map();
  const document = {
    body: new DomNode('body'),
    createElement(tag) {
      return new DomNode(tag);
    },
    createElementNS(_ns, tag) {
      return new DomNode(tag);
    },
    createTextNode(value) {
      const node = new DomNode('#text');
      node.textContent = value;
      return node;
    },
    getElementById(id) {
      if (!nodesById.has(id)) nodesById.set(id, new DomNode('div'));
      return nodesById.get(id);
    },
  };
  const source = fs.readFileSync(
    path.join(__dirname, '..', 'dashboard', 'static', 'app.js'),
    'utf8'
  );
  const trimmed = source.slice(0, source.lastIndexOf('\nbindControls();'));
  const context = vm.createContext({ document, console, URLSearchParams });
  vm.runInContext(trimmed, context, { filename: 'dashboard/static/app.js' });
  return { context, app: document.getElementById('app') };
}

function walk(node, visit) {
  visit(node);
  for (const child of node.children) walk(child, visit);
}

function cardMap(app) {
  const values = new Map();
  walk(app, (node) => {
    if (node.className !== 'card') return;
    const title = node.children.find((child) => child.tag === 'h3');
    const value = node.children.find((child) => child.className === 'kpi-value');
    if (title && value) values.set(title.textContent, value.textContent);
  });
  return values;
}

function makeOverview(overrides) {
  return {
    kpis: Object.assign({
      cumulative_assets: 0,
      status_distribution: [],
      total_tool_calls: 0,
      reuse_success_calls: 0,
      reuse_rate: null,
      tokens_saved: 0,
      work_hours_saved: 0,
      dedup_intercepts: 0,
      dedup_by_level: {},
      retrieval_hits: 0,
      capture_filtered: 0,
    }, overrides || {}),
    trends: [],
    domain_distribution: [],
    protocol_distribution: [],
  };
}

async function render(overview) {
  const { context, app } = loadApp();
  context.fetch = async () => ({ ok: true, status: 200, json: async () => overview });
  await context.renderOverview();
  return app;
}

async function main() {
  // Hits-only: log has hits, but no invocation records and no assets.
  let app = await render(makeOverview({ retrieval_hits: 7, capture_filtered: 2 }));
  let cards = cardMap(app);
  assert.equal(cards.get('检索命中'), '7');
  assert.equal(cards.get('捕获过滤'), '2');
  assert.equal(cards.get('累计沉淀工具数'), '0');
  assert.equal(cards.get('团队整体复用率'), '-');
  assert.equal(cards.get('估算节省 Token'), '-');
  assert.equal(cards.get('复用成功'), '-');
  assert.equal(app.textContent.includes('暂无统计数据'), false, 'hits must not collapse the page');
  walk(app, (node) => {
    assert.equal(node.textContent.includes('暂无调用数据'), false);
  });
  assert.ok(app.children.some((child) => child.className.includes('charts')));

  // Assets exist but no invocations: reuse-rate style metrics are '-', hits still shown.
  app = await render(makeOverview({
    cumulative_assets: 2,
    status_distribution: [{ status: 'draft', count: 2 }],
    retrieval_hits: 10,
    capture_filtered: 3,
    dedup_intercepts: 4,
    dedup_by_level: { 0: 4 },
  }));
  cards = cardMap(app);
  assert.equal(cards.get('检索命中'), '10');
  assert.equal(cards.get('捕获过滤'), '3');
  assert.equal(cards.get('三级去重拦截次数'), '4');
  assert.equal(cards.get('团队整体复用率'), '-');
  assert.equal(cards.get('节省工时'), '-');
  assert.equal(cards.get('复用事件'), '-');

  // Fully empty: cards render and only then the empty-statistics state appears.
  app = await render(makeOverview());
  cards = cardMap(app);
  assert.equal(cards.size, 10);
  assert.equal(cards.get('检索命中'), '0');
  assert.equal(cards.get('团队整体复用率'), '-');
  assert.equal(app.textContent.includes('暂无统计数据'), true);

  console.log('ALL STATIC DASHBOARD SMOKE CHECKS PASSED');
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
