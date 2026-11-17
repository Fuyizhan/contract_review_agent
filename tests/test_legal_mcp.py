import unittest
from unittest.mock import Mock, patch

from src.mcp_server import legal_server


class LegalMcpServerTests(unittest.TestCase):
    def test_mcp_tools_forward_filters(self):
        fake_service = Mock()
        fake_service.search.side_effect = [
            [{"source_id": "legal_1"}],
            [{"source_id": "template_1"}],
        ]
        with patch.object(legal_server, "_service", fake_service):
            legal_hits = legal_server.search_legal_basis("违约金", 3)
            template_hits = legal_server.search_clause_template("付款", "payment", 2)

        self.assertEqual(legal_hits[0]["source_id"], "legal_1")
        self.assertEqual(template_hits[0]["source_id"], "template_1")
        fake_service.search.assert_any_call(
            "违约金",
            knowledge_type="legal",
            top_k=3,
        )
        fake_service.search.assert_any_call(
            "付款",
            knowledge_type="template",
            category="payment",
            top_k=2,
        )
