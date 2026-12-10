from app.chat_routing import resolved_plan
from typing import TypedDict, NotRequired

from langchain_core.outputs import generation
from sqlalchemy.testing.suite.test_reflection import metadata

from app.ai_client import request_inventory_tool
import json
from langgraph.graph import StateGraph, START, END
from sqlalchemy.orm import Session
from pydantic import ValidationError
from time import monotonic
import os
import re
import logging
import sys
from httpx import TimeoutException

from app.order_report_tools import build_order_report_tool_request_key
from app.order_report_context import report_context_available, report_tool_result

logger = logging.getLogger(__name__)
from langgraph.config import get_stream_writer
from app.ai_client import stream_model_answer
from app.observability import observe_operation
def call_mcp_tool_sync(
    tool_name: str, arguments: dict, timeout_seconds: float = 10.0,
    *, current_user_id: int,
) -> dict:
    # Import authentication and transport only when a tool is actually executed.
    from app.mcp_client import call_mcp_tool_sync as call

    return call(tool_name, arguments, timeout_seconds, current_user_id=current_user_id)

class AIQueryState(TypedDict):
    current_user_id: int
    messages: list
    tool_calls: list
    tool_results: list[dict]
    answer: str
    model_call_count: int
    max_model_calls: int
    deadline_at:float
    trace_context: NotRequired[dict | None]

# current_user_id	当前登录用户 ID，由后端填写
# messages	发给模型的消息列表
# tool_calls	模型提出的工具请求
# tool_results	后端执行工具得到的结果
# answer	回答文字



# StateGraph(AIQueryState)	创建使用这个状态结构的工作流草图
# builder.add_node("节点名", 函数)	注册节点，让框架知道这个节点执行哪个函数
# builder.add_edge(起点, 终点)	固定执行顺序
# builder.add_conditional_edges(起点, 选择函数, 可选去向)	根据选择函数的返回值决定下一步
# builder.compile()	把草图变成可以运行的工作流
from app.model_config import model_settings
from app.order_report_intents import ReportIntentConflict


class AIModelCallLimitError(RuntimeError):
    """模型调用次数已达到上限。"""

class AIQueryTimeoutError(TimeoutError):
    """本次 AI 查询的时间预算已用完。"""

def get_remaining_query_seconds(state: AIQueryState) -> float:
    """返回本次查询剩余的秒数；预算用完时抛出超时异常。"""
    seconds_time=state["deadline_at"]-monotonic()
    if seconds_time<=0:
        raise AIQueryTimeoutError("AI 查询已超时")
    else:
        return seconds_time


def _pending_report_answer(state):
    """Describe a trusted pending intent without asking a model to assert its state."""
    for result in reversed(state['tool_results']):
        if (type(result) is dict and result.get('tool_name')=='submit_order_report'
                and result.get('status')=='PENDING_CONFIRMATION' and result.get('report_run_id') is None
                and type(result.get('intent_id')) is int and result['intent_id']>0
                and result.get('requester_id')==state['current_user_id']):
            return '已准备报表导出意图，尚未提交报表。请在页面核对筛选范围后确认或拒绝。'
    return None


def _unfulfilled_report_request(state, response):
    if response.message.tool_calls:
        return False
    if any(type(item) is dict and item.get('tool_name')=='submit_order_report' for item in state['tool_results']):
        return False
    for message in reversed(state['messages']):
        role=message.get('role') if isinstance(message,dict) else getattr(message,'role',None)
        content=message.get('content','') if isinstance(message,dict) else getattr(message,'content','')
        if role=='user':
            return bool(isinstance(content,str) and re.match(r'^\s*(?:请)?(?:为我)?(?:准备|导出|生成|下载).*报表',content))
    return False


def call_model_node(state: AIQueryState,*,allow_order_report: bool = False,allow_knowledge: bool = False,) -> dict:
    """请求一次模型，返回消息、工具请求和回答文字的更新。"""
    if type(allow_order_report) is not bool:
        raise ValueError("allow_order_report 必须是布尔值")
    if type(allow_knowledge) is not bool:
        raise ValueError('allow_knowledge 必须是布尔值')
    pending_answer=_pending_report_answer(state)
    if pending_answer:
        get_remaining_query_seconds(state)
        return {'messages':state['messages']+[{'role':'assistant','content':pending_answer}],
                'tool_calls':[],'answer':pending_answer,'model_call_count':state['model_call_count']}
    logger.info("进入模型节点，已调用次数=%s", state["model_call_count"])

    if state["model_call_count"] >= state["max_model_calls"]:
        raise AIModelCallLimitError("模型调用次数已达到上限")
    else:
        remaining_seconds = get_remaining_query_seconds(state)
        generation = None

        # 只有开关为1时，才尝试创建模型观测
        if os.getenv("ORDERFLOW_OBSERVABILITY_ENABLED", "0") == "1":
            try:
                from langfuse import get_client

                generation = get_client().start_observation(
                    as_type="generation",
                    name="inventory-model",
                    model=model_settings().name,
                    metadata={"operation": "model"},
                    trace_context=state.get("trace_context"),
                )
            except Exception:
                generation = None

        try:
            model_options = {"timeout_seconds": remaining_seconds}
            if allow_order_report:
                model_options["allow_order_report"] = True
            if allow_knowledge:
                model_options['allow_knowledge']=True
            model_answer = request_inventory_tool(state["messages"], **model_options)
            get_remaining_query_seconds(state)
            safe_answer = ('本次没有创建报表意图或提交报表，请重新提出导出请求。'
                           if _unfulfilled_report_request(state,model_answer) else model_answer.message.content or "")

            update_message = state["messages"] + [model_answer.message]
            result = {
                "messages": update_message,
                "tool_calls": model_answer.message.tool_calls or [],
                "answer": safe_answer,
                "model_call_count": state["model_call_count"] + 1,
            }

            # 读取并上报用量：记录失败不影响业务返回
            if generation is not None:
                try:
                    usage_details = {}

                    input_count = model_answer.prompt_eval_count
                    if type(input_count) is int and input_count >= 0:
                        usage_details["input"] = input_count

                    output_count = model_answer.eval_count
                    if type(output_count) is int and output_count >= 0:
                        usage_details["output"] = output_count

                    if usage_details:
                        generation.update(usage_details=usage_details)
                except Exception:
                    pass

            return result

        except Exception:
            # 给业务失败补一条固定错误标记，然后继续抛原异常
            if generation is not None:
                try:
                    generation.update(
                        level="ERROR",
                        status_message="MODEL_NODE_FAILED",
                    )
                except Exception:
                    pass
            raise

        finally:
            # 无论业务成功还是失败，都尝试结束观测
            if generation is not None:
                try:
                    generation.end()
                except Exception:
                    pass
def execute_tools_node(state: AIQueryState,*,ai_run_id:int | None=None,engine=None,allow_knowledge: bool=False,document_id: int | None=None,) -> dict:
    """执行工具：库存走MCP，其他工具沿用现有业务与权限检查。"""
    if type(allow_knowledge) is not bool:raise ValueError('allow_knowledge 必须是布尔值')
    if any(c.function.name=='search_knowledge_documents' for c in state['tool_calls']) and (not allow_knowledge or engine is None):
        raise PermissionError('缺少可信文档检索上下文')
    logger.info(
        "进入工具节点，工具请求数=%s",
        len(state["tool_calls"]),
    )

    update_messages = state["messages"].copy()
    update_tool_results = state["tool_results"].copy()

    # Check before any proposal write, including a directly resumed tools node.
    if any(call.function.name == "submit_order_report" for call in state["tool_calls"]):
        if state["model_call_count"] >= state["max_model_calls"]:
            raise AIModelCallLimitError("没有剩余最终回答轮次，不能创建导出意图")
        if get_remaining_query_seconds(state) < 5.0:
            raise AIQueryTimeoutError("没有足够的最终回答预算，不能创建导出意图")

    # 用短Session确认当前用户存在。
    get_remaining_query_seconds(state)

    if engine is None:
        from app.database import engine as default_engine
        engine = default_engine
    from app.models import User
    from app.ai_tools import execute_ai_tool

    with Session(engine) as session:
        current_user = session.get(
            User,
            state["current_user_id"],
        )

        if current_user is None:
            raise ValueError("用户不存在")

    get_remaining_query_seconds(state)

    for tool_call_index, call in enumerate(state["tool_calls"]):
        get_remaining_query_seconds(state)

        tool_name = call.function.name
        arguments = call.function.arguments
        tool_observation = None
        try:
            if os.getenv("ORDERFLOW_OBSERVABILITY_ENABLED", "0") == "1":
                try:
                    from langfuse import get_client
                    tool_observation=get_client().start_observation(
                        as_type="tool",
                        name="business-tool",
                        trace_context=state.get("trace_context"),
                        metadata={"operation": "tool"},
                    )
                except Exception:
                    pass

            def record_tool_event(clean_event:dict)->None:
                if tool_observation is not None:
                    tool_observation.update(metadata=clean_event)
            with observe_operation(
                "tool",
                    {},
                recorder=record_tool_event,

            ):


                if tool_name == "get_product_stock":
                    # 此处没有打开数据库Session。
                    result = call_mcp_tool_sync(
                        tool_name=tool_name,
                        arguments=arguments,
                        timeout_seconds=min(10.0, get_remaining_query_seconds(state)),
                        current_user_id=state["current_user_id"],
                    )

                    logger.info(
                        "MCP库存工具执行完成，工具=%s",
                        tool_name,
                    )
                elif tool_name=='search_knowledge_documents':
                    from app.chat_knowledge import retrieve_chat_knowledge
                    from uuid import uuid4
                    if not allow_knowledge:raise PermissionError('缺少可信文档检索上下文')
                    namespace=f'R{ai_run_id}' if ai_run_id is not None else 'Q'+uuid4().hex
                    from app.chat_knowledge import KnowledgeSearchArgs
                    args=KnowledgeSearchArgs.model_validate(arguments)
                    if document_id is not None:
                        if args.document_id is not None and args.document_id!=document_id:raise PermissionError('模型不能扩大已选文档范围')
                        args=args.model_copy(update={'document_id':document_id})
                    arguments=args.model_dump(exclude_none=True)
                    cached=next((r for r in update_tool_results if r.get('tool_name')=='search_knowledge_documents' and r.get('query')==args.query and r.get('scope',{}).get('document_id')==args.document_id),None)
                    if cached is not None:
                        from app.chat_knowledge import history_knowledge_results
                        with Session(engine) as session:result=history_knowledge_results(session,state['current_user_id'],[cached])[0]
                    else:
                        result=retrieve_chat_knowledge(engine,state['current_user_id'],arguments,
                        deadline_at=state['deadline_at'],call_namespace=f'{namespace}M{state["model_call_count"]}T{tool_call_index}',
                        trace_context=state.get('trace_context'))
                    result.setdefault('selection_origin','MODEL')
                elif tool_name=="submit_order_report":
                    if not report_context_available(engine, ai_run_id, state["current_user_id"]):
                        raise PermissionError("缺少可信报表运行上下文")
                    report_request_key = build_order_report_tool_request_key(
                        ai_run_id=ai_run_id,
                        model_call_count=state["model_call_count"],
                        tool_call_index=tool_call_index,

                    )
                    with Session(engine) as session:
                        current_user = session.get(
                            User,
                            state["current_user_id"],
                        )

                        if current_user is None:
                            raise ValueError("用户不存在")

                        result = execute_ai_tool(
                            session=session,
                            current_user=current_user,
                            tool_name=tool_name,
                            arguments=arguments,
                            report_engine=engine,
                            report_request_key=report_request_key,
                            report_ai_run_id=ai_run_id,
                            report_model_call_count=state["model_call_count"],
                            report_tool_call_index=tool_call_index,

                        )
                    result = report_tool_result(engine, state["current_user_id"], result, arguments)
                else:
                    # 订单查询继续使用原有权限逻辑。
                    # 未知工具也由execute_ai_tool拒绝。

                    with Session(engine) as session:
                        current_user = session.get(
                            User,
                            state["current_user_id"],
                        )

                        if current_user is None:
                            raise ValueError("用户不存在")

                        result = execute_ai_tool(
                            session=session,
                            current_user=current_user,
                            tool_name=tool_name,
                            arguments=arguments,

                        )

                get_remaining_query_seconds(state)

                tool_message = {
                    "role": "tool",
                    "tool_name": tool_name,
                    "content": json.dumps(
                        result,
                        ensure_ascii=False,
                    ),
                }

                update_messages.append(tool_message)
                update_tool_results.append(result)

        finally:
            if tool_observation is not None:
                try:
                    tool_observation.end()
                except Exception:
                    pass
    return {
        "messages": update_messages,
        "tool_results": update_tool_results,
    }

def stream_final_answer_node(state: AIQueryState) -> dict:
    """逐段发布最终回答，并返回完整回答及状态更新。"""

    pending_answer=_pending_report_answer(state)
    if pending_answer:
        get_remaining_query_seconds(state)
        get_stream_writer()({'event':'text','data':{'content':pending_answer}})
        return {'messages':state['messages']+[{'role':'assistant','content':pending_answer}],
                'answer':pending_answer,'tool_calls':[],'model_call_count':state['model_call_count']}

    if state["model_call_count"]>=state["max_model_calls"]:
        raise AIModelCallLimitError
    remaining_time=get_remaining_query_seconds(state)
    write=get_stream_writer()
    generation=None
    text_list=[]
    usage_details={}
    usage_recorder = usage_details.update
    if os.getenv("ORDERFLOW_OBSERVABILITY_ENABLED", "0") == "1":
        try:
            from langfuse import get_client

            generation=get_client().start_observation(
                as_type="generation",
                name="final-answer-model",
                model=model_settings().name,
                metadata={"operation": "model"},
                trace_context=state.get("trace_context"),
            )
        except Exception:
            pass

    try:
        remaining_time = get_remaining_query_seconds(state)

        stream_text = stream_model_answer(
            state["messages"],
            remaining_time,
            usage_recorder=usage_recorder,
        )

        try:
            for chunk in stream_text:
                get_remaining_query_seconds(state)
                text_list.append(chunk)
                write({
                    "event": "text",
                    "data": {"content": chunk},
                })
        finally:
            business_failed = sys.exc_info()[0] is not None
            try:
                stream_text.close()
            except Exception:
                if not business_failed:
                    raise

        get_remaining_query_seconds(state)

        if generation is not None and usage_details:
            try:
                generation.update(usage_details=usage_details)
            except Exception:
                pass

    finally:
        if generation is not None:
            try:
                generation.end()
            except Exception:
                pass


    get_remaining_query_seconds(state)


    answer = "".join(text_list)

    return {
            "messages": state["messages"] + [
                {
                    "role": "assistant",
                    "content": answer,
                }
            ],
            "answer": answer,
            "tool_calls": [],
            "model_call_count": state["model_call_count"] + 1,
        }




def choose_next_node(state: AIQueryState) -> str:
    """根据工具请求和执行结果，决定继续执行工具还是结束。"""
    if not state["tool_calls"] :
        return END
    if state["tool_calls"] and state["model_call_count"]>=state["max_model_calls"]:
        raise AIModelCallLimitError("模型调用次数已达到上限")
    if state["tool_calls"] and state["model_call_count"]<state["max_model_calls"]:
        return "tools"
def build_ai_query_graph(checkpointer=None,*,ai_run_id: int | None = None,engine=None,chat_plan=None,):
    """连接模型节点与工具节点，返回编译后的工作流。"""
    if checkpointer is not None:
        from app.checkpoint_runtime import build_persistent_graph
        return build_persistent_graph(checkpointer, streaming=False,ai_run_id=ai_run_id,engine=engine,chat_plan=chat_plan)
    def tools_node(state: AIQueryState) -> dict:
        from app.chat_knowledge import knowledge_context_available
        return execute_tools_node(
            state,
            ai_run_id=ai_run_id,
            engine=engine,
            allow_knowledge=knowledge_context_available(engine,state['current_user_id']),
            document_id=resolved_plan(state,chat_plan).document_id,
        )
    def model_node(state: AIQueryState) -> dict:
        from app.chat_knowledge import knowledge_context_available,refresh_knowledge_state
        state=refresh_knowledge_state(state,engine)
        allowed = report_context_available(engine, ai_run_id, state["current_user_id"])
        options={}
        if allowed:options['allow_order_report']=True
        if knowledge_context_available(engine,state['current_user_id']):options['allow_knowledge']=True
        update=call_model_node(state,**options)
        if any(r.get('tool_name')=='search_knowledge_documents' for r in state['tool_results']):update['tool_results']=state['tool_results']
        return update
    builder=StateGraph(AIQueryState)
    builder.add_node("model",model_node)
    builder.add_node("tools",tools_node)
    from app.chat_routing import add_document_route
    add_document_route(builder,engine=engine,ai_run_id=ai_run_id,plan=chat_plan)
    builder.add_edge("tools","model")
    builder.add_conditional_edges("model",choose_next_node,["tools",END])
    return builder.compile()

def build_streaming_ai_query_graph(
    checkpointer=None,
    *,
    ai_run_id: int | None = None,
    engine=None,
    chat_plan=None,
):
    """创建先判断工具需求、再逐段生成最终回答的工作流。"""
    if checkpointer is not None:
        from app.checkpoint_runtime import build_persistent_graph

        return build_persistent_graph(
            checkpointer,
            streaming=True,
            ai_run_id=ai_run_id,
            engine=engine,chat_plan=chat_plan,
        )

    def tools_node(state: AIQueryState) -> dict:
        from app.chat_knowledge import knowledge_context_available
        return execute_tools_node(
            state,
            ai_run_id=ai_run_id,
            engine=engine,
            allow_knowledge=knowledge_context_available(engine,state['current_user_id']),
            document_id=resolved_plan(state,chat_plan).document_id,
        )

    def model_node(state: AIQueryState) -> dict:
        from app.chat_knowledge import knowledge_context_available
        allowed = report_context_available(engine, ai_run_id, state["current_user_id"])
        options={}
        if allowed:options['allow_order_report']=True
        if knowledge_context_available(engine,state['current_user_id']):options['allow_knowledge']=True
        return call_model_node(state,**options)

    def final_answer_node(state: AIQueryState) -> dict:
        from app.chat_knowledge import refresh_knowledge_state
        state=refresh_knowledge_state(state,engine)
        update=stream_final_answer_node(state)
        if any(r.get('tool_name')=='search_knowledge_documents' for r in state['tool_results']):update['tool_results']=state['tool_results']
        return update

    builder = StateGraph(AIQueryState)

    builder.add_node("model", model_node)
    builder.add_node("tools", tools_node)
    builder.add_node("final_answer", final_answer_node)

    from app.chat_routing import add_document_route
    add_document_route(builder,engine=engine,ai_run_id=ai_run_id,plan=chat_plan)
    builder.add_edge("tools", "final_answer")
    builder.add_edge("final_answer", END)
    builder.add_conditional_edges(
        "model",
        choose_next_node,
        ["tools", END],
    )

    return builder.compile()
def run_ai_query(initial_state: AIQueryState, *, checkpointer=None, engine=None, run_id=None, chat_plan=None) -> dict:
    """运行一次 AI 查询，统一返回成功结果或失败原因。"""
    error_list={}
    try:
        get_remaining_query_seconds(initial_state)
        graph = build_ai_query_graph(
            checkpointer=checkpointer,
            ai_run_id=run_id,
            engine=engine,chat_plan=chat_plan,
        )
        if checkpointer is None:
            result=graph.invoke(initial_state)
        else:
            from app.checkpoint_runtime import invoke_authorized
            result=invoke_authorized(graph, engine, initial_state['current_user_id'], run_id,
                initial_state, deadline_at=initial_state['deadline_at'],
                trace_context=initial_state.get('trace_context'))
        get_remaining_query_seconds(initial_state)
        return {
            "status": "SUCCESS",
            "answer": result["answer"],
            "tool_results": result["tool_results"],
            "error_code": None,
            "error_message": None,
        }
    except ReportIntentConflict as error:
        error_list["error_code"]=error.code
        error_list["error_message"]="原逻辑调用的导出范围已变化，请读取原意图"
    except PermissionError:
        error_list["error_code"]="FORBIDDEN"
        error_list["error_message"]="无权执行该查询"
    except ValidationError:
        error_list["error_code"]="INVALID_TOOL_ARGUMENTS"
        error_list["error_message"]="模型生成的工具参数不合法"

    except AIModelCallLimitError:
        error_list["error_code"]="MODEL_CALL_LIMIT"
        error_list["error_message"] = "模型调用次数已达到上限"
    except (AIQueryTimeoutError, TimeoutException):
        error_list["error_code"]="QUERY_TIMEOUT"
        error_list["error_message"]="AI 查询已超时，请稍后重试"
    except Exception:
        error_list["error_code"] = "INTERNAL_ERROR"
        error_list["error_message"]="查询执行失败，请稍后重试"
        logger.exception("AI 查询执行失败")

    return {
        "status": "FAILED",
        "answer": "",
        "tool_results": [],
        "error_code": error_list["error_code"],
        "error_message": error_list["error_message"],
    }


