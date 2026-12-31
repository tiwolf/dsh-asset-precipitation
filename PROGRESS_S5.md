# PROGRESS_S5.md — Session 5 完成报告（非结构化脚本参数化、轻量摘要与隔离沙箱冒烟）

> 状态：✅ 完成并通过验收。`pytest` **164 passed**（Session 1–4 的 135 项 + 本 Session 新增 29 项）。
> 依据：`integrations/docs/PHASE2_PHASE3_PROMPTS.md` Session 5、`ARCHITECTURE_CONTRACTS.md`。

## 1. 生成的文件清单

```
integrations/tool-asset-precipitation/
├── sanitizer/
│   ├── unstructured_extractor.py  # ★ T2.1b 非结构化脚本上下文剥离与参数化
│   │                              #   双模式：确定性规则匹配（默认，P95 < 200ms）+
│   │                              #   LLM 辅助参数化（opt-in，P95 < 3s，可插拔
│   │                              #   MockLLMParameterizer / RealLLMParameterizer）；
│   │                              #   规则集有序：task_id → temp_path → endpoint_url →
│   │                              #   host_port → batch_date → data_path → numeric_flag，
│   │                              #   硬编码字面量 → ${VAR} + JSON Schema input_schema
│   │                              #   （type/example/x-literal-kind）；LLM 失败/超时
│   │                              #   自动回退确定性结果（llm_fallback=True，绝不失败管线）；
│   │                              #   强绑定脚本丢弃并记录原因码：interactive_input /
│   │                              #   privileged_op / host_mount（DiscardReason）；
│   │                              #   JSON 配置与非 cli/dsl 协议抛 ExtractionError
│   ├── summarizer.py              # ★ T2.3 功能摘要与多维标签
│   │                              #   硬红线：单条摘要 ≤ 150 tokens（SUMMARY_TOKEN_BUDGET），
│   │                              #   摘要 + compact_schema ≤ 400 tokens（COMPACT_TOKEN_BUDGET，
│   │                              #   fit_compact 逐步裁剪摘要、schema 结构保持完整）；
│   │                              #   降级链：LLM（opt-in）→ Docstring 首行 → 首行注释 →
│   │                              #   函数名 humanize → tool_name；summary 总在词边界截断
│   │                              #   并标 truncated；classify_domain 关键词表 →
│   │                              #   data_processing/file_io/network/system_administration/
│   │                              #   text_processing，未命中 → general；tags=[protocol]+[domain]
│   ├── sandbox_smoke.py           # ★ T2.4b 隔离沙箱冒烟（替换 Session 3 诚实桩）
│   │                              #   build_smoke_cases：从 input_schema 构造边界样例
│   │                              #   （空串/0/空容器），路径属性 → MOCK_FILE_SENTINEL，
│   │                              #   由后端在自建沙箱内物化真实 Mock 临时文件
│   │                              #   SubprocessSandboxRunner（默认，零依赖）：每跑一个新
│   │                              #   临时目录（无宿主机卷挂载）、环境清洗（仅 TEMP/TMP/
│   │                              #   SYSTEMROOT）、wrapper 内建守卫：open/os.remove/
│   │                              #   os.makedirs 写限制在沙箱内、读限制在沙箱+只读系统
│   │                              #   根、socket 默认断网白名单（默认全拒）
│   │                              #   DockerSandboxAdapter（opt-in）：docker run --rm
│   │                              #   --network none --read-only --user 1000:1000（非 root），
│   │                              #   仅挂载沙箱临时目录；gvisor=True 走 runsc 运行时；
│   │                              #   无 Docker 构造期抛 ERR_MOUNT_SOURCE_UNAVAILABLE
│   │                              #   （Fail-Loud，绝不静默降级到弱后端）
│   │                              #   默认超时 10s（DEFAULT_SMOKE_TIMEOUT_S）；状态映射：
│   │                              #   返回码 0 且全部用例通过 output_schema → Verified；
│   │                              #   超时/崩溃/schema 不符/用例失败 → Draft；
│   │                              #   隔离违规 → Draft + security_hit=True
│   ├── gate.py                    # 集成改造（Fail-Close 编排不变）：
│   │                              #   ① 构造参数新增 summarizer/unstructured/smoke_runner
│   │                              #      （均可注入，默认 Summarizer/UnstructuredExtractor/
│   │                              #      SandboxSmokeRunner）
│   │                              #   ② _run：JSON 提取失败且协议为 cli_script/dsl_rule →
│   │                              #      路由 T2.1b 参数化器；discarded → BLOCKED，
│   │                              #      reason 含 "UNSTRUCTURED_DISCARD[<原因码>]"；
│   │                              #      静态扫描改扫参数化后的最终文本
│   │                              #   ③ _build_asset：摘要经 Summarizer 兜底链生成，
│   │                              #      fit_compact 压入 400 token 红线；domain/tags 入
│   │                              #      classification；净化后文本按 tool_id 缓存
│   │                              #   ④ run_sandbox_smoke 真实化：有缓存代码 → 真跑沙箱；
│   │                              #      无缓存 → 诚实 Draft（"no sanitized code cached"）
│   └── __init__.py                # 导出面同步（新增 8 个公开名）
└── tests/
    └── test_phase2_sandbox.py     # ★ 29 项验收测试（见 §2）
```

## 2. 验收实测（PHASE2_PHASE3_PROMPTS.md Session 5 §4）

| # | 验收项 | 要求 | 实测 | 证据 |
| --- | --- | --- | --- | --- |
| ① | Shell 硬编码路径剥离参数化 | `/tmp/task_xxx`、任务 ID、业务常量 → `${VAR}` + input_schema；强绑定脚本丢弃 + 原因码 | `task_77`→`${TASK_ID}`、URL→`${ENDPOINT_URL}`、`--workers 8`→`${NUM_WORKERS}`(integer)；`read -p`/`sudo`/`/etc/passwd`+`/mnt` 分别丢弃为 interactive_input/privileged_op/host_mount；JSON 配置与非 cli 协议抛 ExtractionError | `test_phase2_sandbox.py` 参数化 9 项 |
| ①b | 确定性 P95 < 200ms | 规则匹配双模式默认档 | 30 组样本 ×3 轮实测 **P95 < 200ms**（result.elapsed_ms 断言） | `test_deterministic_p95_under_200ms` |
| ①c | LLM 辅助合并与失败回退 | 可插拔 Mock/真实适配器；失败不炸管线 | MockLLMParameterizer 合并 `RETRY_COUNT`（llm_assisted）；适配器抛错 → llm_fallback=True、mode 回 deterministic、参数化结果完整 | `test_llm_assisted_mode_merges_mock_parameters`、`test_llm_failure_falls_back_to_deterministic_result` |
| ② | 摘要 ≤ 150 tokens + 降级兜底 | 严格体积红线；LLM 不可用降级 Docstring/首行注释/函数名 | 2400 词 docstring 截断后 estimate_tokens ≤ 150 且 truncated=True；兜底链四级 source 逐一验证（docstring→comment→function_name→tool_name）；LLM 可用时 source=llm；fit_compact 后摘要+schema ≤ 400 tokens 且摘要非空 | `test_phase2_sandbox.py` 摘要 6 项 |
| ③ | 沙箱越权拦截与状态标记 | 越权读写宿主机/超时被隔离拦截并正确标记 | 写 `SYSTEMROOT` → security_hit=True + Draft（断言文件未被创建）；`socket.create_connection` → security_hit=True；`time.sleep(2)` 对 0.5s 预算 → timed out → Draft；输出类型不符 output_schema → Draft；干净模块 → Verified + exit 0；路径属性 Mock 临时文件真实物化后可读 | `test_phase2_sandbox.py` 沙箱 8 项 |
| ③b | 超时默认值与非 root | 默认超时 10s；容器后端非 root | `DEFAULT_SMOKE_TIMEOUT_S = 10.0`；Docker argv 固定 `--user 1000:1000 --network none --read-only` | 代码 + `test_docker_backend_fails_loud_without_docker` |
| ④ | gate 集成与诚实性 | 无缓存资产不得冒充 Verified；host-bound 脚本 BLOCKED | 净化后冒烟 → Verified；未缓存 tool_id → Draft（"no sanitized code cached"）；cli 资产冒烟 → 诚实 Draft（"requires an execution endpoint"）；`read -p` 脚本 → BLOCKED 含 `UNSTRUCTURED_DISCARD[interactive_input]`；shell 脚本 PASS 且 input_schema 含 TASK_ID；docstring 摘要/domain/tags 正确入资产 | `test_phase2_sandbox.py` gate 集成 5 项 |
| ⑤ | 全量测试 | pytest 全部通过 | **164 passed，exit 0**（Session 4 的 135 项零回归） | `python -m pytest tests -q` |
| ⑥ | 基准评估 | 安全/检索不回退 | safety **28/28=1.000**、leaks **0**、false_blocks **0/72**；retrieve top-3 **12/12=1.000**；dedup recall **12/36=0.333**（L2/L3 属 Session 6/8，`--check` 该项如实报红，与 Session 4 持平） | `python benchmarks/evaluate.py` |

## 3. 关键实现决策

1. **哨兵延迟物化（MOCK_FILE_SENTINEL）**：冒烟用例的路径属性先以哨兵形式存在，由
   后端在*自己的*沙箱目录内物化真实文件。早先"调用方建目录→后端再建目录"的两段式
   会让用例路径悬空或触发读越界误报；哨兵方案让每个后端对自己的沙箱负全责。
2. **子进程后端诚实标注局限**：wrapper 守卫（open/remove/makedirs/网络）是进程内
   monkey-patch，能拦截绝大多数越权但非内核级隔离；真正的非 root/命名空间隔离由
   Docker/gVisor 后端承担。文档与 docstring 如实声明，不夸大默认后端强度。
3. **Docker 后端 Fail-Loud**：`shutil.which("docker") is None` 时构造期抛
   `ERR_MOUNT_SOURCE_UNAVAILABLE`，绝不静默退回弱后端——隔离等级是安全契约，
   不允许"能用就行"的隐性降级。
4. **规则顺序敏感性**：`task_id` 规则先于 `temp_path`/`data_path` 执行，`/tmp/task_77/x`
   会先被拆成 `/tmp/${TASK_ID}/x`；`temp_path` 正则对占位符不再匹配，最终文本仍含
   `/tmp/` 前缀但无任何宿主机字面量。测试断言"字面量消失 + 占位符存在"而非特定
   变量组合，避免规则顺序调整造成脆断言。
5. **LLM 双适配器都是 best-effort**：`MockLLMParameterizer`（hermetic 测试/基准）与
   `RealLLMParameterizer`（调用方注入同步完成函数）共享同一 Protocol；任何异常/
   超时都只置 `llm_fallback=True` 并返回确定性结果——LLM 是增强项，不是依赖项。
6. **冒烟用例是"单例全参数"而非"逐属性"**：一个用例填满 schema 全部属性（边界值），
   对多参数函数才构成可执行调用；逐属性用例会必然触发 missing-argument 假失败。
7. **摘要 400 token 红线只裁摘要不裁 schema**：`fit_compact` 反复按 20% 裁剪摘要
   （下限 16 tokens），`compact_schema` 结构保持完整——检索靠 schema 匹配意图，
   schema 残缺的资产等于不可检索。

## 4. 本 Session 修复的缺陷

1. **`typing.Protocol` 与 `core.models.Protocol` 命名冲突**：summarizer/unstructured
   两个模块同时导入两个 `Protocol`，后者覆盖前者导致 `class SummaryLLM(Protocol)`
   继承 Enum 报 `TypeError`；typing 版改名 `TypingProtocol` 导入。
2. **wrapper `os.remove` 守卫死代码**：初版 lambda 先污染 `os.remove` 再捕获
   `_real_remove`，捕获到的是坏引用；改为先存真函数再定义守卫。
3. **Docker 后端容器路径错误**：argv 曾把宿主机绝对路径传进容器；容器内文件位于
   `/sandbox` 挂载点，改为 `/sandbox/tool_under_test.py`、`/sandbox/cases.json`。
4. **`task_\d{3,}` 漏掉两位数任务 ID**：`task_77` 不被参数化；放宽为 `task_\d{2,}`。
5. **逐属性冒烟用例**（见决策 6）：多参数函数必然假失败，改为单例全参数。

## 5. 下一步（Phase 2 续，见 `integrations/docs/PHASE2_PHASE3_PROMPTS.md`）

Session 6：T3.2 控制流结构去重（CFG + 调用链 + LSH，P95 < 150ms）与 T3.4 三级漏斗
路由治理（含 namespace 命名冲突治理），`tests/test_structural_dedup.py` + 100 组基准
校准（Recall ≥ 90%、FP ≤ 5%）→ Session 7：混合检索重排与两阶段懒加载 →
Session 8：LLM 语义裁判与 SemVer 淘汰 → Session 9：全量验收与治理闭环。