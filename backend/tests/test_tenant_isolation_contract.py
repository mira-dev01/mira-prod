"""Structural guard for tenant isolation (see docs/tenant-isolation.md).

These read the source, not the behaviour: they fail the moment someone adds a tool handler or a property lookup
that could reach another host's data, before any test of that tool exists. The rule they enforce:

* every tool handler is told which host is on the call (host_user_id, required, never defaulted to None);
* a property id from the model is only ever resolved through tool_handlers._get_property(db, id, host_user_id);
* the knowledge-base fact loader is told the host too.
"""

import ast
import inspect
from pathlib import Path

from app.services import tool_handlers
from app.services.property import kb_retrieval

APP = Path(__file__).resolve().parents[1] / "app"
TOOL_FILES = [APP / "services" / "tool_handlers.py", APP / "voice" / "tools.py"]

# handle_* functions that legitimately have no host_user_id, and why.
NO_HOST_NEEDED = {
    # Takes no property id from the model: it writes to the call's own bound property (closure, set at call setup).
    "handle_send_whatsapp",
}
# The only functions allowed to read a Property by primary key directly: the scoped lookup and its denial probe.
ALLOWED_RAW_PROPERTY_GET = {"_get_property", "_note_if_foreign"}


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text())


def _handlers():
    for node in _tree(TOOL_FILES[0]).body:
        if isinstance(node, ast.AsyncFunctionDef) and node.name.startswith("handle_"):
            yield node


def _params(fn: ast.AsyncFunctionDef):
    args = fn.args
    positional = args.posonlyargs + args.args
    defaults = [None] * (len(positional) - len(args.defaults)) + list(args.defaults)
    yield from zip(positional, defaults)
    yield from zip(args.kwonlyargs, args.kw_defaults)


def test_every_tool_handler_requires_a_host():
    missing, optional = [], []
    for fn in _handlers():
        if fn.name in NO_HOST_NEEDED:
            continue
        found = {arg.arg: (arg, default) for arg, default in _params(fn)}
        if "host_user_id" not in found:
            missing.append(fn.name)
            continue
        arg, default = found["host_user_id"]
        annotation = ast.unparse(arg.annotation) if arg.annotation else ""
        if default is not None or "None" in annotation:
            optional.append(fn.name)
    assert not missing, f"tool handlers with no host_user_id: {missing} (add it, or allow-list with a reason)"
    assert not optional, f"host_user_id must be required and non-Optional in: {optional}"


def test_the_handler_allowlist_is_still_accurate():
    names = {fn.name for fn in _handlers()}
    assert NO_HOST_NEEDED <= names, "an allow-listed handler no longer exists -- remove it from NO_HOST_NEEDED"
    for fn in _handlers():
        if fn.name in NO_HOST_NEEDED:
            assert "host_user_id" not in {a.arg for a, _ in _params(fn)}, f"{fn.name} now takes a host: drop the allowlist"


def test_get_property_always_receives_the_host():
    bad = []
    for path in TOOL_FILES:
        for node in ast.walk(_tree(path)):
            if isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", "")) == "_get_property":
                if len(node.args) + len(node.keywords) < 3:
                    bad.append(f"{path.name}:{node.lineno}")
    assert not bad, f"_get_property called without a host at: {bad}"
    params = list(inspect.signature(tool_handlers._get_property).parameters.values())
    assert [p.name for p in params] == ["db", "property_id", "host_user_id"]
    assert all(p.default is inspect.Parameter.empty for p in params)


def test_no_unscoped_property_read_in_the_tool_layer():
    bad = []
    for path in TOOL_FILES:
        tree = _tree(path)
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.AsyncFunctionDef, ast.FunctionDef)):
                continue
            for node in ast.walk(fn):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "get"
                    and node.args
                    and ast.unparse(node.args[0]) == "Property"
                    and fn.name not in ALLOWED_RAW_PROPERTY_GET
                ):
                    bad.append(f"{path.name}:{node.lineno} in {fn.name}")
    assert not bad, (
        f"db.get(Property, ...) in the tool layer -- use tool_handlers._get_property(db, id, host_user_id): {bad}"
    )


def test_property_selects_in_the_tool_layer_are_filtered_by_host():
    """Any select(Property) in a handler must also mention Property.user_id (or only read ids for a denial probe)."""
    src = TOOL_FILES[0].read_text()
    tree = ast.parse(src)
    bad = []
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.AsyncFunctionDef) or fn.name in ALLOWED_RAW_PROPERTY_GET:
            continue
        text = ast.get_source_segment(src, fn) or ""
        if "select(Property)" in text and "Property.user_id" not in text:
            bad.append(fn.name)
    assert not bad, f"select(Property) without a Property.user_id filter in: {bad}"


def test_the_fact_loader_requires_the_host():
    params = inspect.signature(kb_retrieval.load_property_facts).parameters
    assert "host_user_id" in params and params["host_user_id"].default is inspect.Parameter.empty
