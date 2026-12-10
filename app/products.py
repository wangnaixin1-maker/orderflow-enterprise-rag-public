
def build_product(sku,name,stock):
    if stock<0:
        raise ValueError("初始库存不能为负数")
    products={
        "sku":sku,
        "name":name,
        "stock":stock,
    }



    return products


def list_products_cursor(session, *, q='', last_id=None, page_size=20):
    """Bounded read matching the existing authenticated product visibility."""
    from sqlalchemy import select,or_
    from app.models import Product
    statement=select(Product)
    if q:statement=statement.where(or_(Product.sku.contains(q,autoescape=True),Product.name.contains(q,autoescape=True)))
    if last_id is not None:statement=statement.where(Product.id<last_id)
    return list(session.scalars(statement.order_by(Product.id.desc()).limit(page_size)))



