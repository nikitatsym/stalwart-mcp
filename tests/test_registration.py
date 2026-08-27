"""Smoke tests for tool registration - no live Stalwart needed.

Everything here inspects state built at import time by
`stalwart_mcp.server._register_tools()`, so a broken registry/decorator
change fails here instead of surfacing only through a live MCP client.
"""

import inspect

import pytest

import stalwart_mcp.tools as tools_module
from stalwart_mcp.registry import ROOT, Group
from stalwart_mcp.server import (
    _all_grouped,
    _group_ops,
    _render_group_doc,
    mcp,
)

EXPECTED_GROUPS = {"stalwart_read", "stalwart_write", "stalwart_delete", "stalwart_admin"}


def test_server_imports_and_registers_tools():
    """Import succeeding at all means _register_tools() ran without error."""
    assert mcp.name == "stalwart"
    assert _group_ops  # at least one group got populated


def test_meta_tools_expose_expected_groups():
    """_group_ops keys and the registered MCP meta-tool names match exactly."""
    assert set(_group_ops.keys()) == EXPECTED_GROUPS
    registered = set(mcp._tool_manager._tools.keys())
    assert EXPECTED_GROUPS <= registered


def test_root_tool_registered_outside_groups():
    """stalwart_version is a ROOT op: a direct MCP tool, not part of any group."""
    assert "stalwart_version" in mcp._tool_manager._tools
    assert "StalwartVersion" not in _all_grouped


def test_every_decorated_op_is_registered_in_its_group():
    """Every @_op(group)-tagged function in tools.py round-trips into
    _group_ops / _all_grouped under its own group."""
    seen = 0
    for name, fn in inspect.getmembers(tools_module, inspect.isfunction):
        if not hasattr(fn, "_mcp_group"):
            continue
        group = fn._mcp_group
        if group is ROOT:
            continue
        seen += 1
        pascal = "".join(w.capitalize() for w in name.split("_"))
        assert pascal in _group_ops[group.name], (
            f"{name} tagged for {group.name!r} but missing from _group_ops"
        )
        assert _all_grouped[pascal] == group.name
    assert seen > 0  # the loop actually found tagged ops


def test_dispatch_unknown_operation_raises():
    """Unknown/wrong-group ops raise ValueError inside `_dispatch`; the
    registered tool is the single seam that turns that into an error result,
    so this layer must never return a payload of its own."""
    from stalwart_mcp.server import _dispatch

    group = next(iter(EXPECTED_GROUPS))
    with pytest.raises(ValueError, match="Unknown operation 'NoSuchOp'"):
        _dispatch("NoSuchOp", group, {})

    foreign_op, foreign_group = next(
        (op, g) for op, g in _all_grouped.items() if g != group
    )
    with pytest.raises(ValueError, match=f"belongs to {foreign_group!r}"):
        _dispatch(foreign_op, group, {})


def test_every_registered_operation_has_a_docstring():
    """`_op` raises at import if a function lacks a docstring; pin the
    guarantee directly so a future registry change can't quietly drop it."""
    checked = 0
    for group_name, ops in _group_ops.items():
        for pascal_name, fn in ops.items():
            assert fn.__doc__, f"{group_name}.{pascal_name} has no docstring"
            checked += 1
    assert checked > 0


def test_group_docs_resolve_operation_placeholders():
    """Group docs advertise example operations by hand, so a renamed tool function
    would otherwise leave an agent's first call against that group failing."""
    groups = [
        obj
        for _, obj in inspect.getmembers(tools_module, lambda o: isinstance(o, Group))
        if obj.name in _group_ops
    ]
    assert len(groups) == len(_group_ops)
    for group in groups:
        rendered = _render_group_doc(group.name, group.doc, _group_ops[group.name])
        assert "$" not in rendered, f"{group.name} doc left a placeholder unrendered"


def test_render_group_doc_rejects_unknown_placeholder():
    """The registration-time guard itself: an unresolvable name aborts startup."""
    with pytest.raises(RuntimeError, match="NoSuchOp"):
        _render_group_doc(
            "stalwart_read",
            'Example: stalwart_read(operation="$NoSuchOp")',
            {"ListPrincipals": None},
        )


def test_render_group_doc_rejects_hardcoded_operation():
    """A literal operation name skips the registry, so it is rejected outright."""
    with pytest.raises(RuntimeError, match="hardcodes"):
        _render_group_doc(
            "stalwart_read",
            'Example: stalwart_read(operation="ListPrincipals")',
            {"ListPrincipals": None},
        )

    with pytest.raises(RuntimeError, match="hardcodes"):
        _render_group_doc(
            "stalwart_read",
            'Example: stalwart_read(operation = "ListPrincipals")',
            {"ListPrincipals": None},
        )


def test_render_group_doc_resolves_meta_and_keeps_generic_form():
    """`help` always resolves; `<...>` stays a deliberately generic placeholder."""
    rendered = _render_group_doc(
        "stalwart_read", 'operation="$help" or operation="<OpName>"', {}
    )
    assert rendered == 'operation="help" or operation="<OpName>"'


def test_operation_counts_per_group():
    """Pinned counts: walking only decorated functions cannot notice one that
    lost its decorator, so an op silently leaving the MCP surface needs this."""
    assert {g: len(ops) for g, ops in _group_ops.items()} == {
        "stalwart_read": 19,
        "stalwart_write": 16,
        "stalwart_delete": 11,
        "stalwart_admin": 10,
    }
