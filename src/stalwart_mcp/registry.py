class Group:
    """A named group of MCP tool operations exposed as a single meta-tool.

    ``requires_confirm`` marks a group whose operations are irreversible: the
    generated meta-tool grows a ``confirm`` parameter and refuses every
    operation (except ``help``) until the caller passes ``confirm=True``.
    """

    __slots__ = ("doc", "name", "requires_confirm")

    def __init__(self, name: str, doc: str, requires_confirm: bool = False):
        self.name = name
        self.doc = doc
        self.requires_confirm = requires_confirm


ROOT = Group("root", "")


def _op(group: Group):
    """Mark a function as an MCP tool in the given group."""

    def decorator(fn):
        if not fn.__doc__:
            raise RuntimeError(f"Tool function {fn.__name__!r} has no docstring")
        fn._mcp_group = group
        return fn

    return decorator
