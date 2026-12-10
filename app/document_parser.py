from pathlib import Path
from docx import Document as WordDocument
from pypdf import PdfReader
import tempfile
import json
import os
import subprocess
import sys
from time import monotonic
from app.ocr import DocumentOCRFailure, MAX_DOCUMENT_SECONDS, MAX_PAGES, MAX_PIXELS, recognize_image
def extract_text_file(file_path: Path) -> list[dict]:
    """读取 UTF-8 文本文件，返回带段落编号的文本。"""
    extension = Path(file_path).suffix.lower()
    list=[".txt",".md"]
    if extension not in list:
        raise ValueError("不支持的文本文件类型")
    try:
        content = file_path.read_text(encoding="utf-8-sig")
        if content.strip() == "":
            raise ValueError("文档没有可提取文本")
        lines = content.splitlines()
    except UnicodeDecodeError as ex:
        raise ValueError("文件不是有效的 UTF-8 文本")from ex

    content_list = []
    paragraph_lines = []
    para_num = 0

    for mv in lines:
        if mv.strip() != "":
            paragraph_lines.append(mv)

        elif len(paragraph_lines) > 0:
            para_num += 1

            content_dict = {
                "page_number": None,
                "paragraph_number": para_num,
                "text": "\n".join(paragraph_lines),
            }

            content_list.append(content_dict)
            paragraph_lines = []
    if len(paragraph_lines)>0:
        para_num += 1
        content_dict = {
            "page_number": None,
            "paragraph_number": para_num,
            "text": "\n".join(paragraph_lines),
        }
        content_list.append(content_dict)
        paragraph_lines=[]

    return content_list

def extract_docx_file(file_path: Path) -> list[dict]:
    """提取无表格 DOCX 的正文，保留原始段落序号。"""
    extension = Path(file_path).suffix.lower()
    if extension!=".docx":
        raise ValueError("不支持的DOCX文件类型")
    document=WordDocument(str(file_path))
    if len(document.tables)>0:
        raise ValueError("当前 DOCX 提取暂不支持表格")
    content_list=[]

    for paragraph_number,paragraph in enumerate(
        document.paragraphs,
        start=1
    ):
        text = paragraph.text
        if text.strip() != "":
            document.dict={
                "page_number": None,
                "paragraph_number": paragraph_number,
                "text": text,
            }
            content_list.append(document.dict)
    if  content_list:
        return content_list
    else:
        raise ValueError("文档没有可提取文本")


def extract_pdf_file(file_path: Path) -> list[dict]:
    """Native text first; image-only pages use bounded, local CPU OCR."""
    pdf_list=[]
    extension=Path(file_path).suffix.lower()
    if extension!=".pdf":
        raise ValueError("不支持的 PDF 文件类型")
    with file_path.open("rb") as source:
        reader=PdfReader(source)
        if reader.is_encrypted:
            raise ValueError("暂不支持加密 PDF")
        if not 1<=len(reader.pages)<=MAX_PAGES:
            raise DocumentOCRFailure('PDF_PAGE_LIMIT')
        deadline=monotonic()+MAX_DOCUMENT_SECONDS
        for page_number,page in enumerate(reader.pages, start=1):
            if monotonic()>=deadline:raise DocumentOCRFailure('OCR_TIMEOUT')
            text=page.extract_text() or ''
            if text.strip() != "":
                 pdf_dict={
                    "page_number": page_number,
                    "paragraph_number": None,
                    "text": text,
                    "source_type": "TEXT",
                }
                 pdf_list.append(pdf_dict)
            else:
                try:
                    import pypdfium2 as pdfium
                except ImportError:
                    raise DocumentOCRFailure('OCR_DEPENDENCY_UNAVAILABLE') from None
                with tempfile.TemporaryDirectory(prefix='orderflow-pdf-page-') as directory:
                    document=pdfium.PdfDocument(str(file_path))
                    try:
                        scanned=document[page_number-1]
                        try:
                            width,height=scanned.get_size()
                            if width*height*4>MAX_PIXELS:raise DocumentOCRFailure('IMAGE_PIXEL_LIMIT')
                            bitmap=scanned.render(scale=2)
                            try:
                                image=bitmap.to_pil()
                                try:
                                    path=Path(directory)/'page.png';image.save(path)
                                finally:image.close()
                            finally:bitmap.close()
                        finally:scanned.close()
                    finally:document.close()
                    pdf_list.extend(recognize_image(path,page_number=page_number,timeout_seconds=deadline-monotonic()))

        if not pdf_list:
            raise DocumentOCRFailure('OCR_EMPTY_TEXT')
        return pdf_list



def _extract_document_contents(
    file_path: Path,
    document_version_id: int,
) -> dict:  ##从文件中提取文字
    """按文件类型提取文本，返回文档版本编号和文本片段。"""
    if document_version_id<=0:
        raise ValueError("文档版本ID必须大于零")

    if not file_path.is_file() or file_path.stat().st_size>10*1024*1024:
        raise ValueError('文件不存在或超过大小限制')
    extension_list=[".docx",".pdf",".txt",".md",".png",".jpg",".jpeg"]
    extension=Path(file_path).suffix.lower()
    if extension==".docx":
        docx_list=extract_docx_file(file_path)
        segments =docx_list
    if extension==".pdf":
        pdf_list=extract_pdf_file(file_path)
        segments =pdf_list
    if extension==".txt":
        txt_list=extract_text_file(file_path)
        segments =txt_list
    if extension==".md":
        md_list=extract_text_file(file_path)
        segments =md_list
    if extension in {'.png','.jpg','.jpeg'}:
        segments=recognize_image(file_path)
    if extension not in extension_list:
        raise ValueError("不支持的文档类型")
    return {
        "document_version_id": document_version_id,
        "segments": segments,
    }


def extract_document(file_path:Path, document_version_id:int) -> dict:
    """One owned parser process bounds native PDF decoding and OCR to 60 seconds."""
    if type(document_version_id) is not int or document_version_id<=0:
        raise ValueError('文档版本ID必须大于零')
    file_path=Path(file_path)
    if not file_path.is_file() or file_path.stat().st_size>10*1024*1024:
        raise ValueError('文件不存在或超过大小限制')
    with tempfile.TemporaryDirectory(prefix='orderflow-parse-') as directory:
        result=Path(directory)/'result.json'
        process=subprocess.Popen([sys.executable,'-B','-m','app.document_parse_worker',
            str(file_path.resolve()),str(document_version_id),str(result)],
            cwd=Path(__file__).resolve().parents[1],stdout=subprocess.PIPE,stderr=subprocess.PIPE,
            env=dict(os.environ,ORDERFLOW_PARSE_CHILD='1',PYTHONDONTWRITEBYTECODE='1'))
        try:
            process.communicate(timeout=MAX_DOCUMENT_SECONDS)
        except subprocess.TimeoutExpired:
            if os.name=='nt' and process.poll() is None:
                subprocess.run(['taskkill','/PID',str(process.pid),'/T','/F'],capture_output=True,timeout=10)
            else:process.kill()
            process.communicate(timeout=5)
            raise DocumentOCRFailure('DOCUMENT_PARSE_TIMEOUT') from None
        if not result.is_file():raise DocumentOCRFailure('DOCUMENT_PARSE_FAILED')
        payload=json.loads(result.read_text(encoding='utf-8'))
        if process.returncode or 'error_code' in payload:
            raise DocumentOCRFailure(payload.get('error_code','DOCUMENT_PARSE_FAILED'))
        return payload













