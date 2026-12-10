import json
from asyncio.windows_events import NULL
from calendar import error
from app.models import User
from app.ai_tools import execute_ai_tool
from sqlalchemy import Update
from sqlalchemy import func
from app.ai_models import AIRun, AIConversation, AIMessage
from sqlalchemy import Select
from sqlalchemy.orm import Session
from app.ai_client import request_inventory_tool, stream_model_answer
from app.ai_stream import format_sse_event
from app.database import engine
import os
import sys
from uuid import uuid4
from app.ai_graph import run_ai_query
from app.order_report_context import report_prompt
from app.chat_knowledge import knowledge_prompt,knowledge_results,history_knowledge_results
from app.chat_routing import ChatPlan, build_chat_plan, interaction_context
from app.ai_conversation_service import load_ai_history, build_ai_messages
from time import monotonic
from hashlib import sha256
from uuid import UUID
from app.ai_graph import (
    build_streaming_ai_query_graph,
    get_remaining_query_seconds,
)
from app.ai_conversation_service import (
    AIConversationNotFoundError,
    find_ai_conversation_for_user,
    create_ai_message,
)
from app.ai_tools import execute_inventory_tool
import logging

from app.observablility import sanitize_trace_event, observe_operation

logger = logging.getLogger(__name__)
from sqlalchemy import func

from app.ai_conversation_service import create_ai_message
def answer_inventory_question(question: str,current_user,) -> dict:
    """根据用户问题查询真实库存，并返回回答和工具查询结果。"""
    messages=build_ai_messages('你是OrderFlow业务查询助手。库存使用get_product_stock，订单使用get_user_orders；'
        '不得猜测实时数据，不指定其他用户时不填user_id。'+knowledge_prompt(),[],question)
    result=run_ai_query({'current_user_id':current_user.id,'messages':messages,'tool_calls':[],
        'tool_results':[],'answer':'','model_call_count':0,'max_model_calls':2,'deadline_at':monotonic()+60},engine=engine)
    if result['status']!='SUCCESS':raise RuntimeError(result['error_message'])
    return {'answer':result['answer'],'tool_results':result['tool_results']}

def stream_inventory_answer(
    question: str,
    current_user: User,
    run_id: int | None = None,
    history: list[dict] | None = None,
    *,
    claimed_version:int | None = None,
    checkpointer=None,
    chat_plan=None,
):
    """通过图执行业务查询，发送 SSE 事件并保存完整回答。"""
    if run_id is not None:
        if type(run_id) is not int or run_id <= 0:
            raise ValueError("run_id 必须是正整数")

        if type(claimed_version) is not int or claimed_version <= 0:
            raise ValueError("已有运行必须提供有效的执行版本")
    request_trace_context=None
    request_observation = None
    observation_context = {"run_id": run_id}

    if os.getenv("ORDERFLOW_OBSERVABILITY_ENABLED", "0") == "1":
        try:
            from langfuse import get_client

            request_observation = get_client().start_observation(
                as_type="span",
                name="inventory-request",
                trace_context={"trace_id": uuid4().hex},
                metadata=sanitize_trace_event(observation_context, {}),
            )
            request_trace_context={
                "trace_id":request_observation.trace_id,
                "parent_span_id":request_observation.id
            }
        except Exception:
            pass

    def record_request_event(clean_event: dict) -> None:
        if request_observation is not None:
            request_observation.update(metadata=clean_event)

    try:
        with observe_operation(
            "request",
            observation_context,
            recorder=record_request_event,
        ):
            system_prompt = (
                "你是 OrderFlow 业务查询助手。"
                "查询库存时使用 get_product_stock，没有 SKU 时先询问 SKU。"
                "查询订单时使用 get_user_orders，没有订单状态时先询问状态。"
                "用户没有指定查询其他人时，不填写 user_id。"
                "不要猜测业务数据。收到工具结果后，直接根据结果用中文回答。"
                "库存查询 found 为 false 时，明确说明商品不存在。"
                "历史消息用于理解指代，业务数据必须重新调用工具查询。"
                "指代不清、存在多个可能对象时，先询问用户。"
            )


            if run_id is not None:
                system_prompt += report_prompt(current_user.id)
            system_prompt += knowledge_prompt()
            messages = build_ai_messages(
                system_prompt=system_prompt,
                history=history if history is not None else [],
                question=question,
            )

            initial_state = {
                "current_user_id": current_user.id,
                "messages": messages,
                "tool_calls": [],
                "tool_results": [],
                "answer": "",
                "model_call_count": 0,
                "max_model_calls": 2,
                "deadline_at": monotonic() + 60.0,
                "trace_context": request_trace_context,
            }

            chat_plan = chat_plan or build_chat_plan(question, history or [])
            answer = ""
            collected_results=[]
            graph = build_streaming_ai_query_graph(
                checkpointer=checkpointer,
                ai_run_id=run_id,
                engine=engine,chat_plan=chat_plan,
            )
            if checkpointer is None:
                graph_stream = graph.stream(
                    initial_state,
                    stream_mode=["custom", "updates"],
                    version="v2",
                )
            else:
                from app.checkpoint_runtime import stream_authorized
                graph_stream = stream_authorized(graph, engine, current_user.id, run_id,
                    initial_state, deadline_at=initial_state['deadline_at'],
                    trace_context=request_trace_context)

            try:
                for part in graph_stream:
                    get_remaining_query_seconds(initial_state)

                    # 节点通过 write() 发布的文字。
                    if part["type"] == "custom":
                        event = part["data"]
                        yield format_sse_event(
                            event["event"],
                            event["data"],
                        )

                    # 节点通过 return 提交的状态更新。
                    elif part["type"] == "updates":
                        for node_name, update in part["data"].items():
                            if not update:continue
                            if node_name == "model":
                                tool_calls = update["tool_calls"]

                                if tool_calls:
                                    for tool_call_index, call in enumerate(tool_calls):
                                        yield format_sse_event(
                                            "tool_call",
                                            {"tool_name": call['function']['name'] if isinstance(call, dict) else call.function.name,
                                             "ai_run_id": run_id, "model_call_count": update["model_call_count"],
                                             "tool_call_index": tool_call_index},
                                        )
                                else:
                                    answer = update["answer"]
                                    yield format_sse_event(
                                        "text",
                                        {"content": answer},
                                    )

                            elif node_name in ("tools", "document_route") and "tool_results" in update:
                                previous_count=len(collected_results)
                                collected_results=update['tool_results']
                                for result in collected_results[previous_count:]:
                                    yield format_sse_event(
                                        "tool_result",
                                        result,
                                    )

                            elif node_name == "document_answer":
                                answer=update["answer"]
                                collected_results=update.get("tool_results",collected_results)
                                yield format_sse_event("text", {"content":answer})

                            elif node_name == "final_answer":
                                # 正文已经通过 custom 发送。
                                answer = update["answer"]
                                if 'tool_results' in update:collected_results=update['tool_results']

            finally:
                # 清理失败时，保留正在传播的原业务异常。
                handling_error = sys.exc_info()[0] is not None
                try:
                    graph_stream.close()
                except Exception:
                    if not handling_error:
                        raise

            get_remaining_query_seconds(initial_state)

            if not answer or not answer.strip():
                raise RuntimeError("模型没有返回有效回答")

            if run_id is not None:
                if claimed_version is None:
                    raise RuntimeError("未取得执行版本，不能登记完成")

                complete_ai_conversation_run(
                    run_id,
                    answer,
                    claimed_version=claimed_version,
                    chat_context=interaction_context(chat_plan,collected_results),
                    **({'knowledge_results':knowledge_results(collected_results)} if knowledge_results(collected_results) else {}),
                )

        # 成功记录已完成，再通知前端正常结束。
        saved_knowledge=knowledge_results(collected_results)
        yield format_sse_event("done", {'knowledge_results':saved_knowledge,'chat_context':interaction_context(chat_plan,collected_results)})

    except GeneratorExit:
        if run_id is not None and claimed_version is not None:
            try:
                with Session(engine) as session:
                    statement = (
                        Update(AIRun)
                        .where(
                            AIRun.id == run_id,
                            AIRun.status == "RUNNING",
                            AIRun.execution_version == claimed_version,
                            AIRun.assistant_message_id.is_(None),
                        )
                        .values(
                            status="CANCELLED",
                            error_message=None,
                            finished_at=func.now(),
                        )
                    )
                    session.execute(statement)
                    session.commit()
            except Exception :
                logger.exception("取消时出错")

        raise

    except Exception:
        logger.exception("流式库存查询失败")

        if run_id is not None and claimed_version is not None:
            try:
                with Session(engine) as session:
                    statement = (
                        Update(AIRun)
                        .where(
                            AIRun.id == run_id,
                            AIRun.status == "RUNNING",
                            AIRun.execution_version == claimed_version,
                            AIRun.assistant_message_id.is_(None),
                        )
                        .values(
                            status="FAILED",
                            error_message="库存问答执行失败",
                            finished_at=func.now(),
                        )
                    )
                    session.execute(statement)
                    session.commit()
            except Exception :
                logger.exception("登记库存问答失败状态时出错")
        yield format_sse_event(
            "error",
            {"message": "库存查询失败，请稍后重试"},
        )

    finally:
        if request_observation is not None:
            try:
                request_observation.end()
            except Exception:
                pass

def answer_inventory_question_in_conversation(
        Current_user: User,
        conversation_id: int,
        question: str,
        *,
        request_key: str,
        checkpointer=None,
        document_id: int | None = None,
) -> dict:
    """取得请求处理决定，必要时执行查询并保存运行结果。"""

    # 只调用一次：取得处理决定，必要时创建本次运行。
    admission = start_ai_conversation_run(
        Current_user.id,
        conversation_id,
        question,
        request_key=request_key,
        **({"document_id":document_id} if document_id is not None else {}),
    )

    # 重放、忙碌或冲突直接返回，不进入执行和失败登记。
    if admission["action"] != "EXECUTE":
        return {
            "action": admission["action"],
            "run_id": admission["run_id"],
            "conversation_id": conversation_id,
            "status": admission["status"],
            "answer": admission["answer"],
            "tool_results": admission.get('knowledge_results',[])+admission.get('report_intents',[]),
            "chat_context":admission.get("chat_context"),
            "error_code": admission["error_code"],
            "error_message": admission["error_message"],
        }

    # 使用准入时取得的编号、固定版本和历史。
    run_id = admission["run_id"]
    claimed_version = admission["execution_version"]
    history = admission["history"]
    chat_plan = ChatPlan(**admission["chat_plan"]) if admission.get("chat_plan") else build_chat_plan(question,history or [],document_id=document_id)

    # 本次运行已经创建，后续普通异常都需要尝试登记失败。
    try:
        if history is None:
            raise AIConversationNotFoundError("会话不存在")

        system_prompt = (
            "你是 OrderFlow 业务查询助手。"
            "查询库存时使用 get_product_stock，没有 SKU 时先询问 SKU。"
            "查询订单时使用 get_user_orders，没有订单状态时先询问状态。"
            "用户没有指定查询其他人时，不填写 user_id。"
            "不要猜测业务数据。收到工具结果后，直接根据结果用中文回答。"
            "库存查询 found 为 false 时，明确说明商品不存在。"
            "历史消息用于理解指代，业务数据必须重新调用工具查询。"
            "指代不清、存在多个可能对象时，先询问用户。"
        )

        system_prompt += report_prompt(Current_user.id)
        system_prompt += knowledge_prompt()
        messages = build_ai_messages(
            system_prompt=system_prompt,
            history=history,
            question=question,
        )

        initial_state = {
            "current_user_id": Current_user.id,
            "messages": messages,
            "tool_calls": [],
            "tool_results": [],
            "answer": "",
            "model_call_count": 0,
            "max_model_calls": 2,
            "deadline_at": monotonic() + 60.0,
        }

        # 模型和工具执行期间，不持有这里的数据库 Session。
        model_and_tools_answer = run_ai_query(
            initial_state,
            checkpointer=checkpointer,
            engine=engine,
            run_id=run_id,chat_plan=chat_plan,
        )

        if model_and_tools_answer["status"] == "SUCCESS":
            complete_ai_conversation_run(
                run_id,
                model_and_tools_answer["answer"],
                claimed_version=claimed_version,
                chat_context=interaction_context(chat_plan,model_and_tools_answer["tool_results"]),
                **({'knowledge_results':knowledge_results(model_and_tools_answer['tool_results'])} if knowledge_results(model_and_tools_answer['tool_results']) else {}),
            )

        else:
            with Session(engine) as session:
                statement = (
                    Update(AIRun)
                    .where(
                        AIRun.id == run_id,
                        AIRun.status == "RUNNING",
                        AIRun.execution_version == claimed_version,
                        AIRun.assistant_message_id.is_(None),
                    )
                    .values(
                        status="FAILED",
                        error_message=model_and_tools_answer["error_message"],
                        finished_at=func.now(),
                    )
                )

                session.execute(statement)
                session.commit()

    except Exception:
        # 失败登记出错时，保留原业务异常。
        try:
            with Session(engine) as session:
                statement = (
                    Update(AIRun)
                    .where(
                        AIRun.id == run_id,
                        AIRun.status == "RUNNING",
                        AIRun.execution_version == claimed_version,
                        AIRun.assistant_message_id.is_(None),
                    )
                    .values(
                        status="FAILED",
                        error_message="业务问答执行失败",
                        finished_at=func.now(),
                    )
                )

                session.execute(statement)
                session.commit()

        except Exception:
            logger.exception("登记业务问答失败状态时出错")

        raise

    return {
        "action": "EXECUTE",
        "run_id": run_id,
        "conversation_id": conversation_id,
        "status": model_and_tools_answer["status"],
        "answer": model_and_tools_answer["answer"],
        "tool_results": model_and_tools_answer["tool_results"],
        "chat_context":interaction_context(chat_plan,model_and_tools_answer["tool_results"]),
        "error_code": model_and_tools_answer["error_code"],
        "error_message": model_and_tools_answer["error_message"],
    }
def start_ai_conversation_run(
        user_id: int,
        conversation_id: int,
        question: str,
        *,
        request_key: str,
        document_id: int | None = None,
) -> dict:
    """核验会话，在短事务中判断重复请求或创建新运行。"""

    if type(user_id) is not int or user_id <= 0:
        raise ValueError("user_id 必须是正整数")

    if type(conversation_id) is not int or conversation_id <= 0:
        raise ValueError("conversation_id 必须是正整数")

    if type(request_key) is not str:
        raise ValueError("request_key 必须是 UUID 字符串")

    canonical_key = str(UUID(request_key))
    fingerprint = build_ai_request_fingerprint(question,document_id=document_id)

    with Session(engine) as session:
        with session.begin():
            # 1. 锁定会话，核验归属。
            conversation = session.get(
                AIConversation,
                conversation_id,
                with_for_update=True,
            )

            if conversation is None or conversation.user_id != user_id:
                raise AIConversationNotFoundError("会话不存在")

            # 2. 优先查找本会话中相同请求键的运行。
            existing_statement = Select(AIRun).where(
                AIRun.conversation_id == conversation_id,
                AIRun.request_key == canonical_key,
            )
            existing_run = session.scalar(existing_statement)

            if existing_run is not None:
                if existing_run.status not in [
                    "RUNNING",
                    "SUCCESS",
                    "FAILED",
                    "CANCELLED",
                ]:
                    raise RuntimeError("原运行状态不符合约定")

                # 同一个请求键不能对应不同的问题。
                if existing_run.request_fingerprint != fingerprint:
                    return {
                        "action": "CONFLICT",
                        "run_id": existing_run.id,
                        "status": existing_run.status,
                        "execution_version": existing_run.execution_version,
                        "answer": None,
                        "error_code": "REQUEST_KEY_CONFLICT",
                        "error_message": "同一请求编号对应了不同的问题",
                        "history": None,
                    }

                # 同键、同问题：返回原运行的信息，不再次执行。
                answer = None
                saved_knowledge=[]
                saved_intents=[]
                saved_context=None
                error_code = None
                error_message = None

                if existing_run.status == "SUCCESS":
                    assistant_message = None

                    if existing_run.assistant_message_id is not None:
                        assistant_message = session.get(
                            AIMessage,
                            existing_run.assistant_message_id,
                        )

                    if (
                            assistant_message is None
                            or assistant_message.conversation_id != conversation_id
                            or assistant_message.role != "assistant"
                            or type(assistant_message.content) is not str
                            or not assistant_message.content.strip()
                    ):
                        raise RuntimeError("成功运行缺少有效的助手消息")

                    answer = assistant_message.content
                    saved_context=assistant_message.chat_context
                    saved_knowledge=history_knowledge_results(session,user_id,assistant_message.knowledge_results)
                    from app.order_report_intents import report_intents_for_conversation
                    saved_intents=report_intents_for_conversation(session,user_id,conversation_id,run_id=existing_run.id).get(assistant_message.id,[])

                elif existing_run.status == "RUNNING":
                    error_code = "REQUEST_IN_PROGRESS"
                    error_message = "原请求仍在处理中"

                elif existing_run.status == "FAILED":
                    error_code = "RUN_FAILED"
                    error_message = (
                            existing_run.error_message or "上次执行失败"
                    )

                elif existing_run.status == "CANCELLED":
                    error_code = "RUN_CANCELLED"
                    error_message = "上次执行已取消"

                return {
                    "action": "REPLAY",
                    "run_id": existing_run.id,
                    "status": existing_run.status,
                    "execution_version": existing_run.execution_version,
                    "answer": answer,
                    "error_code": error_code,
                    "error_message": error_message,
                    "history": None,
                    "knowledge_results":saved_knowledge,
                    "report_intents":saved_intents,
                    "chat_context":saved_context,
                }

            # 3. 没有同键运行时，检查会话是否有其他活动运行。
            running_statement = (
                Select(AIRun)
                .where(
                    AIRun.conversation_id == conversation_id,
                    AIRun.status == "RUNNING",
                )
                .order_by(AIRun.id.desc())
                .limit(1)
            )
            running_run = session.scalar(running_statement)

            if running_run is not None:
                return {
                    "action": "BUSY",
                    "run_id": running_run.id,
                    "status": running_run.status,
                    "execution_version": running_run.execution_version,
                    "answer": None,
                    "error_code": "CONVERSATION_BUSY",
                    "error_message": "当前会话仍有请求正在执行",
                    "history": None,
                }

            # 4. 会话空闲：先读取历史，再保存当前问题。
            history = load_ai_history(
                session,
                user_id,
                conversation_id,
            )

            if history is None:
                raise AIConversationNotFoundError("会话不存在")

            user_message = create_ai_message(
                session,
                conversation_id,
                "user",
                question,
            )

            plan=build_chat_plan(question,history,document_id=document_id)
            user_message.chat_context=plan.public()

            # 5. 创建本次运行，初始执行版本为1。
            new_run = AIRun(
                conversation_id=conversation_id,
                user_message_id=user_message.id,
                status="RUNNING",
                execution_version=1,
                request_key=canonical_key,
                request_fingerprint=fingerprint,
            )
            session.add(new_run)
            session.flush()

            # 离开 session.begin() 时提交。
            # 如果提交失败，异常会向外传播，不会正常返回 EXECUTE。
            return {
                "action": "EXECUTE",
                "run_id": new_run.id,
                "status": new_run.status,
                "execution_version": new_run.execution_version,
                "answer": None,
                "error_code": None,
                "error_message": None,
                "history": history,
                **({"chat_plan":plan.public()} if plan.mode != "AUTO" or plan.document_id is not None else {}),
            }










def finish_unconsumed_ai_stream(run_id: int, claimed_version: int, status: str) -> None:
    """Called only after response construction fails or its iterator has stopped."""
    if status not in ('FAILED', 'CANCELLED'):
        raise ValueError('非法收尾状态')
    with Session(engine) as session:
        session.execute(Update(AIRun).where(
            AIRun.id == run_id,
            AIRun.status == 'RUNNING',
            AIRun.execution_version == claimed_version,
            AIRun.assistant_message_id.is_(None),
        ).values(status=status,
                 error_message='流式响应未能完成' if status == 'FAILED' else None,
                 finished_at=func.now()))
        session.commit()


def complete_ai_conversation_run(
        run_id: int,
        answer: str,
        *,
        claimed_version: int,
        knowledge_results: list | None = None,
        chat_context: dict | None = None,
) -> None:
    """保存完整助手回答，并将运行记录标记为 SUCCESS。"""
    if type(answer) is not str or not answer.strip():
        raise ValueError("answer 必须是非空字符串")
    with Session(engine) as session:
        with session.begin():
            update_airun=(Update(AIRun)
                .where(AIRun.id==run_id,
                 AIRun.status=="RUNNING",
                 AIRun.execution_version==claimed_version,
                 AIRun.assistant_message_id.is_(None),
                 ).values(
                status="SUCCESS",
                error_message=None,
                finished_at=func.now(),

            ))
            update_airun=session.execute(update_airun)
            if update_airun.rowcount !=1:
                raise RuntimeError("执行版本已失效，不能提交回答")
            db_run=session.get(AIRun, run_id)
            conversation_id=db_run.conversation_id
            ai_message=create_ai_message(session,conversation_id,"assistant",answer)
            if knowledge_results:
                ai_message.knowledge_results=history_knowledge_results(session,
                    session.get(AIConversation,conversation_id).user_id,knowledge_results)
            if chat_context is not None:ai_message.chat_context=chat_context
            db_run.assistant_message_id = ai_message.id



def build_ai_request_fingerprint(question: str, *, document_id: int | None = None) -> str:
    """校验问题正文，返回基于完整原文计算的 SHA-256 指纹。"""
    # 由你实现
    if type(question) is not str :
        raise ValueError
    if question.strip() == "":
        raise ValueError
    if document_id is not None:
        if type(document_id) is not int or document_id<=0:raise ValueError('document_id must be a positive integer')
        return sha256(json.dumps({'question':question,'document_id':document_id},sort_keys=True,ensure_ascii=False,separators=(',',':')).encode('utf-8')).hexdigest()
    fingerprint=sha256(question.encode("utf-8")).hexdigest()
    return fingerprint


    # with Session(engine) as session:
    #     db_getmessage=session.get(AIRun,run_id)
    #     if db_getmessage is None:
    #         raise ValueError("运行记录不存在")
    #     add_assistance_message=create_ai_message(session,db_getmessage.conversation_id,"assistant",answer)
    #     db_getmessage.assistant_message_id = add_assistance_message.id
    #     db_getmessage.status = "SUCCESS"
    #     db_getmessage.finished_at = func.now()
    #
    #     session.commit()

# 1. model 节点返回工具请求
# {
#     "type": "updates",
#     "data": {
#         "model": {
#             "tool_calls": [
#                 {
#                     "function": {
#                         "name": "get_product_stock",
#                         "arguments": {"sku": "LAB-A"},
#                     }
#                 }
#             ],
#             "answer": "",
#         }
#     },
# }
#
# # 2. tools 节点返回工具结果
# {
#     "type": "updates",
#     "data": {
#         "tools": {
#             "tool_results": [{"sku": "LAB-A", "found": True}],
#         }
#     },
# }
#
# # 3. final_answer 节点执行期间，发出一段文字
# {
#     "type": "custom",
#     "data": {
#         "event": "text",
#         "data": {"content": "LAB-A 当前"},
#     },
# }
#
# # 4. 后续的文字片段
# {
#     "type": "custom",
#     "data": {
#         "event": "text",
#         "data": {"content": "库存为 12 件。"},
#     },
# }
#
# # 5. final_answer 节点结束，返回完整回答
# {
#     "type": "updates",
#     "data": {
#         "final_answer": {
#             "answer": "LAB-A 当前库存为 12 件。",
#         }
#     },
# }
