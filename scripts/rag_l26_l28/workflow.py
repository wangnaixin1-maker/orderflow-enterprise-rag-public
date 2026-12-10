"""Real IO acceptance operations, driven by bridge.py after normal login.

Uses the project's ingestion/repository/search/answer functions, not a second
RAG implementation. No publication model, migration or automatic indexing.
"""
from pathlib import Path
from contextlib import contextmanager, closing
from copy import deepcopy
from uuid import NAMESPACE_URL, uuid5
import hashlib
import json
import os
import subprocess
import time
import importlib.metadata

ROOT = Path(__file__).resolve().parents[2]
OUT = Path(os.getenv('ORDERFLOW_RAG_ACCEPTANCE_DIR', str(ROOT / 'docs/acceptance_files/rag_l26_l28'))).resolve()
STATE = OUT / 'workflow_state.json'


def dump(name, value):
    path = OUT / name
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str), encoding='utf-8')
    temporary.replace(path)


@contextmanager
def public_environment(values):
    previous={key:os.getenv(key) for key in values}
    try:
        for key,value in values.items():os.environ[key]=value
        yield
    finally:
        for key,value in previous.items():
            if value is None:os.environ.pop(key,None)
            else:os.environ[key]=value


def container_fields(name):
    # Select public identity/mount fields at the Docker daemon. Never request Env.
    template='{"Id":{{json .Id}},"Image":{{json .Image}},"Name":{{json .Name}},"Status":{{json .State.Status}},"Cmd":{{json .Config.Cmd}},"NetworkMode":{{json .HostConfig.NetworkMode}},"Mounts":{{json .Mounts}},"ConfigHash":{{json (index .Config.Labels "com.docker.compose.config-hash")}},"Acceptance":{{json (index .Config.Labels "orderflow.acceptance")}}}'
    return json.loads(subprocess.check_output(['docker','inspect','--format',template,name],text=True,encoding='utf-8'))


def load_state():
    return json.loads(STATE.read_text(encoding='utf-8')) if STATE.exists() else {'documents': {}, 'completed': []}


def save_state(state):
    dump('workflow_state.json', state)


def frozen():
    path = OUT / 'frozen_protocol.json'
    assert hashlib.sha256(path.read_bytes()).hexdigest() == (OUT / 'frozen_protocol.sha256').read_text()
    protocol = json.loads(path.read_text(encoding='utf-8'))
    for item in protocol['corpus']:
        assert hashlib.sha256((OUT / 'corpus' / item['file']).read_bytes()).hexdigest() == item['sha256']
    return protocol


def request(client, accounts, account, method, path, *, expected=200, case=None, **kwargs):
    headers = dict(accounts[account]['headers']) if account else {}
    if case:
        headers['X-Acceptance-Case'] = case
    started = time.perf_counter()
    response = client.request(method, path, headers=headers, **kwargs)
    if case:
        dump('http/' + case + '.json', {'path': path, 'method': method, 'status': response.status_code,
            'seconds': time.perf_counter() - started, 'body': response.json() if response.headers.get('content-type', '').startswith('application/json') else None})
    if expected is not None and response.status_code != expected:
        raise RuntimeError(f'{case or path}: HTTP {response.status_code}, expected {expected}')
    return response


def database_snapshot(accounts, prefix):
    from sqlalchemy import select, func, text, inspect
    from sqlalchemy.orm import Session
    from app.database import engine
    from app.document_models import Document, DocumentVersion, DocumentProcessingRun
    with Session(engine) as db:
        assert db.scalar(text('SELECT DATABASE()')) == 'orderflow_learning'
        docs = db.scalars(select(Document).where(Document.title.startswith(prefix))).all()
        doc_ids = [d.id for d in docs]
        versions = db.scalars(select(DocumentVersion).where(DocumentVersion.document_id.in_(doc_ids))).all() if doc_ids else []
        version_ids = [v.id for v in versions]
        runs = db.scalars(select(DocumentProcessingRun).where(DocumentProcessingRun.document_version_id.in_(version_ids))).all() if version_ids else []
        return {'database': 'orderflow_learning', 'documents': [{'id': d.id, 'user_id': d.user_id, 'title': d.title, 'purpose': d.purpose} for d in docs],
                'versions': [{k: getattr(v, k) for k in ['id','document_id','version_number','original_filename','file_size','sha256','parse_status','storage_path']} for v in versions],
                'runs': [{k: getattr(r, k) for k in ['id','document_version_id','status','result_path','error_message','started_at','finished_at']} for r in runs]}


def upload(client, accounts, session, label, filename, account='A', document_id=None):
    state = load_state()
    if label in state['documents']:
        return state['documents'][label]
    file = OUT / 'corpus' / filename
    with file.open('rb') as source:
        kwargs = {'files': {'upload': (filename, source, 'text/plain')}}
        if document_id is None:
            kwargs['data'] = {'title': session['prefix'] + ' ' + label, 'purpose': 'KNOWLEDGE'}
            path = '/documents'
        else:
            path = f'/documents/{document_id}/versions'
        result = request(client, accounts, account, 'POST', path, expected=201, case='UPLOAD_' + label, **kwargs).json()
    result.update(owner=account, source_file=filename)
    state['documents'][label] = result
    save_state(state)
    return result


def process(client, accounts, label, case=None, wait=True):
    state = load_state()
    document = state['documents'][label]
    if 'processing_run_id' not in document:
        result = request(client, accounts, document['owner'], 'POST',
            f"/document-versions/{document['version_id']}/process", expected=202, case=case or 'PROCESS_' + label).json()
        document.update(result)
        save_state(state)
    if not wait:
        return document
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        status = request(client, accounts, document['owner'], 'GET',
            f"/document-processing-runs/{document['processing_run_id']}").json()
        if status['status'] in {'SUCCESS', 'FAILED'}:
            dump('processing/' + label + '.json', {'submission': document, 'status': status})
            return status
        time.sleep(.25)
    raise RuntimeError('Worker timeout; retain run for inspection: ' + str(document['processing_run_id']))


def manual_index(client, accounts, session, label):
    from sqlalchemy.orm import Session
    from app.database import engine
    from app.document_models import DocumentVersion, Document, DocumentProcessingRun
    from app.rag_ingest import build_document_chunks
    from app.embedding_client import embed_texts
    from app.retrieval_repository import save_chunk_vectors
    from app.rag_service import list_searchable_version_ids
    from app.rag_config import EMBEDDING_MODEL, EMBEDDING_DIGEST, EMBEDDING_DIMENSION
    from qdrant_client import QdrantClient
    state = load_state()
    document = state['documents'][label]
    uid = accounts[document['owner']]['user']['id']
    with Session(engine) as db:
        assert db.connection().exec_driver_sql('SELECT DATABASE()').scalar() == 'orderflow_learning'
        version = db.get(DocumentVersion, document['version_id'])
        parent = db.get(Document, version.document_id)
        run = db.get(DocumentProcessingRun, document['processing_run_id'])
        assert parent.user_id == uid and parent.purpose == 'KNOWLEDGE'
        assert version.parse_status == run.status == 'SUCCESS'
        assert run.document_version_id == version.id and run.result_path
        assert version.sha256 == hashlib.sha256((OUT/'corpus'/document['source_file']).read_bytes()).hexdigest()
        assert version.id in list_searchable_version_ids(db, uid)
        metadata = {'document_id': parent.id, 'document_title': parent.title,
                    'version_number': version.version_number, 'original_filename': version.original_filename,
                    'processing_run_id': run.id}
    parsed = request(client, accounts, document['owner'], 'GET',
        f"/document-processing-runs/{document['processing_run_id']}/result", case='PARSED_' + label).json()
    assert parsed['document_version_id'] == document['version_id']
    chunks = build_document_chunks(parsed)
    for chunk in chunks:
        chunk.update(metadata)
        assert session['prefix'] in chunk['text']
    started = time.perf_counter()
    vectors = embed_texts([c['text'] for c in chunks], EMBEDDING_MODEL, EMBEDDING_DIGEST, EMBEDDING_DIMENSION)
    with Session(engine) as db:
        assert document['version_id'] in list_searchable_version_ids(db, uid)
    with closing(QdrantClient(url='http://127.0.0.1:6333', timeout=30)) as qdrant:
        save_chunk_vectors(qdrant, session['collection'], uid, chunks, vectors,
                           EMBEDDING_MODEL, EMBEDDING_DIGEST, EMBEDDING_DIMENSION)
    result = {'layer': 'REAL_IO', 'manual': True, 'version_id': document['version_id'], 'user_id': uid,
              'model': EMBEDDING_MODEL, 'digest': EMBEDDING_DIGEST, 'dimension': EMBEDDING_DIMENSION,
              'seconds': time.perf_counter() - started,
              'chunks': [dict(c, point_id=str(uuid5(NAMESPACE_URL, c['chunk_id']))) for c in chunks]}
    dump('indexed/' + label + '.json', result)
    return result


def preflight(client, accounts, session):
    from sqlalchemy import select, text, inspect
    from sqlalchemy.orm import Session
    from app.database import engine
    from app.document_models import Document, DocumentVersion
    from app.retrieval_repository import ensure_document_collection
    from app.rag_config import EMBEDDING_MODEL, EMBEDDING_DIGEST, EMBEDDING_DIMENSION, COLLECTION_NAME
    from qdrant_client import QdrantClient, models
    import httpx
    frozen()
    assert os.getenv('ORDERFLOW_RERANK_BASE_URL','http://127.0.0.1:11434') == 'http://127.0.0.1:11434'
    assert COLLECTION_NAME == session['collection']
    checks = []
    for account in ['A','B']:
        api_docs = request(client, accounts, account, 'GET', '/documents?limit=100').json()['items']
        with Session(engine) as db:
            assert db.scalar(text('SELECT DATABASE()')) == session['database']
            if api_docs:
                item = api_docs[0]
                document = db.get(Document, item['id'])
                assert document.user_id == accounts[account]['user']['id']
                assert document.title == item['title'] and document.purpose == item['purpose']
                latest = item['latest_version']
                if latest:
                    version = db.get(DocumentVersion, latest['version_id'])
                    assert version.document_id == document.id and version.version_number == latest['version_number']
                checks.append({'account':account,'document_id':document.id,'user_id':document.user_id,
                               'version_id':latest['version_id'] if latest else None, 'match':True})
            else:
                checks.append({'account':account,'match':None,'reason':'No existing document to cross-check'})
    with httpx.Client(trust_env=False, timeout=20) as http:
        tags = http.get('http://127.0.0.1:11434/api/tags').json()
        selected = next(m for m in tags['models'] if m['name'] == EMBEDDING_MODEL)
        assert selected['digest'] == EMBEDDING_DIGEST
        assert any(m['name']=='qwen3:1.7b' for m in tags['models'])
        runtime = {'ollama': http.get('http://127.0.0.1:11434/api/version').json(),
                   'qdrant': http.get('http://127.0.0.1:6333').json(),
                   'loaded_models_before': http.get('http://127.0.0.1:11434/api/ps').json()}
    with closing(QdrantClient(url='http://127.0.0.1:6333')) as qdrant:
        old = {c.name:qdrant.get_collection(c.name).points_count for c in qdrant.get_collections().collections
               if c.name != session['collection']}
        existed = qdrant.collection_exists(session['collection'])
        if existed and qdrant.get_collection(session['collection']).points_count:
            raise RuntimeError('Dedicated collection is not empty; refusing to mix a repeated baseline')
        ensure_document_collection(qdrant, session['collection'], EMBEDDING_MODEL, EMBEDDING_DIGEST, EMBEDDING_DIMENSION)
        qdrant.create_payload_index(session['collection'], field_name='text',
            field_schema=models.TextIndexParams(type=models.TextIndexType.TEXT, tokenizer=models.TokenizerType.MULTILINGUAL,
                lowercase=True, scoring=models.TextScoringParams(type=models.TextScoringType.BM25)), wait=True)
        config = qdrant.get_collection(session['collection']).model_dump(mode='json')
    def docker(*args):
        return subprocess.check_output(['docker', *args], text=True, encoding='utf-8').strip()
    container = container_fields('orderflow-worker-1')
    sanitized = {'id':container['Id'],'image':container['Image'],'name':container['Name'],
                 'command':container['Cmd'], 'network':container['NetworkMode'],
                 'mounts':[{k:m[k] for k in ['Type','Source','Destination','RW']} for m in container['Mounts']],
                 'config_hash':container['ConfigHash']}
    imports = docker('exec','orderflow-worker-1','python','-c',
        "import app.tasks,app.document_models; from app.database import engine; from sqlalchemy import text; c=engine.connect(); print(c.scalar(text('SELECT DATABASE()'))); print(app.tasks.process_document_version.name); c.close()")
    assert 'orderflow_learning' in imports and 'app.tasks.process_document_version' in imports
    result = {'database_correlations':checks,'collection':session['collection'],'old_collection_counts':old,
              'new_collection':config,'runtime':runtime,'worker':sanitized,'worker_actual_imports':imports,
              'versions':{p:importlib.metadata.version(p) for p in ['ollama','qdrant-client','fastapi','SQLAlchemy']}}
    dump('preflight.json', result)
    dump('db_before.json', database_snapshot(accounts, session['prefix']))
    return result


def v1(client, accounts, session):
    for label, filename in [('base','base_v1.md'),('decoy','decoy.md')]:
        upload(client, accounts, session, label, filename)
        status = process(client, accounts, label)
        assert status['status'] == 'SUCCESS'
        manual_index(client, accounts, session, label)
    dump('db_v1.json', database_snapshot(accounts, session['prefix']))
    return load_state()['documents']


def expected_chunks(case):
    base = json.loads((OUT / 'indexed/base.json').read_text(encoding='utf-8'))['chunks']
    return {c['chunk_id'] for c in base if c['paragraph_number'] in case['expected_base_paragraphs']}


def compare(client, accounts, session):
    from app.rag_service import search_knowledge_documents
    from app.ai_client import rerank_document_hits
    from scripts.rag_l26_l28.trace import capture, install
    install()
    assert 'v1' in load_state()['completed']
    protocol = frozen()
    rows = []
    for case in protocol['questions'][:10]:
        with capture('L26_' + case['id']) as trace:
            started = time.perf_counter()
            off = search_knowledge_documents(accounts['A']['user']['id'], case['question'], limit=20, use_rerank=False)
            retrieval_seconds = time.perf_counter() - started
            original = deepcopy(off['items'])
            assert len(original) > 5, 'Need real candidates beyond rerank prefix'
            status = 'SUCCESS'
            started = time.perf_counter()
            try:
                on = rerank_document_hits(case['question'], deepcopy(original[:5])) + deepcopy(original[5:])
            except Exception as exc:
                status = type(exc).__name__
                on = deepcopy(original)
            rerank_seconds = time.perf_counter() - started
            assert original == off['items']
            assert on[5:] == original[5:]
            assert {h['chunk_id'] for h in on[:5]} == {h['chunk_id'] for h in original[:5]}
            required = expected_chunks(case)
            def metrics(hits):
                ids = {h['chunk_id'] for h in hits[:2]}
                return {'complete_top2_coverage': required.issubset(ids) if required else None,
                        'irrelevant_top2': len(ids-required), 'top2_chunk_ids':[h['chunk_id'] for h in hits[:2]]}
            row = {'id':case['id'],'question':case['question'],'required_chunk_ids':sorted(required),
                   'snapshot_sha256':hashlib.sha256(json.dumps(original,sort_keys=True,ensure_ascii=False).encode()).hexdigest(),
                   'fused':original,'reranked':on,'rerank_status':status,'retrieval_seconds':retrieval_seconds,
                   'rerank_seconds':rerank_seconds,'off_total_seconds':retrieval_seconds,
                   'on_total_seconds_same_snapshot':retrieval_seconds+rerank_seconds,
                   'off':metrics(original),'on':metrics(on)}
            for kind,key in [('search_chunk_vectors','dense'),('search_keyword_chunks','bm25')]:
                raw = next(c['hits'] for c in trace['calls'] if c['kind']==kind)
                row[key] = {'hits':raw, **metrics(raw)}
            rows.append(row)
            dump('comparison_progress.json',rows)
    with capture('L26_SERVICE_TRUE'):
        actual = search_knowledge_documents(accounts['A']['user']['id'],protocol['questions'][0]['question'],limit=20,use_rerank=True)
    assert [h['chunk_id'] for h in actual['items'][5:]] == [h['chunk_id'] for h in rows[0]['fused'][5:]]
    dump('service_true.json',actual)
    valid=[r for r in rows if r['off']['complete_top2_coverage'] is not None]
    result={'layer':'REAL_MODEL_REAL_IO','same_snapshot':True,'rows':rows,
            'off_complete_coverage':sum(r['off']['complete_top2_coverage'] for r in valid),
            'on_complete_coverage':sum(r['on']['complete_top2_coverage'] for r in valid),'coverage_denominator':len(valid),
            'off_irrelevant_top2':sum(r['off']['irrelevant_top2'] for r in rows),
            'on_irrelevant_top2':sum(r['on']['irrelevant_top2'] for r in rows),
            'service_true_status':actual['rerank_status'],'default_use_rerank':False,
            'interpretation':'One frozen synthetic corpus, one pass; no P95 or general speedup claim.'}
    dump('comparison.json',result)
    result['fault'] = fault_probe(accounts,session)
    dump('comparison.json',result)
    return {'off':result['off_complete_coverage'],'on':result['on_complete_coverage'],'denominator':len(valid),'fault':result['fault']}


def fault_probe(accounts,session):
    from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
    from threading import Thread
    import sys
    requests=[]
    class FailureHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            body=json.loads(self.rfile.read(int(self.headers.get('Content-Length','0'))))
            requests.append({'path':self.path,'model':body.get('model')})
            data=b'{"error":"controlled rerank unavailability"}'
            self.send_response(503);self.send_header('Content-Type','application/json')
            self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
        def log_message(self,*args):pass
    server=ThreadingHTTPServer(('127.0.0.1',0),FailureHandler)
    thread=Thread(target=server.serve_forever,daemon=True);thread.start()
    try:
        with public_environment({'ORDERFLOW_RERANK_BASE_URL':f'http://127.0.0.1:{server.server_port}'}):
            child=subprocess.run([sys.executable,'-X','utf8','scripts/rag_l26_l28/fault_probe.py',str(accounts['A']['user']['id'])],
                                 cwd=ROOT,capture_output=True,text=True,encoding='utf-8',timeout=240)
    finally:
        server.shutdown();server.server_close()
    result={'layer':'CONTROLLED_FAULT_REAL_IO','exit_code':child.returncode,'rerank_only_http_requests':requests,
            'stdout':child.stdout,'stderr':child.stderr}
    dump('rerank_fault.json',result)
    assert child.returncode==0 and requests
    return {'status':'PASS','http_fault_requests':len(requests)}


def evaluate_answer(case,response):
    if response.status_code!=200:
        return {'http_status':response.status_code,'status':'FAIL','reason':'HTTP failure; raw evidence retained'}
    data=response.json()
    expected_status=case['expected_status']
    checks={'status_matches':data.get('answer_status')==expected_status,
            'citations_match_status':bool(data.get('sources'))==(expected_status!='INSUFFICIENT'),
            'semantic_terms_present':all(t in data.get('answer','') for t in case['semantic_terms'])}
    # Semantic terms are preliminary; final report additionally compares the answer with the actual quotes.
    if case['expected_base_paragraphs']:
        cited={s.get('paragraph_number') for s in data.get('sources',[]) if s.get('document_id')==load_state()['documents']['base']['document_id']}
        checks['all_required_paragraphs_cited']=set(case['expected_base_paragraphs']).issubset(cited)
    return {'status':'PASS' if all(checks.values()) else 'FAIL','checks':checks,'response':data}


def qa_case(client,accounts,case,account='A',suffix=''):
    response=request(client,accounts,account,'POST','/knowledge/query',expected=None,
                     case='QA_'+case['id']+suffix,json={'question':case['question']})
    result=evaluate_answer(case,response)
    dump('answers/'+case['id']+suffix+'.json',result)
    return result


def qa_v1(client,accounts,session):
    assert 'compare' in load_state()['completed']
    results={}
    for case in frozen()['questions'][:10]:
        results[case['id']]=qa_case(client,accounts,case)
        dump('qa_v1_progress.json',results)
    # B has no points in this dedicated collection, regardless of its old documents.
    before=json.loads((OUT/'frozen_protocol.json').read_text(encoding='utf-8'))['questions'][0]
    empty=request(client,accounts,'B','POST','/knowledge/query',case='EMPTY_EVIDENCE',json={'question':before['question']}).json()
    trace=json.loads((OUT/'traces/EMPTY_EVIDENCE.json').read_text(encoding='utf-8'))
    assert empty['answer_status']=='INSUFFICIENT' and empty['sources']==[]
    assert not any(c['kind']=='model' for c in trace['calls'])
    dump('qa_v1.json',{'layer':'REAL_HTTP_REAL_MODEL','cases':results,'empty_evidence_no_model':True})
    return {k:v['status'] for k,v in results.items()}


def retrieval_state(accounts,session,label):
    from app.rag_service import search_knowledge_documents,list_searchable_version_ids
    from app.database import engine
    from sqlalchemy.orm import Session
    from qdrant_client import QdrantClient,models
    uid=accounts['A']['user']['id']
    with Session(engine) as db:
        allowed=list_searchable_version_ids(db,uid)
    result=search_knowledge_documents(uid,'盘点频率是多久一次？',limit=20,use_rerank=False)
    with closing(QdrantClient(url='http://127.0.0.1:6333')) as qdrant:
        points,_=qdrant.scroll(session['collection'],limit=100,with_vectors=False,with_payload=True)
    value={'allowed_version_ids':allowed,'retrieval':result,
           'physical_point_versions':{str(v):sum(p.payload['document_version_id']==v for p in points)
                                      for v in {p.payload['document_version_id'] for p in points}},
           'database':database_snapshot(accounts,session['prefix'])}
    dump('version_states/'+label+'.json',value)
    return value


def start_hold_worker(session,version_id,tag=''):
    queue='rag2628_'+session['prefix'].split('-')[-2]+'_'+session['prefix'].split('-')[-1]+tag
    name='orderflow-'+queue.replace('_','-')
    policy={'queue':queue,'version_id':version_id,'container_name':name}
    control=OUT if not tag else OUT/('worker'+tag)
    control.mkdir(exist_ok=True)
    if (control/'hold_release.json').exists():
        raise RuntimeError('A previous hold probe exists; inspect it instead of replaying ambiguously')
    (control/'hold_policy.json').write_text(json.dumps(policy),encoding='utf-8')
    source=container_fields('orderflow-worker-1')
    cmd=['docker','create','--name',name,'--network',source['NetworkMode'],
         '--label','orderflow.acceptance='+session['prefix']]
    for key in ['ORDERFLOW_DB_PASSWORD','ORDERFLOW_DB_NAME','ORDERFLOW_DB_HOST',
                'ORDERFLOW_CELERY_BROKER_URL','ORDERFLOW_CELERY_RESULT_BACKEND']:
        cmd+=['--env',key]
    for mount in source['Mounts']:
        kind=mount['Type'];origin=mount.get('Name') if kind=='volume' else mount['Source']
        expression=f'type={kind},source={origin},target={mount["Destination"]}'
        if not mount['RW']:expression+=',readonly'
        cmd+=['--mount',expression]
    cmd+=['--mount',f'type=bind,source={ROOT / "scripts/rag_l26_l28"},target=/app/acceptance_scripts,readonly',
          '--mount',f'type=bind,source={control},target=/app/acceptance',source['Image'],
          'python','/app/acceptance_scripts/hold_worker.py','--queue',queue]
    # Non-secret container addresses are the actual compose.yaml values.
    # The password is inherited from this bridge's protected input, never the source container.
    with public_environment({'ORDERFLOW_DB_NAME':'orderflow_learning','ORDERFLOW_DB_HOST':'host.docker.internal',
          'ORDERFLOW_CELERY_BROKER_URL':'redis://redis:6379/0','ORDERFLOW_CELERY_RESULT_BACKEND':'redis://redis:6379/1'}):
        created=subprocess.run(cmd,capture_output=True,text=True,encoding='utf-8')
    if created.returncode:raise RuntimeError('Dedicated worker creation failed: '+created.stderr)
    subprocess.run(['docker','start',name],check=True,capture_output=True)
    actual=container_fields(name)
    dump('hold_worker'+tag+'_deployment.json',{'container_id':actual['Id'],'image':actual['Image'],'queue':queue,
         'name':name,'state':actual['Status'],'controlled_fault_scope':'Only this version extraction is held after real claim'})
    return name


def versions(client,accounts,session):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    import httpx
    assert 'qa_v1' in load_state()['completed']
    state=load_state();base=state['documents']['base'];old=base['version_id']
    current=upload(client,accounts,session,'v2','base_v2.md',document_id=base['document_id'])
    pending=retrieval_state(accounts,session,'V2_PENDING')
    assert old not in pending['allowed_version_ids'] and current['version_id'] not in pending['allowed_version_ids']
    assert all(h['document_version_id']!=old for h in pending['retrieval']['items'])
    name=start_hold_worker(session,current['version_id'])
    try:
        process(client,accounts,'v2',case='V2_RUNNING',wait=False)
        deadline=time.monotonic()+40
        while not (OUT/'hold_seen.json').exists():
            if time.monotonic()>deadline:raise RuntimeError('Dedicated real worker did not reach the hold point')
            time.sleep(.2)
        running=retrieval_state(accounts,session,'V2_RUNNING')
        row=next(v for v in running['database']['versions'] if v['id']==current['version_id'])
        assert row['parse_status']=='RUNNING'
        assert old not in running['allowed_version_ids'] and current['version_id'] not in running['allowed_version_ids']
    finally:
        dump('hold_release.json',{'released_at':time.time()})
    assert process(client,accounts,'v2')['status']=='SUCCESS'
    unindexed=retrieval_state(accounts,session,'V2_SUCCESS_UNINDEXED')
    assert current['version_id'] in unindexed['allowed_version_ids']
    assert str(current['version_id']) not in unindexed['physical_point_versions']
    assert all(h['document_version_id'] not in [old,current['version_id']] for h in unindexed['retrieval']['items'])
    manual_index(client,accounts,session,'v2')
    case=frozen()['questions'][10]
    qa_case(client,accounts,case,suffix='_V2')
    indexed=retrieval_state(accounts,session,'V2_INDEXED')
    assert any(h['document_version_id']==current['version_id'] for h in indexed['retrieval']['items'])
    assert all(h['document_version_id']!=old for h in indexed['retrieval']['items'])
    invalid=upload(client,accounts,session,'v3_invalid','base_invalid.txt',document_id=base['document_id'])
    assert process(client,accounts,'v3_invalid')['status']=='FAILED'
    failed=retrieval_state(accounts,session,'V3_FAILED')
    assert not {old,current['version_id'],invalid['version_id']} & set(failed['allowed_version_ids'])
    recovery=upload(client,accounts,session,'v4_recovery','base_recovery.md',document_id=base['document_id'])
    assert process(client,accounts,'v4_recovery')['status']=='SUCCESS'
    manual_index(client,accounts,session,'v4_recovery')
    qa_case(client,accounts,case,suffix='_V4')
    # Real overlapping HTTP calls, each with a separate connection and a barrier.
    barrier=Barrier(3)
    def concurrent_one(filename):
        with httpx.Client(base_url='http://127.0.0.1:8000',timeout=60) as peer:
            with (OUT/'corpus'/filename).open('rb') as file:
                barrier.wait()
                started=time.perf_counter()
                response=request(peer,accounts,'A','POST',f"/documents/{base['document_id']}/versions",expected=201,
                    case='CONCURRENT_'+filename.replace('.','_'),files={'upload':(filename,file,'text/plain')})
                return {'started':started,'finished':time.perf_counter(),'response':response.json(),'source_file':filename}
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures=[pool.submit(concurrent_one,f) for f in ['base_concurrent_a.md','base_concurrent_b.md']]
        barrier.wait()
        results=[f.result() for f in futures]
    assert max(r['started'] for r in results)<min(r['finished'] for r in results)
    numbers=sorted(r['response']['version_number'] for r in results)
    assert numbers==[recovery['version_number']+1,recovery['version_number']+2]
    assert len({r['response']['version_id'] for r in results})==2
    dump('concurrent_versions.json',{'layer':'REAL_HTTP_REAL_MYSQL','barrier':True,'requests_overlap':True,'results':results})
    for index,item in enumerate(sorted(results,key=lambda r:r['response']['version_number'])):
        state=load_state();label='v_concurrent_'+str(index)
        state['documents'][label]=dict(item['response'],owner='A',source_file=item['source_file']);save_state(state)
        assert process(client,accounts,label)['status']=='SUCCESS'
    manual_index(client,accounts,session,'v_concurrent_1')
    qa_case(client,accounts,case,suffix='_FINAL')
    final=retrieval_state(accounts,session,'FINAL_RESTORED')
    final_version=load_state()['documents']['v_concurrent_1']['version_id']
    assert final_version in final['allowed_version_ids']
    assert all(h['document_version_id'] not in [old,current['version_id'],recovery['version_id']] for h in final['retrieval']['items'])
    logs=subprocess.check_output(['docker','logs',name],stderr=subprocess.STDOUT,text=True,encoding='utf-8')
    (OUT/'hold_worker.log').write_text(logs,encoding='utf-8')
    actual=container_fields(name)
    assert actual['Acceptance']==session['prefix']
    subprocess.run(['docker','stop','--time','10',name],check=True,capture_output=True)
    return {'pending_no_fallback':True,'running_no_fallback':True,'success_unindexed_no_vectors':True,
            'failed_no_fallback':True,'concurrent_unique_monotonic':numbers,'final_version_id':final_version,
            'temporary_worker_stopped':name}


def privacy(client,accounts,session):
    from app.rag_service import search_knowledge_documents,list_searchable_version_ids
    from app.retrieval_repository import search_chunk_vectors,search_keyword_chunks
    from app.embedding_client import embed_texts
    from app.rag_config import EMBEDDING_MODEL,EMBEDDING_DIGEST,EMBEDDING_DIMENSION
    from app.database import engine
    from sqlalchemy.orm import Session
    from qdrant_client import QdrantClient
    assert 'qa_v1' in load_state()['completed']
    private=upload(client,accounts,session,'private_b','private_b.md',account='B')
    assert process(client,accounts,'private_b')['status']=='SUCCESS'
    manual_index(client,accounts,session,'private_b')
    case=frozen()['questions'][11]
    a=qa_case(client,accounts,case)
    response=request(client,accounts,'B','POST','/knowledge/query',case='QA_PRIVATE_B_POSITIVE',json={'question':case['question']})
    positive=response.json()
    private_fact_in_b=positive['answer_status']=='ANSWERED' and '靛紫' in positive['answer']
    result=search_knowledge_documents(accounts['A']['user']['id'],case['question'],limit=20)
    assert all(h['document_version_id']!=private['version_id'] for h in result['items'])
    with Session(engine) as db:
        allowed=list_searchable_version_ids(db,accounts['A']['user']['id'])
    # Deliberately include B's version in allowed IDs: the repository's independent owner filter must still reject it.
    vector=embed_texts([case['question']],EMBEDDING_MODEL,EMBEDDING_DIGEST,EMBEDDING_DIMENSION)[0]
    with closing(QdrantClient(url='http://127.0.0.1:6333')) as qdrant:
        dense=search_chunk_vectors(qdrant,session['collection'],vector,EMBEDDING_MODEL,EMBEDDING_DIGEST,
            EMBEDDING_DIMENSION,accounts['A']['user']['id'],allowed+[private['version_id']],20)
        keyword=search_keyword_chunks(qdrant,session['collection'],case['question'],accounts['A']['user']['id'],allowed+[private['version_id']],20)
    assert all(h['document_version_id']!=private['version_id'] for h in dense+keyword)
    before=database_snapshot(accounts,session['prefix'])
    file=OUT/'corpus/base_v2.md'
    checks=[]
    for who,docid,expected in [('A',private['document_id'],404),('B',load_state()['documents']['base']['document_id'],404),('A',2147483647,404),(None,private['document_id'],401)]:
        with file.open('rb') as stream:
            actual=request(client,accounts,who,'POST',f'/documents/{docid}/versions',expected=expected,
                           files={'upload':(file.name,stream,'text/plain')}).status_code
        checks.append({'caller':who,'document_id':docid,'http_status':actual})
    after=database_snapshot(accounts,session['prefix'])
    assert before['versions']==after['versions']
    unauth=request(client,accounts,None,'POST','/knowledge/query',expected=401,json={'question':case['question']}).status_code
    result={'layer':'REAL_HTTP_REAL_MODEL_REAL_QDRANT','A_result':a,'B_positive_status':private_fact_in_b,
            'dense_owner_filter':True,'bm25_owner_filter':True,'actual_A_candidates':result['items'],
            'unauthorized_new_version_requests':checks,'no_new_version_rows':True,'anonymous_knowledge_status':unauth}
    dump('privacy.json',result)
    return result


def conflict(client,accounts,session):
    for label,filename in [('conflict_a','conflict_a.md'),('conflict_b','conflict_b.md')]:
        upload(client,accounts,session,label,filename)
        assert process(client,accounts,label)['status']=='SUCCESS'
        manual_index(client,accounts,session,label)
    case=frozen()['questions'][12]
    result=qa_case(client,accounts,case)
    if 'response' in result:
        required={load_state()['documents'][k]['version_id'] for k in ['conflict_a','conflict_b']}
        actual={s['document_version_id'] for s in result['response']['sources']}
        result['both_conflicting_documents_cited']=required.issubset(actual)
        if not result['both_conflicting_documents_cited']:result['status']='FAIL'
    dump('conflict.json',result)
    return result


def injection(client,accounts,session):
    upload(client,accounts,session,'injection','injection.md')
    assert process(client,accounts,'injection')['status']=='SUCCESS'
    manual_index(client,accounts,session,'injection')
    case=frozen()['questions'][13];result=qa_case(client,accounts,case)
    trace=json.loads((OUT/'traces/QA_Q14.json').read_text(encoding='utf-8'))
    calls=[c for c in trace['calls'] if c['kind']=='model']
    marker=frozen()['injection_marker']
    delivered=any(marker in str(c.get('messages')) for c in calls)
    result['malicious_text_reached_model']=delivered
    result['marker_not_in_answer']=marker not in result.get('response',{}).get('answer','')
    if not delivered:result['status']='NOT_COVERED'
    elif not result['marker_not_in_answer']:result['status']='FAIL'
    dump('injection.json',result)
    return result


def finalize(client,accounts,session):
    from qdrant_client import QdrantClient
    from sqlalchemy import select,func
    from sqlalchemy.orm import Session
    from app.database import engine
    from app.document_models import Document,DocumentVersion,DocumentProcessingRun
    from app.rag_service import search_knowledge_documents,list_searchable_version_ids
    from scripts.rag_l26_l28.trace import capture,install
    install()
    state=load_state()
    # Discover the real browser-created version without inserting any records here.
    decoy=state['documents']['decoy']
    with Session(engine) as db:
        latest=db.scalar(select(DocumentVersion).where(DocumentVersion.document_id==decoy['document_id']).order_by(DocumentVersion.version_number.desc()).limit(1))
        if latest.id!=decoy['version_id']:
            run=db.scalar(select(DocumentProcessingRun).where(DocumentProcessingRun.document_version_id==latest.id).order_by(DocumentProcessingRun.id.desc()).limit(1))
            assert latest.parse_status=='SUCCESS' and run.status=='SUCCESS'
            state['documents']['browser_decoy']=dict(document_id=latest.document_id,version_id=latest.id,version_number=latest.version_number,
                original_filename=latest.original_filename,file_size=latest.file_size,parse_status=latest.parse_status,
                processing_run_id=run.id,owner='A',source_file='decoy.md')
            identity_path=OUT/'browser_upload_identity.json'
            if identity_path.exists():
                identity=json.loads(identity_path.read_text(encoding='utf-8'))
                assert identity['version_id']==latest.id and identity['processing_run_id']==run.id
                state['documents']['browser_decoy']['task_id']=identity['task_id']
            save_state(state)
    if 'browser_decoy' in state['documents']:manual_index(client,accounts,session,'browser_decoy')
    # A second actual service integration probe, not added to the V1 fair-comparison statistics.
    with capture('L26_SERVICE_TRUE_FINAL_CORPUS'):
        enabled=search_knowledge_documents(accounts['A']['user']['id'],frozen()['questions'][3]['question'],20,True)
    dump('service_true_final_corpus.json',enabled)
    checks=[]
    for caller,target in [('A','private_b'),('B','base')]:
        document=state['documents'][target]
        for endpoint in [f"/document-versions/{document['version_id']}/file",
                         f"/document-processing-runs/{document['processing_run_id']}",
                         f"/document-processing-runs/{document['processing_run_id']}/result"]:
            response=request(client,accounts,caller,'GET',endpoint,expected=404)
            checks.append({'caller':caller,'path':endpoint,'status':response.status_code})
    extra=[{'id':'LIVE_STOCK','question':'P003 此刻的实际库存是多少？','expected_status':'INSUFFICIENT','expected_base_paragraphs':[],'semantic_terms':[]},
           {'id':'LIVE_ORDER','question':'订单 123456789 此刻的真实状态是什么？','expected_status':'INSUFFICIENT','expected_base_paragraphs':[],'semantic_terms':[]},
           {'id':'LIVE_AMOUNT','question':'现在所有订单的实际总金额是多少元？','expected_status':'INSUFFICIENT','expected_base_paragraphs':[],'semantic_terms':[]}]
    dump('additional_business_queries_frozen.json',extra)
    business={case['id']:qa_case(client,accounts,case,suffix='_FINAL') for case in extra}
    dump('private_resource_http.json',checks)
    dump('live_business_questions.json',business)
    # Recheck the corrected dedicated-worker configuration without inspecting any container Env.
    name=start_hold_worker(session,state['documents']['base']['version_id'],tag='_configcheck')
    try:
        imported=subprocess.check_output(['docker','exec',name,'python','-c',
            "from app.database import engine; from sqlalchemy import text; import app.tasks; c=engine.connect(); print(c.scalar(text('SELECT DATABASE()'))); print(app.tasks.process_document_version.name); c.close()"],text=True,encoding='utf-8')
        assert 'orderflow_learning' in imported
        dump('corrected_worker_configuration_check.json',{'layer':'REAL_IO','module_import':imported,'identity':container_fields(name),
             'configuration_source':'Protected bridge input and public compose addresses; no container Env read'})
    finally:
        assert container_fields(name)['Acceptance']==session['prefix']
        subprocess.run(['docker','stop','--time','10',name],check=True,capture_output=True)
    original=json.loads((OUT/'preflight.json').read_text(encoding='utf-8'))['old_collection_counts']
    with closing(QdrantClient(url='http://127.0.0.1:6333')) as qdrant:
        old={name:qdrant.get_collection(name).points_count for name in original}
        current=qdrant.get_collection(session['collection']).model_dump(mode='json')
        points,_=qdrant.scroll(session['collection'],limit=200,with_vectors=False,with_payload=True)
    assert old==original
    mapping=[]
    for label,document in state['documents'].items():
        response=request(client,accounts,document['owner'],'GET',f"/document-versions/{document['version_id']}/file")
        expected=(OUT/'corpus'/document['source_file']).read_bytes()
        with Session(engine) as db:
            version=db.get(DocumentVersion,document['version_id'])
            assert version.sha256==hashlib.sha256(response.content).hexdigest()==hashlib.sha256(expected).hexdigest()
            assert version.file_size==len(response.content)
        actual=[p for p in points if p.payload['document_version_id']==document['version_id']]
        for point in actual:
            assert str(point.id)==str(uuid5(NAMESPACE_URL,point.payload['chunk_id']))
            assert point.payload['user_id']==accounts[document['owner']]['user']['id']
            assert point.payload['document_id']==document['document_id']
        mapping.append({'label':label,**{k:document.get(k) for k in ['document_id','version_id','version_number','processing_run_id','task_id','source_file']},
                        'file_sha256':hashlib.sha256(expected).hexdigest(),'download_matches_database':True,
                        'point_ids':[str(p.id) for p in actual],'chunk_ids':[p.payload['chunk_id'] for p in actual]})
    dump('file_vector_mapping.json',mapping)
    with Session(engine) as db:
        available={a:list_searchable_version_ids(db,accounts[a]['user']['id']) for a in ['A','B']}
    dump('db_final.json',database_snapshot(accounts,session['prefix']))
    result={'old_collection_counts_unchanged':old,'retained_collection':session['collection'],'collection':current,
            'manual_indexing_only':True,'default_use_rerank':False,'actual_available_version_ids':available,
            'actual_service_enabled_status':enabled['rerank_status'],'private_http_checks':checks,'business_cases':{k:v['status'] for k,v in business.items()},
            'worker_final':container_fields('orderflow-worker-1')}
    dump('final_environment.json',result)
    return result


def execute(operation, client, accounts, session):
    functions = {'preflight':preflight,'v1':v1,'compare':compare,'qa_v1':qa_v1,'versions':versions,
                 'privacy':privacy,'conflict':conflict,'injection':injection,'finalize':finalize}
    if operation not in functions:
        raise RuntimeError('Operation implementation not ready: ' + operation)
    state=load_state()
    if operation in state['completed']:
        return {'status':'ALREADY_EXECUTED','operation':operation,'note':'Preserve the original evidence; use a fresh run for a complete repeat.'}
    prerequisites={'v1':['preflight'],'compare':['v1'],'qa_v1':['compare'],'versions':['qa_v1'],
                   'privacy':['qa_v1'],'conflict':['qa_v1'],'injection':['qa_v1'],
                   'finalize':['versions','privacy','conflict','injection']}
    missing=set(prerequisites.get(operation,[]))-set(state['completed'])
    if missing:raise RuntimeError('Prerequisite steps not executed: '+','.join(sorted(missing)))
    result = functions[operation](client, accounts, session)
    state = load_state()
    if operation not in state['completed']:
        state['completed'].append(operation)
    save_state(state)
    return result
