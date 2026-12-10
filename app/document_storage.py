
from pathlib import Path

from hashlib import sha256
from uuid import uuid4

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from fastapi import UploadFile

import json
from pathlib import Path
from uuid import uuid4
def validate_document_filename(filename: str | None) -> str:
    """检查上传文件名，返回小写扩展名；不合法时抛出 ValueError。"""
    if filename is None:
        raise  ValueError("文件名不能为空")
    transform_filename=filename.strip()
    if  transform_filename=="":
        raise ValueError("文件名不能为空")
    if len(transform_filename) > 255:
        raise ValueError("文件名过长")

    error_list=[
        "/",
        "\\",
        ":",
        "\x00",
    ]
    for invalid_char in error_list:
        if invalid_char in transform_filename:
            raise ValueError("文件名包含非法字符")
    extension = Path(transform_filename).suffix.lower()
    allow_input=[
        ".md",
        ".pdf",
        ".txt",
        ".docx",
        ".png", ".jpg", ".jpeg",
    ]
    if extension not in allow_input:
       raise ValueError("不支持的文件类型")
    else:
        return extension

def save_uploaded_file(
        upload: "UploadFile",
        storage_root: Path,
        max_bytes: int = 10 * 1024 * 1024,
) -> dict:
    """校验并保存上传文件，返回文件元信息；写入失败时清理本次文件。"""
    if max_bytes<=0:
        raise ValueError("文件大小上限必须大于零")
    extension_name=validate_document_filename(upload.filename)
    upload.file.seek(0)
    content=upload.file.read(max_bytes+1)

    file_size = len(content)

    if file_size == 0:
        raise ValueError("文件不能为空")

    if file_size > max_bytes:
        raise ValueError("文件超过大小限制")
    validate_uploaded_content(extension_name, content)
    file_hash=sha256(content).hexdigest()
    stored_name=f"{uuid4().hex}{extension_name}"
    storage_root.mkdir(parents=True,exist_ok=True)
    full_path=storage_root/stored_name
    created = False

    try:
        with full_path.open("xb") as target:
            created = True
            target.write(content)
    except Exception:
        if created:
            full_path.unlink(missing_ok=True)
        raise
    return {
        "original_filename": upload.filename.strip(),
        "storage_path": stored_name,
        "file_size": file_size,
        "sha256": file_hash,
    }


def validate_uploaded_content(extension: str, content: bytes) -> None:
    """Type signatures/decoded dimensions, never trusting a browser MIME label."""
    from io import BytesIO
    if extension in {'.png','.jpg','.jpeg'}:
        from app.ocr import check_image
        check_image(BytesIO(content),expected='PNG' if extension=='.png' else 'JPEG')
    elif extension=='.pdf':
        if not content.startswith(b'%PDF-'):raise ValueError('PDF文件类型与内容不匹配')
    elif extension=='.docx':
        from zipfile import ZipFile,BadZipFile
        try:
            with ZipFile(BytesIO(content)) as archive:
                if not {'[Content_Types].xml','word/document.xml'}<=set(archive.namelist()):raise ValueError('DOCX内容不合法')
                if len(archive.infolist())>1000 or sum(i.file_size for i in archive.infolist())>50*1024*1024:
                    raise ValueError('DOCX展开内容超过限制')
        except BadZipFile:raise ValueError('DOCX文件类型与内容不匹配') from None
def save_document_parse_result(
    parsed_result: dict,
    processing_run_id: int,
    storage_root: Path,
) -> str:
    """保存提取结果，返回相对文件名；写入失败时清理本次文件。"""
    if processing_run_id <=0:
        raise ValueError("处理记录ID必须大于零")
    content = json.dumps(
        parsed_result,
        ensure_ascii=False,
        indent=2,
    )
    storage_root.mkdir(parents=True, exist_ok=True)

    stored_name = f"run_{processing_run_id}_{uuid4().hex}.json"
    store_path = storage_root/stored_name
    can_create=False
    try:
        can_create = True
        with store_path.open("x",encoding="utf-8") as target:

            target.write(content)

    except Exception:
        if can_create==True:
            store_path.unlink(missing_ok=True)
        raise

    if can_create==True:
        return stored_name
