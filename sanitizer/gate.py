"""Fail-Close sanitization gate orchestrating T2.1a/b + T2.2 + T2.3 + T2.4.

:meth:`SanitizationGate.normalize_and_sanitize` implements the contract of
ARCHITECTURE_CONTRACTS.md §二.2:

1. extract the contract (T2.1a; raw ``cli_script``/``dsl_rule`` scripts go
   through the T2.1b unstructured parameterizer, discarded with a reason
   code when host-bound),
2. redact secrets with the dual-engine redactor (T2.2),
3. run the static security scan plus the redaction-miss residual scan
   (T2.4a) over the final (parameterized) text,
4. assemble the normalized :class:`~core.models.ToolAsset` with the T2.3
   summary/domain/tags and the ≤400-token summary+schema red line.

**Fail-Close:** any engine exception or deadline overrun returns
``status="BLOCKED"`` with ``error_code="ERR_GATE_UNAVAILABLE"`` — the asset
must never enter the repository on a broken or stalled engine. Critical/high
static findings block with the finding rule id; medium findings route to
``NEED_MANUAL``. :meth:`SanitizationGate.run_sandbox_smoke` executes the
cached sanitized code through the T2.4b sandbox runner and maps the outcome
(``Verified`` on clean pass, ``Draft`` on timeout/crash/violation).
"""

from __future__ import annotations

import json
import time
from typing import Any

from core.interfaces import ISanitizationGate, ISmokeReportStore, utcnow
from core.models import (
    ArtifactRef,
    AuditMeta,
    EventContext,
    PrecipitationEvent,
    Protocol,
    SanitizeResult,
    SanitizeStatus,
    SmokeTestResult,
    StrictModel,
    ToolAsset,
    ToolClassification,
    ToolContract,
    ToolRuntime,
    ToolStatus,
    Visibility,
)
from dedup.structural import cfg_signature_of, endpoint_signature_of
from pydantic import ConfigDict, Field

from sanitizer.extractor import (
    UNTyped_SCHEMA,
    AssetExtractor,
    ExtractionError,
    ExtractedContract,
    normalize_source,
    sha256_hex,
)
from sanitizer.redactor import RedactConfig, RedactionResult, SecretRedactor
from sanitizer.sandbox_smoke import SandboxSmokeRunner
from sanitizer.static_gate import (
    FindingSeverity,
    SecurityFinding,
    StaticGateConfig,
    StaticSecurityGate,
)
from sanitizer.summarizer import Summarizer, classify_domain
from sanitizer.unstructured_extractor import (
    UnstructuredExtractor,
    UnstructuredResult,
)

#: Default asset version stamped on freshly precipitated drafts.
INITIAL_VERSION = "0.1.0"


class SanitizeConfig(StrictModel):
    """Tunable knobs of the Fail-Close gate (cordis.yml-overridable)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    entropy_threshold: float = Field(default=4.5, gt=0)
    min_entropy_len: int = Field(default=20, ge=8)
    residual_entropy_threshold: float = Field(default=4.0, gt=0)
    residual_min_len: int = Field(default=24, ge=8)
    gate_timeout_s: float = Field(default=5.0, gt=0)
    block_severities: tuple[FindingSeverity, ...] = (
        FindingSeverity.CRITICAL,
        FindingSeverity.HIGH,
    )
    review_severities: tuple[FindingSeverity, ...] = (FindingSeverity.MEDIUM,)


class SanitizationGate(ISanitizationGate):
    """Real Fail-Close sanitization gate (Session 3, T2.1a/T2.2/T2.4a)."""

    def __init__(
        self,
        config: SanitizeConfig | None = None,
        *,
        summarizer: Summarizer | None = None,
        unstructured: UnstructuredExtractor | None = None,
        smoke_runner: SandboxSmokeRunner | None = None,
        smoke_report_store: ISmokeReportStore | None = None,
        dead_letter: Any | None = None,
    ) -> None:
        self.config = config or SanitizeConfig()
        self.extractor = AssetExtractor()
        self.redactor = SecretRedactor(
            RedactConfig(
                entropy_threshold=self.config.entropy_threshold,
                min_entropy_len=self.config.min_entropy_len,
                residual_entropy_threshold=self.config.residual_entropy_threshold,
                residual_min_len=self.config.residual_min_len,
            )
        )
        self.static_gate = StaticSecurityGate(
            StaticGateConfig(
                block_severities=self.config.block_severities,
                review_severities=self.config.review_severities,
            )
        )
        self.summarizer = summarizer or Summarizer()
        self.unstructured = unstructured or UnstructuredExtractor()
        self.smoke_runner = smoke_runner or SandboxSmokeRunner()
        self.smoke_report_store = smoke_report_store
        #: Optional :class:`governance.spool.DegradedEventSpool`. Blocked events
        #: are appended here (metadata + payload hash only, never raw secrets).
        self.dead_letter = dead_letter
        #: Set when the best-effort dead-letter write failed (never raises).
        self.last_dead_letter_error: str | None = None
        #: Set when the best-effort smoke-report write failed (never raises).
        self.last_smoke_store_error: str | None = None
        # Sanitized code per tool_id, cached for the T2.4b smoke run.
        self._smoke_codes: dict[str, str] = {}
        # Whether the extracted contract had complete type annotations.
        self._annotations_complete: dict[str, bool] = {}

    # -- ISanitizationGate ----------------------------------------------------

    def normalize_and_sanitize(self, event: PrecipitationEvent) -> SanitizeResult:
        """Extract, redact, scan and assemble one precipitation event.

        :param event: the captured precipitation event.
        :returns: ``PASS`` with the normalized asset, ``BLOCKED`` (fail-close
            or security finding) or ``NEED_MANUAL`` (medium finding).
        """
        deadline = time.monotonic() + self.config.gate_timeout_s
        try:
            result = self._run(event, deadline)
        except ExtractionError as exc:
            result = self._blocked(f"extraction failed: {exc}")
        except TimeoutError:
            result = self._blocked(
                "sanitization engine exceeded its deadline",
                error_code="ERR_GATE_UNAVAILABLE",
            )
        except Exception as exc:  # fail-close: engine breakage never admits
            result = self._blocked(
                f"sanitization engine failure: {type(exc).__name__}",
                error_code="ERR_GATE_UNAVAILABLE",
            )
        if result.status is SanitizeStatus.BLOCKED and self.dead_letter is not None:
            self._spool_blocked(event, result)
        return result

    def _spool_blocked(self, event: PrecipitationEvent, result: SanitizeResult) -> None:
        """Record a blocked event in the degraded-event dead-letter spool."""
        payload = event.raw_payload
        context = event.context
        record = {
            "event_id": event.event_id,
            "timestamp": event.timestamp.isoformat(),
            "priority": event.priority.value,
            "task_id": context.task_id,
            "user_id": context.user_id,
            "namespace_hint": context.namespace_hint,
            "tool_name": payload.tool_name,
            "protocol": payload.protocol.value,
            "reason": result.block_reason,
            "error_code": result.error_code,
            "raw_payload": payload.code_or_config,
        }
        try:
            self.dead_letter.record(record)
        except Exception as exc:
            self.last_dead_letter_error = f"{type(exc).__name__}: {exc}"

    def run_sandbox_smoke(self, asset: ToolAsset) -> SmokeTestResult:
        """Smoke-test the cached sanitized code of one asset (T2.4b).

        :param asset: the candidate asset.
        :returns: ``Verified`` on clean pass; ``Draft`` on timeout, crash,
            schema mismatch or isolation violation (``security_hit``).
            Assets without cached code stay ``Draft`` (never faked).
        """
        code = self._smoke_codes.get(asset.tool_id)
        if code is None:
            return SmokeTestResult(
                passed=False,
                status_after=ToolStatus.DRAFT,
                detail=(
                    "no sanitized code cached for this asset; run "
                    "normalize_and_sanitize on its event first"
                ),
            )
        result = self.smoke_runner.smoke(asset, code)
        if result.passed and not self._annotations_complete.get(asset.tool_id, False):
            # Smoke passing is not enough to leave Draft when the contract's
            # type annotations are incomplete: the schema stays untyped until
            # a human completes it.
            result = result.model_copy(
                update={
                    "status_after": ToolStatus.DRAFT,
                    "detail": (
                        (result.detail or "")
                        + "; annotations incomplete, asset stays Draft pending schema completion"
                    ).strip("; "),
                }
            )
        if self.smoke_report_store is not None:
            try:
                self.smoke_report_store.record(asset.tool_id, result, version=asset.version)
            except Exception as exc:
                # Recording is best-effort: the smoke verdict is the primary
                # output and must not change when the store write fails; the
                # failure is surfaced through ``last_smoke_store_error``.
                self.last_smoke_store_error = f"{type(exc).__name__}: {exc}"
        return result

    # -- internals --------------------------------------------------------------

    def _run(self, event: PrecipitationEvent, deadline: float) -> SanitizeResult:
        """Happy-path pipeline; every exception escapes to the fail-close."""
        payload = event.raw_payload
        extracted: ExtractedContract | None
        try:
            extracted = self.extractor.extract(payload)
        except ExtractionError:
            # T2.1b: raw (non-JSON) cli_script/dsl_rule scripts are the
            # unstructured parameterizer's domain, not the JSON extractor's.
            if payload.protocol not in (Protocol.CLI_SCRIPT, Protocol.DSL_RULE):
                raise
            extracted = None
        redaction = self.redactor.redact(
            payload.code_or_config, payload.tool_name, deadline=deadline
        )
        script_text = redaction.text
        unstructured: UnstructuredResult | None = None
        if extracted is None:
            unstructured = self.unstructured.process(
                payload.model_copy(update={"code_or_config": script_text})
            )
            if unstructured.discarded:
                return self._blocked(
                    f"UNSTRUCTURED_DISCARD[{unstructured.discard_reason}]: "
                    "script is host-bound and cannot be safely parameterized"
                )
            script_text = unstructured.parameterized_script or script_text
            extracted = ExtractedContract(
                summary="",
                input_schema=unstructured.input_schema,
                output_schema=dict(UNTyped_SCHEMA),
                dependencies=[],
                annotations_complete=False,
                function_name=payload.tool_name,
            )
        findings = self.static_gate.scan(script_text, payload.protocol)
        findings.extend(self._residual_findings(script_text))
        if time.monotonic() > deadline:
            raise TimeoutError("gate deadline exceeded before asset assembly")

        block = [f for f in findings if f.severity in self.config.block_severities]
        if block:
            first = block[0]
            return self._blocked(
                f"{first.rule_id}: {first.description} @ {first.location}"
            )
        review = [f for f in findings if f.severity in self.config.review_severities]
        if review:
            first = review[0]
            return SanitizeResult(
                status=SanitizeStatus.NEED_MANUAL,
                block_reason=(
                    f"{first.rule_id}: {first.description} @ {first.location}"
                ),
            )

        asset = self._build_asset(event, extracted, redaction, script_text)
        return SanitizeResult(
            status=SanitizeStatus.PASS,
            normalized_asset=asset,
            replaced_secrets=redaction.hits,
        )

    def _residual_findings(self, text: str) -> list[SecurityFinding]:
        """Turn redaction-miss survivors into blocking findings (T2.4a)."""
        return [
            SecurityFinding(
                rule_id="SEC_SECRET_RESIDUAL",
                severity=FindingSeverity.HIGH,
                description="high-entropy literal survived redaction",
                location="code:0",
            )
            for _ in self.redactor.scan_residual(text)
        ]

    def _blocked(self, reason: str, error_code: str | None = None) -> SanitizeResult:
        """Build one fail-close BLOCKED result."""
        return SanitizeResult(
            status=SanitizeStatus.BLOCKED,
            block_reason=reason,
            error_code=error_code,
        )

    def _build_asset(
        self,
        event: PrecipitationEvent,
        extracted: ExtractedContract,
        redaction: RedactionResult,
        script_text: str,
    ) -> ToolAsset:
        """Assemble the normalized ToolAsset from extraction + redaction.

        The T2.3 summary/domain/tags come from the summarizer (LLM-opt-in,
        deterministic fallback chain); the summary+schema pair is clipped to
        the 400-token red line. The final sanitized text is cached per
        ``tool_id`` for :meth:`run_sandbox_smoke`.
        """
        context: EventContext = event.context
        payload = event.raw_payload
        try:
            normalized = normalize_source(script_text)
        except ExtractionError:
            normalized = script_text  # keep the fingerprint stable anyway
        # JSON config protocols carry their dependency list inside the config
        # text. Exclude that key from the identity hash so a dependency-only
        # change routes to ACTION_UPGRADE_MINOR via the runtime deps_hash
        # instead of looking like a brand-new tool.
        fingerprint_source = normalized
        if payload.protocol in (
            Protocol.MCP_TOOL,
            Protocol.HTTP_WRAPPER,
            Protocol.CLI_SCRIPT,
            Protocol.DSL_RULE,
        ):
            try:
                parsed_cfg = json.loads(script_text)
            except (json.JSONDecodeError, TypeError, ValueError):
                parsed_cfg = None
            if isinstance(parsed_cfg, dict) and "dependencies" in parsed_cfg:
                fingerprint_source = json.dumps(
                    {k: v for k, v in parsed_cfg.items() if k != "dependencies"},
                    sort_keys=True,
                    ensure_ascii=False,
                )
        fingerprint_payload = json.dumps(
            {
                "ast": fingerprint_source,
                "input_schema": extracted.input_schema,
                "output_schema": extracted.output_schema,
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        ast_sha = sha256_hex(fingerprint_payload)
        tool_id = f"ast_{ast_sha[:24]}"
        namespace = context.namespace_hint or "team_default/proj_default"
        now = utcnow()

        summary = extracted.summary
        if not summary:
            summarized = self.summarizer.summarize(
                tool_name=payload.tool_name,
                protocol=payload.protocol,
                code_or_config=script_text,
            )
            summary = summarized.summary
        domain = classify_domain(summary or payload.tool_name)
        contract = ToolContract(
            summary=summary,
            input_schema=extracted.input_schema,
            output_schema=extracted.output_schema,
        )
        # T2.3 red line: summary + compact schema stay <= 400 tokens.
        contract.summary, _ = self.summarizer.fit_compact(
            contract.summary,
            {"input": contract.input_schema, "output": contract.output_schema},
        )

        self._smoke_codes[tool_id] = script_text
        self._annotations_complete[tool_id] = extracted.annotations_complete
        # Protocol-aware structural signature: endpoint kinds (http_wrapper /
        # mcp_tool) carry a JSON config; everything else is Python source.
        # Unparseable input gets no signature; the Level-2 tier then routes
        # ACTION_CREATE_NEW conservatively (never guess).
        try:
            if payload.protocol in (Protocol.HTTP_WRAPPER, Protocol.MCP_TOOL):
                cfg_sig = endpoint_signature_of(script_text)
            else:
                cfg_sig = cfg_signature_of(script_text)
        except (SyntaxError, ValueError):
            cfg_sig = None
        return ToolAsset(
            tool_id=tool_id,
            namespace=namespace,
            name=(extracted.function_name or payload.tool_name)[:128],
            version=INITIAL_VERSION,
            status=ToolStatus.DRAFT,
            visibility=Visibility.TEAM,
            owner_id=context.user_id,
            maintainer_group=namespace.split("/")[0] or "team_default",
            classification=ToolClassification(
                domain=domain,
                protocol=payload.protocol,
                tags=[payload.protocol.value]
                + ([domain] if domain != "general" else []),
            ),
            contract=contract,
            runtime=ToolRuntime(
                language="python",
                dependencies=extracted.dependencies,
                required_env_vars=redaction.env_vars,
                timeout_sec=30,
            ),
            artifact=ArtifactRef(
                artifact_uri=f"local://snapshots/{tool_id}/{INITIAL_VERSION}",
                ast_sha256=ast_sha,
                cfg_signature=cfg_sig,
            ),
            audit_meta=AuditMeta(
                source_task_id=context.task_id,
                created_at=now,
                updated_at=now,
            ),
        )
