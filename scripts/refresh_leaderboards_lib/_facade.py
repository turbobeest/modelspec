"""Module facade that propagates attribute overrides to library submodules."""

from __future__ import annotations

import sys
import types
from collections.abc import Iterable, Mapping
from typing import Any


class _FacadeModule(types.ModuleType):
    """Module subclass that propagates monkeypatch/setattr mutations to submodules."""

    def __setattr__(self, name: str, value: Any) -> None:
        super().__setattr__(name, value)
        bindings = self.__dict__.get("_facade_symbol_modules")
        if bindings and name in bindings:
            for mod in bindings[name]:
                setattr(mod, name, value)

    def __delattr__(self, name: str) -> None:
        super().__delattr__(name)
        bindings = self.__dict__.get("_facade_symbol_modules")
        if bindings and name in bindings:
            for mod in bindings[name]:
                if name in mod.__dict__:
                    delattr(mod, name)


def install_facade(
    module_name: str,
    submodules: Iterable[types.ModuleType],
    *,
    bind_back: Mapping[str, Iterable[types.ModuleType]] = (),
) -> types.ModuleType:
    """Upgrade ``sys.modules[module_name]`` to a propagating facade."""
    current = sys.modules[module_name]
    mods = tuple(submodules)
    bindings: dict[str, list[types.ModuleType]] = {}

    for name, target_mods in dict(bind_back).items():
        if name in current.__dict__:
            value = current.__dict__[name]
            for mod in target_mods:
                setattr(mod, name, value)
                targets = bindings.setdefault(name, [])
                if mod not in targets:
                    targets.append(mod)

    for mod in mods:
        for name, value in mod.__dict__.items():
            if name.startswith("__") and name.endswith("__"):
                continue
            if isinstance(value, types.ModuleType) and (
                value.__name__.startswith("scripts.refresh_leaderboards_lib")
            ):
                continue
            if name not in current.__dict__:
                current.__dict__[name] = value
            if current.__dict__[name] is value or name in bindings:
                targets = bindings.setdefault(name, [])
                if mod not in targets:
                    targets.append(mod)

    for name, value in list(current.__dict__.items()):
        if name.startswith("__") and name.endswith("__"):
            continue
        for mod in mods:
            if name in mod.__dict__ and mod.__dict__[name] is value:
                targets = bindings.setdefault(name, [])
                if mod not in targets:
                    targets.append(mod)

    current.__dict__["_facade_symbol_modules"] = {
        name: tuple(targets) for name, targets in bindings.items()
    }
    current.__class__ = _FacadeModule
    return current
