# PROGRESS_S7.md — Session 7 完成报告（混合检索、多维重排与懒加载；Phase 2 完成标志）

> 状态：✅ 完成并通过验收。`pytest` **225 passed**（Session 1–6 的 199 项 + 本 Session 新增 26 项）。
> 依据：`integrations/docs/PHASE2_PHASE3_PROMPTS.md` Session 7、`ARCHITECTURE_CONTRACTS.md`。

## 1. 生成的文件清单

```
integrations/tool-asset-precipitation/
├── registry/
│   ├── hybrid_search.py           # ★ T4.3a/b 混合检索层
│   │                              #   LocalTfIdfEmbedder：零依赖确定性 TF-IDF 稠密化
│   │                              #   （fit 一次性、二次 fit ValueError；未知词贡献 0；L2 归一）
│   │                              #   RemoteEmbeddingProvider：稠密路预留（timeout_ms<=0
│   │                              #   与超时均 Fail-Loud → VectorServiceTimeout）
│   │                              #   VectorIndex：upsert 存归一化向量（增量）、search 只返回
│   │                              #   cosine>0 降序 ties-by-id
│   │                              #   HybridSearcher：BM25 + Dense 双路——向量层先提交线程、
│   │                              #   BM25 内联重叠等待；future.result(timeout=vector_timeout_ms)
│   │                              #   超时/异常 → 纯 BM25 降级（degraded=True, vector_used=False）；
│   │                              #   RRF 融合（score=Σ1/(k+rank)，k 可配，默认 60）
│   ├── reranker.py                # ★ T4.4 多维重排
│   │                              #   综合分 = 相关性 50% + 历史成功率 30% + 热度 20%
│   │                              #   （RerankConfig 权重和≠1 或负权 → ValueError Fail-Loud）
│   │                              #   bayesian_success_rate = (success + prior_trials*prior_rate)
│   │                              #   / (invoke + prior_trials)，先验 10 次 × 0.8——低样本不霸榜
│   │                              #   探索槽：fresh（创建 ≤7 天且 hit <5）最优者仅标记不摘除；
│   │                              #   仅当首位被非 fresh 占据时替换末位/追加（非破坏性）
│   └── __init__.py                # 导出面同步（+12 个混合/重排公开名）
├── injector/
│   ├── preflight.py               # ★ T5.1 升级：注入主路径接混合检索
│   │                              #   PreflightConfig += vector_tier_enabled/vector_timeout_ms/
│   │                              #   rrf_k/rerank_enabled；_sync_vector_index 增量同步
│   │                              #   （版本变化 upsert、离池 delete）；候选 → 状态因子过滤
│   │                              #   （隔离=不注入）→ RerankItem → Reranker.rerank → 注入
│   │                              #   （探索槽标记 OR 语义）；异常/关闭 → BM25 兜底不抛
│   └── lazy_mounter.py            # ★ T5.2 两阶段懒加载挂载器
│                                  #   阶段一 register_schema：只登记 schema（conn_ref=None），
│                                  #   不触连接器；阶段二 mount_and_prepare：连接池复用，
│                                  #   空闲 idle_recycle_sec（默认 900s=15min）回收再激活
│                                  #   失败语义：依赖缺失/env 未授权/RBAC 拒绝/连接器爆炸
│                                  #   → MountHandle(mount_status=FALLBACK, fallback_hint=…)
│                                  #   绝不抛穿调用方
├── benchmarks/
│   └── bench_hybrid_p95.py        # ★ P95 基准：1000 合成资产（40 词封闭词表）+ 400 查询
└── tests/
    └── test_hybrid_and_mount.py   # ★ 26 项验收测试（见 §2）
```

## 2. 验收实测（PHASE2_PHASE3_PROMPTS.md Session 7）

| # | 验收项 | 要求 | 实测 | 证据 |
| --- | --- | --- | --- | --- |
| ① | 混合检索 Top-3 命中 | ≥ 85% | **12/12 = 1.000**（BM25+Dense RRF 融合后无回退） | `benchmarks/evaluate.py` |
| ①b | 混合检索 P95 < 150ms | 1000 资产库 400 查询 | **P50 6.11ms / P95 7.68ms / P99 8.55ms / max 10.54ms**，degraded **0/400**（预算 20× 余量） | `bench_hybrid_p95.py` PASS |
| ② | 向量超时 >100ms 自动降级纯 BM25 | 降级不抛、结果可用 | 1ms 超时桩 → `degraded=True, vector_used=False`，BM25 序保留（t1,t2）；embed 爆炸同样降级 | 2 项降级测试 |
| ③ | RRF 融合排序正确 | 双路排名合成 | [t2,t1,t3] 融合序与手算 RRF 一致；k 可配生效 | RRF 测试 |
| ④ | 重排权重与贝叶斯平滑 | 50/30/20；低样本不霸榜 | 权重和≠1/负权 → ValueError；bayesian(1,1)=9/11≈0.818 < bayesian(90,100)=98/110≈0.891 | 2 项测试 |
| ⑤ | 探索槽保护 | 近 7 天低 hit 保留 1 槽；不破坏排序 | fresh 最优者仅标记；首位非 fresh 时替换末位；established（30 天前+hit 120）不占槽 | 3 项测试 |
| ⑥ | 懒加载 P95 < 1s | 200 次挂载 | **P95 < 1s**（native 隔离目录挂载） | 1 项测试 |
| ⑦ | 连接池空闲 15min 回收 | idle_recycle_sec=900 默认 | 0.01s 租约过期 → 复用前回收再激活（connector 恰好 2 次调用） | 1 项测试 |
| ⑧ | MCP 两阶段挂载 | schema 先行、激活按需 | register_schema 不触连接器；mount 激活后 connection 可用、池复用不重复连接 | 1 项测试 |
| ⑨ | 挂载失败返回 fallback_hint | 依赖缺失/env 未授权/RBAC/连接器爆炸 | 四类全部 `mount_status=FALLBACK` + 可读 fallback_hint，零异常抛穿 | 4 项测试 |
| ⑩ | 全量测试 | pytest 全部通过 | **225 passed，exit 0**（199 项零回归 + 26 项新增） | `python -m pytest tests -q` |
| ⑪ | 基准评估不回退 | 安全/去重/检索全绿 | safety **28/28=1.000**、leaks **0**、false_blocks **0/72**；dedup **0.944/0.028**；retrieve **1.000**；ALL CHECKS PASSED | `python benchmarks/evaluate.py` |

## 3. 关键实现决策

1. **向量层先提交、BM25 内联**：稠密路 future 先行提交，BM25 计算与向量等待重叠；
   `future.result(timeout)` 到点即降级——降级路径零额外延迟，健康路径零串行等待。
2. **降级只降向量路**：BM25 结果始终保留（degraded=True 但 ranked 非空），注入主路径
   拿到的永远是可用候选；`vector_tier_enabled=False` 时连线程都不建（纯 BM25 模式）。
3. **默认嵌入器零依赖**：LocalTfIdfEmbedder 确定性可复现（基准/测试可断言）；
   RemoteEmbeddingProvider 仅预留接口——真实稠密模型接入时替换 embed_fn 即可，
   超时语义（VectorServiceTimeout）已在接口层固化。
4. **向量索引增量同步**：`_index_versions` 记录上次入索引版本——版本变化才 upsert、
   离池才 delete，避免每请求全量重建（1000 资产 seed 仅 0.03s，但增量化保证万级库线性）。
5. **探索槽只标记不摘除**：established 工具永不因探索槽被移出候选（非破坏性），
   fresh 判定 = 创建 ≤7 天且 hit <5；重排后仅 1 个探索槽位。
6. **懒加载失败语义四分支**：依赖缺失/env 未授权/RBAC 拒绝/连接器爆炸 → 一律
   FALLBACK + fallback_hint（指向快照/手工装配路径），挂载器绝不让调用方崩溃。

## 4. 本 Session 修复的缺陷

1. **preflight.py NameError**：`datetime` 未导入即用于 `_utc_now` → 补
   `from datetime import datetime, timezone`（冒烟测试捕获，即修）。
2. **MCP 两阶段挂载缺陷**：`register_schema` 创建的池条目 `conn_ref=None`，原
   `_mount_mcp` 对已存在条目只刷租约 → connection 永远 None。修复：`conn_ref is None`
   与无条目同权走连接器激活（原地更新入池条目）。
3. **探索槽测试语义更新**：`test_exploration_slots_mark_unverified_assets` 原以
   "新入库"判 fresh，T4.4 语义为"近 7 天低 hit" → 测试资产改 30 天前创建 + hit 120
   （established，不占槽）对照 DRAFT fresh 资产。

## 5. 下一步（Phase 3，见 `integrations/docs/PHASE2_PHASE3_PROMPTS.md`）

Session 8：LLM 语义裁判（T3.3 落地填充漏斗 L3 预留桩——裁判 Prompt/裁决枚举/
置信度阈值）+ 精准失败归因熔断（失败分类 → 工具级/参数级熔断，半开探测）+
SemVer 平滑淘汰（废弃版本梯度降权）。Session 9：全量验收与治理闭环
（Phase 3 完成标志：PROGRESS_S9.md + 全基准 + 治理报表）。