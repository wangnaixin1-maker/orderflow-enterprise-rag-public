"""Fixed-operation HTTP connector. No raw URL/credential/model/confirmation tools."""
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
from time import monotonic,sleep
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from pydantic import BaseModel,ConfigDict,Field
from typing import Literal

class ConnectorFault(ValueError):
    def __init__(self,code):self.code=code;super().__init__(code)

@dataclass(frozen=True)
class Profile:
    api_url:str
    workspace_url:str
    token:str
    def __post_init__(self):
        for endpoint in [self.api_url,self.workspace_url]:
            u=urlsplit(endpoint)
            if u.scheme!='http' or u.hostname not in {'127.0.0.1','localhost','::1'} or u.username or u.password or u.path not in {'','/'} or u.query or u.fragment:
                raise ConnectorFault('INVALID_TRUSTED_ENDPOINT')
        if type(self.token) is not str or not self.token.strip() or any(c in self.token for c in '\r\n'):
            raise ConnectorFault('CREDENTIALS_UNAVAILABLE')

class StrictInput(BaseModel):model_config=ConfigDict(strict=True,extra='forbid')
class StockInput(StrictInput):sku:str=Field(min_length=1,max_length=64)
class OrdersInput(StrictInput):
    user_id:int|None=Field(default=None,gt=0)
    status:Literal['PENDING','CONFIRMED','SHIPPED','CANCELLED']|None=None
class ReportInput(StrictInput):report_run_id:int=Field(gt=0)
class PrepareInput(StrictInput):
    status:Literal['PENDING','CONFIRMED','CANCELLED']|None=None
    user_id:int|None=Field(default=None,gt=0)
    all_users:bool=False

class OrderFlowConnector:
    def __init__(self,profile_provider,journal_path,*,audit_path=None):
        self.profile_provider=profile_provider;self.journal=Path(journal_path)
        self.audit_path=audit_path or os.getenv('ORDERFLOW_ACCIO_AUDIT_PATH')
        self.journal.parent.mkdir(parents=True,exist_ok=True)
        with sqlite3.connect(self.journal) as db:
            db.execute('CREATE TABLE IF NOT EXISTS pending_calls (binding TEXT PRIMARY KEY, request_key TEXT NOT NULL, intent_id INTEGER)')

    def _audit(self,**values):
        # Operator-owned optional diagnostics: no credentials, query values, or response bodies.
        if self.audit_path:
            with Path(self.audit_path).open('a',encoding='utf-8') as stream:
                stream.write(json.dumps(values,separators=(',',':'))+'\n')

    def _request(self,profile,method,path,*,params=None,body=None,request_key=None):
        # Paths are generated exclusively by the four operations below.
        headers={'Authorization':'Bearer '+profile.token,'Accept':'application/json'}
        if request_key:headers['Idempotency-Key']=request_key
        deadline=monotonic()+8
        with httpx.Client(trust_env=False,follow_redirects=False) as client:
            for attempt in range(2 if method=='GET' else 1):
                remaining=deadline-monotonic()
                if remaining<=0:raise ConnectorFault('READ_TIMEOUT')
                self._audit(event='http_attempt',method=method,path=path)
                try:
                    with client.stream(method,profile.api_url.rstrip('/')+path,params=params,json=body,headers=headers,
                        timeout=httpx.Timeout(min(4,remaining),connect=min(2,remaining))) as response:
                        data=bytearray()
                        for chunk in response.iter_bytes():
                            data.extend(chunk)
                            if len(data)>1024*1024:raise ConnectorFault('RESPONSE_LIMIT')
                            if monotonic()>deadline:raise ConnectorFault('READ_TIMEOUT' if method=='GET' else 'WRITE_RESULT_UNKNOWN')
                        status=response.status_code;retry_after=response.headers.get('Retry-After','0')
                        self._audit(event='http_response',method=method,path=path,status=status)
                except (httpx.TimeoutException,httpx.TransportError):
                    self._audit(event='http_transport_error',method=method,path=path)
                    if method!='GET':raise ConnectorFault('WRITE_RESULT_UNKNOWN') from None
                    if attempt==1:raise ConnectorFault('SERVICE_UNAVAILABLE') from None
                    continue
                if status==401:raise ConnectorFault('LOGIN_EXPIRED')
                if status==403:raise ConnectorFault('FORBIDDEN')
                if status==404:raise ConnectorFault('NOT_FOUND')
                if status==409:raise ConnectorFault('REQUEST_CONFLICT')
                if status==422:raise ConnectorFault('INVALID_ARGUMENTS')
                if method=='GET' and (status==429 or status>=500) and attempt==0:
                    try:delay=max(0,float(retry_after)) if status==429 else .1
                    except ValueError:raise ConnectorFault('UPSTREAM_ERROR') from None
                    if delay>deadline-monotonic():raise ConnectorFault('RETRY_BUDGET_EXHAUSTED')
                    sleep(delay);continue
                if status not in {200,201}:raise ConnectorFault('UPSTREAM_ERROR')
                try:
                    value=json.loads(data)
                    if type(value) is not dict:raise ValueError()
                    return value
                except (ValueError,UnicodeError):
                    raise ConnectorFault('INVALID_RESPONSE' if method=='GET' else 'WRITE_RESULT_UNKNOWN') from None
        raise ConnectorFault('SERVICE_UNAVAILABLE')

    def _identity(self,profile):
        who=self._request(profile,'GET','/users/me')
        if type(who.get('id')) is not int or who['id']<=0:raise ConnectorFault('INVALID_RESPONSE')
        return who['id']

    def stock(self,arguments):
        data=StockInput.model_validate(arguments)
        profile=self.profile_provider()
        result=self._request(profile,'GET','/integrations/accio/stock',params=data.model_dump())
        if (type(result.get('found')) is not bool or type(result.get('sku')) is not str
                or (result['found'] and (type(result.get('stock')) is not int
                    or type(result.get('name')) is not str or type(result.get('is_active')) is not bool))):
            raise ConnectorFault('INVALID_RESPONSE')
        return result

    def orders(self,arguments):
        data=OrdersInput.model_validate(arguments);profile=self.profile_provider();actor=self._identity(profile)
        target=data.user_id or actor;items=[]
        statuses=[data.status] if data.status else ['PENDING','CONFIRMED','SHIPPED','CANCELLED']
        for status in statuses:
            result=self._request(profile,'GET','/orders/cursor',params={'user_id':target,'status':status,'page_size':20})
            if type(result.get('items')) is not list:raise ConnectorFault('INVALID_RESPONSE')
            for row in result['items']:
                if (type(row) is not dict or type(row.get('id')) is not int or row['id']<=0
                        or type(row.get('user_id')) is not int or row['user_id']<=0
                        or row.get('status') not in {'PENDING','CONFIRMED','SHIPPED','CANCELLED'}
                        or type(row.get('total_amount')) is not str):
                    raise ConnectorFault('INVALID_RESPONSE')
            items.extend(result['items'])
        items.sort(key=lambda row:row['id'],reverse=True)
        return {'items':items[:20],'query':{'user_id':target,'status':data.status},'limit':20,'may_have_more':True}

    def report(self,arguments):
        data=ReportInput.model_validate(arguments);profile=self.profile_provider()
        value=self._request(profile,'GET',f'/order-report-runs/{data.report_run_id}')
        if (type(value.get('run')) is not dict or type(value.get('dispatch')) is not dict
                or value['run'].get('id')!=data.report_run_id
                or value['run'].get('status') not in {'PENDING','RUNNING','SUCCESS','FAILED'}):
            raise ConnectorFault('INVALID_RESPONSE')
        return value

    def _proposal(self,profile,value):
        if (type(value.get('intent_id')) is not int or value['intent_id']<=0
                or type(value.get('filters')) is not dict or value.get('origin_type')!='EXTERNAL'
                or value.get('status') not in {'PENDING_CONFIRMATION','CONFIRMED','REJECTED'}
                or type(value.get('expires_at')) is not str or type(value.get('expired')) is not bool
                or 'report_run_id' not in value):
            raise ConnectorFault('INVALID_RESPONSE')
        return {key:value[key] for key in ['intent_id','filters','status','report_run_id','expires_at','expired']}|{
            'confirmation_url':profile.workspace_url.rstrip('/')+'/?report_intent='+str(value['intent_id']),
            'human_confirmation_required':True}

    def prepare(self,arguments):
        data=PrepareInput.model_validate(arguments);profile=self.profile_provider();actor=self._identity(profile)
        binding=sha256((profile.api_url+'\0'+str(actor)+'\0'+json.dumps(data.model_dump(),sort_keys=True)).encode()).hexdigest()
        with sqlite3.connect(self.journal,timeout=10) as db:
            db.execute('BEGIN IMMEDIATE')
            old=db.execute('SELECT request_key,intent_id FROM pending_calls WHERE binding=?',(binding,)).fetchone()
            if old is None:
                key=str(uuid4());db.execute('INSERT INTO pending_calls VALUES (?,?,NULL)',(binding,key));intent_id=None
            else:key,intent_id=old
        if intent_id:
            value=self._request(profile,'GET',f'/order-report-intents/{intent_id}')
            if value.get('status')=='PENDING_CONFIRMATION' and not value.get('expired'):
                return self._proposal(profile,value)
            # A subsequent user tool call after a verified terminal result is a new logical request.
            with sqlite3.connect(self.journal,timeout=10) as db:
                key=str(uuid4());db.execute('UPDATE pending_calls SET request_key=?,intent_id=NULL WHERE binding=?',(key,binding))
        value=self._request(profile,'POST','/integrations/accio/report-intents',body=data.model_dump(),request_key=key)
        result=self._proposal(profile,value)
        with sqlite3.connect(self.journal,timeout=10) as db:
            db.execute('UPDATE pending_calls SET intent_id=? WHERE binding=? AND request_key=?',(value['intent_id'],binding,key))
        return result
