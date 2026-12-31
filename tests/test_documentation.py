"""Executes the documentation instead of trusting it.

Every caller obligation this package's bring-your-own-transport path adds is
carried by prose, and prose is not covered by any other test here. The recipes
below have already been wrong twice: the README's first draft invented
``MqttClient.on_connect`` and ``MqttClient.connect``, neither of which exists,
and the fix was applied to the README while an identical broken recipe stayed in
``Emitter.lwt_settings``'s docstring — which is what ``help()`` and every IDE
hover shows, and which ships inside the wheel.

A hand-copied transcription of a recipe cannot catch that: it passes while the
document it claims to mirror says something else entirely. So these tests read
the actual bytes of ``README.md`` and of ``inspect.getdoc(...)`` and run them.

They execute under the autouse paho mock from ``conftest``, so no socket opens.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import importlib
import inspect
import re
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest

from ebus_panel_sim import DeviceInstance, DeviceManifest, Emitter

README = Path(__file__).resolve().parents[1] / "README.md"

_PYTHON_BLOCK = re.compile(r"```python\n(.*?)```", re.DOTALL)


def _manifest() -> DeviceManifest:
    """A manifest the documented recipes can be run against."""
    return DeviceManifest(
        instances=(
            DeviceInstance(
                "panel",
                "p1",
                "Span",
                metadata={
                    "vendor-name": "Span",
                    "serial-number": "p1",
                    "firmware-version": "r2026",
                    "hardware-version": "rev2",
                    "panel-size": "32",
                    "main-breaker-rating-a": "200",
                    "panel-model": "MAIN_32",
                    "postal-code": "94103",
                    "time-zone": "America/Los_Angeles",
                },
            ),
            DeviceInstance(
                "circuit",
                "c1",
                "Kitchen",
                metadata={
                    "tab-numbers": "1",
                    "breaker-rating-a": "20",
                    "default-priority": "NICE_TO_HAVE",
                    "relay-behavior": "controllable",
                    "placement": "downstream-of-lugs",
                },
            ),
        )
    )


def readme_python_blocks() -> list[str]:
    return _PYTHON_BLOCK.findall(README.read_text())


def byo_readme_block() -> str:
    """The bring-your-own-transport recipe, located by content rather than index.

    Keyed on ``lwt_settings`` so inserting another Python block above it does not
    silently point this test at the wrong code.
    """
    blocks = [b for b in readme_python_blocks() if "lwt_settings" in b]
    assert len(blocks) == 1, f"expected exactly one BYO recipe in README.md, found {len(blocks)}"
    return blocks[0]


def docstring_code_blocks(obj: object) -> list[str]:
    """Indented code blocks introduced by ``::`` in a runtime docstring."""
    doc = inspect.getdoc(obj) or ""
    return [textwrap.dedent(b) for b in re.findall(r"::\n\n((?:    .*\n|\n)+)", doc)]


def run_snippet(source: str, **namespace: Any) -> dict[str, Any]:
    scope: dict[str, Any] = dict(namespace)
    exec(compile(source, "<documentation>", "exec"), scope)
    return scope


async def run_async_snippet(source: str, **namespace: Any) -> dict[str, Any]:
    """Execute a snippet that uses top-level ``await``, as documentation may.

    ``PyCF_ALLOW_TOP_LEVEL_AWAIT`` makes the compiled code a coroutine, which is
    the only way to run an ``async`` recipe as written rather than rewriting it
    into a shape no reader would copy.
    """
    scope: dict[str, Any] = dict(namespace)
    code = compile(source, "<documentation>", "exec", ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
    coroutine = eval(code, scope)
    if coroutine is not None:
        await coroutine
    return scope


def test_readme_byo_recipe_executes() -> None:
    """The guide. Read from README.md itself, so editing it back to a broken
    shape fails here — the property a transcription cannot provide."""
    scope = run_snippet(byo_readme_block(), manifest=_manifest())

    emitter = scope["emitter"]
    client = scope["client"]
    assert client.on_connect_callback == emitter.republish_tree, (
        "the recipe must leave the re-announce hook wired"
    )
    client.on_connect_callback()  # the client invokes it with no arguments


def test_lwt_settings_docstring_example_executes() -> None:
    """The API reference, which ships in the wheel and is what ``help()`` shows.

    Held to the same standard as the README because it is the one people reach
    for first, and because this is precisely where the previous fix was missed.
    """
    blocks = docstring_code_blocks(Emitter.lwt_settings)
    assert blocks, "Emitter.lwt_settings should carry a usable example"

    for block in blocks:
        run_snippet(block, manifest=_manifest())


def test_readme_asyncio_driver_recipe_executes() -> None:
    """The motivating use case, and the line the previous fix missed.

    ``client.asyncio_driver()`` was offered as an inline alternative to
    ``client.start()`` in a synchronous script, where it raises
    ``RuntimeError: no running event loop``; and even inside a loop it only
    *constructs* a driver whose ``start()`` is a coroutine, so it opened nothing
    either way. It is a separate ``async`` block now, and this runs it.

    Driven through ``asyncio.run`` from a synchronous test rather than an async
    one, so the suite needs no async pytest plugin: this repo's dev group has
    none, and one test is not worth a dependency in it.
    """
    blocks = [b for b in readme_python_blocks() if "asyncio_driver" in b]
    assert len(blocks) == 1, f"expected one asyncio_driver recipe, found {len(blocks)}"

    setup = run_snippet(byo_readme_block(), manifest=_manifest())
    scope = asyncio.run(
        run_async_snippet(blocks[0], client=setup["client"], emitter=setup["emitter"])
    )
    assert scope["driver"] is not None


@pytest.mark.parametrize("block", readme_python_blocks(), ids=range(len(readme_python_blocks())))
def test_every_readme_python_block_at_least_parses(block: str) -> None:
    """Blocks this suite does not execute must still be syntactically real.

    Weaker than execution, and deliberately so: some blocks describe a publisher
    loop that never terminates. Parsing is what can be checked for all of them,
    and it still catches a fenced block that was never run at all. Top-level
    ``await`` is allowed, since an async recipe is legitimate documentation.
    """
    compile(block, "<documentation>", "exec", ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)


def _imports_through(index: int) -> dict[str, object]:
    """What a reader of block ``index`` has imported, blocks 0 to ``index``.

    The README is a sequence a reader follows, not independent programs: block 1
    uses the names block 0 imported and block 5 the client block 4 built. Reading
    each block alone bound nothing for those two, so every check over them passed
    without examining anything.
    """
    bound: dict[str, object] = {}
    for earlier in readme_python_blocks()[: index + 1]:
        with contextlib.suppress(SyntaxError):
            bound |= _imported_objects(ast.parse(earlier))
    return bound


def _imported_objects(tree: ast.AST) -> dict[str, object]:
    """The real objects one block's imports bind, by the name the block uses.

    Resolution only: nothing in the block runs. A name that cannot be resolved is
    reported by ``test_every_readme_import_resolves`` rather than here, so this
    returns what it could bind and leaves the complaining to that test.
    """
    bound: dict[str, object] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                with contextlib.suppress(ImportError):
                    importlib.import_module(alias.name)
                    # ``import a.b`` binds ``a``, not ``a.b``: the name the block
                    # goes on to use is the root package, and ``a.b`` is reached
                    # through it. Binding the submodule here made ``import os.path``
                    # followed by ``os.path.join`` report that ``os`` has no
                    # attribute ``path``, which is a false positive on a correct
                    # document. ``import a.b as c`` does bind ``c`` to ``a.b``.
                    root = alias.name.split(".")[0]
                    bound[alias.asname or root] = sys.modules[alias.name if alias.asname else root]
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            with contextlib.suppress(ImportError):
                module = importlib.import_module(node.module)
                for alias in node.names:
                    if alias.name != "*" and hasattr(module, alias.name):
                        bound[alias.asname or alias.name] = getattr(module, alias.name)
    return bound


def _attribute_chain(node: ast.Attribute) -> tuple[str, list[str]] | None:
    """``(root name, attribute names outward)`` for a chain rooted at a bare name."""
    attrs: list[str] = []
    current: ast.expr = node
    while isinstance(current, ast.Attribute):
        attrs.append(current.attr)
        current = current.value
    if not isinstance(current, ast.Name):
        return None
    return current.id, list(reversed(attrs))


@pytest.mark.parametrize("block", readme_python_blocks(), ids=range(len(readme_python_blocks())))
def test_every_readme_import_resolves(block: str) -> None:
    """Every name a block imports exists in the module it imports it from.

    Parsing cannot see this: a block naming a module this package no longer has,
    or a symbol that moved to another one, parses perfectly. The wire layer moved
    to ``ebus-devicekit`` and ``manifest.py`` went with it, which is exactly the
    shape of change that leaves a document naming something that is gone.
    """
    tree = ast.parse(block, mode="exec")
    broken: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                try:
                    importlib.import_module(alias.name)
                except ImportError as exc:
                    broken.append(f"import {alias.name}: {exc}")
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            try:
                module = importlib.import_module(node.module)
            except ImportError as exc:
                broken.append(f"from {node.module}: {exc}")
                continue
            broken += [
                f"from {node.module} import {alias.name}: no such name"
                for alias in node.names
                if alias.name != "*" and not hasattr(module, alias.name)
            ]
    assert not broken, "README imports that do not resolve: " + "; ".join(broken)


@pytest.mark.parametrize(
    ("index", "block"), enumerate(readme_python_blocks()), ids=range(len(readme_python_blocks()))
)
def test_every_readme_attribute_of_an_imported_name_exists(index: int, block: str) -> None:
    """A block may not name an attribute its imported object does not have.

    Only chains rooted at an imported name, because an attribute of a local
    variable is a runtime object this test deliberately never builds. So this
    catches ``Emitter.lwt_setting`` and not the ``client.on_connect`` this file's
    own docstring records, whose root is a local; the executing recipes below
    cover that one, and only for the two blocks they run.
    """
    tree = ast.parse(block, mode="exec")
    bound = _imports_through(index)
    missing: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute):
            continue
        chain = _attribute_chain(node)
        if chain is None or chain[0] not in bound:
            continue
        root, attrs = chain
        current = bound[root]
        walked = [root]
        for attr in attrs:
            if not hasattr(current, attr):
                missing.append(f"{'.'.join(walked)} has no attribute {attr!r}")
                break
            current = getattr(current, attr)
            walked.append(attr)
    assert not missing, "README names attributes that do not exist: " + "; ".join(
        sorted(set(missing))
    )


@pytest.mark.parametrize(
    ("index", "block"), enumerate(readme_python_blocks()), ids=range(len(readme_python_blocks()))
)
def test_every_readme_keyword_argument_is_accepted(index: int, block: str) -> None:
    """A block may not pass a keyword the callee does not take.

    The companion library shipped a README whose only example passed a keyword
    that release had renamed, in the sdist and the wheel, because the example
    parsed. Keywords only: a documented snippet may legitimately omit a required
    argument it is not illustrating, so binding the whole call would report prose
    choices as defects.
    """
    tree = ast.parse(block, mode="exec")
    bound = _imports_through(index)
    rejected: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name):
            target, label = bound.get(func.id), func.id
        elif isinstance(func, ast.Attribute):
            chain = _attribute_chain(func)
            if chain is None or chain[0] not in bound:
                continue
            target, label = bound[chain[0]], ".".join([chain[0], *chain[1]])
            for attr in chain[1]:
                target = getattr(target, attr, None)
                if target is None:
                    break
        else:
            continue
        if target is None or not callable(target):
            continue
        try:
            signature = inspect.signature(target)
        except (TypeError, ValueError):
            continue
        if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in signature.parameters.values()):
            continue
        accepted = {
            name
            for name, p in signature.parameters.items()
            if p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        }
        rejected += [
            f"{label}() does not take {kw.arg!r}"
            for kw in node.keywords
            if kw.arg is not None and kw.arg not in accepted
        ]
    assert not rejected, "README passes keywords the callee rejects: " + "; ".join(
        sorted(set(rejected))
    )
