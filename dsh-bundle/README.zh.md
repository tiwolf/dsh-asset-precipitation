# 工具资产沉淀与治理插件

[English](README.md) | 中文

## 概述

### 插件定位与简介

工具资产沉淀与治理插件（`dsh-asset-precipitation`）是 DeepSeek Harness 的本地插件，用于把 Agent 执行过程中反复出现且有效的命令与脚本沉淀为可检索、可复用、可治理的工具资产，并在后续任务开始前按需把已有资产推荐给模型。插件由宿主插件 `dsh-bundle`、Python 桥接脚本 `bridge/dsh_bridge.py`、脱敏与查重等治理流水线以及本地看板组成；资产注册表、冒烟报告、调用记录与审计链保存在本地 SQLite 文件中，默认数据目录为 `%LOCALAPPDATA%\dsh-tool-asset-precipitation`（非 Windows 环境为 `~/.local/share/dsh-tool-asset-precipitation`）。当前实现面向单机单用户部署，看板服务仅监听 `127.0.0.1`，定位是可本地运行、可审计的工具资产治理底座，而不是多租户在线服务。

### 核心功能

- **执行捕获与触发过滤**：宿主监听 `tools/post-execute`，默认只捕获 `pwsh`、`shell`、`bash` 的命令（可通过 `capture.tools` 扩展），把命令内容、观察到的输入输出、执行状态以及任务/会话信息发送到桥接层。桥接层的拦截器要求执行成功、产物具备独立的输入输出契约，且同任务内调用次数达到 2 次（或显式标记 `@registrable`）才接受事件；接受的事件写入 `trace_wal.jsonl`，被拒绝的写入 `TOOL_CAPTURE_REJECTED` 审计并计入“捕获过滤”。捕获路径全程 Fail-Open，任何异常都不会影响原始工具调用。
- **检索与前置注入**：`tool_asset_search` 与 `agent/pre-step` 前置钩子共用同一检索栈，按 BM25 与本地 TF-IDF 向量两路 RRF 融合后重排，支持 `namespace` 与生命周期状态过滤，注入的紧凑 Schema 受“单工具 ≤ 400 tokens、总量 ≤ 2,000 tokens”预算约束。前置钩子仅对长度不少于 8 且不以 `/` 开头的最近真实用户输入生效，每个新输入只注入一次，默认取 Top-3 且只保留得分不低于 0.3 的候选，以 `notice` 形式的用户消息附在步骤之前；向量层异常时降级为纯 BM25，并在结果中标记 `degraded`。
- **治理入库**：`tool_asset_ingest` 依次执行规范化与脱敏（密钥替换为 `${ENV_VAR}` 并生成 `required_env_vars`）、静态安全扫描、三级查重（精确哈希、结构签名、语义）以及可选的沙箱冒烟。门禁采用 Fail-Close：`BLOCKED`（高危发现或引擎不可用）与 `NEED_MANUAL`（中危发现）都不会落库，`BLOCKED` 事件还会写入死信队列 `degraded_spool.jsonl`；只有 `PASS` 才进入查重。完全相同指纹计入已有资产复用并累加命中，仅依赖变化按 SemVer 提交小版本升级，新资产从 `0.1.0`、`Draft` 开始；同一命名空间下重名但逻辑不同的资产会追加 `_v2` 等后缀。冒烟通过且类型标注完整时升级为 `Verified`，否则保持 `Draft`。入库、拦截与查重决策都会写入审计链。
- **资产总览与审计**：`tool_asset_overview` 返回资产总数、按生命周期状态的计数、冒烟报告汇总和最近更新的资产；`record-invocation` 仅作为命令行子命令提供，用于记录真实调用、执行成败与节省 Token，并更新资产的调用与成功计数，不注册为模型工具。审计记录通过 SHA-256 前向哈希链追加写入，不支持修改或删除，可通过看板接口核验完整性。
- **可视化看板**：会话内的「资产沉淀」视图展示 KPI 卡片、状态/协议/领域分布、沉淀趋势、资产排行榜、每 3 秒自动刷新的资产活动流以及可下钻的资产血缘抽屉；活动流支持“全部/仅看复用/仅看异常”筛选、加载更早记录和错误重试。独立的本地页面 `http://127.0.0.1:8765/` 提供效能总览、排行榜与健康度（含调用频次 × 执行成功率四象限矩阵、资产血缘详情和状态操作）以及复核工作台，支持 7 天/30 天/自定义时间窗、命名空间过滤、CSV 导出与审计链核验。

### 使用方式

插件运行需要 Python 3.11 及以上版本及 `pydantic`（测试另需 `pytest`），宿主侧需要可用的 DeepSeek Harness 与 `dsh` 命令。在插件目录中创建虚拟环境并安装 Python 依赖：

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

在仓库根目录把包含 `dsh.bundle` 声明的 `dsh-bundle` 目录安装到目标 profile，然后启动该 profile。已全局安装 CLI 时把 `pnpm dsh` 换成 `dsh`：

```powershell
pnpm dsh plugin --profile <profile> add ./integrations/tool-asset-precipitation/dsh-bundle
pnpm dsh --profile <profile>
```

启动后插件会注册三个模型工具，默认启用捕获与前置注入两个生命周期钩子，并在 `127.0.0.1:8765` 启动看板服务（端口已被占用时直接复用现有监听；插件卸载时只关闭自己启动的进程）。在会话中打开「资产沉淀」视图，或直接访问 `http://127.0.0.1:8765/` 即可查看看板。

| 入口 | 关键参数 | 作用 |
| --- | --- | --- |
| `tool_asset_search` | `query`（必填）、`top_k`（1–50，默认 5）、`namespace`、`status` | 混合检索并返回资产摘要与 `injected_tools` 紧凑 Schema |
| `tool_asset_ingest` | `tool_name`、`protocol`、`code`（必填），`namespace`、`execution_status`、`smoke`（默认 true）等 | 经脱敏门禁、查重与冒烟后入库，返回 `gate`、`decision`、`asset`、`smoke` |
| `tool_asset_overview` | `recent`（0–20，默认 5） | 返回资产总数、状态分布、冒烟汇总与最近资产 |
| `agent/pre-step` | 最近真实用户输入（长度 ≥ 8、不以 `/` 开头） | 自动检索并在步骤前注入候选资产提示，每个输入一次 |
| `tools/post-execute` | `capture.tools` 中的工具（默认 `pwsh`、`shell`、`bash`） | 捕获成功执行并送入过滤与 WAL 队列 |

可在 profile 的 `cordis.patch.yml` 中按插件行 id 覆盖配置，主要配置项如下：

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `python` | `TAP_PYTHON`，否则 `<默认项目目录>/.venv/Scripts/python.exe`，最后回退 `PATH` 中的 `python` | Python 解释器路径 |
| `projectRoot` | 当前仓库 `integrations/tool-asset-precipitation` 的绝对路径 | Python 模块与桥接脚本根目录 |
| `script` | `<projectRoot>/bridge/dsh_bridge.py` | 桥接脚本路径 |
| `dataDir` | 未指定时按 `TAP_DATA_DIR`、`%LOCALAPPDATA%\dsh-tool-asset-precipitation` 依次解析 | 数据目录 |
| `timeoutMs` | `90000` | 单次桥接调用超时时间 |
| `capture.enabled` | `true` | 是否启用执行捕获 |
| `capture.tools` | `["pwsh", "shell", "bash"]` | 参与捕获的工具名列表 |
| `capture.protocols` | 未指定时按 `cli_script` | 按工具名指定协议 |
| `preflight.enabled` | `true` | 是否启用前置检索注入 |
| `preflight.topK` / `preflight.minScore` | `3` / `0.3` | 注入候选数量与最低得分 |
| `dashboard.enabled` / `port` / `actor` / `live` | `true` / `8765` / `demo` / `true` | 看板开关、端口、默认用户与实时数据模式 |
| `dashboard.dataDir` | 与 `dataDir` 相同 | 看板数据目录 |

```yaml
- id: dsh-asset-precipitation
  config:
    projectRoot: E:/Codes/deepseek-harness/integrations/tool-asset-precipitation
    python: E:/Codes/deepseek-harness/integrations/tool-asset-precipitation/.venv/Scripts/python.exe
    dashboard:
      port: 8765
      actor: demo
```

环境变量 `TAP_DATA_DIR` 可覆盖数据目录，`TAP_PYTHON` 可在未配置 `python` 时提供解释器路径。同时设置 `TAP_JUDGE_BASE_URL` 与 `TAP_JUDGE_API_KEY` 会启用在线 OpenAI 兼容语义等价裁判（`TAP_JUDGE_MODEL` 默认 `deepseek-chat`），未配置时使用离线签名裁判。

也可以在插件目录直接运行看板服务或桥接命令，适用于排查与离线核对：

```powershell
.venv\Scripts\python.exe -m dashboard.server --live --actor demo --port 8765 --data-dir C:\path\to\data
.venv\Scripts\python.exe bridge/dsh_bridge.py --data-dir C:\path\to\data overview --recent 5
.venv\Scripts\python.exe bridge/dsh_bridge.py --data-dir C:\path\to\data record-invocation --tool-id <tool_id> --success --tokens-saved 2000
```

### 使用提示与注意事项

- **两类失效策略不同**：捕获、前置注入与看板启动均为 Fail-Open，失败不会阻塞主任务；入库门禁为 Fail-Close，引擎不可用或命中阻断规则时绝不落库。调用 `tool_asset_ingest` 后应检查 `gate` 与 `block_reason`，不要只看 `ok`，因为 `ok` 只表示桥接调用成功，不代表资产已写入注册表。
- **捕获不等于自动入库**：`tools/post-execute` 只把通过过滤的事件追加到 `trace_wal.jsonl` 队列，插件内没有常驻消费者自动处理该队列；资产入库需通过 `tool_asset_ingest` 或 `bridge/dsh_bridge.py ingest` 触发，由门禁、查重与冒烟流程完成。
- **统计口径**：看板中的“检索命中”来自 `search` 写入的 `TOOL_REUSED` 审计，只代表资产在搜索结果中被暴露，不代表真实调用；当统计窗口内没有 `InvocationRecord` 时，复用率、复用成功、节省 Token、节省工时、复用事件与趋势按审计中的复用成功事件估算（每次默认 2,000 tokens，工时按 2,000 tokens 折算为 1 小时）。总览默认统计窗口为 7 天，活动流为实时全量，会话视图按当前会话过滤，因此活动流条数可能与总览数值不同；需要真实调用口径时可用 `record-invocation` 写入调用记录，存在调用记录时指标优先以调用记录为准。
- **会话由宿主绑定**：无论工具参数还是钩子入参，宿主都会用当前 Agent 会话覆盖 `session_id`，模型传入的 `session_id` 不会生效；会话归属与筛选均以宿主提供的会话 ID 为准。
- **默认路径与平台限制**：`DEFAULT_PROJECT_ROOT` 是当前开发机的绝对路径，默认 `.venv` 回退也使用 Windows 目录结构；移动仓库、更换机器或在非 Windows 系统运行时，需要配置 `projectRoot` 与 `python`（或设置 `TAP_PYTHON`），并改用对应平台的虚拟环境解释器。
- **看板仅限本地访问**：看板服务只绑定 `127.0.0.1`，CORS 仅允许回环地址与 `dsh-app://` 来源。内置面板固定请求 `http://127.0.0.1:8765` 并以 `actor=demo` 查询，修改 `dashboard.port` 或 `dashboard.actor` 后内置面板不会跟随，建议保持默认或自行访问对应端口与接口；默认 `demo` 账号注册为 Maintainer，不要把端口暴露到不可信网络。若端口已被其他进程占用，插件会直接复用该监听，卸载时不会关闭它。
- **数据目录按敏感数据保护**：数据目录包含注册表、调用记录、审计链以及 `trace_wal.jsonl`，后者保存捕获到的命令、输入与输出原文，入库脱敏不会回写 WAL；该目录还可能持续增长。请限制目录访问权限、纳入备份，不要提交到版本库；清理或重置前先停止插件并确认已备份。
