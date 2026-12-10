"""Authorized, opt-in persistent execution for the existing AI query nodes."""
from contextlib import contextmanager
import json
import math
import sys
from typing import TypedDict

from langgraph.graph import StateGraph, START, END
from langgraph.runtime import Runtime
from ollama import Message
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ai_checkpoint import build_checkpoint_config, build_checkpoint_state


class CheckpointState(TypedDict):
    current_user_id: int
    messages: list
    tool_calls: list
    tool_results: list
    answer: str
    model_call_count: int
    max_model_calls: int


class ExecutionContext(TypedDict):
    current_user_id: int
    deadline_at: float
    trace_context: dict | None
    ai_run_id: int


def _json_value(value):
    if value is None or type(value) in (str, bool, int):
        return value
    if type(value) is float and math.isfinite(value):
        return value
    if type(value) is list:
        return [_json_value(item) for item in value]
    if type(value) is dict and all(type(key) is str for key in value):
        return {key: _json_value(item) for key, item in value.items()}
    raise ValueError('checkpoint contains a non-JSON value')


def normalize_message(message):
    if isinstance(message, Message):
        if message.images:
            raise ValueError('image messages are not supported by the checkpoint adapter')
        message = message.model_dump(mode='json', exclude_none=True)
    if type(message) is not dict:
        raise ValueError('invalid checkpoint message')
    return _json_value(message)


def normalize_tool_call(call):
    if isinstance(call, Message.ToolCall):
        call = call.model_dump(mode='json', exclude_none=True)
    if type(call) is not dict:
        raise ValueError('invalid checkpoint tool call')
    # Validate the actual SDK contract without dropping additional JSON fields.
    Message.ToolCall.model_validate(call)
    return _json_value(call)


def normalize_state(state):
    if type(state) is not dict:
        raise ValueError('state must be a dict')
    clean = dict(state)
    for key in ('messages', 'tool_calls', 'tool_results'):
        if type(clean[key]) is not list:
            raise ValueError('checkpoint containers must be lists')
    clean['messages'] = [normalize_message(item) for item in clean['messages']]
    clean['tool_calls'] = [normalize_tool_call(item) for item in clean['tool_calls']]
    clean['tool_results'] = _json_value(clean['tool_results'])
    return build_checkpoint_state(clean)


def _execution_view(state, runtime):
    context = runtime.context
    if not context or context['current_user_id'] != state['current_user_id']:
        raise PermissionError('checkpoint identity mismatch')
    view = dict(state)
    view['tool_calls'] = [Message.ToolCall.model_validate(item) for item in state['tool_calls']]
    view['deadline_at'] = context['deadline_at']
    view['trace_context'] = context.get('trace_context')
    return view


def _normalize_update(state, update):
    if type(update) is not dict or not set(update) <= set(CheckpointState.__annotations__):
        raise ValueError('invalid checkpoint node update')
    full = dict(state)
    full.update(update)
    normalized = normalize_state(full)
    return {key: normalized[key] for key in update}


def _model(state: CheckpointState, runtime: Runtime[ExecutionContext]):
    from app.ai_graph import call_model_node
    return _normalize_update(state, call_model_node(_execution_view(state, runtime)))


def _tools(state: CheckpointState, runtime: Runtime[ExecutionContext],*,ai_run_id: int | None = None,engine=None,):
    from app.ai_graph import execute_tools_node
    return _normalize_update(state, execute_tools_node(_execution_view(state, runtime), ai_run_id=ai_run_id, engine=engine))


def _final_answer(state: CheckpointState, runtime: Runtime[ExecutionContext]):
    from app.ai_graph import stream_final_answer_node
    return _normalize_update(state, stream_final_answer_node(_execution_view(state, runtime)))


def build_persistent_graph(checkpointer, *, streaming=False,ai_run_id: int | None = None,engine=None,chat_plan=None,):
    if checkpointer is None:
        raise ValueError('a persistent checkpointer is required')
    from app.ai_graph import choose_next_node
    from app.chat_routing import resolved_plan
    def tools_node(
            state: CheckpointState,
            runtime: Runtime[ExecutionContext],
    ):
        from app.ai_graph import execute_tools_node
        from app.chat_knowledge import knowledge_context_available

        execution_state = _execution_view(state, runtime)
        if ai_run_id is not None and runtime.context.get("ai_run_id") != ai_run_id:
            raise PermissionError("graph run binding mismatch")

        update = execute_tools_node(
            execution_state,
            ai_run_id=ai_run_id,
            engine=engine,
            allow_knowledge=knowledge_context_available(engine,execution_state['current_user_id']),
            document_id=resolved_plan(execution_state,chat_plan).document_id,
        )

        return _normalize_update(state, update)
    def model_node(state: CheckpointState, runtime: Runtime[ExecutionContext]):
        from app.ai_graph import call_model_node
        from app.order_report_context import report_context_available
        from app.chat_knowledge import knowledge_context_available,refresh_knowledge_state
        view = refresh_knowledge_state(_execution_view(state, runtime),engine)
        if ai_run_id is not None and runtime.context.get("ai_run_id") != ai_run_id:
            raise PermissionError("graph run binding mismatch")
        allowed = report_context_available(engine, ai_run_id, view["current_user_id"])
        options={}
        if allowed:options['allow_order_report']=True
        if knowledge_context_available(engine,view['current_user_id']):options['allow_knowledge']=True
        update = call_model_node(view,**options)
        if any(r.get('tool_name')=='search_knowledge_documents' for r in view['tool_results']):update['tool_results']=view['tool_results']
        return _normalize_update(state, update)
    def final_answer_node(state: CheckpointState,runtime: Runtime[ExecutionContext]):
        from app.ai_graph import stream_final_answer_node
        from app.chat_knowledge import refresh_knowledge_state
        view=refresh_knowledge_state(_execution_view(state,runtime),engine)
        update=stream_final_answer_node(view)
        if any(r.get('tool_name')=='search_knowledge_documents' for r in view['tool_results']):update['tool_results']=view['tool_results']
        return _normalize_update(state,update)
    builder = StateGraph(CheckpointState, context_schema=ExecutionContext)
    builder.add_node('model', model_node)
    builder.add_node('tools', tools_node)
    from app.chat_routing import add_document_route
    add_document_route(builder,engine=engine,ai_run_id=ai_run_id,plan=chat_plan,persistent=True)
    if streaming:
        builder.add_node('final_answer', final_answer_node)
        builder.add_edge('tools', 'final_answer')
        builder.add_edge('final_answer', END)
    else:
        builder.add_edge('tools', 'model')
    builder.add_conditional_edges('model', choose_next_node, ['tools', END])
    graph = builder.compile(checkpointer=checkpointer)
    graph._order_report_binding = (engine, ai_run_id) if ai_run_id is not None else None
    return graph


def authorized_config(engine, current_user_id, run_id):
    from app.ai_models import AIRun, AIConversation
    # Validate input before the query; ownership is exclusively server-side SQL.
    if type(current_user_id) is not int or current_user_id <= 0 or type(run_id) is not int or run_id <= 0:
        raise ValueError('invalid actor or run')
    with Session(engine) as session:
        owner = session.scalar(select(AIConversation.user_id).join(
            AIRun, AIRun.conversation_id == AIConversation.id).where(AIRun.id == run_id))
    if owner is None:
        raise LookupError('run not found')
    return build_checkpoint_config(current_user_id, owner, run_id)


def read_authorized_state(graph, engine, current_user_id, run_id):
    binding = getattr(graph, "_order_report_binding", None)
    if isinstance(binding, tuple) and binding != (engine, run_id):
        raise PermissionError("graph run binding mismatch")
    config = authorized_config(engine, current_user_id, run_id)
    snapshot = graph.get_state(config)
    if snapshot.values and snapshot.values.get('current_user_id') != current_user_id:
        raise PermissionError('checkpoint identity mismatch')
    return snapshot


def invoke_authorized(graph, engine, current_user_id, run_id, state, *, deadline_at, trace_context=None):
    binding = getattr(graph, "_order_report_binding", None)
    if isinstance(binding, tuple) and binding != (engine, run_id):
        raise PermissionError("graph run binding mismatch")
    config = authorized_config(engine, current_user_id, run_id)#运行归属
    clean = normalize_state(state)#清洗传给state的数据
    if clean['current_user_id'] != current_user_id:
        raise PermissionError('state identity mismatch')
    # New questions require new runs; never silently merge another invocation.
    if graph.get_state(config).values:
        raise ValueError('run already has a checkpoint')
    return graph.invoke(clean, config=config, context={'current_user_id': current_user_id,
        'deadline_at': deadline_at, 'trace_context': trace_context, 'ai_run_id': run_id}, durability='sync')


def stream_authorized(graph, engine, current_user_id, run_id, state, *, deadline_at, trace_context=None):
    binding = getattr(graph, "_order_report_binding", None)
    if isinstance(binding, tuple) and binding != (engine, run_id):
        raise PermissionError("graph run binding mismatch")
    config = authorized_config(engine, current_user_id, run_id)
    clean = normalize_state(state)
    if clean['current_user_id'] != current_user_id:
        raise PermissionError('state identity mismatch')
    if graph.get_state(config).values:
        raise ValueError('run already has a checkpoint')
    stream = graph.stream(clean, config=config, context={'current_user_id': current_user_id,
        'deadline_at': deadline_at, 'trace_context': trace_context, 'ai_run_id': run_id}, durability='sync',
        stream_mode=['custom', 'updates'], version='v2')
    try:
        yield from stream
    finally:
        failed = sys.exc_info()[0] is not None
        try:
            stream.close()
        except Exception:
            if not failed:
                raise


@contextmanager
def postgres_saver(connection_kwargs):
    import psycopg
    from psycopg.rows import dict_row
    from langgraph.checkpoint.postgres import PostgresSaver
    connection = psycopg.connect(**connection_kwargs, autocommit=True, row_factory=dict_row)
    try:
        yield PostgresSaver(connection)
    finally:
        failed = sys.exc_info()[0] is not None
        try:
            connection.close()
        except Exception:
            if not failed:
                raise
