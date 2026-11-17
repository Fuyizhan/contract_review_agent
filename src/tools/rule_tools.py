from __future__ import annotations

from typing import List

from langchain_core.tools import tool
from pydantic import BaseModel, Field

from src.rules.engine import check_required_clauses


class ClauseInput(BaseModel):
    title: str = Field(description="条款标题")
    content: str = Field(description="条款正文")
    category: str = Field(default="other", description="条款分类")


class RequiredClauseCheckInput(BaseModel):
    clauses: List[ClauseInput] = Field(description="需要检查的合同条款列表")


@tool("check_required_clauses", args_schema=RequiredClauseCheckInput)
def check_required_clauses_tool(clauses: List[ClauseInput]) -> dict:
    """检查合同中是否缺少争议解决、保密、解除与终止等常见必备条款。"""
    raw_text = "".join(f"{clause.title}\n{clause.content}\n" for clause in clauses)
    missing = check_required_clauses(raw_text)
    return {
        "missing_clauses": missing,
        "checked_clause_count": len(clauses),
    }
