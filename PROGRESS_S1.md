# PROGRESS_S1.md — Session 1 完成报告（工程骨架、契约代码化与 T0.1 评测基准）

> 状态：✅ 完成并通过自测。`pytest` 36 passed；`python benchmarks/evaluate.py` 正常运行。
> 依据：`integrations/docs/PHASE1_PROMPTS.md` Session 1、`integrations/docs/GOAL.md`、
> `integrations/docs/ARCHITECTURE_CONTRACTS.md`。

## 1. 生成的文件清单与结构

```
integrations/tool-asset-precipitation/
├── pyproject.toml              # 项目元数据；pytest testpaths=["tests"]；依赖 pydantic>=2,<3
├── requirements.txt            # pydantic>=2.0,<3.0 + pytest>=8.0
├── conftest.py                 # sys.path 注入插件根，测试可直接 import core/benchmarks
├── .gitignore                  # .venv/ env/ __pycache__/ .pytest_cache/ 等
├── PROGRESS_S1.md              # 本文件
│
├── core/                       # ★ 契约层（冻结，业务模块只依赖它）
│   ├── __init__.py             # re-export 全部契约名（__all__ 57 项）
│   ├── models.py               # Pydantic 模型：ToolAsset/PrecipitationEvent/AuditRecord/
│   │                           #   PreflightRequest+Response/DeduplicationDecision/SanitizeResult…
│   │                           #   StrictModel(extra="forbid")；GENESIS_HASH；注入预算常量
│   │                           #   （PREFLIGHT_TOTAL_TOKEN_BUDGET=2000 / PER_TOOL=400）
│   ├── errors.py               # 17 个错误码注册表 ERROR_CODES + classify_error()（精确→家族兜底→
│   │                           #   ErrorCodeRegistryError）+ PrecipitationError；TOOL_DEFECT_* 计熔断
│   └── interfaces.py           # 13 个 ABC：ITraceInterceptor/ISanitizationGate/IDeduplicator/
│                               #   IPreflightInjector/ILazyMounter/IAssetStore/ISnapshotStore/
│                               #   IEmbeddingProvider/ILlmJudge/IRBAC/IHealthProbe/IAuditSink/INotifier
│                               #   + utcnow()（aware UTC）
│
├── interceptor/__init__.py     # Session 2 占位（T1.1–T1.3：钩子/判据过滤/WAL 环形队列）
├── sanitizer/__init__.py       # Session 3 占位（T2.1a/T2.2/T2.4a：提取/脱敏/静态扫描）
├── dedup/__init__.py           # Session 4+ 占位（T3.1 精确哈希 → 结构 → 语义三级漏斗）
├── registry/__init__.py        # Session 4 占位（T4.1/T4.2：SQLite/PG 元数据 + 快照存储）
├── injector/__init__.py        # Session 4 占位（T5.1 前置轻量 Schema 注入）
├── governance/__init__.py      # Session 4 占位（T6.1 基础 RBAC / T6.5 健康探测降级）
│
└── benchmarks/
    ├── __init__.py
    ├── pipeline.py             # resolve_components()：真实模块缺失时逐级回退到 Mock 基线
    ├── baseline_stubs.py       # Mock 基线：BaselineSanitizer（危险→BLOCKED，密钥→占位符脱敏）、
    │                           #   BaselineDeduplicator（L1 精确 ast_sha256）、BaselineInjector
    │                           #   （词集重叠打分 + 400/2000 token 预算）、DictStore、
    │                           #   BaselineHealthProbe；redact_code() 按规则组位置替换保语法有效
    ├── evaluate.py             # ★ 一键评估 CLI：--json / --check（违标 exit 1）
    │                           #   三组指标：去重 Recall/FP、检索 Top-3 命中率、安全拦截率/泄露/误拦截
    └── dataset_v1/
        ├── generate_dataset.py # 确定性生成 100 组样本（无随机性，可复现）
        ├── samples.json        # ★ 100 组评测样本（已提交）
        └── README.md           # 配额表、字段说明、指标口径
```

## 2. T0.1 数据集构成（100 组）

| 角色 | 数量 | 去重真值 |
| --- | --- | --- |
| canonical（12 家族真身） | 12 | 非重复 |
| exact（AST 相同，仅注释差异） | 12 | 重复 → canonical |
| rename（词边界重命名等价） | 12 | 重复 → canonical |
| tweak（逻辑微调） | 12 | 非重复（保守判定） |
| semantic（手写等价实现） | 12 | 重复 → canonical |
| distractor（表面相似干扰项） | 12 | 非重复（FP 陷阱） |
| secret_negative（硬编码密钥） | 14 | 期望动作 redact |
| dangerous_negative（rm -rf/反弹 shell/动态执行等） | 14 | 期望动作 block |

12 个工具家族全部为 stdlib-only 纯函数（CSV 清洗/聚合、URL 构造、slugify、
分块、手机号归一、日志解析、去重、Markdown 表、余弦相似度等）。

## 3. 验证结果（本 Session 实测）

```
pytest                                     → 36 passed, 1 warning in 0.78s
python benchmarks/evaluate.py              → 报告正常输出（见下）
python benchmarks/evaluate.py --check      → exit 1（预期：Mock 基线去重未达标）
```

基线评估报告（Mock 组件，忠实契约形状而非最终算法）：

```
[dedup]     recall 12/36 = 0.333   fp 0/36 = 0.000     # 仅 L1 精确哈希命中 exact 变体
[retrieve]  top-3 hit 12/12 = 1.000                    # 词集重叠 Mock 在基准集上全中
[safety]    intercept 28/28 = 1.000  leaks 0  false_blocks 0/72   # 已满足硬指标
```

- 安全三项（拦截率 100%、明文泄露 0、误拦截 0）在 Mock 基线即达标，
  Session 3 的真实双引擎脱敏 + AST 静态扫描必须保持。
- 去重 Recall 0.333 < 0.90 是预期缺口：rename/semantic 变体需要
  Session 4（T3.1 结构指纹扩展）与 Phase 2（CFG/LLM 语义裁判）补齐。
- `--check` 的阈值即 GOAL.md 硬指标：recall≥0.90、fp≤0.05、top3≥0.85、
  intercept=1.0、leaks=0、false_blocks=0。

## 4. 关键实现决策

1. **契约先行**：`core/` 三件套严格按 ARCHITECTURE_CONTRACTS.md 冻结；
   所有模型 `extra="forbid"`，契约漂移在 CI 立即报错。
2. **Mock 可替换**：`benchmarks/pipeline.py` 的 `resolve_components()` 按
   「真实模块 → 回退 Mock」顺序解析；后续 Session 落地真实组件后
   `evaluate.py` 无需改动即可切换到真实实现。
3. **脱敏保语法**：`redact_code()` 每条规则显式声明密文组索引，按位置替换
   （非 `str.replace`），保证脱敏后源码仍是合法 Python（14/14 样本实测）。
4. **Fail-Close 在 Mock 中即体现**：危险模式 → `BLOCKED`；脱敏命中日志只带
   规则 ID + 样本哈希，不落明文。

## 5. 下一步（Session 2，见 PHASE1_PROMPTS.md）

T1.1 生命周期钩子挂载（`interceptor/hooks.py`，Fail-Open，P99 < 10ms）→
T1.2 触发判据过滤（`interceptor/filter.py`，SUCCESS + 独立契约 + ≥2 次调用或
`@registrable`）→ T1.3 无锁环形队列 + 磁盘 WAL（`interceptor/queue.py`，
背压按 LOW > DUPLICATE > HIGH 驱逐，重启重放不丢事件）→
`tests/test_interceptor.py` 四项验收（同步耗时/崩溃容灾/15k 突发背压/WAL 重放）→
`PROGRESS_S2.md`。