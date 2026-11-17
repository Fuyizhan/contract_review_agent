from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any

from langchain_core.messages import BaseMessage, ToolMessage
from langchain_core.tools import BaseTool
from langgraph.prebuilt import create_react_agent
from pydantic import BaseModel

from src.agents.llm_utils import structured_llm_call
from src.agents.schemas import Citation


logger = logging.getLogger(__name__)


@dataclass
class ToolCallOutcome:
    output: BaseModel
    allowed_citations: dict[str, Citation] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


async def structured_llm_call_with_tools(
    llm: Any,
    messages: list[BaseMessage],
    schema: type[BaseModel],
    tools: list[BaseTool],
    *,
    recursion_limit: int = 8,
) -> ToolCallOutcome:
    """带工具调用循环的结构化调用；工具不可用时降级为无工具调用。"""
    warnings: list[str] = []
    if tools:
        try:
            agent = create_react_agent(
                llm,
                tools,
                response_format=schema,
            )
            state = await agent.ainvoke(
                {"messages": messages},
                config={"recursion_limit": recursion_limit},
            )
            output = state.get("structured_response")
            if not isinstance(output, schema):
                raise ValueError("带工具 Agent 未返回结构化结果")

            allowed_citations = extract_citations_from_messages(state.get("messages", []))
            output, dropped_count = sanitize_output_citations(output, allowed_citations)
            if dropped_count:
                warnings.append(f"已过滤 {dropped_count} 条未由工具结果支持的引用。")
            return ToolCallOutcome(
                output=output,
                allowed_citations=allowed_citations,
                warnings=warnings,
            )
        except Exception as exc:
            logger.warning("工具调用失败，降级为无工具结构化调用: %s", exc)
            warnings.append("工具调用失败，已降级为无工具模型分析。")

    output = await structured_llm_call(llm, messages, schema)
    output, dropped_count = sanitize_output_citations(output, {})
    if dropped_count:
        warnings.append(f"已过滤 {dropped_count} 条无工具来源支持的引用。")
    return ToolCallOutcome(output=output, warnings=warnings)


def extract_citations_from_messages(messages: list[Any]) -> dict[str, Citation]:
    citations: dict[str, Citation] = {}
    for message in messages:
        if not isinstance(message, ToolMessage):
            continue
        for payload in _decode_tool_content(message.content):
            for hit in _find_knowledge_hits(payload):
                source_id = str(hit.get("source_id") or "").strip()
                if not source_id:
                    continue
                citations[source_id] = Citation(
                    source_id=source_id,
                    source=str(hit.get("source") or ""),
                    article=hit.get("article") or None,
                    title=str(hit.get("title") or ""),
                    excerpt=str(hit.get("excerpt") or ""),
                    knowledge_type=hit.get("knowledge_type") or "legal",
                )
    return citations


def _decode_tool_content(content: Any) -> list[Any]:
    if isinstance(content, str):
        try:
            return [json.loads(content)]
        except json.JSONDecodeError:
            return []
    if isinstance(content, list):
        decoded: list[Any] = []
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                try:
                    decoded.append(json.loads(block["text"]))
                except json.JSONDecodeError:
                    continue
            else:
                decoded.append(block)
        return decoded
    return [content]


def _find_knowledge_hits(value: Any) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    if isinstance(value, dict):
        if value.get("source_id"):
            hits.append(value)
        else:
            for child in value.values():
                hits.extend(_find_knowledge_hits(child))
    elif isinstance(value, list):
        for child in value:
            hits.extend(_find_knowledge_hits(child))
    elif isinstance(value, str) and value.lstrip().startswith(("[", "{")):
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError:
            return hits
        hits.extend(_find_knowledge_hits(decoded))
    return hits


def sanitize_output_citations(
    output: BaseModel,
    allowed_citations: dict[str, Citation],
) -> tuple[BaseModel, int]:
    dropped = 0
    for field_name in ("risk_findings", "compliance_issues", "suggestions"):
        items = getattr(output, field_name, None)
        if not items:
            continue
        for item in items:
            citations = getattr(item, "citations", None)
            if citations is None:
                continue
            filtered = []
            seen_source_ids: set[str] = set()
            for citation in citations:
                canonical = allowed_citations.get(citation.source_id)
                if canonical is None:
                    dropped += 1
                    continue
                if canonical.source_id not in seen_source_ids:
                    filtered.append(canonical)
                    seen_source_ids.add(canonical.source_id)
            item.citations = filtered
    return output, dropped
