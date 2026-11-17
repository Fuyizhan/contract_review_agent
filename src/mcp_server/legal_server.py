from __future__ import annotations

import logging

from mcp.server.fastmcp import FastMCP

from src.config import settings
from src.services.legal_knowledge import (
    DEFAULT_TOP_K,
    MAX_TOP_K,
    LegalKnowledgeService,
)


logger = logging.getLogger(__name__)

mcp = FastMCP(
    "contract-legal-knowledge",
    instructions="提供本地法条与合同模板检索，返回可引用的来源片段。",
    host=settings.LEGAL_MCP_HOST,
    port=settings.LEGAL_MCP_PORT,
    streamable_http_path="/mcp",
    stateless_http=True,
)

_service: LegalKnowledgeService | None = None


def get_knowledge_service() -> LegalKnowledgeService:
    global _service
    if _service is None:
        _service = LegalKnowledgeService()
    return _service


def _normalize_top_k(top_k: int) -> int:
    return max(1, min(int(top_k), MAX_TOP_K))


@mcp.tool()
def search_legal_basis(query: str, top_k: int = DEFAULT_TOP_K) -> list[dict]:
    """检索与合同风险或合规判断相关的法条依据。"""
    return get_knowledge_service().search(
        query,
        knowledge_type="legal",
        top_k=_normalize_top_k(top_k),
    )


@mcp.tool()
def search_clause_template(
    query: str,
    category: str | None = None,
    top_k: int = DEFAULT_TOP_K,
) -> list[dict]:
    """检索可参考的内部合同条款模板。"""
    return get_knowledge_service().search(
        query,
        knowledge_type="template",
        category=category,
        top_k=_normalize_top_k(top_k),
    )


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    get_knowledge_service().ensure_seed_data()
    logger.info("启动合同法律知识 MCP Server: http://%s:%s/mcp", settings.LEGAL_MCP_HOST, settings.LEGAL_MCP_PORT)
    mcp.run(transport="streamable-http")


if __name__ == "__main__":
    main()
