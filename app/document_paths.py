"""Server-owned document roots; callers authorize IDs before resolving stored names."""
import os
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
DOCUMENT_STORAGE_ROOT=Path(os.getenv('ORDERFLOW_DOCUMENT_ROOT',str(ROOT/'storage/documents'))).resolve()
DOCUMENT_RESULT_ROOT=Path(os.getenv('ORDERFLOW_DOCUMENT_RESULT_ROOT',str(ROOT/'storage/document_results'))).resolve()


def stored_path(root:Path,relative:str) -> Path:
    if type(relative) is not str or not relative.strip() or Path(relative).anchor:
        raise ValueError('文件路径不合法')
    path=(root/relative).resolve()
    if not path.is_relative_to(root.resolve()) or path==root.resolve():
        raise ValueError('文件路径越界')
    return path
