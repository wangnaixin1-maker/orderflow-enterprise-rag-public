"""Isolated protocol/transaction tests. SQLite and model/network doubles only.

These do not connect to MySQL, Ollama, Redis or Qdrant. Real evidence lives in
docs/acceptance_files/rag_l26_l28 and is reported separately.
"""
import ast
from copy import deepcopy
import importlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import Depends, FastAPI, File, Header, HTTPException, Path as ApiPath, UploadFile
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from app.models import User
from app.document_models import Document, DocumentVersion, DocumentProcessingRun, DocumentIndexRun
from app.document_service import create_document_version
from app.document_storage import save_uploaded_file


@pytest.fixture
def lab(monkeypatch):
    # Import-only placeholder: the real service engine is replaced before use.
    monkeypatch.setenv('ORDERFLOW_DB_PASSWORD', 'isolated-import-placeholder')
    rag = importlib.import_module('app.rag_service')
    engine = create_engine('sqlite://', poolclass=StaticPool, connect_args={'check_same_thread':False})
    active = {'count':0}
    event.listen(engine,'connect',lambda db,_:db.execute('PRAGMA foreign_keys=ON'))
    event.listen(engine,'checkout',lambda *_:active.update(count=active['count']+1))
    event.listen(engine,'checkin',lambda *_:active.update(count=active['count']-1))
    for table in [User.__table__,Document.__table__,DocumentVersion.__table__,DocumentProcessingRun.__table__,DocumentIndexRun.__table__]:table.create(engine)
    with Session(engine) as db:
        db.add_all([User(id=i,username='fixture_'+str(i),hashed_password='fixture',role='admin' if i==1 else 'employee') for i in [1,2]])
        db.flush()
        db.add_all([Document(id=1,user_id=1,title='fixture rules',purpose='KNOWLEDGE'),
                    Document(id=2,user_id=2,title='private rules',purpose='KNOWLEDGE'),
                    Document(id=3,user_id=1,title='purchase',purpose='PURCHASE_ORDER')]);db.flush()
        for i in [1,2,3]:db.add(DocumentVersion(id=10+i,document_id=i,version_number=1,original_filename='fixture.md',storage_path='fixture.md',file_size=4,sha256='fixture',parse_status='SUCCESS'))
        db.flush()
        # The user's current live selector now requires a successful parse and
        # index record. These are isolated fixture rows, not learning-DB repairs.
        for i in [1,2,3]:
            db.add(DocumentProcessingRun(id=100+i,document_version_id=10+i,status='SUCCESS',result_path='fixture.json'))
        db.flush()
        for i in [1,2,3]:
            db.add(DocumentIndexRun(id=200+i,document_version_id=10+i,source_processing_run_id=100+i,
                collection_name=rag.COLLECTION_NAME,model_name=rag.EMBEDDING_MODEL,model_digest=rag.EMBEDDING_DIGEST,
                dimension=rag.EMBEDDING_DIMENSION,chunk_size=800,overlap=0,status='SUCCESS',chunk_count=1,indexed_count=1))
        db.commit()
    monkeypatch.setattr(rag,'engine',engine)
    yield SimpleNamespace(rag=rag,engine=engine,active=active)
    engine.dispose()


def hit(id='a',version=11,text='fixture rules'):
    return dict(chunk_id=id,document_version_id=version,index_run_id=version+190,text=text,paragraph_number=1,page_number=None)


def model(monkeypatch,lab,raw,callback=None):
    closed=[]
    class Client:
        def __init__(self,**kwargs):pass
        def chat(self,**kwargs):
            assert lab.active['count']==0, 'No DB connection may be held while waiting on a model'
            if callback:callback()
            return SimpleNamespace(message=SimpleNamespace(content=raw))
        def close(self):closed.append(True)
    monkeypatch.setattr(lab.rag,'Client',Client)
    monkeypatch.setattr(lab.rag,'search_knowledge_documents',lambda **_:dict(items=[hit()]))
    return closed


@pytest.mark.parametrize('status',['PENDING','RUNNING','FAILED'])
def test_latest_not_ready_never_falls_back(lab,status):
    with Session(lab.engine) as db:
        db.add(DocumentVersion(document_id=1,version_number=2,original_filename='new.md',storage_path='new.md',file_size=4,sha256='new',parse_status=status));db.commit()
    with Session(lab.engine) as db:
        assert lab.rag.list_searchable_version_ids(db,1)==[]
        assert lab.rag.list_searchable_version_ids(db,2)==[12]


def test_scope_is_owner_and_knowledge_even_for_admin(lab):
    with Session(lab.engine) as db:assert lab.rag.list_searchable_version_ids(db,1)==[11]


def test_empty_allowed_skips_embedding_vector_and_model(monkeypatch,lab):
    def forbidden(*a,**k):raise AssertionError('No network call is allowed')
    monkeypatch.setattr(lab.rag,'list_searchable_index_batches',lambda *_,**kw:[])
    for name in ['embed_texts','QdrantClient','Client']:monkeypatch.setattr(lab.rag,name,forbidden)
    result=lab.rag.answer_knowledge_question(1,'missing fact')
    assert result['answer_status']=='INSUFFICIENT' and result['sources']==[]


def test_repository_empty_ids_skip_both_native_requests():
    from app.retrieval_repository import search_chunk_vectors,search_keyword_chunks
    class Never:
        def __getattr__(self,_):raise AssertionError('No Qdrant IO for empty IDs')
    assert search_chunk_vectors(Never(),'fixture',[0.,1.],'model','digest',2,1,[],[])==[]
    assert search_keyword_chunks(Never(),'fixture','question',1,[],[])==[]


def test_hand_rrf_rank_one_k60_dedup_and_no_mutation(lab):
    a,b=hit('a'),hit('b');left=[a,b];right=[b];before=deepcopy([left,right])
    result=lab.rag.fuse_retrieval_hits(left,right,20)
    assert [r['chunk_id'] for r in result]==['b','a']
    assert result[0]['rrf_score']==pytest.approx(1/62+1/61)
    assert result[1]['rrf_score']==pytest.approx(1/61)
    assert [left,right]==before


def test_budget_complete_chunks_and_source_records_immutable(lab):
    values=[hit('a',text='完整原文'),hit('b',text='第二段')];before=deepcopy(values)
    result=lab.rag.build_rag_evidence(values,max_chars=4)
    assert result['evidence']==[{'source_id':'S1','text':'完整原文'}]
    assert result['sources'][0]['chunk_id']=='a' and values==before


@pytest.mark.parametrize('fail',[False,True])
def test_real_service_prefix_five_tail_and_safe_degrade(monkeypatch,lab,fail):
    candidates=[hit(str(i)) for i in range(9)]
    monkeypatch.setattr(lab.rag,'embed_texts',lambda **_: [[0.,1.]] if lab.active['count']==0 else pytest.fail('Session held during embedding'))
    monkeypatch.setattr(lab.rag,'QdrantClient',lambda **_:SimpleNamespace(close=lambda:None))
    scopes=[]
    def search(**kw):scopes.append((kw['user_id'],kw['allowed_version_ids']));return deepcopy(candidates)
    monkeypatch.setattr(lab.rag,'search_chunk_vectors',search)
    monkeypatch.setattr(lab.rag,'search_keyword_chunks',search)
    def rerank(**kw):
        assert len(kw['hits'])==5
        if fail:raise RuntimeError('controlled mock rerank failure')
        return list(reversed(kw['hits']))
    monkeypatch.setattr(lab.rag,'rerank_document_hits',rerank)
    off=lab.rag.search_knowledge_documents(1,'question',20,False)
    on=lab.rag.search_knowledge_documents(1,'question',20,True)
    assert scopes==[(1,[11])]*4
    assert on['items'][5:]==off['items'][5:]
    assert on['items']==(off['items'] if fail else list(reversed(off['items'][:5]))+off['items'][5:])
    assert on['rerank_status']==('FAILED' if fail else 'SUCCESS')


@pytest.mark.parametrize('raw',[
    'not json','[]','{}',
    json.dumps(dict(answer_status='invented',answer='text',source_ids=['S1'])),
    json.dumps(dict(answer_status='ANSWERED',answer='',source_ids=['S1'])),
    json.dumps(dict(answer_status='ANSWERED',answer='text',source_ids=[])),
    json.dumps(dict(answer_status='ANSWERED',answer='text',source_ids=['S2'])),
    json.dumps(dict(answer_status='ANSWERED',answer='text',source_ids=['S1','S1'])),
    json.dumps(dict(answer_status='ANSWERED',answer='text',source_ids=[1])),
    json.dumps(dict(answer_status='ANSWERED',answer='text',source_ids='S1')),
    json.dumps(dict(answer_status='INSUFFICIENT',answer='text',source_ids=['S1'])),
    json.dumps(dict(answer_status='ANSWERED',answer='text',source_ids=['S1'],extra='no')),
])
def test_strict_generation_rejects_bad_json_without_repair(monkeypatch,lab,raw):
    closed=model(monkeypatch,lab,raw)
    with pytest.raises(ValueError):lab.rag.answer_knowledge_question(1,'question')
    assert closed==[True]


def test_actual_sources_are_server_records_and_metadata(monkeypatch,lab):
    model(monkeypatch,lab,json.dumps(dict(answer_status='ANSWERED',answer='supported answer',source_ids=['S1'])))
    result=lab.rag.answer_knowledge_question(1,'question')
    assert result['sources'][0]['text']=='fixture rules'
    assert result['sources'][0]['document_title']=='fixture rules'
    assert result['sources'][0]['version_number']==1


def test_version_changes_during_model_wait_rejected(monkeypatch,lab):
    def invalidate():
        with Session(lab.engine) as db:
            db.add(DocumentVersion(document_id=1,version_number=2,original_filename='new.md',storage_path='new.md',file_size=4,sha256='new',parse_status='PENDING'));db.commit()
    model(monkeypatch,lab,json.dumps(dict(answer_status='ANSWERED',answer='old answer',source_ids=['S1'])),invalidate)
    with pytest.raises(lab.rag.KnowledgeSourcesChangedError):lab.rag.answer_knowledge_question(1,'question')


@pytest.mark.parametrize('raw',[
    'not-json',json.dumps({'order':[0,1]}),json.dumps({'order':[1,3]}),
    json.dumps({'order':[1,1]}),json.dumps({'order':[True,2]}),json.dumps({'order':[1.,2]}),
    json.dumps({'order':[1]}),json.dumps({'order':[1,2],'extra':True}),json.dumps({'order':'1,2'}),
])
def test_rerank_rejects_invalid_permutations(monkeypatch,raw):
    import app.ai_client as ai
    closed=[]
    class Client:
        def __init__(self,**_):pass
        def chat(self,**_):return SimpleNamespace(message=SimpleNamespace(content=raw))
        def close(self):closed.append(True)
    monkeypatch.setattr(ai,'Client',Client)
    original=[hit('a'),hit('b')];before=deepcopy(original)
    with pytest.raises(ValueError):ai.rerank_document_hits('question',original)
    assert original==before and closed==[True]


def test_rerank_valid_preserves_full_source_copies(monkeypatch):
    import app.ai_client as ai
    class Client:
        def __init__(self,**_):pass
        def chat(self,**_):return SimpleNamespace(message=SimpleNamespace(content='{"order":[2,1]}'))
        def close(self):pass
    monkeypatch.setattr(ai,'Client',Client)
    original=[hit('a'),hit('b')];before=deepcopy(original)
    result=ai.rerank_document_hits('question',original)
    assert [r['chunk_id'] for r in result]==['b','a'] and original==before
    assert result[0]['text']==original[1]['text'] and result[0] is not original[1]


def test_fresh_run_preserves_questions_and_prior_evidence(tmp_path):
    from scripts.rag_l26_l28.prepare_run import prepare,BASE
    before=(BASE/'frozen_protocol.json').read_bytes()
    target=prepare(tmp_path/'new_run')
    original=json.loads(before);fresh=json.loads((target/'frozen_protocol.json').read_text(encoding='utf-8'))
    assert fresh['questions']==original['questions']
    assert fresh['prefix']!=original['prefix']
    assert (BASE/'frozen_protocol.json').read_bytes()==before


def test_acceptance_requires_baseline_and_does_not_replay_completed_steps(tmp_path,monkeypatch):
    import scripts.rag_l26_l28.workflow as workflow
    monkeypatch.setattr(workflow,'OUT',tmp_path)
    monkeypatch.setattr(workflow,'STATE',tmp_path/'workflow_state.json')
    with pytest.raises(RuntimeError,match='Prerequisite'):
        workflow.execute('conflict',None,None,None)
    assert list(tmp_path.iterdir())==[]
    workflow.save_state({'documents':{},'completed':['conflict']})
    before=workflow.STATE.read_bytes()
    result=workflow.execute('conflict',None,None,None)
    assert result['status']=='ALREADY_EXECUTED' and workflow.STATE.read_bytes()==before


def route_application(lab,tmp_path,monkeypatch):
    app=FastAPI();captured=[]
    def auth(x_fixture_user:int|None=Header(default=None)):
        if x_fixture_user is None:raise HTTPException(401)
        return SimpleNamespace(id=x_fixture_user)
    namespace=dict(app=app,Session=Session,engine=lab.engine,User=User,Document=Document,
        ApiPath=ApiPath,Depends=Depends,HTTPException=HTTPException,UploadFile=UploadFile,File=File,
        BaseModel=BaseModel,Field=Field,get_current_user=auth,create_document_version=create_document_version,
        save_uploaded_file=save_uploaded_file,DOCUMENT_STORAGE_ROOT=tmp_path,
        logger=SimpleNamespace(exception=lambda *a,**k:None,error=lambda *a,**k:None),
        answer_knowledge_question=lambda uid,q:dict(uid=uid,question=q),
        KnowledgeSourcesChangedError=lab.rag.KnowledgeSourcesChangedError,
        KnowledgeModelError=type('ModelError',(Exception,),{}),KnowledgeHTTPError=type('HTTPError',(Exception,),{}),
        UnexpectedResponse=type('QdrantError',(Exception,),{}),ResponseHandlingException=type('QdrantTransportError',(Exception,),{}))
    tree=ast.parse(Path('app/main.py').read_text(encoding='utf-8-sig'))
    nodes=[n for n in tree.body if isinstance(n,(ast.ClassDef,ast.FunctionDef)) and n.name in ['KnowledgeQuestion','query_knowledge','upload_document_version']]
    exec(compile(ast.Module(body=nodes,type_ignores=[]),'app/main.py:selected_actual_routes','exec'),namespace)
    @app.exception_handler(HTTPException)
    async def observe_exception(request,error):
        captured.append(error)
        return JSONResponse({'detail':error.detail},status_code=error.status_code)
    return TestClient(app),namespace,captured


def test_http_identity_not_client_body_and_validation(lab,tmp_path,monkeypatch):
    client,ns,_=route_application(lab,tmp_path,monkeypatch)
    assert client.post('/knowledge/query',json={'question':'x'}).status_code==401
    headers={'x-fixture-user':'2'}
    assert client.post('/knowledge/query',headers=headers,json={'question':'x'}).json()['uid']==2
    for data in [{'question':' '},{'question':'x','user_id':1},{'question':'x'*501}]:
        assert client.post('/knowledge/query',headers=headers,json=data).status_code==422


@pytest.mark.parametrize('kind,status',[('value',502),('changed',409),('runtime',503)])
def test_http_failures_preserve_contract(lab,tmp_path,monkeypatch,kind,status):
    client,ns,_=route_application(lab,tmp_path,monkeypatch)
    error={'value':ValueError,'changed':lab.rag.KnowledgeSourcesChangedError,'runtime':RuntimeError}[kind]
    def fail(*_):raise error('fixture failure')
    ns['answer_knowledge_question']=fail
    assert client.post('/knowledge/query',headers={'x-fixture-user':'1'},json={'question':'x'}).status_code==status


def test_service_no_existing_version_flush_only_caller_owns_commit(lab):
    with Session(lab.engine) as db:
        db.add(Document(id=4,user_id=1,title='empty',purpose='KNOWLEDGE'));db.commit()
    info=dict(original_filename='new.md',storage_path='new.md',file_size=4,sha256='fixture')
    with Session(lab.engine) as db:
        result=create_document_version(db,1,4,info)
        assert result.document_id==4 and result.version_number==1 and result.id>0
        version_id=result.id
        db.rollback()
    with Session(lab.engine) as db:assert db.get(DocumentVersion,version_id) is None


@pytest.mark.parametrize('user,docid,status',[(2,1,404),(1,999,404)])
def test_version_ownership_checked_before_file_saved(lab,tmp_path,monkeypatch,user,docid,status):
    client,ns,_=route_application(lab,tmp_path,monkeypatch)
    def forbidden(*_):raise AssertionError('Unauthorized request must not save a file')
    ns['save_uploaded_file']=forbidden
    assert client.post(f'/documents/{docid}/versions',headers={'x-fixture-user':str(user)},files={'upload':('new.md',b'data')}).status_code==status
    assert list(tmp_path.iterdir())==[]


@pytest.mark.parametrize('failure',['precommit','commit_uncertain','cleanup_error','none_404'])
def test_version_failure_file_policy_and_original_exception(lab,tmp_path,monkeypatch,failure):
    client,ns,captured=route_application(lab,tmp_path,monkeypatch)
    if failure=='commit_uncertain':
        class Uncertain(Session):
            def commit(self):raise RuntimeError('uncertain commit fixture')
        ns['Session']=Uncertain
    else:
        def fail(*_):
            if failure=='none_404':return None
            raise RuntimeError('original record failure fixture')
        ns['create_document_version']=fail
    if failure=='cleanup_error':
        monkeypatch.setattr(Path,'unlink',lambda *a,**k:(_ for _ in ()).throw(OSError('cleanup fixture')))
    response=client.post('/documents/1/versions',headers={'x-fixture-user':'1'},files={'upload':('new.md',b'data')})
    assert response.status_code==(404 if failure=='none_404' else 500)
    files=list(tmp_path.iterdir())
    assert bool(files)==(failure in ['commit_uncertain','cleanup_error'])
    if failure=='cleanup_error':assert 'original record failure' in str(captured[-1].__cause__)
