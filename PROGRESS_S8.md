# PROGRESS_S8.md — Session 8 完成报告（LLM 语义裁判、精准失败归因熔断与 SemVer 平滑淘汰）

> 状态：✅ 完成并通过验收。`pytest` **267 passed**（Session 1–7 的 225 项 + 本 Session 新增 42 项）。
> 依据：`integrations/docs/PHASE2_PHASE3_PROMPTS.md` Session 8、`ARCHITECTURE_CONTRACTS.md`。

## 1. 生成的文件清单

```
integrations/tool-asset-precipitation/
├── dedup/
│   ├── semantic.py                # ★ T3.3 语义向量去重 + LLM 裁判
│   │                              #   SemanticDedupConfig：cosine_threshold=0.92（严格大于
│   │                              #   才触发裁判）、judge_timeout_sec=3.0、daily_token_budget=
│   │                              #   200000、chars_per_token=4；非法值 ValueError Fail-Loud
│   │                              #   DailyTokenBudget：UTC 自然日滚动重置；try_consume 全有
│   │                              #   或全无——拒绝不扣减，当日剩余预算对其他调用方保持一致
│   │                              #   BoundedLlmJudge：judge_fn 跑守护线程 + join(timeout)；
│   │                              #   token 估算 = len(canonical(契约+分类 JSON)) // chars_per_token
│   │                              #   调用前扣减；裁决归一（bool 或 JudgeVerdict——仅当
│   │                              #   equivalent 且 contract_compatible 才 merge）；超时/不可用/
│   │                              #   拒绝一律 False；计数 attempts/timeouts/declines
│   │                              #   SemanticDeduplicator：注册表为空或 best cosine ≤ 阈值 →
│   │                              #   直接登记不触裁判；> 阈值 → 裁判裁决 merge →
│   │                              #   ACTION_CANDIDATE_MERGE（level 3）；降级/拒绝/预算耗尽/
│   │                              #   嵌入爆炸 → ACTION_CREATE_NEW 不阻塞流水线
│   └── __init__.py                # 导出面同步（+4 个语义层公开名）
├── governance/
│   ├── circuit_breaker.py         # ★ T6.3 精准失败归因熔断
│   │                              #   仅 ERR_TOOL_DEFECT_* 计入连续失败链；ERR_CALLER_INPUT_*
│   │                              #   与 ERR_EXT_DEP_* 绝不计入（仅计量 non_defect_counts）；
│   │                              #   未知错误码 → ErrorCodeRegistryError Fail-Loud
│   │                              #   同版本连续 3 个不同任务缺陷 → Quarantined（检索屏蔽）
│   │                              #   + ReviewEvent(BREAKER_ALERT)；同任务重复失败只计一次；
│   │                              #   record_success 仅在未隔离时清链（隔离不自动解除）；
│   │                              #   release_quarantine 必须 SmokeTestResult.passed（T2.4 冒烟）
│   │                              #   store/notifier 全部吞异常——内部状态权威，告警尽力而为
│   ├── lifecycle.py               # ★ T6.4 SemVer 演进 + 平滑淘汰巡检
│   │                              #   diff_contracts：输入面——删参/必改必/类型变/新增必填 =
│   │                              #   breaking，新增可选 = additive；输出面——删/类型变/必改必 =
│   │                              #   breaking，一切新增 = additive；bump = major>minor>patch
│   │                              #   plan_upgrade → UpgradePlan（new_version/folds_old=Major）
│   │                              #   SemverUpgradePlanner.commit_upgrade：新版 Draft + parent_version
│   │                              #   链接；Major 同时把直接前驱折叠为 Deprecated（幂等）；
│   │                              #   跨 tool_id 升级 → ValueError Fail-Loud
│   │                              #   LifecyclePatrol：幂等分页巡检——连续 90 天零调用（无调用
│   │                              #   记录用 created_at）或近 20 次调用成功率 < 60% → Deprecated；
│   │                              #   仅扫 VERIFIED/RECOMMENDED；Draft/Quarantined 不动
│   └── __init__.py                # 导出面同步（+13 个熔断/生命周期公开名）
├── dedup/router.py                # 修复：level 3 ACTION_CREATE_NEW 也登记名称
│                                  #   （governed_name 追加 _v2，此前仅异常路径登记）
└── tests/
    └── test_governance_lifecycle.py  # ★ 42 项验收测试（见 §2）
```

## 2. 验收实测（PHASE2_PHASE3_PROMPTS.md Session 8 §4）

| # | 验收项 | 要求 | 实测 | 证据 |
| --- | --- | --- | --- | --- |
| ① | LLM 裁判超时自动降级 | 超时/超预算/不可用 → CREATE_NEW | 0.3s 桩 vs 0.05s 超时：`degraded=True`、决策 `ACTION_CREATE_NEW`、elapsed < 0.25s；judge 抛异常同样降级；预算耗尽跳过裁判直接登记 | 4 项降级测试 |
| ②a | 连续 3 次传参错误不熔断 | CALLER_INPUT 绝不计入 | 3 次 `ERR_CALLER_INPUT_BAD` → 链不增长、不隔离、status None；`non_defect_counts == {"ERR_CALLER_INPUT": 3}` | 1 项测试 |
| ②b | 连续 3 个不同任务代码缺陷自动 Quarantined | 仅 ERR_TOOL_DEFECT_* 计入 | 3 个不同 task_id 的 `ERR_TOOL_DEFECT_SYNTAX` → 第 3 次 `just_quarantined=True`、状态 Quarantined、告警 detail 含 version/error_code/defect_task_ids/threshold；同任务重复失败不跳闸；EXT_DEP 不计入 | 4 项测试 |
| ②c | 冒烟通过自动解除隔离 | T2.4 沙箱冒烟 | `release_quarantine` 仅在 `SmokeTestResult.passed` 时翻回 Verified 并清链；失败冒烟不释放 | 1 项测试 |
| ③a | Major 升级折叠旧版 | SemVer 规则 | minor（+可选参数）→ 1.1.0 不折叠前驱；major（必填翻转）→ 2.0.0 且直接前驱 1.1.0 → Deprecated、祖父 1.0.0 保持 Verified | 2 项测试 |
| ③b | 90 天零调用自动淘汰 | 幂等分页巡检 | 91 天无调用 → Deprecated；89 天 → 保留；无调用记录用 created_at；近 20 次 11/20 < 60% → Deprecated、12/20 → 保留；重跑幂等零新增；Draft/Quarantined 跳过 | 6 项测试 |
| ③c | 契约 Diff 分类 | patch/minor/major | 无变更 → patch；+可选参数 → minor；删参/类型变/必填新增 → major；输出新增 → additive（minor）；输出删除 → major | 5 项测试 |
| ④ | 语义层 cosine 门控 | > 0.92 触发裁判 | 低于阈值零裁判调用直接登记；高于阈值 + judge True → `ACTION_CANDIDATE_MERGE`（matched_tool_id/score）；judge False/verdict 不兼容 → 登记；空注册表/嵌入爆炸 → CREATE_NEW | 8 项测试 |
| ⑤ | 预算与计数 | 每日预算 + 3s 硬超时 | 全有或全无扣减；拒绝零扣减；UTC 日滚动重置；attempts/timeouts/declines 计数正确 | 3 项测试 |
| ⑥ | 全量测试 | pytest 全部通过 | **267 passed，exit 0**（225 项零回归 + 42 项新增） | `python -m pytest tests -q` |
| ⑦ | 基准评估不回退 | 安全/去重/检索全绿 | safety **28/28=1.000**、leaks **0**、false_blocks **0/72**；dedup **0.944/0.028**；retrieve **1.000**；ALL CHECKS PASSED | `python benchmarks/evaluate.py` |

## 3. 关键实现决策

1. **裁判线程化而非进程隔离**：`BoundedLlmJudge` 用守护线程 + `join(timeout)` 实现
   3s 硬超时——零依赖、确定性可测；超时后守护线程自然消亡不阻塞进程退出。
2. **token 预算先扣后判**：估算基于 canonical 契约 JSON 长度（`// chars_per_token`），
   调用前扣减、拒绝全有或全无——预算耗尽时裁判零调用，降级路径零延迟。
3. **熔断只信错误码归因字典**：`classify_error` 对未知码 Fail-Loud（注册表是唯一
   权威）；非缺陷码只计量不计数——传参错误与外部依赖超时永不污染缺陷链。
4. **隔离是显式释放的**：`record_success` 不清隔离态；只有 Owner 修复版本 + T2.4
   冒烟通过才 `release_quarantine`——杜绝"成功一次就自动放回"的竞态。
5. **折叠只折直接前驱**：Major 升级把 `parent_version` 指向的版本折为 Deprecated，
   祖父版本保持原状——版本链语义清晰，回滚路径不断。
6. **巡检幂等且只扫活跃态**：仅 VERIFIED/RECOMMENDED 参与；Deprecated/Quarantined/
   Draft 跳过；重复 patrol 零新增——可安全挂在任意调度频率上。

## 4. 本 Session 修复的缺陷

1. **router.py L3 登记缺口**：level 3 `ACTION_CREATE_NEW` 决策不登记名称 →
   governed_name 不会追加 `_v2`。修复：与异常路径同权登记。
2. **输出面新增误判 breaking**：`_diff_property_map` 对输出 schema 传
   `additive_ok=False` 导致输出新增参数被归为破坏。修复：输出面一切新增 =
   additive（`allow_required_additive=True`），删除/类型变/必改必仍为 breaking。
3. **升级测试契约设计错误**：旧资产契约无必填参数时，"新增必填参数"按规则本就是
   Major——测试改用带必填参数的旧契约，minor/major 语义各归其位。

## 5. 下一步（Phase 3 收尾，见 `integrations/docs/PHASE2_PHASE3_PROMPTS.md`）

Session 9（全量交付终验）：T6.1 完整组织边界（`governance/rbac.py` 人员变动资产
托管移交 maintainer_group）+ T6.2 SHA-256 哈希链防篡改审计与 ROI 统计
（`governance/audit.py`，`verify_chain_integrity()`）+ T6.6 异步复核工作台
（`governance/review_workbench.py`，4 类人工介入事件 + RBAC 回调 + 7 天自动收敛）
+ 全量 24 任务端到端终验（`tests/test_full_system_e2e.py`）+ `FINAL_ACCEPTANCE_REPORT.md`。