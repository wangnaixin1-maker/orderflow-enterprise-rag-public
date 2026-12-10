from sqlalchemy import Select
from sqlalchemy.orm import Session
from app.models import Product


def find_product_by_sku(session: Session, sku: str):
    db_select_stock = Select(Product).where(Product.sku == sku)
    db_scalar_sku = session.scalar(db_select_stock)
    if db_scalar_sku is None:
        return None
    else:
        return db_scalar_sku