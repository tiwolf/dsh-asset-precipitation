"""Registry tier tests (Session 4, T4.1/T4.2/T4.3a).

Covers the SQLite asset store CRUD + atomic metric bumps, the BM25 index
(status policy, CJK tokenization, P95 latency budget), vector cosine
retrieval, and both snapshot backends including their fail-loud rules.
"""

from __future__ import annotations

import time

import pytest

from benchmarks.baseline_stubs import build_tool_asset
from core.errors import PrecipitationError
from core.models import ToolAsset, ToolStatus
from registry.asset_store import PostgresAssetStore, SqliteAssetStore
from registry.bm25 import Bm25Config, Bm25Index, status_factor, tokenize
from registry.snapshot_store import LocalSnapshotStore, S3SnapshotStore

CODE = "def export_csv(rows):\n    return ','.join(rows)\n"


def make_asset(tool_id: str, name: str, status: ToolStatus = ToolStatus.VERIFIED) -> ToolAsset:
    """Build one contract-valid asset with an explicit lifecycle status."""
    asset = build_tool_asset(
        tool_id=tool_id,
        namespace="team_demo/proj_demo",
        name=name,
        version="0.1.0",
        summary=f"Exports {name} payloads as CSV rows.",
        code=CODE,
    )
    return asset.model_copy(update={"status": status})


# -- SqliteAssetStore -----------------------------------------------------------


def test_sqlite_crud_roundtrip():
    """Upsert → get → list keeps payloads and filters intact."""
    store = SqliteAssetStore()
    asset = make_asset("ast_csv", "export_csv")
    store.upsert_asset(asset)
    fetched = store.get_asset("team_demo/proj_demo", "export_csv", "0.1.0")
    assert fetched is not None
    assert fetched.tool_id == "ast_csv"
    listed = store.list_assets(namespace="team_demo/proj_demo")
    assert any(a.tool_id == "ast_csv" for a in listed)
    assert any(
        a.tool_id == "ast_csv" for a in store.list_assets(status=ToolStatus.VERIFIED)
    )
    assert store.get_asset("other/ns", "export_csv", "0.1.0") is None


def test_increment_metric_keeps_payload_and_column_consistent():
    """Metric bumps update the query column and the JSON payload together."""
    store = SqliteAssetStore()
    store.upsert_asset(make_asset("ast_metric", "metric_tool"))
    metrics = store.increment_metric("ast_metric", "hit_count", 3)
    assert metrics.hit_count == 3
    again = store.increment_metric("ast_metric", "hit_count", 2)
    assert again.hit_count == 5
    fetched = store.get_asset("team_demo/proj_demo", "metric_tool", "0.1.0")
    assert fetched is not None and fetched.metrics.hit_count == 5


def test_increment_metric_rejects_unknown_fields_loudly():
    """Bad field names and unknown ids fail loud with a registered code."""
    store = SqliteAssetStore()
    store.upsert_asset(make_asset("ast_bad", "bad_tool"))
    with pytest.raises(PrecipitationError) as exc_info:
        store.increment_metric("ast_bad", "not_a_metric", 1)
    assert exc_info.value.code == "ERR_CALLER_INPUT_INVALID_ARG"
    with pytest.raises(PrecipitationError):
        store.increment_metric("ast_missing", "hit_count", 1)


def test_search_bm25_applies_status_policy():
    """Quarantined and Deprecated assets never surface; Draft ranks below Verified."""
    store = SqliteAssetStore()
    verified = make_asset("ast_v", "invoice_parser", ToolStatus.VERIFIED)
    quarantined = make_asset("ast_q", "invoice_parser", ToolStatus.QUARANTINED)
    deprecated = make_asset("ast_d", "invoice_parser", ToolStatus.DEPRECATED)
    draft = make_asset("ast_dr", "invoice_parser", ToolStatus.DRAFT)
    for asset in (verified, quarantined, deprecated, draft):
        store.upsert_asset(asset)
    results = store.search_bm25("invoice parser", top_k=10)
    ids = [a.tool_id for a in results]
    assert "ast_q" not in ids
    assert "ast_d" not in ids
    assert ids.index("ast_v") < ids.index("ast_dr")


def test_postgres_backend_fails_loud_without_dsn():
    """A registry that cannot be reached must not impersonate an empty one."""
    with pytest.raises(PrecipitationError) as exc_info:
        PostgresAssetStore()
    assert exc_info.value.code == "ERR_SYS_STORAGE_DOWN"


# -- BM25 index -------------------------------------------------------------------


def test_tokenize_handles_english_and_cjk():
    """English words pass through; CJK runs become character bigrams."""
    assert "csv" in tokenize("Export CSV file")
    bigrams = tokenize("导出订单")
    assert "导出" in bigrams and "订单" in bigrams
    assert tokenize("单") == ["单"]


def test_bm25_p95_latency_under_budget():
    """50-asset corpus: every search stays under the 150 ms P95 budget."""
    assets = [
        make_asset(f"ast_{i:03d}", f"tool_number_{i}", ToolStatus.VERIFIED)
        for i in range(50)
    ]
    index = Bm25Index()
    index.build(assets)
    durations: list[float] = []
    for i in range(20):
        started = time.perf_counter()
        index.search(f"tool number {i % 50} csv export", top_k=5)
        durations.append((time.perf_counter() - started) * 1000.0)
    durations.sort()
    p95 = durations[int(len(durations) * 0.95) - 1]
    assert p95 < 150.0, f"P95 search latency {p95:.1f} ms exceeds budget"


def test_status_factor_policy_values():
    """The status multipliers match the T4.3 contract."""
    config = Bm25Config()
    assert status_factor(ToolStatus.QUARANTINED, config) is None
    assert status_factor(ToolStatus.DEPRECATED, config) is None
    assert status_factor(ToolStatus.DRAFT, config) < status_factor(
        ToolStatus.VERIFIED, config
    )


def test_vector_cosine_roundtrip():
    """Identical vectors score 1.0; orthogonal ones score 0.0."""
    store = SqliteAssetStore()
    store.upsert_asset(make_asset("ast_vec", "vec_tool"))
    store.upsert_vector("ast_vec", [1.0, 0.0])
    hits = store.search_vector([1.0, 0.0], top_k=1)
    assert hits == [("ast_vec", pytest.approx(1.0))]
    assert store.search_vector([0.0, 1.0], top_k=1) == [("ast_vec", 0.0)]


# -- Snapshot stores ---------------------------------------------------------------


def test_local_snapshot_roundtrip(tmp_path):
    """Put → get returns the exact bytes; missing files fail loud."""
    store = LocalSnapshotStore(tmp_path / "snapshots")
    uri = store.put_snapshot("ast_snap", "0.1.0", b"payload-bytes")
    assert uri == "local://snapshots/ast_snap/0.1.0"
    assert store.get_snapshot(uri) == b"payload-bytes"
    with pytest.raises(PrecipitationError) as exc_info:
        store.get_snapshot("local://snapshots/ast_ghost/0.1.0")
    assert exc_info.value.code == "ERR_SYS_STORAGE_DOWN"


def test_local_snapshot_rejects_unsafe_ids_and_uris(tmp_path):
    """Path-escaping ids and foreign schemes are refused, not sanitized."""
    store = LocalSnapshotStore(tmp_path)
    with pytest.raises(PrecipitationError):
        store.put_snapshot("../escape", "0.1.0", b"x")
    with pytest.raises(PrecipitationError) as exc_info:
        store.get_snapshot("s3://bucket/key")
    assert exc_info.value.code == "ERR_CALLER_INPUT_INVALID_ARG"


class _FakeS3Body:
    """Streaming body double for the boto3 response contract."""

    def __init__(self, data: bytes) -> None:
        self._data = data

    def read(self) -> bytes:
        return self._data

    def close(self) -> None:
        pass


class _FakeS3Client:
    """In-memory boto3 client double."""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}

    def put_object(self, **kwargs):  # noqa: ANN003
        self.objects[(kwargs["Bucket"], kwargs["Key"])] = kwargs["Body"]

    def get_object(self, **kwargs):  # noqa: ANN003
        key = (kwargs["Bucket"], kwargs["Key"])
        if key not in self.objects:
            raise RuntimeError("NoSuchKey")
        return {"Body": _FakeS3Body(self.objects[key])}


def test_s3_snapshot_roundtrip_with_injected_client():
    """The S3 backend works against any boto3-compatible client."""
    client = _FakeS3Client()
    store = S3SnapshotStore(bucket="assets-bucket", prefix="snap", client=client)
    uri = store.put_snapshot("ast_s3", "1.0.0", b"s3-bytes")
    assert uri == "s3://assets-bucket/snap/ast_s3/1.0.0.bin"
    assert store.get_snapshot(uri) == b"s3-bytes"
    with pytest.raises(PrecipitationError) as exc_info:
        store.get_snapshot("s3://other-bucket/snap/ast_s3/1.0.0.bin")
    assert exc_info.value.code == "ERR_CALLER_INPUT_INVALID_ARG"
    with pytest.raises(PrecipitationError) as exc_info:
        store.get_snapshot("s3://assets-bucket/snap/ghost/1.0.0.bin")
    assert exc_info.value.code == "ERR_SYS_STORAGE_DOWN"
