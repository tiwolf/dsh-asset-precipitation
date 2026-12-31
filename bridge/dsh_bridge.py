"""DSH bridge CLI: search, overview, and ingest of the local tool-asset registry.

Model-facing surface of the tool-asset precipitation pipeline: every command
prints exactly one JSON object on stdout (UTF-8, ``ensure_ascii=False``) and
exits 0; argument or infrastructure failures print
``{"ok": false, "error": {"code", "message"}}`` on stderr and exit 1.

Registry and smoke-report databases live in a persistent data directory
(``--data-dir`` > ``TAP_DATA_DIR`` > ``%LOCALAPPDATA%\\dsh-tool-asset-
precipitation`` > ``~/.local/share/...``), so registry state survives DSH
restarts. The single DSH host plugin (``integrations/tool-asset-precipitation/
dsh-bundle``) shells out to this script with one subcommand per tool call.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from core.interfaces import utcnow
from core.models import (
    AuditActor,
    AuditTarget,
    DedupAction,
    EventContext,
    EventPriority,
    ExecutionStatus,
    InvocationRecord,
    PrecipitationEvent,
    PreflightRequest,
    Protocol,
    RawPayload,
    SanitizeStatus,
    ToolExecutionTrace,
    ToolStatus,
    UserRole,
)
from dedup.exact import ExactDeduplicator
from dedup.llm_judge import OpenAiCompatibleJudge, SignatureEquivalenceJudge
from dedup.router import FunnelRouter
from dedup.semantic import SemanticDeduplicator
from dedup.structural import StructuralDeduplicator
from governance.audit import AuditWriter, SqliteAuditLog
from governance.invocation_store import SqliteInvocationStore
from governance.lifecycle import SemverUpgradePlanner
from injector.preflight import PreflightInjector
from interceptor.hooks import InterceptorConfig, TraceInterceptor
from registry.asset_store import SqliteAssetStore
from registry.hybrid_search import LocalTfIdfEmbedder
from registry.smoke_store import SqliteSmokeReportStore
from sanitizer.gate import SanitizationGate

DEFAULT_USER_ID = "dsh-user"
DEFAULT_TASK_ID = "dsh-interactive"
MAX_TOP_K = 50
MAX_RECENT = 20


class BridgeError(Exception):
    """One expected bridge failure with a stable machine-readable code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def resolve_data_dir(cli_value: str | None) -> Path:
    """Resolve the persistent registry data directory (flag > env > default)."""
    if cli_value:
        return Path(cli_value)
    env = os.environ.get("TAP_DATA_DIR")
    if env:
        return Path(env)
    local = os.environ.get("LOCALAPPDATA")
    if local:
        return Path(local) / "dsh-tool-asset-precipitation"
    try:
        return Path.home() / ".local" / "share" / "dsh-tool-asset-precipitation"
    except RuntimeError as exc:
        raise BridgeError(
            "NO_DATA_DIR",
            f"cannot determine a default data directory ({exc}); "
            "set TAP_DATA_DIR or pass --data-dir",
        ) from exc


def _asset_brief(asset) -> dict:
    """The model-facing summary fields of one stored asset."""
    return {
        "tool_id": asset.tool_id,
        "namespace": asset.namespace,
        "name": asset.name,
        "version": asset.version,
        "status": asset.status.value,
        "summary": asset.contract.summary,
        "domain": asset.classification.domain,
        "protocol": asset.classification.protocol.value,
        "owner_id": asset.owner_id,
        "hit_count": asset.metrics.hit_count,
        "invoke_count": asset.metrics.invoke_count,
        "updated_at": asset.audit_meta.updated_at.isoformat(),
    }


def _parse_json_array(raw: str | None, field: str) -> list[dict]:
    """Parse one optional JSON-array argument into a list of objects."""
    if raw is None or not raw.strip():
        return []
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise BridgeError("INVALID_JSON", f"{field} is not valid JSON: {exc}") from exc
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise BridgeError("INVALID_JSON", f"{field} must be a JSON array of objects")
    return value


@contextmanager
def _audit_file_lock(data_dir: Path):
    """Cross-process lock guarding read-chain + append on the audit log.

    The dashboard server's long-lived writer and each short-lived bridge
    process share ``audit_log.db``; serializing the read-modify-append steps
    keeps the forward hash chain linear across processes.
    """
    handle = open(data_dir / "audit_log.lock", "a+b")
    try:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        if os.name == "nt":
            import msvcrt

            while True:
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                    break
                except OSError:
                    time.sleep(0.05)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                import msvcrt

                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


def _append_audit(
    data_dir: Path,
    entries: list[tuple[str, str, str, str | None, str | None, dict, str | None]],
) -> None:
    """Persist bridge-originated audit entries to ``audit_log.db``.

    Each entry is ``(event_type, user_id, task_id, tool_id, namespace,
    detail, session_id)``. The write assembles the chain under the cross-process file
    lock so the dashboard's live view follows bridge activity in order.
    Audit persistence is Fail-Open: the registry outcome is already final
    and must not be reported as a bridge error when the log write fails.
    """
    if not entries:
        return
    try:
        with _audit_file_lock(data_dir):
            sink = SqliteAuditLog(data_dir / "audit_log.db")
            try:
                writer = AuditWriter(sink, batch_size=1)
                for (
                    event_type,
                    user_id,
                    task_id,
                    tool_id,
                    namespace,
                    detail,
                    session_id,
                ) in entries:
                    writer.append(
                        event_type,
                        AuditActor(
                            user_id=user_id or DEFAULT_USER_ID,
                            role=UserRole.MEMBER,
                            task_id=task_id or DEFAULT_TASK_ID,
                            session_id=session_id,
                        ),
                        AuditTarget(tool_id=tool_id, namespace=namespace),
                        detail,
                    )
                writer.flush(force=True)
            finally:
                sink.close()
    except Exception:
        # Activity Stream audit emission is best-effort (Fail-Open).
        return


def cmd_overview(store: SqliteAssetStore, smoke_store: SqliteSmokeReportStore,
                 data_dir: Path, args: argparse.Namespace) -> dict:
    """Registry counts by lifecycle status, smoke-report totals, recent assets."""
    assets = store.list_assets()
    by_status = Counter(asset.status.value for asset in assets)
    smoke = smoke_store.all_latest()
    recent = sorted(
        assets, key=lambda asset: asset.audit_meta.updated_at, reverse=True
    )[: args.recent]
    return {
        "ok": True,
        "command": "overview",
        "db": {"registry": str(data_dir / "registry.db"), "smoke": str(data_dir / "smoke.db")},
        "asset_total": len(assets),
        "by_status": dict(by_status),
        "smoke_reports": len(smoke),
        "smoke_passed": sum(1 for report in smoke.values() if report.passed),
        "recent": [_asset_brief(asset) for asset in recent],
    }


def cmd_search(store: SqliteAssetStore, args: argparse.Namespace,
               data_dir: Path | None = None) -> dict:
    """Hybrid preflight retrieval over the registry under the token budget.

    Uses the full ``PreflightInjector`` stack (BM25 + local TF-IDF vector tier
    fused by RRF, then reranked) with Fail-Open guards. A namespace narrows the
    request pool; a ``status`` filter is applied to the visible pool before
    ranking. The response keeps the model-facing ``results`` briefs and adds
    the compact injected schemas plus budget/latency diagnostics.
    """
    pool = store.list_assets()
    if args.namespace:
        pool = [asset for asset in pool if asset.namespace == args.namespace]
    if args.status:
        wanted = ToolStatus(args.status)
        pool = [asset for asset in pool if asset.status is wanted]
    injector = PreflightInjector(candidates=pool)
    response = injector.retrieve_and_inject(
        PreflightRequest(
            task_id=DEFAULT_TASK_ID,
            user_id=DEFAULT_USER_ID,
            prompt_intent=args.query,
            top_k=args.top_k,
        )
    )
    by_id = {asset.tool_id: asset for asset in pool}
    results = [
        _asset_brief(by_id[tool.tool_id])
        for tool in response.injected_tools
        if tool.tool_id in by_id
    ]
    if data_dir is not None:
        _append_audit(
            data_dir,
            [
                (
                    "TOOL_REUSED",
                    DEFAULT_USER_ID,
                    DEFAULT_TASK_ID,
                    tool.tool_id,
                    by_id[tool.tool_id].namespace,
                    {
                        "stage": "search",
                        "step": "retrieval",
                        "score": tool.score,
                        "rank": index + 1,
                        "query": args.query,
                    },
                    args.session_id,
                )
                for index, tool in enumerate(response.injected_tools)
                if tool.tool_id in by_id
            ],
        )
    return {
        "ok": True,
        "command": "search",
        "query": args.query,
        "top_k": args.top_k,
        "pool_size": len(pool),
        "results": results,
        "injected_tools": [tool.model_dump(mode="json") for tool in response.injected_tools],
        "total_tokens": response.total_tokens,
        "degraded": response.degraded,
        "latency_ms": response.latency_ms,
    }


def cmd_capture(data_dir: Path, args: argparse.Namespace) -> dict:
    """Feed one observed tool execution through the T1.1 trace interceptor.

    The interceptor's trigger filter decides whether the trace becomes a
    precipitation event; accepted events are appended to the persistent WAL
    (``trace_wal.jsonl``) so a later ``process`` run recovers them. Fail-Open:
    internal capture errors are reported as structured output, never raised.
    """
    try:
        protocol = Protocol(args.protocol)
        execution_status = ExecutionStatus(args.execution_status)
    except ValueError as exc:
        raise BridgeError("INVALID_ARGUMENT", str(exc)) from exc
    interceptor = TraceInterceptor(
        InterceptorConfig(wal_path=str(data_dir / "trace_wal.jsonl"))
    )
    rejections_before = interceptor.rejection_count
    alerts_before = interceptor.alert_count
    interceptor.on_tool_executed(
        ToolExecutionTrace(
            task_id=args.task_id or DEFAULT_TASK_ID,
            session_id=args.session_id,
            user_id=args.user_id or DEFAULT_USER_ID,
            tool_name=args.tool_name,
            protocol=protocol,
            code_or_config=args.code,
            observed_inputs=_parse_json_array(args.inputs, "inputs"),
            observed_outputs=_parse_json_array(args.outputs, "outputs"),
            execution_status=execution_status,
            execution_duration_ms=args.duration_ms,
            namespace_hint=args.namespace,
            is_newly_generated=bool(args.newly_generated),
            explicit_registrable=bool(args.explicit_registrable),
            same_task_invoke_count=args.invoke_count,
        )
    )
    accepted = (
        interceptor.rejection_count == rejections_before
        and interceptor.alert_count == alerts_before
    )
    out: dict = {
        "ok": True,
        "command": "capture",
        "accepted": accepted,
        "queue_depth": len(interceptor.queue),
        "rejected": interceptor.rejection_count > rejections_before,
        "reason": None,
        "alerts": interceptor.alerts[-3:],
        "wal_errors": interceptor.queue.wal_errors[-3:],
    }
    rejection = None
    if interceptor.rejections and interceptor.rejection_count > rejections_before:
        rejection = interceptor.rejections[-1]
        out["reason"] = rejection.get("reason")
    interceptor.close()
    if rejection is not None:
        _append_audit(
            data_dir,
            [
                (
                    "TOOL_CAPTURE_REJECTED",
                    args.user_id or DEFAULT_USER_ID,
                    args.task_id or DEFAULT_TASK_ID,
                    None,
                    args.namespace,
                    {
                        "stage": "capture",
                        "tool_name": args.tool_name,
                        "reason": rejection.get("reason"),
                        "execution_status": execution_status.value,
                        "invoke_count": args.invoke_count,
                        "min_invoke_count": (
                            InterceptorConfig().filter_config.min_invoke_count
                        ),
                    },
                    args.session_id,
                )
            ],
        )
    return out


def _semantic_text(asset) -> str:
    """Embedding text of one asset (same field mix as SemanticDeduplicator)."""
    return (
        f"{asset.name} {asset.contract.summary} "
        f"{' '.join(asset.classification.tags)}"
    )


def _build_judge():
    """Online OpenAI-compatible judge when configured, else offline judge.

    Online judge requires both ``TAP_JUDGE_BASE_URL`` and
    ``TAP_JUDGE_API_KEY``; ``TAP_JUDGE_MODEL`` defaults to ``deepseek-chat``.
    """
    base_url = os.environ.get("TAP_JUDGE_BASE_URL", "").strip()
    api_key = os.environ.get("TAP_JUDGE_API_KEY", "").strip()
    if base_url and api_key:
        model = os.environ.get("TAP_JUDGE_MODEL", "").strip() or "deepseek-chat"
        return OpenAiCompatibleJudge(
            base_url=base_url, api_key=api_key, model=model
        )
    return SignatureEquivalenceJudge()


def _build_dedup_router(store: SqliteAssetStore, candidate) -> FunnelRouter:
    """Fresh per-invocation funnel seeded from the persistent asset store.

    The bridge CLI is one process per ingest, so Levels 2 and 3 must be
    re-populated from stored assets before evaluating the candidate; without
    seeding, structural and semantic tiers would always see an empty registry.
    """
    stored = store.list_assets()
    structural = StructuralDeduplicator()
    for item in stored:
        sig = item.artifact.cfg_signature
        if not sig:
            continue
        try:
            structural.register_signature(item.tool_id, item.version, sig)
        except (ValueError, TypeError, KeyError):
            # Old or malformed signatures are skipped; the candidate stays safe.
            continue
    embedder = LocalTfIdfEmbedder()
    corpus_texts = [_semantic_text(item) for item in stored]
    corpus_texts.append(_semantic_text(candidate))
    embedder.fit(corpus_texts)
    semantic = SemanticDeduplicator(judge=_build_judge(), embedder=embedder)
    for item in stored:
        try:
            semantic.register(item)
        except Exception:
            # Embedding one malformed stored asset must not block ingestion.
            continue
    return FunnelRouter(
        exact=ExactDeduplicator(store=store, seed_from_store=True),
        structural=structural,
        semantic=semantic,
    )


def _governed_name(store: SqliteAssetStore, namespace: str, name: str,
                   tool_id: str) -> str | None:
    """Return a suffixed name when a different-logic same-name asset exists."""
    stored = store.list_assets()
    conflicting = [
        item for item in stored
        if item.namespace == namespace
        and item.name == name
        and item.tool_id != tool_id
    ]
    if not conflicting:
        return None
    taken = {item.name for item in stored if item.namespace == namespace}
    index = 2
    while f"{name}_v{index}" in taken:
        index += 1
    return f"{name}_v{index}"


def cmd_ingest(store: SqliteAssetStore, smoke_store: SqliteSmokeReportStore,
               data_dir: Path, args: argparse.Namespace) -> dict:
    """Run one tool artifact through gate -> dedup -> registry.

    The sanitization gate is Fail-Close: a BLOCKED/NEED_MANUAL verdict is a
    successful bridge run whose decision the caller must read. On PASS, the
    dedup funnel decides: an identical fingerprint reuses the stored asset
    and bumps usage metrics, a dependency-only change commits a minor upgrade
    through the lifecycle planner, and only otherwise ``ACTION_CREATE_NEW``
    writes a fresh 0.1.0 asset.
    """
    try:
        protocol = Protocol(args.protocol)
    except ValueError as exc:
        raise BridgeError(
            "INVALID_PROTOCOL",
            f"unknown protocol {args.protocol!r}; expected one of "
            f"{[item.value for item in Protocol]}",
        ) from exc
    try:
        execution_status = ExecutionStatus(args.execution_status)
    except ValueError as exc:
        raise BridgeError(
            "INVALID_EXECUTION_STATUS",
            f"unknown execution status {args.execution_status!r}; expected one of "
            f"{[item.value for item in ExecutionStatus]}",
        ) from exc

    event = PrecipitationEvent(
        event_id=f"evt_{uuid.uuid4().hex[:16]}",
        timestamp=utcnow(),
        priority=EventPriority.HIGH if args.explicit_registrable else EventPriority.LOW,
        context=EventContext(
            task_id=args.task_id or DEFAULT_TASK_ID,
            session_id=args.session_id,
            user_id=args.user_id or DEFAULT_USER_ID,
            namespace_hint=args.namespace,
            explicit_registrable=args.explicit_registrable,
        ),
        raw_payload=RawPayload(
            protocol=protocol,
            tool_name=args.tool_name,
            code_or_config=args.code,
            observed_inputs=_parse_json_array(args.inputs, "inputs"),
            observed_outputs=_parse_json_array(args.outputs, "outputs"),
            execution_status=execution_status,
            execution_duration_ms=args.duration_ms,
        ),
    )
    from governance.spool import DegradedEventSpool

    dead_letter = DegradedEventSpool(data_dir / "degraded_spool.jsonl")
    gate = SanitizationGate(smoke_report_store=smoke_store, dead_letter=dead_letter)
    result = gate.normalize_and_sanitize(event)
    out: dict = {
        "ok": True,
        "command": "ingest",
        "gate": result.status.value,
        "replaced_secrets": len(result.replaced_secrets),
    }
    if result.status is not SanitizeStatus.PASS or result.normalized_asset is None:
        out["block_reason"] = result.block_reason
        out["error_code"] = result.error_code
        out["dead_lettered"] = (
            result.status is SanitizeStatus.BLOCKED and gate.last_dead_letter_error is None
        )
        out["decision"] = {
            "action": "ACTION_REJECT",
            "level": None,
            "matched_tool_id": None,
            "matched_version": None,
            "reason": "sanitization gate did not pass; asset was not stored",
        }
        _append_audit(
            data_dir,
            [
                (
                    "TOOL_SANITIZE_BLOCKED",
                    args.user_id or DEFAULT_USER_ID,
                    args.task_id or DEFAULT_TASK_ID,
                    None,
                    args.namespace,
                    {
                        "stage": "ingest",
                        "tool_name": args.tool_name,
                        "block_reason": result.block_reason,
                        "error_code": result.error_code,
                        "gate_status": result.status.value,
                    },
                    args.session_id,
                )
            ],
        )
        return out

    asset = result.normalized_asset
    existing = next(
        (stored for stored in store.list_assets() if stored.tool_id == asset.tool_id), None
    )
    router = _build_dedup_router(store, asset)
    verdict = router.evaluate(asset)
    if verdict.action is DedupAction.ACTION_CREATE_NEW:
        renamed = _governed_name(
            store, asset.namespace, asset.name, asset.tool_id
        )
        if renamed is not None:
            asset = asset.model_copy(update={"name": renamed})
            verdict = verdict.model_copy(
                update={
                    "reason": (
                        f"{verdict.reason}; renamed to {renamed} to avoid "
                        "namespace name collision"
                    )
                }
            )
    if verdict.action is DedupAction.ACTION_REUSE_INC and existing is not None:
        # ExactDeduplicator already bumped hit_count through its store binding.
        store.increment_metric(asset.tool_id, "last_used_at")
        decision = {
            "action": verdict.action.value,
            "level": verdict.level,
            "matched_tool_id": verdict.matched_tool_id,
            "matched_version": existing.version,
            "reason": verdict.reason,
        }
        created = False
    elif verdict.action is DedupAction.ACTION_UPGRADE_MINOR and existing is not None:
        planner = SemverUpgradePlanner(store)
        plan = planner.commit_upgrade(existing, asset)
        asset = asset.model_copy(
            update={
                "version": plan.new_version,
                "parent_version": existing.version,
                "status": ToolStatus.DRAFT,
            }
        )
        decision = {
            "action": verdict.action.value,
            "level": verdict.level,
            "matched_tool_id": verdict.matched_tool_id,
            "matched_version": existing.version,
            "new_version": plan.new_version,
            "reason": verdict.reason,
        }
        created = True
    else:
        decision = {
            "action": verdict.action.value,
            "level": verdict.level,
            "matched_tool_id": verdict.matched_tool_id,
            "matched_version": verdict.matched_version,
            "reason": verdict.reason,
        }
        created = verdict.action is DedupAction.ACTION_CREATE_NEW
        if created:
            store.upsert_asset(asset)

    smoke: dict | None = None
    if args.smoke:
        smoke_result = gate.run_sandbox_smoke(asset)
        if smoke_result.status_after is not asset.status:
            asset.status = smoke_result.status_after
            if created:
                store.upsert_asset(asset)
        smoke = {
            "passed": smoke_result.passed,
            "status_after": smoke_result.status_after.value,
            "security_hit": smoke_result.security_hit,
            "detail": smoke_result.detail,
        }

    final = store.get_asset(asset.namespace, asset.name, asset.version) or asset
    out.update({
        "created": created,
        "existed": existing is not None,
        "decision": decision,
        "asset": _asset_brief(final),
    })
    if smoke is not None:
        out["smoke"] = smoke
    audit_entries: list[
        tuple[str, str, str, str | None, str | None, dict, str | None]
    ] = [
        (
            "DEDUP_DECISION",
            args.user_id or DEFAULT_USER_ID,
            args.task_id or DEFAULT_TASK_ID,
            final.tool_id,
            final.namespace,
            {
                "stage": "ingest",
                "tool_name": final.name,
                "version": final.version,
                "action": verdict.action.value,
                "level": verdict.level,
                "matched_tool_id": verdict.matched_tool_id,
                "reason": verdict.reason,
            },
            args.session_id,
        )
    ]
    if created:
        audit_entries.append(
            (
                "TOOL_ASSET_CREATED",
                args.user_id or DEFAULT_USER_ID,
                args.task_id or DEFAULT_TASK_ID,
                final.tool_id,
                final.namespace,
                {
                    "stage": "ingest",
                    "tool_name": final.name,
                    "version": final.version,
                    "action": verdict.action.value,
                    "level": verdict.level,
                    "protocol": final.classification.protocol.value,
                },
                args.session_id,
            )
        )
    _append_audit(data_dir, audit_entries)
    return out


def cmd_record_invocation(store: SqliteAssetStore, data_dir: Path, args) -> dict:
    """Persist one completed real tool invocation and update registry usage metrics."""
    if args.success and args.failure:
        raise BridgeError("INVALID_STATUS", "success and failure are mutually exclusive")
    if args.tokens_saved < 0:
        raise BridgeError("INVALID_TOKENS_SAVED", "tokens_saved must be >= 0")
    all_matches = [a for a in store.list_assets() if a.tool_id == args.tool_id]
    if not all_matches:
        raise BridgeError("ASSET_NOT_FOUND", f"tool_id {args.tool_id!r} not found")
    if args.namespace is not None:
        matches = [a for a in all_matches if a.namespace == args.namespace]
        if not matches:
            namespaces = ", ".join(sorted({a.namespace for a in all_matches}))
            raise BridgeError(
                "INVALID_NAMESPACE",
                f"tool_id {args.tool_id!r} belongs to namespace(s) {namespaces!r}",
            )
    else:
        matches = all_matches
    namespaces = {a.namespace for a in matches}
    if len(namespaces) > 1:
        raise BridgeError(
            "AMBIGUOUS_NAMESPACE",
            f"tool_id {args.tool_id!r} exists in multiple namespaces; pass --namespace",
        )
    latest = matches[0]
    version = args.version or latest.version
    asset = (
        latest
        if version == latest.version
        else store.get_asset(latest.namespace, latest.name, version)
    )
    if asset is None:
        raise BridgeError(
            "ASSET_NOT_FOUND",
            f"tool_id {args.tool_id!r} version {version!r} not found",
        )
    if args.timestamp:
        try:
            timestamp = datetime.fromisoformat(args.timestamp.replace("Z", "+00:00"))
        except ValueError as exc:
            raise BridgeError("INVALID_TIMESTAMP", f"invalid timestamp: {exc}") from exc
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)
    else:
        timestamp = utcnow()
    success = not args.failure
    invocation = InvocationRecord(
        tool_id=asset.tool_id,
        version=asset.version,
        namespace=asset.namespace,
        task_id=args.task_id or DEFAULT_TASK_ID,
        user_id=args.user_id or DEFAULT_USER_ID,
        session_id=args.session_id,
        success=success,
        tokens_saved=args.tokens_saved,
        timestamp=timestamp,
    )
    invocation_store = SqliteInvocationStore(data_dir / "invocations.db")
    try:
        invocation_store.record(invocation)
    finally:
        invocation_store.close()
    store.increment_metric(asset.tool_id, "invoke_count", namespace=asset.namespace)
    if success:
        store.increment_metric(asset.tool_id, "success_count", namespace=asset.namespace)
    store.increment_metric(asset.tool_id, "last_used_at", namespace=asset.namespace)
    updated = next(
        (
            a
            for a in store.list_assets()
            if a.tool_id == asset.tool_id and a.namespace == asset.namespace
        ),
        latest,
    )
    return {
        "ok": True,
        "command": "record-invocation",
        "invocation": invocation.model_dump(mode="json"),
        "asset": _asset_brief(updated),
    }


def build_parser() -> argparse.ArgumentParser:
    """Build the bridge CLI parser (one subcommand per host tool)."""
    parser = argparse.ArgumentParser(
        prog="dsh_bridge",
        description="Tool-asset registry bridge: search / overview / ingest.",
    )
    parser.add_argument("--data-dir", default=None,
                        help="Persistent registry directory (default: TAP_DATA_DIR or LOCALAPPDATA).")
    sub = parser.add_subparsers(dest="command", required=True)

    overview = sub.add_parser("overview", help="Registry counts and recent assets.")
    overview.add_argument("--recent", type=int, default=5,
                          help=f"Recent assets to list (0-{MAX_RECENT}, default 5).")

    search = sub.add_parser("search", help="BM25 search over registered assets.")
    search.add_argument("query", help="Natural-language search intent.")
    search.add_argument("--top-k", type=int, default=5,
                        help=f"Maximum results (1-{MAX_TOP_K}, default 5).")
    search.add_argument("--namespace", default=None, help="Exact namespace filter.")
    search.add_argument("--status", default=None,
                        choices=[item.value for item in ToolStatus],
                        help="Restrict to one lifecycle status.")
    search.add_argument("--session-id", default=None, help="Optional DSH session id.")

    capture = sub.add_parser("capture", help="Feed one observed tool execution through the trace interceptor.")
    capture.add_argument("--tool-name", required=True, help="Observed tool name.")
    capture.add_argument("--protocol", required=True,
                         choices=[item.value for item in Protocol], help="Observed artifact protocol.")
    capture.add_argument("--code", required=True, help="Observed code/config/command.")
    capture.add_argument("--task-id", default=None, help=f"Task id (default {DEFAULT_TASK_ID}).")
    capture.add_argument("--session-id", default=None, help="Optional DSH session id.")
    capture.add_argument("--user-id", default=None, help=f"Observing user (default {DEFAULT_USER_ID}).")
    capture.add_argument("--namespace", default=None, help="Namespace hint.")
    capture.add_argument("--execution-status", default="SUCCESS",
                         choices=[item.value for item in ExecutionStatus],
                         help="Observed execution outcome.")
    capture.add_argument("--duration-ms", type=int, default=None, help="Observed execution duration.")
    capture.add_argument("--inputs", default=None, help="JSON array of observed input objects.")
    capture.add_argument("--outputs", default=None, help="JSON array of observed output objects.")
    capture.add_argument("--invoke-count", type=int, default=1,
                         help="How many times this artifact ran in the same task.")
    capture.add_argument("--newly-generated", action="store_true", help="Artifact was just generated by the agent.")
    capture.add_argument("--explicit-registrable", action="store_true",
                         help="Mark the trace explicitly registrable.")

    ingest = sub.add_parser("ingest", help="Run one tool artifact through gate -> dedup -> registry.")
    ingest.add_argument("--tool-name", required=True, help="Tool name (<=128 chars after normalization).")
    ingest.add_argument("--protocol", required=True,
                        choices=[item.value for item in Protocol], help="Artifact protocol.")
    ingest.add_argument("--code", required=True, help="Source code or JSON config of the artifact.")
    ingest.add_argument("--namespace", default=None, help="Namespace hint (team/project style).")
    ingest.add_argument("--user-id", default=None, help=f"Owning user (default {DEFAULT_USER_ID}).")
    ingest.add_argument("--task-id", default=None, help=f"Source task id (default {DEFAULT_TASK_ID}).")
    ingest.add_argument("--session-id", default=None, help="Optional session id.")
    ingest.add_argument("--execution-status", default="SUCCESS",
                        choices=[item.value for item in ExecutionStatus],
                        help="Observed execution outcome.")
    ingest.add_argument("--duration-ms", type=int, default=None, help="Observed execution duration.")
    ingest.add_argument("--inputs", default=None, help="JSON array of observed input objects.")
    ingest.add_argument("--outputs", default=None, help="JSON array of observed output objects.")
    ingest.add_argument("--explicit-registrable", action="store_true",
                        help="Mark the event explicitly registrable (HIGH priority).")
    ingest.add_argument("--smoke", dest="smoke", action="store_true", default=True,
                        help="Run the sandbox smoke test before storing (default: on).")
    ingest.add_argument("--no-smoke", dest="smoke", action="store_false",
                         help="Skip the sandbox smoke test (assets stay Draft).")

    record = sub.add_parser(
        "record-invocation",
        help="Persist one completed real tool invocation for ROI metrics.",
    )
    record.add_argument("--tool-id", required=True, help="Executed asset tool_id.")
    record.add_argument("--version", default=None, help="Executed version (default latest).")
    record.add_argument("--task-id", default=None, help=f"Task id (default {DEFAULT_TASK_ID}).")
    record.add_argument("--session-id", default=None, help="Optional DSH session id.")
    record.add_argument("--user-id", default=None, help=f"Invoking user (default {DEFAULT_USER_ID}).")
    record.add_argument("--namespace", default=None, help="Expected namespace (validated).")
    record.add_argument("--success", action="store_true", help="Execution succeeded (default).")
    record.add_argument("--failure", action="store_true", help="Execution failed.")
    record.add_argument("--tokens-saved", type=int, default=0,
                        help="Estimated tokens saved by reuse (default 0).")
    record.add_argument("--timestamp", default=None,
                        help="Execution completion time (ISO-8601, default now).")
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entry point; returns the process exit code."""
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    args = build_parser().parse_args(argv)
    if args.command == "search":
        if not 1 <= args.top_k <= MAX_TOP_K:
            raise BridgeError("INVALID_TOP_K", f"top_k must be between 1 and {MAX_TOP_K}")
    if args.command == "overview" and not 0 <= args.recent <= MAX_RECENT:
        raise BridgeError("INVALID_RECENT", f"recent must be between 0 and {MAX_RECENT}")
    if args.command == "ingest" and args.duration_ms is not None and args.duration_ms < 0:
        raise BridgeError("INVALID_DURATION", "duration_ms must be >= 0")
    if args.command == "capture":
        if args.invoke_count < 1:
            raise BridgeError("INVALID_INVOKE_COUNT", "invoke_count must be >= 1")
        if args.duration_ms is not None and args.duration_ms < 0:
            raise BridgeError("INVALID_DURATION", "duration_ms must be >= 0")

    data_dir = resolve_data_dir(args.data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    store = SqliteAssetStore(data_dir / "registry.db")
    smoke_store = SqliteSmokeReportStore(str(data_dir / "smoke.db"))
    try:
        if args.command == "overview":
            out = cmd_overview(store, smoke_store, data_dir, args)
        elif args.command == "search":
            out = cmd_search(store, args, data_dir)
        elif args.command == "capture":
            out = cmd_capture(data_dir, args)
        elif args.command == "ingest":
            out = cmd_ingest(store, smoke_store, data_dir, args)
        else:
            out = cmd_record_invocation(store, data_dir, args)
    finally:
        store.close()
        smoke_store.close()
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except BridgeError as exc:
        print(json.dumps(
            {"ok": False, "error": {"code": exc.code, "message": exc.message}},
            ensure_ascii=False,
        ), file=sys.stderr)
        raise SystemExit(1)
    except Exception as exc:  # fail loud with a stable code; never a bare traceback
        print(json.dumps(
            {"ok": False, "error": {"code": "BRIDGE_ERROR",
                                    "message": f"{type(exc).__name__}: {exc}"}},
            ensure_ascii=False,
        ), file=sys.stderr)
        raise SystemExit(1)
