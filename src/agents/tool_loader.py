from __future__ import annotations

import asyncio
import logging
import time

from langchain_core.tools import BaseTool

from src.config import settings
from src.tools.rule_tools import check_required_clauses_tool


logger = logging.getLogger(__name__)

MCP_RETRY_SECONDS = 60
MCP_CONNECT_TIMEOUT_SECONDS = 8
MCP_TOOL_NAMES = {"search_legal_basis", "search_clause_template"}

_mcp_tools_cache: list[BaseTool] = []
_mcp_last_attempt = 0.0
_mcp_last_error: str | None = None


async def _load_mcp_tools() -> tuple[list[BaseTool], str | None]:
    global _mcp_tools_cache, _mcp_last_attempt, _mcp_last_error

    now = time.monotonic()
    if _mcp_tools_cache:
        return list(_mcp_tools_cache), None
    if _mcp_last_error and now - _mcp_last_attempt < MCP_RETRY_SECONDS:
        return [], _mcp_last_error

    _mcp_last_attempt = now
    try:
        from langchain_mcp_adapters.client import MultiServerMCPClient

        client = MultiServerMCPClient(
            {
                "legal": {
                    "transport": "streamable_http",
                    "url": settings.LEGAL_MCP_URL,
                    "timeout": MCP_CONNECT_TIMEOUT_SECONDS,
                }
            }
        )
        tools = await asyncio.wait_for(
            client.get_tools(server_name="legal"),
            timeout=MCP_CONNECT_TIMEOUT_SECONDS,
        )
        matched_tools = [tool for tool in tools if tool.name in MCP_TOOL_NAMES]
        if not matched_tools:
            raise RuntimeError("MCP 服务未返回预期的知识检索工具")
        _mcp_tools_cache = matched_tools
        _mcp_last_error = None
        return list(_mcp_tools_cache), None
    except Exception as exc:
        _mcp_last_error = "法律知识 MCP 服务不可用，本次审查将不使用 RAG 引用。"
        logger.warning("MCP 工具加载失败: %s", exc)
        return [], _mcp_last_error


async def get_mcp_tools() -> tuple[list[BaseTool], str | None]:
    return await _load_mcp_tools()


async def get_tools_for_agent(role: str) -> tuple[list[BaseTool], list[str]]:
    tools: list[BaseTool] = []
    warnings: list[str] = []

    if role in {"risk", "compliance", "suggestion"}:
        mcp_tools, mcp_warning = await get_mcp_tools()
        if mcp_warning:
            warnings.append(mcp_warning)

        allowed_names: set[str]
        if role == "risk":
            allowed_names = {"search_legal_basis"}
        elif role == "compliance":
            allowed_names = {"search_legal_basis"}
        else:
            allowed_names = {"search_clause_template"}
        tools.extend(tool for tool in mcp_tools if tool.name in allowed_names)

    if role == "compliance":
        tools.append(check_required_clauses_tool)

    return tools, warnings


def reset_mcp_tool_cache() -> None:
    global _mcp_tools_cache, _mcp_last_attempt, _mcp_last_error
    _mcp_tools_cache = []
    _mcp_last_attempt = 0.0
    _mcp_last_error = None
