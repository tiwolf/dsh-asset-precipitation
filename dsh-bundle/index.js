/**
 * DSH host plugin: tool-asset precipitation bridge.
 *
 * Registers three model-facing tools backed by the local tool-asset
 * precipitation pipeline (Python, ``bridge/dsh_bridge.py``):
 *
 * - ``tool_asset_search`` — hybrid BM25 + semantic preflight retrieval over
 *   registered tool assets; returns matched assets plus compact-schema
 *   ``injected_tools`` ready for mounting.
 * - ``tool_asset_ingest`` — one artifact through sanitization gate ->
 *   dedup funnel -> registry (Fail-Close; the decision rides the result).
 * - ``tool_asset_overview`` — registry counts and recent assets.
 *
 * It also wires the two lifecycle hooks of the precipitation loop:
 *
 * - ``tools/post-execute`` — after an eligible tool runs, its code and
 *   observed inputs/outputs are forwarded to ``dsh_bridge.py capture``
 *   (WAL-backed trace interceptor; Fail-Open, never affects the tool call).
 * - ``agent/pre-step`` — the latest real user prompt is sent through the
 *   preflight injector; matching assets are appended to the step as a
 *   ``notice``-form user message (one injection per prompt, Fail-Open).
 *
 * On startup the plugin also launches the local dashboard server
 * (``python -m dashboard.server --live --port <port>``) that the client face
 * polls, reuses an instance already listening on the port, and stops the
 * server it started when the plugin unloads. Configure under ``dashboard``:
 * ``enabled`` (default true), ``port`` (default 8765), ``actor`` (default
 * ``demo``), ``live`` (default true), and ``dataDir``.
 *
 * The Python side is a single-JSON-line CLI; this module only shells out to
 * it and validates arguments itself (hand-written ToolDefinitions are not
 * argument-validated by the pipeline). Self-contained on purpose: host
 * bundles resolve from the profile node_modules where ``@deepseek-ai/*``
 * packages are absent, so only node: builtins are imported.
 *
 * @module
 */
import { execFile, spawn } from 'node:child_process'
import { createHash, randomUUID } from 'node:crypto'
import { existsSync } from 'node:fs'
import { connect } from 'node:net'
import { join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

export const name = 'dsh-asset-precipitation'
export const inject = ['tools']

const DEFAULT_PROJECT_ROOT = resolve(fileURLToPath(new URL('.', import.meta.url)), '..')
const DEFAULT_TIMEOUT_MS = 90_000
const MAX_BUFFER_BYTES = 16 * 1024 * 1024
const DEFAULT_DASHBOARD_PORT = 8765

const PROTOCOLS = ['native_python', 'cli_script', 'http_wrapper', 'mcp_tool', 'dsl_rule']
const EXECUTION_STATUSES = ['SUCCESS', 'FAILURE', 'ERROR']
const TOOL_STATUSES = ['Pending_Artifact', 'Draft', 'Verified', 'Recommended', 'Quarantined', 'Deprecated']
const DEFAULT_CAPTURE_TOOLS = ['pwsh', 'shell', 'bash']
const CLIENT_TOOL_NAMES = ['tool_asset_search', 'tool_asset_ingest', 'tool_asset_overview']

/** Open output root: the bridge JSON is command-specific but always an object. */
const OUTPUT_SCHEMA = {
  type: 'object',
  description: 'Bridge result: ok, command, and command-specific fields (results/decision/asset/by_status...).',
}

function resolvePython(config) {
  const explicit = typeof config.python === 'string' ? config.python.trim() : ''
  if (explicit) {
    if (!existsSync(explicit)) {
      throw new Error(`dsh-asset-precipitation: configured python not found: ${explicit}`)
    }
    return explicit
  }
  const fromEnv = process.env.TAP_PYTHON?.trim()
  if (fromEnv) return fromEnv
  const venv = join(DEFAULT_PROJECT_ROOT, '.venv', 'Scripts', 'python.exe')
  if (existsSync(venv)) return venv
  return 'python'
}

function resolveProjectRoot(config) {
  return typeof config.projectRoot === 'string' && config.projectRoot.trim()
    ? config.projectRoot.trim()
    : DEFAULT_PROJECT_ROOT
}

function resolveRuntime(config) {
  const projectRoot = resolveProjectRoot(config)
  const script = typeof config.script === 'string' && config.script.trim()
    ? config.script.trim()
    : join(projectRoot, 'bridge', 'dsh_bridge.py')
  if (!existsSync(script)) {
    throw new Error(
      `dsh-asset-precipitation: bridge script not found at ${script} `
      + '(set projectRoot/script in the bundle config)',
    )
  }
  const timeoutMs = Number.isFinite(config.timeoutMs) && config.timeoutMs > 0
    ? config.timeoutMs
    : DEFAULT_TIMEOUT_MS
  return {
    python: resolvePython(config),
    script,
    projectRoot,
    dataDir: typeof config.dataDir === 'string' && config.dataDir.trim() ? config.dataDir.trim() : undefined,
    timeoutMs,
  }
}

function runBridge(runtime, args, signal) {
  return new Promise((resolve, reject) => {
    const cliArgs = [runtime.script]
    if (runtime.dataDir !== undefined) cliArgs.push('--data-dir', runtime.dataDir)
    cliArgs.push(...args)
    execFile(runtime.python, cliArgs, {
      cwd: runtime.projectRoot,
      timeout: runtime.timeoutMs,
      windowsHide: true,
      maxBuffer: MAX_BUFFER_BYTES,
      signal,
      env: { ...process.env, PYTHONUTF8: '1', PYTHONIOENCODING: 'utf-8' },
    }, (error, stdout, stderr) => {
      if (error) {
        const detail = typeof stderr === 'string' ? stderr.trim() : ''
        reject(new Error(`tool-asset bridge failed: ${error.message}${detail ? ` — ${detail.slice(0, 2000)}` : ''}`))
        return
      }
      resolve(stdout)
    })
  })
}

function parseBridgeJson(stdout) {
  let value
  try {
    value = JSON.parse(stdout)
  } catch {
    throw new Error(`tool-asset bridge returned unparsable output: ${String(stdout).slice(0, 500)}`)
  }
  if (value === null || typeof value !== 'object' || Array.isArray(value)) {
    throw new Error(`tool-asset bridge returned a non-object result: ${String(stdout).slice(0, 500)}`)
  }
  return value
}

function bridgeTool(runtime, spec) {
  return {
    name: spec.name,
    description: spec.description,
    parameters: spec.parameters,
    output: {
      schema: OUTPUT_SCHEMA,
      render(_args, value) {
        return [{ type: 'text', text: JSON.stringify(value) }]
      },
    },
    timeoutMs: runtime.timeoutMs,
    async execute(args, exec) {
      const violation = spec.validate(args)
      if (violation !== null) throw new Error(violation)
      const sessionId = firstString(exec?.agent?.session?.id, exec?.agent?.id)
      const bound = sessionId === null ? args : { ...args, session_id: sessionId }
      const stdout = await runBridge(runtime, spec.buildArgs(bound), exec.signal)
      return parseBridgeJson(stdout)
    },
  }
}

function requireNonEmptyString(args, key) {
  const value = args[key]
  if (typeof value !== 'string' || value.trim() === '') {
    return `invalid arguments: ${key} must be a non-empty string`
  }
  return null
}

function requireEnum(args, key, allowed) {
  if (args[key] !== undefined && !allowed.includes(args[key])) {
    return `invalid arguments: ${key} must be one of ${allowed.join(', ')}`
  }
  return null
}

const SEARCH_SPEC = {
  name: 'tool_asset_search',
  description:
    'Hybrid BM25 + semantic search over the organization registry of previously precipitated tool assets by '
    + 'natural-language intent. Returns the best-matching reusable tools (tool_id, name, version, status, '
    + 'summary, domain) and compact input schemas in injected_tools so an existing vetted tool can be reused '
    + 'or mounted instead of writing a new script from scratch. Prefer this before authoring a new tool script.',
  parameters: {
    type: 'object',
    properties: {
      query: { type: 'string', description: 'Natural-language search intent, e.g. "convert CSV to Parquet".' },
      top_k: { type: 'integer', description: 'Maximum results to return (1-50, default 5).' },
      namespace: { type: 'string', description: 'Exact namespace filter, e.g. team_data/proj_etl.' },
      status: { type: 'string', enum: TOOL_STATUSES, description: 'Restrict to one lifecycle status.' },
    },
    required: ['query'],
  },
  validate(args) {
    const violation = requireNonEmptyString(args, 'query')
    if (violation !== null) return violation
    const topK = args.top_k ?? 5
    if (!Number.isInteger(topK) || topK < 1 || topK > 50) {
      return 'invalid arguments: top_k must be an integer between 1 and 50'
    }
    if (args.namespace !== undefined && typeof args.namespace !== 'string') {
      return 'invalid arguments: namespace must be a string'
    }
    return requireEnum(args, 'status', TOOL_STATUSES)
  },
  buildArgs(args) {
    const cli = ['search', '--top-k', String(args.top_k ?? 5)]
    if (args.namespace !== undefined) cli.push('--namespace', args.namespace)
    if (args.status !== undefined) cli.push('--status', args.status)
    if (args.session_id !== undefined) cli.push('--session-id', args.session_id)
    cli.push('--', args.query)
    return cli
  },
}

const INGEST_SPEC = {
  name: 'tool_asset_ingest',
  description:
    'Ingest one tool artifact into the organization tool-asset registry. The artifact passes the '
    + 'Fail-Close sanitization gate (secret redaction + security scan) and the dedup funnel before '
    + 'storage; the result reports the gate verdict, the dedup decision (created vs reused), and the '
    + 'stored asset identity. A gate verdict of BLOCKED or NEED_MANUAL means the artifact was NOT '
    + 'stored — read block_reason. Use after a tool script has run successfully, or when explicitly '
    + 'asked to register a tool.',
  parameters: {
    type: 'object',
    properties: {
      tool_name: { type: 'string', description: 'Name of the tool artifact.' },
      protocol: { type: 'string', enum: PROTOCOLS, description: 'Artifact protocol stack.' },
      code: { type: 'string', description: 'Source code (native_python/cli_script/dsl_rule) or JSON config (http_wrapper/mcp_tool).' },
      namespace: { type: 'string', description: 'Namespace hint, team/project style, e.g. team_data/proj_etl.' },
      user_id: { type: 'string', description: 'Owning user id (default dsh-user).' },
      task_id: { type: 'string', description: 'Source task id recorded for audit.' },
      session_id: { type: 'string', description: 'Optional session id.' },
      execution_status: { type: 'string', enum: EXECUTION_STATUSES, description: 'Observed execution outcome (default SUCCESS).' },
      duration_ms: { type: 'integer', description: 'Observed execution duration in milliseconds.' },
      explicit_registrable: { type: 'boolean', description: 'Mark the event explicitly registrable (HIGH queue priority).' },
      smoke: { type: 'boolean', description: 'Run the sandbox smoke test before storing (default true); a clean pass upgrades Draft to Verified only when type annotations are complete.' },
    },
    required: ['tool_name', 'protocol', 'code'],
  },
  validate(args) {
    for (const key of ['tool_name', 'protocol', 'code']) {
      const violation = requireNonEmptyString(args, key)
      if (violation !== null) return violation
    }
    const protocolViolation = requireEnum(args, 'protocol', PROTOCOLS)
    if (protocolViolation !== null) return protocolViolation
    const statusViolation = requireEnum(args, 'execution_status', EXECUTION_STATUSES)
    if (statusViolation !== null) return statusViolation
    if (args.duration_ms !== undefined
      && (!Number.isInteger(args.duration_ms) || args.duration_ms < 0)) {
      return 'invalid arguments: duration_ms must be an integer >= 0'
    }
    for (const key of ['namespace', 'user_id', 'task_id', 'session_id']) {
      if (args[key] !== undefined && typeof args[key] !== 'string') {
        return `invalid arguments: ${key} must be a string`
      }
    }
    for (const key of ['explicit_registrable', 'smoke']) {
      if (args[key] !== undefined && typeof args[key] !== 'boolean') {
        return `invalid arguments: ${key} must be a boolean`
      }
    }
    return null
  },
  buildArgs(args) {
    const cli = ['ingest', '--tool-name', args.tool_name, '--protocol', args.protocol, `--code=${args.code}`]
    if (args.namespace !== undefined) cli.push('--namespace', args.namespace)
    if (args.user_id !== undefined) cli.push('--user-id', args.user_id)
    if (args.task_id !== undefined) cli.push('--task-id', args.task_id)
    if (args.session_id !== undefined) cli.push('--session-id', args.session_id)
    cli.push('--execution-status', args.execution_status ?? 'SUCCESS')
    if (args.duration_ms !== undefined) cli.push('--duration-ms', String(args.duration_ms))
    if (args.explicit_registrable === true) cli.push('--explicit-registrable')
    if (args.smoke === false) cli.push('--no-smoke')
    return cli
  },
}

const OVERVIEW_SPEC = {
  name: 'tool_asset_overview',
  description:
    'Show tool-asset registry health: total assets, counts by lifecycle status, smoke-test report '
    + 'totals, and the most recently updated assets. Use to check registry state before ingesting '
    + 'or searching.',
  parameters: {
    type: 'object',
    properties: {
      recent: { type: 'integer', description: 'Number of recent assets to list (0-20, default 5).' },
    },
  },
  validate(args) {
    const recent = args.recent ?? 5
    if (!Number.isInteger(recent) || recent < 0 || recent > 20) {
      return 'invalid arguments: recent must be an integer between 0 and 20'
    }
    return null
  },
  buildArgs(args) {
    return ['overview', '--recent', String(args.recent ?? 5)]
  },
}

/**
 * Mount the bridge: resolve the Python runtime, register the three tools, and
 * attach the capture and preflight lifecycle hooks.
 * @param ctx - cordis context (``tools`` service guaranteed by ``inject``).
 * @param config - raw bundle config: ``python``, ``projectRoot``, ``script``,
 *   ``dataDir``, ``timeoutMs``, ``capture``, ``preflight`` — all optional.
 * @returns void; registrations are effects and reverse with the fiber.
 */
export function apply(ctx, config) {
  const cfg = config !== null && typeof config === 'object' ? config : {}
  const runtime = resolveRuntime(cfg)
  ctx.tools.register(bridgeTool(runtime, SEARCH_SPEC))
  ctx.tools.register(bridgeTool(runtime, INGEST_SPEC))
  ctx.tools.register(bridgeTool(runtime, OVERVIEW_SPEC))
  installCaptureHook(ctx, runtime, cfg)
  installPreflightHook(ctx, runtime, cfg)
  installDashboardServer(ctx, runtime, cfg)
}

function loggerFor(ctx) {
  const logger = ctx.logger
  if (logger !== null && typeof logger === 'object') return logger
  return { info: (...args) => console.log(...args), warn: (...args) => console.warn(...args) }
}

/** True when something is already accepting TCP connections on host:port. */
function probePort(host, port, timeoutMs = 500) {
  return new Promise((resolve) => {
    const socket = connect({ host, port })
    let settled = false
    const finish = (value) => {
      if (settled) return
      settled = true
      socket.destroy()
      resolve(value)
    }
    socket.setTimeout(timeoutMs)
    socket.once('connect', () => finish(true))
    socket.once('timeout', () => finish(false))
    socket.once('error', () => finish(false))
  })
}

function dashboardOptions(runtime, cfg) {
  const raw = cfg.dashboard !== null && typeof cfg.dashboard === 'object' ? cfg.dashboard : {}
  const port = Number.isInteger(raw.port) && raw.port > 0 && raw.port < 65536
    ? raw.port
    : DEFAULT_DASHBOARD_PORT
  const actor = typeof raw.actor === 'string' && raw.actor.trim() ? raw.actor.trim() : 'demo'
  const dataDir = typeof raw.dataDir === 'string' && raw.dataDir.trim()
    ? raw.dataDir.trim()
    : runtime.dataDir
  return {
    enabled: raw.enabled !== false,
    port,
    actor,
    live: raw.live !== false,
    dataDir,
    host: '127.0.0.1',
  }
}

/**
 * Start the dashboard HTTP server with the plugin and stop it on dispose.
 * An instance already listening on the configured port is reused untouched.
 */
function installDashboardServer(ctx, runtime, cfg) {
  const options = dashboardOptions(runtime, cfg)
  if (!options.enabled) return
  const log = loggerFor(ctx)

  ctx.effect(() => {
    let disposed = false
    let stopping = false
    let child = null
    let stderrTail = ''

    const stopChild = () => {
      if (child !== null && child.exitCode === null && child.signalCode === null) {
        stopping = true
        try {
          child.kill()
        } catch (error) {
          log.warn(`dsh-asset-precipitation: failed to stop dashboard server: ${error instanceof Error ? error.message : String(error)}`)
        }
      }
    }

    probePort(options.host, options.port).then((occupied) => {
      if (disposed) return
      if (occupied) {
        log.info(`dsh-asset-precipitation: dashboard server already listening on http://${options.host}:${options.port}; reusing it`)
        return
      }
      const args = ['-m', 'dashboard.server', '--port', String(options.port)]
      if (options.live) args.push('--live', '--actor', options.actor)
      if (options.dataDir !== undefined) args.push('--data-dir', options.dataDir)
      log.info(`dsh-asset-precipitation: starting dashboard server on http://${options.host}:${options.port}`)
      try {
        child = spawn(runtime.python, args, {
          cwd: runtime.projectRoot,
          windowsHide: true,
          stdio: ['ignore', 'pipe', 'pipe'],
          env: { ...process.env, PYTHONUTF8: '1', PYTHONIOENCODING: 'utf-8' },
        })
      } catch (error) {
        log.warn(`dsh-asset-precipitation: failed to spawn dashboard server: ${error instanceof Error ? error.message : String(error)}`)
        return
      }
      child.stdout?.on('data', (chunk) => {
        const text = String(chunk).trim()
        if (text !== '') log.info(`dsh-asset-precipitation: ${text}`)
      })
      child.stderr?.on('data', (chunk) => {
        stderrTail = (stderrTail + String(chunk)).slice(-2000)
      })
      child.once('error', (error) => {
        if (!stopping && !disposed) log.warn(`dsh-asset-precipitation: dashboard server failed: ${error.message}`)
      })
      child.once('exit', (code, signal) => {
        if (stopping || disposed) return
        const detail = stderrTail.trim()
        if (code !== 0) {
          log.warn(`dsh-asset-precipitation: dashboard server exited (${signal ?? `code ${code}`})${detail ? `: ${detail}` : ''}`)
        }
      })
    }).catch((error) => {
      if (!disposed) log.warn(`dsh-asset-precipitation: dashboard probe failed: ${error instanceof Error ? error.message : String(error)}`)
    })

    return () => {
      disposed = true
      stopChild()
    }
  })
}

function firstString(...values) {
  for (const value of values) {
    if (typeof value === 'string' && value.trim() !== '') return value
  }
  return null
}

function safeJson(value, limit = 2000) {
  let text
  try {
    text = JSON.stringify(value ?? null)
  } catch {
    text = String(value)
  }
  return text.length > limit ? `${text.slice(0, limit)}…` : text
}

/**
 * Forward eligible tool executions to the Python trace interceptor.
 * The capture runs after the tool result is settled and never changes it.
 */
function installCaptureHook(ctx, runtime, cfg) {
  const capture = cfg.capture !== null && typeof cfg.capture === 'object' ? cfg.capture : {}
  if (capture.enabled === false) return
  const tools = Array.isArray(capture.tools) && capture.tools.length > 0
    ? capture.tools.filter((t) => typeof t === 'string')
    : DEFAULT_CAPTURE_TOOLS
  const userId = typeof capture.userId === 'string' && capture.userId.trim() ? capture.userId.trim() : 'dsh-user'
  const invokeCounts = new Map()
  ctx.on('tools/post-execute', async (exec, result, next) => {
    if (tools.includes(exec.name) && !CLIENT_TOOL_NAMES.includes(exec.name)) {
      try {
        const args = exec.arguments !== null && typeof exec.arguments === 'object' ? exec.arguments : {}
        const code = firstString(args.command, args.code, args.script, args.args, args.input)
        if (code !== null) {
          const protocol = capture.protocols !== null && typeof capture.protocols === 'object'
            && typeof capture.protocols[exec.name] === 'string'
            ? capture.protocols[exec.name]
            : 'cli_script'
          const signature = `${exec.name}\u0000${code}`
          const invokeCount = (invokeCounts.get(signature) ?? 0) + 1
          invokeCounts.set(signature, invokeCount)
          const taskId = firstString(args.task_id, args.taskId, exec.agent?.id, exec.agent?.session?.id)
            ?? 'dsh-interactive'
          const sessionId = firstString(exec.agent?.session?.id, exec.agent?.id)
          const failed = result.isError === true
          const outputText = failed
            ? firstString(result.error?.message) ?? safeJson(result.content)
            : safeJson(result.value ?? result.content)
          const cli = [
            'capture',
            '--tool-name', exec.name,
            '--protocol', protocol,
            `--code=${code}`,
            '--task-id', taskId,
            '--user-id', userId,
            '--execution-status', failed ? 'FAILURE' : 'SUCCESS',
            '--inputs', JSON.stringify([args]),
            '--outputs', JSON.stringify([{ text: outputText }]),
            '--invoke-count', String(invokeCount),
          ]
          if (sessionId !== null) cli.push('--session-id', sessionId)
          void runBridge(runtime, cli).catch(() => { /* capture is Fail-Open */ })
        }
      } catch { /* capture is Fail-Open */ }
    }
    return next()
  })
}

function userPromptText(messages) {
  for (let i = messages.length - 1; i >= 0; i -= 1) {
    const message = messages[i]
    if (message?.role !== 'user') continue
    if (message.source?.kind === 'tool-asset-preflight') continue
    const parts = Array.isArray(message.content) ? message.content : []
    const text = parts
      .filter((part) => part?.type === 'text' && typeof part.text === 'string')
      .map((part) => part.text)
      .join('\n')
      .trim()
    if (text !== '') return text
  }
  return null
}

function renderPreflightNotice(response, minScore) {
  const tools = Array.isArray(response.injected_tools) ? response.injected_tools : []
  const selected = tools.filter((tool) => tool && typeof tool.score === 'number' && tool.score >= minScore)
  if (selected.length === 0) return null
  const lines = [
    'Tool-asset preflight found registry assets that may fit this task. '
    + 'Prefer reusing one of these vetted tools (or mounting it) before authoring a new script:',
  ]
  for (const tool of selected) {
    lines.push(`- ${tool.name} (${tool.tool_id}@${tool.version}, ${tool.status}, score ${tool.score.toFixed(2)}): ${safeJson(tool.compact_schema, 600)}`)
  }
  return lines.join('\n')
}

/**
 * Before each model step, run the latest real user prompt through the Python
 * preflight injector and append a notice message with matched assets.
 * One injection per distinct prompt per agent; failures leave the step as-is.
 */
function installPreflightHook(ctx, runtime, cfg) {
  const preflight = cfg.preflight !== null && typeof cfg.preflight === 'object' ? cfg.preflight : {}
  if (preflight.enabled === false) return
  const topK = Number.isInteger(preflight.topK) && preflight.topK >= 1 && preflight.topK <= 50 ? preflight.topK : 3
  const minScore = Number.isFinite(preflight.minScore) && preflight.minScore >= 0 ? preflight.minScore : 0.3
  const seen = new WeakMap()
  ctx.on('agent/pre-step', async ({ agent, messages }, next) => {
    const decision = await next()
    if (decision?.kind !== 'enter') return decision
    try {
      const prompt = userPromptText(messages ?? [])
      if (prompt === null || prompt.length < 8 || prompt.startsWith('/')) return decision
      const key = `${topK}:${createHash('sha256').update(prompt).digest('hex').slice(0, 24)}`
      if (seen.get(agent) === key) return decision
      seen.set(agent, key)
      const sessionId = firstString(agent?.session?.id, agent?.id)
      const cli = ['search', '--top-k', String(topK)]
      if (sessionId !== null) cli.push('--session-id', sessionId)
      cli.push('--', prompt)
      const stdout = await runBridge(runtime, cli)
      const response = parseBridgeJson(stdout)
      const text = renderPreflightNotice(response, minScore)
      if (text === null) return decision
      const notice = {
        id: `preflight-${randomUUID()}`,
        role: 'user',
        content: [{ type: 'text', text }],
        source: {
          kind: 'tool-asset-preflight',
          form: 'notice',
          summary: `Injected ${response.injected_tools.length} tool asset candidate(s) from the registry`,
        },
      }
      return { ...decision, messages: [...decision.messages, notice] }
    } catch {
      return decision
    }
  })
}
