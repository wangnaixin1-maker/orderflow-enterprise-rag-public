from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, func, Text, JSON
from app.models import Bass
from sqlalchemy import UniqueConstraint
class AIConversation(Bass):
    __tablename__ = "ai_conversations"
    id = Column(Integer, primary_key=True)
    user_id= Column(Integer, ForeignKey("users.id"), nullable=False,index=True)
    title= Column(String(100), nullable=False,default='新对话')
    created_at = Column(
        DateTime,
        nullable=False,
        server_default=func.now(),
    )
class AIMessage(Bass):
    __tablename__ = "ai_messages"
    id=Column(Integer, primary_key=True)
    conversation_id = Column(Integer, ForeignKey("ai_conversations.id"), nullable=False,index=True)
    role=Column(String(20),nullable=False)
    content=Column(Text,nullable=False)
    knowledge_results=Column(JSON,nullable=True)
    chat_context=Column(JSON,nullable=True)
    created_at = Column(
        DateTime,
        nullable=False,
        server_default=func.now(),
    )
    # 你完成下面四个字段

class AIRun(Bass):
    __tablename__ = "ai_runs"
    __table_args__ = (
        UniqueConstraint(
            "conversation_id",
            "request_key",
            name="uq_ai_runs_conversation_request_key",
        ),
    )
    id=Column(Integer, primary_key=True)
    conversation_id = Column(Integer, ForeignKey("ai_conversations.id"), nullable=False,index=True)
    user_message_id=Column(Integer, ForeignKey("ai_messages.id"), nullable=False)
    assistant_message_id=Column(Integer, ForeignKey("ai_messages.id"), nullable=True)
    status=Column(String(20),nullable=False,server_default="RUNNING")
    error_message=Column(Text,nullable=True)
    created_at = Column(DateTime,nullable=False,server_default=func.now())
    finished_at = Column(DateTime,nullable=True)
    execution_version = Column(
        Integer,
        nullable=False,
        server_default="1",
    )
    request_key=Column(String(36),nullable=True)
    request_fingerprint=Column(String(64),nullable=True)
