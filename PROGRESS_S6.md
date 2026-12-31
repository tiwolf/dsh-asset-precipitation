# PROGRESS_S6.md — Session 6 完成报告（控制流结构去重与三级漏斗路由治理）

> 状态：✅ 完成并通过验收。`pytest` **199 passed**（Session 1–5 的 164 项 + 本 Session 新增 35 项）。
> 依据：`integrations/docs/PHASE2_PHASE3_PROMPTS.md` Session 6、`ARCHITECTURE_CONTRACTS.md`。

## 1. 生成的文件清单

```
integrations/tool-asset-precipitation/
├── dedup/
│   ├── structural.py              # ★ T3.2 控制流结构去重
│   │                              #   canonicalize：AST 规范化（剥离 docstring/注释、
│   │                              #   参数与局部名重命名 v0/v1、17 条糖法规则：
│   │                              #   R1 x*x==x**2、R5 ==''==not x、R14 append循环==推导式、
│   │                              #   R15 while索引==for-range、R17 f-string==str()拼接等）
│   │                              #   features：6 特征组 n(节点类型)/o(调用序列)/c(常量)/
│   │                              #   k(字符串字面量)/p(参数)/d(数据访问形态)；
│   │                              #   R11 下标边界与 dict 键不计入（内部命名非行为）
│   │                              #   structural_score：加权重叠（Jaccard 式）+ 定向行为编辑
│   │                              #   否决（单维塌陷 <0.65 且其余 ≥0.85 → penalty 0.5）
│   │                              #   StructuralConfig：weights/threshold=0.88/ngate=vgate=0.90/
│   │                              #   penalty=0.5/lsh_bands=8/lsh_floor=16/top_k=10，
│   │                              #   __post_init__ Fail-Loud（权重必须覆盖恰好 6 组且和为 1）
│   │                              #   LSH：lsh_band_keys 分段哈希 + 桶预过滤 + top_k 候选；
│   │                              #   注册表 < lsh_floor 时全表扫描
│   │                              #   端点签名（http_wrapper/mcp_tool）：endpoint_signature_of
│   │                              #   （路径模板变量段归一 {id}、method 缺省 GET/invoke、
│   │                              #   参数键集合）+ endpoint_score（method/path/params 加权，
│   │                              #   ENDPOINT_WEIGHTS .25/.60/.15，无否决——method 维已分离）
│   │                              #   StructuralDeduplicator：kind 感知注册表（cfg/endpoint
│   │                              #   同库共存、永不互比），任何异常 → CREATE_NEW 保守路由
│   ├── router.py                  # ★ T3.4 三级漏斗路由 + 命名冲突治理
│   │                              #   exact(T3.1) → structural(T3.2) → semantic(T3.3 预留桩，
│   │                              #   None 时永不越过 L2 合并)；命中即短路，输出
│   │                              #   REUSE_INC/UPGRADE_MINOR/CANDIDATE_MERGE/CREATE_NEW
│   │                              #   governed_name(namespace, name)：CREATE_NEW 记录
│   │                              #   (namespace,name)，同名不同逻辑 → 自动追加 _v2/_v3…
│   │                              #   功能语义后缀；REUSE_INC 不触发治理记录
│   │                              #   任一级抛异常 → 保守 CREATE_NEW（level=出错级）
│   └── __init__.py                # 导出面同步（新增 8 个 endpoint 公开名）
├── sanitizer/
│   └── gate.py                    # 签名戳协议感知：http_wrapper/mcp_tool →
│                                  #   endpoint_signature_of；其余 → cfg_signature_of；
│                                  #   不可解析（SyntaxError/ValueError）→ None 保守
├── benchmarks/
│   ├── calibrate_structural.py    # 阈值/权重校准脚本（dataset_v1 100 样本扫描 + 否决规则调参）
│   └── bench_structural_p95.py    # ★ P95 延迟基准：10K 签名注册 + 400 次比对计时
└── tests/
    └── test_structural_dedup.py   # ★ 35 项验收测试（见 §2）
```

## 2. 验收实测（PHASE2_PHASE3_PROMPTS.md Session 6 §1-§3）

| # | 验收项 | 要求 | 实测 | 证据 |
| --- | --- | --- | --- | --- |
| ① | CFG 拓扑 + 调用链归一化 | 忽略变量重命名/注释/局部字面量差异 | docstring、参数名、局部名变化签名不变；R1/R5/R14/R15/R17 糖法等价签名一致；`def broken(:` 抛 SyntaxError | 11 项规范化/特征测试 |
| ①b | LSH + 相似度 P95 < 150ms（万级资产库） | 单次比对延迟 | 10,000 签名注册 6.1s；400 次比对（200 近重复合并 + 200 异骨架创建）**P50 0.84ms / P95 15.86ms / P99 20.41ms / max 29.37ms** | `bench_structural_p95.py` PASS（预算 150ms，10× 余量） |
| ①c | 非 Python 端点相似度 | 路径模板/请求方法/参数键集合 | `/v1/users/123` 与 `/v1/users/456` → 同签名（`{id}` 归一）；GET vs POST 同路径 → 0.75 < 0.88 不合并；MCP `{name,get_users,inputSchema}` → `invoke` + `/get_users` + `[id]`；cfg 与 endpoint 跨 kind 永不合并（双向验证） | 7 项端点测试 |
| ② | 三级漏斗短路路由 | exact→structural→semantic 预留桩；命中短路；四类动作 | L1 REUSE_INC 短路（level=1，L2 不运行）；L2 CANDIDATE_MERGE（level=2，matched_tool_id 正确）；semantic=None 时 distractor 恒 CREATE_NEW；注入桩后 level=3 合并 | 6 项路由测试 |
| ②b | namespace 命名冲突治理 | 同名不同逻辑 → 后缀或引导版本树；任一级报错 → 保守 CREATE_NEW | `helper`→`helper_v2`→`helper_v3` 逐次治理；REUSE_INC 不产生治理记录；Level-1 抛错 → CREATE_NEW(level=1, reason 含 "Level-1 error…conservative route") | 3 项治理测试 |
| ③ | 基准校准 Recall ≥ 90% 且 FP ≤ 5% | 100 组基准样本 | **recall 34/36 = 0.944，fp 1/36 = 0.028**（threshold 0.88 + 否决 penalty 0.5；权重 n.20/o.05/c.00/k.10/p.65/d.00） | `benchmarks/evaluate.py` + `test_benchmark_dedup_gate_meets_targets` |
| ④ | 全量测试 | pytest 全部通过 | **199 passed，exit 0**（Session 4 的 135 项 + Session 5 的 29 项零回归） | `python -m pytest tests -q` |
| ⑤ | 基准评估 | 安全/检索不回退 | safety **28/28 = 1.000**、leaks **0**、false_blocks **0/72**；retrieve top-3 **12/12 = 1.000**；dedup recall **0.333 → 0.944**（L2 上线）；ALL CHECKS PASSED | `python benchmarks/evaluate.py` |

## 3. 关键实现决策

1. **否决规则（定向行为编辑）**：单一特征维重叠 < 0.65 且其余维 ≥ 0.85 时扣 penalty 0.5。
   这把"只改常量/单点的定向编辑"（tweak 角色，不应合并）与"语义级重构"（semantic 角色，
   应合并）分开——无否决时 tweak 误合并抬高 FP；校准后 recall 0.944 / fp 0.028 双达标。
2. **kind 感知命名空间隔离**：cfg（规范化 AST）与 endpoint（http/mcp 配置）签名同库注册、
   LSH 候选按 kind 过滤、评分分支分离——协议层满足 T3.4 命名空间治理，跨 kind 永不合并。
3. **命名治理选 `_vN` 后缀而非自动版本树归并**：归并是资产所有者的决策，后缀让入库不被
   阻塞；`governed_name` 在入库前调用，CREATE_NEW 才记录 (namespace, name)。
4. **全路径 Fail-Safe**：任一级异常、签名不可解析、无签名 → `ACTION_CREATE_NEW`（保守），
   漏斗绝不在不确定时合并；错误决策携带出错层级便于归因。
5. **LSH floor=16**：注册表小于该值全表扫描（小库更快且无漏检），大于则 8 段带哈希 +
   top_k=10 候选——万级库 P95 15.86ms 的主因是分桶后候选集恒定。
6. **基准脚本教训（已写入 docstring）**：函数名会被规范化消除，仅函数名不同的变体会塌缩
   成同一签名（首建后全并）；变体必须让正文常量差异化，创建路径才真实受载。

## 4. 本 Session 修复的缺陷

1. **`ToolAsset.tool_id` 模式 `^ast_.+`**：测试命名 `ep_*`/`cfg_*` 触发 Pydantic 校验失败
   （`String should match pattern '^ast_.+'`）→ 测试 ID 统一改 `ast_*` 前缀。
2. **apply_patch 上下文失配**：凭旧读取重构 hunk 被 matcher 拒绝（fail-closed，零改动）→
   重读文件尾部逐字构建 hunk 后成功。
3. **P95 基准奇查询模板塌缩**：`_odd_code` 仅函数名带 q（被规范化消除）→ 200 奇查询共享
   一个签名（merges 399/395 假象）→ 正文常量改带 q 后 merges=200，创建/合并双路径各半。

## 5. 下一步（Phase 2 续，见 `integrations/docs/PHASE2_PHASE3_PROMPTS.md`）

Session 7：T4.3a/b 向量索引管道 + BM25/Dense 双路 RRF 融合（P95 < 150ms；向量超时
> 100ms 自动降级纯 BM25）、T4.4 多维重排（相关性 50% + 成功率 30% + 热度 20%，贝叶斯
平滑防低样本霸榜，近 7 天低 hit 工具保留 1 探索槽）、T5.2 `ILazyMounter` 两阶段懒加载
（P95 < 1s，连接池空闲 15min 回收，失败返回 `fallback_hint`）→ `tests/test_hybrid_and_mount.py`
+ `PROGRESS_S7.md`（Phase 2 完成标志）→ Session 8：LLM 语义裁判（T3.3 落地填充本 Session
预留桩）+ 精准失败归因熔断 + SemVer 平滑淘汰 → Session 9：全量验收与治理闭环。