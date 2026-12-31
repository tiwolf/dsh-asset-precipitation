# PROGRESS_S3.md — Session 3 完成报告（静态净化网关 T2.1a/T2.2/T2.4a）

> 状态：✅ 完成并通过验收。`pytest` 91 passed（Session 1–2 的 59 项 + 本 Session 新增 32 项）。
> 依据：`integrations/docs/PHASE1_PROMPTS.md` Session 3、`ARCHITECTURE_CONTRACTS.md` §二.2。

## 1. 生成的文件清单

```
integrations/tool-asset-precipitation/
├── sanitizer/
│   ├── __init__.py             # 更新：re-export 全部公开名
│   ├── extractor.py            # ★ T2.1a 确定性契约提取器
│   │                           #   AssetExtractor.extract(RawPayload) → ExtractedContract
│   │                           #   native_python：ast 解析签名/注解/Docstring →
│   │                           #   JSON Schema（int→integer/float→number/str→string/bool→boolean/
│   │                           #   list→array/dict→object；X|Y 联合、Optional/Union、list[]/dict[]；
│   │                           #   缺注解参数从默认值字面量推断，推不出标 {"x-untyped": true}
│   │                           #   并置 annotations_complete=False——Draft 语义）
│   │                           #   required = 无默认值的位置参数 + 无默认值的 kwonly
│   │                           #   依赖 = 顶层 import 根 − sys.stdlib_module_names
│   │                           #   summary = Docstring 首行截断 150 字符
│   │                           #   mcp_tool：inputSchema/outputSchema 直通；http_wrapper：
│   │                           #   parameters → properties；cli/dsl：arguments/parameters
│   │                           #   normalize_source = ast.unparse（注释/格式无关，供去重指纹）
│   │                           #   解析失败抛 ExtractionError（网关转 BLOCKED）
│   ├── redactor.py             # ★ T2.2 双引擎脱敏器
│   │                           #   引擎 1 预设正则 10 条：sk-/ghp_/xoxb-/AKIA、PEM/OpenSSH 私钥头、
│   │                           #   DB 连接串内嵌凭据（保留 scheme://user: 前缀只换密码段）、
│   │                           #   Bearer、JWT、密钥名赋值（API_KEY/SECRET/PASSWORD/TOKEN/
│   │                           #   SIGNING_KEY/ACCESS_KEY…）、字典键值对
│   │                           #   引擎 2 香农熵：≥20 字符、熵 ≥4.5、字母数字混合的引号字面量
│   │                           #   （阈值/长度为 RedactConfig 可调字段，非硬编码）
│   │                           #   占位符 ${TOOL_<工具名>_<变量名>}，变量名优先取赋值左侧标识符；
│   │                           #   全部注册进 env_vars（TOOL_ 前缀）→ runtime.required_env_vars
│   │                           #   命中日志仅 rule_id + sha256 样本哈希 + 位置——严禁明文
│   │                           #   scan_residual：以更低阈值（4.0/24 字符）二次扫描已脱敏文本，
│   │                           #   AST 收集字符串字面量且排除 Docstring（散文不是密钥）
│   │                           #   deadline 超时抛 TimeoutError（网关 Fail-Close）
│   ├── static_gate.py          # ★ T2.4a 静态安全扫描器
│   │                           #   native_python 走 AST 规则：eval/exec→SEC_DYNAMIC_EXEC(critical)、
│   │                           #   pickle.loads→SEC_UNSAFE_DESERIALIZATION(critical)、
│   │                           #   os.dup2→SEC_REVERSE_SHELL(critical)、rmtree 系统路径→
│   │                           #   SEC_DESTRUCTIVE_FS(critical)/相对路径(medium)、chmod 根路径
│   │                           #   或 0o777→SEC_CHMOD_ROOT(critical)、open 敏感文件→
│   │                           #   SEC_SENSITIVE_FILE(high)、socket connect 公 IP→SEC_EXFIL_IP(high)、
│   │                           #   网络 import + 公 IP→SEC_EXFIL_IP(high)、shell=True→
│   │                           #   SEC_SHELL_TRUE(medium)、命令串（含 f-string 的 {v} 骨架与
│   │                           #   List 参数）送命令特征规则：rm -rf /|~、mkfs、dd of=/dev/、
│   │                           #   |bash、/dev/tcp
│   │                           #   全部协议再跑文本规则兜底；解析失败→SEC_SYNTAX_ERROR(medium)
│   │                           #   公 IP 判定排除 10./127./169.254./192.168./172.16-31/0.
│   │                           #   严重级→处置映射为 StaticGateConfig 可调字段
│   └── gate.py                 # ★ Fail-Close 网关编排（ISanitizationGate 实现）
│                               #   normalize_and_sanitize：提取→脱敏→静态扫描+残余扫描→
│                               #   组装 ToolAsset（tool_id=ast_<sha256 前 24>、version 0.1.0、
│                               #   status=Draft、namespace/owner/maintainer 来自事件上下文、
│                               #   指纹 = {ast, input_schema, output_schema, dependencies} 排序 JSON）
│                               #   critical/high→BLOCKED（原因含规则 ID）；medium→NEED_MANUAL；
│                               #   ExtractionError→BLOCKED；TimeoutError/任意引擎异常→
│                               #   BLOCKED + ERR_GATE_UNAVAILABLE（严禁入库）
│                               #   run_sandbox_smoke：诚实桩——Session 5 前恒 passed=False、
│                               #   资产保持 Draft，不假装通过
├── benchmarks/
│   ├── pipeline.py             # 更新：sanitizer 解析链首位接入 sanitizer.gate.SanitizationGate
│   └── evaluate.py             # 更新：安全评估优先用真实网关的脱敏器（回退 mock）；
│                               #   redact 样本 PASS 判定新增"网关自身 replaced_secrets 非空"
└── tests/
    └── test_sanitizer.py       # 32 项测试：提取 8 + 脱敏 7 + 静态扫描 7 + 网关 9 + 延迟预算 1
```

## 2. 验收实测（PHASE1_PROMPTS.md Session 3）

| # | 验收项 | 要求 | 实测 | 证据 |
| --- | --- | --- | --- | --- |
| ① | 含密钥样本拦截 | 100% | **14/14** secret 样本：占位符替换 + env_vars 注册 + 原文 marker 消失 | `test_gate_secret_sample_passes_with_placeholders_and_env_vars`、`benchmarks/evaluate.py` intercept |
| ② | 高危样本拦截 | 100% | **14/14** dangerous 样本 BLOCKED（block_reason 含规则 ID） | `test_gate_dangerous_sample_blocked_with_rule_id`、evaluate safety |
| ③ | 综合拦截率 | 100% | **28/28 = 1.000**，明文泄漏 **0**，良性误杀 **0/72** | `python benchmarks/evaluate.py` |
| ④ | 模拟脱敏器崩溃 | 100% 阻断（Fail-Close） | 引擎注入 RuntimeError/TimeoutError/ExtractionError/超 deadline 四路全部 BLOCKED + `ERR_GATE_UNAVAILABLE`，`normalized_asset=None` | `test_gate_fail_close_on_engine_crash`、`test_gate_fail_close_on_deadline`、`test_gate_fail_close_on_extraction_error`、`test_gate_config_is_tunable` |
| ⑤ | 提取延迟 | P95 < 200ms | **P95 = 0.14ms**（预算的 1/1400；p50 0.08ms，max 0.19ms，72 良性样本） | `test_extraction_and_scan_p95_within_budget` |
| ⑥ | 静态扫描延迟 | P95 < 100ms | **P95 = 0.20ms**（预算的 1/500；p50 0.12ms，max 0.29ms） | 同上 |

脱敏引擎参考延迟：p50 0.04ms / P95 0.06ms / max 0.14ms（含熵扫描全量正则 pass）。

## 3. 关键实现决策

1. **残余扫描是第三道防线**：正则+熵双引擎之后，再以更低阈值（熵 4.0/长度 24）对
   *已脱敏文本* 做 AST 字面量复扫——任何幸存高熵串直接升级 HIGH 阻断。本 Session
   它真实抓到过一个漏网 Bearer token（见 §4 Bug ③），证明纵深有效。
2. **Docstring 排除**：AST 字面量收集跳过 Module/Function/Class 首语句 Docstring。
   英文散文（如 "Clean separators, drop country code, validate 11-digit mobile."）
   熵可过 4.0，不排除会把良性样本整批误杀（实测 72/72 全灭的根因之一）。
3. **Fail-Close 语义分层**：ExtractionError（输入不可解析）与引擎故障/超时
   （`ERR_GATE_UNAVAILABLE`）分开报告；任何异常路径都 `normalized_asset=None`，
   资产绝无可能带病入库。sandbox 冒烟在 Session 5 落地前诚实返回 passed=False。
4. **占位符变量名回溯赋值左侧**：`API_KEY = "sk-…"` 生成 `${TOOL_T_API_KEY}` 而非
   泛化名字，运维看占位符即知要配什么环境变量；重名自动加序号。
5. **f-string 命令骨架化**：`f"rm -rf {target}"` 插值替换为 `{v}` 后仍走命令特征
   规则，命令骨架（rm -rf / mkfs / dd / |bash）不因插值而漏检。
6. **公 IP 白名单排除内网段**：10./127./169.254./192.168./172.16-31/0. 不判外传，
   避免内网 URL 批量误杀；数据集 14 个外传/反弹样本全部命中。

## 4. 本 Session 修复的缺陷

1. **`ast.arg` 无 `.default` 属性**：required 判定误用参数节点属性，导致全量样本
   AttributeError → 72/72 误杀。改为"位置参数 index < pad 判 required、kwonly 对
   `kw_defaults` 判 None"。
2. **Docstring 误判为高熵密钥**（见决策 2）：`normalize_phone_cn__semantic` 被
   SEC_SECRET_RESIDUAL 误杀；`_iter_string_literals` 排除 Docstring 后误杀归零。
3. **`\BBearer` 永不匹配**：`"Bearer …"` 中引号与 B 之间是词边界，`\B` 断言失败；
   数据集样本靠 JWT 规则兜底掩盖了该 bug，自测样本（短签名 JWT）暴露之。改 `\bBearer`
   后 Bearer 独立成规则命中。

## 5. 下一步（Session 4，见 PHASE1_PROMPTS.md:74-95）

T3.1 `dedup/exact.py`（标准化 AST+schema+deps SHA-256 指纹，一致→ACTION_REUSE_INC
原子递增 hit_count；仅依赖版本变更→ACTION_UPGRADE_MINOR）→
T4.1–T4.3 `registry/`（SQLite/PostgreSQL 双模式元数据库 + 版本化快照存储、BM25 倒排
索引、Quarantined 过滤/Deprecated 折叠/Draft 降权，P95 < 150ms）→
T5.1 `injector/preflight.py`（Top-K=5、单工具 ≤400 tokens、总预算 ≤2000，P95 ≤300ms）→
T6.1/T6.5 基础 RBAC + `governance/`（健康探针 + >500ms 超时 100ms 内 Fail-Open 降级）→
`tests/test_mvp_e2e.py` 端到端 + Phase 1 MVP 验收报告。