from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Any, Protocol

from src.config import settings


logger = logging.getLogger(__name__)

COLLECTION_NAME = "legal_knowledge_v1"
DEFAULT_TOP_K = 5
MAX_TOP_K = 10
MIN_SIMILARITY = 0.30
BGE_QUERY_PREFIX = "为这个句子生成表示以用于检索相关文章："
SUPPORTED_KNOWLEDGE_TYPES = {"legal", "template"}


class Embedder(Protocol):
    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        ...

    def embed_query(self, text: str) -> list[float]:
        ...


class SentenceTransformerEmbedder:
    """BGE 中文向量模型，首次使用时才加载，避免应用导入即下载模型。"""

    def __init__(self, model_name: str = settings.EMBEDDING_MODEL) -> None:
        self.model_name = model_name
        self._model: Any | None = None
        self._lock = threading.Lock()

    def _get_model(self) -> Any:
        if self._model is not None:
            return self._model
        with self._lock:
            if self._model is None:
                from sentence_transformers import SentenceTransformer

                self._model = SentenceTransformer(self.model_name)
        return self._model

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        vectors = self._get_model().encode(
            texts,
            normalize_embeddings=True,
            show_progress_bar=False,
        )
        return vectors.tolist()

    def embed_query(self, text: str) -> list[float]:
        vectors = self._get_model().encode(
            [f"{BGE_QUERY_PREFIX}{text}"],
            normalize_embeddings=True,
            show_progress_bar=False,
        )
        return vectors[0].tolist()


class LegalKnowledgeService:
    """本地法条与合同模板的 Chroma 检索服务。"""

    def __init__(
        self,
        persist_dir: str | Path = settings.CHROMA_PERSIST_DIR,
        data_dir: str | Path = settings.KNOWLEDGE_DATA_DIR,
        embedder: Embedder | None = None,
        collection_name: str = COLLECTION_NAME,
    ) -> None:
        self.persist_dir = Path(persist_dir)
        self.data_dir = Path(data_dir)
        self.embedder = embedder or SentenceTransformerEmbedder()
        self.collection_name = collection_name
        self._client: Any | None = None
        self._collection: Any | None = None
        self._seed_lock = threading.Lock()
        self._seeded = False

    def _get_collection(self) -> Any:
        if self._collection is not None:
            return self._collection

        import chromadb
        from chromadb.config import Settings

        self.persist_dir.mkdir(parents=True, exist_ok=True)
        self._client = chromadb.PersistentClient(
            path=str(self.persist_dir),
            settings=Settings(anonymized_telemetry=False),
        )
        self._collection = self._client.get_or_create_collection(
            name=self.collection_name,
            metadata={"hnsw:space": "cosine"},
        )
        return self._collection

    def _load_records(self) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        for path in sorted(self.data_dir.glob("*.jsonl")):
            with path.open("r", encoding="utf-8") as handle:
                for line_number, line in enumerate(handle, start=1):
                    if not line.strip():
                        continue
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError as exc:
                        raise ValueError(f"{path.name}:{line_number} JSON 格式错误") from exc
                    self._validate_record(record, f"{path.name}:{line_number}")
                    records.append(record)
        return records

    @staticmethod
    def _validate_record(record: dict[str, Any], location: str) -> None:
        required = {"source_id", "source", "title", "text", "knowledge_type"}
        missing = required - set(record)
        if missing:
            raise ValueError(f"{location} 缺少字段: {', '.join(sorted(missing))}")
        if record["knowledge_type"] not in SUPPORTED_KNOWLEDGE_TYPES:
            raise ValueError(f"{location} knowledge_type 非法")

    def ensure_seed_data(self) -> int:
        """幂等写入项目内演示知识库，返回当前集合记录数。"""
        if self._seeded:
            return self._get_collection().count()

        with self._seed_lock:
            if self._seeded:
                return self._get_collection().count()

            records = self._load_records()
            if not records:
                self._seeded = True
                return self._get_collection().count()

            collection = self._get_collection()
            ids = [record["source_id"] for record in records]
            documents = [record["text"] for record in records]
            metadatas = [
                {
                    "source": record["source"],
                    "article": record.get("article") or "",
                    "title": record["title"],
                    "knowledge_type": record["knowledge_type"],
                    "category": record.get("category") or "general",
                }
                for record in records
            ]
            embeddings = self.embedder.embed_documents(documents)
            collection.upsert(
                ids=ids,
                documents=documents,
                embeddings=embeddings,
                metadatas=metadatas,
            )
            self._seeded = True
            logger.info("已加载 %s 条法律知识记录", len(records))
            return collection.count()

    def search(
        self,
        query: str,
        *,
        knowledge_type: str | None = None,
        category: str | None = None,
        top_k: int = DEFAULT_TOP_K,
    ) -> list[dict[str, Any]]:
        query = query.strip()
        if not query:
            return []
        if knowledge_type and knowledge_type not in SUPPORTED_KNOWLEDGE_TYPES:
            raise ValueError("knowledge_type 必须是 legal 或 template")

        self.ensure_seed_data()
        collection = self._get_collection()
        top_k = max(1, min(int(top_k), MAX_TOP_K))

        where: dict[str, Any] | None = None
        conditions: list[dict[str, Any]] = []
        if knowledge_type:
            conditions.append({"knowledge_type": knowledge_type})
        if category:
            conditions.append({"category": category})
        if len(conditions) == 1:
            where = conditions[0]
        elif len(conditions) > 1:
            where = {"$and": conditions}

        query_kwargs: dict[str, Any] = {
            "query_embeddings": [self.embedder.embed_query(query)],
            "n_results": top_k,
            "include": ["documents", "metadatas", "distances"],
        }
        if where:
            query_kwargs["where"] = where
        result = collection.query(**query_kwargs)

        ids = (result.get("ids") or [[]])[0]
        documents = (result.get("documents") or [[]])[0]
        metadatas = (result.get("metadatas") or [[]])[0]
        distances = (result.get("distances") or [[]])[0]

        hits: list[dict[str, Any]] = []
        for source_id, document, metadata, distance in zip(ids, documents, metadatas, distances):
            similarity = max(0.0, 1.0 - float(distance))
            if similarity < MIN_SIMILARITY:
                continue
            metadata = metadata or {}
            hits.append(
                {
                    "source_id": source_id,
                    "source": metadata.get("source", ""),
                    "article": metadata.get("article") or None,
                    "title": metadata.get("title", ""),
                    "excerpt": document or "",
                    "knowledge_type": metadata.get("knowledge_type", "legal"),
                    "category": metadata.get("category", "general"),
                    "similarity": round(similarity, 4),
                }
            )
        return hits
