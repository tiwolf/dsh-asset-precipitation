"""T1.2 trigger-criteria filter: decides which executions become events.

Pass rule (GOAL.md / PHASE1_PROMPTS.md Session 2): an execution is captured
only when ``execution_status == SUCCESS``, the artifact exposes an independent
input/output contract, and it was invoked at least ``min_invoke_count`` times
within the same task **or** is explicitly marked ``@registrable``. Every
discard carries a structured :class:`FilterRejectReason` code.

Priority assignment (ARCHITECTURE_CONTRACTS.md §二.1): ``HIGH`` for explicitly
registrable artifacts or invoke count >= 3, ``DUPLICATE`` when the same
(task, tool, code-signature) was already seen in this process, ``LOW``
otherwise. ``LOW`` events are the first eviction victims under backpressure.
"""

from __future__ import annotations

import ast
import hashlib
import json
import threading
import uuid
from dataclasses import dataclass
from enum import Enum

from pydantic import BaseModel, Field

from core.interfaces import utcnow
from core.models import (
    EventContext,
    EventPriority,
    ExecutionStatus,
    PrecipitationEvent,
    Protocol,
    RawPayload,
    ToolExecutionTrace,
)


class FilterRejectReason(str, Enum):
    """Structured reason codes emitted for every discarded execution."""

    FILTER_NOT_SUCCESS = "FILTER_NOT_SUCCESS"
    FILTER_NO_CONTRACT = "FILTER_NO_CONTRACT"
    FILTER_PARSE_ERROR = "FILTER_PARSE_ERROR"
    FILTER_INSUFFICIENT_INVOKE_COUNT = "FILTER_INSUFFICIENT_INVOKE_COUNT"
    FILTER_DISABLED = "FILTER_DISABLED"


class FilterConfig(BaseModel):
    """Deployment-tunable knobs of the trigger filter."""

    require_success: bool = True
    require_contract: bool = True
    min_invoke_count: int = Field(default=2, ge=1)
    duplicate_invoke_threshold: int = Field(default=3, ge=2)
    honor_explicit_registrable: bool = True


@dataclass(frozen=True)
class FilterDecision:
    """Outcome of :meth:`TriggerFilter.evaluate`."""

    accepted: bool
    event: PrecipitationEvent | None
    reason: FilterRejectReason | None


def _function_has_params(node: ast.AST) -> bool:
    """True when any function definition in the tree takes caller arguments."""
    for child in ast.walk(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = child.args
            positional = list(args.posonlyargs) + list(args.args) + list(args.kwonlyargs)
            names = [a.arg for a in positional]
            if names:
                if names[0] != "self":
                    return True
                if names[1:]:
                    return True
    return False


def _contract_status(trace: ToolExecutionTrace) -> str:
    """``"ok"`` / ``"missing"`` / ``"parse_error"`` for the artifact contract."""
    if trace.protocol is Protocol.NATIVE_PYTHON:
        try:
            tree = ast.parse(trace.code_or_config)
        except SyntaxError:
            return "parse_error"
        return "ok" if _function_has_params(tree) else "missing"
    if trace.protocol is Protocol.MCP_TOOL:
        try:
            config = json.loads(trace.code_or_config)
        except (json.JSONDecodeError, ValueError):
            return "parse_error"
        if isinstance(config, dict) and ("inputSchema" in config or "input_schema" in config):
            return "ok"
        return "missing"
    if trace.protocol is Protocol.HTTP_WRAPPER:
        try:
            config = json.loads(trace.code_or_config)
        except (json.JSONDecodeError, ValueError):
            return "parse_error"
        if isinstance(config, dict) and "url" in config and "method" in config:
            return "ok"
        return "missing"
    # CLI_SCRIPT / DSL_RULE: an observed input sample is the contract evidence.
    return "ok" if trace.observed_inputs else "missing"


class TriggerFilter:
    """Stateful filter: tracks per-process signatures for DUPLICATE priority."""

    def __init__(self, config: FilterConfig | None = None) -> None:
        self._config = config or FilterConfig()
        self._seen: dict[tuple[str, str, str], int] = {}
        self._lock = threading.Lock()

    @property
    def config(self) -> FilterConfig:
        return self._config

    @staticmethod
    def signature(trace: ToolExecutionTrace) -> tuple[str, str, str]:
        digest = hashlib.sha256(trace.code_or_config.encode("utf-8")).hexdigest()
        return (trace.task_id, trace.tool_name, digest)

    def _priority(self, trace: ToolExecutionTrace, signature: tuple[str, str, str]) -> EventPriority:
        cfg = self._config
        if trace.explicit_registrable or trace.same_task_invoke_count >= cfg.duplicate_invoke_threshold:
            return EventPriority.HIGH
        with self._lock:
            if self._seen.get(signature, 0) > 0:
                return EventPriority.DUPLICATE
        return EventPriority.LOW

    def _record_signature(self, signature: tuple[str, str, str]) -> None:
        with self._lock:
            self._seen[signature] = self._seen.get(signature, 0) + 1

    def evaluate(self, trace: ToolExecutionTrace) -> FilterDecision:
        """Apply the trigger criteria and build the event when accepted.

        :param trace: observed execution record from the harness hook.
        :returns: accepted decision carrying the built event, or the
            structured reject reason. Never raises for well-formed traces.
        """
        cfg = self._config
        if cfg.require_success and trace.execution_status is not ExecutionStatus.SUCCESS:
            return FilterDecision(False, None, FilterRejectReason.FILTER_NOT_SUCCESS)

        if cfg.require_contract:
            status = _contract_status(trace)
            if status == "parse_error":
                return FilterDecision(False, None, FilterRejectReason.FILTER_PARSE_ERROR)
            if status == "missing":
                return FilterDecision(False, None, FilterRejectReason.FILTER_NO_CONTRACT)

        registrable_ok = cfg.honor_explicit_registrable and trace.explicit_registrable
        invoked_enough = trace.same_task_invoke_count >= cfg.min_invoke_count
        if not (invoked_enough or registrable_ok):
            return FilterDecision(
                False, None, FilterRejectReason.FILTER_INSUFFICIENT_INVOKE_COUNT
            )

        signature = self.signature(trace)
        priority = self._priority(trace, signature)
        self._record_signature(signature)
        event = PrecipitationEvent(
            event_id=f"evt_{uuid.uuid4().hex[:16]}",
            timestamp=utcnow(),
            priority=priority,
            context=EventContext(
                task_id=trace.task_id,
                session_id=trace.session_id,
                user_id=trace.user_id,
                namespace_hint=trace.namespace_hint,
                is_newly_generated=trace.is_newly_generated,
                explicit_registrable=trace.explicit_registrable,
                same_task_invoke_count=trace.same_task_invoke_count,
            ),
            raw_payload=RawPayload(
                protocol=trace.protocol,
                tool_name=trace.tool_name,
                code_or_config=trace.code_or_config,
                observed_inputs=list(trace.observed_inputs),
                observed_outputs=list(trace.observed_outputs),
                execution_status=trace.execution_status,
                execution_duration_ms=trace.execution_duration_ms,
            ),
        )
        return FilterDecision(True, event, None)
