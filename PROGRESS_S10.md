# PROGRESS_S10.md — Session 10 完成报告（模块七：可视化分析与治理看板 T7.1–T7.4）

> 状态：✅ 完成并通过全量终验。`pytest` **323 passed**（Session 1–9 的 288 项 + 本 Session 新增 26 项
> + 后续冒烟报告持久化跟进 9 项，零回归）。
> `python benchmarks/evaluate.py` **ALL CHECKS PASSED**（dedup 0.944/0.028、retrieve 1.000、safety 28/28·leaks 0·false_blocks 0/72，无回退）。
> 依据：`TASKS_v2.1.md` 模块七（T7.1~T7.4）、`GOAL.md`、`ARCHITECTURE_CONTRACTS.md`。
> 全量任务自此达到 **28 项**（T0.1–T7.4）全部落地。

## 1. 生成的文件清单

```
integrations/tool-asset-precipitation/
├── dashboard/                     # ★ 模块七（新增包）
│   ├── __init__.py                # 导出面（DashboardApi/MetricsEngine/数据源/CSV 工具）
│   ├── models.py                  # ★ T7.1 看板读模型（pydantic 视图，零值结构恒返回）
│   │                              #   DashboardOverview/KpiCards/TrendPoint/DistributionSlice
│   │                              #   LeaderboardRow/AssetLineage/LineageNode/ReviewRow
│   │                              #   AuditRow/ChainVerifyResult/ApiError
│   ├── metrics.py                 # ★ T7.1 指标统计预聚合引擎（纯函数，无存储/无 RBAC）
│   │                              #   MetricsEngine.overview：累计沉淀数+状态分布、复用率
│   │                              #     （复用成功调用/同类任务工具总调用）、节省 Token、
│   │                              #     折算工时（Q9 基准 tokens_per_fresh_tool）、去重拦截数
│   │                              #     （按级别）；新增 vs 复用双趋势（7d 小时/30d 天分桶，
│   │                              #     零值填充）；Domain/Protocol 环形分布
│   │                              #   .leaderboard：ROI 单一真值源（reuse_count/success_rate/
│   │                              #     tokens_saved 排序，Top-N）
│   │                              #   .lineage：SemVer 版本血缘树 + 契约 + env_vars + 冒烟报告
│   │                              #   .review_rows/.audit_rows/.verify_chain
│   │                              #   DashboardConfig：cache_ttl_sec=60、tokens_per_fresh_tool
│   │                              #     =2000、leaderboard_limit=20、hourly_window_days=7
│   ├── api.py                     # ★ T7.1 看板查询 API（RBAC 过滤 + TTL 缓存 + CSV 导出）
│   │                              #   路由：GET /api/v1/dashboard/{overview,overview/export.csv,
│   │                              #     leaderboard,assets/{id}/lineage,reviews,audit/search,
│   │                              #     audit/verify}；POST .../assets/{id}/status、
│   │                              #     .../reviews/{id}/callback
│   │                              #   权限：Member 仅见本人命名空间/名下资产，Maintainer 全量，
│   │                              #     未知 actor→403、缺 actor→401（严禁越权统计）
│   │                              #   热点 GET 路由 TTL 60s 缓存（按 actor+参数键控，可失效）
│   │                              #   escape_csv_cell：公式注入前缀守卫 + HTML 实体转义
│   │                              #   StaticDataSource/LiveDataSource（适配器 seam）
│   ├── server.py                  # ★ T7.1 stdlib http.server 适配器（零新依赖）
│   │                              #   /api/v1/dashboard/* → DashboardApi；/ → 静态 SPA；
│   │                              #   路径穿越回退 SPA 壳（is_relative_to 防护）；
│   │                              #   serve(api, host, port) + main() 零态演示入口
│   └── static/                    # ★ T7.2–T7.4 前端（零依赖原生 SPA）
│       ├── index.html             #   顶栏（用户/时间范围/命名空间/刷新）+ 路由容器
│       ├── style.css              #   响应式深色看板样式（KPI 卡/图表/表格/抽屉/骨架屏）
│       └── app.js                 #   T7.2 总览页：4 KPI 卡 + 双趋势折线 + Domain/Protocol
│                                  #     环形图 + 命名空间/时间(7d/30d/自定义)筛选 + 悬停明细
│                                  #     + CSV 导出 + 骨架屏/空数据引导
│                                  #   T7.3 排行榜页：Top-20 表格（复用次数/成功率/节省 Token
│                                  #     排序）+ 调用频次×成功率四象限散点 + 点击下钻资产详情
│                                  #     （SemVer 血缘树/脱敏契约/env_vars/冒烟报告；Maintainer
│                                  #     可见晋升 Recommended/强制隔离按钮，普通成员自动隐藏）
│                                  #   T7.4 复核工作台：高相似候选双栏代码 Diff（确认合并升级/
│                                  #     保持独立）+ 业务标签在线编辑 + 误脱敏回退审批 + 审计
│                                  #     检索器（任务 ID/tool_id/操作人）+ 验证哈希链完整性按钮；
│                                  #     并发审批冲突→409「该待办已被其他管理员处理」+自动刷新
│                                  #   ★ XSS 安全铁律：全文零 innerHTML/outerHTML/
│                                  #     insertAdjacentHTML/document.write/eval——所有用户文本
│                                  #     仅经 textContent/createTextNode 渲染（测试强制守卫）
├── governance/                    # 加性扩展（不改动既有契约）
│   ├── rbac.py                    #   + role_of(user_id)/namespaces_of(user_id) 看板读平面
│   ├── audit.py                   #   + ROIReporter.invocations 只读快照属性
│   ├── review_workbench.py        #   + InMemoryReviewStore（看板/测试用具体 ReviewStore）
│   └── __init__.py                #   导出面同步
├── registry/
│   └── smoke_store.py             # ★ 跟进：SqliteSmokeReportStore（ISmokeReportStore seam 的
│                                  #   SQLite 实现）——每 tool_id 保留最新冒烟结果，供 T7.3
│                                  #   血缘页冒烟报告字段（SanitizationGate 真实判定后写入）
└── tests/
    ├── test_dashboard.py          # ★ 26 项验收测试（见 §3）
    └── test_smoke_store.py        # ★ 跟进：9 项验收（store 往返/覆写/文件持久化、gate 记录、
                                   #   缓存未命中不记录、坏 store 不改判定、Live 数据源供数）
```

## 2. 验收实测（TASKS_v2.1.md 模块七）

| # | 验收项 | 要求 | 实测 | 证据 |
| --- | --- | --- | --- | --- |
| T7.1 | 预聚合引擎（审计日志+资产主表，小时/天粒度） | 单次增量聚合 < 10s | 10 万条审计记录冷聚合 **< 10s** | `test_100k_record_performance_budget` |
| T7.1 | 累计沉淀数/复用率/去重拦截数/节省 Token | 精准计算 | 全部计算并通过断言（复用率=复用成功/总调用） | `test_overview_kpis_and_dedup_levels` |
| T7.1 | RESTful 全套接口 | overview/leaderboard/lineage/reviews | 9 条路由全实现 | `dashboard/api.py` |
| T7.1 | 首屏接口响应 P95 | < 300ms（10 万级） | 缓存命中 **20 次 max < 300ms** | `test_100k_record_performance_budget` |
| T7.1 | T6.1 RBAC 权限过滤 | 严禁越权统计 | Member 仅见本命名空间，Maintainer 全量 | `test_api_member_scope_isolates_namespaces` |
| T7.1 | 热点聚合短期缓存 | TTL 60s | 命中/过期/失效三态验证 | `test_api_ttl_cache_hits_and_expiry` |
| T7.1 | 无数据零值结构 | 前端不报错 | 零态恒返回标准结构 | `test_overview_zero_state` |
| T7.2 | 4 大 KPI 卡 + 双趋势折线 + 环形图 | 完整展示 | app.js 渲染（SVG 手写图） | `dashboard/static/app.js` |
| T7.2 | 命名空间/时间范围筛选 + CSV 导出 | 动态筛选 | 7d/30d/自定义 + 命名空间下拉 + CSV | `app.js`/`index.html` |
| T7.2 | XSS 转义 | 全部用户文本强制转义 | **零 HTML 注入 sink**（textContent 渲染） | `test_app_js_has_no_html_sinks` |
| T7.3 | Top-20 排行榜（多键排序） | 支持 | reuse_count/success_rate/tokens_saved | `test_leaderboard_sorting_and_limit` |
| T7.3 | 四象限散点矩阵 + 下钻 | 调用频次×成功率 | app.js 散点 + 血缘详情路由 | `app.js` |
| T7.3 | 血缘树/契约/env_vars/冒烟报告 | 可视化渲染 | `MetricsEngine.lineage` | `test_lineage_tree_and_smoke` |
| T7.3 | 冒烟报告持久化（跟进） | 每 tool 最新结果可查 | `SqliteSmokeReportStore` + gate 真实判定后写入 | `test_smoke_store.py`（9 项） |
| T7.3 | Maintainer 专属治理按钮 | 普通成员隐藏 | `can_govern` 标志驱动 | `test_member_lineage_hides_govern_buttons` |
| T7.4 | 双栏代码 Diff + 合并确认 | 联动 T6.6 | `review_rows` 抽取 old/new_code | `test_review_rows_extract_diff_payload` |
| T7.4 | 标签编辑 + 误脱敏回退审批 | 在线操作 | callback 路由（RBAC 鉴权） | `test_review_callback_*` |
| T7.4 | 审计检索器 + 哈希链一键核验 | 实时校验 | `audit/search` + `audit/verify` | `test_audit_verify_intact_and_tampered` |
| T7.4 | 并发审批冲突提示 | 已被他人处理→刷新 | 409 `ERR_REVIEW_CONFLICT` | `test_review_callback_member_denied_and_conflict_409` |
| 全局 | 防篡改审计写入 | UI 动作落审计表 | 复核回调/状态变更写哈希链 | `test_review_callback_maintainer_applies_and_audits` |

## 3. 测试覆盖（tests/test_dashboard.py，26 项）

```
323 passed, exit 0   （Session 1–9 的 288 项 + 本 Session 新增 26 项 + 冒烟持久化跟进 9 项）
```

- **零回归**：前序 9 个 Session 的 288 项测试在本 Session 全部保持通过；
  `benchmarks/evaluate.py` 六项硬性指标无回退。
- **新增 26 项**覆盖：引擎（零态/KPI/趋势分桶/命名空间过滤/窗口校验/排行榜排序/
  血缘树/复核行抽取）、API（RBAC 命名空间隔离/未知与匿名 actor/TTL 缓存命中过期失效/
  缓存按键控/CSV 公式注入与 HTML 转义/CSV 路由/审计检索作用域/哈希链 intact 与篡改定位/
  复核回调鉴权与并发冲突/资产状态迁移与审计/治理按钮可见性）、前端 XSS sink 守卫、
  10 万级性能预算、stdlib 服务器 API+静态+穿越防护冒烟。

## 4. 架构契约符合性

- **预聚合 seam 完整**：`MetricsEngine`（纯聚合）/ `DashboardDataSource`（Provider 适配
  Static/Live）/ `DashboardApi`（Consumer）三角色齐备，引擎不触碰存储与权限。
- **权限先于聚合**：RBAC 过滤在数据进入引擎之前完成，越权命名空间不可能进入统计。
- **XSS 防御纵深**：前端零 HTML 注入 sink（测试守卫）；CSV 导出公式注入守卫 + HTML 实体
  转义；审计 detail 沿 T6.2 脱敏链零明文。
- **Fail-Loud**：未知 actor/状态/动作/窗口规格一律结构化错误码（401/403/400/404/409）。
- **零新依赖**：看板后端仅用 stdlib `http.server`，前端为零构建原生 SPA，符合插件
  「仅 pydantic」依赖约束。

## 5. 已知边界与非目标

- 前端为运行时渲染的原生 SPA（无 Node 构建链），以 `textContent` 渲染替代框架转义，
  XSS 守卫以源码扫描测试强制；如需 React/ECharts 宿主可经 `DashboardApi` 的 REST 契约
  无缝替换（API 与渲染解耦）。
- 冒烟报告已持久化（跟进完成）：`ISmokeReportStore` seam（`core/interfaces.py`）+
  `registry/smoke_store.py`（`SqliteSmokeReportStore`，每 tool_id 保留最新结果）。
  `SanitizationGate` 在真实沙箱判定后写入（缓存未命中的合成结果不记录；store 写入
  失败经 `last_smoke_store_error` 暴露、不改变冒烟判定）；`LiveDataSource` 注入 store
  后血缘页冒烟报告字段即有数据，未注入时保持空映射（零态结构不变）。
- 命名空间下拉来自调用者可见资产集合（`DashboardOverview.namespaces`），随 RBAC 作用域
  自然收敛。