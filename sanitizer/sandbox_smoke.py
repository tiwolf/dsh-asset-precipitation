"""T2.4b isolated sandbox smoke testing (runtime half of the gate).

Before an asset can leave ``Draft``, its code is smoke-tested in an
isolated sandbox (ARCHITECTURE_CONTRACTS.md §二.2):

* **isolation constraints** — no host volume mounts (fresh temp working
  directory), default-deny network with an explicit whitelist, guarded
  filesystem access (writes confined to the sandbox, reads confined to the
  sandbox + read-only system roots), default timeout **10 s**;
* **status mapping** — exit code 0 and every case output passing
  ``output_schema`` → ``Verified``; timeout, crash or schema mismatch →
  ``Draft``; an isolation/security violation → ``Draft`` + ``security_hit``
  (discard + security alert upstream).

Two backends are supported:

* :class:`SubprocessSandboxRunner` (default, zero dependencies): a guarded
  Python wrapper executed in a child process with a scrubbed environment.
  Process-level isolation only — the child runs as the invoking user; true
  non-root/user-namespace isolation requires the container backend.
* :class:`DockerSandboxAdapter` (opt-in, including gVisor via ``runsc``):
  ``docker run --rm --network none --read-only`` with only the sandbox
  temp directory mounted. Constructing it without a usable Docker installs
  fails loud (``ERR_MOUNT_SOURCE_UNAVAILABLE``) instead of silently
  degrading to the weaker backend.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import ConfigDict, Field

from core.errors import PrecipitationError
from core.models import SmokeTestResult, ToolAsset, ToolStatus
from core.interfaces import utcnow  # noqa: F401  (kept for API symmetry)

#: Default smoke timeout per contract (10 s).
DEFAULT_SMOKE_TIMEOUT_S = 10.0


class SandboxConfig:
    """Tunable knobs of the sandbox smoke runner (cordis.yml-overridable).

    Plain class (not frozen) so tests can tighten the timeout without
    rebuilding configs; every field has a contract-default value.
    """

    model_config = ConfigDict(extra="forbid")

    def __init__(
        self,
        timeout_s: float = DEFAULT_SMOKE_TIMEOUT_S,
        backend: str = "subprocess",
        network_whitelist: tuple[str, ...] = (),
        max_cases: int = 6,
        docker_image: str = "python:3.12-slim",
        gvisor: bool = False,
    ) -> None:
        """Validate and store the sandbox knobs.

        :param timeout_s: per-run timeout; contract default 10 s.
        :param backend: ``"subprocess"`` (default) or ``"docker"``.
        :param network_whitelist: hosts allowed through the network guard;
            empty means default-deny (fully offline).
        :param max_cases: cap on generated smoke cases.
        :param docker_image: image for the container backend.
        :param gvisor: route Docker through the ``runsc`` runtime.
        """
        if timeout_s <= 0:
            raise ValueError("timeout_s must be positive")
        if backend not in ("subprocess", "docker"):
            raise ValueError(f"unknown backend {backend!r}")
        self.timeout_s = float(timeout_s)
        self.backend = backend
        self.network_whitelist = tuple(network_whitelist)
        self.max_cases = int(max_cases)
        self.docker_image = docker_image
        self.gvisor = bool(gvisor)


# ---------------------------------------------------------------------------
# smoke case generation from input_schema
# ---------------------------------------------------------------------------

_PATH_HINTS = ("path", "file", "dir", "folder", "uri")

#: Sentinel kept in case values until the backend materializes a real
#: mock temp file inside its own sandbox directory.
MOCK_FILE_SENTINEL = "<MOCK_TEMP_FILE>"


def _boundary_value(prop_type: str, prop_name: str) -> Any:
    """One boundary/default value for a schema property."""
    lowered = prop_name.lower()
    if prop_type == "string":
        if any(hint in lowered for hint in _PATH_HINTS):
            return "<MOCK_TEMP_FILE>"  # replaced with a real sandbox path at run time
        return ""
    if prop_type == "integer":
        return 0
    if prop_type == "number":
        return 0.0
    if prop_type == "boolean":
        return True
    if prop_type == "array":
        return []
    if prop_type == "object":
        return {}
    return ""


def build_smoke_cases(
    input_schema: dict[str, Any],
    max_cases: int = 6,
    sandbox_dir: str | None = None,
) -> list[dict[str, Any]]:
    """Build one boundary-value smoke case from an ``input_schema``.

    Every declared property (capped at ``max_cases``) is filled into a
    single case at its type boundary (empty string, zero, empty container);
    path-like properties carry :data:`MOCK_FILE_SENTINEL` (or a real path
    under ``sandbox_dir`` when given). The backends replace sentinels with
    files materialized inside their own sandbox directory. When the schema
    declares no properties, a single empty case is returned.

    :param input_schema: JSON Schema object with optional ``properties``.
    :param max_cases: cap on the number of properties filled into the case.
    :param sandbox_dir: optional sandbox working directory for mock files.
    :returns: list with one kwargs dict covering the whole schema.
    """
    properties = (input_schema or {}).get("properties")
    if not isinstance(properties, dict) or not properties:
        return [{}]
    case: dict[str, Any] = {}
    for name, prop in list(properties.items())[:max_cases]:
        prop_type = "string"
        if isinstance(prop, dict):
            prop_type = str(prop.get("type", "string"))
        value = _boundary_value(prop_type, str(name))
        if value == MOCK_FILE_SENTINEL and sandbox_dir:
            value = os.path.join(sandbox_dir, f"smoke_{name}.dat")
        case[str(name)] = value
    return [case]


def _materialize_cases(sandbox_dir: str, cases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Replace mock sentinels with real files inside ``sandbox_dir``.

    :param sandbox_dir: the fresh sandbox working directory.
    :param cases: cases possibly carrying :data:`MOCK_FILE_SENTINEL` values.
    :returns: cases with sentinel values replaced by existing sandbox paths.
    """
    resolved: list[dict[str, Any]] = []
    mock_path = os.path.join(sandbox_dir, "smoke_mock_input.dat")
    for case in cases:
        new_case: dict[str, Any] = {}
        for key, value in case.items():
            if value == MOCK_FILE_SENTINEL:
                with open(mock_path, "w", encoding="utf-8") as fh:
                    fh.write("smoke\n")
                new_case[key] = mock_path
            else:
                new_case[key] = value
        resolved.append(new_case)
    return resolved


# ---------------------------------------------------------------------------
# minimal output_schema validation (no new dependencies)
# ---------------------------------------------------------------------------

_JSON_TYPE_CHECKS: dict[str, Any] = {
    "object": lambda v: isinstance(v, dict),
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "array": lambda v: isinstance(v, list),
}


def validate_output(value: Any, schema: dict[str, Any] | None) -> str | None:
    """Validate one smoke output against ``output_schema``.

    Checks the declared top-level type and ``required`` keys only — enough
    for the contract mapping, without pulling in a full JSON Schema engine.

    :param value: the tool's returned value (JSON-decoded).
    :param schema: output schema; ``x-untyped``/empty schemas pass anything.
    :returns: ``None`` when valid, otherwise a human-readable reason.
    """
    if not schema or schema.get("x-untyped"):
        return None
    declared = schema.get("type")
    check = _JSON_TYPE_CHECKS.get(str(declared)) if declared else None
    if check is not None and not check(value):
        return f"output type {type(value).__name__} does not match schema type {declared!r}"
    required = schema.get("required")
    if isinstance(required, list) and isinstance(value, dict):
        missing = [key for key in required if key not in value]
        if missing:
            return f"output missing required keys: {missing}"
    return None


# ---------------------------------------------------------------------------
# guarded wrapper executed inside the sandbox
# ---------------------------------------------------------------------------

_WRAPPER_SOURCE = (Path(__file__).with_name("smoke_wrapper.py")).read_text(encoding="utf-8")



# ---------------------------------------------------------------------------
# subprocess backend (default)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _RunOutcome:
    """Raw outcome of one sandboxed child process."""

    exit_code: int | None
    duration_ms: float
    timed_out: bool
    payload: dict[str, Any]
    stderr_tail: str


class SubprocessSandboxRunner:
    """Zero-dependency guarded-subprocess smoke backend.

    Each run gets a fresh temp directory (no host volume mounts), a scrubbed
    environment, guarded ``open``/``os.remove``/``os.makedirs`` and a
    default-deny network guard inside the wrapper.
    """

    def __init__(self, config: SandboxConfig | None = None) -> None:
        """Create the runner.

        :param config: sandbox knobs (timeout, whitelist, case cap).
        """
        self.config = config or SandboxConfig()

    def run_python(
        self,
        code: str,
        function_name: str,
        cases: list[dict[str, Any]],
    ) -> _RunOutcome:
        """Execute one Python module's function against the smoke cases.

        :param code: the redacted module source.
        :param function_name: entry-point function to invoke per case.
        :param cases: kwargs dicts from :func:`build_smoke_cases`.
        :returns: the raw child-process outcome.
        """
        sandbox_dir = tempfile.mkdtemp(prefix="dsh_smoke_")
        try:
            # Replace mock sentinels with real files inside this sandbox.
            cases = _materialize_cases(sandbox_dir, cases)
            code_path = os.path.join(sandbox_dir, "tool_under_test.py")
            cases_path = os.path.join(sandbox_dir, "cases.json")
            wrapper_path = os.path.join(sandbox_dir, "wrapper.py")
            with open(code_path, "w", encoding="utf-8") as fh:
                fh.write(code)
            with open(cases_path, "w", encoding="utf-8") as fh:
                json.dump({"function": function_name, "cases": cases}, fh)
            with open(wrapper_path, "w", encoding="utf-8") as fh:
                fh.write(_WRAPPER_SOURCE)

            readonly_roots = _readonly_roots()
            argv = [
                sys.executable, wrapper_path, sandbox_dir, code_path, cases_path,
                json.dumps(list(self.config.network_whitelist)),
                json.dumps(readonly_roots),
            ]
            env = _scrubbed_env(sandbox_dir)
            started = time.perf_counter()
            try:
                proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
                    argv,
                    capture_output=True,
                    text=True,
                    timeout=self.config.timeout_s,
                    cwd=sandbox_dir,
                    env=env,
                )
            except subprocess.TimeoutExpired:
                return _RunOutcome(
                    exit_code=None,
                    duration_ms=(time.perf_counter() - started) * 1000,
                    timed_out=True,
                    payload={},
                    stderr_tail="",
                )
            duration_ms = (time.perf_counter() - started) * 1000
            payload = _read_payload(sandbox_dir, cases_path)
            return _RunOutcome(
                exit_code=proc.returncode,
                duration_ms=duration_ms,
                timed_out=False,
                payload=payload,
                stderr_tail=(proc.stderr or "")[-500:],
            )
        finally:
            shutil.rmtree(sandbox_dir, ignore_errors=True)


def _readonly_roots() -> list[str]:
    """Read-only system roots the guarded child may still read from."""
    roots = [os.path.dirname(os.path.abspath(sys.executable))]
    # The Python runtime and third-party packages must stay importable; the
    # tool may read them but never write to them or read user data.
    for prefix in (sys.prefix, sys.base_prefix):
        if prefix:
            roots.append(os.path.abspath(prefix))
    for key in ("stdlib", "platstdlib", "purelib", "platlib"):
        entry = sysconfig.get_paths().get(key)
        if entry:
            roots.append(os.path.abspath(entry))
    if os.__file__:
        roots.append(os.path.dirname(os.path.abspath(os.__file__)))
    system_root = os.environ.get("SYSTEMROOT") or os.environ.get("WINDIR")
    if system_root:
        roots.append(system_root)
    seen: set[str] = set()
    unique: list[str] = []
    for root in roots:
        key = os.path.normcase(root)
        if key not in seen:
            seen.add(key)
            unique.append(root)
    return unique


def _scrubbed_env(sandbox_dir: str) -> dict[str, str]:
    """Minimal environment for the sandboxed child (no inherited secrets)."""
    env: dict[str, str] = {"TEMP": sandbox_dir, "TMP": sandbox_dir}
    system_root = os.environ.get("SYSTEMROOT") or os.environ.get("WINDIR")
    if system_root:
        env["SYSTEMROOT"] = system_root
    return env


def _read_payload(sandbox_dir: str, cases_path: str) -> dict[str, Any]:
    """Load the wrapper's JSON report, tolerating a missing/corrupt one."""
    out_path = cases_path + ".out"
    try:
        with open(out_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        payload = data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        payload = {}
    # Violations are mirrored to a sidecar file by the child's audit hook so
    # tool code that catches PermissionError cannot erase the security hit.
    viol_path = cases_path + ".viol"
    try:
        with open(viol_path, "r", encoding="utf-8") as fh:
            sidecar = [line.strip() for line in fh if line.strip()]
    except OSError:
        sidecar = []
    if sidecar:
        existing = list(payload.get("violations") or [])
        for item in sidecar:
            if item not in existing:
                existing.append(item)
        payload["violations"] = existing
    return payload


# ---------------------------------------------------------------------------
# docker / gVisor backend (opt-in, fails loud without Docker)
# ---------------------------------------------------------------------------

class DockerSandboxAdapter:
    """Container-isolated smoke backend (``docker run``; gVisor via runsc).

    Enforces the full isolation contract: ``--network none`` (default-deny),
    ``--read-only`` rootfs, only the sandbox temp directory mounted, and a
    non-root ``USER``. Constructing it without a usable Docker installation
    raises :class:`PrecipitationError` (``ERR_MOUNT_SOURCE_UNAVAILABLE``)
    instead of silently weakening isolation.
    """

    def __init__(self, config: SandboxConfig | None = None) -> None:
        """Verify Docker availability up front (fail loud).

        :param config: sandbox knobs (timeout, image, gvisor runtime).
        :raises PrecipitationError: ``ERR_MOUNT_SOURCE_UNAVAILABLE`` when the
            ``docker`` CLI is missing.
        """
        self.config = config or SandboxConfig()
        if shutil.which("docker") is None:
            raise PrecipitationError(
                "ERR_MOUNT_SOURCE_UNAVAILABLE",
                "docker CLI not found; container smoke backend unavailable",
            )

    def run_python(
        self,
        code: str,
        function_name: str,
        cases: list[dict[str, Any]],
    ) -> _RunOutcome:
        """Execute the same guarded wrapper inside a throwaway container.

        :param code: the redacted module source.
        :param function_name: entry-point function to invoke per case.
        :param cases: kwargs dicts from :func:`build_smoke_cases`.
        :returns: the raw container outcome.
        :raises PrecipitationError: ``ERR_SYS_STORAGE_DOWN`` when Docker
            cannot start or the image cannot be resolved.
        """
        sandbox_dir = tempfile.mkdtemp(prefix="dsh_smoke_")
        try:
            # Replace mock sentinels with real files inside this sandbox.
            cases = _materialize_cases(sandbox_dir, cases)
            code_path = os.path.join(sandbox_dir, "tool_under_test.py")
            cases_path = os.path.join(sandbox_dir, "cases.json")
            wrapper_path = os.path.join(sandbox_dir, "wrapper.py")
            with open(code_path, "w", encoding="utf-8") as fh:
                fh.write(code)
            with open(cases_path, "w", encoding="utf-8") as fh:
                json.dump({"function": function_name, "cases": cases}, fh)
            with open(wrapper_path, "w", encoding="utf-8") as fh:
                fh.write(_WRAPPER_SOURCE)

            argv = [
                "docker", "run", "--rm", "--network", "none", "--read-only",
                "--user", "1000:1000",
                "-v", f"{sandbox_dir}:/sandbox:rw",
                "-w", "/sandbox",
            ]
            if self.config.gvisor:
                argv += ["--runtime", "runsc"]
            argv += [
                self.config.docker_image,
                # Container-side paths: the sandbox dir is mounted at /sandbox.
                "python", "/sandbox/wrapper.py", "/sandbox",
                "/sandbox/tool_under_test.py", "/sandbox/cases.json",
                json.dumps(list(self.config.network_whitelist)), "[]",
            ]
            started = time.perf_counter()
            try:
                proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
                    argv,
                    capture_output=True,
                    text=True,
                    timeout=self.config.timeout_s,
                )
            except subprocess.TimeoutExpired:
                return _RunOutcome(
                    exit_code=None,
                    duration_ms=(time.perf_counter() - started) * 1000,
                    timed_out=True,
                    payload={},
                    stderr_tail="",
                )
            except OSError as exc:
                raise PrecipitationError(
                    "ERR_SYS_STORAGE_DOWN", f"docker execution failed: {exc}"
                ) from exc
            return _RunOutcome(
                exit_code=proc.returncode,
                duration_ms=(time.perf_counter() - started) * 1000,
                timed_out=False,
                payload=_read_payload(sandbox_dir, cases_path),
                stderr_tail=(proc.stderr or "")[-500:],
            )
        finally:
            shutil.rmtree(sandbox_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# smoke orchestration: asset → cases → run → status mapping
# ---------------------------------------------------------------------------

class SandboxSmokeRunner:
    """Contract-facing smoke orchestrator (T2.4b status mapping)."""

    def __init__(self, config: SandboxConfig | None = None) -> None:
        """Create the orchestrator with the configured backend.

        :param config: sandbox knobs; ``backend="docker"`` requires Docker.
        :raises PrecipitationError: when the requested backend is unusable.
        """
        self.config = config or SandboxConfig()
        if self.config.backend == "docker":
            self._backend: Any = DockerSandboxAdapter(self.config)
        else:
            self._backend = SubprocessSandboxRunner(self.config)

    def smoke(self, asset: ToolAsset, code: str) -> SmokeTestResult:
        """Smoke-test one asset's code and map the outcome to its status.

        :param asset: the candidate asset (carries contract schemas).
        :param code: the redacted source to execute.
        :returns: ``Verified`` on clean pass; ``Draft`` on timeout, crash,
            schema mismatch or isolation violation (``security_hit``).
        """
        protocol = asset.classification.protocol
        if protocol.value != "native_python":
            # Remote/DSL artifacts have no locally executable form in this
            # runner; report honestly instead of faking a pass.
            return SmokeTestResult(
                passed=False,
                status_after=ToolStatus.DRAFT,
                detail=(
                    f"protocol {protocol.value} requires an execution endpoint; "
                    "offline smoke not supported yet"
                ),
            )

        function_name = _entry_function(code, asset.name)
        if function_name is None:
            return SmokeTestResult(
                passed=False,
                status_after=ToolStatus.DRAFT,
                detail=f"entry function for {asset.name!r} not found in module",
            )

        # Mock temp files stay as sentinels; each backend materializes them
        # inside its own throwaway sandbox directory.
        cases = build_smoke_cases(
            asset.contract.input_schema,
            max_cases=self.config.max_cases,
        )

        outcome = self._backend.run_python(code, function_name, cases)
        return self._map_outcome(outcome, asset)

    # -- internals -------------------------------------------------------------

    def _map_outcome(self, outcome: _RunOutcome, asset: ToolAsset) -> SmokeTestResult:
        """Translate a raw run outcome into the contract status mapping."""
        if outcome.timed_out:
            return SmokeTestResult(
                passed=False,
                status_after=ToolStatus.DRAFT,
                detail=f"smoke timed out after {self.config.timeout_s:g}s",
                duration_ms=round(outcome.duration_ms, 3),
            )

        violations = outcome.payload.get("violations") or []
        if violations:
            return SmokeTestResult(
                passed=False,
                status_after=ToolStatus.DRAFT,
                exit_code=outcome.exit_code,
                duration_ms=round(outcome.duration_ms, 3),
                security_hit=True,
                detail=f"isolation violation: {violations[0]}",
            )

        results = outcome.payload.get("results") or []
        error = outcome.payload.get("error")
        if error:
            return SmokeTestResult(
                passed=False,
                status_after=ToolStatus.DRAFT,
                exit_code=outcome.exit_code,
                duration_ms=round(outcome.duration_ms, 3),
                detail=f"module error: {error}",
            )
        failed = [r for r in results if not r.get("ok")]
        if failed:
            return SmokeTestResult(
                passed=False,
                status_after=ToolStatus.DRAFT,
                exit_code=outcome.exit_code,
                duration_ms=round(outcome.duration_ms, 3),
                detail=f"case failed: {failed[0].get('error', 'unknown')}",
            )

        schema = asset.contract.output_schema
        for result in results:
            reason = validate_output(result.get("output"), schema)
            if reason:
                return SmokeTestResult(
                    passed=False,
                    status_after=ToolStatus.DRAFT,
                    exit_code=outcome.exit_code,
                    duration_ms=round(outcome.duration_ms, 3),
                    detail=f"output schema mismatch: {reason}",
                )

        if outcome.exit_code != 0:
            return SmokeTestResult(
                passed=False,
                status_after=ToolStatus.DRAFT,
                exit_code=outcome.exit_code,
                duration_ms=round(outcome.duration_ms, 3),
                detail=f"non-zero exit: {outcome.stderr_tail or outcome.exit_code}",
            )

        return SmokeTestResult(
            passed=True,
            status_after=ToolStatus.VERIFIED,
            exit_code=0,
            duration_ms=round(outcome.duration_ms, 3),
            detail=f"{len(results)} smoke case(s) passed",
        )


def _entry_function(code: str, asset_name: str) -> str | None:
    """Find the module-level function matching the asset name (or the first)."""
    import ast

    try:
        tree = ast.parse(code)
    except SyntaxError:
        return None
    names = [
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and not node.name.startswith("_")
    ]
    if asset_name in names:
        return asset_name
    return names[0] if names else None
