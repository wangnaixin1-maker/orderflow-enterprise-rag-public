from ollama import Client
import sys

from app.rag_config import EMBEDDING_BASE_URL
def embed_texts(
    texts: list[str],
    model_name: str,
    expected_digest: str,
    expected_dimension: int,
    timeout_seconds: float = 60.0,
) -> list[list[float]]:
    """请求文本向量，核对模型版本、返回数量与维度。"""
    if not isinstance(texts, list) or not texts:
        raise ValueError("文本列表不能为空")

    for mv in texts:
        if not isinstance(mv, str) or mv.strip() == "":
            raise ValueError("文本必须是非空白字符串")

    if not isinstance(model_name, str) or model_name.strip() == "":
        raise ValueError("模型名称不能为空")

    if not isinstance(expected_digest, str) or expected_digest.strip() == "":
        raise ValueError("模型版本指纹不能为空")

    if expected_dimension is None or expected_dimension <= 0:
        raise ValueError("预期维度必须大于零")

    if timeout_seconds is None or timeout_seconds <= 0:
        raise ValueError("超时设置必须大于零")

    client = Client(
        host=EMBEDDING_BASE_URL,
        timeout=timeout_seconds,
        trust_env=False,
    )

    try:
        installed = client.list()
        selected_model = None

        for mv in installed.models:
            if mv.model == model_name:
                selected_model = mv
                break

        if selected_model is None:
            raise RuntimeError("嵌入模型不可见")

        if selected_model.digest != expected_digest:
            raise RuntimeError("嵌入模型版本不匹配")

        response = client.embed(
            model=model_name,
            input=texts,
            truncate=False,
        )

        vectors = response.embeddings

        if len(vectors) != len(texts):
            raise RuntimeError("返回的向量数量不匹配")

        for vector in vectors:
            if len(vector) != expected_dimension:
                raise RuntimeError("返回的向量维度不匹配")

        return vectors

    finally:
        business_failed = sys.exc_info()[0] is not None
        try:
            client.close()
        except Exception:
            if not business_failed:
                raise
