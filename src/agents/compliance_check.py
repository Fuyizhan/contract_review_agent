import json

from langchain_core.messages import SystemMessage, HumanMessage
from src.agents.llm_utils import get_llm
from src.agents.schemas import ComplianceExtractResult
from src.agents.tool_loader import get_tools_for_agent
from src.agents.tool_runner import structured_llm_call_with_tools
from src.rules.engine import scan_compliance_fallback

COMPLIANCE_PROMPT = """你是一个专业的合同合规审查专家。
你的任务是对给定的合同条款进行合规性检查。

【审查重点】
1. 必备条款是否缺失：一个标准的合同通常应包含（当事人信息、标的物、数量、质量、价款或报酬、履行期限、违约责任、争议解决方式）。
2. 强制性规定：条款内容是否违反了相关法律法规（如民法典中的强制性规定）。

你可以调用 search_legal_basis 检索法条依据，并调用 check_required_clauses 检查常见必备条款是否缺失。
引用必须完全来自工具返回结果，不得编造 source_id、法条编号或来源片段。

【输出要求】
你必须只输出一个合法的 json 对象，不要包含任何 Markdown 标记。格式如下：
{
  "missing_clauses": ["违约责任", "争议解决方式"],
  "compliance_issues": [
    {
      "description": "本合同未约定管辖法院，可能存在合规隐患",
      "citations": [
        {
          "source_id": "工具返回的 source_id",
          "source": "来源名称",
          "article": "法条编号",
          "title": "来源标题",
          "excerpt": "工具返回的原文片段",
          "knowledge_type": "legal"
        }
      ]
    }
  ]
}
如果各项都很完整合规，列表返回空即可；没有可引用依据时 citations 返回空列表。"""

class ComplianceCheckAgent:
    def __init__(self):
        self.llm = get_llm()

    async def __call__(self, state: dict) -> dict:
        print(f"-> [Agent 3] 正在调用大模型进行合规检查...")
        
        clauses = state.get("clauses", [])
        if not clauses:
            return {"missing_clauses": [], "compliance_issues": [], "progress": 0.75}

        # 把条款每 10 条分成一组，防止一次发太多
        batch_size = 10
        all_missing = []
        all_issues = []
        tools, tool_warnings = await get_tools_for_agent("compliance")
        degrade_warnings = list(tool_warnings)

        for i in range(0, len(clauses), batch_size):
            batch_clauses = clauses[i : i + batch_size]
            clauses_text = "\n".join([f"标题：{c['title']}\n内容：{c['content']}" for c in batch_clauses])
            
            messages = [
                SystemMessage(content=COMPLIANCE_PROMPT),
                HumanMessage(content=f"请检查以下合同条款的合规性（第 {i//batch_size + 1} 批）：\n\n{clauses_text}")
            ]
            
            try:
                outcome = await structured_llm_call_with_tools(
                    self.llm,
                    messages,
                    ComplianceExtractResult,
                    tools,
                )
                result = outcome.output
                all_missing.extend(result.missing_clauses)
                all_issues.extend([issue.model_dump() for issue in result.compliance_issues])
                degrade_warnings.extend(outcome.warnings)
                print(f"   ✅ 第 {i//batch_size + 1} 批检查完成：缺失 {len(result.missing_clauses)} 项，合规问题 {len(result.compliance_issues)} 项")
            except Exception as e:
                print(f"   ⚠️ [降级触发] 第 {i//batch_size + 1} 批大模型失败，启用规则兜底: {e}")
                # 【降级】只查当前这一批的文本
                current_text = "".join([c['content'] for c in batch_clauses])
                fallback_missing, fallback_issues = scan_compliance_fallback(current_text)
                all_missing.extend(fallback_missing)
                all_issues.extend(
                    {"description": issue, "citations": []}
                    for issue in fallback_issues
                )
                
                degrade_warnings.append(f"合规检查第 {i//batch_size + 1} 批降级：大模型不可用。")
                continue # 继续处理下一批

        # 去重处理（因为分批检查可能会出现重复的缺失项）
        all_missing = list(dict.fromkeys(all_missing))
        all_issues = list(
            {
                json.dumps(issue, ensure_ascii=False, sort_keys=True): issue
                for issue in all_issues
            }.values()
        )

        print(f"   ✅ 合规检查全部完成！共缺失 {len(all_missing)} 项条款，发现 {len(all_issues)} 个合规问题！")
        return {
            "missing_clauses": all_missing, 
            "compliance_issues": all_issues, 
            "warnings": state.get("warnings", []) + degrade_warnings,
            "progress": 0.75
        }
    