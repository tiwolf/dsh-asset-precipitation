"""T2.2 sensitive-information identification and redaction (dual engine).

Engine 1 — preset secret regexes: API keys (``sk-``/``ghp_``/``xoxb-``/
``AKIA``), Bearer tokens, PEM/OpenSSH private key headers, DB connection
strings with embedded credentials, secret-named assignments and dict
entries, and JWTs.

Engine 2 — Shannon high-entropy string detection: string literals whose
per-character entropy exceeds the configured threshold and that mix letters
with digits are treated as secrets even without a preset rule match.

Hits are replaced with ``${TOOL_<NAME>_<VAR>}`` placeholders and the
variable names are registered in ``RedactionResult.env_vars`` so the gate can
populate ``runtime.required_env_vars``. Hit metadata carries only the rule
id, a SHA-256 sample hash and the location — **never the plaintext** (the
Fail-Close logging rule of ARCHITECTURE_CONTRACTS.md §二.2).
"""

from __future__ import annotations

import ast
import hashlib
import math
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Callable

from core.models import SecretHitMeta

#: Placeholder prefix for every replaced secret.
PLACEHOLDER_PREFIX = "${TOOL_"

#: Preset secret rules: (rule_id, compiled regex, secret group or None).
#: ``None`` replaces the whole match; an integer replaces exactly that
#: positional group so the surrounding code stays valid.
SECRET_RULES: list[tuple[str, re.Pattern[str], int | None]] = [
    ("RULE_SK_KEY", re.compile(r"\bsk-(?:live-|test-)?[A-Za-z0-9\-]{16,}"), None),
    ("RULE_GHP_TOKEN", re.compile(r"\bghp_[A-Za-z0-9]{20,}"), None),
    ("RULE_XOXB_TOKEN", re.compile(r"\bxoxb-[A-Za-z0-9\-]{10,}"), None),
    ("RULE_AWS_KEY", re.compile(r"\bAKIA[0-9A-Z]{16}\b"), None),
    (
        "RULE_PEM_KEY",
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"
        ),
        None,
    ),
    ("RULE_URL_CRED", re.compile(r"\b[a-z][a-z0-9+]*://[^\s:@/]+:([^\s@]+)@"), 1),
    ("RULE_BEARER", re.compile(r"\bBearer\s+([A-Za-z0-9._\-]{10,})"), 1),
    ("RULE_JWT", re.compile(r"\beyJ([A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{5,})"), 1),
    (
        "RULE_SECRET_ASSIGN",
        re.compile(
            r"(?i)([A-Za-z_]*(?:API_KEY|API_SECRET|SECRET|PASSWORD|PASSWD|PWD|TOKEN|SIGNING_KEY|ACCESS_KEY|PRIVATE_KEY|CREDENTIAL)"
            r"[A-Za-z_]*\s*=\s*[\"'])([^\"']{4,})([\"'])"
        ),
        2,
    ),
    (
        "RULE_DICT_SECRET",
        re.compile(
            r"(?i)([\"'][A-Za-z_]*(?:API_KEY|API_SECRET|SECRET|PASSWORD|PASSWD|PWD|TOKEN|ACCESS_KEY|PRIVATE_KEY|CREDENTIAL)"
            r"[A-Za-z_]*[\"']\s*:\s*[\"'])([^\"']{4,})([\"'])"
        ),
        2,
    ),
    (
        "RULE_SECRET_ASSIGN_UNQUOTED",
        re.compile(
            r"(?i)(\b[A-Za-z_]*(?:API_KEY|API_SECRET|SECRET|PASSWORD|PASSWD|PWD|TOKEN|SIGNING_KEY|ACCESS_KEY|PRIVATE_KEY|CREDENTIAL)"
            r"[A-Za-z_]*\s*=\s*)(?![\"'])([A-Za-z0-9_\-+=!/@#%^&*.]{4,})"
        ),
        2,
    ),
]

#: Fallback ``<VAR>`` name per rule when the match is not an assignment.
_RULE_VAR_FALLBACK: dict[str, str] = {
    "RULE_BEARER": "AUTH_TOKEN",
    "RULE_URL_CRED": "DB_URI",
    "RULE_PEM_KEY": "PRIVATE_KEY",
    "RULE_JWT": "JWT_TOKEN",
    "RULE_SK_KEY": "API_KEY",
    "RULE_GHP_TOKEN": "API_TOKEN",
    "RULE_XOXB_TOKEN": "API_TOKEN",
    "RULE_AWS_KEY": "AWS_ACCESS_KEY",
    "RULE_HIGH_ENTROPY": "SECRET",
    "RULE_SECRET_ASSIGN": "SECRET_VALUE",
    "RULE_DICT_SECRET": "SECRET_VALUE",
    "RULE_SECRET_ASSIGN_UNQUOTED": "SECRET_VALUE",
}

_ASSIGN_LOOKBEHIND = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*=\s*[\"']?[\"']?\s*$")


def shannon_entropy(text: str) -> float:
    """Shannon entropy of ``text`` in bits per character."""
    if not text:
        return 0.0
    counts = Counter(text)
    length = len(text)
    return -sum((c / length) * math.log2(c / length) for c in counts.values())


@dataclass
class RedactConfig:
    """Tunable thresholds of the dual-engine redactor (no hidden defaults)."""

    entropy_threshold: float = 4.5
    min_entropy_len: int = 20
    residual_entropy_threshold: float = 4.0
    residual_min_len: int = 24
    max_regex_pass_ms: float = 2000.0


@dataclass
class RedactionResult:
    """Output of :meth:`SecretRedactor.redact`."""

    text: str
    hits: list[SecretHitMeta] = field(default_factory=list)
    env_vars: list[str] = field(default_factory=list)


def _sanitize_var(name: str) -> str:
    """Uppercase ``name`` into a shell/env-safe token."""
    return re.sub(r"[^A-Z0-9]+", "_", name.upper()).strip("_") or "SECRET"


def _is_entropy_candidate(value: str, threshold: float, min_len: int) -> bool:
    """True when ``value`` looks like a high-entropy secret literal."""
    if len(value) < min_len or PLACEHOLDER_PREFIX in value:
        return False
    if not (any(c.isdigit() for c in value) and any(c.isalpha() for c in value)):
        return False
    return shannon_entropy(value) >= threshold


class SecretRedactor:
    """Dual-engine redactor: preset regexes first, Shannon entropy second."""

    def __init__(self, config: RedactConfig | None = None) -> None:
        self.config = config or RedactConfig()

    # -- public API ---------------------------------------------------------

    def redact(self, code: str, tool_name: str, deadline: float | None = None) -> RedactionResult:
        """Redact every secret found in ``code``.

        :param code: raw source that may contain hardcoded secrets.
        :param tool_name: asset name used to build placeholder variable names.
        :param deadline: ``time.monotonic()`` instant after which the engine
            stops early; the Fail-Close gate treats a missed deadline as an
            engine failure.
        :returns: redacted text, hit metadata (no plaintext) and registered
            environment variable names.
        """
        base_var = _sanitize_var(tool_name)[:24].strip("_") or "TOOL"
        hits: list[SecretHitMeta] = []
        env_vars: list[str] = []
        used_vars: set[str] = set()

        def var_name(rule_id: str, match: re.Match[str], match_start: int) -> str:
            assign = _ASSIGN_LOOKBEHIND.search(code[:match_start][-64:])
            base = assign.group(1) if assign else _RULE_VAR_FALLBACK.get(rule_id, "SECRET")
            base = _sanitize_var(base)
            candidate = f"{base_var}_{base}"
            index = 2
            while candidate in used_vars:
                candidate = f"{base_var}_{base}_{index}"
                index += 1
            used_vars.add(candidate)
            return candidate

        out = code
        started = time.monotonic()
        for rule_id, pattern, secret_group in SECRET_RULES:
            if deadline is not None and time.monotonic() > deadline:
                raise TimeoutError("redaction engine exceeded its deadline")
            source = out

            def _sub(
                match: re.Match[str],
                rule_id: str = rule_id,
                secret_group: int | None = secret_group,
                source: str = source,
            ) -> str:
                if secret_group is None:
                    value = match.group(0)
                else:
                    value = match.group(secret_group)
                if not value or PLACEHOLDER_PREFIX in value:
                    return match.group(0)  # empty or already redacted upstream
                if secret_group is not None:
                    assign = _ASSIGN_LOOKBEHIND.search(source[: match.start(secret_group)][-80:])
                    if assign is None and rule_id == "RULE_SECRET_ASSIGN_UNQUOTED":
                        # `export NAME=value` and other prefix forms: derive the
                        # variable name from the captured assignment prefix.
                        prefix = match.group(0)[: match.start(secret_group) - match.start(0)]
                        key = re.search(r"([A-Za-z_][A-Za-z0-9_]*)\s*=\s*$", prefix)
                        assign = key
                    base_name = assign.group(1) if assign else _RULE_VAR_FALLBACK.get(rule_id, "SECRET")
                else:
                    base_name = _RULE_VAR_FALLBACK.get(rule_id, "SECRET")
                base_sanitized = _sanitize_var(base_name)
                candidate = f"{base_var}_{base_sanitized}"
                index = 2
                while candidate in used_vars:
                    candidate = f"{base_var}_{base_sanitized}_{index}"
                    index += 1
                used_vars.add(candidate)
                var = candidate
                env_vars.append(f"TOOL_{var}")
                hits.append(
                    SecretHitMeta(
                        rule_id=rule_id,
                        sample_hash=hashlib.sha256(value.encode("utf-8")).hexdigest(),
                        placeholder=f"{PLACEHOLDER_PREFIX}{var}}}",
                        location=f"code:{code[: match.start()].count(chr(10)) + 1}",
                    )
                )
                placeholder = f"{PLACEHOLDER_PREFIX}{var}}}"
                if secret_group is None:
                    return placeholder
                whole = match.group(0)
                start = match.start(secret_group) - match.start(0)
                end = match.end(secret_group) - match.start(0)
                return whole[:start] + placeholder + whole[end:]

            out = pattern.sub(_sub, out)

        # Engine 2: entropy sweep over the regex-redacted text.
        out = self._entropy_sweep(out, base_var, hits, env_vars, used_vars, deadline)
        if time.monotonic() - started > self.config.max_regex_pass_ms:
            raise TimeoutError("redaction pass exceeded max duration")
        return RedactionResult(text=out, hits=hits, env_vars=env_vars)

    def scan_residual(self, text: str) -> list[str]:
        """Second-pass scan for secrets the redaction missed.

        Runs the entropy engine at the (lower) residual threshold over the
        already-redacted text and re-applies every preset rule; any surviving
        candidate is a redaction miss.

        :param text: redacted source produced by :meth:`redact`.
        :returns: list of candidate literals (never plaintext secrets from
            the original input — only post-redaction survivors).
        """
        found = [
            literal
            for literal in _iter_string_literals(text)
            if _is_entropy_candidate(
                literal, self.config.residual_entropy_threshold, self.config.residual_min_len
            )
        ]
        for _rule_id, pattern, secret_group in SECRET_RULES:
            for match in pattern.finditer(text):
                value = match.group(0) if secret_group is None else match.group(secret_group)
                if value and PLACEHOLDER_PREFIX not in value and value not in found:
                    found.append(value)
        return found

    # -- internals ------------------------------------------------------------

    def _entropy_sweep(
        self,
        text: str,
        base_var: str,
        hits: list[SecretHitMeta],
        env_vars: list[str],
        used_vars: set[str],
        deadline: float | None,
    ) -> str:
        """Replace high-entropy literals missed by the regex engine."""
        out = text
        replacements: list[tuple[int, int, str]] = []
        for match in re.finditer(r"([\"'])([^\"'\n]{20,})\1", text):
            value = match.group(2)
            if not _is_entropy_candidate(
                value, self.config.entropy_threshold, self.config.min_entropy_len
            ):
                continue
            var = f"{base_var}_SECRET{len(hits) + 1}"
            index = 2
            while var in used_vars:
                var = f"{base_var}_SECRET{len(hits) + 1}_{index}"
                index += 1
            used_vars.add(var)
            env_vars.append(f"TOOL_{var}")
            hits.append(
                SecretHitMeta(
                    rule_id="RULE_HIGH_ENTROPY",
                    sample_hash=hashlib.sha256(value.encode("utf-8")).hexdigest(),
                    placeholder=f"{PLACEHOLDER_PREFIX}{var}}}",
                    location=f"code:{text[: match.start()].count(chr(10)) + 1}",
                )
            )
            replacements.append(
                (match.start(2), match.end(2), f"{PLACEHOLDER_PREFIX}{var}}}")
            )
        for start, end, placeholder in reversed(replacements):
            out = out[:start] + placeholder + out[end:]
        if deadline is not None and time.monotonic() > deadline:
            raise TimeoutError("entropy sweep exceeded its deadline")
        return out


def _iter_string_literals(code: str) -> list[str]:
    """All string literals in ``code`` (AST when parseable, regex fallback).

    Docstrings are excluded: they are prose, not embedded secrets, and
    English sentences can otherwise cross the entropy threshold.
    """
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return [m.group(2) for m in re.finditer(r"([\"'])([^\"'\n]*)\1", code)]
    docstring_ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(
            node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        ):
            body = node.body  # type: ignore[attr-defined]
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                docstring_ids.add(id(body[0].value))
    literals: list[str] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in docstring_ids
        ):
            literals.append(node.value)
    return literals
