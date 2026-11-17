import json
import unittest
from unittest.mock import AsyncMock, patch

from langchain_core.messages import HumanMessage, ToolMessage

from src.agents.schemas import Citation, ComplianceExtractResult, RiskFinding, RiskIdentifyResult
from src.agents.tool_loader import get_tools_for_agent
from src.agents.tool_runner import (
    extract_citations_from_messages,
    sanitize_output_citations,
    structured_llm_call_with_tools,
)
from src.tools.rule_tools import check_required_clauses_tool


class CitationAndToolTests(unittest.IsolatedAsyncioTestCase):
    def test_extract_and_sanitize_citations(self):
        tool_payload = [
            {
                "source_id": "legal_1",
                "source": "测试法条",
                "article": "第一条",
                "title": "测试标题",
                "excerpt": "测试片段",
                "knowledge_type": "legal",
            }
        ]
        messages = [
            ToolMessage(
                content=json.dumps(tool_payload, ensure_ascii=False),
                tool_call_id="call-1",
            )
        ]
        allowed = extract_citations_from_messages(messages)
        output = RiskIdentifyResult(
            risk_findings=[
                RiskFinding(
                    risk_level="high",
                    description="测试风险",
                    citations=[
                        Citation(
                            source_id="legal_1",
                            source="测试法条",
                            article="第一条",
                            title="测试标题",
                            excerpt="测试片段",
                        ),
                        Citation(
                            source_id="invented",
                            source="编造来源",
                            title="不存在",
                            excerpt="不存在",
                        ),
                    ],
                )
            ]
        )

        sanitized, dropped = sanitize_output_citations(output, allowed)
        self.assertEqual(dropped, 1)
        self.assertEqual([c.source_id for c in sanitized.risk_findings[0].citations], ["legal_1"])

    def test_legacy_compliance_string_is_normalized(self):
        result = ComplianceExtractResult.model_validate(
            {"missing_clauses": [], "compliance_issues": ["旧版字符串问题"]}
        )
        self.assertEqual(result.compliance_issues[0].description, "旧版字符串问题")
        self.assertEqual(result.compliance_issues[0].citations, [])

    def test_local_required_clause_tool(self):
        result = check_required_clauses_tool.invoke(
            {
                "clauses": [
                    {"title": "第一条", "content": "仅约定付款。", "category": "payment"}
                ]
            }
        )
        self.assertIn("争议解决方式", result["missing_clauses"])
        self.assertIn("保密条款", result["missing_clauses"])

    async def test_no_tool_call_drops_unsupported_citations(self):
        schema_output = RiskIdentifyResult(
            risk_findings=[
                RiskFinding(
                    risk_level="medium",
                    description="无工具引用",
                    citations=[
                        Citation(
                            source_id="invented",
                            source="编造来源",
                            title="不存在",
                            excerpt="不存在",
                        )
                    ],
                )
            ]
        )
        with patch(
            "src.agents.tool_runner.structured_llm_call",
            new=AsyncMock(return_value=schema_output),
        ):
            outcome = await structured_llm_call_with_tools(
                llm=object(),
                messages=[HumanMessage(content="测试")],
                schema=RiskIdentifyResult,
                tools=[],
            )

        self.assertEqual(outcome.output.risk_findings[0].citations, [])
        self.assertTrue(any("无工具来源" in warning for warning in outcome.warnings))

    async def test_mcp_unavailable_keeps_local_compliance_tool(self):
        with patch(
            "src.agents.tool_loader.get_mcp_tools",
            new=AsyncMock(return_value=([], "MCP 不可用")),
        ):
            tools, warnings = await get_tools_for_agent("compliance")

        self.assertEqual([tool.name for tool in tools], ["check_required_clauses"])
        self.assertEqual(warnings, ["MCP 不可用"])

    async def test_tool_agent_failure_falls_back_to_plain_structured_call(self):
        schema_output = RiskIdentifyResult(risk_findings=[])
        with patch(
            "src.agents.tool_runner.create_react_agent",
            side_effect=RuntimeError("tool unsupported"),
        ), patch(
            "src.agents.tool_runner.structured_llm_call",
            new=AsyncMock(return_value=schema_output),
        ):
            outcome = await structured_llm_call_with_tools(
                llm=object(),
                messages=[HumanMessage(content="测试")],
                schema=RiskIdentifyResult,
                tools=[check_required_clauses_tool],
            )

        self.assertEqual(outcome.output.risk_findings, [])
        self.assertTrue(any("工具调用失败" in warning for warning in outcome.warnings))
