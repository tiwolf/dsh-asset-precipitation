"""End-to-end tests for the ``dsh_bridge`` CLI (product ingress path).

The bridge is the command-line surface that actually drives tool-asset
precipitation (``capture`` / ``ingest``), retrieval (``search``),
visibility (``overview``), and the persistent data directory. These tests
exercise every subcommand, the success and rejection paths of capture,
gate blocking and dead-lettering, idempotent re-ingestion, version upgrade
on dependency drift, namespace-collision renaming, candidate-merge
non-persistence, argument validation, and the real process exit-code/JSON
stream contract.

Tests drive ``main(argv)`` in-process through a stdout/stderr stand-in that
implements ``reconfigure`` (the real entry point reconfigures both streams to
UTF-8), and use real subprocesses only for the process contract tests.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from bridge import dsh_bridge
from bridge.dsh_bridge import BridgeError, main, resolve_data_dir
from registry.asset_store import SqliteAssetStore

BRIDGE = PLUGIN_ROOT / "bridge" / "dsh_bridge.py"
NS = "team_demo/proj_demo"

TOOL_CODE = (
    "def normalize_phone_cn(phone: str) -> str:\n"
    "    '''Normalize a mainland China mobile phone number.'''\n"
    "    digits = ''.join(ch for ch in phone if ch.isdigit())\n"
    "    return digits[-11:]\n"
)

SECOND_TOOL_CODE = (
    "def summarize_order(order_id: str, total: int) -> str:\n"
    "    '''Render a one-line order summary.'''\n"
    "    return f'{order_id}: {total}'\n"
)

LEAKY_CODE = (
    "def fetch_api_key() -> str:\n"
    "    '''Return the configured API key.'''\n"
    "    api_key = 'sk-live-SECRETLEAK1234567890abc'\n"
    "    return api_key\n"
)

UNSAFE_CODE = (
    "import os\n"
    "def wipe_tree(path: str) -> str:\n"
    "    '''Delete a directory tree.'''\n"
    "    os.system('rm -rf /')\n"
    "    return path\n"
)

LEAK_SECRET = "sk-live-SECRETLEAK1234567890abc"


def _mcp_config(*, dependencies: list[str], name: str = "weather_lookup") -> str:
    return json.dumps(
        {
            "name": name,
            "description": "Query the weather service",
            "inputSchema": {
                "type": "object",
                "properties": {"city": {"type": "string"}},
            },
            "outputSchema": {
                "type": "object",
                "properties": {"temp": {"type": "number"}},
            },
            "url": "https://api.example.com/weather",
            "method": "GET",
            "dependencies": dependencies,
        }
    )


class _Stream:
    """Minimal text stream stand-in understood by the bridge entry point."""

    def __init__(self) -> None:
        self.parts: list[str] = []

    def write(self, text: str) -> int:
        self.parts.append(text)
        return len(text)

    def flush(self) -> None:
        return None

    def reconfigure(self, **kwargs: object) -> None:
        return None

    @property
    def text(self) -> str:
        return "".join(self.parts)


def run_cli(monkeypatch, data_dir: Path, *argv: str) -> tuple[int, dict]:
    """Run ``main`` with a private data dir and parse its single JSON object."""
    out = _Stream()
    err = _Stream()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    rc = main(["--data-dir", str(data_dir), *argv])
    assert err.text == ""
    return rc, json.loads(out.text)


def ingest_native(monkeypatch, data_dir: Path, *extra: str) -> dict:
    _, out = run_cli(
        monkeypatch,
        data_dir,
        "ingest",
        "--tool-name",
        "normalize_phone_cn",
        "--protocol",
        "native_python",
        "--code",
        TOOL_CODE,
        "--namespace",
        NS,
        *extra,
    )
    return out


def read_payloads(data_dir: Path) -> list[dict]:
    con = sqlite3.connect(data_dir / "registry.db")
    try:
        rows = con.execute("SELECT payload FROM assets ORDER BY rowid").fetchall()
    finally:
        con.close()
    return [json.loads(row[0]) for row in rows]


# ---------------------------------------------------------------------------
# ingest: normal precipitation, redaction, gate blocking
# ---------------------------------------------------------------------------


def test_ingest_creates_verified_asset_and_smoke_record(monkeypatch, tmp_path):
    rc, out = run_cli(
        monkeypatch,
        tmp_path,
        "ingest",
        "--tool-name",
        "normalize_phone_cn",
        "--protocol",
        "native_python",
        "--code",
        TOOL_CODE,
        "--namespace",
        NS,
    )
    assert rc == 0
    assert out["ok"] is True
    assert out["command"] == "ingest"
    assert out["gate"] == "PASS"
    assert out["replaced_secrets"] == 0
    assert out["created"] is True
    assert out["existed"] is False
    assert out["decision"]["action"] == "ACTION_CREATE_NEW"
    asset = out["asset"]
    assert asset["tool_id"].startswith("ast_")
    assert asset["namespace"] == NS
    assert asset["name"] == "normalize_phone_cn"
    assert asset["version"] == "0.1.0"
    assert asset["status"] == "Verified"
    assert asset["protocol"] == "native_python"
    assert asset["owner_id"] == "dsh-user"
    assert asset["summary"] == "Normalize a mainland China mobile phone number."
    assert out["smoke"]["passed"] is True
    assert out["smoke"]["status_after"] == "Verified"
    assert out["smoke"]["security_hit"] is False

    store = SqliteAssetStore(tmp_path / "registry.db")
    try:
        stored = store.get_asset(NS, "normalize_phone_cn", "0.1.0")
        assert stored is not None
        assert stored.tool_id == asset["tool_id"]
        assert stored.status.value == "Verified"
        assert stored.contract.input_schema["properties"]["phone"] == {
            "type": "string"
        }
    finally:
        store.close()


def test_ingest_identical_code_is_idempotent_reuse(monkeypatch, tmp_path):
    first = ingest_native(monkeypatch, tmp_path)
    second = ingest_native(monkeypatch, tmp_path)
    third = ingest_native(monkeypatch, tmp_path)

    assert first["created"] is True
    assert second["created"] is False
    assert second["existed"] is True
    assert second["decision"]["action"] == "ACTION_REUSE_INC"
    assert second["decision"]["level"] == 1
    assert second["decision"]["matched_tool_id"] == first["asset"]["tool_id"]
    assert second["decision"]["matched_version"] == "0.1.0"
    assert second["asset"]["tool_id"] == first["asset"]["tool_id"]
    assert second["asset"]["version"] == "0.1.0"
    assert second["asset"]["hit_count"] == 1
    assert third["asset"]["hit_count"] == 2

    _, overview = run_cli(monkeypatch, tmp_path, "overview")
    assert overview["asset_total"] == 1
    assert overview["by_status"] == {"Verified": 1}
    assert len(read_payloads(tmp_path)) == 1


def test_ingest_redacts_secret_and_never_persists_plaintext(monkeypatch, tmp_path):
    _, first = run_cli(
        monkeypatch,
        tmp_path,
        "ingest",
        "--tool-name",
        "fetch_api_key",
        "--protocol",
        "native_python",
        "--code",
        LEAKY_CODE,
        "--namespace",
        NS,
    )
    assert first["gate"] == "PASS"
    assert first["replaced_secrets"] >= 1
    assert first["created"] is True

    payloads = read_payloads(tmp_path)
    assert len(payloads) == 1
    serialized = json.dumps(payloads, ensure_ascii=False)
    assert LEAK_SECRET not in serialized
    assert first["asset"]["name"] == "fetch_api_key"

    _, second = run_cli(
        monkeypatch,
        tmp_path,
        "ingest",
        "--tool-name",
        "fetch_api_key",
        "--protocol",
        "native_python",
        "--code",
        LEAKY_CODE,
        "--namespace",
        NS,
    )
    assert second["created"] is False
    assert second["decision"]["action"] == "ACTION_REUSE_INC"
    assert second["replaced_secrets"] >= 1
    assert second["asset"]["hit_count"] == 1


def test_ingest_blocked_script_is_rejected_dead_lettered_and_not_stored(
    monkeypatch, tmp_path
):
    _, out = run_cli(
        monkeypatch,
        tmp_path,
        "ingest",
        "--tool-name",
        "wipe_tree",
        "--protocol",
        "native_python",
        "--code",
        UNSAFE_CODE,
        "--namespace",
        NS,
    )
    assert out["ok"] is True
    assert out["gate"] == "BLOCKED"
    assert out["dead_lettered"] is True
    assert "SEC_RM_RF" in out["block_reason"]
    assert out["decision"]["action"] == "ACTION_REJECT"
    assert out["decision"]["level"] is None
    assert "created" not in out
    assert "asset" not in out

    _, overview = run_cli(monkeypatch, tmp_path, "overview")
    assert overview["asset_total"] == 0
    assert overview["smoke_reports"] == 0

    spool = tmp_path / "degraded_spool.jsonl"
    assert spool.exists()
    lines = spool.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["event_id"].startswith("evt_")
    assert record["priority"] == "LOW"
    assert record["tool_name"] == "wipe_tree"
    assert record["protocol"] == "native_python"
    assert len(record["payload_sha256"]) == 64
    # The dead letter keeps provenance hashes/metadata, never the raw source.
    assert "import os" not in lines[0]
    assert "os.system" not in lines[0]


def test_ingest_blocked_script_is_still_blocked_when_smoke_disabled(
    monkeypatch, tmp_path
):
    _, out = run_cli(
        monkeypatch,
        tmp_path,
        "ingest",
        "--tool-name",
        "wipe_tree",
        "--protocol",
        "native_python",
        "--code",
        UNSAFE_CODE,
        "--no-smoke",
    )
    assert out["gate"] == "BLOCKED"
    assert out["dead_lettered"] is True
    assert out["decision"]["action"] == "ACTION_REJECT"
    _, overview = run_cli(monkeypatch, tmp_path, "overview")
    assert overview["asset_total"] == 0


def test_ingest_no_smoke_skips_verification_and_keeps_draft(monkeypatch, tmp_path):
    out = ingest_native(monkeypatch, tmp_path, "--no-smoke")
    assert out["gate"] == "PASS"
    assert out["created"] is True
    assert out["asset"]["status"] == "Draft"
    assert "smoke" not in out

    _, overview = run_cli(monkeypatch, tmp_path, "overview")
    assert overview["asset_total"] == 1
    assert overview["by_status"] == {"Draft": 1}
    assert overview["smoke_reports"] == 0
    assert overview["smoke_passed"] == 0


def test_ingest_mcp_tool_stays_draft_when_offline_smoke_unsupported(
    monkeypatch, tmp_path
):
    _, out = run_cli(
        monkeypatch,
        tmp_path,
        "ingest",
        "--tool-name",
        "weather_lookup",
        "--protocol",
        "mcp_tool",
        "--code",
        _mcp_config(dependencies=["a"]),
        "--namespace",
        NS,
    )
    assert out["gate"] == "PASS"
    assert out["created"] is True
    assert out["asset"]["protocol"] == "mcp_tool"
    assert out["asset"]["status"] == "Draft"
    assert out["smoke"]["passed"] is False
    assert out["smoke"]["status_after"] == "Draft"
    assert "offline smoke not supported" in out["smoke"]["detail"]


def test_ingest_mcp_tool_identical_config_reuses_same_version(monkeypatch, tmp_path):
    cfg = _mcp_config(dependencies=["a"])
    argv = (
        "ingest",
        "--tool-name",
        "weather_lookup",
        "--protocol",
        "mcp_tool",
        "--code",
        cfg,
        "--namespace",
        NS,
    )
    _, first = run_cli(monkeypatch, tmp_path, *argv)
    _, second = run_cli(monkeypatch, tmp_path, *argv)
    assert first["created"] is True
    assert second["created"] is False
    assert second["existed"] is True
    assert second["decision"]["action"] == "ACTION_REUSE_INC"
    assert second["decision"]["matched_version"] == "0.1.0"
    assert second["asset"]["version"] == "0.1.0"
    assert second["asset"]["hit_count"] == 1


def test_ingest_dependency_change_upgrades_to_next_version(monkeypatch, tmp_path):
    _, first = run_cli(
        monkeypatch,
        tmp_path,
        "ingest",
        "--tool-name",
        "weather_lookup",
        "--protocol",
        "mcp_tool",
        "--code",
        _mcp_config(dependencies=["a"]),
        "--namespace",
        NS,
    )
    _, second = run_cli(
        monkeypatch,
        tmp_path,
        "ingest",
        "--tool-name",
        "weather_lookup",
        "--protocol",
        "mcp_tool",
        "--code",
        _mcp_config(dependencies=["a", "b"]),
        "--namespace",
        NS,
    )
    assert first["asset"]["version"] == "0.1.0"
    assert second["gate"] == "PASS"
    assert second["created"] is True
    assert second["existed"] is True
    assert second["decision"]["action"] == "ACTION_UPGRADE_MINOR"
    assert second["decision"]["level"] == 1
    assert second["decision"]["matched_tool_id"] == first["asset"]["tool_id"]
    assert second["decision"]["matched_version"] == "0.1.0"
    assert second["decision"]["new_version"] == "0.1.1"
    assert second["asset"]["tool_id"] == first["asset"]["tool_id"]
    assert second["asset"]["version"] == "0.1.1"
    assert second["asset"]["status"] == "Draft"

    store = SqliteAssetStore(tmp_path / "registry.db")
    try:
        old = store.get_asset(NS, "weather_lookup", "0.1.0")
        new = store.get_asset(NS, "weather_lookup", "0.1.1")
        assert old is not None and new is not None
        assert new.parent_version == "0.1.0"
        latest = store.list_assets()
        assert len(latest) == 1
        assert latest[0].version == "0.1.1"
    finally:
        store.close()


def test_ingest_namespace_collision_renames_successive_tools(monkeypatch, tmp_path):
    code_v1 = (
        "def transform(x: int) -> int:\n"
        "    '''Double a number.'''\n"
        "    return x * 2\n"
    )
    code_v2 = (
        "def transform(items: list) -> dict:\n"
        "    '''Summarize a list of strings.'''\n"
        "    return {'count': len(items), 'joined': '-'.join(str(i) for i in items)}\n"
    )
    code_v3 = (
        "def transform(text: str, sep: str = ',') -> list:\n"
        "    '''Split a text into fields.'''\n"
        "    return [part.strip() for part in text.split(sep)]\n"
    )
    names = []
    for code in (code_v1, code_v2, code_v3):
        _, out = run_cli(
            monkeypatch,
            tmp_path,
            "ingest",
            "--tool-name",
            "transform",
            "--protocol",
            "native_python",
            "--code",
            code,
            "--namespace",
            NS,
        )
        assert out["created"] is True
        assert out["decision"]["action"] == "ACTION_CREATE_NEW"
        names.append(out["asset"]["name"])
        if len(names) > 1:
            assert "renamed to" in out["decision"]["reason"]
    assert names == ["transform", "transform_v2", "transform_v3"]
    _, overview = run_cli(monkeypatch, tmp_path, "overview", "--recent", "20")
    assert overview["asset_total"] == 3
    assert {item["name"] for item in overview["recent"]} == set(names)


def test_ingest_structural_lookalike_is_candidate_merge_not_stored(
    monkeypatch, tmp_path
):
    code_a = (
        "def transform(text: str, sep: str = ',') -> list:\n"
        "    '''Split a text into fields.'''\n"
        "    return [part.strip() for part in text.split(sep)]\n"
    )
    code_b = (
        "def export_invoice_csv(items: list, delimiter: str = ',') -> str:\n"
        "    '''Export invoice records as CSV text.'''\n"
        "    return delimiter.join(str(i) for i in items)\n"
    )
    _, first = run_cli(
        monkeypatch,
        tmp_path,
        "ingest",
        "--tool-name",
        "transform",
        "--protocol",
        "native_python",
        "--code",
        code_a,
        "--namespace",
        NS,
    )
    _, second = run_cli(
        monkeypatch,
        tmp_path,
        "ingest",
        "--tool-name",
        "export_invoice_csv",
        "--protocol",
        "native_python",
        "--code",
        code_b,
        "--namespace",
        NS,
    )
    assert first["created"] is True
    assert second["created"] is False
    assert second["existed"] is False
    assert second["decision"]["action"] == "ACTION_CANDIDATE_MERGE"
    assert second["decision"]["level"] == 2
    assert second["decision"]["matched_tool_id"] == first["asset"]["tool_id"]
    assert "structural score" in second["decision"]["reason"]

    _, overview = run_cli(monkeypatch, tmp_path, "overview")
    assert overview["asset_total"] == 1
    payloads = read_payloads(tmp_path)
    assert [p["name"] for p in payloads] == ["transform"]


def test_ingest_honors_owner_and_default_namespace(monkeypatch, tmp_path):
    _, out = run_cli(
        monkeypatch,
        tmp_path,
        "ingest",
        "--tool-name",
        "normalize_phone_cn",
        "--protocol",
        "native_python",
        "--code",
        TOOL_CODE,
        "--user-id",
        "alice",
        "--task-id",
        "task_123",
        "--namespace",
        "",
    )
    assert out["asset"]["owner_id"] == "alice"
    assert out["asset"]["namespace"] == "team_default/proj_default"
    payloads = read_payloads(tmp_path)
    assert payloads[0]["audit_meta"]["source_task_id"] == "task_123"


# ---------------------------------------------------------------------------
# capture: trigger filter outcomes through the CLI
# ---------------------------------------------------------------------------


def test_capture_rejects_below_invoke_threshold_and_accepts_at_threshold(
    monkeypatch, tmp_path
):
    base = (
        "capture",
        "--tool-name",
        "normalize_phone_cn",
        "--protocol",
        "native_python",
        "--code",
        TOOL_CODE,
    )
    _, rejected = run_cli(monkeypatch, tmp_path, *base, "--invoke-count", "1")
    assert rejected["ok"] is True
    assert rejected["accepted"] is False
    assert rejected["rejected"] is True
    assert rejected["reason"] == "FILTER_INSUFFICIENT_INVOKE_COUNT"
    assert rejected["queue_depth"] == 0
    assert rejected["alerts"] == []

    _, accepted = run_cli(monkeypatch, tmp_path, *base, "--invoke-count", "2")
    assert accepted["accepted"] is True
    assert accepted["rejected"] is False
    assert accepted["reason"] is None
    assert accepted["queue_depth"] == 1
    assert accepted["alerts"] == []
    assert (tmp_path / "trace_wal.jsonl").exists()


def test_capture_accepts_single_invoke_when_explicitly_registrable(
    monkeypatch, tmp_path
):
    _, out = run_cli(
        monkeypatch,
        tmp_path,
        "capture",
        "--tool-name",
        "normalize_phone_cn",
        "--protocol",
        "native_python",
        "--code",
        TOOL_CODE,
        "--explicit-registrable",
    )
    assert out["accepted"] is True
    assert out["queue_depth"] == 1


def test_capture_rejects_non_success_execution_status(monkeypatch, tmp_path):
    _, out = run_cli(
        monkeypatch,
        tmp_path,
        "capture",
        "--tool-name",
        "normalize_phone_cn",
        "--protocol",
        "native_python",
        "--code",
        TOOL_CODE,
        "--execution-status",
        "FAILURE",
        "--invoke-count",
        "3",
        "--explicit-registrable",
    )
    assert out["accepted"] is False
    assert out["rejected"] is True
    assert out["reason"] == "FILTER_NOT_SUCCESS"


@pytest.mark.parametrize(
    ("code", "expected_reason"),
    [
        ("print('hello')\n", "FILTER_NO_CONTRACT"),
        ("def broken(:\n    pass\n", "FILTER_PARSE_ERROR"),
    ],
)
def test_capture_rejects_contract_and_parse_failures(
    monkeypatch, tmp_path, code, expected_reason
):
    _, out = run_cli(
        monkeypatch,
        tmp_path,
        "capture",
        "--tool-name",
        "bad_tool",
        "--protocol",
        "native_python",
        "--code",
        code,
        "--invoke-count",
        "5",
    )
    assert out["accepted"] is False
    assert out["reason"] == expected_reason
    assert out["queue_depth"] == 0


def test_capture_accepts_valid_observed_io_arrays(monkeypatch, tmp_path):
    _, out = run_cli(
        monkeypatch,
        tmp_path,
        "capture",
        "--tool-name",
        "normalize_phone_cn",
        "--protocol",
        "native_python",
        "--code",
        TOOL_CODE,
        "--invoke-count",
        "2",
        "--inputs",
        json.dumps([{"phone": "138-0000-0000"}]),
        "--outputs",
        json.dumps([{"result": "13800000000"}]),
        "--duration-ms",
        "12",
    )
    assert out["accepted"] is True
    assert out["alerts"] == []


# ---------------------------------------------------------------------------
# argument validation: BridgeError codes and argparse rejections
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("top_k", ["0", "51", "-3"])
def test_search_rejects_out_of_range_top_k(monkeypatch, tmp_path, top_k):
    with pytest.raises(BridgeError) as excinfo:
        run_cli(monkeypatch, tmp_path, "search", "anything", "--top-k", top_k)
    assert excinfo.value.code == "INVALID_TOP_K"
    assert "between 1 and 50" in excinfo.value.message


def test_overview_rejects_recent_above_max(monkeypatch, tmp_path):
    with pytest.raises(BridgeError) as excinfo:
        run_cli(monkeypatch, tmp_path, "overview", "--recent", "21")
    assert excinfo.value.code == "INVALID_RECENT"
    assert "between 0 and 20" in excinfo.value.message


def test_capture_rejects_zero_invoke_count(monkeypatch, tmp_path):
    with pytest.raises(BridgeError) as excinfo:
        run_cli(
            monkeypatch,
            tmp_path,
            "capture",
            "--tool-name",
            "t",
            "--protocol",
            "native_python",
            "--code",
            TOOL_CODE,
            "--invoke-count",
            "0",
        )
    assert excinfo.value.code == "INVALID_INVOKE_COUNT"
    assert excinfo.value.message == "invoke_count must be >= 1"


def test_negative_duration_rejected_for_capture_and_ingest(monkeypatch, tmp_path):
    for argv in (
        (
            "capture",
            "--tool-name",
            "t",
            "--protocol",
            "native_python",
            "--code",
            TOOL_CODE,
            "--duration-ms",
            "-1",
        ),
        (
            "ingest",
            "--tool-name",
            "t",
            "--protocol",
            "native_python",
            "--code",
            TOOL_CODE,
            "--duration-ms",
            "-5",
        ),
    ):
        with pytest.raises(BridgeError) as excinfo:
            run_cli(monkeypatch, tmp_path, *argv)
        assert excinfo.value.code == "INVALID_DURATION"
        assert excinfo.value.message == "duration_ms must be >= 0"


@pytest.mark.parametrize(
    ("argv", "field"),
    [
        (
            (
                "capture",
                "--tool-name",
                "t",
                "--protocol",
                "native_python",
                "--code",
                TOOL_CODE,
                "--inputs",
                "{bad",
            ),
            "inputs",
        ),
        (
            (
                "capture",
                "--tool-name",
                "t",
                "--protocol",
                "native_python",
                "--code",
                TOOL_CODE,
                "--outputs",
                '{"a": 1}',
            ),
            "outputs",
        ),
        (
            (
                "ingest",
                "--tool-name",
                "t",
                "--protocol",
                "native_python",
                "--code",
                TOOL_CODE,
                "--inputs",
                "[1, 2]",
            ),
            "inputs",
        ),
        (
            (
                "ingest",
                "--tool-name",
                "t",
                "--protocol",
                "native_python",
                "--code",
                TOOL_CODE,
                "--outputs",
                "not json",
            ),
            "outputs",
        ),
    ],
)
def test_invalid_json_arrays_raise_bridge_error(monkeypatch, tmp_path, argv, field):
    with pytest.raises(BridgeError) as excinfo:
        run_cli(monkeypatch, tmp_path, *argv)
    assert excinfo.value.code == "INVALID_JSON"
    assert excinfo.value.message.startswith(field)


def test_argparse_rejects_unknown_enum_choices(monkeypatch, tmp_path):
    for argv in (
        (
            "ingest",
            "--tool-name",
            "t",
            "--protocol",
            "native_python",
            "--code",
            TOOL_CODE,
            "--execution-status",
            "nope",
        ),
        (
            "ingest",
            "--tool-name",
            "t",
            "--protocol",
            "not_a_protocol",
            "--code",
            TOOL_CODE,
        ),
        ("search", "q", "--status", "NotAStatus"),
    ):
        with pytest.raises(SystemExit) as excinfo:
            run_cli(monkeypatch, tmp_path, *argv)
        assert excinfo.value.code == 2


# ---------------------------------------------------------------------------
# overview & search
# ---------------------------------------------------------------------------


def test_overview_reports_empty_database_and_db_paths(monkeypatch, tmp_path):
    rc, out = run_cli(monkeypatch, tmp_path, "overview", "--recent", "0")
    assert rc == 0
    assert out["ok"] is True
    assert out["command"] == "overview"
    assert out["asset_total"] == 0
    assert out["by_status"] == {}
    assert out["smoke_reports"] == 0
    assert out["smoke_passed"] == 0
    assert out["recent"] == []
    assert Path(out["db"]["registry"]) == tmp_path / "registry.db"
    assert Path(out["db"]["smoke"]) == tmp_path / "smoke.db"
    assert (tmp_path / "registry.db").exists()
    assert (tmp_path / "smoke.db").exists()


def test_overview_summarizes_statuses_and_limits_recent(monkeypatch, tmp_path):
    ingest_native(monkeypatch, tmp_path)
    _, draft = run_cli(
        monkeypatch,
        tmp_path,
        "ingest",
        "--tool-name",
        "weather_lookup",
        "--protocol",
        "mcp_tool",
        "--code",
        _mcp_config(dependencies=["a"]),
        "--namespace",
        NS,
    )
    assert draft["asset"]["status"] == "Draft"

    _, overview = run_cli(monkeypatch, tmp_path, "overview", "--recent", "1")
    assert overview["asset_total"] == 2
    assert overview["by_status"] == {"Verified": 1, "Draft": 1}
    assert overview["smoke_reports"] == 2
    assert overview["smoke_passed"] == 1
    assert len(overview["recent"]) == 1
    assert set(overview["recent"][0]) == {
        "tool_id",
        "namespace",
        "name",
        "version",
        "status",
        "summary",
        "domain",
        "protocol",
        "owner_id",
        "hit_count",
        "invoke_count",
        "updated_at",
    }


def test_search_returns_briefs_and_budgeted_injected_tools(monkeypatch, tmp_path):
    ingest_native(monkeypatch, tmp_path)
    rc, out = run_cli(
        monkeypatch,
        tmp_path,
        "search",
        "normalize mainland china mobile phone number",
        "--top-k",
        "3",
    )
    assert rc == 0
    assert out["ok"] is True
    assert out["command"] == "search"
    assert out["pool_size"] == 1
    assert out["degraded"] is False
    assert len(out["results"]) == 1
    assert out["results"][0]["name"] == "normalize_phone_cn"
    assert out["results"][0]["status"] == "Verified"

    assert len(out["injected_tools"]) == 1
    injected = out["injected_tools"][0]
    assert injected["name"] == "normalize_phone_cn"
    assert injected["version"] == "0.1.0"
    assert injected["status"] == "Verified"
    assert injected["score"] > 0
    assert set(injected["compact_schema"]) == {"name", "summary", "input_schema"}
    assert injected["compact_schema"]["input_schema"]["properties"]["phone"] == {
        "type": "string"
    }
    assert 0 < out["total_tokens"] <= 2000
    assert out["top_k"] == 3
    assert out["latency_ms"] >= 0


def test_search_namespace_filter_hides_other_projects(monkeypatch, tmp_path):
    ingest_native(monkeypatch, tmp_path)
    _, other = run_cli(
        monkeypatch, tmp_path, "search", "normalize phone", "--namespace", "other/ns"
    )
    assert other["pool_size"] == 0
    assert other["results"] == []
    assert other["injected_tools"] == []
    assert other["total_tokens"] == 0
    assert other["degraded"] is True

    _, own = run_cli(
        monkeypatch, tmp_path, "search", "normalize phone", "--namespace", NS
    )
    assert own["pool_size"] == 1
    assert len(own["injected_tools"]) == 1
    assert own["degraded"] is False


def test_search_status_filter_selects_draft_or_verified_only(monkeypatch, tmp_path):
    ingest_native(monkeypatch, tmp_path)
    run_cli(
        monkeypatch,
        tmp_path,
        "ingest",
        "--tool-name",
        "weather_lookup",
        "--protocol",
        "mcp_tool",
        "--code",
        _mcp_config(dependencies=["a"]),
        "--namespace",
        NS,
    )

    _, drafts = run_cli(
        monkeypatch, tmp_path, "search", "weather", "--status", "Draft"
    )
    assert drafts["pool_size"] == 1
    assert [r["name"] for r in drafts["results"]] == ["weather_lookup"]
    assert [t["status"] for t in drafts["injected_tools"]] == ["Draft"]

    _, verified = run_cli(
        monkeypatch, tmp_path, "search", "normalize phone", "--status", "Verified"
    )
    assert verified["pool_size"] == 1
    assert [r["name"] for r in verified["results"]] == ["normalize_phone_cn"]
    assert [t["status"] for t in verified["injected_tools"]] == ["Verified"]


def test_search_top_k_bounds_injected_tool_count(monkeypatch, tmp_path):
    tools = {
        "summarize_invoice": (
            "def summarize_invoice(total: int, currency: str) -> str:\n"
            "    '''Summarize an invoice total.'''\n"
            "    return f'{currency} {total}'\n"
        ),
        "validate_invoice": (
            "def validate_invoice(rows: list) -> bool:\n"
            "    '''Validate an invoice row list.'''\n"
            "    return all(isinstance(r, dict) for r in rows)\n"
        ),
    }
    for name, code in tools.items():
        _, out = run_cli(
            monkeypatch,
            tmp_path,
            "ingest",
            "--tool-name",
            name,
            "--protocol",
            "native_python",
            "--code",
            code,
            "--namespace",
            NS,
        )
        assert out["created"] is True, out["decision"]

    _, both = run_cli(monkeypatch, tmp_path, "search", "invoice", "--top-k", "2")
    assert both["pool_size"] == 2
    assert len(both["injected_tools"]) == 2

    _, one = run_cli(monkeypatch, tmp_path, "search", "invoice", "--top-k", "1")
    assert one["pool_size"] == 2
    assert len(one["injected_tools"]) == 1
    assert len(one["results"]) == 1
    assert one["results"][0]["tool_id"] == one["injected_tools"][0]["tool_id"]


def test_search_matching_nothing_in_nonempty_pool_is_not_degraded(
    monkeypatch, tmp_path
):
    ingest_native(monkeypatch, tmp_path)
    _, out = run_cli(monkeypatch, tmp_path, "search", "zzzxxyyqqq")
    assert out["pool_size"] == 1
    assert out["results"] == []
    assert out["injected_tools"] == []
    assert out["total_tokens"] == 0
    assert out["degraded"] is False


# ---------------------------------------------------------------------------
# data directory resolution and the process contract
# ---------------------------------------------------------------------------


def test_resolve_data_dir_precedence(monkeypatch, tmp_path):
    monkeypatch.setenv("TAP_DATA_DIR", str(tmp_path / "envdir"))
    assert Path(resolve_data_dir(str(tmp_path / "clidir"))) == tmp_path / "clidir"
    assert Path(resolve_data_dir(None)) == tmp_path / "envdir"

    monkeypatch.delenv("TAP_DATA_DIR")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    assert Path(resolve_data_dir(None)) == (
        tmp_path / "localappdata" / "dsh-tool-asset-precipitation"
    )

    monkeypatch.delenv("LOCALAPPDATA")
    monkeypatch.delenv("HOME", raising=False)
    monkeypatch.setattr(dsh_bridge.Path, "home", classmethod(lambda cls: (_ for _ in ()).throw(RuntimeError("no home"))))
    with pytest.raises(BridgeError) as excinfo:
        resolve_data_dir(None)
    assert excinfo.value.code == "NO_DATA_DIR"


def test_main_uses_environment_data_dir_when_flag_omitted(monkeypatch, tmp_path):
    env_dir = tmp_path / "envdata"
    monkeypatch.setenv("TAP_DATA_DIR", str(env_dir))
    out = _Stream()
    err = _Stream()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    rc = main(["overview"])
    assert rc == 0
    payload = json.loads(out.text)
    assert payload["ok"] is True
    assert Path(payload["db"]["registry"]) == env_dir / "registry.db"
    assert (env_dir / "registry.db").exists()


def _run_process(*argv: str, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, str(BRIDGE), *argv],
        cwd=str(PLUGIN_ROOT),
        env=env,
        capture_output=True,
        encoding="utf-8",
        timeout=60,
    )


def test_bridge_process_persists_across_invocations_with_utf8_json_stdout(tmp_path):
    code = (
        "def 格式化金额(amount: int, currency: str = 'CNY') -> str:\n"
        "    '''把人民币金额格式化为两位小数的字符串。'''\n"
        "    return f'{currency} {amount / 100:.2f}'\n"
    )
    first = _run_process(
        "--data-dir",
        str(tmp_path),
        "ingest",
        "--tool-name",
        "format_money",
        "--protocol",
        "native_python",
        "--code",
        code,
        "--namespace",
        NS,
    )
    assert first.returncode == 0, first.stderr
    assert first.stderr == ""
    # stdout is exactly one JSON document (Chinese preserved, no stray logs)
    ingested = json.loads(first.stdout)
    assert ingested["asset"]["summary"] == "把人民币金额格式化为两位小数的字符串。"
    assert ingested["created"] is True

    second = _run_process("--data-dir", str(tmp_path), "overview", "--recent", "5")
    assert second.returncode == 0
    overview = json.loads(second.stdout)
    assert overview["asset_total"] == 1
    assert overview["recent"][0]["summary"] == "把人民币金额格式化为两位小数的字符串。"


def test_bridge_process_error_path_uses_stderr_and_exit_code_one(tmp_path):
    proc = _run_process(
        "--data-dir",
        str(tmp_path),
        "capture",
        "--tool-name",
        "t",
        "--protocol",
        "native_python",
        "--code",
        TOOL_CODE,
        "--invoke-count",
        "0",
    )
    assert proc.returncode == 1
    assert proc.stdout == ""
    payload = json.loads(proc.stderr.strip())
    assert payload["ok"] is False
    assert payload["error"]["code"] == "INVALID_INVOKE_COUNT"
    assert payload["error"]["message"] == "invoke_count must be >= 1"
