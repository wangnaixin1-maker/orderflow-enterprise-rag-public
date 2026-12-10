from app.chat_routing import ChatPlan

from fastapi import FastAPI, HTTPException, Response
from sqlalchemy.exc import IntegrityError
from decimal import Decimal
from fastapi import HTTPException
from typing import Literal

from app.document_models import DocumentVersion, Document, DocumentProcessingRun
from app.document_service import create_document_processing_run
from app.tasks import process_document_version
from kombu.exceptions import OperationalError as TaskPublishError
from fastapi import File, Form, UploadFile

from app.document_storage import save_uploaded_file
from app.document_service import create_document_records
from app.orders import cancel_order as apply_order_cancellation
from app.orders import confirm_order as apply_order_confirmation
from app.orders import create_order_action_proposal, create_pending_order, get_order_details, preview_order_action
import os
from app.ai_tools import execute_ai_tool
from app.ai_conversation_service import list_ai_conversations, list_ai_messages
from app.ai_schemas import AIConversationCreate
from app.ai_conversation_service import create_ai_conversation
from app.auth import authenticate_user
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from app.security import create_access_token
from app.products import build_product
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select, Select, Delete
from sqlalchemy.orm import Session
from app.database import engine
from app.models import Product, InventoryMovement, User
from app.inventory import restock_product
from app.security import hash_password
import logging
from app.ai_service import answer_inventory_question_in_conversation
from app.ai_conversation_service import AIConversationNotFoundError
from app.tasks import export_order_report
from pathlib import Path
from uuid import UUID
from fastapi.responses import FileResponse
from app.streaming_response import ClosingStreamingResponse
REPORT_DIR = Path(__file__).resolve().parent.parent / "exports"
from app.tasks import collect_order_report_data
from app.celery_app import celery_app
import jwt
from jwt.exceptions import InvalidTokenError
from fastapi import Depends
from app.product_service import update_product_details, ProductNotFoundError
from fastapi import Query
from app.orders import list_orders_offset
from app.orders import list_orders_cursor
from app.ai_schemas import AIChatRequest
from app.ai_schemas import AIConversationChatRequest
from app.ai_service import finish_unconsumed_ai_stream
from app.ai_stream import format_sse_event
from anyio import CancelScope
from starlette.concurrency import run_in_threadpool
from app.ai_service import answer_inventory_question
from app.cors import configure_cors
from fastapi.responses import StreamingResponse
from app.document_service import get_document_processing_status
from fastapi import Path as ApiPath
from app.ai_conversation_service import find_ai_conversation_for_user
from app.ai_service import stream_inventory_answer,start_ai_conversation_run
from app.ai_conversation_service import load_ai_history
from app.document_service import list_user_documents,create_document_version
from fastapi.responses import FileResponse
from app.mcp_auth import mcp_api_lifespan
from app.purchase_order_review_service import (
    PurchaseOrderRevisionConflictError, create_order_from_approved_purchase_order,
    decide_purchase_order_review, get_purchase_order_review_detail, revise_purchase_order_review,
)
from app.purchase_order_schemas import (
    ApprovedPurchaseOrderCreateRequest, PurchaseOrderDecisionRequest, PurchaseOrderRevisionRequest,
)

app = FastAPI(lifespan=mcp_api_lifespan)
configure_cors(app)
JWT_SECRET_KEY = os.environ["ORDERFLOW_JWT_SECRET"]
bearer_scheme = HTTPBearer()
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
from app.document_paths import DOCUMENT_STORAGE_ROOT, DOCUMENT_RESULT_ROOT

logger = logging.getLogger(__name__)
#启动    .\.venv\Scripts\python.exe -m uvicorn app.main:app --reload
#ai启动
@app.get("/health")
def health():
    return {"status": "ok"}


@app.get('/ready')
def workspace_ready():
    from fastapi.responses import JSONResponse
    if not os.getenv('ORDERFLOW_DAILY_WORKSPACE_OWNER'):
        return JSONResponse(status_code=404, content={'detail': 'Not found'})
    from app.workspace_readiness import inspect_workspace_readiness
    result = inspect_workspace_readiness(engine)
    return JSONResponse(status_code=200 if result['ready'] else 503, content=result)


@app.get("/products/demo")
def get_demo_product():
    product=build_product("DEMO001","演示商品",6)
    return product
class ProductCreate(BaseModel):
    sku: str
    name: str
    price: Decimal = Field(ge=0, max_digits=10, decimal_places=2)
    stock: int = Field(ge=0)
class ProductUpdate(BaseModel):
    name: str
    price: Decimal = Field(ge=0, max_digits=10, decimal_places=2)

class StockInCreate(BaseModel):
    product_id:int=Field(ge=1)
    quantity: int = Field(ge=1)
    reason:str=Field(min_length=1,max_length=100)
class UserRegister(BaseModel):
    username:str=Field(min_length=3,max_length=50)
    password:str=Field(min_length=15,max_length=128)

class UserLogin(BaseModel):
    username:str=Field(min_length=1,max_length=50)
    password:str=Field(min_length=1,max_length=128)
class OrderItemCreate(BaseModel):
    product_id:int=Field(ge=1)
    quantity: int = Field(ge=1)
class OrderCreate(BaseModel):
    items:list[OrderItemCreate]=Field(min_length=1)


class OrderActionProposalCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["CONFIRM", "CANCEL"]


class OrderActionApprovalStart(BaseModel):
    model_config = ConfigDict(extra="forbid")


class OrderActionApprovalResume(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    approved: bool


product_store={}

@app.post("/inventory/receipts")
def create_stock_receipt(data: StockInCreate):
    item_response={}
    with Session(engine) as session:
        try:
            product=restock_product(session,data.product_id,data.quantity,data.reason)
            session.commit()
        except  ValueError as error:
            session.rollback()
            raise HTTPException(status_code=404, detail="商品不存在")
        except Exception   as error:
            session.rollback()
            raise

        item_response = {
            "id": product.id,
            "sku": product.sku,
            "stock": product.stock,
            "quantity":data.quantity
        }
    return  item_response
def get_current_user(
    auth_info: HTTPAuthorizationCredentials = Depends(bearer_scheme),
) -> User:

    user_token=auth_info.credentials

    try:
        payload = jwt.decode(
            user_token,
            JWT_SECRET_KEY,
            algorithms=["HS256"],
            options={"require": ["sub", "exp"]},
        )
        user_id=int(payload["sub"])
    except(InvalidTokenError,ValueError,TypeError):
        raise HTTPException(
            status_code=401,
            detail="登录凭证无效或已过期",
            headers={"WWW-Authenticate": "Bearer"},

        )
    with Session(engine) as session:
        result=session.get(User,user_id)
        if result is None:
            raise HTTPException(
                status_code=401,
                detail="登录凭证无效或已过期",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return result


def require_admin(
    current_user: User = Depends(get_current_user),
) -> User:
    if current_user.role!="admin":
        raise HTTPException(status_code=403, detail="需要管理员权限")
    else:
        return current_user

from app.order_report_api import build_order_report_router
app.include_router(build_order_report_router(lambda: engine, get_current_user))
from app.order_report_intent_api import build_report_intent_router
app.include_router(build_report_intent_router(lambda: engine, get_current_user))
from app.purchase_order_submission_api import build_purchase_submission_router
app.include_router(build_purchase_submission_router(get_current_user))
from app.crm_connector import build_crm_router
app.include_router(build_crm_router(get_current_user))
from app.external_orderflow_api import build_external_orderflow_router
app.include_router(build_external_orderflow_router(lambda: engine, get_current_user))

@app.get("/reports/orders/{task_id}")
def get_order_report_status(
    task_id: str,
    current_user: User = Depends(require_admin),
):
    task_result=celery_app.AsyncResult(task_id)
    task_state=task_result.state
    if task_state == "SUCCESS":
        task_result_res = task_result.result

        return {
            "task_id": task_id,
            "state": task_state,
            "result": task_result_res,
            "error": None,
        }
    elif task_state == "FAILURE":
        task_result_res = None
        return {
            "task_id": task_id,
            "state": task_state,
            "result": task_result_res,
            "error": "任务执行失败",
        }
    else:
        task_result_res = None
        return {
            "task_id": task_id,
            "state": task_state,
            "result": task_result_res,
            "error": None,
        }





@app.post("/reports/orders", status_code=202)
def submit_order_report(
    current_user: User = Depends(require_admin),
):
    celery_all_order = export_order_report.delay()
    task_id=celery_all_order.id
    return {"task_id": task_id}

@app.post ("/products")
def create_product(data: ProductCreate,current_user: User = Depends(require_admin)):
    with Session(engine) as session:
        try:
            product=Product(
                sku=data.sku,
                name=data.name,
                price=data.price,
                stock=data.stock)
            session.add(product)
            session.commit()
        except IntegrityError as error:
            session.rollback()
            e=error.orig.args[0]
            if e==1062:
                raise HTTPException(status_code=409,detail="SKU已存在")
            else:
                raise
        result=get_product(product.sku)
    return result


@app.get("/products/{sku}")
def get_product(sku: str,current_user: User = Depends(get_current_user)):
    response_items = {}
    with Session(engine) as session:
        statement=select(Product).where(Product.sku==sku)
        result=session.scalar(statement)
        if result is None:
            raise HTTPException(status_code=404,detail="商品不存在")
        else:
            response_items={
                "id": result.id,
                "sku":result.sku,
                "name":result.name,
                "price":str(result.price),
                "stock":result.stock,
            }
    return response_items




@app.delete("/products/{sku}")
def delete_product(sku: str,current_user: User = Depends(require_admin)):
    with Session(engine) as session:
        product = select(Product).where(Product.sku == sku)
        product=session.scalar(product)
        if product is None:
            raise HTTPException(status_code=404)
        else:
            try:
                session.delete(product)
                session.commit()
            except IntegrityError as error:
                session.rollback()
                if error.orig.args[0] == 1451:
                    raise HTTPException(status_code=409,detail="商品被其他记录引用，不能删除")
                else:
                    raise
    return {"message":"商品已删除","sku":sku}

@app.get("/products")
def get_products(only_in_stock: bool = False,current_user: User = Depends(get_current_user)):
    response_items = []
    with Session(engine) as session:
        statement = select(Product)
        if only_in_stock:
            statement = statement.where(Product.stock>0)
        result=session.scalars(statement)
        products=result.all()
        print(products)
        for product in products:
            response_items.append({
               "id": product.id,
                "sku":product.sku,
                "name":product.name,
                "price":str(product.price),
                "stock":product.stock,
            })
    return response_items

@app.put("/products/{sku}")
def put_product(sku:str,data: ProductUpdate,current_user: User = Depends(require_admin)):
    response_items = {}
    with Session(engine) as session:
        try:
            product = update_product_details(
                session, sku, data.name, data.price
              )
            session.commit()
            logger.info("更新成功 sku=%s",sku)
        except ProductNotFoundError:
            session.rollback()
            logger.warning("商品不存在sku=%s", sku)
            raise HTTPException(status_code=404, detail="商品不存在")

        except Exception:
            session.rollback()
            logger.exception("商品更新失败 sku=%s", sku)
            raise
        response_items = {
            "id": product.id,
            "sku": product.sku,
            "name": product.name,
            "price": str(product.price),
            "stock": product.stock,
        }
        return response_items







@app.get("/products/{sku}/inventory-movements")
def get_inventory_movements(sku: str):
    response_items = {}
    movements=[]

    with Session(engine) as session:
        product=Select(Product).where(Product.sku == sku)
        result=session.scalar(product)
        if result is None:
            raise HTTPException(status_code=404,detail="商品不存在")
        else:
            statement=Select(InventoryMovement).where(InventoryMovement.product_id==result.id)
            result1=session.scalars(statement).all()
            for mv in result1:
                item_dict = {}
                item_dict["change_quantity"]=mv.change_quantity
                item_dict["reason"]=mv.reason
                movements.append(item_dict)
        response_items={
            "sku":sku,
            "stock":result.stock,
            "movements":movements
        }
    return response_items
@app.post("/users/register",status_code=201)
def register_user(user: UserRegister):
    response_item={}
    mima=hash_password(user.password)
    users=User(
        username=user.username,
        hashed_password=mima,
    )
    with Session(engine) as session:
        try:
            session.add(users)
            session.commit()
        except IntegrityError as error:
            session.rollback()
            if error.orig.args[0] == 1062:
                raise HTTPException(status_code=409,detail="用户名已存在")
            else:
                raise

        response_item={
            "id": users.id,
            "username":user.username,
            "role":users.role
        }
        return response_item

@app.post("/users/login")
def login_user(data:UserLogin):
    with Session(engine) as session:
        try:
            db_user=authenticate_user(session,data.username,data.password)
        except ValueError as error:
            raise HTTPException(
                status_code=401,
                detail="用户名或密码错误",
                headers={"WWW-Authenticate": "Bearer"},
            )
        db_result=create_access_token(db_user.id,JWT_SECRET_KEY)
        return {
            "access_token":db_result,
            "token_type":"bearer"
        }

@app.get("/users/me")
def read_current_user(current_user: User = Depends(get_current_user)):
    return {
        "id": current_user.id,
        "username":current_user.username,
        "role":current_user.role
    }
@app.post("/orders",status_code=201)
def CreateOrder(data:OrderCreate,current_user: User = Depends(get_current_user)):
    with Session(engine) as session:
        try:
            order = create_pending_order(session, current_user.id, [item.model_dump() for item in data.items])
            session.commit()
        except Exception as error:
            session.rollback()
            raise
        return {
            "id": order.id,
            "user_id":order.user_id,
            "status":order.status,
            "total_amount":str(order.total_amount),
        }


@app.get("/orders/cursor")
def get_orders_cursor(
    user_id: int = Query(ge=1),
    status: str = Query(pattern="^(PENDING|CONFIRMED|SHIPPED|CANCELLED)$"),
    last_id: int | None = Query(default=None, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    current_user: User = Depends(get_current_user),
):
    with Session(engine) as session:
        try:
            return execute_ai_tool(
                session=session,
                current_user=current_user,
                tool_name="get_user_orders",
                arguments={
                    "user_id": user_id,
                    "status": status,
                    "last_id": last_id,
                    "page_size": page_size,
                },
            )
        except PermissionError as exc:
            raise HTTPException(
                status_code=403,
                detail=str(exc),
            ) from exc

@app.get("/orders/{order_id}")
def get_order(
    order_id: int,
    current_user: User = Depends(get_current_user),
):
    with Session(engine) as session:
        return get_order_details(
            session=session,
            order_id=order_id,
            current_user=current_user,
        )


@app.get("/orders/{order_id}/action-preview")
def get_order_action_preview(
    order_id: int,
    action: Literal["CONFIRM", "CANCEL"],
    current_user: User = Depends(get_current_user),
):
    with Session(engine) as session:
        return preview_order_action(session, order_id, current_user, action=action)


@app.post("/orders/{order_id}/action-proposals", status_code=201)
def submit_order_action_proposal(
    order_id: int,
    data: OrderActionProposalCreate,
    current_user: User = Depends(get_current_user),
):
    with Session(engine) as session, session.begin():
        try:
            return create_order_action_proposal(session, order_id, current_user, action=data.action)
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error


from app.order_action_api import order_action_graph_resource, order_action_http_errors, read_order_action_detail
from app.order_action_graph import (
    authorized_order_action_config, resume_order_action_approval_serialized, start_order_action_approval,
)


@app.get("/order-action-proposals/{proposal_id}")
def get_order_action_proposal(
    proposal_id: int = ApiPath(ge=1),
    current_user: User = Depends(get_current_user),
):
    with order_action_http_errors(proposal_id, current_user.id):
        return read_order_action_detail(engine, current_user.id, proposal_id, graph_resource=order_action_graph_resource)


@app.post("/order-action-proposals/{proposal_id}/approval/start")
def start_order_action_proposal(
    data: OrderActionApprovalStart,
    proposal_id: int = ApiPath(ge=1),
    current_user: User = Depends(get_current_user),
):
    with order_action_http_errors(proposal_id, current_user.id):
        authorized_order_action_config(engine, current_user.id, proposal_id)
        with order_action_graph_resource(engine) as graph:
            return start_order_action_approval(engine, graph, current_user.id, proposal_id)


@app.post("/order-action-proposals/{proposal_id}/approval/resume")
def resume_order_action_proposal(
    data: OrderActionApprovalResume,
    proposal_id: int = ApiPath(ge=1),
    current_user: User = Depends(get_current_user),
):
    with order_action_http_errors(proposal_id, current_user.id):
        authorized_order_action_config(engine, current_user.id, proposal_id)
        with order_action_graph_resource(engine) as graph:
            return resume_order_action_approval_serialized(engine, graph, current_user.id, proposal_id, approved=data.approved)


@app.post("/orders/{order_id}/confirm")
def confirm_order(
    order_id: int,
    current_user: User = Depends(get_current_user),
):
    with Session(engine) as session:
        try:
            db_order = apply_order_confirmation(session, order_id, current_user)
            session.commit()
        except Exception:
            session.rollback()
            raise
        return {
            "id": db_order.id,
            "status":db_order.status,
        }

@app.post("/orders/{order_id}/cancel")
def cancel_order(
    order_id: int,
    current_user: User = Depends(get_current_user),
):
    with Session(engine) as session:
        try:
            db_order = apply_order_cancellation(session, order_id, current_user)
            session.commit()
        except Exception:
            session.rollback()
            raise
        return {
            "id": db_order.id,
            "status": db_order.status,
        }

@app.get(
    "/reports/orders/{task_id}/download",
    response_class=FileResponse,
)
def download_order_report(
    task_id: UUID,
    current_user: User = Depends(require_admin),
):

    task_statue=celery_app.AsyncResult(str(task_id))
    if task_statue.state!="SUCCESS":
        raise HTTPException(status_code=409,detail="报表尚未生成成功")
    filename=f"order_{task_id}.xlsx"
    download_file_path=REPORT_DIR / filename
    if download_file_path.is_file()==False:
        raise HTTPException(status_code=404,detail="报表文件不存在")
    return FileResponse(
        path=download_file_path,
        filename=filename,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )

@app.get("/orders")
def get_orders(
    user_id: int = Query(ge=1),
    status: str = Query(pattern="^(PENDING|CONFIRMED|SHIPPED|CANCELLED)$"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    current_user: User = Depends(require_admin),
):
    with Session(engine) as session:
        select_order=list_orders_offset(
            session,
            user_id,
            status,
            page,
        page_size)
        item_liebiao=[]
        for mv in select_order:
            response_item={}
            response_item["id"]=mv.id
            response_item["user_id"]=mv.user_id
            response_item["status"]=mv.status
            response_item["total_amount"]=str(mv.total_amount)
            item_liebiao.append(response_item)
        return {
            "page":page,
            "page_size":page_size,
            "items":item_liebiao,
        }

@app.post("/ai/chat/stream")
def chat_with_ai_stream(
    data: AIChatRequest,
    current_user: User = Depends(get_current_user),
):
    event_stream=stream_inventory_answer(data.question,current_user)
    return ClosingStreamingResponse(
        event_stream,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache"},
    )




def chat_with_ai(
        data:AIChatRequest,
        current_user: User = Depends(get_current_user),
):
    try:
        model_answer=answer_inventory_question(data.question,current_user)
        return model_answer
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc

@app.post("/ai/conversations", status_code=201)
def post_ai_conversation(
    data: AIConversationCreate,
    current_user: User = Depends(get_current_user),
):
    with Session(engine) as session:
        try:
            ai_conversation=create_ai_conversation(session,current_user.id,data.title)
            session.commit()
            return{
                "id": ai_conversation.id,
                "user_id": ai_conversation.user_id,
                "title": ai_conversation.title,
                "created_at": ai_conversation.created_at,
            }
        except Exception:
            session.rollback()
            raise

@app.get("/ai/conversations")
def get_ai_conversations(
    limit: int = Query(default=20, ge=1, le=100),
    current_user: User = Depends(get_current_user),
):
    with Session(engine) as session:
        list_ai_item=list_ai_conversations(session,current_user.id,limit)
        item_list = []
        for mv in list_ai_item:
            response_item = {}
            response_item["id"] = mv.id
            response_item["user_id"] = mv.user_id
            response_item["title"] = mv.title
            response_item["created_at"] = mv.created_at
            item_list.append(response_item)

        return {"items":item_list}

@app.get("/ai/conversations/{conversation_id}")
def get_ai_conversation(
    conversation_id: int = ApiPath(ge=1),
    current_user: User = Depends(get_current_user),
):
    with Session(engine) as session:
        ai_conversation=find_ai_conversation_for_user(session,conversation_id,current_user.id)
        if ai_conversation is None:
            raise HTTPException(status_code=404, detail="会话不存在")
        return ai_conversation

@app.get("/ai/conversations/{conversation_id}/messages")
def get_ai_messages(
    conversation_id: int = ApiPath(ge=1),
    current_user: User = Depends(get_current_user),
):
    with Session(engine) as session:
        user_conversation=find_ai_conversation_for_user(session,conversation_id,current_user.id)
        if user_conversation is None:
            raise HTTPException(status_code=404,detail="会话不存在")
        ai_messages=list_ai_messages(session,conversation_id)
        from app.order_report_intents import report_intents_for_conversation
        saved_intents=report_intents_for_conversation(session,current_user.id,conversation_id)
        message_list=[]
        for mv in ai_messages:
            response_item={}
            response_item["id"]=mv.id
            response_item["conversation_id"]=conversation_id
            response_item["role"]=mv.role
            response_item["content"]=mv.content
            response_item["created_at"]=mv.created_at
            if mv.knowledge_results:
                from app.chat_knowledge import history_knowledge_results
                response_item['knowledge_results']=history_knowledge_results(session,current_user.id,mv.knowledge_results)
            if mv.chat_context:
                response_item["chat_context"]=mv.chat_context
            if mv.role=='assistant' and mv.id in saved_intents:
                response_item['report_intents']=saved_intents[mv.id]
            message_list.append(response_item)
        return {
            "conversation_id": conversation_id,
            "items": message_list,
        }

@app.post("/ai/conversations/{conversation_id}/chat")
def chat_in_ai_conversation(
    data: AIConversationChatRequest,
    conversation_id: int = ApiPath(ge=1),
    current_user: User = Depends(get_current_user),
):
    try:

        result=answer_inventory_question_in_conversation(current_user,conversation_id,data.question,
                                                         request_key=data.request_key,**({"document_id":data.document_id} if data.document_id is not None else {}))

    except AIConversationNotFoundError:
        raise HTTPException(status_code=404, detail="会话不存在")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if result["status"]=="SUCCESS" and result['action'] in ('EXECUTE', 'REPLAY'):
        return result
    else:

        http_status = 409 if result['error_code'] in (
            'CONVERSATION_BUSY', 'REQUEST_KEY_CONFLICT', 'REQUEST_IN_PROGRESS', 'RUN_CANCELLED', 'REPORT_INTENT_REQUEST_CONFLICT'
        ) else 500

        if result["error_code"]=="FORBIDDEN":
            http_status=403
        if result["error_code"]=="INVALID_TOOL_ARGUMENTS":
            http_status=502
        if result["error_code"]=="MODEL_CALL_LIMIT":
            http_status=500
        if result["error_code"]=="QUERY_TIMEOUT":
            http_status=504
        if result["error_code"]=="INTERNAL_ERROR":
            http_status=500

        raise HTTPException(
            status_code=http_status,
            detail={
                "action": result["action"],
                "status": result["status"],
                "run_id": result["run_id"],
                "error_code": result["error_code"],
                "message": result["error_message"],

            },
        )



@app.post("/ai/conversations/{conversation_id}/chat/stream")
async def chat_stream_in_ai_conversation(
    data: AIConversationChatRequest,
    conversation_id: int = ApiPath(ge=1),
    current_user: User = Depends(get_current_user),
):
    # Shield the short admission-to-response handoff; no model work under this scope.
    with CancelScope(shield=True):
        try:
            admission = await run_in_threadpool(start_ai_conversation_run,
                current_user.id, conversation_id, data.question, request_key=data.request_key,**({"document_id":data.document_id} if data.document_id is not None else {}))
        except AIConversationNotFoundError:
            raise HTTPException(status_code=404, detail='会话不存在')

        if admission['action'] != 'EXECUTE':
            if admission['status'] != 'SUCCESS' or admission['action'] != 'REPLAY':
                code = admission['error_code']
                raise HTTPException(status_code=500 if code == 'RUN_FAILED' else 409, detail={
                    'action': admission['action'], 'run_id': admission['run_id'],
                    'status': admission['status'], 'error_code': code,
                    'message': admission['error_message'],
                })

            def replay():
                for result in admission.get('knowledge_results',[])+admission.get('report_intents',[]):
                    yield format_sse_event('tool_result',result)
                yield format_sse_event('text', {'content': admission['answer']})
                yield format_sse_event('done', {'knowledge_results':admission.get('knowledge_results',[]),'chat_context':admission.get('chat_context')})

            return ClosingStreamingResponse(replay(), media_type='text/event-stream', headers={
                'Cache-Control': 'no-cache', 'X-AI-Action': 'REPLAY',
                'X-AI-Run-ID': str(admission['run_id']),
            })

        run_id = admission['run_id']
        claimed_version = admission['execution_version']
        event_stream = None
        try:
            event_stream = stream_inventory_answer(question=data.question, current_user=current_user,
                run_id=run_id, history=admission['history'], claimed_version=claimed_version,
                **({'chat_plan':ChatPlan(**admission['chat_plan'])} if admission.get('chat_plan') else {}))
            return ClosingStreamingResponse(event_stream, media_type='text/event-stream', headers={
                'Cache-Control': 'no-cache', 'X-AI-Action': 'EXECUTE', 'X-AI-Run-ID': str(run_id),
            }, on_close=lambda status: finish_unconsumed_ai_stream(run_id, claimed_version, status))
        except BaseException:
            try:
                if event_stream is not None:
                    event_stream.close()
                finish_unconsumed_ai_stream(run_id, claimed_version, 'FAILED')
            except Exception:
                logger.exception('响应构造失败后的收尾失败')
            raise




@app.post("/documents", status_code=201)
def upload_document(
    title: str = Form(..., min_length=1, max_length=100),
    purpose: Literal["KNOWLEDGE", "PURCHASE_ORDER"] = Form(...),
    upload: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
):
    """保存上传文件，并创建文档和第一版记录。"""
    transform_title=title.strip()
    if transform_title=="":
        raise HTTPException(status_code=422,detail="标题不能为空")
    try:
        file_info = save_uploaded_file(upload, DOCUMENT_STORAGE_ROOT)
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail=str(exc),
        ) from exc

    commit_started = False

    try:
        with Session(engine) as session:
            version = create_document_records(
                session=session,
                user_id=current_user.id,
                title=transform_title,
                purpose=purpose,
                file_info=file_info,
            )

            version_list = {
                "document_id": version.document_id,
                "version_id": version.id,
                "version_number": version.version_number,
                "original_filename": version.original_filename,
                "file_size": version.file_size,
                "parse_status": version.parse_status,
            }

            commit_started = True
            session.commit()

    except Exception as exc:
        logger.exception(
            "保存文档记录失败，存储文件=%s",
            file_info["storage_path"],
        )

        if not commit_started:
            try:
                full_path = (
                    DOCUMENT_STORAGE_ROOT / file_info["storage_path"]
                )
                full_path.unlink(missing_ok=True)
            except OSError:
                logger.exception(
                    "清理上传文件失败，存储文件=%s",
                    file_info["storage_path"],
                )
        else:
            logger.error(
                "已进入提交阶段，保留文件供核对，存储文件=%s",
                file_info["storage_path"],
            )

        raise HTTPException(
            status_code=500,
            detail="文档上传失败",
        ) from exc

    return version_list

@app.post("/purchase-documents", status_code=201)
def upload_purchase_document(
    title: str = Form(..., min_length=1, max_length=100),
    upload: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
):
    return upload_document(title, "PURCHASE_ORDER", upload, current_user)


def _require_owned_purchase_document(statement, user):
    with Session(engine) as session:
        exists = session.scalar(statement.where(Document.user_id == user.id, Document.purpose == "PURCHASE_ORDER"))
    if exists is None:
        raise HTTPException(404, "采购单不存在或无权访问")


def _purchase_document_access(document_id: int = ApiPath(ge=1), current_user: User = Depends(get_current_user)):
    _require_owned_purchase_document(select(Document.id).where(Document.id == document_id), current_user)


def _purchase_version_access(document_version_id: int = ApiPath(ge=1), current_user: User = Depends(get_current_user)):
    _require_owned_purchase_document(select(Document.id).join(DocumentVersion)
                                     .where(DocumentVersion.id == document_version_id), current_user)


def _purchase_run_access(processing_run_id: int = ApiPath(ge=1), current_user: User = Depends(get_current_user)):
    _require_owned_purchase_document(select(Document.id).join(DocumentVersion).join(DocumentProcessingRun)
                                     .where(DocumentProcessingRun.id == processing_run_id), current_user)


@app.post("/purchase-documents/{document_id}/versions", status_code=201, dependencies=[Depends(_purchase_document_access)])
@app.post("/documents/{document_id}/versions", status_code=201)
def upload_document_version(
    document_id: int = ApiPath(ge=1),
    upload: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
):
    """为本人已有文档上传新文件，并创建下一版本。"""

    # 1. 先检查归属，检查完成后关闭 Session。
    with Session(engine) as session:
        document = session.get(Document, document_id)

        if document is None or document.user_id != current_user.id:
            raise HTTPException(
                status_code=404,
                detail="文档不存在",
            )

    # 2. 保存新文件。文件校验失败返回422。
    try:
        upload_new_document = save_uploaded_file(
            upload,
            DOCUMENT_STORAGE_ROOT,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail=str(exc),
        ) from exc
    except Exception as exc:
        logger.exception("保存文档新版本文件失败")

        raise HTTPException(
            status_code=500,
            detail="文档新版本上传失败",
        ) from exc

    commit_started = False

    # 3. 创建版本记录，并提交事务。
    try:
        with Session(engine) as session:
            new_version = create_document_version(
                session,
                current_user.id,
                document_id,
                upload_new_document,
            )

            if new_version is None:
                raise HTTPException(
                    status_code=404,
                    detail="文档不存在",
                )

            # 提交前读取对象属性，整理好返回数据。
            response_dict = {
                "document_id": new_version.document_id,
                "version_id": new_version.id,
                "version_number": new_version.version_number,
                "original_filename": new_version.original_filename,
                "file_size": new_version.file_size,
                "parse_status": new_version.parse_status,
            }

            commit_started = True
            session.commit()

    except Exception as exc:
        if not commit_started:
            # 尚未进入提交阶段，清理本次保存的新文件。
            try:
                full_path = (
                    DOCUMENT_STORAGE_ROOT
                    / upload_new_document["storage_path"]
                )
                full_path.unlink(missing_ok=True)

            except OSError:
                logger.exception(
                    "清理新版本文件失败，存储文件=%s",
                    upload_new_document["storage_path"],
                )
        else:
            # 提交异常时结果可能尚未确认，保留文件供核对。
            logger.error(
                "已进入提交阶段，保留新版本文件供核对，存储文件=%s",
                upload_new_document["storage_path"],
            )

        # 保留前面主动抛出的404。
        if isinstance(exc, HTTPException):
            raise

        logger.exception(
            "保存文档新版本记录失败，存储文件=%s",
            upload_new_document["storage_path"],
        )

        raise HTTPException(
            status_code=500,
            detail="文档新版本上传失败",
        ) from exc

    return response_dict









@app.post("/purchase-document-versions/{document_version_id}/process", status_code=202, dependencies=[Depends(_purchase_version_access)])
@app.post(
    "/document-versions/{document_version_id}/process",
    status_code=202,
)
def start_document_processing(
    document_version_id: int = ApiPath(ge=1),
    current_user: User = Depends(get_current_user),
):
    """校验版本归属，创建处理记录，并投递后台解析任务。"""
    with Session(engine) as session:
        create_task=create_document_processing_run(session,current_user.id,document_version_id)
        if create_task is None:
            raise HTTPException(status_code=404,detail="文档版本不存在")
        process_id=create_task.id
        session.commit()
    try:
        task=process_document_version.delay(document_version_id,process_id)
    except TaskPublishError as exc:
        logger.exception(
            f"解析任务投递失败，处理编号={process_id}"
        )
        raise HTTPException(
            status_code=503,
            detail={
                "processing_run_id": process_id,
                "message": "任务投递结果未确认，请根据处理编号核对状态",
            },
        ) from exc
    return {
        "document_version_id": document_version_id,
        "processing_run_id": process_id,
        "task_id": task.id,
    }

@app.get("/documents")
def get_documents(
    last_id: int | None = Query(default=None, ge=1),
    limit: int = Query(default=20, ge=1, le=100),
    title: str | None = Query(default=None, max_length=100),
    current_user: User = Depends(get_current_user),
):
    """分页查询当前登录用户的文档列表。"""
    with Session(engine) as session:
        result=list_user_documents(session,current_user.id,last_id,limit,**({"title":title} if title else {}))
    return result

@app.get("/purchase-processing-runs/{processing_run_id}", dependencies=[Depends(_purchase_run_access)])
@app.get("/document-processing-runs/{processing_run_id}")
def get_document_processing_run(
    processing_run_id: int = ApiPath(ge=1),
    current_user: User = Depends(get_current_user),
):
    """查询当前登录用户的一次文档解析状态。"""
    with Session(engine) as session:
        result = get_document_processing_status(
            session,
            current_user.id,
            processing_run_id,
        )
        if result is None:
            raise HTTPException(status_code=404,detail="处理记录不存在")
        return result


@app.get("/purchase-document-versions/{document_version_id}/file", dependencies=[Depends(_purchase_version_access)])
@app.get("/document-versions/{document_version_id}/file")
def download_document_file(
    document_version_id: int = ApiPath(ge=1),
    current_user: User = Depends(get_current_user),
):
    """校验文档归属，下载该版本的原文件。"""
    with Session(engine) as session:
        version=session.get(DocumentVersion,document_version_id)
        if version is None:
            raise HTTPException(status_code=404,detail="文档版本不存在")
        document=session.get(Document,version.document_id)
        if document is None or document.user_id != current_user.id:
            raise HTTPException(status_code=404,detail="文档版本不存在")
        stored_name = version.storage_path
        original_filename = version.original_filename
    storage_root = DOCUMENT_STORAGE_ROOT.resolve()
    full_path = (storage_root / stored_name).resolve()

    if not full_path.is_relative_to(storage_root):
        raise HTTPException(status_code=404, detail="原文件不存在")

    if not full_path.is_file():
        raise HTTPException(status_code=404, detail="原文件不存在")
    return FileResponse(
        path=full_path,
        filename=original_filename,
        media_type="application/octet-stream",
    )
@app.get("/purchase-processing-runs/{processing_run_id}/result", dependencies=[Depends(_purchase_run_access)])
@app.get("/document-processing-runs/{processing_run_id}/result")
def get_document_parse_result(
    processing_run_id: int = ApiPath(ge=1),
    current_user: User = Depends(get_current_user),
):
    """校验归属，读取某次成功解析的 JSON 结果。"""
    with Session(engine) as session:
        result = get_document_processing_status(
            session,
            current_user.id,
            processing_run_id,
        )
        if result is None:
            raise HTTPException(status_code=404,detail="处理记录不存在")
        if result["status"]!="SUCCESS":
            raise HTTPException(status_code=409,detail="解析未成功，暂无结果")
        processing_path=session.get(DocumentProcessingRun,processing_run_id)
        if (
                processing_path.result_path is None
                or processing_path.result_path.strip() == ""
        ):
            raise HTTPException(status_code=500, detail="解析结果不可用")
        stored_name=processing_path.result_path
    storage_root = DOCUMENT_RESULT_ROOT.resolve()
    full_path = (storage_root / stored_name).resolve()
    if not full_path.is_relative_to(storage_root):
        raise HTTPException(status_code=404, detail="解析结果文件不存在")

    if not full_path.is_file():
        raise HTTPException(status_code=404, detail="解析结果文件不存在")
    return FileResponse(
        path=full_path,
        media_type="application/json",
    )


@app.get("/purchase-order-reviews/{review_id}")
def read_purchase_order_review(review_id: int = ApiPath(ge=1), current_user: User = Depends(get_current_user)):
    try:
        return get_purchase_order_review_detail(current_user.id, review_id)
    except LookupError as error:
        raise HTTPException(status_code=404, detail="审核记录不存在或无权查看") from error
    except (ValueError, OSError) as error:
        raise HTTPException(status_code=500, detail="审核详情或原文暂不可用") from error


@app.post("/purchase-order-reviews/{review_id}/revisions", status_code=201)
def save_purchase_order_revision(
    data: PurchaseOrderRevisionRequest,
    review_id: int = ApiPath(ge=1),
    current_user: User = Depends(get_current_user),
):
    try:
        return revise_purchase_order_review(
            current_user.id, review_id, expected_revision=data.expected_revision,
            line_number=data.line_number, changes=data.changes.model_dump(exclude_unset=True),
        )
    except PurchaseOrderRevisionConflictError as error:
        raise HTTPException(status_code=409, detail={"error_code": "REVIEW_REVISION_CONFLICT", "message": str(error)}) from error
    except LookupError as error:
        raise HTTPException(status_code=404, detail="审核记录不存在或无权修改") from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail="修订内容或当前审核状态不符合要求") from error


@app.post("/purchase-order-reviews/{review_id}/decision")
def submit_purchase_order_decision(
    data: PurchaseOrderDecisionRequest,
    review_id: int = ApiPath(ge=1),
    current_user: User = Depends(get_current_user),
):
    try:
        return decide_purchase_order_review(
            current_user.id, review_id, expected_revision=data.expected_revision, decision=data.decision,
        )
    except PurchaseOrderRevisionConflictError as error:
        raise HTTPException(status_code=409, detail={"error_code": "REVIEW_REVISION_CONFLICT", "message": str(error)}) from error
    except LookupError as error:
        raise HTTPException(status_code=404, detail="审核记录不存在或无权审核") from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error) or "当前审核状态不允许提交决定") from error


@app.post("/purchase-order-reviews/{review_id}/order", status_code=201,
          responses={200: {"description": "Order already exists"}})
def submit_approved_purchase_order(
    data: ApprovedPurchaseOrderCreateRequest,
    response: Response,
    review_id: int = ApiPath(ge=1),
    current_user: User = Depends(get_current_user),
):
    try:
        result = create_order_from_approved_purchase_order(
            current_user.id, review_id, expected_revision=data.expected_revision,
        )
    except PurchaseOrderRevisionConflictError as error:
        raise HTTPException(
            status_code=409,
            detail={"error_code": "REVIEW_REVISION_CONFLICT", "message": str(error) or "审核修订版本已变化，请刷新后再建单"},
        ) from error
    except LookupError as error:
        raise HTTPException(status_code=404, detail="审核记录不存在或无权建单") from error
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error) or "当前审核状态不允许建单") from error

    response.status_code = 201 if result["created"] else 200
    return result


# 第27课：身份取自现有认证依赖，模型与向量配置仍由现有服务负责。
from app.rag_service import answer_knowledge_question, KnowledgeSourcesChangedError
from ollama import ResponseError as KnowledgeModelError
from httpx import HTTPError as KnowledgeHTTPError
from qdrant_client.http.exceptions import UnexpectedResponse, ResponseHandlingException


class KnowledgeQuestion(BaseModel):
    model_config = {"extra": "forbid"}
    question: str = Field(min_length=1, max_length=500)


@app.post('/knowledge/query')
def query_knowledge(data: KnowledgeQuestion, current_user: User = Depends(get_current_user)):
    if not data.question.strip():
        raise HTTPException(status_code=422, detail='问题不能为空')
    try:
        return answer_knowledge_question(current_user.id, data.question)
    except KnowledgeSourcesChangedError as exc:
        raise HTTPException(status_code=409, detail='资料版本已变化，请重新查询') from exc
    except ValueError as exc:
        logger.exception('知识回答格式校验失败')
        raise HTTPException(status_code=502, detail='模型回答不符合约定，请重试') from exc
    except (KnowledgeModelError, KnowledgeHTTPError, UnexpectedResponse, ResponseHandlingException, RuntimeError) as exc:
        logger.exception('知识查询依赖暂不可用')
        raise HTTPException(status_code=503, detail='知识查询暂不可用，请稍后重试') from exc



if __name__ == "__main__":
    with Session(engine) as session:

        create_product()
        get_inventory_movements("P444")
        product=Select(Product).where(Product.sku == "P444")
        result=session.scalar(product)
        stock_before=result.stock
        statement=Select(InventoryMovement).where(result.id == InventoryMovement.product_id)
        result1=session.scalars(statement)
        inventory_before=len(result1.all())
        try:
           restock_product(session,result.id,0,"测试")
        except IntegrityError as error:
            session.rollback()
            raise HTTPException(status_code=422)

    with Session(engine) as session:
        select(Product).where(Product.sku == "P444")
        result=session.scalar(Product)
        assert result.stock==stock_before
        statement=select(InventoryMovement).where(result.id == InventoryMovement.id)
        result1=session.scalars(statement)
        te=len(result1.all())
        assert te==inventory_before



from app.okki_connector import build_okki_router
app.include_router(build_okki_router(get_current_user))
from app.read_only_catalog import build_read_only_catalog_router
app.include_router(build_read_only_catalog_router(engine,get_current_user))
