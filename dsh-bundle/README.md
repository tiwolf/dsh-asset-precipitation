# dsh-asset-precipitation

English | [中文](README.zh.md)

## Summary

### Plugin positioning and overview

The Tool Asset Precipitation and Governance plugin (`dsh-asset-precipitation`) is a local DeepSeek Harness plugin that turns commands and scripts observed repeatedly and successfully during agent execution into searchable, reusable, and governable tool assets, and recommends existing assets to the model before later tasks begin. The plugin consists of the host plugin `dsh-bundle`, the Python bridge `bridge/dsh_bridge.py`, governance pipelines such as redaction and deduplication, and a local dashboard. The asset registry, smoke reports, invocation records, and audit chain live in local SQLite files under `%LOCALAPPDATA%\dsh-tool-asset-precipitation` on Windows or `~/.local/share/dsh-tool-asset-precipitation` elsewhere. The current implementation targets a single local machine and single user; the dashboard listens on `127.0.0.1` only and serves as a locally runnable, auditable tool-asset governance base rather than a multi-tenant online service.

### Core capabilities

- **Execution capture and trigger filtering**: The host listens to `tools/post-execute` and by default captures only commands from `pwsh`, `shell`, and `bash` (extendable through `capture.tools`), sending the command text, observed inputs and outputs, execution status, and task/session information to the bridge. The bridge interceptor accepts an event only when execution succeeded, the artifact exposes an independent input/output contract, and the same task invoked it at least twice (or the trace is explicitly marked `@registrable`). Accepted events are appended to `trace_wal.jsonl`; rejected traces are audited as `TOOL_CAPTURE_REJECTED` and counted under "capture filtered". The capture path is Fail-Open throughout and never affects the original tool call.
- **Retrieval and preflight injection**: `tool_asset_search` and the `agent/pre-step` hook share one retrieval stack: BM25 and a local TF-IDF vector tier fused with RRF and then reranked, with optional `namespace` and lifecycle-status filters. Injected compact schemas obey a budget of at most 400 tokens per tool and 2,000 tokens in total. Preflight applies only to the latest real user input of at least 8 characters that does not start with `/`, injects at most once per distinct input, keeps Top-3 candidates scoring at least 0.3 by default, and appends them as a `notice`-form user message before the step. If the vector tier fails, retrieval degrades to BM25 only and reports `degraded`.
- **Governed ingestion**: `tool_asset_ingest` runs normalization and redaction (secrets become `${ENV_VAR}` and populate `required_env_vars`), a static security scan, a three-level dedup funnel (exact hash, structural signature, semantic), and an optional sandbox smoke test. The gate is Fail-Close: `BLOCKED` (high-severity findings or an unavailable engine) and `NEED_MANUAL` (medium findings) are never stored, and `BLOCKED` events are also written to the `degraded_spool.jsonl` dead-letter spool. Only `PASS` reaches dedup. An identical fingerprint counts as reuse of the existing asset and increments its hit count; a dependency-only change commits a minor SemVer upgrade; a new asset starts at `0.1.0` in `Draft`. A different-logic asset colliding on a name in the same namespace gets a `_v2`-style suffix. A clean smoke test with complete type annotations upgrades the asset to `Verified`; otherwise it stays `Draft`. Ingestion, blocks, and dedup decisions are recorded in the audit chain.
- **Registry overview and audit**: `tool_asset_overview` returns the asset total, counts by lifecycle status, smoke-report totals, and the most recently updated assets. `record-invocation` is available only as a CLI subcommand; it records real invocations, execution success or failure, and saved tokens, and updates the asset's invocation and success counts, without being registered as a model tool. Audit records are appended through a forward SHA-256 hash chain and cannot be edited or deleted; their integrity can be verified through the dashboard API.
- **Visual dashboard**: The in-session "Tool Assets" view shows KPI cards, status/protocol/domain distributions, a precipitation trend, an asset leaderboard, an activity stream polling every 3 seconds, and a drill-down asset lineage drawer; the activity stream supports all/reuse-only/anomaly-only filters, loading older records, and error retry. The standalone local page at `http://127.0.0.1:8765/` provides an effectiveness overview, a leaderboard and health view (including an invocation-frequency × success-rate quadrant matrix, asset lineage details, and status actions), and a review workbench, with 7-day/30-day/custom ranges, namespace filtering, CSV export, and audit-chain verification.

### Usage

The plugin requires Python 3.11 or newer with `pydantic` (`pytest` is also needed for tests) and a working DeepSeek Harness installation with the `dsh` command. Create a virtual environment in the plugin directory and install the Python dependencies:

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

From the repository root, install the `dsh-bundle` directory that declares `dsh.bundle` into the target profile, then start that profile. Replace `pnpm dsh` with `dsh` when the CLI is installed globally:

```powershell
pnpm dsh plugin --profile <profile> add ./integrations/tool-asset-precipitation/dsh-bundle
pnpm dsh --profile <profile>
```

After startup, the plugin registers three model tools and enables the capture and preflight hooks by default. It also starts the dashboard server on `127.0.0.1:8765` (reusing an existing listener when the port is occupied, and stopping only the process it started when the plugin unloads). Open the "Tool Assets" view in a session or visit `http://127.0.0.1:8765/` directly.

| Entry | Key parameters | Purpose |
| --- | --- | --- |
| `tool_asset_search` | `query` (required), `top_k` (1–50, default 5), `namespace`, `status` | Hybrid retrieval returning asset summaries and compact `injected_tools` schemas |
| `tool_asset_ingest` | `tool_name`, `protocol`, `code` (required); `namespace`, `execution_status`, `smoke` (default true), etc. | Runs gate, dedup, and smoke before storing; returns `gate`, `decision`, `asset`, and `smoke` |
| `tool_asset_overview` | `recent` (0–20, default 5) | Returns asset total, status distribution, smoke totals, and recent assets |
| `agent/pre-step` | Latest real user input (length ≥ 8, not starting with `/`) | Automatically searches and injects candidate asset hints before the step, once per input |
| `tools/post-execute` | Tools in `capture.tools` (default `pwsh`, `shell`, `bash`) | Captures successful executions into filtering and the WAL queue |

Override plugin configuration in the profile's `cordis.patch.yml` by plugin row id. The main options are:

| Option | Default | Description |
| --- | --- | --- |
| `python` | `TAP_PYTHON`, else `<default project root>/.venv/Scripts/python.exe`, else `python` on `PATH` | Python interpreter path |
| `projectRoot` | Absolute path of `integrations/tool-asset-precipitation` in the current repository | Root directory for Python modules and the bridge script |
| `script` | `<projectRoot>/bridge/dsh_bridge.py` | Bridge script path |
| `dataDir` | Resolved from `TAP_DATA_DIR`, then `%LOCALAPPDATA%\dsh-tool-asset-precipitation` | Data directory |
| `timeoutMs` | `90000` | Timeout for one bridge call |
| `capture.enabled` | `true` | Enables execution capture |
| `capture.tools` | `["pwsh", "shell", "bash"]` | Tool names captured |
| `capture.protocols` | `cli_script` unless specified | Per-tool protocol mapping |
| `preflight.enabled` | `true` | Enables preflight retrieval injection |
| `preflight.topK` / `preflight.minScore` | `3` / `0.3` | Injected candidate count and minimum score |
| `dashboard.enabled` / `port` / `actor` / `live` | `true` / `8765` / `demo` / `true` | Dashboard switch, port, default actor, and live-data mode |
| `dashboard.dataDir` | Same as `dataDir` | Dashboard data directory |

```yaml
- id: dsh-asset-precipitation
  config:
    projectRoot: E:/Codes/deepseek-harness/integrations/tool-asset-precipitation
    python: E:/Codes/deepseek-harness/integrations/tool-asset-precipitation/.venv/Scripts/python.exe
    dashboard:
      port: 8765
      actor: demo
```

The `TAP_DATA_DIR` environment variable overrides the data directory, and `TAP_PYTHON` supplies the interpreter path when `python` is not configured. Setting both `TAP_JUDGE_BASE_URL` and `TAP_JUDGE_API_KEY` enables the online OpenAI-compatible semantic-equivalence judge (`TAP_JUDGE_MODEL`, default `deepseek-chat`); otherwise the offline signature judge is used.

You can also run the dashboard server or bridge commands directly from the plugin directory for troubleshooting and offline checks:

```powershell
.venv\Scripts\python.exe -m dashboard.server --live --actor demo --port 8765 --data-dir C:\path\to\data
.venv\Scripts\python.exe bridge/dsh_bridge.py --data-dir C:\path\to\data overview --recent 5
.venv\Scripts\python.exe bridge/dsh_bridge.py --data-dir C:\path\to\data record-invocation --tool-id <tool_id> --success --tokens-saved 2000
```

### Tips and caveats

- **Two different failure policies**: Capture, preflight injection, and dashboard startup are Fail-Open; their failures never block the main task. The ingestion gate is Fail-Close; an unavailable engine or a blocking verdict never stores an asset. After calling `tool_asset_ingest`, inspect `gate` and `block_reason` instead of relying on `ok`, which only means the bridge call succeeded, not that the asset was written to the registry.
- **Capture is not automatic ingestion**: `tools/post-execute` only appends accepted events to the `trace_wal.jsonl` queue; the plugin contains no resident consumer that drains that queue automatically. Ingestion happens through `tool_asset_ingest` or `bridge/dsh_bridge.py ingest`, which run the gate, dedup, and smoke pipeline.
- **Metric semantics**: Retrieval hits in the dashboard come from `TOOL_REUSED` audit records written by `search` and only mean the asset appeared in search results, not that it was actually called. When a statistics window contains no `InvocationRecord`, reuse rate, reuse success, tokens saved, work hours saved, reuse events, and the trend are estimated from audit reuse-success events (2,000 tokens per event by default; work hours treat 2,000 tokens as one hour). The overview defaults to a 7-day window, the activity stream is real-time and unbounded, and the session view filters by the current session, so activity counts may differ from overview values. Use `record-invocation` to write real invocation records; when present, metrics prefer invocation records.
- **Session binding by the host**: For both tool arguments and hook inputs, the host overwrites `session_id` with the current Agent session, so a `session_id` supplied by the model does not take effect; ownership and filtering follow the session ID provided by the host.
- **Default paths and platform limits**: `DEFAULT_PROJECT_ROOT` is an absolute path on the current development machine, and the default `.venv` fallback also assumes the Windows directory layout. After moving the repository, changing machines, or running on a non-Windows system, configure `projectRoot` and `python` (or set `TAP_PYTHON`) and use the interpreter from the platform's virtual environment.
- **Dashboard is local-only**: The dashboard binds `127.0.0.1` only, and CORS allows only loopback origins and `dsh-app://`. The built-in panel always requests `http://127.0.0.1:8765` as `actor=demo`; changing `dashboard.port` or `dashboard.actor` does not update the panel, so keep the defaults or query the matching port and API directly. The default `demo` account is registered as Maintainer; do not expose the port to untrusted networks. If the port is already occupied by another process, the plugin reuses that listener and does not close it on unload.
- **Treat the data directory as sensitive**: The data directory contains the registry, invocation records, audit chain, and `trace_wal.jsonl`, which stores raw captured commands, inputs, and outputs; redaction during ingestion does not rewrite the WAL, and the directory may keep growing. Restrict access, back it up, and never commit it to version control; stop the plugin and confirm a backup before clearing or resetting it.
