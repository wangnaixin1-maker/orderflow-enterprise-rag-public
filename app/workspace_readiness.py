"""Bounded, non-secret capability checks for the owned local demo workspace."""
import ctypes
import json
import os
from pathlib import Path
import socket
from urllib.parse import urlsplit


def _process_alive(pid):
    if os.name != 'nt' or type(pid) is not int or pid < 1:
        return False
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    kernel.OpenProcess.restype = ctypes.c_void_p
    kernel.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
    finally:
        kernel.CloseHandle(handle)


def inspect_workspace_readiness(engine):
    """Return only capability summaries; this is not a worker or semantic test."""
    import httpx
    import psycopg
    import redis
    from sqlalchemy import text
    from scripts.checkpoint_config import checkpoint_config
    from scripts.run_orderflow_workspace import WORKSPACE

    status = {}
    try:
        with engine.connect() as connection:
            row = connection.execute(text('SELECT DATABASE(), CURRENT_USER()')).one()
            status['mysql'] = row[0] == os.environ['ORDERFLOW_DB_NAME'] and row[1].startswith('orderflow_demo@')
    except Exception:
        status['mysql'] = False
    try:
        config = checkpoint_config()
        if config['host'] not in ('127.0.0.1', 'localhost', '::1'):
            raise ValueError('checkpoint not on loopback')
        config['connect_timeout'] = 2
        with psycopg.connect(**config) as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT current_database(), current_user, to_regclass('public.checkpoints') IS NOT NULL")
                row = cursor.fetchone()
                status['order_approval_checkpoint'] = row == (config['dbname'], config['user'], True)
    except Exception:
        status['order_approval_checkpoint'] = False
    try:
        broker = redis.Redis.from_url(os.environ['ORDERFLOW_CELERY_BROKER_URL'], socket_connect_timeout=2, socket_timeout=2)
        try:
            status['redis'] = bool(broker.ping())
        finally:
            broker.close()
    except Exception:
        status['redis'] = False
    try:
        url = os.environ['ORDERFLOW_QDRANT_URL'].rstrip('/')
        if urlsplit(url).hostname not in ('127.0.0.1', 'localhost', '::1'):
            raise ValueError('vector service not on loopback')
        response = httpx.get(url + '/collections/' + os.environ['ORDERFLOW_RAG_COLLECTION'], timeout=2, trust_env=False)
        status['qdrant_collection'] = response.status_code == 200
    except Exception:
        status['qdrant_collection'] = False
    try:
        parts = urlsplit(os.environ['ORDERFLOW_MCP_RESOURCE_URL'])
        if parts.hostname not in ('127.0.0.1', 'localhost', '::1'):
            raise ValueError('MCP not on loopback')
        with socket.create_connection((parts.hostname, parts.port), timeout=2):
            status['mcp_listener'] = True
    except Exception:
        status['mcp_listener'] = False
    try:
        record = json.loads((WORKSPACE / 'logs' / 'running.json').read_text(encoding='utf-8'))
        if record['owner'] != os.environ['ORDERFLOW_DAILY_WORKSPACE_OWNER']:
            raise ValueError('workspace owner mismatch')
        processes = {item['name']: item['pid'] for item in record['processes']}
        for name in ('worker', 'publisher'):
            status[name + '_process'] = _process_alive(processes.get(name))
    except (OSError, ValueError, KeyError, TypeError):
        status['worker_process'] = status['publisher_process'] = False
    try:
        root = WORKSPACE.resolve()
        names = ('ORDERFLOW_REPORT_ROOT', 'ORDERFLOW_DOCUMENT_ROOT', 'ORDERFLOW_DOCUMENT_RESULT_ROOT')
        paths = [Path(os.environ[name]).resolve() for name in names]
        status['owned_file_directories'] = all(root in path.parents and path.is_dir() for path in paths)
    except (OSError, KeyError):
        status['owned_file_directories'] = False
    try:
        from app.model_config import model_settings
        settings = model_settings()
        if urlsplit(settings.host).hostname not in ('127.0.0.1', 'localhost', '::1'):
            raise ValueError('model host not on loopback')
        response = httpx.get(settings.host + '/api/tags', timeout=2, trust_env=False)
        models = response.json().get('models', []) if response.status_code == 200 else []
        status['local_chat_model_visible'] = any(m.get('name') == settings.name or m.get('model') == settings.name for m in models)
    except Exception:
        status['local_chat_model_visible'] = False
    return {'ready': all(status.values()), 'capabilities': status,
            'scope': 'bounded dependency checks; process and listener checks do not prove task execution'}
