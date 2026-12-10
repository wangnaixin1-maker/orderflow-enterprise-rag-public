"""Opt-in, cross-process physical Ollama SDK call accounting for one acceptance run."""
from __future__ import annotations
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import wraps
import json
import os
from pathlib import Path
from queue import Empty, Queue
import sys
import time
import uuid
from threading import Event, Lock, Thread

ROOT = Path(__file__).resolve().parents[1]
_THREAD_LOCK = Lock()


@contextmanager
def _locked(path):
    import msvcrt
    lock_path = path.with_suffix('.lock')
    with _THREAD_LOCK:
        with lock_path.open('a+b') as stream:
            # Windows permits locking a range beyond EOF.  Do not read a byte
            # first: another process may already hold a mandatory byte lock.
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)


def _store(path, data):
    temp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    temp.replace(path)


def validate(report, owner):
    report = Path(report).resolve()
    if report.parent != (ROOT / 'docs' / 'acceptance_files').resolve() or not report.name.startswith('fixed_full_'):
        raise RuntimeError('Invalid acceptance evidence directory')
    manifest = json.loads((report / 'MANIFEST.json').read_text(encoding='utf-8'))
    if manifest.get('owner') != owner or not manifest.get('run_id', '').startswith('QA_'):
        raise RuntimeError('Acceptance owner or namespace mismatch')
    limits = manifest['budget']
    if limits != {'chat': 12, 'embedding': 8, 'single_timeout_seconds': 30, 'total_wait_seconds': 360}:
        raise RuntimeError('Unexpected acceptance budget')
    return manifest


def initialize(report, owner):
    manifest = validate(report, owner)
    path = Path(report).resolve() / 'MODEL_LEDGER.json'
    with _locked(path):
        if path.exists():
            raise RuntimeError('Ledger already exists: never reset the physical-call budget')
        _store(path, {'run_id': manifest['run_id'], 'owner': owner, 'limits': manifest['budget'],
                      'counts': {'chat': 0, 'embedding': 0}, 'total_wait_seconds': 0.0,
                      'active': {}, 'calls': []})
    return path


def _start(path, kind, model, stream):
    with _locked(path):
        data = json.loads(path.read_text(encoding='utf-8'))
        if data['counts'][kind] >= data['limits'][kind]:
            raise RuntimeError('本轮模型调用预算已耗尽')
        reserved = len(data['active']) * data['limits']['single_timeout_seconds']
        if data['total_wait_seconds'] + reserved + data['limits']['single_timeout_seconds'] > data['limits']['total_wait_seconds']:
            raise RuntimeError('本轮模型总等待预算不足')
        call_id = uuid.uuid4().hex
        call = {'id': call_id, 'kind': kind, 'model': str(model or '')[:200], 'stream': bool(stream),
                'started_utc': datetime.now(timezone.utc).isoformat(), 'outcome': 'STARTED'}
        data['counts'][kind] += 1
        data['active'][call_id] = True
        data['calls'].append(call)
        _store(path, data)
    return call_id, time.monotonic()


def _finish(path, ticket, outcome):
    call_id, started = ticket
    duration = round(time.monotonic() - started, 3)
    with _locked(path):
        data = json.loads(path.read_text(encoding='utf-8'))
        if call_id not in data['active']:
            raise RuntimeError('Model call ledger lost its reservation')
        del data['active'][call_id]
        data['total_wait_seconds'] = round(data['total_wait_seconds'] + duration, 3)
        for entry in data['calls']:
            if entry['id'] == call_id:
                entry.update(outcome=outcome, duration_seconds=duration,
                             single_wait_exceeded=duration > data['limits']['single_timeout_seconds'])
                break
        _store(path, data)


def _invoke_with_deadline(func, args, kwargs, path, ticket, timeout=30.0):
    """Bound caller waiting; a timeout does not claim to stop the remote model."""
    events=Queue()
    cancelled=Event()
    deadline=time.monotonic()+timeout
    streaming=bool(kwargs.get('stream'))
    def worker():
        outcome='SUCCESS'
        failure=None
        try:
            result=func(*args,**kwargs)
            if streaming:
                try:
                    for chunk in result:
                        if cancelled.is_set():break
                        events.put(('chunk',chunk))
                finally:
                    close=getattr(result,'close',None)
                    if close:close()
            else:
                events.put(('result',result))
        except BaseException as error:
            outcome='ERROR';failure=error
        try:
            _finish(path,ticket,outcome)
        except BaseException as accounting_error:
            if failure is None:failure=accounting_error
            else:failure.add_note('Physical-call accounting also failed')
        events.put(('error',failure) if failure else ('done',None))
    Thread(target=worker,name='orderflow-acceptance-model-call',daemon=True).start()
    def read_event():
        remaining=deadline-time.monotonic()
        if remaining<=0:
            cancelled.set()
            raise TimeoutError('本次模型等待超过 30 秒；远端请求可能仍在结束')
        try:return events.get(timeout=remaining)
        except Empty:
            cancelled.set()
            raise TimeoutError('本次模型等待超过 30 秒；远端请求可能仍在结束') from None
    if streaming:
        def consume():
            try:
                while True:
                    kind,value=read_event()
                    if kind=='chunk':yield value
                    elif kind=='error':raise value
                    else:return
            finally:cancelled.set()
        return consume()
    result=None
    while True:
        kind,value=read_event()
        if kind=='result':result=value
        elif kind=='error':raise value
        else:return result


def apply_if_configured():
    ledger = os.environ.get('ORDERFLOW_FIXED_ACCEPTANCE_LEDGER')
    if not ledger:
        return
    path = Path(ledger).resolve()
    manifest = validate(path.parent, os.environ.get('ORDERFLOW_DAILY_WORKSPACE_OWNER'))
    if path.name != 'MODEL_LEDGER.json' or not path.exists():
        raise RuntimeError('Required physical-call ledger is unavailable')
    data = json.loads(path.read_text(encoding='utf-8'))
    if data.get('run_id') != manifest['run_id'] or data.get('owner') != manifest['owner']:
        raise RuntimeError('Physical-call ledger identity mismatch')
    import ollama
    import httpx
    if getattr(ollama.Client, '_orderflow_acceptance_budget', False):
        return
    original_init = ollama.Client.__init__
    @wraps(original_init)
    def bounded_init(self, *args, **kwargs):
        timeout = kwargs.get('timeout')
        if isinstance(timeout, (int, float)):
            kwargs['timeout'] = min(timeout, 30.0)
        elif isinstance(timeout, httpx.Timeout):
            kwargs['timeout'] = httpx.Timeout(**{k: min(getattr(timeout, k) or 30.0, 30.0)
                                               for k in ('connect', 'read', 'write', 'pool')})
        else:
            kwargs['timeout'] = 30.0
        return original_init(self, *args, **kwargs)
    ollama.Client.__init__ = bounded_init
    for method, kind in (('chat', 'chat'), ('embed', 'embedding')):
        original = getattr(ollama.Client, method)
        def make_wrapper(func, call_kind):
            @wraps(func)
            def wrapped(self, *args, **kwargs):
                ticket = _start(path, call_kind, kwargs.get('model'), kwargs.get('stream'))
                return _invoke_with_deadline(func,(self,*args),kwargs,path,ticket)
            return wrapped
        setattr(ollama.Client, method, make_wrapper(original, kind))
    ollama.Client._orderflow_acceptance_budget = True


if __name__ == '__main__':
    if len(sys.argv) != 3 or sys.argv[1] != 'init':
        raise SystemExit('usage: fixed_demo_model_budget.py init <report>')
    sys.path.insert(0, str(ROOT))
    from scripts.run_orderflow_workspace import owned_config
    print(initialize(sys.argv[2], owned_config()['owner']))
