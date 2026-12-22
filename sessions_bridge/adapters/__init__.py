from __future__ import annotations

from .antigravity import AntigravityAdapter
from .base import HarnessAdapter, HarnessStatus
from .claude import ClaudeAdapter
from .codex import CodexAdapter
from .cursor import CursorAdapter
from .other import GeminiCliAdapter, OpenCodeAdapter
from .pi import PiAdapter
from .t3 import T3Adapter


ALL_ADAPTERS: tuple[HarnessAdapter, ...] = (
    CodexAdapter(),
    ClaudeAdapter(),
    AntigravityAdapter(),
    T3Adapter(),
    PiAdapter(),
    CursorAdapter(),
    GeminiCliAdapter(),
    OpenCodeAdapter(),
)

_BY_NAME: dict[str, HarnessAdapter] = {}
for _adapter in ALL_ADAPTERS:
    _BY_NAME[_adapter.name] = _adapter
    for _alias in _adapter.aliases:
        _BY_NAME[_alias] = _adapter


def get_adapter(name: str) -> HarnessAdapter:
    key = name.strip().lower()
    if key not in _BY_NAME:
        supported = ", ".join(a.name for a in ALL_ADAPTERS)
        raise ValueError(f"Unknown harness '{name}'. Supported harnesses: {supported}")
    return _BY_NAME[key]


def list_adapters() -> list[HarnessAdapter]:
    return list(ALL_ADAPTERS)


def detect_all_harnesses() -> list[HarnessStatus]:
    return [a.detect() for a in ALL_ADAPTERS]
