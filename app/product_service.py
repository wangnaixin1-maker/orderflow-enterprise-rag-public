from decimal import Decimal
from sqlalchemy.orm import Session
from app.models import Product
from app.product_repository import find_product_by_sku


class ProductNotFoundError(Exception):
    pass


def update_product_details(
    session: Session,
    sku: str,
    name: str,
    price: Decimal,
) -> Product:
    db_sku_find = find_product_by_sku(session, sku)

    if db_sku_find is None:
        raise ProductNotFoundError("商品不存在")

    db_sku_find.name = name
    db_sku_find.price = price



    return db_sku_find