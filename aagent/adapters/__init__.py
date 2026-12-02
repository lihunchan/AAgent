"""执行端适配器。调用三家 CLI 的参数只写在各自的适配器里。"""
from typing import Any, Dict

from .base import Adapter


def make_adapters(cfg: Dict[str, Any], home: Any) -> Dict[str, Adapter]:
    from .mock import MockAdapter
    adapters: Dict[str, Adapter] = {"mock": MockAdapter(cfg, home)}
    try:
        from .claude_code import ClaudeCodeAdapter
        adapters["claude"] = ClaudeCodeAdapter(cfg, home)
    except ImportError:
        pass
    try:
        from .codex import CodexAdapter
        adapters["codex"] = CodexAdapter(cfg, home)
    except ImportError:
        pass
    try:
        from .gemini_api import GeminiApiAdapter
        adapters["gemini"] = GeminiApiAdapter(cfg, home)
    except ImportError:
        pass
    return adapters
