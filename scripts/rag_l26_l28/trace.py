"""Passive observers: delegate to the real repository and Ollama SDK unchanged.

No tokens, headers, login bodies, or other users' documents are captured.
Only the dedicated acceptance process installs these observers.
"""
from contextvars import ContextVar
from contextlib import contextmanager
from pathlib import Path
import json
import os
import re
import time

ROOT = Path(__file__).resolve().parents[2]
OUT = Path(os.getenv('ORDERFLOW_RAG_ACCEPTANCE_DIR', str(ROOT / 'docs/acceptance_files/rag_l26_l28'))) / 'traces'
CURRENT = ContextVar('rag_acceptance_trace', default=None)
_installed = False


def write(record):
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / (record['case'] + '.json')
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(record, ensure_ascii=False, indent=2, default=str), encoding='utf-8')
    temporary.replace(path)


@contextmanager
def capture(case):
    case = re.sub('[^A-Za-z0-9_-]', '_', case)[:100]
    record = {'case': case, 'layer': 'REAL_MODEL_REAL_IO', 'started': time.time(), 'calls': []}
    token = CURRENT.set(record)
    try:
        yield record
    finally:
        record['finished'] = time.time()
        write(record)
        CURRENT.reset(token)


def install():
    global _installed
    if _installed:
        return
    _installed = True
    import app.rag_service as service
    import app.ai_client as client_module
    import ollama

    original_client = ollama.Client

    class ObservedClient(original_client):
        def chat(self, *args, **kwargs):
            record = CURRENT.get()
            started = time.perf_counter()
            try:
                response = super().chat(*args, **kwargs)
            except Exception as exc:
                if record is not None:
                    record['calls'].append({'kind': 'model', 'error_type': type(exc).__name__,
                                            'seconds': time.perf_counter() - started})
                    write(record)
                raise
            if record is not None:
                # These processes receive only our frozen synthetic QA questions.
                record['calls'].append({'kind': 'model', 'model': kwargs.get('model'),
                    'messages': kwargs.get('messages'), 'format': kwargs.get('format'),
                    'raw_content': response.message.content,
                    'seconds': time.perf_counter() - started,
                    'runtime': {k: getattr(response, k, None) for k in
                        ['total_duration', 'load_duration', 'prompt_eval_count', 'eval_count']}})
                write(record)
            return response

    service.Client = ObservedClient
    client_module.Client = ObservedClient

    def observe(name, original):
        def call(*args, **kwargs):
            started = time.perf_counter()
            result = original(*args, **kwargs)
            record = CURRENT.get()
            if record is not None:
                record['calls'].append({'kind': name, 'seconds': time.perf_counter() - started,
                                        'hits': result})
                write(record)
            return result
        return call

    for name in ['search_chunk_vectors', 'search_keyword_chunks', 'fuse_retrieval_hits', 'rerank_document_hits']:
        setattr(service, name, observe(name, getattr(service, name)))
