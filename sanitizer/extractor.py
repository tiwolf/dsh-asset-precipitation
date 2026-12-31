"""T2.1a structured asset parsing and schema standardization.

Deterministic rule-based extraction of a tool contract from a captured
payload:

* ``native_python`` — Python ``ast`` parse of the function signature, type
  annotations and docstring; JSON Schema ``input_schema``/``output_schema``
  are generated from the annotations. Parameters without an annotation fall
  back to a default-value inference or are marked untyped (``{"x-untyped":
  true}``), which keeps the asset at ``Draft`` status.
* ``mcp_tool`` / ``http_wrapper`` — JSON config passthrough with light
  normalization of the schema fields.
* ``cli_script`` / ``dsl_rule`` — JSON config with argument extraction when
  present, otherwise an untyped schema.

Extraction is pure and fast (P95 < 200 ms per asset on the benchmark set);
any malformed input raises :class:`ExtractionError`, which the Fail-Close
gate (:mod:`sanitizer.gate`) turns into a ``BLOCKED`` result.
"""

from __future__ import annotations

import ast
import hashlib
import json
import sys
from dataclasses import dataclass, field
from typing import Any

from core.models import Protocol, RawPayload

#: Plain type-annotation names mapped to JSON Schema primitive types.
_ANNOTATION_TYPE_MAP: dict[str, str] = {
    "int": "integer",
    "float": "number",
    "str": "string",
    "bool": "boolean",
    "list": "array",
    "dict": "object",
    "bytes": "string",
}

#: Schema marker for "type unknown" (JSON Schema has no ``any`` keyword).
UNTyped_SCHEMA: dict[str, Any] = {"x-untyped": True}

#: Contract summary head length (GOAL.md: <= 150 tokens, use chars as bound).
SUMMARY_MAX_CHARS = 150


class ExtractionError(ValueError):
    """Raised when a payload cannot be parsed into a contract."""


@dataclass(frozen=True)
class ExtractedContract:
    """Deterministic extraction result for one captured payload."""

    summary: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    dependencies: list[str] = field(default_factory=list)
    annotations_complete: bool = True
    function_name: str | None = None


def normalize_source(code: str) -> str:
    """AST-normalized source: comments and formatting stripped.

    Two captures with identical semantics but different comments or
    formatting normalize to the same string; the dedup exact tier (Session 4)
    and the asset fingerprint both build on this.

    :param code: raw Python source.
    :returns: stable ``ast.unparse`` rendering.
    :raises ExtractionError: when the source does not parse.
    """
    try:
        return ast.unparse(ast.parse(code))
    except SyntaxError as exc:
        raise ExtractionError(f"code does not parse: {exc}") from exc


def sha256_hex(text: str) -> str:
    """SHA-256 hex digest of ``text`` (64 lowercase hex chars)."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _annotation_to_schema(node: ast.expr | None) -> dict[str, Any] | None:
    """Map one annotation AST node to a JSON Schema fragment, or ``None``.

    Handles plain names, ``X | Y`` unions (nullable when ``None`` is one
    arm), ``Optional[X]``/``Union[...]`` subscripts and ``list[...]``/
    ``dict[...]`` parameterized generics. Anything more exotic yields
    ``None`` (caller marks the parameter untyped).
    """
    if node is None:
        return None
    if isinstance(node, ast.Constant) and node.value is None:
        return {"type": "null"}
    if isinstance(node, ast.Name):
        mapped = _ANNOTATION_TYPE_MAP.get(node.id)
        return {"type": mapped} if mapped else None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        left = _annotation_to_schema(node.left)
        right = _annotation_to_schema(node.right)
        if left is None or right is None:
            return None
        arms = [left, right]
        if {"type": "null"} in arms:
            non_null = [a for a in arms if a.get("type") != "null"]
            return {"anyOf": non_null, "nullable": True} if non_null else {"type": "null"}
        return {"anyOf": arms}
    if isinstance(node, ast.Subscript):
        value = node.value
        base = value.id if isinstance(value, ast.Name) else None
        if base == "list":
            inner = _annotation_to_schema(node.slice)  # type: ignore[arg-type]
            return {"type": "array", "items": inner} if inner else {"type": "array"}
        if base == "dict":
            return {"type": "object"}
        if base in ("Optional", "Union") and isinstance(node.slice, ast.Tuple):
            arms = [
                s for s in (_annotation_to_schema(e) for e in node.slice.elts) if s
            ]
            if not arms:
                return None
            if {"type": "null"} in arms:
                non_null = [a for a in arms if a.get("type") != "null"]
                return (
                    {"anyOf": non_null, "nullable": True}
                    if non_null
                    else {"type": "null"}
                )
            return {"anyOf": arms}
    return None


def _default_value_inference(value: ast.expr | None) -> dict[str, Any] | None:
    """Infer a basic JSON Schema type from a parameter default literal."""
    if value is None:
        return None
    if isinstance(value, ast.Constant):
        if isinstance(value.value, bool):
            return {"type": "boolean"}
        if isinstance(value.value, int):
            return {"type": "integer"}
        if isinstance(value.value, float):
            return {"type": "number"}
        if isinstance(value.value, str):
            return {"type": "string"}
        if value.value is None:
            return {"type": "null"}
    if isinstance(value, (ast.List, ast.Tuple)):
        return {"type": "array"}
    if isinstance(value, ast.Dict):
        return {"type": "object"}
    return None


def _extract_dependencies(tree: ast.Module) -> list[str]:
    """Top-level import roots minus the standard library, in source order."""
    deps: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root not in sys.stdlib_module_names and root not in deps:
                    deps.append(root)
        elif isinstance(node, ast.ImportFrom):
            if node.level:  # relative import: local package, not a dependency
                continue
            if node.module:
                root = node.module.split(".")[0]
                if root not in sys.stdlib_module_names and root not in deps:
                    deps.append(root)
    return deps


class AssetExtractor:
    """Deterministic payload → contract extractor (T2.1a)."""

    def extract(self, payload: RawPayload) -> ExtractedContract:
        """Extract one contract from ``payload``.

        :param payload: the captured raw payload of a precipitation event.
        :returns: the extracted contract.
        :raises ExtractionError: on unparsable code or malformed config JSON.
        """
        protocol = payload.protocol
        if protocol is Protocol.NATIVE_PYTHON:
            return self._extract_native_python(payload.code_or_config)
        if protocol in (Protocol.MCP_TOOL, Protocol.HTTP_WRAPPER, Protocol.CLI_SCRIPT, Protocol.DSL_RULE):
            return self._extract_json_protocol(payload)
        raise ExtractionError(f"unsupported protocol {protocol!r}")

    def _extract_native_python(self, code: str) -> ExtractedContract:
        """Parse a Python function signature into schema fragments."""
        try:
            tree = ast.parse(code)
        except SyntaxError as exc:
            raise ExtractionError(f"code does not parse: {exc}") from exc

        func: ast.FunctionDef | ast.AsyncFunctionDef | None = None
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                func = node
                break
        if func is None:
            raise ExtractionError("no top-level function definition found")

        properties: dict[str, Any] = {}
        required: list[str] = []
        complete = True
        args = func.args
        positional = list(args.posonlyargs) + list(args.args)
        defaults = list(args.defaults)
        pad = len(positional) - len(defaults)
        for index, arg in enumerate(positional):
            if arg.arg == "self":
                continue
            schema = _annotation_to_schema(arg.annotation)
            if schema is None:
                default_node = defaults[index - pad] if index >= pad else None
                schema = _default_value_inference(default_node)
                if schema is None:
                    schema = dict(UNTyped_SCHEMA)
                    complete = False
            properties[arg.arg] = schema
            if index < pad:  # no default assigned: required parameter
                required.append(arg.arg)
        for arg, default in zip(args.kwonlyargs, args.kw_defaults):
            schema = _annotation_to_schema(arg.annotation)
            if schema is None:
                schema = dict(UNTyped_SCHEMA)
                complete = False
            properties[arg.arg] = schema
            if default is None:
                required.append(arg.arg)
        if args.vararg is not None or args.kwarg is not None:
            complete = False

        output_schema = _annotation_to_schema(func.returns) or dict(UNTyped_SCHEMA)
        if output_schema is UNTyped_SCHEMA or "x-untyped" in output_schema:
            complete = False

        doc = ast.get_docstring(func)
        summary = (doc.strip().splitlines()[0] if doc else "") or func.name
        return ExtractedContract(
            summary=summary[:SUMMARY_MAX_CHARS],
            input_schema={
                "type": "object",
                "properties": properties,
                "required": required,
            },
            output_schema=output_schema,
            dependencies=_extract_dependencies(tree),
            annotations_complete=complete,
            function_name=func.name,
        )

    def _extract_json_protocol(self, payload: RawPayload) -> ExtractedContract:
        """Normalize an MCP/HTTP/CLI/DSL JSON config payload."""
        try:
            config = json.loads(payload.code_or_config)
        except json.JSONDecodeError as exc:
            raise ExtractionError(f"config is not valid JSON: {exc}") from exc
        if not isinstance(config, dict):
            raise ExtractionError("config JSON must be an object")

        protocol = payload.protocol
        dependencies = [str(d) for d in config.get("dependencies", []) if isinstance(d, str)]
        summary_raw = config.get("summary") or config.get("description")
        if isinstance(summary_raw, str) and summary_raw.strip():
            summary = summary_raw.strip().splitlines()[0][:SUMMARY_MAX_CHARS]
        elif protocol is Protocol.HTTP_WRAPPER and config.get("url"):
            summary = f"{config.get('method', 'GET')} {config['url']}"[:SUMMARY_MAX_CHARS]
        else:
            summary = payload.tool_name[:SUMMARY_MAX_CHARS]

        if protocol is Protocol.MCP_TOOL:
            input_schema = config.get("inputSchema")
            if not isinstance(input_schema, dict):
                input_schema = {"type": "object", "x-untyped": True}
            output_schema = config.get("outputSchema")
            if not isinstance(output_schema, dict):
                output_schema = dict(UNTyped_SCHEMA)
        elif protocol is Protocol.HTTP_WRAPPER:
            input_schema = self._http_input_schema(config)
            output_schema = config.get("response_schema")
            if not isinstance(output_schema, dict):
                output_schema = dict(UNTyped_SCHEMA)
        else:  # cli_script / dsl_rule
            arguments = config.get("arguments") or config.get("parameters")
            if isinstance(arguments, dict):
                input_schema = {"type": "object", "properties": arguments}
            elif isinstance(arguments, list):
                properties = {
                    str(a.get("name")): {"type": str(a.get("type", "string"))}
                    for a in arguments
                    if isinstance(a, dict) and a.get("name")
                }
                input_schema = {"type": "object", "properties": properties}
            else:
                input_schema = {"type": "object", "x-untyped": True}
            output_schema = dict(UNTyped_SCHEMA)

        complete = not any(
            "x-untyped" in schema for schema in (input_schema, output_schema)
        )
        return ExtractedContract(
            summary=summary,
            input_schema=input_schema,
            output_schema=output_schema,
            dependencies=dependencies,
            annotations_complete=complete,
            function_name=payload.tool_name,
        )

    @staticmethod
    def _http_input_schema(config: dict[str, Any]) -> dict[str, Any]:
        """Build the HTTP wrapper input schema from ``parameters``."""
        parameters = config.get("parameters")
        if isinstance(parameters, dict):
            return {"type": "object", "properties": parameters}
        if isinstance(parameters, list):
            properties: dict[str, Any] = {}
            for item in parameters:
                if isinstance(item, dict) and item.get("name"):
                    properties[str(item["name"])] = {
                        "type": str(item.get("type", "string"))
                    }
            return {"type": "object", "properties": properties}
        return {"type": "object", "x-untyped": True}