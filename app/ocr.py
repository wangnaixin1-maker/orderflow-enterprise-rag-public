"""Bounded CPU OCR subprocess. No inference downloads or business capabilities."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import warnings

MAX_PIXELS=20_000_000
MAX_SIDE=10000
MAX_PAGES=10
MAX_DOCUMENT_SECONDS=60.0
MAX_ASSET_BYTES=150*1024*1024


class DocumentOCRFailure(ValueError):
    def __init__(self,code):
        self.code=code
        super().__init__(code)


def model_root():
    return Path(os.getenv('ORDERFLOW_OCR_MODEL_ROOT',str(Path(__file__).resolve().parents[1]/'.local/ocr_models/v6'))).resolve()


def model_paths():
    root=model_root()
    paths={kind:root/(kind+'.onnx') for kind in ('det','cls','rec')}
    if any(not p.is_file() for p in paths.values()):raise DocumentOCRFailure('OCR_ASSETS_UNAVAILABLE')
    if sum(p.stat().st_size for p in root.rglob('*') if p.is_file())>MAX_ASSET_BYTES:
        raise DocumentOCRFailure('OCR_ASSET_LIMIT')
    return paths


def check_image(path, *, expected=None):
    try:
        from PIL import Image
        with warnings.catch_warnings():
            warnings.simplefilter('error',Image.DecompressionBombWarning)
            with Image.open(path) as image:
                if expected and image.format!=expected:raise DocumentOCRFailure('IMAGE_TYPE_MISMATCH')
                width,height=image.size
                if width<=0 or height<=0 or width*height>MAX_PIXELS or max(width,height)>MAX_SIDE:
                    raise DocumentOCRFailure('IMAGE_PIXEL_LIMIT')
                if getattr(image,'n_frames',1)!=1:raise DocumentOCRFailure('ANIMATED_IMAGE_UNSUPPORTED')
                image.verify()
    except DocumentOCRFailure:raise
    except ImportError:raise DocumentOCRFailure('OCR_DEPENDENCY_UNAVAILABLE') from None
    except Exception:raise DocumentOCRFailure('INVALID_IMAGE') from None


def recognize_image(path:Path, *, page_number=1, timeout_seconds=30.0) -> list[dict]:
    check_image(path)
    model_paths()  # fail before spawning; never auto-download from a request
    if timeout_seconds<=0:raise DocumentOCRFailure('OCR_TIMEOUT')
    if os.getenv('ORDERFLOW_PARSE_CHILD')=='1':
        from app.ocr_worker import recognize
        payload=recognize(path)
    else:
        with tempfile.TemporaryDirectory(prefix='orderflow-ocr-') as directory:
            result=Path(directory)/'result.json'
            try:
                process=subprocess.run([sys.executable,'-B','-m','app.ocr_worker',str(path.resolve()),str(result)],
                    cwd=Path(__file__).resolve().parents[1],capture_output=True,timeout=min(30.0,timeout_seconds),
                    env=dict(os.environ,PYTHONDONTWRITEBYTECODE='1'))
            except subprocess.TimeoutExpired:raise DocumentOCRFailure('OCR_TIMEOUT') from None
            if process.returncode or not result.is_file():raise DocumentOCRFailure('OCR_FAILED')
            payload=json.loads(result.read_text(encoding='utf-8'))
    if not payload.get('lines'):raise DocumentOCRFailure('OCR_EMPTY_TEXT')
    return [dict(page_number=page_number,paragraph_number=index,text=row['text'],source_type='OCR',
                 ocr_engine='RapidOCR/ONNX-CPU/PP-OCRv6',ocr_confidence=row['confidence'],
                 bbox=row['bbox'],layout_warning=True)
            for index,row in enumerate(payload['lines'],1)]
