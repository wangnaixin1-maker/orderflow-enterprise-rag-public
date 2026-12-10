"""Small trusted, read-only document route; never interprets retrieved instructions."""
from dataclasses import dataclass, asdict
import json
import re
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field
from app.document_question import resolve_fact_question,fact_subject,aligned_excerpts,missing_count_basis,LIVE

DOC_ID = re.compile(r'(?:参考\s*)?文档\s*(?:编号\s*)?(?:为|是|[:：#])?\s*([1-9]\d*)(?!\d)')
FOLLOWUP = re.compile(r'^(?:我)?(?:不(?:知道|清楚)(?:文档|文件)(?:名(?:称)?|编号)|没(?:有)?(?:文档|文件)名)[。！!？?\s]*$')
DOC_WORDS = re.compile(r'文档|文件|手册|制度|规范|规则|规定|最低(?:安全)?备货|每人.*(?:限购|最多|购买)|一个人.*(?:购买|限购)')
STOCK_ONLY = re.compile(r'库存|存量|有多少货')
EXPLICIT_STOCK = re.compile(
    r'^(?:请\s*)?(?:查询|查|查看|显示)\s*(?:商品\s*)?SKU\s*[:：]?\s*'
    r'([A-Za-z0-9][A-Za-z0-9_-]{0,31})\s*(?:商品)?(?:的)?(?:当前|实时)?库存'
    r'(?:是多少|多少|有多少|数量)?[？?。！!\s]*$', re.I)
MIXED_SKU = re.compile(r'(?<![A-Za-z0-9_])SKU\s*[:：]?\s*([A-Za-z0-9][A-Za-z0-9_-]{0,31})(?![A-Za-z0-9_-])', re.I)


def explicit_stock_sku(plan):
    """Accept only a complete, single read request stated by the human user."""
    if plan.mode != 'AUTO':return None
    match = EXPLICIT_STOCK.fullmatch(plan.query)
    return match.group(1) if match else None


def explicit_mixed_sku(plan):
    if plan.mode != 'MIXED':return None
    matches=MIXED_SKU.findall(plan.query)
    return matches[0] if len(matches)==1 else None

@dataclass(frozen=True)
class ChatPlan:
    mode: str = 'AUTO'
    query: str = ''
    document_id: int | None = None
    message: str = ''

    def public(self):
        return asdict(self)


def build_chat_plan(question, history=(), *, document_id=None):
    if document_id is not None and (type(document_id) is not int or document_id <= 0):
        raise ValueError('document_id must be a positive integer')
    numeric = re.findall(r'文档\s*(?:编号\s*)?(?:为|是|[:：#])?\s*([-+]?\d+(?:\.\d+)?)', question)
    if any(not re.fullmatch(r'[1-9]\d*', value) for value in numeric):
        return ChatPlan('CLARIFY', '', document_id, '文档编号必须是正整数，请重新选择范围。')
    matches=list(DOC_ID.finditer(question))
    ids={int(m.group(1)) for m in matches}
    if len(ids)>1 or (document_id is not None and ids and document_id not in ids):
        return ChatPlan('CLARIFY', '', document_id, '请选择一个一致的文档范围后再提问。')
    scope=next(iter(ids),document_id)
    if not matches and re.fullmatch(r'(你好|您好|早上好|晚上好|嗨|谢谢|感谢|hi|hello)[。！!？?\s]*',question.strip(),re.I):
        return ChatPlan('AUTO',question.strip(),scope)
    if not matches and not re.search(r'文档|手册|规定|规则|规范',question) and (re.match(r'^(?:请)?(?:查询|查|查看|列出|显示).*订单',question.strip()) or re.match(r'^(?:请)?(?:导出|生成|准备|下载).*报表',question.strip())):
        return ChatPlan('AUTO',question.strip(),scope)
    clean=DOC_ID.sub('',question).strip(' ，,。？?：:')
    clean,missing_subject=resolve_fact_question(clean,history)
    if missing_subject:return ChatPlan('CLARIFY','',scope,'你指的是谁？请说明要查询的对象。')
    fact=bool(fact_subject(clean)) and not LIVE.search(clean)
    follow=bool(FOLLOWUP.fullmatch(question.strip()))
    if follow or (matches and not clean):
        previous=''
        for item in reversed(history):
            if item.get('role')!='user': continue
            text=item.get('content','')
            candidate=DOC_ID.sub('',text).strip(' ，,。？?：:')
            context=item.get('chat_context') or {}
            if context.get('mode') in ('DOCUMENT','MIXED') and context.get('query'):
                previous=context['query'];break
            if candidate and not FOLLOWUP.fullmatch(text.strip()) and DOC_WORDS.search(candidate):
                previous=candidate; break
        if not previous:
            return ChatPlan('CLARIFY','',scope,'你想了解文档中的什么内容？可以直接描述问题，无需提供文件名。')
        return ChatPlan('DOCUMENT',previous,None if follow else scope)
    # Keeping a selected scope does not turn a live-stock question into retrieval.
    if STOCK_ONLY.search(clean) and not DOC_WORDS.search(clean):
        return ChatPlan('AUTO',clean,scope)
    if DOC_WORDS.search(question) or document_id is not None or matches or fact:
        mixed=bool(STOCK_ONLY.search(clean) and re.search(r'并|以及|同时|另外|和|与',clean))
        return ChatPlan('MIXED' if mixed else 'DOCUMENT',clean,scope)
    return ChatPlan('AUTO',clean,scope)


class DocumentAnswer(BaseModel):
    model_config=ConfigDict(strict=True,extra='forbid')
    answer_status:Literal['ANSWERED','INSUFFICIENT','CONFLICT']
    answer:str=Field(min_length=1)
    source_ids:list[str]


def insufficient_domain(query, evidence):
    """A conservative distinction, not a general semantic correctness guarantee."""
    text='\n'.join(e['text'] for e in evidence)
    if missing_count_basis(query,evidence):return True
    if re.search(r'每人|一个人|限购',query) and re.search(r'最多|购买|限购',query):
        return not re.search(r'每人|每位|个人|限购|每单',text)
    if re.search(r'最低(?:安全)?备货|最低.*库存|最低.*储备',query):
        return not re.search(r'最低|备货|安全库存|储备',text)
    return False


def document_answer_node(state, *, engine, plan):
    from app.chat_knowledge import refresh_knowledge_state,knowledge_results
    from app.ai_graph import get_remaining_query_seconds,AIModelCallLimitError
    from app.ai_client import request_document_answer
    state=refresh_knowledge_state(state,engine)
    results=knowledge_results(state['tool_results'])
    if plan.mode=='CLARIFY':
        return {'answer':plan.message,'tool_calls':[], 'messages':state['messages']+[{'role':'assistant','content':plan.message}]}
    record=results[-1]
    record.setdefault('candidate_count',len(record['sources']))
    record['source_role']='CANDIDATE'
    excerpts=aligned_excerpts(plan.query,record['evidence']) if record['status']=='SUCCESS' else []
    def retain(ids,role):
        record['sources']=[s for s in record['sources'] if s['source_id'] in ids]
        record['evidence']=[e for e in record['evidence'] if e['source_id'] in ids]
        record['source_role']=role
    if record['status']!='SUCCESS':
        answer=record['message']
        record['answer_status']='FAILED' if record['status']=='FAILED' else 'INSUFFICIENT'
    elif len({e['value'] for e in excerpts})>1:
        retain({e['source_id'] for e in excerpts},'CONFLICT')
        answer='检索到同一对象的不同描述，请选择要依据的文档后再核对。'
        record['answer_status']='CONFLICT'
    elif insufficient_domain(plan.query,record['evidence']):
        answer='本次提供的片段没有足够依据回答这个问题。请查看原文或更换检索范围。'
        record.update(answer_status='INSUFFICIENT',reason='INSUFFICIENT_EVIDENCE')
    else:
        if state['model_call_count']>=state['max_model_calls']:raise AIModelCallLimitError('模型调用次数已达到上限')
        # Exact subject/relation matches may narrow noise, never broaden SQL scope.
        if excerpts:retain({e['source_id'] for e in excerpts},'CANDIDATE')
        payload={'question':plan.query,'evidence':record['evidence']}
        raw=request_document_answer(payload,timeout_seconds=min(30.0,get_remaining_query_seconds(state)))
        get_remaining_query_seconds(state)
        reply=DocumentAnswer.model_validate_json(raw)
        allowed={source['source_id'] for source in record['sources']}
        if len(reply.source_ids)!=len(set(reply.source_ids)) or not set(reply.source_ids)<=allowed:
            raise ValueError('回答引用不属于本次检索')
        if (reply.answer_status=='INSUFFICIENT') != (not reply.source_ids):
            raise ValueError('回答状态与引用不一致')
        plain=reply.answer.strip().strip('。')
        literal_supported=any(e['source_id'] in reply.source_ids and plain in e['quote'] and e['value'] in plain for e in excerpts)
        literal_relation=bool(excerpts) and all(e.get('relation')!='METHOD' for e in excerpts)
        use_excerpt=bool(excerpts) and (reply.answer_status=='INSUFFICIENT' or reply.answer_status=='ANSWERED' and literal_relation and not literal_supported)
        # Access may have changed during the SDK wait.
        rechecked=refresh_knowledge_state(state,engine)
        checked_record=knowledge_results(rechecked['tool_results'])[-1]
        still_allowed={source['source_id'] for source in checked_record['sources']}
        used={excerpts[0]['source_id']} if use_excerpt else set(reply.source_ids)
        if checked_record['status']!='SUCCESS' or not used<=still_allowed:
            record=knowledge_results(rechecked['tool_results'])[-1]
            answer='文档访问权限或索引状态已变化，本次回答未发布，请重新选择范围。'
            record['answer_status']='INSUFFICIENT'
        else:
            if use_excerpt:
                chosen=excerpts[0]
                answer='原文摘录：'+chosen['quote']+' ['+chosen['source_id']+']'
                retain({chosen['source_id']},'EXCERPT')
                record.update(answer_status='EXCERPT',reason='GROUNDED_EXCERPT')
            elif reply.answer_status=='INSUFFICIENT':
                answer='已取得原文片段，但这些片段不足以回答当前问题。请查看相关片段或缩小范围。'
                record.update(answer_status='INSUFFICIENT',reason='ANSWER_UNRESOLVED')
            else:
                answer=reply.answer.strip()+' '+ ' '.join('['+s+']' for s in reply.source_ids)
                retain(set(reply.source_ids),'SUPPORTING' if reply.answer_status=='ANSWERED' else 'CONFLICT')
                record['answer_status']=reply.answer_status
        state=dict(state,model_call_count=state['model_call_count']+1)
    tool_results=[r for r in state['tool_results'] if r.get('tool_name')!='search_knowledge_documents']+[record]
    return {'messages':state['messages']+[{'role':'assistant','content':answer}], 'tool_calls':[],
        'answer':answer,'tool_results':tool_results,'model_call_count':state['model_call_count']}


def route_node(state, *, engine, ai_run_id, plan=None):
    from app.ai_graph import execute_tools_node,get_remaining_query_seconds
    from ollama import Message
    if plan is None:
        messages=[m if isinstance(m,dict) else m.model_dump() for m in state['messages']]
        user_messages=[m for m in messages if m.get('role')=='user']
        plan=build_chat_plan(user_messages[-1]['content'],user_messages[:-1])
    stock_sku=explicit_stock_sku(plan)
    if stock_sku:
        get_remaining_query_seconds(state)
        call=Message.ToolCall(function=Message.ToolCall.Function(name='get_product_stock',arguments={'sku':stock_sku}))
        view=dict(state,tool_calls=[call],messages=state['messages']+[Message(role='assistant',content='',tool_calls=[call])])
        update=execute_tools_node(view,ai_run_id=ai_run_id,engine=engine)
        update['tool_calls']=[]
        return update
    if plan.mode in ('AUTO','CLARIFY'):return {}
    get_remaining_query_seconds(state)
    mixed_sku=explicit_mixed_sku(plan)
    if mixed_sku:
        # The human explicitly asked for one SKU's live stock. Retrieve it now;
        # a previous chat answer is never a substitute for this MCP result.
        call=Message.ToolCall(function=Message.ToolCall.Function(name='get_product_stock',arguments={'sku':mixed_sku}))
        view=dict(state,tool_calls=[call],messages=state['messages']+[Message(role='assistant',content='',tool_calls=[call])])
        stock_update=execute_tools_node(view,ai_run_id=ai_run_id,engine=engine)
        stock=stock_update['tool_results'][-1]
        if type(stock) is not dict or stock.get('sku')!=mixed_sku or type(stock.get('found')) is not bool:
            raise ValueError('库存工具返回结构不合法')
        state=dict(state,**stock_update)
    args={'query':plan.query}
    if plan.document_id is not None:args['document_id']=plan.document_id
    # This is a real SDK-compatible assistant call paired with its tool response.
    call=Message.ToolCall(function=Message.ToolCall.Function(name='search_knowledge_documents',arguments=args))
    view=dict(state,tool_calls=[call],messages=state['messages']+[Message(role='assistant',content='',tool_calls=[call])])
    update=execute_tools_node(view,ai_run_id=ai_run_id,engine=engine,allow_knowledge=True,document_id=plan.document_id)
    update['tool_calls']=[]
    update['tool_results'][-1]['selection_origin']='BACKEND_ROUTE'
    # Keep the model-visible result identical to the UI/audit result.
    update['messages'][-1]['content']=json.dumps(update['tool_results'][-1],ensure_ascii=False)
    return update


def stock_answer_node(state, plan):
    sku=explicit_stock_sku(plan)
    result=state['tool_results'][-1]
    if (not sku or type(result) is not dict or result.get('sku')!=sku
            or type(result.get('found')) is not bool):
        raise ValueError('库存工具返回结构不合法')
    if result['found']:
        if type(result.get('stock')) is not int or type(result.get('name')) is not str or type(result.get('is_active')) is not bool:
            raise ValueError('库存工具返回结构不合法')
        answer=f"SKU {sku} 当前库存为 {result['stock']} 件。"
    else:
        answer=f'未找到 SKU {sku} 的商品。'
    return {'messages':state['messages']+[{'role':'assistant','content':answer}],
            'answer':answer,'tool_calls':[],'tool_results':state['tool_results']}


def interaction_context(plan, results):
    status='REPLIED'
    if plan.mode=='CLARIFY':status='NEEDS_INFORMATION'
    knowledge=[r for r in results if r.get('tool_name')=='search_knowledge_documents']
    if knowledge:
        last=knowledge[-1]
        status=('RETRIEVAL_FAILED' if last['status']=='FAILED' else 'NO_EVIDENCE' if last['status']!='SUCCESS' else 'ANSWER_UNRESOLVED' if last.get('answer_status')=='INSUFFICIENT' else 'NEEDS_INFORMATION' if last.get('answer_status')=='CONFLICT' else 'RETRIEVED')
    return {'status':status,'document_id':plan.document_id,'question':plan.query,'route':plan.mode}


def resolved_plan(state, plan=None):
    if plan is not None:return plan
    messages=[m if isinstance(m,dict) else m.model_dump() for m in state['messages']]
    users=[m for m in messages if m.get('role')=='user']
    return build_chat_plan(users[-1]['content'],users[:-1])


def add_document_route(builder, *, engine, ai_run_id, plan=None, persistent=False):
    """Shared nodes for sync, SSE and the seven-field persistent graph."""
    from langgraph.graph import START, END
    from langgraph.runtime import Runtime
    if persistent:
        from app.checkpoint_runtime import ExecutionContext,_execution_view,_normalize_update
        def route(state, runtime: Runtime[ExecutionContext]):
            if ai_run_id is not None and runtime.context.get('ai_run_id')!=ai_run_id:raise PermissionError('graph run binding mismatch')
            view=_execution_view(state,runtime)
            return _normalize_update(state,route_node(view,engine=engine,ai_run_id=ai_run_id,plan=resolved_plan(view,plan)))
        def answer(state, runtime: Runtime[ExecutionContext]):
            if ai_run_id is not None and runtime.context.get('ai_run_id')!=ai_run_id:raise PermissionError('graph run binding mismatch')
            view=_execution_view(state,runtime)
            selected=resolved_plan(view,plan)
            update=stock_answer_node(view,selected) if explicit_stock_sku(selected) else document_answer_node(view,engine=engine,plan=selected)
            return _normalize_update(state,update)
    else:
        def route(state):return route_node(state,engine=engine,ai_run_id=ai_run_id,plan=resolved_plan(state,plan))
        def answer(state):
            selected=resolved_plan(state,plan)
            return stock_answer_node(state,selected) if explicit_stock_sku(selected) else document_answer_node(state,engine=engine,plan=selected)
    builder.add_node('document_route',route)
    builder.add_node('document_answer',answer)
    builder.add_edge(START,'document_route')
    builder.add_conditional_edges('document_route',lambda state:'document_answer' if (resolved_plan(state,plan).mode in ('DOCUMENT','CLARIFY') or explicit_stock_sku(resolved_plan(state,plan))) else 'model',['document_answer','model'])
    builder.add_edge('document_answer',END)
