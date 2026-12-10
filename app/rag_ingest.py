import json
import logging
from hashlib import sha256
from pathlib import Path
from uuid import uuid4
logger = logging.getLogger(__name__)
def split_text_with_overlap(
    text: str,
    chunk_size: int = 800,
    overlap: int = 100,
) -> list[dict]:
    """按字符切分文本，保留重叠内容和原文位置。"""
    if chunk_size<=0 or overlap<0 or overlap>=chunk_size:
        raise ValueError("切分参数不合法")
    if text.strip()=="":
        return []
    chunk_list=[]
    start_char=0
    while start_char < len(text):
        chunk_dict = {}
        end_char = min(start_char + chunk_size, len(text))

        chunk_text = text[start_char:end_char]
        chunk_dict["text"] = chunk_text
        chunk_dict["start_char"] = start_char
        chunk_dict["end_char"] = end_char
        chunk_list.append(chunk_dict)

        if end_char == len(text):
            break

        start_char = end_char - overlap

    return chunk_list



def build_document_chunks(
    parsed_result: dict,
    chunk_size: int = 800,
    overlap: int = 100,
) -> list[dict]:
    """切分解析文本，为每个片段附上文档版本和来源位置。"""
    if parsed_result["document_version_id"] <= 0:
        raise ValueError("文档版本ID必须大于零")

    if chunk_size <= 0 or overlap < 0 or overlap >= chunk_size:
        raise ValueError("切分参数不合法")

    new_chunk_list=[]
    number_segments = 0
    munber = 0
    for chunk in parsed_result["segments"]:
        number_segments += 1

        document_text = chunk["text"]
        split_string = split_text_with_overlap(
            document_text,
            chunk_size,
            overlap,
        )

        for mv in split_string:
            munber += 1

            new_dict = {
                "document_version_id": parsed_result["document_version_id"],
                "segment_index": number_segments,
                "chunk_index": munber,
                "page_number": chunk["page_number"],
                "paragraph_number": chunk["paragraph_number"],
                "start_char": mv["start_char"],
                "end_char": mv["end_char"],
                "text": mv["text"],
            }

            new_dict["chunk_id"] = build_chunk_id(new_dict)
            new_chunk_list.append(new_dict)

    return new_chunk_list


def build_chunk_id(chunk: dict) -> str:
    """根据文档版本、原段落位置和文字，生成稳定的片段编号。"""
    identity_data={
        "document_version_id": chunk["document_version_id"],
        "segment_index": chunk["segment_index"],
        "start_char": chunk["start_char"],
        "end_char": chunk["end_char"],
        "text": chunk["text"],
    }
    identity_json=json.dumps(identity_data, ensure_ascii=False,sort_keys=True)
    identity_bytes=identity_json.encode("utf-8")
    return sha256(identity_bytes).hexdigest()








def save_document_chunks(
    parsed_result: dict,
    storage_root: Path,
    chunk_size: int = 800,
    overlap: int = 100,
) -> str:
    """生成并保存某个文档版本的片段清单，返回相对文件名。"""
    chunks = build_document_chunks(
        parsed_result,
        chunk_size,
        overlap,
    )

    payload = {
        "document_version_id": parsed_result["document_version_id"],
        "chunking": {
            "strategy": "fixed_chars_v1",
            "chunk_size": chunk_size,
            "overlap": overlap,
        },
        "chunks": chunks,
    }

    payload_json = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        indent=2,
    )

    storage_root.mkdir(parents=True, exist_ok=True)

    stored_name = (
        f"version_{parsed_result['document_version_id']}_chunks.json"
    )
    temp_name = f"{stored_name}.{uuid4().hex}.tmp"

    temp_path = storage_root / temp_name
    full_path = storage_root / stored_name

    Create = False

    try:
        with temp_path.open("x", encoding="utf-8") as target:
            Create = True
            target.write(payload_json)

        temp_path.replace(full_path)

        return stored_name

    except Exception:
        if Create:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                logger.exception(
                    "清理片段清单临时文件失败，文件=%s",
                    temp_path,
                )

        raise

# def save_document_chunks(
#     parsed_result: dict,
#     storage_root: Path,
#     chunk_size: int = 800,
#     overlap: int = 100,
# ) -> str:
#     """生成并保存某个文档版本的片段清单，返回相对文件名。"""
#     chunks=build_document_chunks(
#         parsed_result,
#         chunk_size,
#         overlap,
#     )
#     payload = {
#         "document_version_id": parsed_result["document_version_id"],
#         "chunking": {
#             "strategy": "fixed_chars_v1",
#             "chunk_size": chunk_size,
#             "overlap": overlap,
#         },
#         "chunks": chunks,
#     }
#     payload_json=json.dumps(payload, ensure_ascii=False,sort_keys=True)
#     stored_name= f"version_{parsed_result['document_version_id']}_chunks.json"
#     temp_name = f"{stored_name}.{uuid4().hex}.tmp"
#     temp_path = storage_root/temp_name
#     full_path=storage_root/stored_name
#     Create=False
#     try:
#         with temp_path.open(mode="w", encoding="utf-8") as target:
#             Create=True
#             target.write(payload_json)
#         temp_path.replace(full_path)
#         return stored_name
#     except :
#         try:
#             if Create==True:
#                 full_path.unlink(missing_ok=True)
#                 raise
#
#         except:
#
#             raise ValueError("清理失败")
