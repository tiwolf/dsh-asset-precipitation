"""Cursor-paginated activity stream projection over the audit chain.

The stream is a read-only derived view (no new persistence): it projects
already-recorded audit records into safe, business-semantic list items for
the dashboard activity panel.

Badge types (badge_type):

- ``REUSE_SUCCESS``: an asset tool was reused — retrieval hit
  (``TOOL_REUSED`` / ``TOOL_LAZY_MOUNTED`` etc.) or dedup reuse
  (``DEDUP_DECISION`` with ``ACTION_REUSE_INC``).
- ``NEW_PRECIPITATED``: a tool was captured / precipitated into the store.
- ``FALSE_TRIGGER_BLOCKED``: an attempt was intercepted — capture filter
  rejection, sanitization / static security gate block, or reuse parameter /
  load failure.

Records arrive already RBAC-filtered by the API layer. Only fixed safe
fields are returned: never raw query text, code, inputs, outputs, or
unsanitized audit detail. Blocked rows reduce technical reason codes to a
short localized ``reason_message``.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from core.interfaces import utcnow
from core.models import ToolAsset

from .models import (
    ActivityStreamConfig,
    ActivityStreamItem,
    ActivityStreamPage,
    ActivityTriggerSource,
)

BADGE_REUSE_SUCCESS = "REUSE_SUCCESS"
BADGE_NEW_PRECIPITATED = "NEW_PRECIPITATED"
BADGE_FALSE_TRIGGER_BLOCKED = "FALSE_TRIGGER_BLOCKED"

#: Filter options accepted by ``filter_type``.
FILTER_TYPES: tuple[str, ...] = ("ALL", "REUSE_ONLY", "ANOMALY_ONLY")

#: Cursor directions accepted by ``direction``.
DIRECTIONS: tuple[str, ...] = ("newer", "older")

#: Audit event types that denote a successful reuse (retrieval or mount).
REUSE_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "TOOL_REUSED",
        "TOOL_REUSE_SUCCESS",
        "TOOL_REUSE_HIT",
        "REUSE_SUCCESS",
        "TOOL_LAZY_MOUNTED",
        "LAZY_MOUNTED",
    }
)

#: Audit event types that denote capture or precipitation into the store.
NEW_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "TOOL_CAPTURED",
        "TOOL_PRECIPITATED",
        "TOOL_ASSET_CREATED",
        "TOOL_ASSET_PRECIPITATED",
        "TOOL_INGESTED",
        "TOOL_CREATED",
    }
)

#: Audit event types that denote an intercepted (blocked) attempt.
BLOCKED_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "TOOL_CAPTURE_REJECTED",
        "CAPTURE_REJECTED",
        "TOOL_FILTER_REJECTED",
        "FILTER_REJECTED",
        "CAPTURE_FILTERED",
        "TOOL_CAPTURE_DROPPED",
        "TOOL_SANITIZE_BLOCKED",
        "SANITIZE_BLOCKED",
        "SANITIZATION_BLOCKED",
        "SECURITY_BLOCKED",
        "TOOL_BLOCKED",
        "TOOL_QUARANTINED",
        "TOOL_LAZY_MOUNT_FAILED",
        "LAZY_MOUNT_FAILED",
        "TOOL_MOUNT_FAILED",
        "MOUNT_FAILED",
        "TOOL_REUSE_FAILED",
        "REUSE_FAILED",
        "TOOL_REUSE_BLOCKED",
        "REUSE_BLOCKED",
        "TOOL_REUSE_LOAD_FAILED",
    }
)

_FILTER_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "TOOL_CAPTURE_REJECTED",
        "CAPTURE_REJECTED",
        "TOOL_FILTER_REJECTED",
        "FILTER_REJECTED",
        "CAPTURE_FILTERED",
        "TOOL_CAPTURE_DROPPED",
    }
)

_SANITIZE_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "TOOL_SANITIZE_BLOCKED",
        "SANITIZE_BLOCKED",
        "SANITIZATION_BLOCKED",
        "SECURITY_BLOCKED",
        "TOOL_BLOCKED",
        "TOOL_QUARANTINED",
    }
)

_REUSE_FAILURE_TYPES: frozenset[str] = frozenset(
    {
        "TOOL_LAZY_MOUNT_FAILED",
        "LAZY_MOUNT_FAILED",
        "TOOL_MOUNT_FAILED",
        "MOUNT_FAILED",
        "TOOL_REUSE_FAILED",
        "REUSE_FAILED",
        "TOOL_REUSE_BLOCKED",
        "REUSE_BLOCKED",
        "TOOL_REUSE_LOAD_FAILED",
    }
)

_MOUNT_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "TOOL_LAZY_MOUNTED",
        "LAZY_MOUNTED",
        "TOOL_LAZY_MOUNT_FAILED",
        "LAZY_MOUNT_FAILED",
    }
)

_MOUNT_FAILURE_TYPES: frozenset[str] = frozenset(
    {"TOOL_LAZY_MOUNT_FAILED", "LAZY_MOUNT_FAILED"}
)

_STATUS_FAILURES: frozenset[str] = frozenset(
    {"FAILED", "FAILURE", "ERROR", "BLOCKED", "TIMEOUT", "CANCELLED"}
)

_CREATE_ACTIONS: frozenset[str] = frozenset(
    {"ACTION_CREATE_NEW", "ACTION_UPGRADE_MINOR"}
)

#: Filter reason aliases → business reason codes.
_FILTER_REASON_CODES: dict[str, str] = {
    "FILTER_INSUFFICIENT_INVOKE_COUNT": "INSUFFICIENT_INVOCATIONS",
    "FILTER_INSUFFICIENT_INVOKE_COUNTS": "INSUFFICIENT_INVOCATIONS",
    "INSUFFICIENT_INVOKE_COUNT": "INSUFFICIENT_INVOCATIONS",
    "INSUFFICIENT_INVOKE_COUNTS": "INSUFFICIENT_INVOCATIONS",
    "INSUFFICIENT_INVOCATIONS": "INSUFFICIENT_INVOCATIONS",
    "INSUFFICIENT_CALLS": "INSUFFICIENT_INVOCATIONS",
    "FILTER_NOT_SUCCESS": "EXECUTION_NOT_SUCCESS",
    "EXECUTION_NOT_SUCCESS": "EXECUTION_NOT_SUCCESS",
    "NOT_SUCCESS": "EXECUTION_NOT_SUCCESS",
    "FILTER_NO_CONTRACT": "NO_CONTRACT",
    "NO_CONTRACT": "NO_CONTRACT",
    "FILTER_PARSE_ERROR": "CONTRACT_PARSE_ERROR",
    "CONTRACT_PARSE_ERROR": "CONTRACT_PARSE_ERROR",
    "FILTER_DISABLED": "CAPTURE_DISABLED",
    "CAPTURE_DISABLED": "CAPTURE_DISABLED",
}

#: Tokens in sanitizer detail that identify a hardcoded-secret block.
_SECRET_TOKENS: tuple[str, ...] = (
    "SECRET",
    "CREDENTIAL",
    "API_KEY",
    "APIKEY",
    "PRIVATE_KEY",
    "PASSWORD",
    "ACCESS_KEY",
)

#: Tokens in sanitizer detail that identify a static security block.
_SECURITY_TOKENS: tuple[str, ...] = (
    "SEC_",
    "SECURITY",
    "STATIC",
    "UNSAFE",
    "RULE_",
)

_PARAM_TOKENS: tuple[str, ...] = (
    "PARAM",
    "SCHEMA",
    "ARGUMENT",
    "REQUIRED_ENV",
    "INPUT_INVALID",
)

_NOT_FOUND_TOKENS: tuple[str, ...] = (
    "NOT_FOUND",
    "NOTFOUND",
    "NO_SUCH",
    "MISSING_ASSET",
)

_LABELS: dict[str, dict[str, str]] = {
    "zh": {
        "reuse_retrieval": "检索复用命中",
        "reuse_dedup": "沉淀去重复用",
        "new": "首次沉淀入库",
        "blocked_filter": "捕获过滤拦截",
        "blocked_sanitize": "安全检测拦截",
        "blocked_reuse": "复用失败回退",
        "blocked_generic": "误触发拦截",
    },
    "en": {
        "reuse_retrieval": "Retrieval reuse hit",
        "reuse_dedup": "Dedup reuse merge",
        "new": "First-time precipitation stored",
        "blocked_filter": "Capture filter rejected",
        "blocked_sanitize": "Security screening blocked",
        "blocked_reuse": "Reuse failed, fell back",
        "blocked_generic": "False trigger blocked",
    },
}

_REASON_MESSAGES: dict[str, dict[str, str]] = {
    "zh": {
        "INSUFFICIENT_INVOCATIONS": "同任务调用次数未达捕获阈值",
        "EXECUTION_NOT_SUCCESS": "执行状态非 SUCCESS，未触发沉淀",
        "NO_CONTRACT": "未识别到可调用契约，未触发沉淀",
        "CONTRACT_PARSE_ERROR": "契约解析失败，未触发沉淀",
        "CAPTURE_DISABLED": "沉淀捕获已关闭",
        "FILTER_REJECTED": "未通过捕获筛选规则",
        "SECRET_BLOCKED": "命中硬编码密钥规则并已阻断",
        "SECURITY_BLOCKED": "命中静态安全风险规则并已阻断",
        "MANUAL_REVIEW": "命中需人工复核规则，已转人工复核",
        "GATE_UNAVAILABLE": "净化服务暂不可用，已阻断入库",
        "SANITIZATION_BLOCKED": "未通过净化校验，已阻断入库",
        "REUSE_PARAM_INVALID": "复用参数校验失败，已回退原工具",
        "REUSE_NOT_FOUND": "复用目标资产不存在，已回退原工具",
        "REUSE_LOAD_FAILED": "复用资产加载失败，已回退原工具",
        "BLOCKED": "命中误触发拦截规则",
    },
    "en": {
        "INSUFFICIENT_INVOCATIONS": "Invoked too few times in this task to reach the capture threshold",
        "EXECUTION_NOT_SUCCESS": "Execution status is not SUCCESS; precipitation skipped",
        "NO_CONTRACT": "No callable contract found; precipitation skipped",
        "CONTRACT_PARSE_ERROR": "Contract parsing failed; precipitation skipped",
        "CAPTURE_DISABLED": "Capture precipitation is disabled",
        "FILTER_REJECTED": "Rejected by capture filtering rules",
        "SECRET_BLOCKED": "Blocked: hardcoded secret rule matched",
        "SECURITY_BLOCKED": "Blocked: static security risk rule matched",
        "MANUAL_REVIEW": "Matched a rule requiring manual review; sent to review",
        "GATE_UNAVAILABLE": "Sanitization service unavailable; ingestion blocked",
        "SANITIZATION_BLOCKED": "Sanitization check failed; ingestion blocked",
        "REUSE_PARAM_INVALID": "Reuse parameters invalid; fell back to the original tool",
        "REUSE_NOT_FOUND": "Reuse target asset not found; fell back to the original tool",
        "REUSE_LOAD_FAILED": "Reuse asset failed to load; fell back to the original tool",
        "BLOCKED": "Intercepted as a false trigger",
    },
}


def _normalize_event_type(value: Any) -> str:
    """Uppercase an audit event type and fold separators to ``_``."""
    return str(value or "").strip().upper().replace(".", "_").replace("-", "_")


def _normalize_action(value: Any) -> str:
    """Uppercase a dedup action name."""
    return str(value or "").strip().upper()


def _first_present(detail: dict, *keys: str) -> Any:
    """Return the first present, non-null value among ``keys``."""
    for key in keys:
        if key in detail and detail[key] is not None:
            return detail[key]
    return None


def _as_int(value: Any) -> int | None:
    """Coerce a count-like value to ``int`` when possible."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def saved_tokens_from_detail(detail_in: object, default_tokens: int) -> int:
    """Tokens-saved estimate for one reuse hit (explicit field or baseline)."""
    detail = detail_in if isinstance(detail_in, dict) else {}
    explicit = _as_int(
        _first_present(
            detail,
            "saved_tokens_est",
            "estimated_tokens_saved",
            "tokens_saved",
        )
    )
    if explicit is not None and explicit > 0:
        return explicit
    return default_tokens


def reuse_success_tokens(record: dict, default_tokens: int) -> int | None:
    """Return saved tokens when *record* is a reuse success, else ``None``.

    Uses the exact same event/status classification as the activity stream
    (retrieval/mount reuse hits and ``ACTION_REUSE_INC`` dedup decisions,
    excluding failed lazy mounts), so metrics derived from audit rows count
    the same reuse events the activity stream renders.
    """
    detail_in = record.get("sanitized_detail") or record.get("detail") or {}
    if not isinstance(detail_in, dict):
        detail_in = {}
    event_type = _normalize_event_type(record.get("event_type"))
    if event_type in REUSE_EVENT_TYPES:
        if event_type in _MOUNT_EVENT_TYPES and (
            event_type in _MOUNT_FAILURE_TYPES or _mount_failed(detail_in)
        ):
            return None
        return saved_tokens_from_detail(detail_in, default_tokens)
    if (
        event_type == "DEDUP_DECISION"
        and _normalize_action(detail_in.get("action")) == "ACTION_REUSE_INC"
    ):
        return saved_tokens_from_detail(detail_in, default_tokens)
    return None


def _parse_timestamp(value: Any) -> datetime:
    """Parse an audit timestamp; naive values are treated as UTC."""
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value or "").strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            parsed = datetime.min.replace(tzinfo=timezone.utc)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _normalize_lang(lang: str | None) -> str:
    """Normalize a requested language to ``zh`` or ``en`` (default ``zh``)."""
    return "en" if str(lang or "").strip().lower().startswith("en") else "zh"


def _mount_failed(detail: dict) -> bool:
    """Whether a lazy-mount record represents a failed mount."""
    mount_status = str(
        _first_present(detail, "mount_status", "mountStatus") or ""
    ).strip().upper()
    if mount_status:
        return mount_status != "MOUNTED"
    error_code = str(detail.get("error_code") or detail.get("errorCode") or "").strip()
    if error_code:
        return True
    status = str(detail.get("status") or "").strip().upper()
    if status:
        return status in _STATUS_FAILURES
    if detail.get("success") is False or detail.get("mounted") is False:
        return True
    return False


def _filter_reason_code(raw: str) -> str | None:
    """Map one raw filter rejection reason onto a business reason code."""
    normalized = raw.strip().upper().replace("-", "_").replace(" ", "_")
    if not normalized:
        return None
    if normalized in _FILTER_REASON_CODES:
        return _FILTER_REASON_CODES[normalized]
    if "INSUFFICIENT" in normalized or "TOO_FEW" in normalized or "INVOKE_COUNT" in normalized:
        return "INSUFFICIENT_INVOCATIONS"
    if "NOT_SUCCESS" in normalized or "UNSUCCESS" in normalized:
        return "EXECUTION_NOT_SUCCESS"
    if "NO_CONTRACT" in normalized:
        return "NO_CONTRACT"
    if "PARSE" in normalized:
        return "CONTRACT_PARSE_ERROR"
    if "DISABLED" in normalized:
        return "CAPTURE_DISABLED"
    if normalized in _STATUS_FAILURES:
        return "EXECUTION_NOT_SUCCESS"
    return None


def _classify_filter(detail: dict) -> tuple[str, dict]:
    """Classify a capture-filter rejection into a reason code plus safe extras."""
    extra: dict = {}
    raw_reason = str(
        _first_present(
            detail,
            "filter_reason",
            "filterReason",
            "reason_code",
            "reasonCode",
            "reason",
        )
        or ""
    )
    code = _filter_reason_code(raw_reason)
    execution_status = str(
        _first_present(detail, "execution_status", "executionStatus", "status") or ""
    ).strip().upper()
    invoke_count = _as_int(
        _first_present(
            detail,
            "invoke_count",
            "invokeCount",
            "invocation_count",
            "invocations",
            "call_count",
        )
    )
    min_invoke_count = _as_int(
        _first_present(detail, "min_invoke_count", "minInvokeCount", "threshold")
    )
    if invoke_count is not None:
        extra["invoke_count"] = invoke_count
    if min_invoke_count is not None:
        extra["min_invoke_count"] = min_invoke_count
    if execution_status:
        extra["execution_status"] = execution_status

    if code is None:
        if execution_status and (
            execution_status in _STATUS_FAILURES or execution_status != "SUCCESS"
        ):
            code = "EXECUTION_NOT_SUCCESS"
        elif invoke_count is not None and (
            (min_invoke_count is not None and invoke_count < min_invoke_count)
            or (min_invoke_count is None and invoke_count < 2)
        ):
            code = "INSUFFICIENT_INVOCATIONS"
        else:
            code = "FILTER_REJECTED"
    return code, extra


def _classify_sanitize(detail: dict) -> tuple[str, dict]:
    """Classify a sanitization / static-security block."""
    raw_block = str(
        _first_present(
            detail,
            "block_reason",
            "blockReason",
            "rule_id",
            "ruleId",
            "rule",
            "error_message",
            "reason",
        )
        or ""
    ).upper()
    error_code = str(detail.get("error_code") or detail.get("errorCode") or "").strip().upper()
    gate_status = str(detail.get("gate_status") or detail.get("gateStatus") or "").strip().upper()
    if gate_status in {"NEED_MANUAL", "MANUAL_REVIEW", "REVIEW"} or "NEED_MANUAL" in raw_block:
        return "MANUAL_REVIEW", {}
    if (
        error_code in {"ERR_GATE_UNAVAILABLE", "ERR_SANITIZER_UNAVAILABLE", "GATE_UNAVAILABLE"}
        or "UNAVAILABLE" in error_code
        or "UNAVAILABLE" in raw_block
    ):
        return "GATE_UNAVAILABLE", {}
    if any(token in raw_block for token in _SECRET_TOKENS) or any(
        token in error_code for token in _SECRET_TOKENS
    ):
        return "SECRET_BLOCKED", {}
    if any(token in raw_block for token in _SECURITY_TOKENS) or any(
        token in error_code for token in _SECURITY_TOKENS
    ):
        return "SECURITY_BLOCKED", {}
    return "SANITIZATION_BLOCKED", {}


def _classify_reuse_failure(detail: dict) -> tuple[str, dict]:
    """Classify a reuse mount / parameter / load failure."""
    error_code = str(detail.get("error_code") or detail.get("errorCode") or "").strip().upper()
    raw_reason = str(
        _first_present(detail, "reason_code", "reasonCode", "reason", "error") or ""
    ).strip().upper()
    haystack = f"{error_code} {raw_reason}"
    if any(token in haystack for token in _NOT_FOUND_TOKENS):
        return "REUSE_NOT_FOUND", {}
    if any(token in haystack for token in _PARAM_TOKENS):
        return "REUSE_PARAM_INVALID", {}
    return "REUSE_LOAD_FAILED", {}


def _reason_message(code: str, extra: dict, lang: str) -> str:
    """Render a localized, human-readable reason message for a blocked row."""
    messages = _REASON_MESSAGES[lang]
    if code == "INSUFFICIENT_INVOCATIONS":
        count = extra.get("invoke_count")
        if lang == "zh":
            if count is not None:
                return f"同任务仅调用 {count} 次，未达捕获阈值"
            return messages[code]
        if count is not None:
            return f"Invoked only {count} time(s) in this task, below the capture threshold"
        return messages[code]
    if code == "EXECUTION_NOT_SUCCESS":
        status = extra.get("execution_status")
        if lang == "zh":
            if status:
                return f"执行状态为 {status}（非 SUCCESS），未触发沉淀"
            return messages[code]
        if status:
            return f"Execution status is {status} (not SUCCESS); precipitation skipped"
        return messages[code]
    return messages.get(code, messages["BLOCKED"])


class ActivityStreamBuilder:
    """Derive the cursor-paginated activity stream from audit records.

    :param assets: visible assets used to resolve display names / versions
        when a record only carries ``target.tool_id``.
    :param config: stream tunables (page size, fallback token estimate).
    """

    def __init__(
        self,
        assets: list[ToolAsset] | None = None,
        config: ActivityStreamConfig | None = None,
    ) -> None:
        """Create the builder.

        :param assets: asset rows for tool_id → name/version resolution.
        :param config: stream tunables.
        """
        self._assets: dict[str, ToolAsset] = {asset.tool_id: asset for asset in assets or []}
        self._config = config or ActivityStreamConfig()

    def build(
        self,
        records: list[dict],
        limit: int | None = None,
        cursor: str | None = None,
        direction: str = "older",
        filter_type: str = "ALL",
        namespace: str | None = None,
        lang: str = "zh",
        now: datetime | None = None,
        session_id: str | None = None,
    ) -> ActivityStreamPage:
        """Classify, filter, sort and slice audit records into one page.

        :param records: audit records (already RBAC-filtered by the caller).
        :param limit: page size, 1..100 (default from config).
        :param cursor: opaque ``audit_id`` cursor from a previous page.
        :param direction: ``older`` or ``newer`` relative to ``cursor``.
        :param filter_type: ``ALL``, ``REUSE_ONLY`` or ``ANOMALY_ONLY``.
        :param namespace: optional namespace filter.
        :param lang: output language (``zh`` or ``en``).
        :param now: optional clock (unused by the payload; accepted for
            symmetry with the other builder-style helpers).
        :param session_id: optional DSH session narrowing over the record
            actor; records without a matching session id are excluded.
        :returns: one cursor-paginated page, newest first.
        """
        del now  # deterministic projection; no clock-dependent fields
        page_limit = self._config.default_limit if limit is None else int(limit)
        if page_limit < 1 or page_limit > 100:
            raise ValueError("limit must be between 1 and 100")
        norm_direction = str(direction or "older").strip().lower()
        if norm_direction not in DIRECTIONS:
            raise ValueError("direction must be one of: newer, older")
        norm_filter = str(filter_type or "ALL").strip().upper().replace("-", "_")
        if norm_filter not in FILTER_TYPES:
            raise ValueError("filter_type must be one of: ALL, REUSE_ONLY, ANOMALY_ONLY")
        norm_lang = _normalize_lang(lang)
        cursor_id = str(cursor).strip() if cursor is not None else ""
        if not cursor_id:
            cursor_id = None

        allowed_badges: set[str] | None = None
        if norm_filter == "REUSE_ONLY":
            allowed_badges = {BADGE_REUSE_SUCCESS}
        elif norm_filter == "ANOMALY_ONLY":
            allowed_badges = {BADGE_FALSE_TRIGGER_BLOCKED}

        items: list[ActivityStreamItem] = []
        for record in records or []:
            if not isinstance(record, dict):
                continue
            if session_id is not None and (
                (record.get("actor") or {}).get("session_id") != session_id
            ):
                continue
            item = self._to_item(record, norm_lang)
            if item is None:
                continue
            if namespace and item.trigger_source.namespace != namespace:
                continue
            if allowed_badges is not None and item.badge_type not in allowed_badges:
                continue
            items.append(item)

        # Newest first; ties broken stably by audit id.
        items.sort(key=lambda it: (it.occurred_at, it.audit_id), reverse=True)
        ids = [it.audit_id for it in items]
        latest_global = items[0].audit_id if items else None

        if cursor_id is None:
            shown = items[:page_limit]
            latest_cursor = latest_global
        else:
            try:
                cursor_index = ids.index(cursor_id)
            except ValueError:
                raise ValueError(f"unknown cursor: {cursor_id}") from None
            if norm_direction == "newer":
                newer = items[:cursor_index]
                if not newer:
                    shown = []
                    latest_cursor = cursor_id
                else:
                    # Contiguous batch immediately after the cursor so a
                    # poller never skips records when more than one page
                    # arrived since its last call.
                    shown = newer[-page_limit:]
                    latest_cursor = shown[0].audit_id
            else:
                shown = items[cursor_index + 1 : cursor_index + 1 + page_limit]
                latest_cursor = latest_global

        if shown:
            oldest_id = shown[-1].audit_id
            oldest_index = ids.index(oldest_id)
            next_older_cursor = oldest_id if oldest_index < len(items) - 1 else None
        else:
            next_older_cursor = None
        return ActivityStreamPage(
            items=shown,
            next_older_cursor=next_older_cursor,
            latest_cursor=latest_cursor,
        )

    def _to_item(self, record: dict, lang: str) -> ActivityStreamItem | None:
        """Map one audit record to a safe activity item, or ``None`` if ignored."""
        detail_in = record.get("sanitized_detail") or record.get("detail") or {}
        if not isinstance(detail_in, dict):
            detail_in = {}
        event_type = _normalize_event_type(record.get("event_type"))
        action = _normalize_action(detail_in.get("action"))
        target = record.get("target") or {}
        actor_field = record.get("actor") or {}
        if not isinstance(target, dict):
            target = {}
        if not isinstance(actor_field, dict):
            actor_field = {}

        labels = _LABELS[lang]
        badge: str | None = None
        sub_type_label = ""
        reason_code: str | None = None
        reason_extra: dict = {}
        saved_tokens_est = 0

        if event_type in REUSE_EVENT_TYPES:
            if event_type in _MOUNT_EVENT_TYPES and (
                event_type in _MOUNT_FAILURE_TYPES or _mount_failed(detail_in)
            ):
                badge = BADGE_FALSE_TRIGGER_BLOCKED
                sub_type_label = labels["blocked_reuse"]
                reason_code, reason_extra = _classify_reuse_failure(detail_in)
            else:
                badge = BADGE_REUSE_SUCCESS
                sub_type_label = labels["reuse_retrieval"]
                saved_tokens_est = saved_tokens_from_detail(
                    detail_in, self._config.tokens_per_fresh_tool
                )
        elif event_type in NEW_EVENT_TYPES:
            badge = BADGE_NEW_PRECIPITATED
            sub_type_label = labels["new"]
        elif event_type in BLOCKED_EVENT_TYPES:
            badge = BADGE_FALSE_TRIGGER_BLOCKED
            if event_type in _FILTER_EVENT_TYPES:
                sub_type_label = labels["blocked_filter"]
                reason_code, reason_extra = _classify_filter(detail_in)
            elif event_type in _SANITIZE_EVENT_TYPES:
                sub_type_label = labels["blocked_sanitize"]
                reason_code, reason_extra = _classify_sanitize(detail_in)
            elif event_type in _REUSE_FAILURE_TYPES:
                sub_type_label = labels["blocked_reuse"]
                reason_code, reason_extra = _classify_reuse_failure(detail_in)
            else:
                sub_type_label = labels["blocked_generic"]
                reason_code, reason_extra = "BLOCKED", {}
        elif event_type == "DEDUP_DECISION":
            if action == "ACTION_REUSE_INC":
                badge = BADGE_REUSE_SUCCESS
                sub_type_label = labels["reuse_dedup"]
                saved_tokens_est = saved_tokens_from_detail(
                    detail_in, self._config.tokens_per_fresh_tool
                )
            else:
                # CREATE_NEW / UPGRADE_MINOR decisions are troubleshooting
                # records; TOOL_ASSET_CREATED is the user-facing precipitation
                # entry, so skip them here to avoid duplicate items.
                return None
        if badge is None:
            return None

        tool_id = target.get("tool_id") or detail_in.get("tool_id")
        asset = self._assets.get(tool_id) if tool_id else None
        tool_name = (
            detail_in.get("tool_name")
            or detail_in.get("toolName")
            or (asset.name if asset is not None else None)
        )
        version = (
            target.get("version")
            or detail_in.get("version")
            or (asset.version if asset is not None else None)
        )
        namespace = (
            target.get("namespace")
            or detail_in.get("namespace")
            or (asset.namespace if asset is not None else None)
        )
        actor_name = (
            actor_field.get("user_id")
            or actor_field.get("name")
            or record.get("actor_name")
        )
        task_id = actor_field.get("task_id") or record.get("task_id")
        reason_message = (
            _reason_message(reason_code or "BLOCKED", reason_extra, lang)
            if badge == BADGE_FALSE_TRIGGER_BLOCKED
            else None
        )
        return ActivityStreamItem(
            audit_id=str(record.get("audit_id") or record.get("id") or ""),
            occurred_at=_parse_timestamp(record.get("timestamp")),
            badge_type=badge,
            sub_type_label=sub_type_label,
            tool_id=str(tool_id) if tool_id else None,
            tool_name=str(tool_name) if tool_name else None,
            tool_version=str(version) if version else None,
            trigger_source=ActivityTriggerSource(
                task_id=str(task_id) if task_id else None,
                actor_name=str(actor_name) if actor_name else None,
                namespace=str(namespace) if namespace else None,
            ),
            saved_tokens_est=saved_tokens_est,
            reason_message=reason_message,
        )

    def _saved_tokens(self, detail_in: dict) -> int:
        """Tokens-saved estimate for one reuse hit (explicit field or baseline)."""
        return saved_tokens_from_detail(detail_in, self._config.tokens_per_fresh_tool)


def build_activity_stream(
    records: list[dict],
    assets: list[ToolAsset] | None = None,
    *,
    limit: int | None = None,
    cursor: str | None = None,
    direction: str = "older",
    filter_type: str = "ALL",
    namespace: str | None = None,
    lang: str = "zh",
    config: ActivityStreamConfig | None = None,
    now: datetime | None = None,
    session_id: str | None = None,
) -> ActivityStreamPage:
    """Convenience wrapper around :class:`ActivityStreamBuilder`.

    :param records: audit records (already RBAC-filtered).
    :param assets: visible assets used to resolve tool names.
    :param limit: page size 1..100.
    :param cursor: opaque ``audit_id`` cursor.
    :param direction: ``newer`` or ``older``.
    :param filter_type: ``ALL``, ``REUSE_ONLY`` or ``ANOMALY_ONLY``.
    :param namespace: optional namespace filter.
    :param lang: output language (``zh`` or ``en``).
    :param config: stream tunables.
    :param now: optional clock.
    :param session_id: optional DSH session narrowing.
    :returns: one activity stream page.
    """
    return ActivityStreamBuilder(assets, config).build(
        records,
        limit=limit,
        cursor=cursor,
        direction=direction,
        filter_type=filter_type,
        namespace=namespace,
        lang=lang,
        now=now or utcnow(),
        session_id=session_id,
    )
