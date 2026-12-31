'use strict';
// Host smoke: every bridge call made while executing a tool or preflight hook
// must carry the DSH session id, never a model-supplied session_id argument.
const assert = require('node:assert/strict');
const { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } = require('node:fs');
const { tmpdir } = require('node:os');
const { join, resolve } = require('node:path');
const { pathToFileURL } = require('node:url');

const bundleDir = __dirname;
const integrationRoot = resolve(bundleDir, '..');
const defaultPython = join(integrationRoot, '.venv', 'Scripts', 'python.exe');
const python = process.argv[2] || (existsSync(defaultPython) ? defaultPython : 'python');

function argValue(args, flag) {
  const index = args.indexOf(flag);
  return index >= 0 ? args[index + 1] : undefined;
}

async function main() {
  const temp = mkdtempSync(join(tmpdir(), 'tap-host-session-'));
  try {
    const stub = join(temp, 'stub_bridge.py');
    const callsFile = join(temp, 'calls.jsonl');
    writeFileSync(stub, [
      'import json',
      'import sys',
      'from pathlib import Path',
      "with Path(__file__).with_name('calls.jsonl').open('a', encoding='utf-8') as handle:",
      '    handle.write(json.dumps(sys.argv[1:]) + "\\n")',
      'print(json.dumps({"ok": True, "results": [], "injected_tools": []}))',
      '',
    ].join('\n'));

    const host = await import(pathToFileURL(join(bundleDir, 'index.js')).href);
    const tools = new Map();
    const handlers = new Map();
    host.apply({
      tools: { register(tool) { tools.set(tool.name, tool); } },
      on(name, handler) { handlers.set(name, handler); },
      logger: { info() {}, warn() {} },
    }, { python, script: stub, dataDir: temp, dashboard: { enabled: false } });

    const search = tools.get('tool_asset_search');
    const ingest = tools.get('tool_asset_ingest');
    const modelArgs = { session_id: 'model-supplied' };
    await search.execute({ query: 'session smoke probe', ...modelArgs }, {
      agent: { session: { id: 'sess-node-smoke' } },
    });
    await ingest.execute({
      tool_name: 'session_probe',
      protocol: 'native_python',
      code: 'def session_probe(x: int) -> int:\n    return x + 1\n',
      ...modelArgs,
    }, { agent: { session: { id: 'sess-node-smoke' } } });
    await search.execute({ query: 'fallback probe' }, { agent: { id: 'agent-fallback' } });

    const preflight = handlers.get('agent/pre-step');
    assert.equal(typeof preflight, 'function', 'preflight hook registered');
    await preflight({
      agent: { session: { id: 'sess-node-smoke' } },
      messages: [{ role: 'user', content: [{ type: 'text', text: 'find the session probe tool' }] }],
    }, async () => ({ kind: 'enter', messages: [] }));

    const calls = readFileSync(callsFile, 'utf8').trim().split(/\r?\n/).map(JSON.parse);
    assert.equal(calls.length, 4, 'all four bridge calls ran');
    const offset = calls[0][0] === '--data-dir' ? 2 : 0;
    assert.equal(calls[0][offset], 'search');
    assert.equal(argValue(calls[0], '--session-id'), 'sess-node-smoke');
    assert.ok(!calls[0].includes('model-supplied'), 'host overrides model session_id');
    assert.equal(calls[1][offset], 'ingest');
    assert.equal(argValue(calls[1], '--session-id'), 'sess-node-smoke');
    assert.ok(!calls[1].includes('model-supplied'), 'ingest ignores model session_id');
    assert.equal(calls[2][offset], 'search');
    assert.equal(argValue(calls[2], '--session-id'), 'agent-fallback');
    assert.equal(calls[3][offset], 'search');
    assert.equal(argValue(calls[3], '--session-id'), 'sess-node-smoke');
    assert.equal(calls[3].at(-1), 'find the session probe tool');
    console.log('host session smoke: OK');
  } finally {
    rmSync(temp, { recursive: true, force: true });
  }
}

main().catch((error) => {
  console.error('FAIL: ' + (error && error.stack ? error.stack : String(error)));
  process.exitCode = 1;
});
