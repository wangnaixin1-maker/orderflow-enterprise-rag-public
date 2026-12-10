"""Official OKKI read-only company adapter over the existing CRM error contract.
Contract: open.xiaoman.cn/api-3473041.md and api-3480070.md (2026-11-15).
"""
from dataclasses import dataclass,field
from contextlib import contextmanager
from datetime import datetime,timezone
from hashlib import sha256
import json,os,math
from pathlib import Path
from threading import RLock
from time import monotonic,sleep
import httpx
from pydantic import BaseModel,ConfigDict,Field
from app.crm_connector import CRMUnavailable
OFFICIAL_HOST='https://api-sandbox.xiaoman.cn'
MAX_BYTES=1024*1024

class OKKIQuery(BaseModel):
    model_config=ConfigDict(strict=True,extra='forbid')
    count:int=Field(default=1,ge=1,le=20)
    max_pages:int=Field(default=1,ge=1,le=3)

@dataclass(frozen=True)
class OKKIProfile:
    instance_id:str
    enterprise_id:str
    actor_ids:tuple[int,...]
    client_id:str=field(repr=False)
    client_secret:str=field(repr=False)
    test_enterprise_confirmed:bool=False
    def __post_init__(self):
        if not all(type(v) is str and v.strip() and len(v)<=200 and not any(c in v for c in '\r\n\0') for v in [self.instance_id,self.enterprise_id,self.client_id,self.client_secret]):raise CRMUnavailable('OKKI_CONFIGURATION_INVALID')
        if not self.actor_ids or any(type(i) is not int or i<=0 for i in self.actor_ids) or self.test_enterprise_confirmed is not True:raise CRMUnavailable('OKKI_AUTHORIZED_TEST_PROFILE_REQUIRED')
    @property
    def cache_key(self):return sha256(json.dumps([self.instance_id,self.enterprise_id,self.client_id,sha256(self.client_secret.encode()).hexdigest(),OFFICIAL_HOST,'company']).encode()).hexdigest()
    def authorize(self,instance_id,actor_id):
        if instance_id!=self.instance_id or type(actor_id) is not int or actor_id not in self.actor_ids:raise CRMUnavailable('OKKI_ENTERPRISE_FORBIDDEN')


def save_okki_profile(path,profile):
    from integrations.accio.credentials import _crypt
    from dataclasses import asdict
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    payload={'schema':'orderflow.okki.v1',**asdict(profile)}
    temporary=path.with_suffix('.tmp');temporary.write_bytes(_crypt(json.dumps(payload).encode(),True));temporary.replace(path)


def read_okki_profile(path):
    from integrations.accio.credentials import _crypt
    try:
        path=Path(path)
        if not path.is_file() or path.stat().st_size>16384:raise ValueError()
        value=json.loads(_crypt(path.read_bytes(),False))
        if value.pop('schema')!='orderflow.okki.v1':raise ValueError()
        value['actor_ids']=tuple(value['actor_ids']);return OKKIProfile(**value)
    except CRMUnavailable:raise
    except Exception:raise CRMUnavailable('OKKI_CONFIGURATION_UNAVAILABLE') from None


class OKKIConnector:
    def __init__(self,*,client_factory=None,host=OFFICIAL_HOST,receipt=None,total_seconds=15.0):
        # Test-only dependency injection may point at loopback; HTTP callers never choose URLs.
        from urllib.parse import urlsplit
        parsed=urlsplit(host)
        if host!=OFFICIAL_HOST and not (client_factory and parsed.scheme=='http' and parsed.hostname in {'127.0.0.1','localhost'} and not parsed.username and not parsed.password and parsed.path in {'','/'} and not parsed.query and not parsed.fragment):raise CRMUnavailable('OKKI_HOST_NOT_ALLOWED')
        if type(total_seconds) not in (int,float) or not math.isfinite(total_seconds) or not 0<total_seconds<=30:raise ValueError('invalid total budget')
        self.factory=client_factory or httpx.Client;self.host=host.rstrip('/');self.receipt=receipt;self.total=total_seconds
        self._cache={};self._first_seen={};self._lock=RLock()

    def _remaining(self,deadline):
        remaining=deadline-monotonic()
        if remaining<=0:raise CRMUnavailable('CRM_TIMEOUT')
        return remaining

    def _http(self,client,method,path,deadline,*,params=None,body=None,token=None,receipt=None):
        for attempt in range(3 if method=='GET' else 1):
            left=self._remaining(deadline)
            started=monotonic()
            if receipt:receipt({'event':'request_start','method':method,'path':path})
            try:
                with client.stream(method,self.host+path,params=params,json=body,
                    headers={'Accept':'application/json',**({'Authorization':token} if token else {})},
                    timeout=httpx.Timeout(connect=min(3,left),read=min(5,left),write=min(3,left),pool=min(3,left))) as response:
                    data=bytearray()
                    for chunk in response.iter_bytes():
                        data.extend(chunk);self._remaining(deadline)
                        if len(data)>MAX_BYTES:raise CRMUnavailable('CRM_RESPONSE_LIMIT')
                    status=response.status_code;retry=response.headers.get('Retry-After','0')
            except (httpx.TimeoutException,httpx.TransportError):
                if receipt:receipt({'event':'response','method':method,'path':path,'http_status':None,'error':'TRANSPORT','elapsed_ms':round((monotonic()-started)*1000)})
                if method=='GET' and attempt<2:continue
                raise CRMUnavailable('CRM_TIMEOUT' if method=='GET' else 'OKKI_AUTH_RESULT_UNKNOWN') from None
            if receipt:receipt({'event':'response','method':method,'path':path,'http_status':status,'elapsed_ms':round((monotonic()-started)*1000)})
            if status==401:raise CRMUnavailable('OKKI_TOKEN_REJECTED')
            if status==403:raise CRMUnavailable('OKKI_SCOPE_OR_API_ACCESS_DENIED')
            if status==429 or 500<=status<=599:
                if method=='POST' or attempt==2:raise CRMUnavailable('CRM_RATE_LIMITED' if status==429 else 'CRM_UPSTREAM_ERROR')
                from email.utils import parsedate_to_datetime
                try:delay=float(retry)
                except ValueError:
                    try:delay=max(0,(parsedate_to_datetime(retry)-datetime.now(timezone.utc)).total_seconds())
                    except Exception:raise CRMUnavailable('CRM_RETRY_AFTER_INVALID') from None
                delay=max(.05,delay)
                if not math.isfinite(delay) or delay>=self._remaining(deadline):raise CRMUnavailable('CRM_RATE_LIMITED' if status==429 else 'CRM_UPSTREAM_ERROR')
                sleep(delay);continue
            if status!=200:raise CRMUnavailable('CRM_UPSTREAM_ERROR')
            try:return json.loads(data)
            except (ValueError,UnicodeError):raise CRMUnavailable('CRM_INVALID_RESPONSE') from None

    def _token(self,client,profile,deadline,*,force=False,receipt=None):
        key=profile.cache_key;now=monotonic();entry=self._cache.get(key)
        if entry and not force and entry['cache_until']>now:return entry['token']
        payload=self._http(client,'POST','/v1/oauth2/access_token',deadline,body={
            'grant_type':'client_credentials','client_id':profile.client_id,'client_secret':profile.client_secret,'scope':'company'},receipt=receipt)
        token=payload.get('access_token') if isinstance(payload,dict) else None
        if type(token) is not str or not token or len(token)>16384 or any(c in token for c in '\r\n'):raise CRMUnavailable('OKKI_AUTHENTICATION_FAILED')
        if payload.get('token_type','Bearer')!='Bearer':raise CRMUnavailable('CRM_INVALID_RESPONSE')
        ttl=payload.get('expires_in')
        if ttl is not None and (type(ttl) is not int or ttl<=0):raise CRMUnavailable('CRM_INVALID_RESPONSE')
        # Cache freshness is NOT a claim of remote token validity. Same token never extends its first cache deadline.
        token_key=(key,sha256(token.encode()).hexdigest())
        cache_until=self._first_seen.setdefault(token_key,now+min(ttl if ttl else 300,300))
        self._cache[key]={'token':token,'cache_until':cache_until,'expiry_supplied':ttl is not None}
        return token

    @contextmanager
    def _budget_lock(self,deadline):
        if not self._lock.acquire(timeout=self._remaining(deadline)):raise CRMUnavailable('CRM_TIMEOUT')
        try:yield
        finally:self._lock.release()

    def customers(self,profile,instance_id,actor_id,arguments,*,receipt=None):
        profile.authorize(instance_id,actor_id);query=OKKIQuery.model_validate(arguments)
        deadline=monotonic()+self.total;records=[];seen=set();requests=0;pages=0;renewed=False
        def audit(value):
            nonlocal requests
            if value['event']=='request_start':requests+=1
            if receipt:receipt(value)
            if self.receipt:self.receipt(value)
        with self._budget_lock(deadline),self.factory(trust_env=False,follow_redirects=False) as client:
            token=self._token(client,profile,deadline,receipt=audit)
            for page in range(1,query.max_pages+1):
                while True:
                    try:
                        payload=self._http(client,'GET','/v1/company/list',deadline,params={'count':query.count,'start_index':page,'removed':'0'},token=token,receipt=audit)
                        if not isinstance(payload,dict) or type(payload.get('code')) is not int:raise CRMUnavailable('CRM_INVALID_RESPONSE')
                        if payload['code']!=200:
                            # Only explicit documented token rejection permits one reacquire, not arbitrary business failures.
                            raise CRMUnavailable('OKKI_TOKEN_REJECTED' if payload['code']==401 else 'OKKI_BUSINESS_ERROR')
                        break
                    except CRMUnavailable as error:
                        if str(error)!='OKKI_TOKEN_REJECTED' or renewed:raise
                        self._cache.pop(profile.cache_key,None)
                        renewed=True;token=self._token(client,profile,deadline,force=True,receipt=audit)
                data=payload.get('data')
                if not isinstance(data,dict) or not isinstance(data.get('list'),list) or any(type(data.get(k)) is not int or data[k]<0 for k in ['count','totalItem']):raise CRMUnavailable('CRM_INVALID_RESPONSE')
                rows=data['list']
                if len(rows)>query.count:raise CRMUnavailable('CRM_RESPONSE_LIMIT')
                pages+=1
                for row in rows:
                    if not isinstance(row,dict) or type(row.get('company_id')) is not int or row['company_id']<=0 or type(row.get('name')) is not str or not row['name'].strip() or len(row['name'])>500:raise CRMUnavailable('CRM_INVALID_RESPONSE')
                    if row['company_id'] in seen:raise CRMUnavailable('CRM_PAGINATION_LOOP')
                    seen.add(row['company_id']);records.append({'id':str(row['company_id']),'name':row['name']})
                if receipt:receipt({'event':'business_result','path':'/v1/company/list','business_code':200,'row_count':len(rows)})
                if len(rows)<query.count:break
        return {'source':OFFICIAL_HOST+'/v1/company/list','obtained_at':datetime.now(timezone.utc).isoformat(),
            'enterprise_ref':sha256(profile.enterprise_id.encode()).hexdigest()[:12],
            'field_mapping':{'id':'company_id','name':'name'},'items':records,'page_count':pages,'http_requests':requests,
            'bounded':True,'truncated_possible':pages==query.max_pages and len(rows)==query.count}


_connector=OKKIConnector()

def configured_customers(actor_id,arguments):
    path=os.getenv('ORDERFLOW_OKKI_PROFILE');instance=os.getenv('ORDERFLOW_INSTANCE_ID')
    if not path or not instance:raise CRMUnavailable('OKKI_CONFIGURATION_UNAVAILABLE')
    return _connector.customers(read_okki_profile(path),instance,actor_id,arguments)


def build_okki_router(get_current_user):
    from fastapi import APIRouter,Depends,HTTPException
    router=APIRouter()
    @router.post('/integrations/okki/customers/query')
    def query_customers(data:OKKIQuery,current_user=Depends(get_current_user)):
        try:return configured_customers(current_user.id,data.model_dump())
        except CRMUnavailable as error:
            code=str(error)
            raise HTTPException(status_code=403 if code=='OKKI_ENTERPRISE_FORBIDDEN' else 503,detail={'error_code':code,'message':'OKKI只读查询未完成，请核对授权配置或服务状态。'}) from None
    return router
