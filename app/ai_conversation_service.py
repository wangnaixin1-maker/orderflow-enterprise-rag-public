from sqlalchemy.orm import Session
from sqlalchemy import Select
from app.ai_models import AIConversation,AIMessage

class AIConversationNotFoundError(Exception):
    pass
def create_ai_conversation(
    session: Session,
    user_id: int,
    title: str = "新对话",
) -> AIConversation:
    """创建会话，返回会话对象；事务由调用方提交。"""
    ai_conversation = AIConversation(
        user_id=user_id,
        title=title,
    )
    session.add(ai_conversation)
    session.flush()
    return ai_conversation
def list_ai_conversations(
    session: Session,
    user_id: int,
    limit: int = 20,
) -> list[AIConversation]:
    """查询指定用户的会话，最新创建的排在前面。"""
    select_ai_conversations=Select(AIConversation).where(AIConversation.user_id==user_id).order_by(AIConversation.id.desc()).limit(limit)
    scalar_ai_conversation=session.scalars(select_ai_conversations).all()
    return scalar_ai_conversation

def find_ai_conversation_for_user(
    session: Session,
    conversation_id: int,
    user_id: int,
) -> AIConversation | None:
    """查询指定用户拥有的单个会话。"""
    statement=Select(AIConversation).where(AIConversation.user_id==user_id , AIConversation.id==conversation_id)
    scalar_ai_conversation=session.scalar(statement)
    return scalar_ai_conversation

def create_ai_message(
    session: Session,
    conversation_id: int,
    role: str,
    content: str,
) -> AIMessage:
    """保存一条消息，事务由调用方提交。"""
    if role !="user"and role!="assistant":
        raise  ValueError("消息内容不能为空")
    else:
        if content.strip()=="":
            raise ValueError("消息内容不能为空")
        else:
            ai_message=AIMessage(
                conversation_id=conversation_id,
                role=role,
                content=content,

            )
            session.add(ai_message)
            session.flush()
    return ai_message

def list_ai_messages(
    session: Session,
    conversation_id: int,
) -> list[AIMessage]:
    """查询一个会话的消息，按消息 ID 升序排列。"""
    statement=Select(AIMessage).where(AIMessage.conversation_id==conversation_id).order_by(AIMessage.id.asc())

    ScalarMessgae=session.scalars(statement).all()
    return ScalarMessgae

def load_ai_history(
    session: Session,
    user_id: int,
    conversation_id: int,
    limit: int = 20,
) -> list[dict] | None:
    """读取本人会话最近的消息，按时间顺序返回模型需要的历史。"""
    if limit<1 or limit > 20:
        raise ValueError("历史消息数量必须在1到20之间")
    user_conversation=find_ai_conversation_for_user(session, conversation_id, user_id)
    if user_conversation is None:
        return None
    select_message_from_AIMessage=Select(AIMessage).where(AIMessage.conversation_id==conversation_id).order_by(AIMessage.id.desc()).limit(limit)
    scalar_ai_message=session.scalars(select_message_from_AIMessage).all()
    scalar_ai_message.reverse()
    message_list=[]
    for message in scalar_ai_message:
        response_item={}
        response_item["role"]=message.role
        response_item["content"]=message.content
        if message.role=="user" and message.chat_context and message.chat_context.get("mode") in ("DOCUMENT","MIXED"):
            response_item["chat_context"]=message.chat_context
        message_list.append(response_item)
    return message_list


def build_ai_messages(
    system_prompt: str,
    history: list[dict],
    question: str,
    max_chars: int = 6000,
) -> list[dict]:
    """组装系统提示词、受限历史和当前问题。"""
    if max_chars <= 0:
        raise ValueError("字符预算必须大于零")
    if len(question) + len(system_prompt) > max_chars:
        raise ValueError("系统提示词和当前问题超过字符预算")
    Budget = max_chars - (len(system_prompt) + len(question))
    recent_history = history[-20:]
    recent_history.reverse()
    new_history=[]
    for history in recent_history:
        history_item=len(history["content"])
        if history_item<=Budget:
            new_history.append(history)
            Budget-=history_item
        else:
            break
    new_history.reverse()
    user_question=[
        {
            "role":"user",
            "content":question,
        }
    ]
    new_history.extend(user_question)


    # Planning metadata stays server-side, outside the SDK message contract.
    new_history=[{"role":m["role"],"content":m["content"]} for m in new_history]
    return [
        {
            "role":"system",
            "content":system_prompt,
        },


    ]+new_history
