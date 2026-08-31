"""Conformance for the JMAP registry layer (Stalwart >= 0.16).

Stalwart 0.16 replaced the REST management API with a generic JMAP registry:
every object type is driven by exactly `x:{Type}/get`, `x:{Type}/set` and
(non-singleton types only) `x:{Type}/query` under `urn:stalwart:jmap`, plus
one-shot actions (`x:Action/set`) and scheduled tasks (`x:Task/set`) whose
payloads are tagged with an `@type` the server dispatches on.

Stalwart silently rejects unknown method names (`unknownMethod`) and refuses
`query` on singletons, so — exactly like the swagger conformance test does for
the surviving REST calls — this module reads the ops' source and fails on any
call that the server would quietly refuse:

- every literal object type handed to the JMAP helpers exists in the catalogs;
- no query-shaped helper is called with a singleton type;
- ops that take the object type as a *parameter* route it through a validating
  guard (`_obj()` or the `_PRINCIPAL_TYPES` table) before it reaches the wire;
- every `@type` handed to `_action()`/`_task()` is a variant the server
  dispatches (client-creatable ones only, for tasks);
- the catalogs themselves stay disjoint and PascalCase.

The catalogs and variant lists are pinned against the Stalwart source at
v0.16.0 (crates/registry/src/schema/properties_impl.rs for object types and
their singleton/queryable split, crates/registry/src/schema/structs.rs for the
Action and Task variants).
"""

from __future__ import annotations

import ast
import inspect
import textwrap

from stalwart_mcp import tools

# JMAP-layer helpers: first positional argument is the object type.
_TYPE_HELPERS = frozenset({"_query", "_get", "_query_get", "_set"})
_QUERY_HELPERS = frozenset({"_query", "_query_get"})

# Guards that validate a dynamic object type before it reaches the wire.
_TYPE_GUARDS = frozenset({"_obj"})
_TYPE_TABLES = frozenset({"_PRINCIPAL_TYPES"})

# x:Action/set variants dispatched by the server (structs.rs `Action`).
_ACTION_TYPES = frozenset({
    "ReloadSettings", "ReloadTlsCertificates", "ReloadLookupStores",
    "ReloadBlockedIps", "UpdateApps", "InvalidateCaches",
    "InvalidateNegativeCaches", "PauseMtaQueue", "ResumeMtaQueue",
    "TroubleshootDmarc", "ClassifySpam",
})

# x:Task/set variants that accept client creation (structs.rs `Task`;
# internal-only variants such as CalendarAlarm or DestroyAccount refuse it).
_TASK_TYPES = frozenset({
    "IndexDocument", "UnindexDocument", "IndexTrace", "AccountMaintenance",
    "TenantMaintenance", "StoreMaintenance", "SpamFilterMaintenance",
    "AcmeRenewal", "DkimManagement", "DnsManagement",
})


def _ops():
    for name, fn in inspect.getmembers(tools, inspect.isfunction):
        if hasattr(fn, "_mcp_group"):
            yield name, fn


def _op_tree(fn):
    return ast.parse(textwrap.dedent(inspect.getsource(fn))).body[0]


def _calls(tree, names):
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in names
        ):
            yield node


def _literal_at_type(call):
    """The literal object-type argument of a JMAP helper call, or None."""
    if call.args and isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str):
        return call.args[0].value
    for kw in call.keywords:
        if kw.arg == "type" and isinstance(kw.value, ast.Constant):
            return kw.value.value
    return None


def _uses_guard(tree) -> bool:
    source_names = {
        node.id for node in ast.walk(tree) if isinstance(node, ast.Name)
    }
    return bool(source_names & (_TYPE_GUARDS | _TYPE_TABLES))


def test_catalogs_are_sane():
    overlap = set(tools._QUERYABLE_TYPES) & set(tools._SINGLETON_TYPES)
    assert not overlap, f"types listed as both queryable and singleton: {sorted(overlap)}"
    for t in tools._QUERYABLE_TYPES + tools._SINGLETON_TYPES:
        assert t[0].isupper() and " " not in t, f"object type not PascalCase: {t!r}"
    for alias, obj in tools._PRINCIPAL_TYPES.items():
        assert obj in tools._QUERYABLE_TYPES, (
            f"_PRINCIPAL_TYPES[{alias!r}] = {obj!r} is not a queryable object type"
        )


def test_every_jmap_call_uses_a_cataloged_type():
    findings = []
    known = set(tools._QUERYABLE_TYPES) | set(tools._SINGLETON_TYPES)
    for name, fn in _ops():
        tree = _op_tree(fn)
        for call in _calls(tree, _TYPE_HELPERS):
            literal = _literal_at_type(call)
            if literal is None:
                if not _uses_guard(tree):
                    findings.append(
                        f"{name}: passes a dynamic object type to "
                        f"{call.func.id}() without routing it through a "
                        "validating guard (_obj or _PRINCIPAL_TYPES)"
                    )
                continue
            if literal not in known:
                findings.append(
                    f"{name}: {call.func.id}({literal!r}) — not a cataloged object type"
                )
            elif call.func.id in _QUERY_HELPERS and literal in tools._SINGLETON_TYPES:
                findings.append(
                    f"{name}: {call.func.id}({literal!r}) — singletons cannot be queried"
                )
    assert not findings, (
        "JMAP calls the server would silently refuse:\n"
        + "\n".join(f"  {f}" for f in findings)
    )


def _tagged_types(tree, helper):
    """Every literal @type value inside payload dicts handed to `helper`."""
    for call in _calls(tree, {helper}):
        for node in ast.walk(call):
            if not isinstance(node, ast.Dict):
                continue
            for key, value in zip(node.keys, node.values):
                if (
                    isinstance(key, ast.Constant)
                    and key.value == "@type"
                    and isinstance(value, ast.Constant)
                ):
                    yield value.value


def test_action_and_task_types_are_dispatchable():
    findings = []
    for name, fn in _ops():
        tree = _op_tree(fn)
        for tag in _tagged_types(tree, "_action"):
            if tag not in _ACTION_TYPES:
                findings.append(f"{name}: _action @type {tag!r} is not a server Action variant")
        for tag in _tagged_types(tree, "_task"):
            if tag not in _TASK_TYPES:
                findings.append(
                    f"{name}: _task @type {tag!r} is not a client-creatable Task variant"
                )
    assert not findings, "\n".join(findings)


def test_query_helper_refuses_singletons_at_runtime():
    import pytest

    with pytest.raises(ValueError, match="singleton"):
        tools._query("AccountPassword")
