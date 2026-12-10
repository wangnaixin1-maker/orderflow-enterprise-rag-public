"""MOCK/SQLite only. These .run calls are not real Worker acceptance."""
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from uuid import NAMESPACE_URL,uuid5
import importlib,json
import pytest
from sqlalchemy import create_engine,event,select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from app.models import User
from app.document_models import Document,DocumentVersion,DocumentProcessingRun,DocumentIndexRun
from app.document_service import create_document_index_run,claim_document_index_run,complete_document_index_run,fail_document_index_run
from app.rag_ingest import build_document_chunks
from app.retrieval_repository import verify_chunk_vectors,save_chunk_vectors,build_index_point_id


@pytest.fixture
def lab(tmp_path,monkeypatch):
    monkeypatch.setenv('ORDERFLOW_DB_PASSWORD','isolated-import-placeholder')
    tasks=importlib.import_module('app.tasks')
    engine=create_engine('sqlite://',poolclass=StaticPool,connect_args={'check_same_thread':False})
    event.listen(engine,'connect',lambda db,_:db.execute('PRAGMA foreign_keys=ON'))
    for table in [User.__table__,Document.__table__,DocumentVersion.__table__,DocumentProcessingRun.__table__,DocumentIndexRun.__table__]:table.create(engine)
    with Session(engine) as db:
        db.add_all([User(id=i,username='index_fixture_'+str(i),hashed_password='fixture',role='employee') for i in [1,2]]);db.flush()
        db.add_all([Document(id=1,user_id=1,title='owned fixture',purpose='KNOWLEDGE'),Document(id=2,user_id=2,title='private fixture',purpose='KNOWLEDGE'),Document(id=3,user_id=1,title='purchase fixture',purpose='PURCHASE_ORDER')]);db.flush()
        for i in [1,2,3]:db.add(DocumentVersion(id=10+i,document_id=i,version_number=1,original_filename='fixture.md',storage_path='fixture.md',file_size=10,sha256='fixture',parse_status='SUCCESS'))
        db.flush()
        db.add_all([DocumentProcessingRun(id=21,document_version_id=11,status='SUCCESS',result_path='parsed.json'),
                    DocumentProcessingRun(id=22,document_version_id=12,status='SUCCESS',result_path='private.json'),
                    DocumentProcessingRun(id=19,document_version_id=11,status='FAILED',result_path='failed.json'),
                    DocumentProcessingRun(id=20,document_version_id=11,status='SUCCESS',result_path=None),
                    DocumentProcessingRun(id=25,document_version_id=13,status='SUCCESS',result_path='purchase.json')]);db.flush()
        db.add(DocumentIndexRun(id=31,document_version_id=11,source_processing_run_id=21,collection_name='fixture_index',model_name='fixture_embed',model_digest='d'*64,dimension=3,chunk_size=5,overlap=0,status='PENDING'));db.commit()
    directory=tmp_path/'results';directory.mkdir()
    parsed={'document_version_id':11,'user_id':999,'segments':[{'text':'hello world','page_number':None,'paragraph_number':1}]}
    file=directory/'parsed.json';file.write_text(json.dumps(parsed),encoding='utf-8')
    state=SimpleNamespace(active=0,commits=0,closed=0,constructor_calls=0,get_calls=[],embed=[],save=[],verify=[],fail_exit=False)
    class TrackedSession(Session):
        def __enter__(self):state.active+=1;return super().__enter__()
        def __exit__(self,*args):
            try:return super().__exit__(*args)
            finally:
                state.active-=1
                if state.fail_exit:state.fail_exit=False;raise RuntimeError('post-claim session exit fixture')
        def commit(self):super().commit();state.commits+=1
        def get(self,model,*args,**kwargs):state.get_calls.append((model.__name__,kwargs.get('with_for_update',False)));return super().get(model,*args,**kwargs)
    class Client:
        def __init__(self,**kwargs):assert state.active==0;state.constructor_calls+=1
        def close(self):state.closed+=1
    def embed(texts,model,digest,dimension):
        assert state.active==0;state.embed.append((list(texts),model,digest,dimension));return [[0.,1.,2.] for _ in texts]
    def save(client,collection_name,user_id,index_run_id,chunks,vectors,model_name,model_digest,dimension):
        assert state.active==0;state.save.append(deepcopy((collection_name,user_id,chunks,vectors,model_name,model_digest,dimension,index_run_id)));return len(chunks)
    def verify(client,collection_name,user_id,index_run_id,chunks,dimension):
        assert state.active==0;state.verify.append(deepcopy((collection_name,user_id,chunks,dimension,index_run_id)));return len(chunks)
    for name,value in [('engine',engine),('Session',TrackedSession),('QdrantClient',Client),('DOCUMENT_RESULT_ROOT',directory),('embed_texts',embed),('save_chunk_vectors',save),('verify_chunk_vectors',verify)]:monkeypatch.setattr(tasks,name,value)
    yield SimpleNamespace(tasks=tasks,engine=engine,state=state,file=file,parsed=parsed,directory=directory)
    engine.dispose()


def row(lab):
    with Session(lab.engine) as db:
        index=db.get(DocumentIndexRun,31)
        return {k:getattr(index,k) for k in ['status','chunk_count','indexed_count','error_message','started_at','finished_at']}


def test_task_success_real_functions_except_external_io(lab):
    expected=build_document_chunks(lab.parsed,5,0)
    result=lab.tasks.process_document_index.run(11,31)
    assert result==dict(status='SUCCESS',document_version_id=11,index_run_id=31,chunk_count=len(expected),indexed_count=len(expected))
    assert lab.state.embed==[([c['text'] for c in expected],'fixture_embed','d'*64,3)]
    assert lab.state.save[0][0:3]==('fixture_index',1,expected)
    assert lab.state.save[0][-1]==31 and lab.state.verify[0][-1]==31
    assert lab.state.closed==1 and lab.state.commits==2
    assert row(lab)['status']=='SUCCESS' and row(lab)['finished_at'] is not None
    assert all(not locked for model,locked in lab.state.get_calls if model=='Document')
    assert lab.state.get_calls[:3]==[('DocumentVersion',True),('DocumentIndexRun',True),('DocumentProcessingRun',True)]
    with Session(lab.engine) as db:
        assert db.get(DocumentVersion,11).parse_status=='SUCCESS'
        assert db.get(DocumentProcessingRun,21).status=='SUCCESS'


def test_non_pending_skips_before_io(lab):
    with Session(lab.engine) as db:
        db.get(DocumentIndexRun,31).status='SUCCESS';db.commit()
    before=row(lab)
    assert lab.tasks.process_document_index.run(11,31)==dict(status='SKIPPED',document_version_id=11,index_run_id=31)
    assert row(lab)==before
    assert not lab.state.embed and not lab.state.save and lab.state.constructor_calls==0


@pytest.mark.parametrize('failure',['missing_file','wrong_version','outside_root','not_object','missing_segments','empty_chunks'])
def test_bad_parsed_file_fails_without_success(lab,failure):
    if failure=='missing_file':lab.file.unlink()
    elif failure=='outside_root':
        with Session(lab.engine) as db:db.get(DocumentProcessingRun,21).result_path='../outside.json';db.commit()
        (lab.directory.parent/'outside.json').write_text(json.dumps(lab.parsed),encoding='utf-8')
    else:
        data={'wrong_version':dict(lab.parsed,document_version_id=12),'not_object':[],
              'missing_segments':{'document_version_id':11},'empty_chunks':dict(lab.parsed,segments=[])}[failure]
        lab.file.write_text(json.dumps(data),encoding='utf-8')
    with pytest.raises((ValueError,KeyError,FileNotFoundError)):lab.tasks.process_document_index.run(11,31)
    assert row(lab)['status']=='FAILED' and row(lab)['error_message']
    assert lab.state.closed==1 and not lab.state.save


def test_embedding_and_failure_registration_preserve_original_error(lab,monkeypatch):
    original=RuntimeError('primary embedding fixture')
    def embed(*_):raise original
    def register(*_):raise RuntimeError('secondary registration fixture')
    monkeypatch.setattr(lab.tasks,'embed_texts',embed)
    monkeypatch.setattr(lab.tasks,'fail_document_index_run',register)
    with pytest.raises(RuntimeError) as caught:lab.tasks.process_document_index.run(11,31)
    assert caught.value is original and lab.state.closed==1
    assert row(lab)['status']=='RUNNING'  # Failure registration was deliberately unavailable.


def test_empty_error_message_fallback(lab,monkeypatch):
    def fail(*_):raise RuntimeError()
    monkeypatch.setattr(lab.tasks,'embed_texts',fail)
    with pytest.raises(RuntimeError):lab.tasks.process_document_index.run(11,31)
    assert row(lab)['error_message']=='文档索引失败'


def test_client_constructor_failure_not_overwritten(lab,monkeypatch):
    original=RuntimeError('client constructor fixture')
    def fail(**_):raise original
    monkeypatch.setattr(lab.tasks,'QdrantClient',fail)
    with pytest.raises(RuntimeError) as caught:lab.tasks.process_document_index.run(11,31)
    assert caught.value is original and lab.state.closed==0 and row(lab)['status']=='FAILED'


@pytest.mark.parametrize('stage',['save_chunk_vectors','verify_chunk_vectors'])
def test_count_mismatch_never_success(lab,monkeypatch,stage):
    monkeypatch.setattr(lab.tasks,stage,lambda *_,**__:0)
    with pytest.raises(RuntimeError,match='数量'):lab.tasks.process_document_index.run(11,31)
    assert row(lab)['status']=='FAILED' and lab.state.closed==1


def test_complete_false_is_skipped(lab,monkeypatch):
    monkeypatch.setattr(lab.tasks,'complete_document_index_run',lambda *_:False)
    result=lab.tasks.process_document_index.run(11,31)
    assert result==dict(status='SKIPPED',document_version_id=11,index_run_id=31)
    assert lab.state.closed==1


def test_invalid_completion_result_cannot_implicitly_return_none(lab,monkeypatch):
    monkeypatch.setattr(lab.tasks,'complete_document_index_run',lambda *_:None)
    with pytest.raises(RuntimeError,match='登记'):lab.tasks.process_document_index.run(11,31)
    assert row(lab)['status']=='FAILED'


def test_after_claim_commit_exit_failure_is_registered(lab):
    lab.state.fail_exit=True
    with pytest.raises(RuntimeError,match='post-claim'):lab.tasks.process_document_index.run(11,31)
    assert row(lab)['status']=='FAILED' and lab.state.constructor_calls==0


def test_close_failure_cannot_hide_primary_error(lab,monkeypatch):
    original=ValueError('primary fixture')
    class Client:
        def __init__(self,**_):pass
        def close(self):raise RuntimeError('close fixture')
    def embed(*_):raise original
    monkeypatch.setattr(lab.tasks,'QdrantClient',Client);monkeypatch.setattr(lab.tasks,'embed_texts',embed)
    with pytest.raises(ValueError) as caught:lab.tasks.process_document_index.run(11,31)
    assert caught.value is original and row(lab)['status']=='FAILED'


@pytest.mark.parametrize('uid,version,source',[(2,11,21),(1,999,21),(1,11,999),(1,11,22),(1,11,19),(1,11,20),(1,13,25)])
def test_create_validates_owner_purpose_and_successful_source(lab,uid,version,source):
    with Session(lab.engine) as db:assert create_document_index_run(db,uid,version,source,'fixture','model','d'*64,3,5,0) is None


def test_service_flushes_without_committing_and_zero_overlap(lab):
    with Session(lab.engine) as db:
        new=create_document_index_run(db,1,11,21,'second','model','d'*64,3,5,0)
        assert new.id and new.status=='PENDING' and new.chunk_count is None and new.overlap==0
        new_id=new.id;db.rollback()
    with Session(lab.engine) as db:assert db.get(DocumentIndexRun,new_id) is None


def test_claim_clears_only_index_state_and_non_pending_cannot_repeat(lab):
    with Session(lab.engine) as db:
        index=db.get(DocumentIndexRun,31);index.error_message='old';index.chunk_count=99;index.indexed_count=99
        assert claim_document_index_run(db,11,31)
        assert index.status=='RUNNING' and index.error_message is None and index.chunk_count is None
        assert not claim_document_index_run(db,11,31)
        assert db.get(DocumentVersion,11).parse_status=='SUCCESS'
        db.rollback()
    assert row(lab)['status']=='PENDING'


@pytest.mark.parametrize('counts',[(0,0),(2,1),(2,-1)])
def test_complete_requires_positive_equal_counts(lab,counts):
    with Session(lab.engine) as db:
        assert claim_document_index_run(db,11,31)
        assert complete_document_index_run(db,11,31,*counts) is False


def test_success_cannot_be_demoted_and_helpers_leave_commit_to_caller(lab):
    with Session(lab.engine) as db:
        assert claim_document_index_run(db,11,31)
        assert complete_document_index_run(db,11,31,3,3)
        assert not fail_document_index_run(db,11,31,'late error')
        assert db.get(DocumentIndexRun,31).status=='SUCCESS'
        db.rollback()
    assert row(lab)['status']=='PENDING'


def chunks(count=2):
    return [dict(chunk_id='fixture_'+str(i),document_version_id=11,text='text '+str(i),page_number=None,paragraph_number=i+1) for i in range(count)]


class Retrieve:
    def __init__(self,values,change=None):
        self.records={build_index_point_id(31,c['chunk_id']):SimpleNamespace(id=build_index_point_id(31,c['chunk_id']),payload=dict(c,user_id=1,index_run_id=31),vector=[0.,1.,2.]) for c in values}
        self.change=change;self.calls=[];self.closed=False
    def retrieve(self,**kwargs):
        self.calls.append(kwargs)
        records=[deepcopy(self.records[id]) for id in reversed(kwargs['ids'])]
        return self.change(records) if self.change else records
    def close(self):self.closed=True


def test_retrieve_matches_ids_not_order_and_does_not_close_or_mutate():
    values=chunks(260);before=deepcopy(values);client=Retrieve(values)
    assert verify_chunk_vectors(client,'fixture',1,31,values,3)==260
    assert [len(c['ids']) for c in client.calls]==[128,128,4]
    assert all(c['with_payload'] and c['with_vectors'] for c in client.calls)
    assert not client.closed and values==before


@pytest.mark.parametrize('fault',['missing','duplicate','wrong_id','wrong_user','wrong_version','wrong_text','missing_null_key','not_payload','bad_dimension','not_vector_list'])
def test_retrieve_rejects_corruption(fault):
    values=chunks();before=deepcopy(values)
    def change(records):
        if fault=='missing':return records[:-1]
        if fault=='duplicate':return [records[0],records[0]]
        item=records[0]
        if fault=='wrong_id':item.id=str(uuid5(NAMESPACE_URL,'unexpected'))
        if fault=='wrong_user':item.payload['user_id']=2
        if fault=='wrong_version':item.payload['document_version_id']=12
        if fault=='wrong_text':item.payload['text']='wrong'
        if fault=='missing_null_key':del item.payload['page_number']
        if fault=='not_payload':item.payload=None
        if fault=='bad_dimension':item.vector=[1.]
        if fault=='not_vector_list':item.vector={'default':[0.,1.,2.]}
        return records
    client=Retrieve(values,change)
    with pytest.raises(RuntimeError):verify_chunk_vectors(client,'fixture',1,31,values,3)
    assert values==before and not client.closed


@pytest.mark.parametrize('collection,user,values,dimension',[('',1,[],3),(None,1,[],3),('fixture',False,[],3),('fixture',1,[],0),('fixture',1,None,3),('fixture',1,[{'chunk_id':''}],3),('fixture',1,[{'chunk_id':7}],3)])
def test_verify_invalid_inputs(collection,user,values,dimension):
    client=Retrieve([])
    with pytest.raises(ValueError):verify_chunk_vectors(client,collection,user,31,values,dimension)
    assert client.calls==[] and not client.closed


def test_empty_and_duplicate_expected_have_explicit_behavior():
    client=Retrieve([])
    assert verify_chunk_vectors(client,'fixture',1,31,[],3)==0
    values=chunks(1)*2
    with pytest.raises(ValueError,match='重复'):verify_chunk_vectors(client,'fixture',1,31,values,3)
    assert client.calls==[]
    with pytest.raises(ValueError):save_chunk_vectors(client,'fixture',1,31,chunks(1),[],'model','d'*64,3)
