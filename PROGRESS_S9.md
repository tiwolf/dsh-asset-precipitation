# PROGRESS_S9.md — Session 9 完成报告（组织边界托管、防篡改审计 ROI 与异步复核终验）

> 状态：✅ 完成并通过全量终验。`pytest` **288 passed**（Session 1–8 的 267 项 + 本 Session 新增 21 项）。
> `python benchmarks/evaluate.py` **ALL CHECKS PASSED**（dedup 0.944/0.028、retrieve 1.000、safety 28/28·leaks 0·false_blocks 0/72）。
> 依据：`integrations/docs/PHASE2_PHASE3_PROMPTS.md` Session 9、`ARCHITECTURE_CONTRACTS.md`、`GOAL.md`。

## 1. 生成的文件清单

```
integrations/tool-asset-precipitation/
├── governance/
│   ├── rbac.py                    # ★ T6.1（完整组织边界）人员变动资产托管
│   │                              #   sync_member_removed(user_id, namespace, assets,
│   │                              #     maintainers) / sync_member_offboarded(user_id,
│   │                              #     assets, maintainers) -> OrgChangeReport
│   │                              #   成员被移出 Project/Team 或离职时，其原命名空间下
│   │                              #     team/org 可见资产自动保留，维护权移交该命名空间
│   │                              #     maintainer_group；private 资产留置不随人丢失；
│   │                              #   被移交者若为 maintainer 则降级并移除治理权；
│   │                              #   未知用户 Fail-Loud 拒绝
│   ├── audit.py                   # ★ T6.2 全链路不可篡改审计 + ROI 统计
│   │                              #   AuditChain.verify_chain_integrity：
│   │                              #     SHA-256(prev_record_hash + canonical_json(record
│   │                              #     除 record_hash)) 前向哈希链；GENESIS='0'*64；
│   │                              #     篡改任一字段 → 返回首个断裂索引（非布尔吞错）
│   │                              #   AuditWriter：Append-Only 批量写入（batch_size），
│   │                              #     参数摘要强制经 SecretRedactor 清洗（零明文密钥，
│   │                              #     断言 sink 中无 'sk-' 明文）；RingBufferSink 本地
│   │                              #     磁盘环形缓冲兜底（capacity 超限留最新 N 条）
│   │                              #   ROIReporter.report(start, end)：按 tool_id /
│   │                              #     namespace 聚合 reuse_count、success_rate、
│   │                              #     estimated_tokens_saved（InvocationRecord）
│   ├── review_workbench.py        # ★ T6.6 异步交互通知 + 轻量复核接口
│   │                              #   ReviewWorkbench.publish → 4 类人工介入事件
│   │                              #     (NEW_TOOL_LABELS_PENDING / MERGE_CANDIDATE_CONFIRM
│   │                              #      / REDACT_REVERT_REQUEST / BREAKER_ALERT)
│   │                              #   统一聚合推送：CLIQueueNotifier（CLI 待办队列）+
│   │                              #     WebhookCardAdapter（IM 卡片适配器）
│   │                              #   apply_callback(actor, event, action, payload)：
│   │                              #     RBAC 鉴权（仅 Maintainer）；ADD_LABELS/
│   │                              #     CONFIRM_MERGE/REJECT_MERGE/APPROVE_REVERT/
│   │                              #     DENY_REVERT；非授权/未知事件/已 resolved →
│   │                              #     applied=False 带 reason（不抛异常）
│   │                              #   converge_stale：open 事件超 converge_after_days
│   │                              #     （默认 7 天）自动收敛 → converged，并对
│   │                              #     NEW_TOOL_LABELS_PENDING 触发 asset_updater
│   ├── __init__.py                # 导出面同步（+审计/复核/组织移交公开名）
└── tests/
    ├── test_governance_t66.py     # ★ 20 项验收测试（T6.1/T6.2/T6.6，见 §2）
    └── test_full_system_e2e.py    # ★ 全链路 10 阶段端到端终验（见 §3）
```

## 2. 验收实测（PHASE2_PHASE3_PROMPTS.md Session 9）

| # | 验收项 | 要求 | 实测 | 证据 |
| --- | --- | --- | --- | --- |
| ① | 人员变动资产托管 | team/org 资产移交 maintainer_group，严禁丢失 | 成员移出 → team/org 资产 transferred、维护权移交；private 留置；被移交 maintainer 降级移除治理权；离职跨 namespace 聚合；未知用户拒绝 | T6.1 测试 |
| ②a | 哈希链防篡改 | SHA-256(prev+canonical) 前向链 + 校验 | append×N → `verify_chain_integrity() is True`；`prev_record_hash[0]=='0'*64`；篡改 detail → `verify_chain_integrity` 返回断裂索引 | T6.2 测试 |
| ②b | 零明文密钥 | 参数摘要强制脱敏 | sink 中 sk-live 密钥被替换为 `${TOOL_` 占位，断言零 'sk-' 明文 | T6.2 测试 |
| ②c | 环形缓冲兜底 | 本地磁盘环形缓冲 | RingBufferSink capacity 超限留最新 3 条 | T6.2 测试 |
| ②d | ROI 统计 | 按 tool/namespace/时间窗聚合 | reuse_count=3、estimated_tokens_saved=360、success_rate、namespace 聚合正确 | T6.2 测试 |
| ③a | 4 类事件聚合推送 | CLI 队列 + Webhook 卡片 | publish 4 类事件 → CLI 队列含 event_id、Webhook 卡片标题/类型正确 | T6.6 测试 |
| ③b | RBAC 复核回调 | 仅 Maintainer，5 种动作 | 非 Maintainer → applied=False 带 reason；ADD_LABELS→confirmed 合并 labels；CONFIRM/REJECT_MERGE→confirmed/rejected；未知事件/已 resolved 报 reason 不抛 | T6.6 测试 |
| ③c | 7 天自动收敛 | open 超期自动 converged | converge_stale：>7 天 open → converged；NEW_TOOL_LABELS_PENDING 触发 asset_updater(tool_id, None) | T6.6 测试 |
| ④ | 全链路端到端终验 | Phase 1~3 全能力串联 | 10 阶段单测通过（见 §3） | test_full_system_e2e.py |
| ⑤ | 全量测试 | pytest 全部通过 | **288 passed，exit 0**（267 项零回归 + 21 项新增） | `python -m pytest -q` |
| ⑥ | 基准评估不回退 | 安全/去重/检索全绿 | safety **28/28=1.000**、leaks **0**、false_blocks **0/72**；dedup **0.944/0.028**；retrieve **1.000**；ALL CHECKS PASSED | `python benchmarks/evaluate.py` |

## 3. 全链路端到端终验（test_full_system_e2e.py）

单个工具穿越 Phase 1–3 完整生命周期，逐阶段断言可观测契约输出：

1. **捕获**：`TraceInterceptor` 同任务调用 ≥2 次才接受（invoke_count=1 拒绝、=2 接受），WAL 落盘。
2. **脱敏 + 静态扫描**：`SanitizationGate.normalize_and_sanitize` → PASS + 规范化资产；leaky 事件硬编码 sk-live 密钥 → `replaced_secrets ≥ 1`（密钥被脱敏而非入库）。
3. **沙箱冒烟**：`run_sandbox_smoke` → passed + 状态 VERIFIED + security_hit False。
4. **三级查重**：`FunnelRouter.evaluate` 首次 CREATE_NEW → upsert → 深拷贝 REUSE_INC + matched_tool_id（精确层短路）。
5. **混合检索注入**：`PreflightInjector.retrieve_and_inject` → degraded False + injected_tools 含目标 tool_id。
6. **懒加载挂载**：`LocalSnapshotStore.put_snapshot` → `LazyMounter.mount_and_prepare` → MOUNTED + entrypoint 'tool.py'。
7. **缺陷熔断**：3×`record_failure`（不同 task、ERR_TOOL_DEFECT_SYNTAX）→ Quarantined；`release_quarantine(smoke)` → True；status_of → None。
8. **哈希链审计**：`AuditWriter.append`×4 → `verify_chain_integrity() is True`；篡改 → `AuditChain.verify_chain_integrity` 返回 False/断裂索引。
9. **ROI 统计**：`ROIReporter.record`×3 → report 中 tool/namespace reuse_count=3、tokens_saved=360。

## 4. 关键实现决策

1. **移交而非删除**：人员变动时 team/org 资产保留并移交 maintainer_group——资产是组织财产，
   严禁随人员流动丢失；private 资产留置原命名空间不扩散。
2. **哈希链校验返回索引而非布尔**：`verify_chain_integrity` 篡改时返回首个断裂记录索引，
   便于定位被篡改区间；完整链返回 True。
3. **审计摘要强制脱敏**：写入前过 `SecretRedactor`，sink 层断言零明文密钥——审计日志本身
   不得成为密钥泄露面。
4. **复核回调报告式失败**：RBAC 拒绝/未知事件/已 resolved 一律 `applied=False` 带 reason，
   不抛异常——异步复核入口对调用方永远可预期。
5. **收敛触发占位回填**：NEW_TOOL_LABELS_PENDING 超期收敛时调 asset_updater 回填业务标签
   占位，避免"无人认领"事件永久悬置。

## 5. 本 Session 修复的缺陷

1. **错误类型误用**：audit.py/review_workbench.py 原 `from core.errors import HarnessError`，
   但 `core.errors` 真实 API 是 `PrecipitationError(code, detail)`——全部替换并移除冗余
   `errors` 注入参数。
2. **哈希链校验永假**：`AuditChain.verify_records` 原对整条记录（含 record_hash）哈希，
   与 append 时排除 record_hash 的载荷哈希永不相等——改为校验时同样排除 record_hash。
3. **AuditRecord 构造校验失败**：append 原以 `record_hash=''` 构造触发 64hex 校验——改为
   先占位 GENESIS、算真载荷哈希后 `model_copy(update={'record_hash':...})` 回填。
4. **CLI 队列断言类型错误**：队列存 ReviewEvent 对象而非 event_id 字符串——测试改按
   `event_id` 字段匹配。

## 6. 终验结论

Session 9 完成 Phase 3 收官（T6.1 完整 / T6.2 / T6.6）与全量 24 任务端到端终验。
全系统 288 项测试零回归通过，基准评估三项硬性指标（去重召回、检索命中、安全拦截）
全部达标，哈希链审计防篡改可验证、ROI 统计可聚合、异步复核 RBAC 闭环。
最终验收报告见 **`FINAL_ACCEPTANCE_REPORT.md`**。