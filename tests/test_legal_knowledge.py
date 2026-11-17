import json
import tempfile
import unittest
from pathlib import Path

from src.services.legal_knowledge import LegalKnowledgeService


class FakeEmbedder:
    def _vector(self, text):
        keywords = ["违约金", "付款", "保密", "解除"]
        vector = [1.0 if keyword in text else 0.0 for keyword in keywords]
        if not any(vector):
            vector.append(0.1)
        return vector

    def embed_documents(self, texts):
        return [self._vector(text) for text in texts]

    def embed_query(self, text):
        return self._vector(text)


class LegalKnowledgeServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.data_dir = Path(self.temp_dir.name) / "knowledge"
        self.data_dir.mkdir()
        records = [
            {
                "source_id": "legal_penalty",
                "source": "测试法条",
                "article": "第一条",
                "title": "违约金调整",
                "text": "违约金约定过高时，可以根据实际损失请求适当调整。",
                "knowledge_type": "legal",
                "category": "liability",
            },
            {
                "source_id": "template_payment",
                "source": "测试模板",
                "article": "TPL-PAY",
                "title": "付款模板",
                "text": "付款前应完成验收并取得合法发票。",
                "knowledge_type": "template",
                "category": "payment",
            },
        ]
        with (self.data_dir / "seed.jsonl").open("w", encoding="utf-8") as handle:
            for record in records:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")

        self.service = LegalKnowledgeService(
            persist_dir=Path(self.temp_dir.name) / "chroma",
            data_dir=self.data_dir,
            embedder=FakeEmbedder(),
            collection_name="test_collection",
        )

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_seed_is_idempotent(self):
        first_count = self.service.ensure_seed_data()
        second_count = self.service.ensure_seed_data()
        self.assertEqual(first_count, 2)
        self.assertEqual(second_count, 2)

    def test_search_filters_knowledge_type_and_category(self):
        legal_hits = self.service.search("违约金过高", knowledge_type="legal")
        payment_hits = self.service.search(
            "付款验收发票",
            knowledge_type="template",
            category="payment",
        )
        wrong_category = self.service.search(
            "付款验收发票",
            knowledge_type="template",
            category="liability",
        )

        self.assertEqual(legal_hits[0]["source_id"], "legal_penalty")
        self.assertEqual(payment_hits[0]["source_id"], "template_payment")
        self.assertEqual(wrong_category, [])
