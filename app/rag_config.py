"""Public RAG resource selection; no credentials or publication/index state."""
import os

COLLECTION_NAME = os.getenv('ORDERFLOW_RAG_COLLECTION', 'orderflow_l24_storage_probe_qwen3_v1')
EMBEDDING_MODEL = 'qwen3-embedding:0.6b'
EMBEDDING_DIGEST = 'ac6da0dfba84a81fdbfbaf330198c33cd77c4cdfc53e8bc50eb581914a15621d'
EMBEDDING_DIMENSION = 1024
INDEX_CHUNK_SIZE = 800
INDEX_OVERLAP = 100
EMBEDDING_BASE_URL = os.getenv(
    "ORDERFLOW_EMBEDDING_BASE_URL",
    "http://127.0.0.1:11434",
)

QDRANT_URL = os.getenv(
    "ORDERFLOW_QDRANT_URL",
    "http://127.0.0.1:6333",
)
