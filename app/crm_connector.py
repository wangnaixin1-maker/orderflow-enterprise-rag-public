"""Small read-only CRM contract. All destinations and credentials are server config."""
from datetime import datetime, timezone
import json
import os
from time import monotonic, sleep
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, StrictStr, ValidationError


class CRMUnavailable(ValueError):
    def __init__(self, code):
        self.code=code
        super().__init__(code)


class CustomerQuery(BaseModel):
    model_config=ConfigDict(strict=True,extra='forbid')
    query:str=Field(default='',max_length=80)
    max_pages:int=Field(default=3,ge=1,le=5)


class Customer(BaseModel):
    model_config=ConfigDict(strict=True,extra='forbid')
    id:StrictStr=Field(min_length=1,max_length=64)
    name:StrictStr=Field(min_length=1,max_length=120)


def query_crm_customers(query:CustomerQuery)->dict:
    base=os.getenv('ORDERFLOW_CRM_BASE_URL','')
    token=os.getenv('ORDERFLOW_CRM_TOKEN','')
    path=os.getenv('ORDERFLOW_CRM_CUSTOMERS_PATH','/customers')
    u=urlsplit(base)
    if not base or not token:raise CRMUnavailable('CRM_NOT_CONFIGURED')
    if u.scheme not in {'http','https'} or not u.hostname or u.username or u.password or u.query or u.fragment or u.path not in {'','/'}:
        raise CRMUnavailable('CRM_INVALID_CONFIG')
    if not path.startswith('/') or path.startswith('//') or any(c in path for c in '?#\\'):
        raise CRMUnavailable('CRM_INVALID_CONFIG')
    try:
        mapping=json.loads(os.getenv('ORDERFLOW_CRM_FIELD_MAPPING','{"id":"id","name":"name"}'))
        if type(mapping) is not dict or set(mapping)!={'id','name'} or any(type(v) is not str or not v or len(v)>64 for v in mapping.values()):raise ValueError()
        budget=float(os.getenv('ORDERFLOW_CRM_TOTAL_SECONDS','10'))
        if not .1<=budget<=30:raise ValueError()
    except (ValueError,TypeError):raise CRMUnavailable('CRM_INVALID_CONFIG') from None
    deadline=monotonic()+budget
    customers=[];page=1;requests=0;seen=set()
    with httpx.Client(trust_env=False,follow_redirects=False) as client:
        for _ in range(query.max_pages):
            for attempt in range(3):
                remaining=deadline-monotonic()
                if remaining<=0:raise CRMUnavailable('CRM_TIMEOUT')
                try:
                    requests+=1
                    # GET is the only method this connector exposes. No arbitrary next URL.
                    with client.stream('GET',base.rstrip('/')+path,params={'q':query.query,'page':page},
                        headers={'Authorization':'Bearer '+token,'Accept':'application/json'},
                        timeout=httpx.Timeout(min(2,remaining),connect=min(1,remaining))) as response:
                        body=bytearray()
                        for part in response.iter_bytes():
                            body.extend(part)
                            if len(body)>1024*1024:raise CRMUnavailable('CRM_RESPONSE_LIMIT')
                            if monotonic()>deadline:raise CRMUnavailable('CRM_TIMEOUT')
                        status=response.status_code
                        retry_after=response.headers.get('Retry-After','0')
                except (httpx.TimeoutException,httpx.NetworkError):
                    if attempt==2:raise CRMUnavailable('CRM_TIMEOUT') from None
                    continue
                if status in {401,403}:raise CRMUnavailable('CRM_AUTH_DENIED')
                if status==429 or 500<=status<=599:
                    if attempt==2:raise CRMUnavailable('CRM_RATE_LIMITED' if status==429 else 'CRM_UPSTREAM_ERROR')
                    try:delay=max(0,float(retry_after)) if status==429 else .1
                    except ValueError:raise CRMUnavailable('CRM_INVALID_RETRY_AFTER') from None
                    if delay>deadline-monotonic():raise CRMUnavailable('CRM_RETRY_BUDGET')
                    sleep(delay);continue
                if status!=200:raise CRMUnavailable('CRM_UPSTREAM_ERROR')
                break
            try:
                payload=json.loads(body)
                if type(payload) is not dict or set(payload)!={'items','next_page'}:raise ValueError()
                if type(payload['items']) is not list or len(payload['items'])>100:raise ValueError()
                for item in payload['items']:
                    if type(item) is not dict:raise ValueError()
                    customer=Customer.model_validate({key:item[value] for key,value in mapping.items()})
                    if customer.id in seen:raise ValueError()
                    seen.add(customer.id);customers.append(customer.model_dump())
                next_page=payload['next_page']
                if next_page is not None and (type(next_page) is not int or next_page!=page+1):raise ValueError()
            except (ValueError,TypeError,KeyError,ValidationError):raise CRMUnavailable('CRM_INVALID_RESPONSE') from None
            if next_page is None:break
            page=next_page
        else:
            if next_page is not None:raise CRMUnavailable('CRM_PAGE_LIMIT')
    return {'source':u.hostname,'obtained_at':datetime.now(timezone.utc).isoformat(),
            'field_mapping':mapping,'items':customers,'page_count':page,'http_requests':requests}


def build_crm_router(get_current_user):
    from fastapi import APIRouter,Depends,HTTPException
    router=APIRouter()
    @router.post('/integrations/crm/customers/query')
    def query(data:CustomerQuery,current_user=Depends(get_current_user)):
        if current_user.role!='admin':raise HTTPException(403,detail={'code':'CRM_FORBIDDEN'})
        try:return query_crm_customers(data)
        except CRMUnavailable as exc:
            raise HTTPException(503 if exc.code=='CRM_NOT_CONFIGURED' else 502,detail={'code':exc.code}) from None
    return router
