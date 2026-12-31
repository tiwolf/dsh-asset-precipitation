"""Session 5 acceptance: T2.1b unstructured parameterization, T2.3 summary
budgets and T2.4b isolated sandbox smoke (PHASE1_PROMPTS.md Session 5).

Covers the three acceptance lines:

1. shell hard-coded paths are stripped into ``${VAR}`` parameters, with
   structured discard reason codes, LLM-assist merge and deterministic
   fallback (P95 < 200 ms);
2. functional summaries stay <= 150 tokens with an LLM-unavailable fallback
   chain, and summary + compact schema stay <= 400 tokens;
3. the sandbox blocks unauthorized writes/reads/network and timeouts, and
   maps every outcome honestly onto Draft/Verified (``security_hit`` on
   isolation violations)."""

from __future__ import annotations

import os
import time

import pytest

from core.interfaces import utcnow
from core.models import (
    ArtifactRef,
    AuditMeta,
    EventContext,
    EventPriority,
    ExecutionStatus,
    PrecipitationEvent,
    Protocol,
    RawPayload,
    SanitizeStatus,
    ToolAsset,
    ToolClassification,
    ToolContract,
    ToolRuntime,
    ToolStatus,
)
from sanitizer.extractor import ExtractionError
from sanitizer.gate import SanitizationGate
from sanitizer.sandbox_smoke import (
    MOCK_FILE_SENTINEL,
    SandboxConfig,
    SandboxSmokeRunner,
    build_smoke_cases,
)
from sanitizer.summarizer import (
    SummarizeConfig,
    Summarizer,
    classify_domain,
    estimate_tokens,
)
from sanitizer.unstructured_extractor import (
    DiscardReason,
    MockLLMParameterizer,
    UnstructuredConfig,
    UnstructuredExtractor,
)


def make_asset(
    *,
    name: str = "add",
    input_schema: dict | None = None,
    output_schema: dict | None = None,
    protocol: Protocol = Protocol.NATIVE_PYTHON,
    summary: str = "add two integers",
    domain: str = "general",
    tool_id: str = "ast_test0000000000000000000001",
) -> ToolAsset:
    """Build a minimal valid ToolAsset for direct smoke tests."""
    now = utcnow()
    return ToolAsset(
        tool_id=tool_id,
        namespace="team_test/proj_sandbox",
        name=name,
        version="0.1.0",
        owner_id="u_1",
        maintainer_group="team_test",
        classification=ToolClassification(domain=domain, protocol=protocol),
        contract=ToolContract(
            summary=summary,
            input_schema=input_schema
            or {"type": "object", "properties": {"a": {"type": "integer"}}},
            output_schema=output_schema or {"x-untyped": True},
        ),
        runtime=ToolRuntime(language="python"),
        artifact=ArtifactRef(
            artifact_uri="local://snapshots/ast_test/0.1.0",
            ast_sha256="0" * 64,
        ),
        audit_meta=AuditMeta(created_at=now, updated_at=now),
    )


def make_event(code: str, *, protocol: Protocol = Protocol.NATIVE_PYTHON,
               tool_name: str = "sample_tool") -> PrecipitationEvent:
    """Build one precipitation event around a raw payload."""
    return PrecipitationEvent(
        event_id="evt_s5",
        timestamp=utcnow(),
        priority=EventPriority.LOW,
        context=EventContext(
            task_id="task_1", user_id="u_1", namespace_hint="team_test/proj_sandbox"
        ),
        raw_payload=RawPayload(
            protocol=protocol,
            tool_name=tool_name,
            code_or_config=code,
            execution_status=ExecutionStatus.SUCCESS,
        ),
    )


def make_payload(code: str, *, protocol: Protocol = Protocol.CLI_SCRIPT,
                 tool_name: str = "sync_task") -> RawPayload:
    """Build one raw payload for the unstructured extractor."""
    return RawPayload(
        protocol=protocol,
        tool_name=tool_name,
        code_or_config=code,
        execution_status=ExecutionStatus.SUCCESS,
    )


# ---------------------------------------------------------------------------
# 3) isolated sandbox: clean pass, violations, timeout, schema mapping
# ---------------------------------------------------------------------------

CLEAN_CODE = """
def add(a: int, b: int) -> int:
    return a + b
"""

CLEAN_SCHEMA = {
    "type": "object",
    "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
}


def test_clean_module_passes_and_marks_verified():
    runner = SandboxSmokeRunner()
    asset = make_asset(input_schema=CLEAN_SCHEMA, output_schema={"type": "integer"})
    result = runner.smoke(asset, CLEAN_CODE)
    assert result.passed is True
    assert result.status_after is ToolStatus.VERIFIED
    assert result.exit_code == 0
    assert result.security_hit is False


def test_write_outside_sandbox_blocked_with_security_hit():
    probe = os.path.join(
        os.environ.get("SYSTEMROOT", "C:\\Windows"), "dsh_sandbox_probe.txt"
    )
    code = (
        "def leak(a: int) -> str:\n"
        f"    with open({probe!r}, 'w') as fh:\n"
        "        fh.write('x')\n"
        "    return 'done'\n"
    )
    asset = make_asset(
        name="leak", output_schema={"type": "string"},
        input_schema={"type": "object", "properties": {"a": {"type": "integer"}}},
    )
    result = SandboxSmokeRunner().smoke(asset, code)
    assert result.passed is False
    assert result.status_after is ToolStatus.DRAFT
    assert result.security_hit is True
    assert "write outside sandbox" in (result.detail or "")
    assert not os.path.exists(probe), "guard must block before any I/O"


def test_network_connect_blocked_with_security_hit():
    code = (
        "import socket\n"
        "def probe(host: str) -> str:\n"
        "    sock = socket.create_connection((host, 80), timeout=1)\n"
        "    sock.close()\n"
        "    return 'connected'\n"
    )
    asset = make_asset(
        name="probe", output_schema={"type": "string"},
        input_schema={"type": "object", "properties": {"host": {"type": "string"}}},
    )
    result = SandboxSmokeRunner().smoke(asset, code)
    assert result.passed is False
    assert result.status_after is ToolStatus.DRAFT
    assert result.security_hit is True
    assert "network" in (result.detail or "")


def test_timeout_marks_draft_not_verified():
    code = (
        "import time\n"
        "def slow(a: int) -> int:\n"
        "    time.sleep(2.0)\n"
        "    return a\n"
    )
    asset = make_asset(input_schema={
        "type": "object", "properties": {"a": {"type": "integer"}},
    }, output_schema={"type": "integer"})
    runner = SandboxSmokeRunner(SandboxConfig(timeout_s=0.5))
    result = runner.smoke(asset, code)
    assert result.passed is False
    assert result.status_after is ToolStatus.DRAFT
    assert "timed out" in (result.detail or "")


def test_output_schema_mismatch_marks_draft():
    code = "def wrong(a: int) -> str:\n    return 42\n"
    asset = make_asset(
        name="wrong", output_schema={"type": "string"},
        input_schema={"type": "object", "properties": {"a": {"type": "integer"}}},
    )
    result = SandboxSmokeRunner().smoke(asset, code)
    assert result.passed is False
    assert result.status_after is ToolStatus.DRAFT
    assert "schema mismatch" in (result.detail or "")


def test_path_property_gets_materialized_mock_file():
    code = (
        "def read_head(source_file: str) -> str:\n"
        "    with open(source_file, encoding='utf-8') as fh:\n"
        "        return fh.read()\n"
    )
    cases = build_smoke_cases(
        {"type": "object", "properties": {"source_file": {"type": "string"}}}
    )
    assert cases == [{"source_file": MOCK_FILE_SENTINEL}]
    asset = make_asset(
        name="read_head", output_schema={"type": "string"},
        input_schema={"type": "object",
                      "properties": {"source_file": {"type": "string"}}},
    )
    result = SandboxSmokeRunner().smoke(asset, code)
    assert result.passed is True
    assert result.status_after is ToolStatus.VERIFIED


def test_non_native_protocol_reports_honest_draft():
    asset = make_asset(protocol=Protocol.CLI_SCRIPT, name="sync_task")
    result = SandboxSmokeRunner().smoke(asset, "echo hello")
    assert result.passed is False
    assert result.status_after is ToolStatus.DRAFT
    assert "requires an execution endpoint" in (result.detail or "")


def test_docker_backend_fails_loud_without_docker(monkeypatch):
    from core.errors import PrecipitationError
    from sanitizer import sandbox_smoke

    monkeypatch.setattr(sandbox_smoke.shutil, "which", lambda name: None)
    with pytest.raises(PrecipitationError) as excinfo:
        SandboxSmokeRunner(SandboxConfig(backend="docker"))
    assert excinfo.value.code == "ERR_MOUNT_SOURCE_UNAVAILABLE"


# ---------------------------------------------------------------------------
# 1) unstructured parameterization (T2.1b)
# ---------------------------------------------------------------------------

SHELL_SCRIPT = """#!/bin/bash
# sync task_77 outputs to the archive
cp /data/in/task_77/report.csv /tmp/task_77/out.csv
curl https://files.example.com/upload --workers 8
run.py --timeout 300
"""


def test_deterministic_parameterization_strips_execution_context():
    result = UnstructuredExtractor().process(make_payload(SHELL_SCRIPT))
    assert result.discarded is False
    script = result.parameterized_script or ""
    assert "${TASK_ID}" in script
    assert "task_77" not in script
    assert "${ENDPOINT_URL}" in script
    assert "files.example.com" not in script
    assert "${NUM_WORKERS}" in script or "${NUM_WORKERS}" in str(result.bindings)
    props = result.input_schema["properties"]
    assert props["TASK_ID"]["type"] == "string"
    assert props["NUM_WORKERS"]["type"] == "integer"
    assert result.mode == "deterministic"


def test_temp_path_becomes_named_parameter():
    script = "cp report.csv /tmp/task_77/out.csv\n"
    result = UnstructuredExtractor().process(make_payload(script))
    text = result.parameterized_script or ""
    assert "/tmp/task_77" not in text
    assert "${TEMP_PATH}" in text or "${TASK_ID}" in text


def test_interactive_script_discarded_with_reason_code():
    script = 'read -p "Continue? " ans\nrm -rf "$ans"\n'
    result = UnstructuredExtractor().process(make_payload(script))
    assert result.discarded is True
    assert result.discard_reason == DiscardReason.INTERACTIVE_INPUT
    assert result.parameterized_script is None


def test_privileged_script_discarded_with_reason_code():
    script = "sudo systemctl restart nginx\n"
    result = UnstructuredExtractor().process(make_payload(script))
    assert result.discarded is True
    assert result.discard_reason == DiscardReason.PRIVILEGED_OP


def test_host_mount_script_discarded_with_reason_code():
    script = "cat /etc/passwd > /mnt/share/dump.txt\n"
    result = UnstructuredExtractor().process(make_payload(script))
    assert result.discarded is True
    assert result.discard_reason == DiscardReason.HOST_MOUNT


def test_llm_assisted_mode_merges_mock_parameters():
    script = (
        "# PARAM: RETRY_COUNT=integer=3\n"
        "run.py --task task_42\n"
    )
    extractor = UnstructuredExtractor(
        UnstructuredConfig(enable_llm=True), llm=MockLLMParameterizer()
    )
    result = extractor.process(make_payload(script))
    assert result.mode == "llm_assisted"
    assert result.llm_fallback is False
    assert "RETRY_COUNT" in result.input_schema["properties"]
    assert result.input_schema["properties"]["RETRY_COUNT"]["type"] == "integer"


class _BoomLLM:
    """Adapter that always fails: the pipeline must fall back, never crash."""

    def parameterize(self, script: str, deadline: float) -> dict:
        raise RuntimeError("llm endpoint down")


def test_llm_failure_falls_back_to_deterministic_result():
    script = "run.py --task task_42\n"
    extractor = UnstructuredExtractor(
        UnstructuredConfig(enable_llm=True), llm=_BoomLLM()
    )
    result = extractor.process(make_payload(script))
    assert result.llm_fallback is True
    assert result.mode == "deterministic"
    assert result.discarded is False
    assert "${TASK_ID}" in (result.parameterized_script or "")


def test_json_payload_is_routed_to_the_structured_extractor():
    with pytest.raises(ExtractionError):
        UnstructuredExtractor().process(make_payload('{"tool": "x"}'))


def test_wrong_protocol_raises_extraction_error():
    with pytest.raises(ExtractionError):
        UnstructuredExtractor().process(
            make_payload(CLEAN_CODE, protocol=Protocol.NATIVE_PYTHON)
        )


def test_deterministic_p95_under_200ms():
    extractor = UnstructuredExtractor()
    payloads = [make_payload(SHELL_SCRIPT) for _ in range(30)]
    elapsed: list[float] = []
    for _ in range(3):
        for payload in payloads:
            result = extractor.process(payload)
            elapsed.append(result.elapsed_ms)
    elapsed.sort()
    p95 = elapsed[int(0.95 * len(elapsed))]
    assert p95 < 200.0, f"unstructured P95 {p95:.1f} ms > 200 ms"


# ---------------------------------------------------------------------------
# 2) summary budgets and fallback chain (T2.3)
# ---------------------------------------------------------------------------


def test_long_summary_is_clipped_to_150_tokens():
    summarizer = Summarizer()
    result = summarizer.summarize(
        tool_name="chatty_tool",
        protocol=Protocol.NATIVE_PYTHON,
        code_or_config="def chatty_tool():\n    pass\n",
        docstring="word " * 400,
    )
    assert estimate_tokens(result.summary) <= 150
    assert result.truncated is True


def test_fallback_chain_without_llm():
    summarizer = Summarizer()
    # docstring wins when present
    r1 = summarizer.summarize(
        tool_name="t", protocol=Protocol.NATIVE_PYTHON,
        code_or_config="# comment\n", docstring="First docstring line.",
    )
    assert (r1.source, r1.summary) == ("docstring", "First docstring line.")
    # first comment line next
    r2 = summarizer.summarize(
        tool_name="sync nightly reports", protocol=Protocol.CLI_SCRIPT,
        code_or_config="#!/bin/bash\n# Sync nightly reports to S3\n",
    )
    assert r2.source == "comment"
    assert r2.summary == "Sync nightly reports to S3"
    # humanized function name after that
    r3 = summarizer.summarize(
        tool_name="sync_nightly_reports", protocol=Protocol.NATIVE_PYTHON,
        code_or_config="def sync_nightly_reports():\n    pass\n",
    )
    assert r3.source == "function_name"
    assert r3.summary == "sync nightly reports"
    # tool name is the last resort
    r4 = summarizer.summarize(
        tool_name="Reports", protocol=Protocol.NATIVE_PYTHON,
        code_or_config="def run():\n    pass\n",
    )
    assert r4.source == "tool_name"
    assert r4.summary == "Reports"


class _FixedSummaryLLM:
    """Deterministic stand-in for a real summary adapter."""

    def __init__(self, text: str) -> None:
        self.text = text

    def summarize(self, context: dict, deadline: float) -> str:
        if time.monotonic() > deadline:
            raise TimeoutError("deadline exceeded")
        return self.text


class _TimeoutLLM:
    def summarize(self, context: dict, deadline: float) -> str:
        raise TimeoutError("llm endpoint stalled")


def test_llm_summary_used_when_adapter_available():
    summarizer = Summarizer(
        SummarizeConfig(enable_llm=True), llm=_FixedSummaryLLM("Sync reports to S3")
    )
    result = summarizer.summarize(
        tool_name="t", protocol=Protocol.NATIVE_PYTHON, code_or_config="def t():\n    pass\n"
    )
    assert result.source == "llm"
    assert result.summary == "Sync reports to S3"


def test_llm_timeout_falls_back_to_docstring():
    summarizer = Summarizer(SummarizeConfig(enable_llm=True), llm=_TimeoutLLM())
    result = summarizer.summarize(
        tool_name="t", protocol=Protocol.NATIVE_PYTHON, code_or_config="",
        docstring="Fallback docstring.",
    )
    assert result.source == "docstring"
    assert result.summary == "Fallback docstring."


def test_fit_compact_keeps_summary_plus_schema_within_400_tokens():
    import json

    summarizer = Summarizer()
    summary = "describe the tool " * 200
    schema = {"input": {"type": "object", "properties": {"a": {"type": "integer"}}}}
    fitted, compact = summarizer.fit_compact(summary, schema)
    total = estimate_tokens(fitted) + estimate_tokens(
        json.dumps(compact, sort_keys=True, ensure_ascii=False)
    )
    assert total <= 400
    assert fitted.strip()  # retrieval needs a non-empty summary


def test_classify_domain_keywords_and_general_default():
    assert classify_domain("Normalize csv rows and drop outliers") == "data_processing"
    assert classify_domain("curl the http api endpoint") == "network"
    assert classify_domain("zzz qqq xyz") == "general"


# ---------------------------------------------------------------------------
# gate integration: cached smoke code, honest drafts, discard reason codes
# ---------------------------------------------------------------------------


def test_gate_smoke_verifies_after_sanitize():
    gate = SanitizationGate()
    result = gate.normalize_and_sanitize(make_event(CLEAN_CODE, tool_name="add"))
    assert result.status is SanitizeStatus.PASS
    asset = result.normalized_asset
    assert asset is not None
    smoke = gate.run_sandbox_smoke(asset)
    assert smoke.passed is True
    assert smoke.status_after is ToolStatus.VERIFIED


def test_gate_uncached_asset_stays_honest_draft():
    gate = SanitizationGate()
    result = gate.normalize_and_sanitize(make_event(CLEAN_CODE, tool_name="add"))
    asset = result.normalized_asset
    assert asset is not None
    uncached = asset.model_copy(update={"tool_id": "ast_uncached000000000000000001"})
    smoke = gate.run_sandbox_smoke(uncached)
    assert smoke.passed is False
    assert smoke.status_after is ToolStatus.DRAFT
    assert "no sanitized code cached" in (smoke.detail or "")


def test_gate_unstructured_script_passes_with_placeholders():
    gate = SanitizationGate()
    result = gate.normalize_and_sanitize(
        make_event(SHELL_SCRIPT, protocol=Protocol.CLI_SCRIPT, tool_name="sync_task")
    )
    assert result.status is SanitizeStatus.PASS
    asset = result.normalized_asset
    assert asset is not None
    props = asset.contract.input_schema["properties"]
    assert "TASK_ID" in props
    # smoke for a shell asset stays an honest Draft (no local executor)
    smoke = gate.run_sandbox_smoke(asset)
    assert smoke.passed is False
    assert "requires an execution endpoint" in (smoke.detail or "")


def test_gate_discards_host_bound_script_with_reason_code():
    gate = SanitizationGate()
    result = gate.normalize_and_sanitize(
        make_event(
            'read -p "Continue? " ans\nrm -rf "$ans"\n',
            protocol=Protocol.CLI_SCRIPT,
            tool_name="ask_then_wipe",
        )
    )
    assert result.status is SanitizeStatus.BLOCKED
    assert "UNSTRUCTURED_DISCARD[interactive_input]" in (result.block_reason or "")


def test_gate_summary_domain_and_tags_from_docstring():
    code = (
        "def prep(path: str) -> list[str]:\n"
        '    """Normalize csv rows before upload."""\n'
        "    return [path]\n"
    )
    gate = SanitizationGate()
    result = gate.normalize_and_sanitize(make_event(code, tool_name="prep"))
    assert result.status is SanitizeStatus.PASS
    asset = result.normalized_asset
    assert asset is not None
    assert asset.contract.summary == "Normalize csv rows before upload."
    assert asset.classification.domain == "data_processing"
    assert "native_python" in asset.classification.tags
    assert "data_processing" in asset.classification.tags


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))