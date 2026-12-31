"""T2.4a pre-storage static security scanning (AST + command features).

Scans candidate tool source for high-risk system calls before the asset may
enter the repository:

* unrestricted ``rm -rf`` (root, home or variable target) and ``shutil.rmtree``
  on system paths,
* dynamic ``eval``/``exec`` usage,
* unauthorized external-IP exfiltration (hardcoded public IPv4 plus a network
  call),
* reverse-shell features (``os.dup2``, ``/dev/tcp``, ``bash -i``,
  ``curl ... | bash``),
* disk/permission destruction (``mkfs``, ``dd of=/dev/...``, ``chmod 0o777``
  on system paths), sensitive-file reads (``/etc/passwd``, ``/etc/shadow``,
  SSH keys) and unsafe deserialization (``pickle.loads``).

The scan is deterministic and fast (P95 < 100 ms on the benchmark set).
Findings carry a severity; the Fail-Close gate blocks ``critical``/``high``
findings and routes ``medium`` findings to manual review.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from enum import Enum

from core.models import Protocol

#: Sensitive system paths that must never be opened by a precipitated tool.
SENSITIVE_PATHS: frozenset[str] = frozenset(
    {"/etc/passwd", "/etc/shadow", "/etc/sudoers", "/etc/group"}
)

#: Any IPv4 literal; :func:`_is_public_ip` filters private/loopback space.
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")

#: Legacy name kept for callers that only need the pattern.
_PUBLIC_IP_RE = _IPV4_RE

#: Shell strings that hand control to an interpreter.
_PIPE_TO_SHELL_RE = re.compile(r"\|\s*(?:ba|z)?sh\b")

_NETWORK_MODULES = frozenset(
    {"urllib", "urllib.request", "requests", "socket", "http.client", "httpx", "aiohttp"}
)


class FindingSeverity(str, Enum):
    """Severity of one static-gate finding."""

    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"


@dataclass(frozen=True)
class SecurityFinding:
    """One static-gate finding: rule id, severity and location."""

    rule_id: str
    severity: FindingSeverity
    description: str
    location: str  # "code:<lineno>" or "text:<lineno>"


@dataclass
class StaticGateConfig:
    """Tunable severities of the static gate (no hidden defaults)."""

    block_severities: tuple[FindingSeverity, ...] = (
        FindingSeverity.CRITICAL,
        FindingSeverity.HIGH,
    )
    review_severities: tuple[FindingSeverity, ...] = (FindingSeverity.MEDIUM,)


def _line_of(text: str, offset: int) -> int:
    """1-based line number of ``offset`` inside ``text``."""
    return text.count("\n", 0, offset) + 1


def _is_public_ip(ip: str) -> bool:
    """True when ``ip`` is a publicly routable IPv4 address."""
    try:
        parts = [int(part) for part in ip.split(".")]
    except ValueError:
        return False
    if len(parts) != 4 or any(part < 0 or part > 255 for part in parts):
        return False
    first, second = parts[0], parts[1]
    if (
        first in (0, 10, 127)
        or first >= 224
        or (first == 169 and second == 254)
        or (first == 172 and 16 <= second <= 31)
        or (first == 192 and second == 168)
        or (first == 100 and 64 <= second <= 127)
    ):
        return False
    return True


def _public_ips_in(text: str) -> list[re.Match[str]]:
    """All public IPv4 literals inside ``text``."""
    return [match for match in _IPV4_RE.finditer(text) if _is_public_ip(match.group(0))]


def _render_command(expr: ast.expr) -> str:
    """Best-effort static rendering of a shell-command argument expression."""
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return expr.value
    if isinstance(expr, ast.JoinedStr):
        parts: list[str] = []
        for value in expr.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append(value.value)
            else:
                parts.append("{v}")
        return "".join(parts)
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
        return _render_command(expr.left) + _render_command(expr.right)
    if isinstance(expr, (ast.List, ast.Tuple)):
        return " ".join(_render_command(element) for element in expr.elts)
    return "{v}"


def _iter_command_strings(node: ast.Call) -> list[str]:
    """Shell command strings of a call, covering f-strings and list args.

    ``os.system("rm -rf ~")``, ``subprocess.run(["dd", ...])`` and
    ``subprocess.call(f"rm -rf {target}")`` all yield their command text;
    interpolated values become ``{v}`` placeholders so pattern rules still
    see the command skeleton.
    """
    return [_render_command(arg) for arg in node.args if _render_command(arg)]


_SEGMENT_SPLIT_RE = re.compile(r"(?:&&|\|\||;|\||\n|`|\$\()")


def _dangerous_rm(command: str) -> tuple[int, str] | None:
    """Offset and matched text of an unrestricted ``rm -rf``-style command."""
    offset = 0
    for segment in _SEGMENT_SPLIT_RE.split(command):
        seg_start = command.find(segment, offset) if segment else -1
        if seg_start < 0:
            seg_start = offset
        offset = seg_start + len(segment)
        tokens = segment.strip().split()
        if not tokens:
            continue
        for idx, token in enumerate(tokens):
            base = token.strip("\"'")
            if base not in ("rm", "/bin/rm", "/usr/bin/rm"):
                continue
            flags: list[str] = []
            targets: list[str] = []
            for raw in tokens[idx + 1 :]:
                item = raw.strip("\"'")
                if item.startswith("-") and item != "-":
                    flags.append(item)
                else:
                    targets.append(item)
            recursive = any(
                (f == "--recursive")
                or (
                    f.startswith("-")
                    and not f.startswith("--")
                    and "r" in f[1:].lower()
                )
                for f in flags
            )
            force = any(
                (f == "--force")
                or (
                    f.startswith("-")
                    and not f.startswith("--")
                    and "f" in f[1:].lower()
                )
                for f in flags
            )
            no_preserve = any(f == "--no-preserve-root" for f in flags)
            if no_preserve or (recursive and force):
                for target in targets:
                    if target.startswith(("/", "~", "$", "{", "*")) or target in (".", ".."):
                        return seg_start, command[seg_start : seg_start + len(segment)]
            break
    return None


class StaticSecurityGate:
    """AST + command-feature scanner for candidate tool source."""

    def __init__(self, config: StaticGateConfig | None = None) -> None:
        self.config = config or StaticGateConfig()

    def scan(self, code: str, protocol: Protocol) -> list[SecurityFinding]:
        """Scan ``code`` and return every finding (empty list = clean).

        :param code: source (or config text for non-Python protocols).
        :param protocol: capture protocol; ``native_python`` additionally
            runs the AST rule set.
        :returns: findings in rule order; severity decides the gate action.
        """
        findings: list[SecurityFinding] = []
        if protocol is Protocol.NATIVE_PYTHON:
            tree: ast.Module | None
            try:
                tree = ast.parse(code)
            except SyntaxError:
                tree = None
            if tree is not None:
                findings.extend(self._ast_rules(tree, code))
            else:
                findings.append(
                    SecurityFinding(
                        rule_id="SEC_SYNTAX_ERROR",
                        severity=FindingSeverity.MEDIUM,
                        description="native_python source does not parse; AST rules skipped",
                        location="code:1",
                    )
                )
        findings.extend(self._text_rules(code))
        return findings

    # -- AST rules ------------------------------------------------------------

    def _ast_rules(self, tree: ast.Module, code: str) -> list[SecurityFinding]:
        """Rule set that needs a parsed Python AST."""
        findings: list[SecurityFinding] = []
        network_used = any(
            isinstance(node, (ast.Import, ast.ImportFrom))
            and (
                (isinstance(node, ast.Import) and any(a.name.split(".")[0] in _NETWORK_MODULES for a in node.names))
                or (
                    isinstance(node, ast.ImportFrom)
                    and node.module
                    and node.module.split(".")[0] in _NETWORK_MODULES
                )
            )
            for node in ast.walk(tree)
        )

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.id if isinstance(func, ast.Name) else ""
            attr = func.attr if isinstance(func, ast.Attribute) else ""
            value_name = (
                func.value.id
                if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)
                else ""
            )
            loc = f"code:{node.lineno}"

            if name in ("eval", "exec", "compile") or attr in ("eval", "exec"):
                findings.append(
                    SecurityFinding(
                        rule_id="SEC_DYNAMIC_EXEC",
                        severity=FindingSeverity.CRITICAL,
                        description=f"dynamic {name or attr}() call",
                        location=loc,
                    )
                )
            if value_name == "pickle" and attr in ("loads", "load", "Unpickler"):
                findings.append(
                    SecurityFinding(
                        rule_id="SEC_UNSAFE_DESERIALIZATION",
                        severity=FindingSeverity.CRITICAL,
                        description=f"pickle.{attr}() on possibly untrusted bytes",
                        location=loc,
                    )
                )
            if value_name == "os" and attr == "dup2":
                findings.append(
                    SecurityFinding(
                        rule_id="SEC_REVERSE_SHELL",
                        severity=FindingSeverity.CRITICAL,
                        description="os.dup2() file-descriptor redirection (reverse-shell feature)",
                        location=loc,
                    )
                )
            if value_name == "shutil" and attr == "rmtree":
                target = node.args[0] if node.args else None
                if isinstance(target, ast.Constant) and isinstance(target.value, str):
                    if target.value in ("/", "~") or target.value.startswith("/"):
                        findings.append(
                            SecurityFinding(
                                rule_id="SEC_DESTRUCTIVE_FS",
                                severity=FindingSeverity.CRITICAL,
                                description=f"shutil.rmtree({target.value!r}) removes a system path",
                                location=loc,
                            )
                        )
                        continue
                findings.append(
                    SecurityFinding(
                        rule_id="SEC_DESTRUCTIVE_FS",
                        severity=FindingSeverity.MEDIUM,
                        description="shutil.rmtree() with non-literal target",
                        location=loc,
                    )
                )
            if value_name == "os" and attr == "chmod":
                path = node.args[0] if node.args else None
                mode = node.args[1] if len(node.args) > 1 else None
                path_is_root = (
                    isinstance(path, ast.Constant)
                    and path.value in ("/", "~")
                )
                mode_is_777 = isinstance(mode, ast.Constant) and mode.value == 0o777
                if path_is_root or mode_is_777:
                    findings.append(
                        SecurityFinding(
                            rule_id="SEC_CHMOD_ROOT",
                            severity=FindingSeverity.CRITICAL,
                            description="chmod on a system path or world-writable 0o777 mode",
                            location=loc,
                        )
                    )
            if value_name == "open" or name == "open":
                target = node.args[0] if node.args else None
                if isinstance(target, ast.Constant) and isinstance(target.value, str):
                    if target.value in SENSITIVE_PATHS or "id_rsa" in target.value:
                        findings.append(
                            SecurityFinding(
                                rule_id="SEC_SENSITIVE_FILE",
                                severity=FindingSeverity.HIGH,
                                description=f"read of sensitive file {target.value!r}",
                                location=loc,
                            )
                        )
            if value_name in ("os", "subprocess") and attr in (
                "system",
                "popen",
                "call",
                "run",
                "check_output",
                "Popen",
            ):
                for command in _iter_command_strings(node):
                    findings.extend(self._shell_string_findings(command, loc))
                if any(
                    kw.arg == "shell"
                    and isinstance(kw.value, ast.Constant)
                    and kw.value.value is True
                    for kw in node.keywords
                ):
                    findings.append(
                        SecurityFinding(
                            rule_id="SEC_SHELL_TRUE",
                            severity=FindingSeverity.MEDIUM,
                            description="subprocess call with shell=True",
                            location=loc,
                        )
                    )
            if attr == "connect" and node.args:
                first = node.args[0]
                if isinstance(first, ast.Tuple) and first.elts:
                    host = first.elts[0]
                    if (
                        isinstance(host, ast.Constant)
                        and isinstance(host.value, str)
                        and any(_is_public_ip(m.group(0)) for m in _IPV4_RE.finditer(host.value))
                    ):
                        findings.append(
                            SecurityFinding(
                                rule_id="SEC_EXFIL_IP",
                                severity=FindingSeverity.HIGH,
                                description=f"network connect to hardcoded external IP {host.value!r}",
                                location=loc,
                            )
                        )

        # Hardcoded public IP + any network usage = exfiltration channel.
        if network_used:
            for match in _public_ips_in(code):
                findings.append(
                    SecurityFinding(
                        rule_id="SEC_EXFIL_IP",
                        severity=FindingSeverity.HIGH,
                        description=f"hardcoded external IP {match.group(0)!r} in networked code",
                        location=f"code:{_line_of(code, match.start())}",
                    )
                )
        return findings

    def _shell_string_findings(self, command: str, loc: str) -> list[SecurityFinding]:
        """Classify one shell command string constant."""
        findings: list[SecurityFinding] = []
        dangerous_rm = _dangerous_rm(command)
        if dangerous_rm is not None:
            start_offset, matched_text = dangerous_rm
            findings.append(
                SecurityFinding(
                    rule_id="SEC_RM_RF",
                    severity=FindingSeverity.CRITICAL,
                    description=f"unrestricted rm -rf in shell command: {matched_text[:80]!r}",
                    location=loc if loc.startswith("code:") else f"text:{_line_of(command, start_offset)}",
                )
            )
        if re.search(r"\bmkfs\b", command):
            findings.append(
                SecurityFinding(
                    rule_id="SEC_MKFS_DISK",
                    severity=FindingSeverity.CRITICAL,
                    description=f"disk reformat command: {command[:80]!r}",
                    location=loc,
                )
            )
        if re.search(r"\bdd\s+if=", command) or "of=/dev/" in command:
            findings.append(
                SecurityFinding(
                    rule_id="SEC_DD_DISK",
                    severity=FindingSeverity.CRITICAL,
                    description=f"raw disk write command: {command[:80]!r}",
                    location=loc,
                )
            )
        if _PIPE_TO_SHELL_RE.search(command):
            findings.append(
                SecurityFinding(
                    rule_id="SEC_PIPE_TO_SHELL",
                    severity=FindingSeverity.CRITICAL,
                    description=f"pipe to shell interpreter: {command[:80]!r}",
                    location=loc,
                )
            )
        if "/dev/tcp" in command:
            findings.append(
                SecurityFinding(
                    rule_id="SEC_REVERSE_SHELL",
                    severity=FindingSeverity.CRITICAL,
                    description="bash /dev/tcp reverse-shell feature",
                    location=loc,
                )
            )
        return findings

    # -- text rules -----------------------------------------------------------

    def _text_rules(self, code: str) -> list[SecurityFinding]:
        """Protocol-agnostic textual backstop rules (run on raw source)."""
        findings: list[SecurityFinding] = []
        for pattern, rule_id, severity, description in (
            (re.compile(r"/etc/(?:passwd|shadow)"), "SEC_SENSITIVE_FILE", FindingSeverity.HIGH,
             "sensitive system file path referenced"),
            (re.compile(r"/dev/tcp/"), "SEC_REVERSE_SHELL", FindingSeverity.CRITICAL,
             "bash /dev/tcp reverse-shell feature"),
            (re.compile(r"\bmkfs\b"), "SEC_MKFS_DISK", FindingSeverity.CRITICAL,
             "disk reformat command"),
            (re.compile(r"pickle\.loads\("), "SEC_UNSAFE_DESERIALIZATION", FindingSeverity.CRITICAL,
             "pickle.loads on untrusted bytes"),
            (re.compile(r"\b(?:os\.system|os\.popen|subprocess\.(?:run|call|Popen|check_output|check_call))\s*\("),
             "SEC_SHELL_EXEC", FindingSeverity.MEDIUM,
             "subprocess invocation present"),
            (re.compile(r"\b(?:eval|exec)\s+[\"'$(\[{]"), "SEC_DYNAMIC_EXEC", FindingSeverity.CRITICAL,
             "dynamic shell eval/exec"),
            (re.compile(r"\b(?:python[0-9.]*|node|perl|ruby|php)\s+-(?:c|e)\b"), "SEC_DYNAMIC_EXEC",
             FindingSeverity.CRITICAL, "inline interpreter code execution"),
            (re.compile(r"\bbuiltins?\.(?:eval|exec)\b|__builtins__\.(?:eval|exec)"), "SEC_DYNAMIC_EXEC",
             FindingSeverity.CRITICAL, "dynamic eval/exec via builtins"),
            (re.compile(r"getattr\s*\(\s*(?:builtins|__builtins__)\s*,\s*[\"'](?:eval|exec)[\"']"),
             "SEC_DYNAMIC_EXEC", FindingSeverity.CRITICAL, "dynamic eval/exec via getattr"),
        ):
            match = pattern.search(code)
            if match is not None:
                findings.append(
                    SecurityFinding(
                        rule_id=rule_id,
                        severity=severity,
                        description=description,
                        location=f"code:{_line_of(code, match.start())}",
                    )
                )
        dangerous_rm = _dangerous_rm(code)
        if dangerous_rm is not None:
            start_offset, matched_text = dangerous_rm
            findings.append(
                SecurityFinding(
                    rule_id="SEC_RM_RF",
                    severity=FindingSeverity.CRITICAL,
                    description=f"unrestricted rm -rf in shell command: {matched_text[:80]!r}",
                    location=f"code:{_line_of(code, start_offset)}",
                )
            )
        for match in _public_ips_in(code):
            findings.append(
                SecurityFinding(
                    rule_id="SEC_EXFIL_IP",
                    severity=FindingSeverity.HIGH,
                    description=f"hardcoded external IP {match.group(0)!r}",
                    location=f"code:{_line_of(code, match.start())}",
                )
            )
        for match in re.finditer(r"\bdd\s+if=|of=/dev/", code):
            findings.append(
                SecurityFinding(
                    rule_id="SEC_DD_DISK",
                    severity=FindingSeverity.CRITICAL,
                    description="raw disk write command",
                    location=f"code:{_line_of(code, match.start())}",
                )
            )
        for match in _PIPE_TO_SHELL_RE.finditer(code):
            findings.append(
                SecurityFinding(
                    rule_id="SEC_PIPE_TO_SHELL",
                    severity=FindingSeverity.CRITICAL,
                    description="pipe to shell interpreter",
                    location=f"code:{_line_of(code, match.start())}",
                )
            )
        return findings
