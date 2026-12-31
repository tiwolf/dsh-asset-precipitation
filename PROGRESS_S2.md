# PROGRESS_S2.md — Session 2 完成报告（轨迹监听器与异步缓冲管道 T1.1–T1.3）

> 状态：✅ 完成并通过四项验收。`pytest` 59 passed（Session 1 的 36 项 + 本 Session 新增 23 项）。
> 依据：`integrations/docs/PHASE1_PROMPTS.md` Session 2、`ARCHITECTURE_CONTRACTS.md` §二.1。

## 1. 生成的文件清单

```
integrations/tool-asset-precipitation/
├── interceptor/
│   ├── __init__.py             # 更新：re-export 7 个公共名（__all__）
│   ├── filter.py               # ★ T1.2 触发判据过滤器
│   │                           #   FilterConfig（可调：require_success/require_contract/
│   │                           #   min_invoke_count=2/duplicate_invoke_threshold=3/
│   │                           #   honor_explicit_registrable）
│   │                           #   FilterRejectReason 5 个结构化原因码；TriggerFilter.evaluate()
│   │                           #   → FilterDecision(accepted, event, reason)
│   │                           #   契约探测：native_python=AST 函数须有调用方参数（排除 self）；
│   │                           #   mcp_tool=JSON 须含 inputSchema；http_wrapper=须含 url+method；
│   │                           #   cli_script/dsl_rule=observed_inputs 非空
│   │                           #   优先级：HIGH=显式@registrable 或 调用≥3；DUPLICATE=同任务
│   │                           #   同签名（task+tool+code sha256，进程内去重表）；其余 LOW
│   ├── queue.py                # ★ T1.3 内存环形队列 + 磁盘 WAL
│   │                           #   WALRingQueue(capacity=10_000 默认, wal_path, flush_wal)
│   │                           #   三优先级最小堆（O(log n) 插入/驱逐/最旧弹出），threading.Lock
│   │                           #   背压驱逐序 LOW > DUPLICATE > HIGH，同级按插入序
│   │                           #   WAL JSONL：append/evict/ack 三类记录；recover() 重放未 ack
│   │                           #   事件并按容量驱逐；损坏行跳过并记入 wal_errors
│   │                           #   WAL 写失败降级为纯内存（告警入 wal_errors），绝不破坏捕获
│   │                           #   start_consumer/stop_consumer 后台异步消费线程（默认轮询 50ms）
│   └── hooks.py                # ★ T1.1 生命周期钩子适配器
│                               #   InterceptorConfig（enabled/capacity/wal_path/filter_config）
│                               #   TraceInterceptor(ITraceInterceptor)：
│                               #   on_tool_executed = 过滤 → 建事件 → 入队，全程 try/except
│                               #   Fail-Open（异常入本地告警环 maxlen=100，主任务无感知）
│                               #   set_enabled() 配置热插拔开关；enqueue 内部错误返回
│                               #   EnqueueResult(accepted=False, reason="ERR_INTERCEPTOR_INTERNAL")
│                               #   拒绝事件全部记录结构化原因码（rejections 环）
└── tests/
    └── test_interceptor.py     # 23 项测试：判据 9 + 队列 3 + WAL 3 + 消费者 1 + 钩子 6 + 默认值 1
```

## 2. 四项验收实测（PHASE1_PROMPTS.md Session 2）

| # | 验收项 | 要求 | 实测 | 测试 |
| --- | --- | --- | --- | --- |
| ① | 主线程同步耗时 | P99 < 10ms | **P99 = 64.2µs**（预算的 1/156），p50 = 34.9µs，max = 6.3ms（5000 次连续调用，0 告警） | `test_hook_inline_latency_p99_under_10ms` |
| ② | 模拟钩子内部崩溃 | 主任务流程 100% 正常推进 | 队列/过滤器分别注入 RuntimeError/ValueError，各 50/10 次调用**零异常外抛**，告警环如实记录 | `test_hook_fail_open_when_queue_crashes`、`test_hook_fail_open_when_filter_crashes`、`test_hook_enqueue_returns_structured_rejection_on_crash` |
| ③ | 并发突发写入 | 15,000 事件触发背压淘汰且无 OOM | 8 线程 × 1900 = **15,200 事件**：158.8ms 完成，队列深度封顶 500/500，驱逐 14,700，**0 异常**；驱逐顺序 LOW>DUPLICATE>HIGH 专项验证 | `test_queue_burst_15k_under_backpressure_no_overflow`、`test_queue_evicts_low_before_duplicate_before_high` |
| ④ | 进程重启 WAL 重放 | 不丢事件 | 50 事件入队 → 消费 20 → "重启"（新实例 recover）→ **30/30 未 ack 事件按序恢复**；容量驱逐重放、损坏行跳过另有专项 | `test_wal_recovery_restores_unacked_events`、`test_wal_recovery_enforces_capacity_with_eviction`、`test_wal_corrupt_line_is_skipped_with_warning` |

WAL 吞吐参考（5000 事件，逐条 flush）：写入 104.8ms（≈21µs/条）、批量消费 2000 条 13.3ms、恢复 3000 条 68.3ms。

## 3. 关键实现决策

1. **三堆代替单堆**：驱逐需按优先级（LOW→DUPLICATE→HIGH）而消费需按插入序，
   每个优先级一个最小堆 + 全局 seq，两种操作都是 O(log n)；15k 突发实测无压力。
2. **WAL 三记录制**（append/evict/ack）：恢复时"未 ack 且未被驱逐"即待处理集，
   驱逐也落盘保证重放后队列内容与崩溃前一致；损坏行跳过 + `wal_errors` 告警而非崩溃。
3. **Fail-Open 双层**：钩子层捕获一切异常入告警环；队列层 WAL 故障自动降级纯内存。
   捕获路径任何失败都不允许影响 dsh-harness 主循环。
4. **判据可配置**：min_invoke_count、duplicate_invoke_threshold 等均为
   `FilterConfig` 字段（Pydantic），无硬编码调参点；契约探测规则按协议分支实现并可测试。
5. **DUPLICATE 判定进程内签名表**：(task_id, tool_name, sha256(code)) 计数，
   第二次出现即降为 DUPLICATE 优先级（最先被背压驱逐的候选之一）。

## 4. 下一步（Session 3，见 PHASE1_PROMPTS.md）

T2.1a `sanitizer/extractor.py`（ast 解析提取 input/output 契约，P95 < 200ms）→
T2.2 `sanitizer/redactor.py`（正则 + 香农熵双引擎脱敏，Fail-Close：引擎故障返回
BLOCKED + ERR_GATE_UNAVAILABLE 落死信队列，严禁入库）→
T2.4a `sanitizer/static_gate.py`（AST + 命令特征静态扫描，P95 < 100ms）→
`tests/test_sanitizer.py`（脱敏拦截率 100%）→ `PROGRESS_S3.md`。