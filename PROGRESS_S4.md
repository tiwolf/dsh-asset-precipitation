# PROGRESS_S4.md — Session 4 完成报告（精确去重、资产仓库、BM25 检索注入与容灾闭环）

> 状态：✅ 完成并通过验收。`pytest` **135 passed**（Session 1–3 的 91 项 + 本 Session 新增 44 项）。
> 依据：`integrations/docs/PHASE1_PROMPTS.md` Session 4、`ARCHITECTURE_CONTRACTS.md`。

## 1. 生成的文件清单

```
integrations/tool-asset-precipitation/
├── dedup/
│   ├── exact.py                # ★ T3.1 精确去重（L1）
│   │                           #   AssetFingerprint.of(asset) = (ast_sha256, input_schema_hash, deps_hash)
│   │                           #   ExactDeduplicator：指纹命中且依赖一致 → ACTION_REUSE_INC
│   │                           #   （store.increment_metric(tool_id, "hit_count", 1) 原子递增）；
│   │                           #   命中但依赖集变更 → ACTION_UPGRADE_MINOR；未命中 →
│   │                           #   ACTION_CREATE_NEW 并登记指纹
│   │                           #   存储侧异常（PrecipitationError 之外）→ 保守 CREATE_NEW，
│   │                           #   reason 含 "conservative"——去重故障绝不吞掉新资产
│   ├── router.py               # FunnelRouter：L1 委托入口（Session 6/8 接入 L2/L3 后形成
│   │                           #   三级漏斗；当前 CREATE_NEW 直接放行，reason 提及 structural）
│   └── __init__.py
├── registry/
│   ├── asset_store.py          # ★ T4.1 元数据库双模式
│   │                           #   SqliteAssetStore（默认 :memory:，零依赖）：payload JSON +
│   │                           #   六指标列同写一致；increment_metric 单条 SQL 原子更新并
│   │                           #   返回新鲜 ToolMetrics；未知字段/未知 tool_id →
│   │                           #   ERR_CALLER_INPUT_INVALID_ARG；search_bm25 在线检索
│   │                           #   （Quarantined 剔除、Deprecated ×0.25、Draft ×0.6）；
│   │                           #   向量表 upsert_vector/search_vector（余弦）
│   │                           #   PostgresAssetStore：无 DSN/无 psycopg2/骨架未接线一律
│   │                           #   构造期抛 ERR_SYS_STORAGE_DOWN——绝不冒充空库（Fail-Loud）
│   ├── snapshot_store.py       # ★ T4.2 版本化快照存储
│   │                           #   LocalSnapshotStore：uri=local://snapshots/<tool_id>/<version>，
│   │                           #   路径逃逸（"/"、"\\"、".."）与外 scheme 拒绝
│   │                           #   S3SnapshotStore：boto3 客户端注入式；无 boto3 →
│   │                           #   ERR_MOUNT_SOURCE_UNAVAILABLE；错桶 → ERR_CALLER_INPUT_INVALID_ARG
│   ├── bm25.py                 # ★ T4.3 轻量 BM25 倒排索引
│   │                           #   Bm25Config{k1=1.5,b=0.75,name×3,tag×2,summary×1,namespace×1,
│   │                           #   draft_factor=0.6,deprecated_factor=0.25}——全部可调字段
│   │                           #   tokenize：英文 [a-z0-9]+ 词 + CJK 字符 bigram（单字 run 保留单字）
│   │                           #   标准 BM25 idf=log(1+(N-df+0.5)/(df+0.5))；Quarantined 不入索引
│   └── __init__.py
├── injector/
│   └── preflight.py            # ★ T5.1 任务初始化检索与轻量 Schema 注入
│                               #   PreflightConfig{default_top_k=5, per_tool_token_budget=400,
│                               #   total_token_budget=2000, hard_cutoff_ms=500,
│                               #   exploration_statuses=(Draft, Pending_Artifact)}
│                               #   estimate_tokens = max(1, len(json)//4)；compact_schema =
│                               #   {name, summary, input_schema}；超单工具预算 → summary 截断
│                               #   再 → 仅留 type 骨架；总预算超 → 停止注入（保留已注入）；
│                               #   health 降级/超 hard cutoff → 空结果 + degraded=True（Fail-Open）；
│                               #   存储不可达 → 候选池兜底继续注入并标 degraded
├── governance/
│   ├── rbac.py                 # ★ T6.1 Member/Maintainer + namespace/visibility 隔离
│   │                           #   can_view：Maintainer 全通；owner 恒可见；Private 仅 owner/
│   │                           #   Maintainer；其余需 namespace 成员资格；未注册用户全拒
│   │                           #   can_govern：仅 Maintainer
│   ├── health.py               # ★ T6.5 依赖健康探针与熔断
│   │                           #   HealthProbe：逐探针 try/except，异常=down；>500ms 记
│   │                           #   "__probe_timeout__"；preflight_degraded 只看已 probe 的
│   │                           #   critical 服务（registry/snapshot）——未配置探针不阻塞
│   └── spool.py                # ★ T6.5 降级事件本地落盘（零明文红线）
│                               #   默认仅存元数据 + payload_sha256，raw_payload/code_or_config
│                               #   只哈希不落盘；transform 白名单可显式附加脱敏文本
├── benchmarks/（无改动，复用 Session 2/3 管线）
└── tests/
    ├── test_dedup.py           # 8 项：REUSE_INC/UPGRADE_MINOR/CREATE_NEW/reset/
    │                           #   fail-safe 保守放行/store 命中计数/漏斗委托/异常不吞
    ├── test_registry.py        # 12 项：CRUD 往返/指标列与 payload 一致/非法字段与 id 报错/
    │                           #   状态策略（Q 剔除、V<D、V<Draft）/Postgres Fail-Loud/
    │                           #   tokenize 英文+CJK/50 资产 20 查询 P95<150ms/
    │                           #   status_factor 数值/向量余弦 1.0 与 0.0/Local 往返+逃逸拒绝/
    │                           #   S3 假客户端注入往返+错桶+缺对象
    ├── test_injector.py        # 12 项：top_k≤5/单工具≤400（4000 字符 summary 触发裁剪）/
    │                           #   总预算 6×~346 token 只注入 5/exploration slot 标记/
    │                           #   Quarantined 永不注入/namespace 过滤/RBAC 过滤/
    │                           #   health down→空+degraded/存储宕机→候选兜底+degraded/
    │                           #   空池→空+degraded/延迟<500ms/compact_schema 可序列化
    ├── test_governance.py      # 11 项：RBAC 矩阵（member 命名空间隔离、Private 仅 owner/
    │                           #   maintainer、未知用户全拒）/健康探针（翻转、异常=down、
    │                           #   未 probe 不阻塞、非 critical 宕机不降级）/
    │                           #   spool（明文不落盘+sha256、drain 往返、transform 白名单）
    └── test_mvp_e2e.py         # ★ 端到端 MVP 全生命周期（见 §2 验收 ⑤）
```

## 2. 验收实测（PHASE1_PROMPTS.md Session 4）

| # | 验收项 | 要求 | 实测 | 证据 |
| --- | --- | --- | --- | --- |
| ① | T3.1 指纹与精确去重 | 一致→REUSE_INC 原子 +1；仅依赖变更→UPGRADE_MINOR | 三路全部命中；`increment_metric` 单条 SQL 同写列与 payload；去重故障保守 CREATE_NEW（reason 含 "conservative"） | `test_dedup.py` 8 项、`test_mvp_e2e.py` Task C |
| ② | T4.1/T4.2 双模式存储 | SQLite 零依赖 + PostgreSQL 生产切换；本地/S3 快照 | SQLite 默认 `:memory:`；Postgres 无 DSN/驱动构造期 `ERR_SYS_STORAGE_DOWN`；Local 往返 + 路径逃逸拒绝；S3 假客户端注入往返 + 错桶拒绝 | `test_registry.py` 10 项存储用例 |
| ③ | T4.3 BM25 检索 | Quarantined 过滤、Deprecated 折叠、Draft 降权，P95 < 150ms | 状态策略全部生效；50 资产语料实测 **p50 0.159ms / P95 0.162ms / max 0.181ms**（预算的 1/900） | `test_search_bm25_applies_status_policy`、`test_bm25_p95_latency_under_budget` + 现场复测 |
| ④ | T5.1 检索注入预算 | Top-K=5、单工具 ≤400 tokens、总 ≤2000、端到端 P95 ≤300ms | 4000 字符 summary 裁剪后 ≤400；6 候选总预算 2000 只注入 5；端到端实测 **p50 1.23ms / P95 1.62ms / max 4.62ms**（预算的 1/185） | `test_injector.py` 预算 3 项 + 现场复测 |
| ⑤ | 端到端 MVP 生命周期 | Task A 生成+2 次调用→捕获入库；Task B 前置注入；Task C 相同工具仅计数 +1；宕机 Fail-Open | 全链路通过：invoke=1 被拒（FILTER_INSUFFICIENT_INVOKE_COUNT）→ invoke=2 捕获 → 网关 PASS → CREATE_NEW 入库 → Task B 注入命中且 ≤2000 tokens → Task C REUSE_INC、hit_count≥1、`list_assets()==1` 无重复资产 → registry down→空+degraded → 存储宕机→候选兜底注入+degraded → spool 落盘零明文（`LEAKCHECK` 不在磁盘） | `tests/test_mvp_e2e.py::test_mvp_full_lifecycle` |
| ⑥ | T6.1/T6.5 RBAC 与容灾 | Member/Maintainer 校验；故障/超时 100ms 内 Fail-Open | 未注册用户全拒；Private 仅 owner/Maintainer；非 critical（analytics）宕机不降级、critical（registry）宕机同调用内切换 degraded；spool 只存元数据+sha256 | `test_governance.py` 11 项、`test_injector.py` 容灾 2 项 |
| ⑦ | 全量测试 | pytest 全绿 | **135 passed，exit 0** | `python -m pytest tests -q` |
| ⑧ | 基准评估 | 安全/检索达标 | safety **28/28=1.000**、leaks **0**、false_blocks **0/72**；retrieve top-3 **12/12=1.000**；dedup recall **12/36=0.333**（仅 L1；L2 结构/L3 语义属 Session 6/8，Phase 2 达标前 `--check` 该项如实报红） | `python benchmarks/evaluate.py [--check]` |

## 3. 关键实现决策

1. **指标列与 payload 单写一致**：`increment_metric` 在同一条 UPDATE 里同时改查询列与
   JSON payload，杜绝"列变了 payload 没变"的读不一致；`last_used_at` 特例写入当前 UTC。
2. **去重故障保守放行**：精确去重是唯一可能"吞掉新资产"的环节，任何非 `PrecipitationError`
   的存储异常都路由 CREATE_NEW 并在 reason 标注 conservative——宁可多一条资产，不可丢一条。
3. **Postgres Fail-Loud**：不可达的注册库若静默返回空列表，会让上游误判"无资产可注入"
   而掩盖故障；构造期即抛 `ERR_SYS_STORAGE_DOWN`，由调用方（injector 容灾路径）显式处置。
4. **preflight_degraded 只看已 probe 的 critical 服务**：未配置探针的服务没有失败证据，
   按"未知 ≠ 降级"处理，避免 MVP 阶段因探针覆盖不全而整体熔断注入。
5. **存储宕机时候选池兜底**：注入池 = 显式候选 ∪ 存储枚举；存储异常只降级"枚举"部分，
   候选仍可注入并标 `degraded=True`——主任务拿到工具、容灾状态如实上报。
6. **spool 零明文是硬红线**：默认序列化器只保留 9 个元数据键 + payload 哈希；任何需要
   保留文本的场景必须显式传入已脱敏的 `transform`，杜绝降级路径成为第二条泄漏通道。
7. **BM25 中文按字符 bigram**：CJK 无空格分词，bigram 在不引入分词依赖的前提下保住
   中文检索召回；单字 run 保留单字，避免一字工具名整体丢失。

## 4. 本 Session 修复的缺陷

1. **`ErrorCode` 枚举不存在**：`core/errors.py` 是字符串码 + 注册表，按实际 API 改用
   字符串码（如 `ERR_SYS_STORAGE_DOWN`），不造不存在的枚举。
2. **sqlite `NOT NULL avg_latency_ms`**：`ToolMetrics.avg_latency_ms` 为 `None` 时插入
   违例；`_metrics_row` 归一为 `0.0`。
3. **`UNIQUE(namespace,name,version)` 过严**：同名下不同 `tool_id` 的合法多资产（状态
   策略测试、同名不同实现）被拒；改为普通索引，唯一性由 `tool_id` 主键与去重漏斗保证。
4. **RBAC 未注册 owner 被拒**：`can_view` 先查用户表，未注册用户（哪怕自称 owner）
   一律拒绝——这是有意的 Fail-Closed，测试改为先注册再断言。
5. **未 probe 的 critical 服务误判降级**：`preflight_degraded` 原实现把"无探针"当
   "down"，导致只配了部分探针的部署整体熔断；改为只统计已 probe 服务。

## 5. 下一步（Phase 2，见 `integrations/docs/PHASE2_PHASE3_PROMPTS.md`）

Session 5：沙箱冒烟真实化（替换 `run_sandbox_smoke` 诚实桩）+ 懒加载执行通道 →
Session 6/8：L2 结构去重与 L3 语义去重（dedup recall 0.333 → ≥0.9 的达标路径）→
Session 9：全量验收与治理闭环。Phase 1 MVP 闭环（捕获→脱敏→去重→入库→注入→复用→容灾）
已在本 Session 全链路打通。