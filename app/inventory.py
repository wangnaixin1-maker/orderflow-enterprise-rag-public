from sqlalchemy.orm import Session
from app.models import Product, InventoryMovement
def restock_product(session: Session, product_id: int,quantity: int,reason:str)->Product:
    if quantity<=0:
         raise ValueError("入库数量必须大于零")
    else:
        product=get_product(session, product_id)
        product.stock=quantity+product.stock
        movement=InventoryMovement(
            product_id=product_id,
            change_quantity=quantity,
            reason=reason,
        )
        session.add(movement)

    return product

def get_product(session: Session,product_id: int ) -> Product:
    product=session.get(Product, product_id)
    if product is None:
        raise ValueError("商品不存在")
    else:
        return product