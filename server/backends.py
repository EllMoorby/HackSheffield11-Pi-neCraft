"""GameBackend interface + registry.

To add a game: create <name>.py in this folder with a GameBackend subclass,
then add it to REGISTRY. Your existing Minecraft code goes in minecraft.py
as `class MinecraftBackend(GameBackend)`.

Threading rule: start(), grab() and stop() are all called from the same
thread (so Playwright's sync API is safe). Input arrives via session.action.
"""
import importlib
from abc import ABC, abstractmethod


class GameBackend(ABC):
    name = "base"
    actions = ("none",)       # action strings the Pico/web may send

    @abstractmethod
    def start(self, session):
        """Block until ready to stream. Update session.status as you go."""

    @abstractmethod
    def grab(self):
        """Return (jpeg_bytes, health 0-20)."""

    @abstractmethod
    def stop(self):
        """Release everything. Must be safe if start() failed part-way."""


REGISTRY = {
    "minecraft": ("minecraft", "MinecraftBackend"),
    "cs16":      ("cs16", "CS16Backend"),
}
_loaded = {}


def get(name):
    """Backend class, or None if unknown / import failed."""
    if name in _loaded:
        return _loaded[name]
    cls = None
    entry = REGISTRY.get(name)
    if entry:
        try:
            cls = getattr(importlib.import_module(entry[0]), entry[1])
        except Exception as e:
            print(f"[backends] could not load {name!r}: {e}")
    _loaded[name] = cls
    return cls


def preload_all():
    # Run on the MAIN thread: the `javascript` bridge needs its first require() there.
    for name in REGISTRY:
        get(name)
    print("[backends] available:", [n for n, c in _loaded.items() if c])
