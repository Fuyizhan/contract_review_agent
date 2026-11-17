# src/agents/risk_identification.py
from langchain_core.messages import SystemMessage, HumanMessage
from src.agents.llm_utils import get_llm
from src.agents.schemas import RiskIdentifyResult
from src.agents.tool_loader import get_tools_for_agent
from src.agents.tool_runner import structured_llm_call_with_tools
from src.rules.engine import scan_rules_fallback

RISK_PROMPT = """你是一个严格的企业法务风控专家。
你的任务是审查给定的合同条款，找出可能对己方不利、存在法律合规风险或表述模糊的条款。

【审查重点】
1. 金额与付款条件是否合理（如：违约金比例是否畸高）。
2. 责任划分是否公平（如：是否存在单方面免责的霸王条款）。
3. 关键条款是否缺失保护（如：没有明确的争议解决方式）。
4. 对于 liability（违约/责任）和 payment（付款）类条款，请重点审查其金额比例、付款节点和违约后果是否公平合理。

你可以调用 search_legal_basis 工具检索法条依据。引用必须完全来自工具返回结果，不得编造 source_id、法条编号或来源片段。
如果条款完全合法合规且公平，请不要强行编造风险，返回空列表即可。

【输出格式】
你必须只输出一个合法的 json 对象，不要包含任何 Markdown 标记（如 ```json），格式如下：
{
  "risk_findings": [
    {
      "risk_level": "high",
      "description": "具体的风险描述，说明为什么存在风险",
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
如果没有可引用依据，citations 返回空列表。
"""

class RiskIdentificationAgent:
    def __init__(self):
        self.llm = get_llm()

    async def __call__(self, state: dict) -> dict:
        print(f"-> [Agent 2] 正在调用大模型分析风险...")
        
        clauses = state.get("clauses", [])
        if not clauses:
            return {"risk_findings": [], "progress": 0.5}

        # 把条款每 10 条分成一组，防止一次发太多
        batch_size = 10
        all_risks = []
        tools, tool_warnings = await get_tools_for_agent("risk")
        degrade_warnings = list(tool_warnings)

        for i in range(0, len(clauses), batch_size):
            batch_clauses = clauses[i : i + batch_size]
            clauses_text = "\n".join([f"【类别：{c.get('category', 'other')}】\n标题：{c['title']}\n内容：{c['content']}" for c in batch_clauses])
            
            messages = [
                SystemMessage(content=RISK_PROMPT),
                HumanMessage(content=f"请审查以下合同条款（第 {i//batch_size + 1} 批）：\n\n{clauses_text}")
            ]
            
            try:
                outcome = await structured_llm_call_with_tools(
                    self.llm,
                    messages,
                    RiskIdentifyResult,
                    tools,
                )
                result = outcome.output
                all_risks.extend([r.model_dump() for r in result.risk_findings])
                degrade_warnings.extend(outcome.warnings)
                print(f"   ✅ 第 {i//batch_size + 1} 批发现 {len(result.risk_findings)} 个风险")
            except Exception as e:
                print(f"   ⚠️ [降级触发] 第 {i//batch_size + 1} 批大模型失败，启用规则兜底: {e}")
                # 【修改】只对当前这一批 batch_clauses 进行规则扫描
                fallback_risks = scan_rules_fallback(batch_clauses)
                for risk in fallback_risks:
                    risk.setdefault("citations", [])
                all_risks.extend(fallback_risks)
                degrade_warnings.append(f"风险识别第 {i//batch_size + 1} 批降级：大模型不可用。")
                # 注意这里没有 return，而是 continue 让循环继续
                continue
            
            

        # 【新增：在这里进行按严重程度排序】
        risk_weights = {"high": 3, "medium": 2, "low": 1}
        all_risks.sort(
            key=lambda x: risk_weights.get(x.get("risk_level", "low").lower(), 0), 
            reverse=True
        )
        print(f"   ✅ 风险识别全部完成！总共发现 {len(all_risks)} 个风险点！")
        return {"risk_findings": all_risks,                
                "warnings": state.get("warnings", []) + degrade_warnings,
                "progress": 0.5
                }

        