"""Native Agent Tool registry, permission tiers, and mandatory current_user guard."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal, Optional

from fastapi import HTTPException
from sqlmodel import Session

from app.agent.attachments import AttachmentError
from app.agent.schemas import ToolDefinition
from app.models.entities import User

logger = logging.getLogger(__name__)

ToolRiskTier = Literal["read", "low_write", "confirm_write"]


@dataclass
class ToolContext:
    """Execution context forcibly injected from authenticated request state."""

    db: Session
    current_user: User
    agent_session_id: int
    bound_case_id: Optional[int] = None


@dataclass
class ToolExecutionResult:
    """Normalized result returned by every native tool handler."""

    ok: bool
    data: dict[str, Any] = field(default_factory=dict)
    display_summary: str = ""
    proposal: Optional[dict[str, Any]] = None


ToolHandler = Callable[[ToolContext, dict[str, Any]], Awaitable[ToolExecutionResult]]


@dataclass(frozen=True)
class RegisteredTool:
    name: str
    tier: ToolRiskTier
    display_title: str
    description: str
    parameters: dict[str, Any]
    handler: ToolHandler

    def to_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description=self.description,
            parameters=self.parameters,
        )


class ToolRegistry:
    """Central registry of LawTeam-OS native tools with safe permission-checked dispatch."""

    def __init__(self) -> None:
        self._tools: dict[str, RegisteredTool] = {}

    def register(self, tool: RegisteredTool) -> None:
        if tool.name in self._tools:
            raise ValueError(f"Duplicate tool registration: {tool.name}")
        self._tools[tool.name] = tool

    def get(self, name: str) -> Optional[RegisteredTool]:
        return self._tools.get(name)

    def list_tools(self) -> list[RegisteredTool]:
        return list(self._tools.values())

    def get_definitions(self) -> list[ToolDefinition]:
        return [t.to_definition() for t in self._tools.values()]

    async def execute(
        self,
        name: str,
        ctx: ToolContext,
        arguments: dict[str, Any],
    ) -> ToolExecutionResult:
        """Dispatch a tool call with mandatory current_user injection and sanitized error handling."""
        if ctx.current_user is None or ctx.current_user.id is None:
            return ToolExecutionResult(
                ok=False,
                data={"error": "未检测到有效登录身份，拒绝执行操作"},
                display_summary="身份校验失败",
            )

        tool = self._tools.get(name)
        if tool is None:
            return ToolExecutionResult(
                ok=False,
                data={"error": f"不支持该操作请求: {name}"},
                display_summary="操作不受支持",
            )

        safe_args = arguments if isinstance(arguments, dict) else {}
        try:
            return await tool.handler(ctx, safe_args)
        except HTTPException as exc:
            ctx.db.rollback()
            detail = str(exc.detail or "操作无权执行或资源不存在")
            return ToolExecutionResult(
                ok=False,
                data={"error": detail, "status_code": exc.status_code},
                display_summary=f"{tool.display_title}失败：{detail[:40]}",
            )
        except (ValueError, AttachmentError) as exc:
            ctx.db.rollback()
            detail = str(exc) or "参数校验未通过"
            return ToolExecutionResult(
                ok=False,
                data={"error": detail},
                display_summary=f"{tool.display_title}失败：{detail[:40]}",
            )
        except Exception as exc:  # noqa: BLE001
            ctx.db.rollback()
            logger.exception("Unexpected error executing agent tool %s", name)
            return ToolExecutionResult(
                ok=False,
                data={"error": f"执行失败：{type(exc).__name__}"},
                display_summary=f"{tool.display_title}发生异常",
            )


def build_default_registry() -> ToolRegistry:
    """Create a ToolRegistry pre-populated with all 14 native LawTeam-OS tools."""
    from app.agent.tools_confirm import register_confirm_tools
    from app.agent.tools_read import register_read_tools
    from app.agent.tools_write import register_write_tools

    registry = ToolRegistry()
    register_read_tools(registry)
    register_write_tools(registry)
    register_confirm_tools(registry)
    return registry
