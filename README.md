# 工具资产沉淀与治理插件（tool-asset-precipitation）

DeepSeek Harness 本地插件 `dsh-tool-asset-bridge` 的完整源码仓库：把 Agent 执行过程中反复出现且有效的命令与脚本沉淀为可检索、可复用、可治理的工具资产，并在后续任务开始前按需把已有资产推荐给模型。

插件由宿主插件 `dsh-bundle`、Python 桥接 `bridge/dsh_bridge.py`、脱敏/查重/检索/治理流水线以及本地看板组成；资产注册表、冒烟报告、调用记录与审计链保存在本地 SQLite 文件中，默认数据目录为 `%LOCALAPPDATA%\dsh-tool-asset-precipitation`（非 Windows 环境为 `~/.local/share/dsh-tool-asset-precipitation`）。当前实现面向单机单用户部署，看板仅监听 `127.0.0.1`。

完整插件说明见 [dsh-bundle/README.zh.md](dsh-bundle/README.zh.md)（英文版：[dsh-bundle/README.md](dsh-bundle/README.md)）。

## 核心能力

- **执行捕获与触发过滤**：宿主监听 `tools/post-execute`（默认 `pwsh`/`shell`/`bash`），桥接层要求执行成功、具备独立输入输出契约、同任务调用次数达到 2 次（或显式 `@registrable`）才接受事件；通过过滤的事件追加到 `trace_wal.jsonl`，被拒绝的写入 `TOOL_CAPTURE_REJECTED` 审计。
- **检索与前置注入**：`tool_asset_search` 与 `agent/pre-step` 前置钩子共用 BM25 + 本地 TF-IDF 向量 RRF 融合检索栈，注入 Schema 受“单工具 ≤ 400 tokens、总量 ≤ 2,000 tokens”预算约束；默认取 Top-3 且得分不低于 0.3，向量层异常时降级为纯 BM25 并标记 `degraded`。
- **治理入库**：`tool_asset_ingest` 依次执行规范化与脱敏、静态安全扫描、三级查重（精确哈希、结构签名、语义）与可选沙箱冒烟；门禁为 Fail-Close，只有 `PASS` 才落库，`BLOCKED` 事件写入死信队列 `degraded_spool.jsonl`；支持 SemVer 版本演进与同命名空间重名后缀。
- **资产总览与审计**：`tool_asset_overview` 返回资产总数、状态分布、冒烟汇总与最近资产；`record-invocation` 命令行子命令记录真实调用与节省 Token；审计记录以 SHA-256 前向哈希链追加写入，可通过看板接口核验完整性。
- **可视化看板**：会话内「资产沉淀」视图提供 KPI 卡片、分布、趋势、排行榜、每 3 秒刷新的资产活动流（全部/仅看复用/仅看异常筛选、加载更早记录）与资产血缘抽屉；独立页面 `http://127.0.0.1:8765/` 另提供效能总览、排行与健康度（含调用频次 × 执行成功率四象限矩阵）、复核工作台、7 天/30 天/自定义时间窗、命名空间过滤、CSV 导出与审计链核验。

## 目录结构

| 路径 | 说明 |
| --- | --- |
| `dsh-bundle/` | DSH 宿主插件：工具与钩子注册（`index.js`）、客户端看板（`lib/client.js`）、插件包声明与双语说明文档 |
| `bridge/` | Python 桥接脚本 `dsh_bridge.py`，提供 `overview`、`search`、`capture`、`ingest`、`record-invocation` 子命令 |
| `interceptor/` | 执行事件捕获过滤与 WAL 队列 |
| `sanitizer/` | 脱敏（双引擎正则替换）、静态安全门禁、沙箱冒烟与摘要 |
| `dedup/` | 精确哈希、结构签名（CFG）与语义三级查重 |
| `registry/` | 资产存储、BM25 与混合检索、重排、冒烟与快照存储 |
| `injector/` | 前置检索注入与懒加载挂载 |
| `governance/` | 审计链、调用记录、RBAC、生命周期、熔断、复核工作台与降级队列 |
| `dashboard/` | 指标引擎、活动流、看板查询 API、本地服务与静态页面 |
| `core/` | 领域模型、接口与错误定义 |
| `docs/` | 目标说明与任务清单 |
| `tests/`、`benchmarks/` | 单元/集成测试、冒烟脚本、基准数据集与评估脚本 |
| `FINAL_ACCEPTANCE_REPORT.md`、`PROGRESS_S*.md` | 分阶段交付与验收记录 |

## 快速开始

### 1. 准备 Python 环境

需要 Python 3.11 及以上版本；运行依赖为 `pydantic`，测试另需 `pytest`。

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

### 2. 安装到 DeepSeek Harness

把包含 `dsh.bundle` 声明的 `dsh-bundle` 目录安装到目标 profile，然后启动该 profile（已全局安装 CLI 时把 `pnpm dsh` 换成 `dsh`）：

```powershell
pnpm dsh plugin --profile <profile> add <本仓库路径>/dsh-bundle
pnpm dsh --profile <profile>
```

启动后插件会注册三个模型工具，默认启用捕获与前置注入两个生命周期钩子，并在 `127.0.0.1:8765` 启动看板服务。若默认路径不适用，可在 profile 的 `cordis.patch.yml` 中按插件行 id 覆盖：

```yaml
- id: dsh-tool-asset-bridge
  config:
    projectRoot: <本仓库路径>
    python: <本仓库路径>/.venv/Scripts/python.exe
    dashboard:
      port: 8765
      actor: demo
```

插件默认的 `DEFAULT_PROJECT_ROOT` 指向开发机绝对路径，换机器或非 Windows 环境运行时需要显式配置 `projectRoot` 与 `python`（或设置 `TAP_PYTHON`）。

### 3. 打开看板

在会话中打开「资产沉淀」视图，或直接访问 `http://127.0.0.1:8765/`。也可以在插件目录单独启动看板或运行桥接命令：

```powershell
.venv\Scripts\python.exe -m dashboard.server --live --actor demo --port 8765 --data-dir C:\path\to\data
.venv\Scripts\python.exe bridge/dsh_bridge.py --data-dir C:\path\to\data overview --recent 5
.venv\Scripts\python.exe bridge/dsh_bridge.py --data-dir C:\path\to\data record-invocation --tool-id <tool_id> --success --tokens-saved 2000
```

### 4. 测试与基准

```powershell
.venv\Scripts\python.exe -m pytest tests
.venv\Scripts\python.exe benchmarks/evaluate.py
node dsh-bundle/client-smoke.cjs
node dsh-bundle/host-session-smoke.cjs
```

`benchmarks/evaluate.py` 基于 `benchmarks/dataset_v1` 输出去重召回/误报、检索 Top-3 命中、安全拦截与明文泄露指标；`tests/static-dashboard-smoke.cjs` 为独立看板页面的冒烟脚本。

## 文档

| 文档 | 内容 |
| --- | --- |
| [dsh-bundle/README.zh.md](dsh-bundle/README.zh.md) | 插件概述：定位、核心功能、使用方式、配置项、使用提示与注意事项 |
| [dsh-bundle/README.md](dsh-bundle/README.md) | 上述概述的英文版本 |
| [docs/GOAL.md](docs/GOAL.md) | 系统目标与硬性指标 |
| [docs/TASKS_v2.1.md](docs/TASKS_v2.1.md) | 分阶段任务清单 |
| [FINAL_ACCEPTANCE_REPORT.md](FINAL_ACCEPTANCE_REPORT.md) | 全量交付验收报告与指标口径 |
| [benchmarks/dataset_v1/README.md](benchmarks/dataset_v1/README.md) | 基准数据集字段与评估方法 |

## 注意事项

- **失效策略不同**：捕获、前置注入与看板启动为 Fail-Open，失败不阻塞主任务；入库门禁为 Fail-Close，引擎不可用或命中阻断规则时绝不落库，调用 `tool_asset_ingest` 后请检查 `gate` 与 `block_reason`。
- **捕获不等于自动入库**：`tools/post-execute` 只把通过过滤的事件追加到 `trace_wal.jsonl`，插件内没有常驻消费者；资产入库需通过 `tool_asset_ingest` 或 `bridge/dsh_bridge.py ingest` 触发。
- **统计口径**：看板“检索命中”来自 `search` 写入的 `TOOL_REUSED` 审计，只代表资产在搜索中被暴露；窗口内无 `InvocationRecord` 时，复用率、复用成功、节省 Token、节省工时、复用事件与趋势按审计复用成功事件估算（每次默认 2,000 tokens，2,000 tokens 折算 1 小时）。有调用记录时指标优先以调用记录为准。
- **数据目录按敏感数据保护**：数据目录包含注册表、调用记录、审计链以及保存捕获命令与输入输出原文的 `trace_wal.jsonl`，请限制目录访问权限、纳入备份，不要提交到版本库。
- **看板仅限本地访问**：服务只绑定 `127.0.0.1`，CORS 仅允许回环地址与 `dsh-app://` 来源；不要把端口暴露到不可信网络。
- **测试夹具**：`benchmarks/dataset_v1` 与 `tests/` 中含 `sk-`、`ghp_`、`AKIA...` 等公开示例格式的合成密钥，仅用于验证脱敏与拦截规则，不是真实凭据。
