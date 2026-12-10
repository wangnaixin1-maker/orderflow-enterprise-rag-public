"""Run an isolated local demo without the production upload or index services."""

import argparse
import base64
import binascii
import json
from hashlib import sha256
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
import subprocess
from threading import Lock
from tempfile import TemporaryDirectory
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.chunking import ChunkBudgetError, chunk_document
from app.parent_child import build_parent_child
from app.parser_adapter import ExistingParserAdapter, MAX_SOURCE_BYTES, ParserAdapterError

FORMATS = {".pdf", ".docx", ".xlsx"}
STRATEGIES = ("recursive", "heading-aware", "table-aware")
DIST = ROOT / "frontend/m2-live/dist"
UPLOAD_TYPE = "application/vnd.orderflow.m2-source"
ANALYSIS_LIMIT = Lock()


def _pdf_images(source):
    import pypdfium2

    images = []
    total = 0
    with pypdfium2.PdfDocument(source) as pdf:
        for page in pdf:
            try:
                bitmap = page.render(scale=min(1.5, 1000 / max(page.get_size())))
                try:
                    with BytesIO() as output:
                        bitmap.to_pil().save(output, format="PNG")
                        total += output.tell()
                        if total > 8 * 1024 * 1024:
                            return []
                        images.append(base64.b64encode(output.getbuffer()).decode("ascii"))
                finally:
                    bitmap.close()
            finally:
                page.close()
    return images


def _render_pdf_preview(source):
    try:
        process = subprocess.run(
            [sys.executable, "-B", str(Path(__file__).resolve()), "--render-pdf", str(source)],
            capture_output=True, timeout=12, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        return []
    return json.loads(process.stdout) if process.returncode == 0 else []


def analyze(filename, raw):
    suffix = Path(filename).suffix.lower()
    if suffix not in FORMATS or len(filename) > 200 or any(char in filename for char in "/\\:\0"):
        raise ValueError("仅接受 PDF、DOCX 或 XLSX 文件名。")
    if not 0 < len(raw) <= MAX_SOURCE_BYTES:
        raise ValueError("文件必须非空且不超过 10 MiB。")
    digest = sha256(raw).hexdigest()
    with TemporaryDirectory(prefix="orderflow-m2-demo-") as directory:
        source = Path(directory) / ("input" + suffix)
        source.write_bytes(raw)
        document = ExistingParserAdapter().parse(source, document_id=f"demo:{digest}", document_version_id="1")
        pdf_images = _render_pdf_preview(source) if suffix == ".pdf" else []
    document.document_ref.filename = filename
    chunks = {}
    report = {}
    relations = None
    for strategy in STRATEGIES:
        try:
            children = chunk_document(document, strategy)
        except ChunkBudgetError as error:
            chunks[strategy] = []
            report[strategy] = {"status": "超出切块预算", "detail": str(error)}
            continue
        chunks[strategy] = [child.model_dump(mode="json") for child in children]
        report[strategy] = {"status": "完成" if children else "未产生切块"}
        if strategy == "heading-aware" and children:
            try:
                relations = build_parent_child(document, children, section_level=2).model_dump(mode="json")
            except ValueError as error:
                report[strategy]["detail"] = f"父子关系未生成：{error}"
    return {
        "document": document.model_dump(mode="json"), "chunks": chunks, "strategies": report, "pdf_images": pdf_images,
        "parents": relations["parents"] if relations else [], "links": relations["links"] if relations else [],
    }


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(DIST), **kwargs)

    def list_directory(self, path):
        self.send_error(HTTPStatus.NOT_FOUND)
        return None

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        super().end_headers()

    def _json(self, status, payload):
        content = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def do_POST(self):
        origin = f"http://127.0.0.1:{self.server.server_port}"
        if (self.path != "/analyze" or self.headers.get("Host") != origin.removeprefix("http://")
                or self.headers.get("Origin") != origin):
            self._json(403, {"error": "仅接受该本地调试页的处理请求。"})
            return
        if self.headers.get("Content-Type") != UPLOAD_TYPE or self.headers.get("Transfer-Encoding"):
            self._json(415, {"error": "不支持的请求格式。"})
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            filename = base64.b64decode(self.headers.get("X-File-Name", ""), validate=True).decode("utf-8")
        except (ValueError, UnicodeError, binascii.Error):
            self._json(400, {"error": "无法读取文件名或长度。"})
            return
        if not 0 < size <= MAX_SOURCE_BYTES:
            self._json(413, {"error": "文件必须非空且不超过 10 MiB。"})
            return
        if not ANALYSIS_LIMIT.acquire(blocking=False):
            self._json(429, {"error": "正在处理另一份文件，请稍后再试。"})
            return
        self.connection.settimeout(10)
        try:
            raw = self.rfile.read(size)
            if len(raw) != size:
                raise ValueError("文件内容不完整。")
            result = analyze(filename, raw)
        except TimeoutError:
            self._json(408, {"error": "读取本地文件超时。"})
        except ParserAdapterError as error:
            self._json(422, {"error": str(error), "code": error.code})
        except ValueError as error:
            self._json(422, {"error": str(error)})
        else:
            self._json(200, result)
        finally:
            ANALYSIS_LIMIT.release()


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--port", type=int, default=4177)
    cli.add_argument("--render-pdf", type=Path, help=argparse.SUPPRESS)
    args = cli.parse_args()
    if args.render_pdf is not None:
        print(json.dumps(_pdf_images(args.render_pdf)))
        return
    if not (DIST / "index.html").is_file():
        cli.error("build frontend/m2-live first")
    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
        print(f"Local M2 demo: http://127.0.0.1:{server.server_port}/", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
