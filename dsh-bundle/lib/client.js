/**
 * dsh-asset-precipitation — client face.
 *
 * Registers one "Tool Assets" / "资产沉淀" entry in the conversation view slot.
 * The view self-fetches the local tool-asset precipitation dashboard (HTTP server
 * on 127.0.0.1:8765, launched automatically by this bundle's host plugin on
 * startup)
 * and renders its KPIs, distributions, and daily trend. The dashboard server
 * reflects loopback Origin headers, so the web GUI can fetch it cross-origin.
 *
 * Presentation follows the DSH client UI rules: colors/typography come from the
 * shared --dsw-alias-* design tokens (so the panel follows the active light or
 * dark theme via body[data-ds-dark-theme]), copy is system-language aware, and
 * the module keeps the window.__ModuleLoader__.load({id, factory}) contract with
 * a react-only require (react is a baseline platform module).
 */
window.__ModuleLoader__.load({
  id: 'dsh-asset-precipitation',
  factory: function (require) {
    'use strict';
    var module = { exports: {} };
    var exports = module.exports;
    Object.defineProperty(exports, Symbol.toStringTag, { value: 'Module' });

    var react = require('react');
    var h = react.createElement;
    var useState = react.useState;
    var useEffect = react.useEffect;
    var useRef = react.useRef || function (initial) { return { current: initial }; };

    var DASHBOARD_URL = 'http://127.0.0.1:8765/api/v1/dashboard/overview?actor=demo';
    var LEADERBOARD_URL = 'http://127.0.0.1:8765/api/v1/dashboard/leaderboard?actor=demo&sort=success_rate&order=desc';
    var ACTIVITY_BASE = 'http://127.0.0.1:8765/api/v1/dashboard/activity-stream';
    var LINEAGE_BASE = 'http://127.0.0.1:8765/api/v1/dashboard/assets/';
    var ACTIVITY_PAGE_LIMIT = 50;
    var ACTIVITY_MAX_ITEMS = 200;
    var ACTIVITY_POLL_MS = 3000;
    var STYLE_ID = 'dsh-asset-precipitation-styles';

    // ---- system-language aware copy -----------------------------------------
    var STRINGS = {
      zh: {
        title: '资产沉淀',
        subtitleRegistry: '工具资产沉淀注册表',
        sessionScope: '当前会话',
        windowPrefix: '统计窗口',
        refresh: '刷新',
        refreshing: '刷新中…',
        loading: '正在加载沉淀数据…',
        retry: '重试',
        errorTitle: '无法连接工具资产看板服务。',
        errorHint: '看板服务未运行，请确认 Python 与 dashboard.server 可用后重试',
        emptyTitle: '暂无沉淀资产',
        emptyHint: '资产会从工具调用中自动沉淀，也可手动注册。',
        noData: '暂无数据',
        noInvocationData: '-',
        dataAsOf: '数据截至',
        kpiCumulative: '累计资产',
        kpiCumulativeHint: '已沉淀入库的工具资产总数',
        kpiReuseRate: '复用率',
        kpiReuseRateHint: '复用成功次数占已观测复用调用的比例',
        kpiTokensSaved: '节省 Token',
        kpiTokensSavedHint: '复用成功事件中因复用而避免的 token 消耗',
        kpiHoursSaved: '节省工时',
        kpiHoursSavedHint: '按复用节省的 token 估算节省的人工时间',
        kpiDedup: '去重拦截',
        kpiDedupHint: '重复生成被去重合并、跳过新建的次数',
        kpiRetrievalHits: '检索命中',
        kpiRetrievalHitsHint: '工具在搜索结果中被推荐注入的次数（不代表实际调用）',
        kpiCaptureFiltered: '捕获过滤',
        kpiCaptureFilteredHint: '未达阈值或非成功执行被捕获过滤拦截的次数',
        kpiReuseSuccess: '复用成功',
        kpiReuseSuccessHint: '复用成功次数 / 已观测复用调用总数',
        kpiNewGen: '新增生成',
        kpiNewGenHint: '统计窗口内新增沉淀的资产',
        kpiReuseEvents: '复用事件',
        kpiReuseEventsHint: '统计窗口内成功复用已有资产的事件数',
        sectionStatus: '状态分布',
        sectionStatusHint: '资产按生命周期状态分布',
        sectionProtocol: '协议分布',
        sectionProtocolHint: '资产按执行协议分布',
        sectionDomain: '领域分布',
        sectionDomainHint: '资产按业务领域分布',
        sectionTrend: '沉淀趋势',
        sectionTrendHint: '统计窗口内按日汇总',
        legendNewGen: '新增生成',
        legendReuse: '复用事件',
        trendEmpty: '该统计窗口内暂无复用或新增活动',
        trendEmptyNoData: '暂无活动记录 —— 还没有真实调用或检索命中数据',
        trendEmptyNoInvocation: '暂无复用活动 —— 检索命中 {n} 次，但还没有真实调用数据',
        sectionLeaderboard: '资产排行榜',
        sectionLeaderboardHint: '按复用率从高到低排序',
        lbColRank: '排名',
        lbColAsset: '资产',
        lbColRate: '复用率',
        lbEmpty: '暂无复用数据 —— 资产被复用后，这里会显示复用率排行',
        lbEmptyNoData: '暂无复用数据 —— 还没有真实调用或检索命中记录',
        lbEmptyNoInvocation: '暂无复用数据 —— 检索命中 {n} 次，但还没有真实调用数据',
        sectionActivity: '资产活动流',
        sectionActivityHint: '工具复用、新资产沉淀与误触发拦截的实时动态',
        activityAutoRefresh: '每 3 秒自动刷新',
        activityFilterLabel: '活动筛选',
        filterAll: '全部',
        filterReuseOnly: '仅看复用',
        filterAnomalyOnly: '仅看异常',
        activityLoading: '正在加载活动记录…',
        activityUnavailable: '活动记录暂不可用',
        activityEmpty: '暂无工具使用记录',
        activityNewItems: '有 {n} 条新使用记录，点击回到顶部查看',
        activityLoadingOlder: '正在加载更早的记录…',
        activityLoadOlder: '加载更早的记录',
        activityLoadOlderFailed: '加载失败，点击重试',
        activityAllLoaded: '已加载全部记录',
        activityUnknownAsset: '未知资产',
        activityUnknownReason: '已触发误拦截',
        activitySavedTokens: '预计节省 {n} tokens',
        activityOpenLineage: '查看资产血缘',
        activityBadgeReuse: '复用成功',
        activityBadgeNew: '新沉淀',
        activityBadgeBlocked: '误触发拦截',
        lineageTitle: '资产血缘',
        lineageLoading: '正在加载血缘信息…',
        lineageUnavailable: '血缘信息暂不可用',
        lineageEmpty: '暂无版本血缘',
        lineageClose: '关闭',
        lineageAssetId: '资产 ID',
        lineageNamespace: '命名空间',
        lineageVersions: '版本列表',
        lineageRelations: '版本血缘',
        lineageRoot: '根版本',
        status: {
          Pending_Artifact: '待处理',
          Draft: '草稿',
          Verified: '已验证',
          Recommended: '已推荐',
          Quarantined: '已隔离',
          Deprecated: '已弃用'
        }
      },
      en: {
        title: 'Tool Assets',
        subtitleRegistry: 'tool-asset precipitation registry',
        sessionScope: 'Current session',
        windowPrefix: 'Window',
        refresh: 'Refresh',
        refreshing: 'Refreshing…',
        loading: 'Loading precipitation data…',
        retry: 'Retry',
        errorTitle: 'Could not reach the tool-asset dashboard server.',
        errorHint: 'The dashboard server is not running. Confirm Python and dashboard.server are available, then retry.',
        emptyTitle: 'No precipitated assets yet',
        emptyHint: 'Assets precipitate automatically from tool use, or register them manually.',
        noData: 'No data yet',
        noInvocationData: '-',
        dataAsOf: 'Data as of',
        kpiCumulative: 'Cumulative assets',
        kpiCumulativeHint: 'Total tool assets in the registry',
        kpiReuseRate: 'Reuse rate',
        kpiReuseRateHint: 'Share of observed reuse calls that succeeded',
        kpiTokensSaved: 'Tokens saved',
        kpiTokensSavedHint: 'Tokens avoided across successful reuse events',
        kpiHoursSaved: 'Work hours saved',
        kpiHoursSavedHint: 'Estimated human work time saved from reuse token savings',
        kpiDedup: 'Dedup intercepts',
        kpiDedupHint: 'Duplicate generations merged by dedup instead of creating a new asset',
        kpiRetrievalHits: 'Retrieval hits',
        kpiRetrievalHitsHint: 'Times tools appeared in search results (not actual calls)',
        kpiCaptureFiltered: 'Capture filtered',
        kpiCaptureFilteredHint: 'Captures filtered as below threshold or not successful',
        kpiReuseSuccess: 'Reuse success',
        kpiReuseSuccessHint: 'Successful reuses / total observed reuse calls',
        kpiNewGen: 'New generations',
        kpiNewGenHint: 'New assets precipitated in the window',
        kpiReuseEvents: 'Reuse events',
        kpiReuseEventsHint: 'Successful reuse events for existing assets in the window',
        sectionStatus: 'Status distribution',
        sectionStatusHint: 'Assets by lifecycle status',
        sectionProtocol: 'Protocol distribution',
        sectionProtocolHint: 'Assets by execution protocol',
        sectionDomain: 'Domain distribution',
        sectionDomainHint: 'Assets by business domain',
        sectionTrend: 'Precipitation trend',
        sectionTrendHint: 'Daily totals across the window',
        legendNewGen: 'New generations',
        legendReuse: 'Reuse events',
        trendEmpty: 'No reuse or new-asset activity in this window',
        trendEmptyNoData: 'No activity yet — no actual invocations or retrieval hits recorded',
        trendEmptyNoInvocation: 'No reuse activity yet — {n} retrieval hits, but no actual invocation data yet',
        sectionLeaderboard: 'Asset leaderboard',
        sectionLeaderboardHint: 'Ranked by reuse rate, highest first',
        lbColRank: 'Rank',
        lbColAsset: 'Asset',
        lbColRate: 'Reuse rate',
        lbEmpty: 'No reuse data yet — the leaderboard fills in once assets are reused',
        lbEmptyNoData: 'No reuse data yet — no actual invocations or retrieval hits recorded',
        lbEmptyNoInvocation: 'No reuse data yet — {n} retrieval hits, but no actual invocation data yet',
        sectionActivity: 'Asset activity stream',
        sectionActivityHint: 'Real-time reuses, new asset precipitation, and false-trigger interceptions',
        activityAutoRefresh: 'Auto-refresh every 3s',
        activityFilterLabel: 'Activity filter',
        filterAll: 'All',
        filterReuseOnly: 'Reused only',
        filterAnomalyOnly: 'Anomalies',
        activityLoading: 'Loading activity…',
        activityUnavailable: 'Activity stream unavailable right now',
        activityEmpty: 'No tool usage activity yet',
        activityNewItems: '{n} new usage records — click to view at top',
        activityLoadingOlder: 'Loading older records…',
        activityLoadOlder: 'Load older records',
        activityLoadOlderFailed: 'Failed to load — click to retry',
        activityAllLoaded: 'All records loaded',
        activityUnknownAsset: 'Unknown asset',
        activityUnknownReason: 'Intercepted',
        activitySavedTokens: 'Est. {n} tokens saved',
        activityOpenLineage: 'View asset lineage',
        activityBadgeReuse: 'Reuse success',
        activityBadgeNew: 'New precipitation',
        activityBadgeBlocked: 'False-trigger interception',
        lineageTitle: 'Asset lineage',
        lineageLoading: 'Loading lineage…',
        lineageUnavailable: 'Lineage unavailable right now',
        lineageEmpty: 'No version lineage yet',
        lineageClose: 'Close',
        lineageAssetId: 'Asset ID',
        lineageNamespace: 'Namespace',
        lineageVersions: 'Versions',
        lineageRelations: 'Version lineage',
        lineageRoot: 'Root',
        status: {
          Pending_Artifact: 'Pending',
          Draft: 'Draft',
          Verified: 'Verified',
          Recommended: 'Recommended',
          Quarantined: 'Quarantined',
          Deprecated: 'Deprecated'
        }
      }
    };

    function detectLang() {
      try {
        var lang = '';
        if (typeof navigator !== 'undefined') {
          if (navigator.languages && navigator.languages.length) {
            lang = navigator.languages[0];
          } else if (navigator.language) {
            lang = navigator.language;
          }
        }
        if (!lang && typeof document !== 'undefined' && document.documentElement && document.documentElement.lang) {
          lang = document.documentElement.lang;
        }
        return /^zh/i.test(lang || '') ? 'zh' : 'en';
      } catch (e) {
        return 'en';
      }
    }
    var LANG = detectLang();
    function t(key) {
      var dict = STRINGS[LANG] || STRINGS.en;
      if (dict && dict[key] !== undefined) return dict[key];
      return STRINGS.en[key] !== undefined ? STRINGS.en[key] : key;
    }
    function statusName(value) {
      var dict = STRINGS[LANG] || STRINGS.en;
      var map = (dict && dict.status) || STRINGS.en.status;
      return map[value] !== undefined ? map[value] : String(value);
    }
    function fillTemplate(template, vars) {
      return String(template).replace(/\{(\w+)\}/g, function (match, key) {
        return vars && vars[key] !== undefined && vars[key] !== null ? String(vars[key]) : match;
      });
    }
    function langCode() { return LANG === 'zh' ? 'zh' : 'en'; }

    // ---- formatting helpers --------------------------------------------------
    function pick(obj, names, fallback) {
      if (obj == null || typeof obj !== 'object') return fallback;
      for (var i = 0; i < names.length; i += 1) {
        var value = obj[names[i]];
        if (value !== undefined && value !== null) return value;
      }
      return fallback;
    }
    function fmtNum(value, decimals) {
      if (typeof value !== 'number' || !isFinite(value)) return '—';
      var d = decimals || 0;
      var factor = Math.pow(10, d);
      var rounded = Math.round(value * factor) / factor;
      return rounded.toLocaleString('en-US', { minimumFractionDigits: 0, maximumFractionDigits: d });
    }
    function fmtInt(value) { return fmtNum(value, 0); }
    function fmtRatio(value) {
      if (typeof value !== 'number' || !isFinite(value)) return '—';
      return (value * 100).toFixed(1) + '%';
    }
    function fmtShare(value) {
      if (typeof value !== 'number' || !isFinite(value)) return '';
      return (value * 100).toFixed(0) + '%';
    }
    function fmtDateTime(value) {
      if (!value) return '';
      var date = new Date(value);
      if (isNaN(date.getTime())) return String(value);
      function pad(n) { return n < 10 ? '0' + n : String(n); }
      return date.getFullYear() + '-' + pad(date.getMonth() + 1) + '-' + pad(date.getDate()) +
        ' ' + pad(date.getHours()) + ':' + pad(date.getMinutes());
    }

    // ---- theme-aware color roles (resolve from the active DSH theme) ---------
    var STATUS_COLOR = {
      Pending_Artifact: 'var(--dsw-alias-state-idle-primary, #8a919b)',
      Draft: 'var(--dsw-alias-state-warn-primary, #d29922)',
      Verified: 'var(--dsw-alias-state-success-primary, #1a7f37)',
      Recommended: 'var(--dsw-alias-state-business-primary, #4176e6)',
      Quarantined: 'var(--dsw-alias-state-error-primary, #cf222e)',
      Deprecated: 'var(--dsw-alias-label-caption, #6b7280)'
    };
    var PALETTE = [
      'var(--dsw-alias-state-business-primary, #4176e6)',
      'var(--dsw-alias-chart-tools, #8b5cf6)',
      'var(--dsw-alias-state-success-primary, #1a7f37)',
      'var(--dsw-alias-state-warn-primary, #d29922)',
      'var(--dsw-alias-chart-messages, #0ea5e9)',
      'var(--dsw-alias-state-done-primary, #a855f7)'
    ];
    function paletteColor(index) { return PALETTE[index % PALETTE.length]; }

    // ---- styles: real --dsw-alias-* tokens so the panel follows the theme ----
    var CSS = `
.tap-root {
  --tap-surface: var(--dsw-alias-card-fill, #ffffff);
  --tap-surface-hover: var(--dsw-alias-card-fill-hover, rgba(0,0,0,0.03));
  --tap-layer2: var(--dsw-alias-bg-layer-2, rgba(0,0,0,0.05));
  --tap-border: var(--dsw-alias-border-l2, rgba(0,0,0,0.10));
  --tap-hairline: var(--dsw-alias-border-l1, rgba(0,0,0,0.06));
  --tap-ink-1: var(--dsw-alias-label-primary, #1f2328);
  --tap-ink-2: var(--dsw-alias-label-secondary, #6b7280);
  --tap-ink-3: var(--dsw-alias-label-tertiary, #6b7280);
  --tap-accent: var(--dsw-alias-state-business-primary, #4176e6);
  --tap-row-bg: rgba(128, 134, 145, 0.08);
  --tap-row-hover: rgba(128, 134, 145, 0.14);
  --tap-chip-bg: rgba(128, 134, 145, 0.12);
  --tap-chip-hover: rgba(128, 134, 145, 0.18);
  --tap-chip-bg-plain: rgba(128, 134, 145, 0.08);
  --tap-chip-border: rgba(128, 134, 145, 0.22);
  --tap-tone-success: var(--dsw-alias-state-success-primary, #1a7f37);
  --tap-tone-business: var(--dsw-alias-state-business-primary, #4176e6);
  --tap-tone-danger: var(--dsw-alias-state-error-primary, #cf222e);
  --tap-tone-success-bg: color-mix(in srgb, var(--tap-tone-success) 14%, transparent);
  --tap-tone-business-bg: color-mix(in srgb, var(--tap-tone-business) 14%, transparent);
  --tap-tone-danger-bg: color-mix(in srgb, var(--tap-tone-danger) 12%, transparent);
  --tap-tone-success-border: color-mix(in srgb, var(--tap-tone-success) 28%, transparent);
  --tap-tone-business-border: color-mix(in srgb, var(--tap-tone-business) 28%, transparent);
  --tap-tone-danger-border: color-mix(in srgb, var(--tap-tone-danger) 28%, transparent);
  --tap-filter-active: var(--dsw-static-blue-500, #3b82f6);
  --tap-mono: ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, "Liberation Mono", monospace;
  --tap-radius-card: 12px;
  --tap-radius-control: 8px;
  box-sizing: border-box;
  width: 100%;
  max-width: 1280px;
  min-width: 0;
  margin: 0 auto;
  padding: 24px clamp(16px, 3vw, 32px) 40px;
  color: var(--tap-ink-1);
  font-family: inherit;
  font-size: 13px;
  line-height: 1.5;
}
.tap-root *,
.tap-root *::before,
.tap-root *::after { box-sizing: border-box; }
.tap-header {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
  margin-bottom: 20px;
}
.tap-header > div:first-child { min-width: 0; }
.tap-title {
  font-size: 18px;
  font-weight: 500;
  line-height: 1.35;
  letter-spacing: -0.01em;
  color: var(--tap-ink-1);
}
.tap-subtitle {
  margin-top: 4px;
  font-size: 12px;
  line-height: 1.5;
  color: var(--tap-ink-2);
  overflow-wrap: anywhere;
}
.tap-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: none;
  min-height: 32px;
  padding: 0 14px;
  font: inherit;
  font-size: 12px;
  line-height: 1.4;
  border: 0.5px solid var(--tap-border);
  border-radius: var(--tap-radius-control);
  background: var(--tap-surface);
  color: var(--tap-ink-2);
  cursor: pointer;
  white-space: nowrap;
  transition: background .12s ease, color .12s ease, border-color .12s ease;
}
@media (hover: hover) {
  .tap-btn:hover {
    background: var(--tap-surface-hover);
    color: var(--tap-ink-1);
  }
}
.tap-btn:focus-visible {
  outline: 2px solid var(--tap-accent);
  outline-offset: 1px;
}
.tap-btn:disabled { opacity: .5; cursor: default; }
.tap-kpi-grid {
  display: grid;
  grid-template-columns: repeat(5, minmax(0, 1fr));
  grid-auto-rows: 1fr;
  gap: 12px;
  align-items: stretch;
}
.tap-kpi {
  display: flex;
  flex-direction: column;
  min-width: 0;
  min-height: 122px;
  padding: 14px 16px 13px;
  border: 0.5px solid var(--tap-border);
  border-radius: var(--tap-radius-card);
  background: var(--tap-surface);
  box-shadow: 0 1px 2px rgba(0,0,0,0.025);
  transition: background .12s ease, border-color .12s ease;
}
@media (hover: hover) {
  .tap-kpi:hover { background: var(--tap-surface-hover); }
}
.tap-kpi-label {
  font-size: 12px;
  line-height: 1.45;
  color: var(--tap-ink-2);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.tap-kpi-value {
  margin-top: 6px;
  min-height: 30px;
  font-size: 24px;
  font-weight: 500;
  line-height: 1.25;
  color: var(--tap-ink-1);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.tap-kpi-hint {
  margin-top: auto;
  padding-top: 10px;
  min-height: 44px;
  font-size: 11.5px;
  line-height: 1.5;
  color: var(--tap-ink-2);
  display: -webkit-box;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
  overflow: hidden;
}
.tap-section { margin-top: 12px; min-width: 0; }
.tap-card {
  min-width: 0;
  padding: 18px 20px;
  border: 0.5px solid var(--tap-border);
  border-radius: var(--tap-radius-card);
  background: var(--tap-surface);
  box-shadow: 0 1px 2px rgba(0,0,0,0.025);
}
.tap-section-title {
  font-size: 13px;
  font-weight: 500;
  line-height: 1.4;
  color: var(--tap-ink-1);
}
.tap-section-hint {
  margin-top: 4px;
  margin-bottom: 14px;
  font-size: 12px;
  line-height: 1.5;
  color: var(--tap-ink-2);
  overflow-wrap: break-word;
}
.tap-dist-item {
  min-width: 0;
  padding: 10px 0;
  border-bottom: 0.5px solid var(--tap-hairline);
}
.tap-dist-item:last-child { border-bottom: none; }
.tap-dist-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 12px;
  min-width: 0;
}
.tap-dist-label {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  font-size: 12px;
  line-height: 1.45;
  color: var(--tap-ink-2);
}
.tap-dist-name {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.tap-dist-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  flex: none;
}
.tap-dist-value {
  flex: none;
  font-size: 12px;
  line-height: 1.45;
  color: var(--tap-ink-1);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}
.tap-dist-share {
  margin-left: 6px;
  font-size: 11.5px;
  color: var(--tap-ink-2);
}
.tap-dist-track {
  height: 6px;
  margin-top: 8px;
  border-radius: 999px;
  background: var(--tap-layer2);
  overflow: hidden;
}
.tap-dist-fill {
  height: 100%;
  border-radius: inherit;
  transition: width .2s ease;
}
.tap-muted {
  padding: 12px 0;
  font-size: 12px;
  line-height: 1.5;
  color: var(--tap-ink-2);
}
.tap-card > .tap-muted { padding: 24px 0; text-align: center; }
.tap-trend-chart {
  display: flex;
  align-items: flex-end;
  gap: 6px;
  padding: 10px 0 0;
  margin-top: 2px;
}
.tap-trend-day {
  flex: 1;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 8px;
  min-width: 0;
}
.tap-trend-bars {
  display: flex;
  align-items: flex-end;
  justify-content: center;
  gap: 4px;
  height: 112px;
  width: 100%;
}
.tap-trend-bar {
  width: 10px;
  max-width: 14px;
  min-height: 2px;
  border-radius: 3px 3px 0 0;
}
.tap-trend-bar.tap-newgen { background: var(--dsw-alias-state-business-primary, #4176e6); }
.tap-trend-bar.tap-reuse { background: var(--dsw-alias-chart-tools, #8b5cf6); }
.tap-trend-date {
  max-width: 100%;
  font-size: 11px;
  line-height: 1.4;
  color: var(--tap-ink-2);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.tap-trend-empty {
  padding: 40px 12px;
  text-align: center;
  font-size: 12px;
  line-height: 1.5;
  color: var(--tap-ink-2);
}
.tap-legend {
  display: flex;
  flex-wrap: wrap;
  gap: 8px 20px;
  margin-top: 16px;
  padding-top: 12px;
  border-top: 0.5px solid var(--tap-hairline);
  font-size: 12px;
  line-height: 1.4;
  color: var(--tap-ink-2);
}
.tap-legend-item { display: flex; align-items: center; gap: 7px; }
.tap-legend-swatch { width: 8px; height: 8px; border-radius: 2px; flex: none; }
.tap-legend-swatch.tap-newgen { background: var(--dsw-alias-state-business-primary, #4176e6); }
.tap-legend-swatch.tap-reuse { background: var(--dsw-alias-chart-tools, #8b5cf6); }
.tap-loading {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 12px;
  padding: 56px 0;
  border: 0.5px solid var(--tap-border);
  border-radius: var(--tap-radius-card);
  background: var(--tap-surface);
  box-shadow: 0 1px 2px rgba(0,0,0,0.025);
}
.tap-spinner {
  width: 20px;
  height: 20px;
  border: 2px solid var(--tap-border);
  border-top-color: var(--tap-accent);
  border-radius: 50%;
  animation: tap-spin .8s linear infinite;
}
@keyframes tap-spin { to { transform: rotate(360deg); } }
.tap-loading-text {
  font-size: 12px;
  color: var(--tap-ink-2);
}
.tap-error {
  padding: 18px 20px;
  border: 0.5px solid var(--tap-border);
  border-left: 2px solid var(--dsw-alias-state-error-primary, #cf222e);
  border-radius: var(--tap-radius-card);
  background: var(--tap-surface);
  box-shadow: 0 1px 2px rgba(0,0,0,0.025);
}
.tap-error-title {
  font-size: 13px;
  font-weight: 500;
  line-height: 1.4;
  color: var(--dsw-alias-state-error-primary, #cf222e);
}
.tap-error-detail {
  margin-top: 6px;
  font-size: 12px;
  line-height: 1.5;
  color: var(--tap-ink-2);
  word-break: break-word;
}
.tap-error-hint {
  margin-top: 6px;
  font-size: 11.5px;
  line-height: 1.5;
  color: var(--tap-ink-2);
}
.tap-error-actions { margin-top: 14px; }
.tap-empty {
  padding: 48px 20px;
  text-align: center;
  border: 0.5px solid var(--tap-border);
  border-radius: var(--tap-radius-card);
  background: var(--tap-surface);
  box-shadow: 0 1px 2px rgba(0,0,0,0.025);
}
.tap-empty-title {
  font-size: 14px;
  font-weight: 500;
  line-height: 1.4;
  color: var(--tap-ink-2);
}
.tap-empty-hint {
  margin-top: 6px;
  font-size: 12px;
  line-height: 1.5;
  color: var(--tap-ink-2);
}
.tap-dist-row {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 12px;
  margin-top: 12px;
  align-items: stretch;
}
.tap-dist-card {
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 260px;
}
.tap-dist-card .tap-section-hint { margin-bottom: 14px; }
.tap-pie-wrap {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 16px;
  flex: 1;
  padding-top: 2px;
}
.tap-pie {
  width: 108px;
  height: 108px;
  border-radius: 50%;
  flex: none;
  box-shadow: inset 0 0 0 0.5px var(--tap-border);
}
.tap-pie-legend {
  width: 100%;
  display: flex;
  flex-direction: column;
  gap: 7px;
}
.tap-pie-legend-item {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  font-size: 12px;
  line-height: 1.45;
}
.tap-pie-legend-dot { width: 8px; height: 8px; border-radius: 2px; flex: none; }
.tap-pie-legend-label {
  flex: 1;
  min-width: 0;
  color: var(--tap-ink-2);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.tap-pie-legend-value {
  flex: none;
  font-size: 11.5px;
  color: var(--tap-ink-2);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}
.tap-lb { display: flex; flex-direction: column; min-width: 0; }
.tap-lb-head,
.tap-lb-row {
  display: grid;
  grid-template-columns: 32px minmax(0, 1fr) auto;
  gap: 12px;
  align-items: center;
  min-width: 0;
}
.tap-lb-head {
  padding: 0 0 8px;
  font-size: 11.5px;
  line-height: 1.4;
  color: var(--tap-ink-2);
  border-bottom: 0.5px solid var(--tap-hairline);
}
.tap-lb-head .tap-lb-rate {
  font-size: 11.5px;
  color: var(--tap-ink-2);
}
.tap-lb-row {
  padding: 10px 0;
  border-bottom: 0.5px solid var(--tap-hairline);
}
.tap-lb-row:last-child { border-bottom: none; }
.tap-lb-rank {
  width: 24px;
  height: 24px;
  border-radius: 50%;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 11px;
  font-weight: 500;
  font-variant-numeric: tabular-nums;
  background: var(--tap-layer2);
  color: var(--tap-ink-2);
}
.tap-lb-rank.tap-lb-top {
  background: var(--dsw-alias-state-business-primary, #4176e6);
  color: #ffffff;
}
.tap-lb-cell { min-width: 0; }
.tap-lb-name {
  min-width: 0;
  font-size: 13px;
  line-height: 1.45;
  color: var(--tap-ink-1);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.tap-lb-sub {
  margin-top: 2px;
  font-size: 11.5px;
  line-height: 1.45;
  color: var(--tap-ink-2);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.tap-lb-rate {
  flex: none;
  font-size: 13px;
  font-weight: 500;
  line-height: 1.45;
  font-variant-numeric: tabular-nums;
  color: var(--tap-ink-1);
  white-space: nowrap;
  text-align: right;
}
.tap-activity { padding: 16px 18px 10px; }
.tap-act-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 10px 20px;
  flex-wrap: wrap;
  margin-bottom: 0;
  padding-bottom: 10px;
}
.tap-act-head .tap-section-hint { margin-top: 2px; margin-bottom: 0; font-size: 11.5px; }
.tap-act-head-left { flex: 1 1 220px; min-width: 0; }
.tap-act-head-left .tap-section-title {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: 14px;
  font-weight: 600;
  line-height: 1.35;
}
.tap-act-head-left .tap-section-title::before {
  content: '';
  flex: none;
  width: 13px;
  height: 11px;
  opacity: .55;
  background:
    linear-gradient(currentColor, currentColor) 0 0 / 100% 1.5px no-repeat,
    linear-gradient(currentColor, currentColor) 0 4.75px / 100% 1.5px no-repeat,
    linear-gradient(currentColor, currentColor) 0 9.5px / 100% 1.5px no-repeat;
}
.tap-act-head-right {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  justify-content: flex-end;
  min-width: 0;
}
.tap-act-filter {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 0;
  background: transparent;
}
.tap-act-filter-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border: 0;
  background: var(--tap-row-bg);
  color: var(--tap-ink-2);
  font: inherit;
  font-size: 11.5px;
  font-weight: 500;
  line-height: 1.4;
  min-height: 26px;
  padding: 0 10px;
  border-radius: 6px;
  cursor: pointer;
  white-space: nowrap;
  transition: background .12s ease, color .12s ease;
}
.tap-act-filter-btn[data-filter="REUSE_ONLY"] { color: var(--tap-tone-success); }
.tap-act-filter-btn[data-filter="ANOMALY_ONLY"] { color: var(--tap-tone-danger); }
@media (hover: hover) {
  .tap-act-filter-btn:hover { background: var(--tap-row-hover); }
}
.tap-act-filter-btn[aria-pressed="true"] {
  background: var(--tap-filter-active);
  color: #ffffff;
  font-weight: 500;
  box-shadow: none;
}
@media (hover: hover) {
  .tap-act-filter-btn[aria-pressed="true"]:hover { background: var(--tap-filter-active); color: #ffffff; }
}
.tap-act-filter-btn:focus-visible {
  outline: 2px solid var(--tap-accent);
  outline-offset: 1px;
}
.tap-act-autorefresh {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 11.5px;
  line-height: 1.4;
  color: var(--tap-ink-3);
  white-space: nowrap;
}
.tap-act-live-dot {
  width: 5px;
  height: 5px;
  border-radius: 50%;
  flex: none;
  background: var(--tap-tone-success);
}
.tap-act-autorefresh.tap-act-refreshing .tap-act-live-dot {
  background: var(--dsw-alias-state-business-primary, #4176e6);
  animation: tap-pulse 1s ease-in-out infinite;
}
@keyframes tap-pulse {
  0%, 100% { opacity: .35; }
  50% { opacity: 1; }
}
.tap-act-body { position: relative; min-width: 0; overflow-x: clip; }
.tap-act-floating-banner {
  position: absolute;
  top: 10px;
  left: 50%;
  transform: translateX(-50%);
  z-index: 5;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  max-width: calc(100% - 24px);
  padding: 7px 14px;
  border: 0.5px solid var(--dsw-alias-state-business-secondary, rgba(65,118,230,0.4));
  border-radius: 999px;
  background: var(--tap-surface);
  color: var(--dsw-alias-state-business-primary, #4176e6);
  font: inherit;
  font-size: 12px;
  line-height: 1.4;
  cursor: pointer;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  box-shadow: 0 4px 16px rgba(0,0,0,0.12);
}
.tap-act-floating-banner:focus-visible {
  outline: 2px solid var(--tap-accent);
  outline-offset: 2px;
}
.tap-act-scroll {
  max-height: min(456px, 60vh);
  overflow-y: auto;
  overflow-x: hidden;
  overscroll-behavior: contain;
  margin: 0 -6px;
  padding: 6px 6px 2px;
  scrollbar-width: thin;
}
.tap-act-scroll:focus-visible {
  outline: 2px solid var(--tap-accent);
  outline-offset: -2px;
}
.tap-act-item {
  display: grid;
  grid-template-columns: 22px 84px minmax(120px, 1fr) minmax(120px, 180px) minmax(110px, 180px) 58px;
  align-items: center;
  column-gap: 10px;
  row-gap: 4px;
  min-width: 0;
  min-height: 36px;
  padding: 5px 10px;
  border-radius: 6px;
  background: var(--tap-row-bg);
  font-size: 12px;
  line-height: 1.4;
  transition: background .12s ease;
}
.tap-activity[lang="en"] .tap-act-item {
  grid-template-columns: 22px 146px minmax(120px, 1fr) minmax(120px, 172px) minmax(110px, 172px) 58px;
}
.tap-act-item + .tap-act-item { margin-top: 2px; }
@media (hover: hover) {
  .tap-act-item:hover { background: var(--tap-row-hover); }
}
.tap-act-item.tap-act-fresh { animation: tap-act-highlight 1.8s ease-out 1; }
@keyframes tap-act-highlight {
  0% { background: color-mix(in srgb, var(--tap-accent) 20%, transparent); }
  100% { background: var(--tap-row-bg); }
}
.tap-act-mark {
  grid-column: 1;
  justify-self: center;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: none;
  width: 20px;
  height: 20px;
  border: 0.5px solid transparent;
  border-radius: 6px;
  font-size: 12px;
  font-weight: 600;
  line-height: 1;
}
.tap-act-mark-reuse {
  color: var(--tap-tone-success);
  background: var(--tap-tone-success-bg);
  border-color: var(--tap-tone-success-border);
}
.tap-act-mark-new {
  color: var(--tap-tone-business);
  background: var(--tap-tone-business-bg);
  border-color: var(--tap-tone-business-border);
}
.tap-act-mark-blocked {
  color: var(--tap-tone-danger);
  background: var(--tap-tone-danger-bg);
  border-color: var(--tap-tone-danger-border);
}
.tap-act-badge {
  grid-column: 2;
  justify-self: start;
  display: block;
  min-width: 76px;
  max-width: 100%;
  height: 20px;
  padding: 0 7px;
  border-radius: 5px;
  font-size: 11px;
  font-weight: 500;
  line-height: 20px;
  text-align: center;
  letter-spacing: .01em;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.tap-act-badge-reuse { color: var(--tap-tone-success); background: var(--tap-tone-success-bg); }
.tap-act-badge-new { color: var(--tap-tone-business); background: var(--tap-tone-business-bg); }
.tap-act-badge-blocked { color: var(--tap-tone-danger); background: var(--tap-tone-danger-bg); }
.tap-act-main {
  grid-column: 3;
  min-width: 0;
  display: flex;
  align-items: center;
}
.tap-act-primary {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  max-width: 100%;
  line-height: 1.4;
}
.tap-act-tool-link {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  min-width: 0;
  max-width: 100%;
  height: 22px;
  padding: 0 7px;
  border: 0.5px solid var(--tap-chip-border);
  border-radius: 5px;
  background: var(--tap-chip-bg);
  color: var(--tap-ink-1);
  font: inherit;
  font-family: var(--tap-mono);
  font-size: 12px;
  font-weight: 500;
  line-height: 1;
  cursor: pointer;
  text-align: left;
  transition: background .12s ease, border-color .12s ease;
}
@media (hover: hover) {
  button.tap-act-tool-link:hover {
    border-color: var(--tap-accent);
    background: var(--tap-chip-hover);
  }
}
button.tap-act-tool-link:hover .tap-act-tool-name { text-decoration: underline; }
.tap-act-tool-link.tap-act-tool-plain {
  background: var(--tap-chip-bg-plain);
  color: var(--tap-ink-2);
  cursor: default;
}
.tap-act-tool-link:focus-visible {
  outline: 2px solid var(--tap-accent);
  outline-offset: 2px;
  border-radius: 5px;
}
.tap-act-tool-name {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.tap-act-tool-version {
  flex: none;
  padding-left: 5px;
  border-left: 0.5px solid var(--tap-chip-border);
  font-size: 10.5px;
  font-weight: 500;
  line-height: 1.25;
  color: var(--tap-ink-3);
  white-space: nowrap;
}
.tap-act-meta {
  grid-column: 4;
  min-width: 0;
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 5px;
  overflow: hidden;
  white-space: nowrap;
  font-size: 11.5px;
  line-height: 1.4;
  color: var(--tap-ink-3);
}
.tap-act-meta-sep { flex: none; opacity: .55; }
.tap-act-time {
  grid-column: 6;
  justify-self: end;
  font-size: 11.5px;
  line-height: 1.4;
  color: var(--tap-ink-3);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
  text-align: right;
}
.tap-act-type {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  color: var(--tap-ink-2);
  font-weight: 500;
}
.tap-act-source {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  color: var(--tap-ink-3);
  font-variant-numeric: tabular-nums;
}
.tap-act-note {
  grid-column: 5;
  min-width: 0;
  display: flex;
  align-items: center;
  justify-content: flex-end;
  overflow: hidden;
  font-size: 11.5px;
  line-height: 1.4;
}
.tap-act-reason {
  display: inline-block;
  max-width: 100%;
  padding: 1px 7px;
  border-radius: 5px;
  background: var(--tap-tone-danger-bg);
  color: var(--tap-tone-danger);
  font-size: 11px;
  font-weight: 500;
  line-height: 1.5;
  vertical-align: middle;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.tap-act-savings {
  display: inline-block;
  max-width: 100%;
  color: var(--tap-tone-success);
  font-size: 11.5px;
  font-weight: 600;
  line-height: 1.4;
  font-variant-numeric: tabular-nums;
  vertical-align: middle;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.tap-act-empty-state {
  padding: 40px 16px;
  text-align: center;
  font-size: 12px;
  line-height: 1.5;
  color: var(--tap-ink-2);
}
.tap-act-footer {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  min-height: 42px;
  margin-top: 2px;
  padding: 10px 0 0;
  border-top: 0.5px solid var(--tap-hairline);
  font-size: 11.5px;
  line-height: 1.4;
  color: var(--tap-ink-2);
}
.tap-act-load-more {
  border: 0;
  padding: 4px 10px;
  background: transparent;
  color: var(--dsw-alias-state-business-primary, #4176e6);
  font: inherit;
  font-size: 12px;
  line-height: 1.4;
  cursor: pointer;
  border-radius: 6px;
  transition: background .12s ease;
}
.tap-act-load-more:hover { background: var(--tap-layer2); text-decoration: none; }
.tap-act-load-more:focus-visible {
  outline: 2px solid var(--tap-accent);
  outline-offset: 1px;
}
.tap-act-mini-spinner {
  width: 10px;
  height: 10px;
  border: 1.5px solid var(--tap-border);
  border-top-color: var(--tap-accent);
  border-radius: 50%;
  animation: tap-spin .8s linear infinite;
}
.tap-lineage-overlay {
  position: fixed;
  inset: 0;
  z-index: 1000;
  display: flex;
  justify-content: flex-end;
  background: rgba(0,0,0,0.28);
}
.tap-lineage-drawer {
  width: min(460px, 92vw);
  height: 100%;
  overflow-y: auto;
  padding: 20px 22px;
  background: var(--dsw-alias-bg-layer-1, #ffffff);
  color: var(--tap-ink-1);
  border-left: 0.5px solid var(--tap-border);
  box-shadow: -8px 0 24px rgba(0,0,0,0.14);
  font-size: 12px;
  line-height: 1.5;
  animation: tap-slide-in .18s ease-out;
}
@keyframes tap-slide-in {
  from { transform: translateX(24px); opacity: .6; }
  to { transform: none; opacity: 1; }
}
.tap-lineage-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 14px;
}
.tap-lineage-title {
  margin: 0;
  font-size: 16px;
  font-weight: 500;
  line-height: 1.4;
}
.tap-lineage-asset { margin-bottom: 16px; min-width: 0; }
.tap-lineage-asset-name {
  font-size: 14px;
  font-weight: 500;
  line-height: 1.45;
  color: var(--tap-ink-1);
  word-break: break-word;
}
.tap-lineage-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 12px;
  margin-top: 4px;
  font-size: 11.5px;
  line-height: 1.5;
  color: var(--tap-ink-2);
  word-break: break-all;
}
.tap-lineage-section-title {
  margin: 16px 0 8px;
  font-size: 12px;
  font-weight: 500;
  line-height: 1.4;
  color: var(--tap-ink-2);
}
.tap-lineage-graph { display: flex; flex-direction: column; gap: 6px; margin-bottom: 10px; }
.tap-lineage-edge {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  align-self: flex-start;
  max-width: 100%;
  padding: 5px 9px;
  border-radius: 6px;
  background: var(--tap-layer2);
  color: var(--tap-ink-2);
  font-size: 11.5px;
  line-height: 1.45;
  word-break: break-all;
}
.tap-lineage-node {
  margin-bottom: 8px;
  padding: 10px 12px;
  border: 0.5px solid var(--tap-border);
  border-radius: var(--tap-radius-control);
  background: var(--tap-surface);
}
.tap-lineage-node-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  min-width: 0;
}
.tap-lineage-node-version {
  font-size: 12px;
  font-weight: 500;
  line-height: 1.45;
  color: var(--tap-ink-1);
}
.tap-lineage-node-status {
  padding: 1px 6px;
  border-radius: 4px;
  background: var(--tap-layer2);
  color: var(--tap-ink-2);
  font-size: 11px;
  line-height: 1.5;
  white-space: nowrap;
}
.tap-lineage-node-summary {
  margin-top: 5px;
  color: var(--tap-ink-2);
  line-height: 1.5;
  word-break: break-word;
}
.tap-lineage-node-meta {
  margin-top: 4px;
  font-size: 11.5px;
  line-height: 1.45;
  color: var(--tap-ink-2);
}
.tap-lineage-muted {
  padding: 14px 0;
  font-size: 12px;
  line-height: 1.5;
  color: var(--tap-ink-2);
}
@media (max-width: 820px) {
  .tap-kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media (max-width: 760px) {
  .tap-root { padding: 20px 16px 32px; }
  .tap-dist-row { grid-template-columns: 1fr; }
  .tap-dist-card { min-height: 0; }
  .tap-act-item,
  .tap-activity[lang="en"] .tap-act-item {
    grid-template-columns: 22px 76px minmax(0, 1fr) 58px;
    align-items: center;
    column-gap: 8px;
    padding: 7px 9px;
  }
  .tap-act-mark { grid-column: 1; grid-row: 1; }
  .tap-act-badge { grid-column: 2; grid-row: 1; min-width: 0; justify-self: stretch; }
  .tap-act-main { grid-column: 3; grid-row: 1; }
  .tap-act-time { grid-column: 4; grid-row: 1; }
  .tap-act-meta { grid-column: 2 / -1; grid-row: 2; justify-content: flex-start; }
  .tap-act-note { grid-column: 2 / -1; grid-row: 3; justify-content: flex-start; }
  .tap-act-reason {
    display: -webkit-box;
    -webkit-box-orient: vertical;
    -webkit-line-clamp: 2;
    white-space: normal;
    word-break: break-word;
    border-radius: 6px;
  }
}
@media (max-width: 640px) {
  .tap-header { align-items: flex-start; }
  .tap-activity { padding: 16px 14px 8px; }
  .tap-act-head-right { width: 100%; justify-content: space-between; }
  .tap-card { padding-left: 16px; padding-right: 16px; }
  .tap-activity { padding-left: 14px; padding-right: 14px; }
}
@media (max-width: 420px) {
  .tap-kpi { padding: 12px 13px; }
  .tap-kpi-value { font-size: 21px; }
  .tap-act-filter-btn { padding-left: 10px; padding-right: 10px; }
}
.tap-lower-grid-wrap { container-type: inline-size; min-width: 0; }
.tap-lower-grid {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 0.9fr) minmax(0, 1.55fr);
  gap: 12px;
  align-items: start;
  min-width: 0;
  margin-top: 12px;
}
.tap-lower-grid--two { grid-template-columns: minmax(0, 0.9fr) minmax(0, 1.55fr); }
.tap-lower-grid--one { grid-template-columns: minmax(0, 1fr); }
.tap-lower-grid:empty { display: none; }
.tap-lower-grid > .tap-section { margin-top: 0; min-width: 0; }
.tap-lower-grid--three .tap-trend-chart { gap: 4px; }
.tap-lower-grid--multi .tap-act-scroll { max-height: min(380px, 60vh); }
.tap-lower-grid--multi .tap-activity { padding-top: 18px; }
.tap-lower-grid--multi .tap-act-head {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  align-items: start;
  gap: 4px 12px;
}
.tap-lower-grid--multi .tap-act-head-left { display: contents; }
.tap-lower-grid--multi .tap-act-head-left .tap-section-title { grid-column: 1; grid-row: 1; min-width: 0; white-space: nowrap; }
.tap-lower-grid--multi .tap-act-head-left .tap-section-hint { grid-column: 1 / -1; grid-row: 2; margin-top: 0; }
.tap-lower-grid--multi .tap-act-head-right {
  grid-column: 2;
  grid-row: 1;
  justify-self: end;
  gap: 8px;
  width: auto;
  justify-content: flex-end;
  flex-wrap: nowrap;
}
.tap-lower-grid--multi .tap-act-filter { gap: 4px; }
.tap-lower-grid--multi .tap-act-filter-btn { padding: 0 8px; }
.tap-lower-grid--multi .tap-activity .tap-act-item {
  grid-template-columns: 22px auto minmax(0, 1fr) auto;
  align-items: center;
  column-gap: 8px;
  row-gap: 3px;
  min-height: 0;
  padding: 7px 9px;
}
.tap-lower-grid--multi .tap-activity .tap-act-mark { grid-column: 1; grid-row: 1; }
.tap-lower-grid--multi .tap-activity .tap-act-badge { grid-column: 2; grid-row: 1; min-width: 0; justify-self: start; }
.tap-lower-grid--multi .tap-activity .tap-act-main { grid-column: 3; grid-row: 1; }
.tap-lower-grid--multi .tap-activity .tap-act-time { grid-column: 4; grid-row: 1; }
.tap-lower-grid--multi .tap-activity .tap-act-meta { grid-column: 2 / -1; grid-row: 2; justify-content: flex-start; }
.tap-lower-grid--multi .tap-activity .tap-act-note { grid-column: 2 / -1; grid-row: 3; justify-content: flex-start; }
.tap-lower-grid--multi .tap-activity .tap-act-reason {
  display: inline-block;
  -webkit-line-clamp: unset;
  white-space: nowrap;
  word-break: normal;
}
@container (max-width: 1079px) {
  .tap-lower-grid {
    display: flex;
    flex-wrap: nowrap;
    align-items: flex-start;
    overflow-x: auto;
    overflow-y: hidden;
    overscroll-behavior-x: contain;
    padding-bottom: 6px;
    scrollbar-width: thin;
  }
  .tap-lower-grid--one { display: grid; overflow: visible; padding-bottom: 0; }
  .tap-lower-grid > .tap-trend { flex: 0 0 300px; }
  .tap-lower-grid > .tap-leaderboard { flex: 0 0 280px; }
  .tap-lower-grid > .tap-activity { flex: 0 0 560px; }
  .tap-lower-grid--one > .tap-activity { flex: 1 1 auto; min-width: 0; }
}
@media (prefers-reduced-motion: reduce) {
  .tap-spinner { animation-duration: 2s; }
  .tap-btn, .tap-kpi, .tap-dist-fill, .tap-act-filter-btn, .tap-act-item, .tap-act-load-more { transition: none; }
  .tap-act-item.tap-act-fresh,
  .tap-act-autorefresh.tap-act-refreshing .tap-act-live-dot,
  .tap-lineage-drawer { animation: none; }
}
`;
    function ensureStyles() {
      if (typeof document === 'undefined' || typeof document.getElementById !== 'function') return;
      var existing = document.getElementById(STYLE_ID);
      if (existing) {
        if (existing.textContent !== CSS) existing.textContent = CSS;
        return;
      }
      var el = document.createElement('style');
      el.id = STYLE_ID;
      el.textContent = CSS;
      var head = document.head || document.getElementsByTagName('head')[0];
      if (head) head.appendChild(el);
    }

    // ---- trend aggregation (hourly buckets -> daily totals) ------------------
    function aggregateDaily(trends) {
      var byDate = {};
      var order = [];
      for (var i = 0; i < trends.length; i += 1) {
        var bucket = String(pick(trends[i], ['bucket'], '') || '');
        var date = bucket.slice(0, 10);
        if (!date) continue;
        if (!byDate[date]) {
          byDate[date] = { date: date, newGen: 0, reuse: 0 };
          order.push(date);
        }
        byDate[date].newGen += (pick(trends[i], ['new_generations', 'newGenerations'], 0) || 0);
        byDate[date].reuse += (pick(trends[i], ['reuse_events', 'reuseEvents'], 0) || 0);
      }
      return order.map(function (d) { return byDate[d]; });
    }

    // ---- reuse-count copy ----------------------------------------------------
    function fmtReuseCount(n) {
      if (typeof n !== 'number' || !isFinite(n)) return '';
      return LANG === 'zh' ? n + ' 次复用' : n + (n === 1 ? ' reuse' : ' reuses');
    }

    // ---- distribution card (title + hint + body), used by the 3-up row -------
    function distCard(titleKey, hintKey, body) {
      return h('div', { className: 'tap-card tap-dist-card', key: titleKey },
        h('div', { className: 'tap-section-title' }, t(titleKey)),
        h('div', { className: 'tap-section-hint' }, t(hintKey)),
        body);
    }

    // ---- status bars (the original distribution format: label + share bar) ---
    function barsList(items) {
      if (!items || !items.length) return h('div', { className: 'tap-muted' }, t('noData'));
      var total = 0;
      for (var i = 0; i < items.length; i += 1) total += (pick(items[i], ['count'], 0) || 0);
      return h('div', null, items.map(function (item, index) {
        var count = pick(item, ['count'], 0) || 0;
        var share = total > 0 ? count / total : 0;
        var status = String(pick(item, ['status', 'name', 'key'], '') || '');
        var color = STATUS_COLOR[status] || paletteColor(0);
        return h('div', { className: 'tap-dist-item', key: 'bar-' + index },
          h('div', { className: 'tap-dist-head' },
            h('span', { className: 'tap-dist-label' },
              h('span', { className: 'tap-dist-dot', style: { background: color } }),
              h('span', { className: 'tap-dist-name', title: statusName(status) }, statusName(status))),
            h('span', { className: 'tap-dist-value' },
              fmtInt(count),
              h('span', { className: 'tap-dist-share' }, '· ' + fmtShare(share)))),
          h('div', { className: 'tap-dist-track' },
            h('div', { className: 'tap-dist-fill', style: { width: (share * 100).toFixed(1) + '%', background: color } })));
      }));
    }

    // ---- pie chart (CSS conic-gradient) + readable legend ---------------------
    function pieBlock(items, labelOf, colorOf, ariaLabel) {
      if (!items || !items.length) return h('div', { className: 'tap-muted' }, t('noData'));
      var total = 0;
      for (var i = 0; i < items.length; i += 1) total += (pick(items[i], ['count'], 0) || 0);
      if (total <= 0) return h('div', { className: 'tap-muted' }, t('noData'));
      var stops = [];
      var cursor = 0;
      var legend = items.map(function (item, index) {
        var count = pick(item, ['count'], 0) || 0;
        var share = count / total;
        var start = cursor;
        cursor += share * 100;
        var color = colorOf(item, index);
        if (count > 0) stops.push(color + ' ' + start.toFixed(2) + '% ' + cursor.toFixed(2) + '%');
        return h('div', { className: 'tap-pie-legend-item', key: 'pie-lg-' + index },
          h('span', { className: 'tap-pie-legend-dot', style: { background: color } }),
          h('span', { className: 'tap-pie-legend-label', title: labelOf(item) }, labelOf(item)),
          h('span', { className: 'tap-pie-legend-value' }, fmtInt(count) + ' · ' + fmtShare(share)));
      });
      return h('div', { className: 'tap-pie-wrap' },
        h('div', {
          className: 'tap-pie',
          style: { background: 'conic-gradient(' + stops.join(', ') + ')' },
          role: 'img',
          'aria-label': ariaLabel || ''
        }),
        h('div', { className: 'tap-pie-legend' }, legend));
    }

    // ---- asset leaderboard (ranked by reuse rate, descending) -----------------
    function leaderboardSection(rows, emptyText) {
      var header = h('div', { key: 'lb-head-block' },
        h('div', { className: 'tap-section-title' }, t('sectionLeaderboard')),
        h('div', { className: 'tap-section-hint' }, t('sectionLeaderboardHint')));
      if (!rows || !rows.length) {
        return h('div', { className: 'tap-section tap-card tap-leaderboard', key: 'leaderboard' },
          header,
          h('div', { className: 'tap-muted' }, emptyText || t('lbEmpty')));
      }
      var body = [
        h('div', { className: 'tap-lb-head', key: 'lb-h' },
          h('span', null, t('lbColRank')),
          h('span', null, t('lbColAsset')),
          h('span', { className: 'tap-lb-rate' }, t('lbColRate')))
      ];
      for (var i = 0; i < rows.length; i += 1) {
        var row = rows[i];
        var rate = pick(row, ['success_rate', 'successRate'], null);
        var name = String(pick(row, ['name', 'tool_id', 'toolId'], '') || '');
        var count = pick(row, ['reuse_count', 'reuseCount'], 0) || 0;
        body.push(h('div', { className: 'tap-lb-row', key: 'lb-' + i },
          h('span', { className: 'tap-lb-rank' + (i < 3 ? ' tap-lb-top' : '') }, String(i + 1)),
          h('div', { className: 'tap-lb-cell' },
            h('div', { className: 'tap-lb-name', title: name }, name),
            h('div', { className: 'tap-lb-sub' }, fmtReuseCount(count))),
          h('span', { className: 'tap-lb-rate' }, fmtRatio(rate))));
      }
      return h('div', { className: 'tap-section tap-card tap-leaderboard', key: 'leaderboard' },
        header, h('div', { className: 'tap-lb' }, body));
    }

    // ---- daily trend chart (grouped bars: new generations vs reuse events) ---
    function trendChart(days, emptyText) {
      if (!days || !days.length) return null;
      var maxVal = 1;
      var totalActivity = 0;
      for (var i = 0; i < days.length; i += 1) {
        maxVal = Math.max(maxVal, days[i].newGen, days[i].reuse);
        totalActivity += (days[i].newGen || 0) + (days[i].reuse || 0);
      }
      if (totalActivity === 0) {
        return h('div', { className: 'tap-section tap-card tap-trend', key: 'trend' },
          h('div', { className: 'tap-section-title' }, t('sectionTrend')),
          h('div', { className: 'tap-section-hint' }, t('sectionTrendHint')),
          h('div', { className: 'tap-trend-empty' }, emptyText || t('trendEmpty')));
      }
      var showLabels = days.length <= 10;
      var columns = days.map(function (day, index) {
        var heightNew = Math.round((day.newGen / maxVal) * 100);
        var heightReuse = Math.round((day.reuse / maxVal) * 100);
        var label = (showLabels || index === 0 || index === days.length - 1) ? day.date.slice(5) : '';
        return h('div', { className: 'tap-trend-day', key: 'trend-' + index },
          h('div', { className: 'tap-trend-bars' },
            h('div', {
              className: 'tap-trend-bar tap-newgen',
              style: { height: heightNew + '%' },
              title: day.date + ' · ' + t('legendNewGen') + ': ' + day.newGen
            }),
            h('div', {
              className: 'tap-trend-bar tap-reuse',
              style: { height: heightReuse + '%' },
              title: day.date + ' · ' + t('legendReuse') + ': ' + day.reuse
            })),
          h('div', { className: 'tap-trend-date' }, label));
      });
      return h('div', { className: 'tap-section tap-card tap-trend', key: 'trend' },
        h('div', { className: 'tap-section-title' }, t('sectionTrend')),
        h('div', { className: 'tap-section-hint' }, t('sectionTrendHint')),
        h('div', { className: 'tap-trend-chart' }, columns),
        h('div', { className: 'tap-legend' },
          h('span', { className: 'tap-legend-item' },
            h('span', { className: 'tap-legend-swatch tap-newgen' }), t('legendNewGen')),
          h('span', { className: 'tap-legend-item' },
            h('span', { className: 'tap-legend-swatch tap-reuse' }), t('legendReuse'))));
    }

    // ---- overview body -------------------------------------------------------
    function buildOverview(data, lbRows) {
      var kpis = pick(data, ['kpis'], {}) || {};
      var trends = pick(data, ['trends'], []) || [];
      var statusItems = pick(kpis, ['status_distribution', 'statusDistribution'], []) || [];
      var protoItems = pick(data, ['protocol_distribution', 'protocolDistribution'], []) || [];
      var domainItems = pick(data, ['domain_distribution', 'domainDistribution'], []) || [];
      var cumulative = pick(kpis, ['cumulative_assets', 'cumulativeAssets'], 0) || 0;
      var totalCalls = pick(kpis, ['total_tool_calls', 'totalToolCalls'], 0) || 0;
      var retrievalHits = pick(kpis, ['retrieval_hits', 'retrievalHits'], 0) || 0;
      var captureFiltered = pick(kpis, ['capture_filtered', 'captureFiltered'], 0) || 0;
      var dedupIntercepts = pick(kpis, ['dedup_intercepts', 'dedupIntercepts'], 0) || 0;
      var hasCalls = totalCalls > 0;
      var hits = fmtInt(retrievalHits);
      var noInvocationCopy = fillTemplate(t('trendEmptyNoInvocation'), { n: hits });
      var trendEmptyText = hasCalls
        ? t('trendEmpty')
        : (retrievalHits > 0 ? noInvocationCopy : t('trendEmptyNoData'));
      var lbEmptyText = hasCalls
        ? t('lbEmpty')
        : (retrievalHits > 0
          ? fillTemplate(t('lbEmptyNoInvocation'), { n: hits })
          : t('lbEmptyNoData'));

      var newGenerations = 0;
      var reuseEvents = 0;
      for (var i = 0; i < trends.length; i += 1) {
        newGenerations += (pick(trends[i], ['new_generations', 'newGenerations'], 0) || 0);
        reuseEvents += (pick(trends[i], ['reuse_events', 'reuseEvents'], 0) || 0);
      }

      var hasAssets = cumulative > 0 || statusItems.length > 0 || protoItems.length > 0 || domainItems.length > 0 || (lbRows && lbRows.length > 0);
      var hasActivity = totalCalls > 0 || retrievalHits > 0 || captureFiltered > 0 || dedupIntercepts > 0 || newGenerations > 0 || reuseEvents > 0;
      if (!hasAssets && !hasActivity) {
        return {
          empty: h('div', { className: 'tap-empty', key: 'empty' },
            h('div', { className: 'tap-empty-title' }, t('emptyTitle')),
            h('div', { className: 'tap-empty-hint' }, t('emptyHint')))
        };
      }

      var noValue = t('noInvocationData');
      var cards = [
        { label: t('kpiCumulative'), value: fmtInt(cumulative), hint: t('kpiCumulativeHint') },
        { label: t('kpiReuseRate'), value: hasCalls ? fmtRatio(pick(kpis, ['reuse_rate', 'reuseRate'], null)) : noValue, hint: t('kpiReuseRateHint') },
        { label: t('kpiTokensSaved'), value: hasCalls ? fmtInt(pick(kpis, ['tokens_saved', 'tokensSaved'], 0)) : noValue, hint: t('kpiTokensSavedHint') },
        { label: t('kpiHoursSaved'), value: hasCalls ? fmtNum(pick(kpis, ['work_hours_saved', 'workHoursSaved'], 0), 1) : noValue, hint: t('kpiHoursSavedHint') },
        { label: t('kpiDedup'), value: fmtInt(dedupIntercepts), hint: t('kpiDedupHint') },
        { label: t('kpiReuseSuccess'), value: hasCalls ? fmtInt(pick(kpis, ['reuse_success_calls', 'reuseSuccessCalls'], 0)) + ' / ' + fmtInt(totalCalls) : noValue, hint: t('kpiReuseSuccessHint') },
        { label: t('kpiRetrievalHits'), value: hits, hint: t('kpiRetrievalHitsHint') },
        { label: t('kpiCaptureFiltered'), value: fmtInt(captureFiltered), hint: t('kpiCaptureFilteredHint') },
        { label: t('kpiNewGen'), value: fmtInt(newGenerations), hint: t('kpiNewGenHint') },
        { label: t('kpiReuseEvents'), value: hasCalls ? fmtInt(reuseEvents) : noValue, hint: t('kpiReuseEventsHint') }
      ];
      var cardEls = cards.map(function (card, index) {
        return h('div', { className: 'tap-kpi', key: 'kpi-' + index },
          h('div', { className: 'tap-kpi-label', title: card.label }, card.label),
          h('div', {
            className: 'tap-kpi-value',
            title: String(card.value)
          }, card.value),
          h('div', { className: 'tap-kpi-hint', title: card.hint }, card.hint));
      });

      var distLabel = function (item) { return String(pick(item, ['key', 'name', 'label'], '')); };
      var statusCard = distCard('sectionStatus', 'sectionStatusHint', barsList(statusItems));
      var pieColor = function (item, index) { return paletteColor(index); };
      var protocolCard = distCard('sectionProtocol', 'sectionProtocolHint',
        pieBlock(protoItems, distLabel, pieColor, t('sectionProtocol')));
      var domainCard = distCard('sectionDomain', 'sectionDomainHint',
        pieBlock(domainItems, distLabel, pieColor, t('sectionDomain')));

      return {
        top: h('div', { className: 'tap-overview-top', key: 'overview-top' },
          h('div', { className: 'tap-kpi-grid' }, cardEls),
          h('div', { className: 'tap-dist-row' }, statusCard, protocolCard, domainCard)),
        trend: trendChart(aggregateDaily(trends), trendEmptyText),
        leaderboard: leaderboardSection(lbRows, lbEmptyText)
      };
    }

    // ---- activity stream helpers ---------------------------------------------
    var ACTIVITY_FILTERS = [
      { value: 'ALL', key: 'filterAll' },
      { value: 'REUSE_ONLY', key: 'filterReuseOnly' },
      { value: 'ANOMALY_ONLY', key: 'filterAnomalyOnly' }
    ];
    var BADGE_META = {
      REUSE_SUCCESS: { tone: 'reuse', mark: '✓', labelKey: 'activityBadgeReuse' },
      NEW_PRECIPITATED: { tone: 'new', mark: '+', labelKey: 'activityBadgeNew' },
      FALSE_TRIGGER_BLOCKED: { tone: 'blocked', mark: '!', labelKey: 'activityBadgeBlocked' }
    };

    function pad2(value) {
      return value < 10 ? '0' + value : String(value);
    }
    function fmtActivityTime(value) {
      if (!value) return '';
      var date = new Date(value);
      if (isNaN(date.getTime())) return '';
      return pad2(date.getHours()) + ':' + pad2(date.getMinutes()) + ':' + pad2(date.getSeconds());
    }
    function activityStreamUrl(params) {
      var query = [
        'actor=demo',
        'limit=' + ACTIVITY_PAGE_LIMIT,
        'lang=' + encodeURIComponent(langCode())
      ];
      if (params && params.session_id) {
        query.push('session_id=' + encodeURIComponent(params.session_id));
      }
      if (params && params.filter_type) {
        query.push('filter_type=' + encodeURIComponent(params.filter_type));
      }
      if (params && params.cursor) {
        query.push('cursor=' + encodeURIComponent(params.cursor));
      }
      if (params && params.direction) {
        query.push('direction=' + encodeURIComponent(params.direction));
      }
      return ACTIVITY_BASE + '?' + query.join('&');
    }
    function withSessionFilter(url, sessionId) {
      if (!sessionId) return url;
      return url + (url.indexOf('?') === -1 ? '?' : '&') +
        'session_id=' + encodeURIComponent(sessionId);
    }
    function normalizeActivityItems(raw) {
      if (!Array.isArray(raw)) return [];
      var items = [];
      for (var i = 0; i < raw.length; i += 1) {
        if (raw[i] && typeof raw[i] === 'object') items.push(raw[i]);
      }
      return items;
    }
    function activitySort(items) {
      items.sort(function (a, b) {
        var ta = Date.parse(String(pick(a, ['occurred_at', 'occurredAt', 'timestamp'], '') || ''));
        var tb = Date.parse(String(pick(b, ['occurred_at', 'occurredAt', 'timestamp'], '') || ''));
        if (!isFinite(ta)) ta = 0;
        if (!isFinite(tb)) tb = 0;
        if (tb !== ta) return tb - ta;
        var ia = String(pick(a, ['audit_id', 'id'], '') || '');
        var ib = String(pick(b, ['audit_id', 'id'], '') || '');
        if (ia === ib) return 0;
        return ia < ib ? 1 : -1;
      });
      return items;
    }
    function mergeActivityItems(existing, incoming, markFresh) {
      var seen = {};
      var out = [];
      var add = function (raw, fresh) {
        if (!raw || typeof raw !== 'object') return;
        var id = String(pick(raw, ['audit_id', 'id'], '') || '');
        if (!id || seen[id]) return;
        seen[id] = true;
        out.push(fresh ? Object.assign({}, raw, { fresh: true }) : raw);
      };
      for (var i = 0; i < incoming.length; i += 1) add(incoming[i], !!markFresh);
      for (var j = 0; j < existing.length; j += 1) add(existing[j], false);
      activitySort(out);
      return out.slice(0, ACTIVITY_MAX_ITEMS);
    }

    function lineageDrawerEl(state, onClose) {
      if (!state || !state.open) return null;
      var body;
      if (state.loading) {
        body = h('div', { className: 'tap-lineage-muted', key: 'lineage-loading' }, t('lineageLoading'));
      } else if (state.error) {
        body = h('div', { className: 'tap-lineage-muted', key: 'lineage-error' },
          t('lineageUnavailable') + ' (' + state.error + ')');
      } else if (state.data) {
        var data = state.data;
        var name = String(pick(data, ['name'], '') || '') || String(state.toolId || '');
        var namespace = String(pick(data, ['namespace'], '') || '');
        var toolId = String(pick(data, ['tool_id', 'toolId'], '') || '') || String(state.toolId || '');
        var nodes = pick(data, ['nodes'], []) || [];
        var edges = pick(data, ['edges'], []) || [];
        var meta = [];
        if (toolId) meta.push(h('span', { key: 'meta-id' }, t('lineageAssetId') + ': ' + toolId));
        if (namespace) meta.push(h('span', { key: 'meta-ns' }, t('lineageNamespace') + ': ' + namespace));
        var content = [
          h('div', { className: 'tap-lineage-asset', key: 'lineage-asset' },
            h('div', { className: 'tap-lineage-asset-name' }, name || '—'),
            meta.length ? h('div', { className: 'tap-lineage-meta' }, meta) : null)
        ];
        if (edges.length) {
          content.push(h('div', { className: 'tap-lineage-section-title', key: 'relations-title' }, t('lineageRelations')));
          content.push(h('div', { className: 'tap-lineage-graph', key: 'relations' },
            edges.map(function (edge, index) {
              var parent = pick(edge, ['parent'], null);
              var child = pick(edge, ['child'], null);
              var left = parent ? 'v' + String(parent) : t('lineageRoot');
              var right = child ? 'v' + String(child) : '—';
              return h('div', { className: 'tap-lineage-edge', key: 'edge-' + index }, left + ' → ' + right);
            })));
        }
        if (nodes.length) {
          content.push(h('div', { className: 'tap-lineage-section-title', key: 'versions-title' }, t('lineageVersions')));
          content.push(h('div', { key: 'lineage-nodes' }, nodes.map(function (node, index) {
            var version = String(pick(node, ['version'], '') || '');
            var status = String(pick(node, ['status'], '') || '');
            var summary = String(pick(node, ['summary'], '') || '');
            var created = String(pick(node, ['created_at', 'createdAt'], '') || '');
            return h('div', { className: 'tap-lineage-node', key: 'node-' + version + '-' + index },
              h('div', { className: 'tap-lineage-node-head' },
                h('span', { className: 'tap-lineage-node-version' }, version ? 'v' + version : '—'),
                status ? h('span', {
                  className: 'tap-lineage-node-status',
                  style: { color: STATUS_COLOR[status] || undefined }
                }, statusName(status)) : null),
              summary ? h('div', { className: 'tap-lineage-node-summary' }, summary) : null,
              created ? h('div', { className: 'tap-lineage-node-meta' }, created) : null);
          })));
        } else if (!edges.length) {
          content.push(h('div', { className: 'tap-lineage-muted', key: 'lineage-empty' }, t('lineageEmpty')));
        }
        body = h('div', { key: 'lineage-body' }, content);
      } else {
        body = h('div', { className: 'tap-lineage-muted', key: 'lineage-empty' }, t('lineageEmpty'));
      }
      return h('div', {
        className: 'tap-lineage-overlay',
        key: 'lineage-overlay',
        onClick: onClose
      }, h('aside', {
        className: 'tap-lineage-drawer',
        role: 'dialog',
        'aria-modal': 'true',
        'aria-label': t('lineageTitle'),
        onClick: function (ev) { if (ev && ev.stopPropagation) ev.stopPropagation(); }
      },
      h('div', { className: 'tap-lineage-head' },
        h('h2', { className: 'tap-lineage-title' }, t('lineageTitle')),
        h('button', { type: 'button', className: 'tap-btn', onClick: onClose }, t('lineageClose'))),
      body));
    }

    function activityItemEl(event, index, openLineage) {
      var badgeType = String(pick(event, ['badge_type', 'badgeType'], '') || '');
      var badge = BADGE_META[badgeType] || { tone: 'blocked', mark: '•', labelKey: 'activityBadgeBlocked' };
      var id = String(pick(event, ['audit_id', 'id'], '') || ('row-' + index));
      var occurred = pick(event, ['occurred_at', 'occurredAt', 'timestamp'], '');
      var timeText = fmtActivityTime(occurred) || '—';
      var toolId = pick(event, ['tool_id', 'toolId'], null);
      var toolName = String(pick(event, ['tool_name', 'toolName', 'tool_id', 'toolId'], '') || '') || t('activityUnknownAsset');
      var version = String(pick(event, ['tool_version', 'toolVersion', 'version'], '') || '');
      var typeLabel = String(pick(event, ['sub_type_label', 'subTypeLabel'], '') || '');
      var trigger = pick(event, ['trigger_source', 'triggerSource'], null);
      var triggerObj = trigger && typeof trigger === 'object' ? trigger : {};
      var taskId = pick(triggerObj, ['task_id', 'taskId'], null);
      if (taskId == null) taskId = pick(event, ['task_id', 'taskId'], null);
      var actorName = pick(triggerObj, ['actor_name', 'actorName'], null);
      if (actorName == null) actorName = pick(event, ['actor_name', 'actorName'], null);
      var triggerNamespace = pick(triggerObj, ['namespace'], null);
      var source = (taskId ? String(taskId) : '—') + ' / ' + (actorName ? String(actorName) : '—');
      var sourceTitle = source + (triggerNamespace ? ' · ' + String(triggerNamespace) : '');
      var nameSpan = h('span', { className: 'tap-act-tool-name' }, toolName);
      var versionSpan = version ? h('span', { className: 'tap-act-tool-version' }, 'v' + version) : null;
      var toolEl;
      if (toolId && typeof openLineage === 'function') {
        toolEl = h('button', {
          type: 'button',
          className: 'tap-act-tool-link',
          title: t('activityOpenLineage') + ' · ' + toolName,
          onClick: function () { openLineage(event); }
        }, nameSpan, versionSpan);
      } else {
        toolEl = h('span', { className: 'tap-act-tool-link tap-act-tool-plain', title: toolName }, nameSpan, versionSpan);
      }
      var note = null;
      if (badgeType === 'FALSE_TRIGGER_BLOCKED') {
        var reason = String(pick(event, ['reason_message', 'reasonMessage'], '') || '') || t('activityUnknownReason');
        note = h('span', { className: 'tap-act-reason', title: reason }, reason);
      } else if (badgeType === 'REUSE_SUCCESS') {
        var saved = pick(event, ['saved_tokens_est', 'savedTokensEst'], 0) || 0;
        if (typeof saved === 'number' && isFinite(saved) && saved > 0) {
          var savingsText = fillTemplate(t('activitySavedTokens'), { n: fmtInt(saved) });
          note = h('span', { className: 'tap-act-savings', title: savingsText }, savingsText);
        }
      }
      var className = 'tap-act-item' + (event.fresh ? ' tap-act-fresh' : '');
      var noteEl = note ? h('div', { className: 'tap-act-note' }, note) : null;
      var toneLabel = t(badge.labelKey);
      return h('div', { className: className, key: id },
        h('span', {
          className: 'tap-act-mark tap-act-mark-' + badge.tone,
          role: 'img',
          'aria-label': toneLabel,
          title: toneLabel
        }, badge.mark),
        h('span', {
          className: 'tap-act-badge tap-act-badge-' + badge.tone,
          title: toneLabel
        }, toneLabel),
        h('div', { className: 'tap-act-main' },
          h('div', { className: 'tap-act-primary' }, toolEl)),
        h('div', { className: 'tap-act-meta' },
          h('span', { className: 'tap-act-type', title: typeLabel }, typeLabel || '—'),
          h('span', { className: 'tap-act-meta-sep', 'aria-hidden': 'true' }, '·'),
          h('span', { className: 'tap-act-source', title: sourceTitle }, source)),
        noteEl,
        h('span', { className: 'tap-act-time', title: String(occurred || '') }, timeText));
    }

    function activitySectionEl(activity, cfg) {
      var state = activity || { status: 'loading', items: [] };
      var busy = !!state.refreshing || !!cfg.externalRefreshing;
      var filterValue = cfg.filter || state.filter || 'ALL';
      var filterButtons = ACTIVITY_FILTERS.map(function (def) {
        return h('button', {
          type: 'button',
          key: 'flt-' + def.value,
          className: 'tap-act-filter-btn',
          'data-filter': def.value,
          'aria-pressed': filterValue === def.value ? 'true' : 'false',
          onClick: function () { if (filterValue !== def.value) cfg.onFilterChange(def.value); }
        }, t(def.key));
      });
      var header = h('div', { className: 'tap-act-head', key: 'act-head' },
        h('div', { className: 'tap-act-head-left' },
          h('div', { className: 'tap-section-title' }, t('sectionActivity')),
          h('div', { className: 'tap-section-hint' }, t('sectionActivityHint'))),
        h('div', { className: 'tap-act-head-right' },
          h('span', {
            className: 'tap-act-autorefresh' + (busy ? ' tap-act-refreshing' : ''),
            role: 'status',
            'aria-live': 'polite'
          },
          h('span', { className: 'tap-act-live-dot' }),
          busy ? t('refreshing') : t('activityAutoRefresh')),
          h('div', { className: 'tap-act-filter', role: 'group', 'aria-label': t('activityFilterLabel') }, filterButtons)));
      if (state.status !== 'ready') {
        var statusText = state.status === 'error' ? t('activityUnavailable') : t('activityLoading');
        return h('div', { className: 'tap-section tap-card tap-activity', key: 'activity', lang: langCode() },
          header,
          h('div', { className: 'tap-act-empty-state' }, statusText));
      }
      var items = state.items || [];
      var pendingCount = state.pendingCount || 0;
      var list = items.length
        ? items.map(function (ev, idx) { return activityItemEl(ev, idx, cfg.openLineage); })
        : h('div', { className: 'tap-act-empty-state' }, t('activityEmpty'));
      var footer = null;
      if (items.length) {
        if (state.loadingOlder) {
          footer = h('div', { className: 'tap-act-footer' },
            h('span', { className: 'tap-act-mini-spinner', role: 'status', 'aria-label': t('activityLoadingOlder') }),
            t('activityLoadingOlder'));
        } else if (state.olderError) {
          footer = h('div', { className: 'tap-act-footer' },
            h('button', { type: 'button', className: 'tap-act-load-more', onClick: cfg.onLoadOlder }, t('activityLoadOlderFailed')));
        } else if (state.hasMore) {
          footer = h('div', { className: 'tap-act-footer' },
            h('button', { type: 'button', className: 'tap-act-load-more', onClick: cfg.onLoadOlder }, t('activityLoadOlder')));
        } else {
          footer = h('div', { className: 'tap-act-footer' }, t('activityAllLoaded'));
        }
      }
      var banner = pendingCount > 0 ? h('button', {
        type: 'button',
        className: 'tap-act-floating-banner',
        onClick: cfg.onBannerClick
      }, '↑ ' + fillTemplate(t('activityNewItems'), { n: pendingCount })) : null;
      var scroll = h('div', {
        className: 'tap-act-scroll',
        ref: cfg.listRef,
        onScroll: cfg.onScroll,
        onMouseEnter: cfg.onMouseEnter,
        onMouseLeave: cfg.onMouseLeave,
        tabIndex: 0,
        role: 'log',
        'aria-label': t('sectionActivity'),
        'aria-live': 'off'
      }, list, footer);
      return h('div', { className: 'tap-section tap-card tap-activity', key: 'activity', lang: langCode() },
        header,
        h('div', { className: 'tap-act-body' }, banner, scroll));
    }

    // ---- the view component (self-fetching; ignores slot props) ---------------
    function DashboardView(props) {
      ensureStyles();
      var sessionId = props && props.sessionId ? String(props.sessionId) : null;
      var fetchState = useState({ phase: 'loading', data: null, lbRows: null, error: null });
      var view = fetchState[0];
      var setView = fetchState[1];
      var activityState = useState({
        status: 'loading', items: [], filter: 'ALL', refreshing: true,
        loadingOlder: false, olderError: null, pendingCount: 0, hasMore: false,
        latestCursor: null, nextOlderCursor: null, error: null
      });
      var activity = activityState[0];
      var setActivity = activityState[1];
      var reloadState = useState(0);
      var reloadTick = reloadState[0];
      var bumpReload = reloadState[1];
      var filterState = useState('ALL');
      var filter = filterState[0];
      var setFilter = filterState[1];
      var lineageState = useState({ open: false, toolId: null, loading: false, error: null, data: null });
      var lineage = lineageState[0];
      var setLineage = lineageState[1];

      var listRef = useRef(null);
      var hoverRef = useRef(false);
      var filterRef = useRef(filter);
      filterRef.current = filter;
      var latestCursorRef = useRef(null);
      var nextOlderRef = useRef(null);
      var pendingRef = useRef([]);
      var seqRef = useRef(0);
      var readyRef = useRef(false);
      var pollingRef = useRef(false);
      var loadingOlderRef = useRef(false);
      var lineageSeqRef = useRef(0);

      function readJsonResponse(response) {
        if (!response.ok) throw new Error('HTTP ' + response.status);
        return response.json();
      }

      function pollNewerActivity() {
        var seq = seqRef.current;
        if (seq === 0 || !readyRef.current || pollingRef.current) return;
        pollingRef.current = true;
        if (latestCursorRef.current === null) {
          fetch(activityStreamUrl({ filter_type: filterRef.current, session_id: sessionId }), { headers: { Accept: 'application/json' } })
            .then(readJsonResponse)
            .then(function (data) {
              if (seq !== seqRef.current) return;
              pollingRef.current = false;
              var incoming = normalizeActivityItems(pick(data, ['items'], []));
              latestCursorRef.current = pick(data, ['latest_cursor', 'latestCursor'], null) || null;
              nextOlderRef.current = pick(data, ['next_older_cursor', 'nextOlderCursor'], null) || null;
              if (!incoming.length) return;
              setActivity(function (prev) {
                return Object.assign({}, prev, {
                  status: 'ready',
                  items: mergeActivityItems(prev.items, incoming, true),
                  latestCursor: latestCursorRef.current,
                  nextOlderCursor: nextOlderRef.current,
                  hasMore: !!nextOlderRef.current,
                  pendingCount: pendingRef.current.length
                });
              });
            })
            .catch(function () { pollingRef.current = false; });
          return;
        }
        fetch(activityStreamUrl({
          filter_type: filterRef.current,
          session_id: sessionId,
          cursor: latestCursorRef.current,
          direction: 'newer'
        }), { headers: { Accept: 'application/json' } })
          .then(readJsonResponse)
          .then(function (data) {
            if (seq !== seqRef.current) return;
            pollingRef.current = false;
            var incoming = normalizeActivityItems(pick(data, ['items'], []));
            var nextLatest = pick(data, ['latest_cursor', 'latestCursor'], latestCursorRef.current);
            if (nextLatest) latestCursorRef.current = nextLatest;
            if (!incoming.length) return;
            var el = listRef.current;
            var atTop = !hoverRef.current && (!el || el.scrollTop <= 8);
            if (atTop) {
              var buffered = pendingRef.current;
              pendingRef.current = [];
              var batch = buffered.concat(incoming);
              setActivity(function (prev) {
                return Object.assign({}, prev, {
                  items: mergeActivityItems(prev.items, batch, true),
                  pendingCount: 0,
                  latestCursor: latestCursorRef.current
                });
              });
            } else {
              pendingRef.current = mergeActivityItems(pendingRef.current, incoming, true);
              setActivity(function (prev) {
                return Object.assign({}, prev, {
                  pendingCount: pendingRef.current.length,
                  latestCursor: latestCursorRef.current
                });
              });
            }
          })
          .catch(function () { pollingRef.current = false; });
      }

      function flushPendingActivity() {
        if (!pendingRef.current.length) return;
        var batch = pendingRef.current;
        pendingRef.current = [];
        if (listRef.current) {
          try { listRef.current.scrollTop = 0; } catch (ignored) { /* optional DOM */ }
        }
        setActivity(function (prev) {
          return Object.assign({}, prev, {
            items: mergeActivityItems(prev.items, batch, true),
            pendingCount: 0
          });
        });
      }

      function loadOlderActivity() {
        if (!readyRef.current || loadingOlderRef.current || !nextOlderRef.current) return;
        var seq = seqRef.current;
        var cursor = nextOlderRef.current;
        loadingOlderRef.current = true;
        setActivity(function (prev) {
          return Object.assign({}, prev, { loadingOlder: true, olderError: null });
        });
        fetch(activityStreamUrl({
          filter_type: filterRef.current,
          session_id: sessionId,
          cursor: cursor,
          direction: 'older'
        }), { headers: { Accept: 'application/json' } })
          .then(readJsonResponse)
          .then(function (data) {
            if (seq !== seqRef.current) return;
            loadingOlderRef.current = false;
            var incoming = normalizeActivityItems(pick(data, ['items'], []));
            nextOlderRef.current = pick(data, ['next_older_cursor', 'nextOlderCursor'], null) || null;
            setActivity(function (prev) {
              return Object.assign({}, prev, {
                items: mergeActivityItems(prev.items, incoming, false),
                loadingOlder: false,
                olderError: null,
                hasMore: !!nextOlderRef.current,
                nextOlderCursor: nextOlderRef.current
              });
            });
          })
          .catch(function (error) {
            if (seq !== seqRef.current) return;
            loadingOlderRef.current = false;
            setActivity(function (prev) {
              return Object.assign({}, prev, {
                loadingOlder: false,
                olderError: String((error && error.message) || error)
              });
            });
          });
      }

      function handleActivityScroll() {
        var el = listRef.current;
        if (!el) return;
        if (el.scrollTop <= 8 && pendingRef.current.length) flushPendingActivity();
        if (el.scrollHeight > el.clientHeight + 4 && el.scrollTop + el.clientHeight >= el.scrollHeight - 24) {
          loadOlderActivity();
        }
      }

      function handleActivityEnter() {
        hoverRef.current = true;
      }

      function handleActivityLeave() {
        hoverRef.current = false;
        if (listRef.current && listRef.current.scrollTop <= 8 && pendingRef.current.length) {
          flushPendingActivity();
        }
      }

      function openLineageActivity(event) {
        var toolId = pick(event || {}, ['tool_id', 'toolId'], null);
        if (!toolId) return;
        var seq = lineageSeqRef.current + 1;
        lineageSeqRef.current = seq;
        setLineage({ open: true, toolId: String(toolId), loading: true, error: null, data: null });
        fetch(LINEAGE_BASE + encodeURIComponent(String(toolId)) + '/lineage?actor=demo', { headers: { Accept: 'application/json' } })
          .then(readJsonResponse)
          .then(function (data) {
            if (seq !== lineageSeqRef.current) return;
            setLineage({ open: true, toolId: String(toolId), loading: false, error: null, data: data });
          })
          .catch(function (error) {
            if (seq !== lineageSeqRef.current) return;
            setLineage({
              open: true, toolId: String(toolId), loading: false,
              error: String((error && error.message) || error), data: null
            });
          });
      }

      function closeLineageActivity() {
        lineageSeqRef.current += 1;
        setLineage({ open: false, toolId: null, loading: false, error: null, data: null });
      }

      useEffect(function () {
        var cancelled = false;
        setView({ phase: 'loading', data: null, lbRows: null, error: null });
        function readJson(response) {
          if (!response.ok) throw new Error('HTTP ' + response.status);
          return response.json();
        }
        Promise.all([
          fetch(withSessionFilter(DASHBOARD_URL, sessionId), { headers: { Accept: 'application/json' } }).then(readJson),
          fetch(withSessionFilter(LEADERBOARD_URL, sessionId), { headers: { Accept: 'application/json' } })
            .then(readJson)
            .catch(function () { return { rows: [] }; })
        ])
          .then(function (results) {
            if (!cancelled) {
              setView({
                phase: 'ready', data: results[0],
                lbRows: pick(results[1], ['rows'], []) || [], error: null
              });
            }
          })
          .catch(function (error) {
            if (!cancelled) {
              setView({
                phase: 'error', data: null,
                error: String((error && error.message) || error)
              });
            }
          });
        return function () { cancelled = true; };
      }, [reloadTick, sessionId]);

      useEffect(function () {
        var seq = seqRef.current + 1;
        seqRef.current = seq;
        pendingRef.current = [];
        latestCursorRef.current = null;
        nextOlderRef.current = null;
        readyRef.current = false;
        pollingRef.current = false;
        loadingOlderRef.current = false;
        setActivity({
          status: 'loading', items: [], filter: filter, refreshing: true,
          loadingOlder: false, olderError: null, pendingCount: 0, hasMore: false,
          latestCursor: null, nextOlderCursor: null, error: null
        });
        fetch(activityStreamUrl({ filter_type: filter, session_id: sessionId }), { headers: { Accept: 'application/json' } })
          .then(readJsonResponse)
          .then(function (data) {
            if (seq !== seqRef.current) return;
            readyRef.current = true;
            latestCursorRef.current = pick(data, ['latest_cursor', 'latestCursor'], null) || null;
            nextOlderRef.current = pick(data, ['next_older_cursor', 'nextOlderCursor'], null) || null;
            setActivity({
              status: 'ready',
              items: normalizeActivityItems(pick(data, ['items'], [])),
              filter: filter, refreshing: false, loadingOlder: false,
              olderError: null, pendingCount: 0,
              hasMore: !!nextOlderRef.current,
              latestCursor: latestCursorRef.current,
              nextOlderCursor: nextOlderRef.current, error: null
            });
          })
          .catch(function (error) {
            if (seq !== seqRef.current) return;
            readyRef.current = false;
            setActivity({
              status: 'error', items: [], filter: filter, refreshing: false,
              loadingOlder: false, olderError: null, pendingCount: 0, hasMore: false,
              latestCursor: null, nextOlderCursor: null,
              error: String((error && error.message) || error)
            });
          });
        var timer = setInterval(function () {
          if (seq !== seqRef.current) return;
          pollNewerActivity();
        }, ACTIVITY_POLL_MS);
        return function () {
          clearInterval(timer);
          if (seqRef.current === seq) {
            seqRef.current += 1;
            readyRef.current = false;
            pollingRef.current = false;
            loadingOlderRef.current = false;
          }
        };
      }, [filter, reloadTick, sessionId]);

      useEffect(function () {
        if (!lineage.open) return undefined;
        function onKey(ev) {
          if (ev && ev.key === 'Escape') closeLineageActivity();
        }
        if (typeof window !== 'undefined' && window.addEventListener) {
          window.addEventListener('keydown', onKey);
          return function () { window.removeEventListener('keydown', onKey); };
        }
        return undefined;
      }, [lineage.open]);

      var scopeLabel = sessionId ? t('sessionScope') + ' · ' : '';
      var subtitle = scopeLabel + t('subtitleRegistry');
      if (view.phase === 'ready' && view.data) {
        var start = String(pick(view.data, ['window_start'], '') || '').slice(0, 10);
        var end = String(pick(view.data, ['window_end'], '') || '').slice(0, 10);
        var cutoff = fmtDateTime(pick(view.data, ['window_end'], ''));
        subtitle = scopeLabel + t('windowPrefix') + ' ' + start + ' → ' + end +
          (cutoff ? ' · ' + t('dataAsOf') + ' ' + cutoff : '');
      }

      var overview = view.phase === 'ready' ? buildOverview(view.data, view.lbRows) : null;
      var body;
      if (view.phase === 'loading') {
        body = h('div', { className: 'tap-loading', key: 'loading' },
          h('div', { className: 'tap-spinner', role: 'status', 'aria-label': t('loading') }),
          h('div', { className: 'tap-loading-text' }, t('loading')));
      } else if (view.phase === 'error') {
        body = h('div', { className: 'tap-error', key: 'error' },
          h('div', { className: 'tap-error-title' }, t('errorTitle')),
          view.error ? h('div', { className: 'tap-error-detail' }, String(view.error)) : null,
          h('div', { className: 'tap-error-hint' }, t('errorHint')),
          h('div', { className: 'tap-error-actions' },
            h('button', {
              type: 'button',
              className: 'tap-btn',
              onClick: function () { bumpReload(function (n) { return n + 1; }); }
            }, t('retry'))));
      } else {
        body = overview.empty || overview.top;
      }

      var activityPanel = activitySectionEl(activity, {
        filter: filter,
        externalRefreshing: view.phase === 'loading',
        onFilterChange: function (next) { setFilter(next); },
        onLoadOlder: loadOlderActivity,
        onScroll: handleActivityScroll,
        onMouseEnter: handleActivityEnter,
        onMouseLeave: handleActivityLeave,
        onBannerClick: flushPendingActivity,
        openLineage: openLineageActivity,
        listRef: listRef
      });

      var lowerChildren = [];
      if (overview && !overview.empty) {
        if (overview.trend) lowerChildren.push(overview.trend);
        lowerChildren.push(overview.leaderboard);
      }
      if (view.phase !== 'error') lowerChildren.push(activityPanel);
      var lowerClass = 'tap-lower-grid';
      if (overview && !overview.empty) {
        lowerClass += overview.trend
          ? ' tap-lower-grid--three tap-lower-grid--multi'
          : ' tap-lower-grid--two tap-lower-grid--multi';
      } else {
        lowerClass += ' tap-lower-grid--one';
      }

      return h('div', { className: 'tap-root' },
        h('div', { className: 'tap-header' },
          h('div', null,
            h('div', { className: 'tap-title' }, t('title')),
            h('div', { className: 'tap-subtitle' }, subtitle)),
          h('button', {
            type: 'button',
            className: 'tap-btn',
            disabled: view.phase === 'loading',
            onClick: function () { bumpReload(function (n) { return n + 1; }); }
          }, view.phase === 'loading' ? t('refreshing') : t('refresh'))),
        body,
        h('div', { className: 'tap-lower-grid-wrap' },
          h('div', { className: lowerClass }, lowerChildren)),
        lineageDrawerEl(lineage, closeLineageActivity));
    }

    // ---- plugin body ----------------------------------------------------------
    function apply(ctx) {
      ensureStyles();
      ctx.slots.inject('conversation.view', function () {
        return ctx.slots.register({
          name: 'conversation.view',
          id: 'tool-asset-dashboard',
          order: 50,
          label: function () { return t('title'); },
          inject: function () { return {}; }
        }, DashboardView);
      });
    }

    exports.name = 'dsh-asset-precipitation';
    exports.inject = ['slots'];
    exports.apply = apply;
    return exports;
  }
});
