"""Ready-made ``ToolSpec`` settings for common kinds of tools."""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel

from .tools import ToolDisplay, ToolSpec
from .types import JSON, ContextAwareExecutionAdapter, ExecutionAdapter

__all__ = ["task_tool"]


def task_tool(name: str, description: str, arguments: type[BaseModel] | JSON, *,
              adapter: ExecutionAdapter | ContextAwareExecutionAdapter, **options: Any) -> ToolSpec:
    """A tool that hands work to another agent or service and shows as a task card.

    ``options`` are any other ``ToolSpec`` settings, such as ``recovery_policy`` or
    ``max_launches``.
    """
    return ToolSpec(name=name, description=description, arguments=arguments, handler=None,
                    adapter=adapter, kind="task", display=ToolDisplay(card="task"),
                    tags=frozenset({"delegation"}), **options)
