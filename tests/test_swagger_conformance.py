r"""Conformance check: every hand-written API call matches Stalwart's OpenAPI spec.

Stalwart's management API parses query strings by name and drops anything it
does not recognise, so a wrong wire name is invisible: the call still returns
200 and the filter simply never applies. `reschedule_messages` shipped for
months sending `?filter=`, which the bulk handler never reads, so it silently
rescheduled the entire queue instead of the matching subset. Neither the type
system nor a smoke test can see that class of bug, so this test reads every
registered op in `stalwart_mcp.tools` off its own AST and asserts each call's
method, path, query-param names and body-field names against Stalwart's spec.

Spec provenance: `stalwart-openapi.json` next to this file is
`api/v1/openapi.yml` at tag `_SPEC_TAG` of the upstream repo, converted from
YAML to JSON so the gate needs no YAML dependency. Regenerate it byte-for-byte
with:

    curl -sSL https://raw.githubusercontent.com/stalwartlabs/stalwart/v0.15.5/api/v1/openapi.yml \
      | uv run --with pyyaml python -c \
        "import json,sys,yaml; json.dump(yaml.safe_load(sys.stdin), sys.stdout, indent=2, sort_keys=True); print()" \
      > tests/stalwart-openapi.json

It is vendored rather than fetched because this repo's `dev.py check` (and the
pre-commit hook behind it) runs the whole suite, which must stay offline and
deterministic, and because a bump then shows up as a reviewable diff.

Why the pin is v0.15.5 and not `main`: Stalwart 0.16 deleted the management
REST API this server is built on (`crates/http/src/management/` is gone) and
moved management to JMAP, shrinking the published spec from 51 paths to 11.
v0.15.5 is the last release whose spec describes the surface these ops call.
Bumping past it is not a spec refresh, it is a rewrite of `tools.py`.

Spec paths are relative to the path component of `servers[0].url`, which
`_spec_prefix` re-attaches so they line up with the paths the ops pass to the
client.

Two checks the Gitea sibling of this test carries are deliberately absent
because Stalwart's spec makes them dead code, and each is replaced by a guard
that fails once the assumption stops holding:

- Literal-vs-enum comparison: the spec declares no enum anywhere
  (see `test_spec_declares_no_enums_on_endpoints_we_call`);
- required-query-param checking: the spec marks no query param required
  (see `test_spec_marks_no_query_param_required`).
"""

from __future__ import annotations

import ast
import functools
import inspect
import json
import re
import textwrap
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeGuard
from urllib.parse import urlsplit

import pytest

from stalwart_mcp import server, tools

_SPEC_TAG = "v0.15.5"
_SPEC_PATH = Path(__file__).parent / "stalwart-openapi.json"

# Ops whose call shape the extractor below cannot read. ONLY code shapes belong
# here - never a name mismatch, which is the whole point of this test.
#
# Since Stalwart 0.16 the management surface is JMAP, so most ops route through
# the module's JMAP helpers instead of the REST client verbs this extractor
# reads. Those calls are not unchecked: tests/test_jmap_conformance.py reads
# the same op sources and validates every JMAP call against the 0.16 registry
# grammar (cataloged object types, no query on singletons, dispatchable
# Action/Task variants).
_JMAP_LAYER = (
    "routes through the JMAP registry helpers (_query/_get/_query_get/_set/"
    "_action/_task) or the client's JMAP/upload methods; validated against the "
    "0.16 registry grammar in tests/test_jmap_conformance.py"
)
UNANALYZABLE_OK: dict[str, str] = {
    op: _JMAP_LAYER
    for op in (
        # read
        "get_objects", "query_objects", "list_principals", "show_principal",
        "get_dns_records", "get_queue_status", "list_queue_messages",
        "show_queue_message", "list_queued_reports", "list_dmarc_reports",
        "list_tls_reports", "list_arf_reports", "list_dkim_signatures",
        "list_logs", "list_metrics", "list_traces", "show_trace", "list_tasks",
        "list_deleted_messages", "list_blocked_ips",
        # write
        "set_objects", "create_principal", "update_principal", "start_queue",
        "stop_queue", "reschedule_message", "reschedule_messages",
        "generate_dkim", "publish_dns", "train_spam", "train_ham",
        "classify_spam", "restore_deleted_messages", "change_password",
        "block_ip",
        # delete
        "delete_principal", "destroy_objects", "delete_queue_message",
        "delete_queue_messages",
        # admin
        "reload_config", "reload_certificates", "reload_lookup_stores",
        "reload_blocked_ips", "update_apps", "invalidate_caches",
        "validate_dmarc", "run_maintenance",
    )
}

# Ops with no wire call of their own: they only drive other registered ops,
# whose calls are checked in their own right.
NO_WIRE_CALL_OK: frozenset[str] = frozenset({
    # Static catalog lookup; the catalogs themselves are checked in
    # tests/test_jmap_conformance.py.
    "list_object_types",
})


@dataclass(frozen=True)
class _SpecGap:
    """One call an op deliberately makes to an endpoint the spec does not cover.

    The method and path are pinned, not just the op name: a waiver that covered
    the whole op would also excuse a typo in the very path it documents.
    """

    method: str
    path: str
    why: str


# Reviewed entries only. The conformance test fails if the endpoint reappears in
# the spec, and if the op stops making exactly this call.
SPEC_GAPS: dict[str, _SpecGap] = {
    "stalwart_version": _SpecGap(
        "GET",
        "/healthz/live",
        "the anonymous liveness probe routed in crates/http/src/request.rs, "
        "outside the /api management surface the spec documents",
    ),
    "get_delivery_token": _SpecGap(
        "GET",
        "/api/token/delivery",
        "0.16 endpoint (crates/http/src/api/mod.rs) issuing short-lived tokens "
        "for the live SSE streams; the pinned spec predates it",
    ),
    "get_metrics_token": _SpecGap(
        "GET",
        "/api/token/metrics",
        "0.16 endpoint (crates/http/src/api/mod.rs) issuing short-lived tokens "
        "for the live SSE streams; the pinned spec predates it",
    ),
    "get_tracing_token": _SpecGap(
        "GET",
        "/api/token/tracing",
        "0.16 endpoint (crates/http/src/api/mod.rs) issuing short-lived tokens "
        "for the live SSE streams; the pinned spec predates it",
    ),
}


@dataclass(frozen=True)
class _QueryWaiver:
    """One endpoint where the pinned spec disagrees with the server's own code.

    `phantom` names params the spec advertises that the handler never reads;
    `accept` names params the handler reads that the spec omits. Scoped to a
    single method and path so a second call in the same op is not exempted, and
    both halves are enforced in `test_spec_wrong_query_waivers_are_not_stale`,
    so an entry can only shrink.
    """

    method: str
    path: str
    phantom: frozenset[str]
    accept: frozenset[str]
    why: str


# Endpoints where the spec is wrong about query params, justified against the
# Rust source at _SPEC_TAG. Trusting the spec here would re-introduce the exact
# silent-ignore bug this module exists to catch, so the waiver is explicit
# rather than a special case buried in the matcher.
# No surviving REST call currently disagrees with the pinned spec; the entry
# for the old PATCH /api/queue/messages went away with the endpoint itself
# (queue management is JMAP x:QueuedMessage/set since 0.16).
SPEC_WRONG_QUERY: dict[str, _QueryWaiver] = {}

# Client verb -> HTTP method.
_CLIENT_VERBS = {
    "get": "GET",
    "get_text": "GET",
    "post": "POST",
    "put": "PUT",
    "patch": "PATCH",
    "delete": "DELETE",
}

# Client kwargs that carry no request-payload names.
_NO_PAYLOAD_KWARGS = frozenset({"headers"})

# Kwargs carrying a body with no field names to check at all (raw bytes/text).
_RAW_BODY_KWARGS = frozenset({"content"})

# Annotation -> the JSON type a whole-parameter payload serialises to. Anything
# else handed straight to json=/params= is a bug, not a passthrough, and stays
# unreadable.
_JSON_CONTAINERS: dict[Any, str] = {list: "array", dict: "object"}

# Call plumbing the extractor already models; everything else that reaches
# these markers inside a helper is a wire call hiding from the check.
_PLUMBING = frozenset({"_get_client"})
_WIRE_MARKER = re.compile(r"_get_client\(|httpx\.")


@functools.cache
def _hits_wire(target: Callable[..., Any]) -> bool:
    """True if `target` reaches the wire, directly or through another helper.

    Transitive on purpose: every op in this module hands its response to a
    helper (`_ok`, `_slim_list`), so a depth-1 check would let a call one level
    further down hide from the extractor completely.
    """
    return _reaches_wire(target, frozenset())


def _reaches_wire(target: Callable[..., Any], seen: frozenset[str]) -> bool:
    # getsource failing here is a loud test error by design: an unreadable
    # helper cannot be assumed clean.
    source = inspect.getsource(target)
    if _WIRE_MARKER.search(source):
        return True
    seen = seen | {target.__name__}
    for node in ast.walk(ast.parse(textwrap.dedent(source))):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
            continue
        callee = getattr(tools, node.func.id, None)
        # Registered ops are checked in their own right, cycles end the walk.
        if node.func.id in seen or not inspect.isfunction(callee):
            continue
        if not hasattr(callee, "_mcp_group") and _reaches_wire(callee, seen):
            return True
    return False


@dataclass(frozen=True)
class _WireCall:
    """One outbound HTTP call, as read off the source of an op."""

    method: str
    path: str
    query: frozenset[str]
    body: frozenset[str]
    # JSON type of a whole-parameter body ("array"/"object"), None otherwise.
    body_kind: str | None = None

    @property
    def endpoint(self) -> tuple[str, str]:
        return self.method, self.path


# Stand-in for a call the extractor gave up on; dropped with the rest once the
# op is marked unreadable.
_UNREADABLE = _WireCall("", "", frozenset(), frozenset())


def _is_named(node: ast.expr | None, name: str) -> bool:
    return isinstance(node, ast.Name) and node.id == name


def _is_call_to(node: ast.AST | None, name: str) -> TypeGuard[ast.Call]:
    return isinstance(node, ast.Call) and _is_named(node.func, name)


# -- AST extraction ---------------------------------------------------------


class _OpExtractor:
    """Reads the wire calls an op makes straight off its source.

    Every shape outside the grammar records a reason in `blocked` and the op is
    reported as unanalyzable rather than half-checked.
    """

    def __init__(self, fn: Callable[..., Any]) -> None:
        self.annotations = {
            name: param.annotation for name, param in inspect.signature(fn).parameters.items()
        }
        tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
        self.stmts: list[ast.stmt] = tree.body[0].body  # type: ignore[attr-defined]
        self.blocked: str | None = None
        self.clients: set[str] = set()

    def calls(self) -> list[_WireCall]:
        self.clients = self._client_bindings()
        found: list[_WireCall] = []
        attr_nodes: list[ast.Attribute] = []
        called: set[int] = set()
        receivers: set[int] = set()
        for node in self._walk():
            if isinstance(node, ast.Attribute) and self._is_client(node.value):
                attr_nodes.append(node)
                receivers.add(id(node.value))
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            if isinstance(fn, ast.Attribute) and self._is_client(fn.value):
                called.add(id(fn))
                found.append(self._from_client(node, fn.attr))
            elif isinstance(fn, ast.Name):
                self._check_helper(fn.id)
        # A client method that is referenced but never called here is handed to
        # something else, which then makes the request out of sight.
        for attr in attr_nodes:
            if id(attr) not in called:
                self._block(f"client method {attr.attr!r} is passed around, not called here")
        self._check_no_escape(receivers)
        return [] if self.blocked else found

    def _client_bindings(self) -> set[str]:
        """Local names bound to the client, so calls through them are still read."""
        names: set[str] = set()
        for node in self._walk():
            targets: list[ast.expr] = []
            if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
                if not _is_call_to(node.value, "_get_client"):
                    continue
                targets = list(node.targets) if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    names.add(target.id)
                else:
                    self._block("the client is bound to something other than a plain name")
        return names

    def _check_no_escape(self, receivers: set[int]) -> None:
        """Block if a bound client is used as anything but a call receiver."""
        for node in self._walk():
            if not (isinstance(node, ast.Name) and node.id in self.clients):
                continue
            if isinstance(node.ctx, ast.Store) or id(node) in receivers:
                continue
            self._block(f"the client bound to {node.id!r} escapes this op")

    def _is_client(self, node: ast.expr | None) -> bool:
        return _is_call_to(node, "_get_client") or (
            isinstance(node, ast.Name) and node.id in self.clients
        )

    def _check_helper(self, name: str) -> None:
        """Block ops whose helpers hit the wire where this test cannot see."""
        if name in _PLUMBING:
            return
        target = getattr(tools, name, None)
        # Registered ops another op drives are checked in their own right.
        if not inspect.isfunction(target) or hasattr(target, "_mcp_group"):
            return
        if _hits_wire(target):
            self._block(f"calls {name}(), which makes HTTP calls this extractor cannot read")

    def _walk(self) -> Iterator[ast.AST]:
        for stmt in self.stmts:
            yield from ast.walk(stmt)

    def _block(self, reason: str) -> None:
        if self.blocked is None:
            self.blocked = reason

    # -- literals -----------------------------------------------------------

    def _const_str(self, node: ast.expr | None) -> str:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        self._block(f"expected a string literal, found {type(node).__name__}")
        return ""

    def _dict_keys(self, node: ast.Dict) -> set[str]:
        if any(key is None for key in node.keys):
            self._block("dict literal uses ** unpacking")
            return set()
        return {self._const_str(key) for key in node.keys}

    # -- name derivation ----------------------------------------------------

    def _passthrough_kind(self, value: ast.expr) -> str | None:
        """JSON type of a whole-parameter payload, None if it is not one.

        A list/dict parameter forwarded as the payload carries no static names:
        its keys come from the MCP caller, so there is nothing to typo. The
        container type still is checkable, and is compared against the spec.
        """
        if not isinstance(value, ast.Name):
            return None
        return _JSON_CONTAINERS.get(self.annotations.get(value.id))

    def _payload_names(self, value: ast.expr | None) -> set[str]:
        if value is None or (isinstance(value, ast.Constant) and value.value is None):
            return set()
        if isinstance(value, ast.Dict):
            return self._dict_keys(value)
        if isinstance(value, ast.Name):
            return self._resolve_dict_var(value.id)
        self._block(f"payload is a {type(value).__name__}, not a readable dict")
        return set()

    def _resolve_dict_var(self, name: str) -> set[str]:
        """Union of the keys a local dict variable can end up carrying."""
        keys: set[str] = set()
        assigned = False
        for node in self._walk():
            targets: list[ast.expr] = []
            value: ast.expr | None = None
            if isinstance(node, ast.Assign):
                targets, value = list(node.targets), node.value
            elif isinstance(node, ast.AnnAssign):
                targets, value = [node.target], node.value
            elif isinstance(node, ast.AugAssign) and _is_named(node.target, name):
                self._block(f"augmented assignment to {name!r}")
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and _is_named(node.func.value, name)
            ):
                self._block(f"{name}.{node.func.attr}() mutates the payload")
            for target in targets:
                if _is_named(target, name):
                    keys |= self._initial_keys(value)
                    assigned = True
                elif isinstance(target, ast.Subscript) and _is_named(target.value, name):
                    keys.add(self._const_str(target.slice))
        if not assigned:
            self._block(f"no assignment to {name!r} found in the op")
        return keys

    def _initial_keys(self, value: ast.expr | None) -> set[str]:
        if isinstance(value, ast.Dict):
            return self._dict_keys(value)
        self._block(f"dict built from a {type(value).__name__}, not a literal")
        return set()

    # -- call shapes --------------------------------------------------------

    def _from_client(self, node: ast.Call, verb: str) -> _WireCall:
        method = _CLIENT_VERBS.get(verb)
        if method is None:
            self._block(f"unknown client method {verb!r}")
            return _UNREADABLE
        if len(node.args) != 1:
            self._block(f"{verb}() is not called as {verb}(path, ...)")
            return _UNREADABLE
        path = self._path(node.args[0])
        query: set[str] = set()
        body: set[str] = set()
        body_kind: str | None = None
        for kw in node.keywords:
            if kw.arg == "params":
                # A query string is a mapping; a list parameter here is a bug.
                if self._passthrough_kind(kw.value) == "object":
                    continue
                query |= self._payload_names(kw.value)
            elif kw.arg == "json":
                body_kind = self._passthrough_kind(kw.value)
                if body_kind is None:
                    body |= self._payload_names(kw.value)
            elif kw.arg not in _RAW_BODY_KWARGS and kw.arg not in _NO_PAYLOAD_KWARGS:
                self._block(f"{verb}() carries a payload in {kw.arg!r}")
        return _WireCall(method, path, frozenset(query), frozenset(body), body_kind)

    def _path(self, node: ast.expr) -> str:
        if isinstance(node, ast.Constant):
            return self._const_str(node)
        if not isinstance(node, ast.JoinedStr):
            self._block(f"path is a {type(node).__name__}, not a literal")
            return ""
        parts = []
        for piece in node.values:
            if isinstance(piece, ast.Constant):
                parts.append(str(piece.value))
            elif isinstance(piece, ast.FormattedValue) and isinstance(piece.value, ast.Name):
                parts.append("{" + piece.value.id + "}")
            else:
                self._block("path f-string interpolates an expression")
                return ""
        return "".join(parts)


@dataclass(frozen=True)
class _Ops:
    analyzed: dict[str, list[_WireCall]]
    unanalyzable: dict[str, str]
    no_wire_call: list[str]


@functools.lru_cache(maxsize=1)
def _extract_ops() -> _Ops:
    analyzed: dict[str, list[_WireCall]] = {}
    unanalyzable: dict[str, str] = {}
    no_wire_call: list[str] = []
    members = inspect.getmembers(
        tools, lambda o: inspect.isfunction(o) and hasattr(o, "_mcp_group")
    )
    for name, fn in sorted(members):
        extractor = _OpExtractor(fn)
        calls = extractor.calls()
        if extractor.blocked:
            unanalyzable[name] = extractor.blocked
        elif calls:
            analyzed[name] = calls
        else:
            no_wire_call.append(name)
    return _Ops(analyzed, unanalyzable, no_wire_call)


# -- Spec index -------------------------------------------------------------


_PLACEHOLDER_PART = re.compile(r"^\{\w+\}$")


def _segments(path: str) -> list[str | None]:
    """Split into /-segments; a whole-segment placeholder becomes None.

    Composite segments (`{sha}.diff`) are not modelled: no path here has one,
    and one that appeared would simply match nothing and fail loudly.
    """
    return [
        None if _PLACEHOLDER_PART.match(seg) else seg for seg in path.strip("/").split("/")
    ]


def _matches(ours: list[str | None], spec: list[str | None]) -> bool:
    """A spec placeholder accepts anything; a literal spec segment needs itself."""
    return len(ours) == len(spec) and all(
        spec_seg is None or our_seg == spec_seg for our_seg, spec_seg in zip(ours, spec)
    )


@dataclass(frozen=True)
class _Endpoint:
    query: frozenset[str]
    required_query: frozenset[str]
    body: frozenset[str]
    enum_query: frozenset[str]
    # Top-level JSON type of the request body, None when absent or ambiguous.
    body_type: str | None


class _Spec:
    """Accepted query/body names per (path template, method), matched structurally."""

    def __init__(self, spec: dict[str, Any], prefix: str) -> None:
        self._schemas: dict[str, Any] = (spec.get("components") or {}).get("schemas") or {}
        paths = {prefix + path: item for path, item in spec["paths"].items()}
        self._paths = frozenset(paths)
        self._templates = [(path, _segments(path)) for path in paths]
        self.endpoints: dict[tuple[str, str], _Endpoint] = {}
        for path, item in paths.items():
            for method, operation in item.items():
                if isinstance(operation, dict):
                    self.endpoints[path, method.upper()] = self._endpoint(operation)

    def _endpoint(self, operation: dict[str, Any]) -> _Endpoint:
        query: set[str] = set()
        required: set[str] = set()
        enums: set[str] = set()
        for param in operation.get("parameters") or []:
            if param.get("in") != "query":
                continue
            query.add(param["name"])
            if param.get("required"):
                required.add(param["name"])
            schema = param.get("schema") or {}
            # Formal enums only; prose-documented value sets are not
            # machine-checkable and are skipped.
            if schema.get("enum") or (schema.get("items") or {}).get("enum"):
                enums.add(param["name"])
        body: set[str] = set()
        types: set[str] = set()
        for media in ((operation.get("requestBody") or {}).get("content") or {}).values():
            schema = media.get("schema") or {}
            body |= self._properties(schema)
            declared = self._body_type(schema)
            if declared:
                types.add(declared)
        return _Endpoint(
            frozenset(query),
            frozenset(required),
            frozenset(body),
            frozenset(enums),
            types.pop() if len(types) == 1 else None,
        )

    def _resolve(self, schema: dict[str, Any], depth: int) -> dict[str, Any]:
        ref = schema.get("$ref") if isinstance(schema, dict) else None
        if not ref or depth > 8:
            return schema if isinstance(schema, dict) else {}
        return self._resolve(self._schemas.get(ref.rsplit("/", 1)[-1]) or {}, depth + 1)

    def _body_type(self, schema: dict[str, Any], depth: int = 0) -> str | None:
        declared = self._resolve(schema, depth).get("type")
        return declared if isinstance(declared, str) else None

    def _properties(self, schema: dict[str, Any], depth: int = 0) -> set[str]:
        if depth > 8 or not isinstance(schema, dict):
            return set()
        schema = self._resolve(schema, depth)
        names = set(schema.get("properties") or {})
        # An array body carries its field names one level down, in items.
        names |= self._properties(schema.get("items") or {}, depth + 1)
        for combinator in ("allOf", "oneOf", "anyOf"):
            for member in schema.get(combinator) or []:
                names |= self._properties(member, depth + 1)
        return names

    def _pool(self, path: str) -> list[str]:
        # An exact template match is unambiguous by construction; structural
        # matching is the fallback for paths whose placeholders differ.
        if path in self._paths:
            return [path]
        ours = _segments(path)
        return [p for p, template in self._templates if _matches(ours, template)]

    def candidates(self, path: str, method: str) -> list[str]:
        return [p for p in self._pool(path) if (p, method) in self.endpoints]

    def describe_pool(self, path: str) -> str:
        known = sorted(
            f"{m} {p}" for p in self._pool(path) for (p2, m) in self.endpoints if p2 == p
        )
        return ", ".join(known) if known else "nothing with this path shape"


def _spec_prefix(document: dict[str, Any]) -> str:
    """The base path every spec path hangs off, read from servers[0].url."""
    servers = document.get("servers") or []
    url = servers[0].get("url", "") if servers else ""
    prefix = urlsplit(url).path.rstrip("/")
    assert prefix, (
        f"{_SPEC_PATH.name} declares no base path in servers[0].url ({url!r}); "
        "spec paths cannot be lined up with the paths the ops call"
    )
    return prefix


@pytest.fixture(scope="session")
def spec() -> _Spec:
    document = json.loads(_SPEC_PATH.read_text(encoding="utf-8"))
    # A truncated or wrong file would otherwise read as "every endpoint is
    # missing" - one clear failure beats one per op.
    assert document.get("openapi", "").startswith("3.") and document.get("paths"), (
        f"{_SPEC_PATH.name} is not an OpenAPI 3 document; regenerate it from the "
        f"Stalwart tree at {_SPEC_TAG}"
    )
    return _Spec(document, _spec_prefix(document))


def _gap_of(op: str, call: _WireCall) -> _SpecGap | None:
    gap = SPEC_GAPS.get(op)
    return gap if gap and (gap.method, gap.path) == call.endpoint else None


def _checked_calls() -> Iterator[tuple[str, _WireCall]]:
    """Every analyzed call whose endpoint is expected to be in the spec."""
    for op, calls in sorted(_extract_ops().analyzed.items()):
        yield from ((op, call) for call in calls if _gap_of(op, call) is None)


def _waived_query(op: str, call: _WireCall) -> frozenset[str]:
    waiver = SPEC_WRONG_QUERY.get(op)
    if waiver and (waiver.method, waiver.path) == call.endpoint:
        return waiver.accept
    return frozenset()


# -- Tests ------------------------------------------------------------------


def test_every_exposed_operation_is_checked() -> None:
    """Ops are discovered by an attribute, so renaming the registry marker would
    silently empty this whole suite. Anchor discovery to what the server exposes."""
    ops = _extract_ops()
    discovered = set(ops.analyzed) | set(ops.unanalyzable) | set(ops.no_wire_call)
    covered = {server._to_pascal(name) for name in discovered}
    # Group meta-tools dispatch to grouped ops; anything else registered
    # directly is a ROOT op and is exposed under its own name.
    root_tools = set(server.mcp._tool_manager._tools) - set(server._group_ops)
    exposed = {op for group in server._group_ops.values() for op in group} | {
        server._to_pascal(name) for name in root_tools
    }
    missing = sorted(exposed - covered)
    assert exposed and not missing, (
        f"{len(missing)} operation(s) the server exposes are invisible to this "
        f"conformance test: {missing}"
    )


def test_every_unanalyzable_op_is_allowlisted() -> None:
    unknown = {
        name: reason
        for name, reason in _extract_ops().unanalyzable.items()
        if name not in UNANALYZABLE_OK
    }
    assert not unknown, (
        "Ops whose calls this test cannot read are missing from UNANALYZABLE_OK. "
        "Reshape the op into a readable form, teach the extractor the shape, or "
        "allowlist it - code shapes only, NEVER a name mismatch:\n"
        + "\n".join(f"  {name}: {reason}" for name, reason in sorted(unknown.items()))
    )


def test_allowlist_has_no_stale_entries() -> None:
    stale = sorted(set(UNANALYZABLE_OK) - set(_extract_ops().unanalyzable))
    assert not stale, (
        "These ops are analyzable now - drop them from UNANALYZABLE_OK so the "
        f"allowlist can only shrink: {stale}"
    )
    orphaned = sorted(set(SPEC_GAPS) - set(_extract_ops().analyzed))
    assert not orphaned, f"SPEC_GAPS names ops with no analyzed wire call: {orphaned}"


def test_no_wire_call_ops_are_expected() -> None:
    ops = _extract_ops()
    unexpected = sorted(set(ops.no_wire_call) - NO_WIRE_CALL_OK)
    assert not unexpected, (
        "Ops with no readable wire call of their own. If they truly only "
        f"drive other registered ops, add them to NO_WIRE_CALL_OK: {unexpected}"
    )
    stale = sorted(NO_WIRE_CALL_OK - set(ops.no_wire_call))
    assert not stale, f"NO_WIRE_CALL_OK entries no longer match reality: {stale}"


def test_spec_declares_no_enums_on_endpoints_we_call(spec: _Spec) -> None:
    """Guard for a check this module does not carry.

    The pinned spec declares no enum anywhere, so there is nothing to compare a
    `Literal` annotation against and no such check exists here. If an endpoint
    we call ever grows one, write it: a Literal value the enum lacks is the same
    silent-lie class, with Stalwart falling back to its default.
    """
    found = []
    for _, call in _checked_calls():
        for path in spec.candidates(call.path, call.method):
            endpoint = spec.endpoints[path, call.method]
            if endpoint.enum_query:
                found.append(f"{call.method} {path}: {sorted(endpoint.enum_query)}")
    assert not found, (
        "The spec now declares query enums on endpoints we call; add a "
        "Literal-vs-enum check for them:\n" + "\n".join(f"  {f}" for f in found)
    )


def test_spec_marks_no_query_param_required(spec: _Spec) -> None:
    """Guard for a check this module does not carry.

    The pinned spec marks nothing required, so "op never sends a required param"
    has no input. If that changes, write the check: Stalwart resolves a missing
    filter as "match everything", which fails as silently as a misspelled one.
    """
    found = []
    for _, call in _checked_calls():
        for path in spec.candidates(call.path, call.method):
            endpoint = spec.endpoints[path, call.method]
            if endpoint.required_query:
                found.append(f"{call.method} {path}: {sorted(endpoint.required_query)}")
    assert not found, (
        "The spec now marks query params required on endpoints we call; add a "
        "check that every one of them is sent:\n" + "\n".join(f"  {f}" for f in found)
    )


def test_spec_wrong_query_waivers_are_not_stale(spec: _Spec) -> None:
    """Every half of every waiver has to still describe reality.

    A waiver that outlives the disagreement it documents is a hole in the check,
    so each entry is re-derived from the spec and the op on every run.
    """
    findings: list[str] = []
    for op, waiver in sorted(SPEC_WRONG_QUERY.items()):
        target = (waiver.method, waiver.path)
        calls = [c for c in _extract_ops().analyzed.get(op, []) if c.endpoint == target]
        if not calls:
            findings.append(
                f"{op}: SPEC_WRONG_QUERY records {waiver.method} {waiver.path}, "
                "which the op does not call"
            )
            continue
        declared: set[str] = set()
        sent: set[str] = set()
        for call in calls:
            for path in spec.candidates(call.path, call.method):
                declared |= spec.endpoints[path, call.method].query
            sent |= call.query
        for param in sorted(waiver.phantom - declared):
            findings.append(f"{op}.{param}: the spec no longer declares it - drop the waiver")
        for param in sorted(waiver.phantom & sent):
            findings.append(f"{op}.{param}: the op sends the param the server ignores")
        for param in sorted(waiver.accept & declared):
            findings.append(f"{op}.{param}: the spec declares it now, so the waiver is dead")
        for param in sorted(waiver.accept - sent):
            findings.append(f"{op}.{param}: the op does not send it, so the waiver is dead")
    assert not findings, (
        "SPEC_WRONG_QUERY entries no longer describe reality; fix or drop them so "
        "the waiver list can only shrink:\n" + "\n".join(f"  {f}" for f in findings)
    )


def test_wire_calls_match_swagger(spec: _Spec) -> None:
    findings: list[str] = []
    for op, calls in sorted(_extract_ops().analyzed.items()):
        gap = SPEC_GAPS.get(op)
        for call in calls:
            where = f"{op}: {call.method} {call.path}"
            matches = spec.candidates(call.path, call.method)
            waived = _gap_of(op, call) is not None
            if not matches:
                if not waived:
                    findings.append(
                        f"{where}: no such endpoint in the spec; it has "
                        f"{spec.describe_pool(call.path)}"
                    )
                continue
            if waived:
                findings.append(f"{where}: endpoint is back in the spec - drop it from SPEC_GAPS")
                continue
            if len(matches) > 1:
                findings.append(f"{where}: ambiguous, matches spec paths {matches}")
                continue
            endpoint = spec.endpoints[matches[0], call.method]
            bad_query = sorted(call.query - endpoint.query - _waived_query(op, call))
            if bad_query:
                findings.append(
                    f"{where}: query params {bad_query} are not in the spec; "
                    f"it accepts {sorted(endpoint.query)}"
                )
            bad_body = sorted(call.body - endpoint.body)
            if bad_body:
                findings.append(
                    f"{where}: body fields {bad_body} are not in the spec; "
                    f"it accepts {sorted(endpoint.body)}"
                )
            if call.body_kind and endpoint.body_type and call.body_kind != endpoint.body_type:
                findings.append(
                    f"{where}: forwards a JSON {call.body_kind} body, but the spec "
                    f"types this request body as {endpoint.body_type}"
                )
        if gap and (gap.method, gap.path) not in {call.endpoint for call in calls}:
            findings.append(
                f"{op}: SPEC_GAPS records {gap.method} {gap.path}, which the op "
                "does not call"
            )
    assert not findings, (
        f"{len(findings)} call(s) disagree with the Stalwart spec. Stalwart drops "
        "unknown names silently, so each of these is a request that quietly "
        "does not do what it says:\n" + "\n".join(f"  {f}" for f in findings)
    )
