from datetime import datetime, timedelta, timezone
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import Select, Update
from sqlalchemy.orm import Session

from app.models import InventoryMovement, Order, OrderActionProposal, OrderItem, Product, User

def create_pending_order(session: Session, user_id: int, items: list[dict[str, int]]) -> Order:
    """Create an order from validated items in the caller's transaction."""
    order = Order(user_id=user_id, status="PENDING", total_amount=Decimal("0.00"))
    session.add(order)
    session.flush()

    for item in items:
        product = session.get(Product, item["product_id"])
        if product is None:
            raise HTTPException(status_code=404, detail="商品不存在")
        if not product.is_active:
            raise HTTPException(status_code=409, detail="商品未启用")

        order_item = OrderItem(
            order_id=order.id,
            product_id=product.id,
            quantity=item["quantity"],
            unit_price=product.price,
        )
        order.total_amount += order_item.quantity * order_item.unit_price
        session.add(order_item)

    return order


def list_orders_cursor(
    session: Session,
    user_id: int,
    status: str,
    last_id: int | None,
    page_size: int,
) -> list[Order]:
    statement = Select(Order).where(
        Order.user_id == user_id,
        Order.status == status,
    )

    if last_id is not None:
        statement = statement.where(Order.id < last_id)

    statement = (
        statement
        .order_by(Order.id.desc())
        .limit(page_size)
    )

    db_scalar = session.scalars(statement).all()
    return db_scalar
def list_orders_offset(
    session: Session,
    user_id: int,
    status: str,
    page: int,
    page_size: int,
) -> list[Order]:

    statement = (
        Select(Order)
        .where(
            Order.user_id == user_id,
            Order.status == status,
        )
        .order_by(Order.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    db_scalar = session.scalars(statement).all()
    return db_scalar


    # 由你完成



def get_order_for_confirmation(
    session: Session,
    order_id: int,
    current_user: User,
) -> Order:
    db_select=Select(Order).where(Order.id == order_id)
    db_scalar=session.scalar(db_select)
    if db_scalar is None:
        raise HTTPException(status_code=404, detail="订单不存在")
    if db_scalar.user_id != current_user.id and current_user.role != "admin":
        raise HTTPException(status_code=403, detail="无权操作该订单")
    if db_scalar.status != "PENDING":
        raise HTTPException(status_code=409, detail="当前订单状态不允许确认")
    return db_scalar

def try_deduct_stock(
    session: Session,
    product_id: int,
    quantity: int,
) -> bool:


    if quantity<=0:
        raise ValueError("扣减数量必须大于零")
    db_update=Update(Product).where(
        Product.id == product_id,
        Product.is_active == True,
        Product.stock>=quantity,
        ).values(stock=Product.stock-quantity)
    db_update_ex=session.execute(db_update)
    if db_update_ex.rowcount<1:
        return False
    else:
        return True


def confirm_order(session: Session, order_id: int, current_user: User) -> Order:
    """Confirm and deduct stock in the caller's transaction."""
    order = get_order_for_confirmation(session, order_id, current_user)
    items = session.scalars(Select(OrderItem).where(OrderItem.order_id == order.id).order_by(OrderItem.id)).all()
    if not items:
        raise HTTPException(status_code=409, detail="订单没有明细，无法确认")

    result = session.execute(
        Update(Order).where(Order.id == order_id, Order.status == "PENDING").values(status="CONFIRMED")
    )
    if result.rowcount != 1:
        raise HTTPException(status_code=409, detail="当前订单状态不允许确认")

    for item in items:
        if not try_deduct_stock(session, item.product_id, item.quantity):
            raise HTTPException(status_code=409, detail="商品不可用或库存不足")
        session.add(InventoryMovement(
            product_id=item.product_id,
            change_quantity=-item.quantity,
            reason="订单确认扣减",
        ))
    return order


def cancel_order(session: Session, order_id: int, current_user: User) -> Order:
    """Cancel and restore stock where needed in the caller's transaction."""
    order = session.get(Order, order_id)
    if order is None:
        raise HTTPException(status_code=404, detail="订单不存在")
    if order.user_id != current_user.id and current_user.role != "admin":
        raise HTTPException(status_code=403, detail="无权管理该订单")
    old_status = order.status
    if old_status not in ("PENDING", "CONFIRMED"):
        raise HTTPException(status_code=409, detail="当前订单状态不允许取消")

    result = session.execute(
        Update(Order).where(Order.id == order_id, Order.status == old_status).values(status="CANCELLED")
    )
    if result.rowcount != 1:
        raise HTTPException(status_code=409, detail="当前订单状态不允许取消")

    if old_status == "CONFIRMED":
        items = session.scalars(Select(OrderItem).where(OrderItem.order_id == order.id)).all()
        for item in items:
            result = session.execute(
                Update(Product).where(Product.id == item.product_id).values(stock=Product.stock + item.quantity)
            )
            if result.rowcount != 1:
                raise HTTPException(status_code=409, detail="库存恢复失败")
            session.add(InventoryMovement(
                product_id=item.product_id,
                change_quantity=item.quantity,
                reason="订单取消恢复",
            ))
    return order


def check_order_confirmation(
    session: Session,
    order_id: int,
    current_user: User,
) -> dict:
    """只读检查订单确认条件，返回检查结论和阻止原因。"""

    # 1. 取得完整订单详情，同时检查订单存在性和查看权限
    details = get_order_details(session, order_id, current_user)

    # 2. 检查订单状态
    if details["status"] != "PENDING":
        return {
            "order_id": order_id,
            "can_confirm": False,
            "reasons": ["当前订单状态不允许确认"],
        }

    # 3. 检查是否有明细
    if not details["items"]:
        return {
            "order_id": order_id,
            "can_confirm": False,
            "reasons": ["订单没有明细，无法确认"],
        }

    # 4. 汇总每个商品需要的总数量
    required_quantities = {}

    for item in details["items"]:
        product_id = item["product_id"]
        quantity = item["quantity"]

        if quantity <= 0:
            return {
                "order_id": order_id,
                "can_confirm": False,
                "reasons": [
                    f"商品 {product_id} 的明细数量必须大于零"
                ],
            }

        if product_id not in required_quantities:
            required_quantities[product_id] = quantity
        else:
            required_quantities[product_id] = (
                required_quantities[product_id] + quantity
            )


    # 5. 根据累计数量，逐个检查商品
    reasons = []

    for product_id in required_quantities:
        required_quantity = required_quantities[product_id]
        product = session.get(Product, product_id)

        if product is None:
            reasons.append(f"商品 {product_id} 不存在")
            continue

        if not product.is_active:
            reasons.append(f"商品 {product_id} 已停用")
            continue

        if product.stock < required_quantity:
            reasons.append(
                f"商品 {product_id} 库存不足，需要 {required_quantity} 件，"
                f"当前库存 {product.stock} 件"
            )

    # 6. 没有阻止原因，才表示当前检查通过
    return {
        "order_id": order_id,
        "can_confirm": len(reasons) == 0,
        "reasons": reasons,
    }



def get_order_details(
    session: Session,
    order_id: int,
    current_user: User,
) -> dict:
    """查询订单详情；仅本人或管理员可查看，所有订单状态均可查询。"""

    select_order=Select(Order).where(Order.id==order_id)
    scalar_order=session.scalar(select_order)
    if scalar_order is None:
        raise HTTPException(status_code=404,detail="订单不存在")
    if scalar_order.user_id!=current_user.id and current_user.role !="admin":
        raise HTTPException(status_code=403,detail="无权查看该订单")
    select_orderitem=Select(OrderItem).where(OrderItem.order_id==order_id)
    scalar_orderitem=session.scalars(select_orderitem).all()
    item_list=[]
    for item in scalar_orderitem:
        response_item={}
        response_item["product_id"]=item.product_id
        response_item["quantity"]=item.quantity
        response_item["unit_price"]=str(item.unit_price)
        item_list.append(response_item)
    return {
            "id": order_id,
            "user_id": scalar_order.user_id,
            "status":scalar_order.status,
            "total_amount":str(scalar_order.total_amount),
            "items": item_list,
        }

def preview_order_action(
    session: Session,
    order_id: int,
    current_user: User,
    *,
    action: str,
) -> dict:
    if action not in ("CONFIRM", "CANCEL"):
        raise ValueError("不支持的订单操作")

    order_detail = get_order_details(session, order_id, current_user)
    expected_status = order_detail["status"]

    if action == "CONFIRM":
        confirmation = check_order_confirmation(session, order_id, current_user)
        target_status = "CONFIRMED"
        can_apply = confirmation["can_confirm"]
        reasons = confirmation["reasons"]
        stock_multiplier = -1
    else:
        target_status = "CANCELLED"
        can_apply = expected_status in ("PENDING", "CONFIRMED")
        reasons = [] if can_apply else ["当前订单状态不允许取消"]
        stock_multiplier = 1 if expected_status == "CONFIRMED" else 0

    stock_changes = []
    if can_apply and stock_multiplier != 0:
        quantity_by_product = {}

        for item in order_detail["items"]:
            product_id = item["product_id"]
            old_quantity = quantity_by_product.get(product_id, 0)
            quantity_by_product[product_id] = old_quantity + item["quantity"]

        for product_id, quantity in quantity_by_product.items():
            stock_changes.append({
                "product_id": product_id,
                "delta": quantity * stock_multiplier,
            })

    return {
        "order_id": order_id,
        "action": action,
        "expected_status": expected_status,
        "target_status": target_status,
        "can_apply": can_apply,
        "reasons": reasons,
        "stock_changes": stock_changes,
    }


def create_order_action_proposal(
    session: Session,
    order_id: int,
    current_user: User,
    *,
    action: str,
) -> dict:
    review=preview_order_action(session,order_id,current_user,action=action)
    if review["can_apply"]==False:
        raise ValueError("当前订单不允许该操作")
    order_detail=get_order_details(session,order_id,current_user)
    snapshot_dict = {
        "preview": review,
        "order": {
            "total_amount": order_detail["total_amount"],
            "items": order_detail["items"],
        },
    }
    action_proposal=OrderActionProposal(
        requester_id=current_user.id,
        order_id=order_id,
        action=action,
        expected_status=review["expected_status"],
        status="PENDING_APPROVAL",
        snapshot=snapshot_dict,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
    )
    session.add(action_proposal)
    session.flush()
    return {
        "proposal_id":action_proposal.id,
        "proposal_status": action_proposal.status,
        "expires_at":(action_proposal.expires_at).isoformat(),
        "preview":review,
    }

from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.models import Order, OrderActionProposal, User


def resolve_order_action_proposal(
    session: Session,
    proposal_id: int,
    current_user: User,
    *,
    approved: bool,
) -> dict:
    """处理申请人对订单操作提案的确认或拒绝，事务由调用方管理。"""

    if type(approved) is not bool:
        raise ValueError("approved 必须是布尔值")
    if type(proposal_id) is not int or proposal_id <= 0:
        raise ValueError("proposal_id 必须是正整数")

    # 1. 锁定提案，确认本次操作人就是原申请人。
    proposal = session.get(
        OrderActionProposal,
        proposal_id,
        with_for_update=True,
    )

    if proposal is None:
        raise LookupError("提案不存在")

    if proposal.requester_id != current_user.id:
        raise LookupError("提案不存在或无权处理")

    # 2. 锁定对应订单，并重新核对当前订单访问权限。
    order_id = proposal.order_id

    order = session.get(
        Order,
        order_id,
        with_for_update=True,
    )

    if order is None:
        raise LookupError("订单不存在")

    order_detail = get_order_details(
        session,
        order_id,
        current_user,
    )

    proposal_status = proposal.status

    # 3. 已处理的提案，只允许重放相同选择。
    if proposal_status == "EXECUTED" and not approved:
        raise ValueError("提案已经执行，不能改为拒绝")

    if proposal_status == "REJECTED" and approved:
        raise ValueError("提案已经拒绝，不能改为同意")

    if proposal_status in ("EXECUTED", "REJECTED"):
        return {
            "proposal_id": proposal.id,
            "proposal_status": proposal_status,
            "order_id": order_id,
            "replayed": True,
        }

    # 4. 尚未处理的提案，必须处于待确认状态且没有过期。
    if proposal_status != "PENDING_APPROVAL":
        raise ValueError("当前提案状态不允许处理")

    if datetime.now(timezone.utc) >= proposal.expires_at:
        raise ValueError("提案已过期")

    # 5. 用户拒绝：只修改提案，不操作订单和库存。
    if not approved:
        proposal.status = "REJECTED"

        return {
            "proposal_id": proposal.id,
            "proposal_status": "REJECTED",
            "order_id": order_id,
            "replayed": False,
        }

    # 6. 用户同意：核对当前订单是否仍与申请时一致。
    if order.status != proposal.expected_status:
        raise ValueError("订单状态已变化，请重新创建提案")

    saved_order = proposal.snapshot["order"]

    if order_detail["total_amount"] != saved_order["total_amount"]:
        raise ValueError("订单金额已变化，请重新创建提案")

    # 每条明细保留商品编号、数量和订单单价。
    # 排序后比较完整列表，保留重复明细，不受返回顺序影响。
    current_items = []

    for item in order_detail["items"]:
        current_items.append(
            (
                item["product_id"],
                item["quantity"],
                item["unit_price"],
            )
        )

    saved_items = []

    for item in saved_order["items"]:
        saved_items.append(
            (
                item["product_id"],
                item["quantity"],
                item["unit_price"],
            )
        )

    current_items.sort()
    saved_items.sort()

    if current_items != saved_items:
        raise ValueError("订单明细已变化，请重新创建提案")

    # 7. 重新预览，检查当前条件是否仍允许执行。
    current_preview = preview_order_action(
        session,
        order_id,
        current_user,
        action=proposal.action,
    )

    if not current_preview["can_apply"]:
        raise ValueError("当前订单已不允许该操作")

    # 8. 按提案保存的动作，执行原有业务函数。
    if proposal.action == "CONFIRM":
        confirm_order(
            session,
            order_id,
            current_user,
        )

    elif proposal.action == "CANCEL":
        cancel_order(
            session,
            order_id,
            current_user,
        )

    else:
        raise ValueError("不支持的订单操作")

    # 9. 业务操作成功后，才把提案标记为已执行。
    proposal.status = "EXECUTED"

    return {
        "proposal_id": proposal.id,
        "proposal_status": "EXECUTED",
        "order_id": order_id,
        "replayed": False,
    }








