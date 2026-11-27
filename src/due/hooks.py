"""Load user hooks (`hooks.mycorp:sign`) from the project folder (ADR-001 level 4).

Hooks are trusted project code: they are only loaded from files inside the project, never from
installed packages named `hooks` or from URLs, and each module is loaded once per process.
"""

from __future__ import annotations

import importlib.util
import inspect
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from due.errors import HookError

_CACHE: dict[tuple[Path, str], Callable[..., Any]] = {}


def load_hook(ref: str, root: Path | None) -> Callable[..., Any]:
    """Return the callable for `module.path:function`, resolved relative to `root`."""
    module_path, sep, func_name = ref.partition(":")
    if not sep or not module_path or not func_name:
        raise HookError(f"invalid hook reference '{ref}'; expected 'module.path:function'")
    if root is None:
        raise HookError(f"hook '{ref}' needs a project folder to load from")
    root = root.resolve()
    key = (root, ref)
    if key in _CACHE:
        return _CACHE[key]
    file = root.joinpath(*module_path.split(".")).with_suffix(".py")
    try:
        file.resolve().relative_to(root)
    except ValueError:
        raise HookError(f"hook '{ref}' points outside the project folder") from None
    if not file.is_file():
        raise HookError(f"hook module not found: {file}")
    name = f"due_hooks_{abs(hash((str(root), module_path)))}"
    spec = importlib.util.spec_from_file_location(name, file)
    if spec is None or spec.loader is None:
        raise HookError(f"cannot load hook module {file}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        raise HookError(f"error while importing hook module {file}: {exc}") from exc
    func: Callable[..., Any] | None = getattr(module, func_name, None)
    if not callable(func):
        raise HookError(f"hook '{ref}': {file.name} has no callable '{func_name}'")
    _CACHE[key] = func
    return func


async def call_hook(func: Callable[..., Any], *args: Any) -> Any:
    """Call a sync or async hook; wraps user exceptions in HookError."""
    try:
        result = func(*args)
        if inspect.isawaitable(result):
            result = await result
    except HookError:
        raise
    except Exception as exc:
        raise HookError(f"hook {getattr(func, '__name__', func)} failed: {exc}") from exc
    return result
