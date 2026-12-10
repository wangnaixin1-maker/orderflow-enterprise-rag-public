from qdrant_client import QdrantClient
from qdrant_client.models import Distance, VectorParams
from uuid import NAMESPACE_URL, uuid5
from qdrant_client.models import PointStruct
from qdrant_client.models import (
    Filter,
    FieldCondition,
    MatchValue,
    MatchAny,
)
from uuid import NAMESPACE_URL, uuid5
from qdrant_client.models import PointStruct
from qdrant_client import QdrantClient
from qdrant_client.models import TextQuery
from qdrant_client.models import TextIndexParams,TextIndexType


def _validate_retrieval_scope(user_id, allowed_version_ids, allowed_index_run_ids):
    if type(user_id) is not int or user_id <= 0:
        raise ValueError("用户编号必须为正整数")
    for values in (allowed_version_ids, allowed_index_run_ids):
        if not isinstance(values, list) or any(type(value) is not int or value <= 0 for value in values):
            raise ValueError("版本和索引批次编号必须为正整数列表")
# chunks = [
#     {
#         "chunk_id": "c5a60d53972e3af72be3c47c742d5571112943e80457077e98ab9045c8d080b1",
#         "document_version_id": 2,
#         "segment_index": 1,
#         "chunk_index": 1,
#         "page_number": None,
#         "paragraph_number": 1,
#         "start_char": 0,
#         "end_char": 4,
#         "text": "ABCD",
#     },
#     {
#         "chunk_id": "e6feb04682489d9e80e2cd1fa83c1064e74164db715d7b2203973af3c2ecd058",
#         "document_version_id": 2,
#         "segment_index": 1,
#         "chunk_index": 2,
#         "page_number": None,
#         "paragraph_number": 1,
#         "start_char": 3,
#         "end_char": 7,
#         "text": "DEFG",
#     },
# ]

# vectors = [
#     [0.12, -0.34, 0.56],
#     [0.23, -0.45, 0.67],
# ]

def ensure_document_collection(
    client: QdrantClient,
    collection_name: str,
    model_name: str,
    model_digest: str,
    dimension: int,
) -> None:
    """创建文档向量集合，或核对已有集合的模型版本、维度和相似度算法。"""
    if collection_name.strip()=="":
        raise ValueError("参数错误")
    if model_name.strip()=="":
        raise ValueError("参数错误")

    if model_digest.strip()=="":
        raise ValueError("参数错误")
    if dimension<=0:
        raise ValueError("参数错误")
    expected_metadata={
        "model_name":model_name,
        "model_digest":model_digest,
    }
    exists = client.collection_exists(
        collection_name=collection_name,
    )
    if exists==False:
        client.create_collection(
            collection_name=collection_name,
            vectors_config=VectorParams(
                size=dimension,
                distance=Distance.COSINE,
            ),
            metadata=expected_metadata,
        )
        # TextQuery ranks a scored payload index, not the unnamed dense vector.
        # Only initialize a collection created here; never rebuild a shared collection on reads.
        client.create_payload_index(collection_name=collection_name,field_name='text',
            field_schema=TextIndexParams(type=TextIndexType.TEXT,scoring=True),wait=True)
    info = client.get_collection(
        collection_name=collection_name,
    )

    vector_config = info.config.params.vectors
    actual_metadata = info.config.metadata or {}
    if not isinstance(vector_config,VectorParams):
        raise RuntimeError("集合向量配置不符合预期")
    if vector_config.size != dimension:
        raise RuntimeError("集合向量维度不匹配")
    if vector_config.distance != Distance.COSINE:
        raise RuntimeError("集合相似度算法不匹配")
    if actual_metadata.get("model_name") != model_name:
        raise RuntimeError("集合嵌入模型不匹配")
    if actual_metadata.get("model_digest") != model_digest:
        raise RuntimeError("集合嵌入模型版本不匹配")

def save_chunk_vectors(
    client: QdrantClient,
    collection_name: str,
    user_id: int,
    chunks: list[dict],
    vectors: list[list[float]],
    model_name: str,
    model_digest: str,
    dimension: int,
) -> int:
    """核对集合配置，保存片段向量与来源，返回本次写入的记录数量。"""

    # 1. 检查本批数据。
    if user_id <= 0 or dimension <= 0:
        raise ValueError("参数错误")

    if len(chunks) != len(vectors):
        raise ValueError("片段数量和向量数量不匹配")

    if not chunks:
        return 0

    # 2. 在 Python 内存中组装待写入的记录。
    points = []

    for index, chunk in enumerate(chunks):
        vector = vectors[index]

        if len(vector) != dimension:
            raise ValueError("向量维度不匹配")

        point_id = str(
            uuid5(NAMESPACE_URL, chunk["chunk_id"])
        )

        payload = chunk.copy()
        payload["user_id"] = user_id

        point = PointStruct(
            id=point_id,
            vector=vector,
            payload=payload,
        )

        points.append(point)

    # 3. 确保目标集合存在，并且配置符合要求。
    ensure_document_collection(
        client=client,
        collection_name=collection_name,
        model_name=model_name,
        model_digest=model_digest,
        dimension=dimension,
    )

    # 4. 将组装好的整批记录写入 Qdrant。
    client.upsert(
        collection_name=collection_name,
        points=points,
        wait=True,
    )

    # 5. 返回本批写入的记录数量。
    return len(points)


def search_chunk_vectors(
    client: QdrantClient,
    collection_name: str,
    query_vector: list[float],
    model_name: str,
    model_digest: str,
    dimension: int,
    user_id: int,
    allowed_version_ids: list[int],
    allowed_index_run_ids: list[int],
    limit: int = 5,

) -> list[dict]:
    """核对已有集合配置，按问题向量检索片段，返回原文、来源和分数。"""
    _validate_retrieval_scope(user_id, allowed_version_ids, allowed_index_run_ids)
    if collection_name.strip()=="" or model_name.strip()=="" or model_digest.strip()=="":
        raise ValueError("参数错误")
    if dimension<=0:
        raise ValueError("参数错误")
    if len(query_vector) != dimension:
        raise ValueError("参数错误")
    if limit<1 or limit>20:
        raise ValueError("参数错误")
    if user_id<=0:
        raise ValueError("参数错误")
    if not allowed_version_ids:
        return []
    for mv in allowed_version_ids:
        if mv<=0:
            raise ValueError("参数错误")

    if not allowed_index_run_ids:
        return []
    for mv in allowed_index_run_ids:
        if mv<=0 :
            raise ValueError("索引批次编号必须大于零")

    info = client.get_collection(
        collection_name=collection_name,
    )

    vector_config = info.config.params.vectors
    actual_metadata = info.config.metadata or {}
    if not isinstance(vector_config,VectorParams):
        raise RuntimeError("集合向量配置不符合预期")
    if vector_config.size != dimension:
        raise RuntimeError("集合向量维度不匹配")
    if vector_config.distance != Distance.COSINE:
        raise RuntimeError("集合相似度算法不匹配")
    if actual_metadata.get("model_name") != model_name:
        raise RuntimeError("集合嵌入模型不匹配")
    if actual_metadata.get("model_digest") != model_digest:
        raise RuntimeError("集合嵌入模型版本不匹配")
    query_filter = Filter(
        must=[
            FieldCondition(
                key="user_id",
                match=MatchValue(value=user_id),
            ),
            FieldCondition(
                key="document_version_id",
                match=MatchAny(any=allowed_version_ids),
            ),
            FieldCondition(
                key="index_run_id",
                match=MatchAny(any=allowed_index_run_ids),
            ),
        ]
    )


    response = client.query_points(
        collection_name=collection_name,
        query=query_vector,
        query_filter=query_filter,
        limit=limit,
        with_payload=True,
        with_vectors=False,
    )
    result_list = []

    for hit in response.points:
        if not hit.payload:
            raise RuntimeError("片段业务信息缺失")

        new_payload = hit.payload.copy()
        new_payload["point_id"] = str(hit.id)
        new_payload["score"] = hit.score

        result_list.append(new_payload)

    return result_list




def search_keyword_chunks(
    client: QdrantClient,
    collection_name: str,
    question: str,
    user_id: int,
    allowed_version_ids: list[int],
    allowed_index_run_ids: list[int],
    limit: int = 5,
) -> list[dict]:
    """在授权版本范围内检索关键词，返回按BM25分数降序排列的片段。"""
    _validate_retrieval_scope(user_id, allowed_version_ids, allowed_index_run_ids)
    if collection_name.strip()=="":
        raise ValueError
    if question.strip()=="":
        raise ValueError
    if user_id<=0:
        raise ValueError
    for mv in allowed_version_ids:
        if mv<=0:
            raise ValueError
    if limit<1 or limit>20:
        raise ValueError
    if not allowed_version_ids:
        return []
    if not allowed_version_ids or not allowed_index_run_ids:
        return []

    for index_run_id in allowed_index_run_ids:
        if type(index_run_id) is not int or index_run_id <= 0:
            raise ValueError("索引批次编号必须大于零")

    query_filter = Filter(
        must=[
            FieldCondition(
                key="user_id",
                match=MatchValue(value=user_id),
            ),
            FieldCondition(
                key="document_version_id",
                match=MatchAny(any=allowed_version_ids),
            ),
            FieldCondition(
                key="index_run_id",
                match=MatchAny(any=allowed_index_run_ids),
            ),
        ]
    )
    question_text = question.strip()

    response = client.query_points(
        collection_name=collection_name,
        query=TextQuery(text=question_text),
        using="text",
        query_filter=query_filter,
        limit=limit,
        with_payload=True,
        with_vectors=False,
    )

    result_list = []

    for hit in response.points:
        if not hit.payload:
            raise RuntimeError("片段业务信息缺失")

        hit_payload = hit.payload.copy()
        hit_payload["point_id"] = str(hit.id)
        hit_payload["score"] = hit.score

        result_list.append(hit_payload)

    result_list.sort(
        key=lambda item: (
            -item["score"],
            item["chunk_id"],
        )
    )

    return result_list
def verify_chunk_vectors(
            client: QdrantClient,
            collection_name: str,
            user_id: int,
            index_run_id: int,
            chunks: list[dict],
            dimension: int,
    ) -> int:
        """回读本次预期片段，核对业务字段和向量维度，返回核对数量。"""
        if type(index_run_id) is not int or index_run_id <= 0:
            raise ValueError("索引执行编号必须大于零")
        if (
            not isinstance(collection_name, str) or collection_name.strip() == ""
            or type(user_id) is not int or user_id <= 0
            or type(dimension) is not int or dimension <= 0
            or not isinstance(chunks, list)
        ):
            raise ValueError("回读核对参数不合法")

        if not chunks:
            return 0

        expected_by_id = {}

        for chunk in chunks:
            if not isinstance(chunk, dict) or not isinstance(chunk.get("chunk_id"), str) or not chunk["chunk_id"].strip():
                raise ValueError("片段编号不合法")
            # 与 save_chunk_vectors() 使用相同的点编号规则。
            point_id = build_index_point_id(
                index_run_id,
                chunk["chunk_id"],
            )
            if point_id in expected_by_id:
                raise ValueError("片段编号重复")

            payload = chunk.copy()
            payload["user_id"] = user_id
            payload["index_run_id"] = index_run_id
            expected_by_id[point_id] = payload

        # 取出字典的全部键，也就是预期的点编号。
        point_ids = list(expected_by_id)
        verified_count = 0

        # 每批读取128个点。
        for start in range(0, len(point_ids), 128):
            batch_ids = point_ids[start:start + 128]

            records = client.retrieve(
                collection_name=collection_name,
                ids=batch_ids,
                with_payload=True,
                with_vectors=True,
            )
            if len(records) != len(batch_ids):
                raise RuntimeError("索引片段回读数量不完整")

            records_by_id = {}
            for record in records:
                record_id = str(record.id)
                if record_id in records_by_id:
                    raise RuntimeError("回读片段编号重复")
                records_by_id[record_id] = record

            for point_id in batch_ids:
                record = records_by_id.get(point_id)
                if record is None:
                    raise RuntimeError("预期索引片段不存在")

                if not isinstance(record.payload, dict):
                    raise RuntimeError("索引片段业务信息缺失")

                for field, expected_value in expected_by_id[point_id].items():
                    if (
                            field not in record.payload
                            or record.payload[field] != expected_value
                    ):
                        raise RuntimeError(f"索引片段字段不匹配：{field}")

                vector = record.vector
                if not isinstance(vector, list) or len(vector) != dimension:
                    raise RuntimeError("索引片段向量维度不匹配")

                verified_count += 1

        return verified_count








def build_index_point_id(
    index_run_id: int,
    chunk_id: str,
) -> str:
    """根据索引执行编号和片段编号，生成稳定的向量点编号。"""
    if type(index_run_id) is not int or index_run_id <= 0:
        raise ValueError("索引执行编号必须大于零")

    if not isinstance(chunk_id, str):
        raise ValueError("片段编号必须是字符串")
    new_chunk_id = chunk_id.strip()
    if new_chunk_id == "":
        raise ValueError("片段编号不能为空")

    new_name = f"index_run:{index_run_id}:chunk:{new_chunk_id}"

    point_id = str(uuid5(NAMESPACE_URL, new_name))
    return point_id

def save_chunk_vectors(
            client: QdrantClient,
            collection_name: str,
            user_id: int,
            index_run_id: int,
            chunks: list[dict],
            vectors: list[list[float]],
            model_name: str,
            model_digest: str,
            dimension: int,
    ) -> int:
    if type(index_run_id) is not int or index_run_id <= 0 or type(user_id) is not int or user_id <= 0:
        raise ValueError
    if len(chunks) != len(vectors):
        raise ValueError("片段数量与向量数量不一致")

    points = []

    for index, chunk in enumerate(chunks):
        vector = vectors[index]

        if len(vector) != dimension:
            raise ValueError("向量维度不匹配")

        chunk_dict = chunk.copy()
        chunk_id = chunk_dict["chunk_id"]

        point_id = build_index_point_id(index_run_id, chunk_id)

        chunk_dict["user_id"] = user_id
        chunk_dict["index_run_id"] = index_run_id

        point = PointStruct(
            id=point_id,
            vector=vector,
            payload=chunk_dict,
        )

        points.append(point)
    ensure_document_collection(
        client=client,
        collection_name=collection_name,
        model_name=model_name,
        model_digest=model_digest,
        dimension=dimension,
    )

    client.upsert(
        collection_name=collection_name,
        points=points,
        wait=True,
    )

    return len(points)


    # result_list=[]
    #
    # for hit in response.points:
    #     result_dict = {}
    #     if not hit.payload:
    #         raise RuntimeError
    #     else:
    #         hit_payload = hit.payload.copy()
    #
    #         chunk_id=hit.payload["chunk_id"]
    #         result_dict[chunk_id]={
    #             hit_payload["point_id"] = str(hit.id),
    #         hit_payload["score"] = hit.score,
    #         }
    #         result_list.append(result_dict)
    # return result_list






# {
#   "points": [
#     {
#       "id": "d36964d6-ddf4-58a3-b5d6-3ff2604b813e",
#       "version": 1,
#       "score": 0.82,
#       "payload": {
#         "chunk_id": "c5a60d53972e3af72be3c47c742d5571112943e80457077e98ab9045c8d080b1",
#         "document_version_id": 2,
#         "segment_index": 1,
#         "chunk_index": 1,
#         "page_number": null,
#         "paragraph_number": 1,
#         "start_char": 0,
#         "end_char": 4,
#         "text": "ABCD",
#         "user_id": 3
#       },
#       "vector": null,
#       "shard_key": null,
#       "order_value": null
#     }
#   ]
# }


# payload = {
#     "chunk_id": "c5a60d53972e3af72be3c47c742d5571112943e80457077e98ab9045c8d080b1",
#     "document_version_id": 2,
#     "segment_index": 1,
#     "chunk_index": 1,
#     "page_number": None,
#     "paragraph_number": 1,
#     "start_char": 0,
#     "end_char": 4,
#     "text": "ABCD",
#     "user_id": 3,
# }

