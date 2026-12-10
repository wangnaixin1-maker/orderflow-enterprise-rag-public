from requests import Session

from app.product_repository import find_product_by_sku
from app.purchase_order_schemas import PurchaseOrderExtraction


def check_purchase_order_quality(
    extraction: PurchaseOrderExtraction,
    products_by_sku: dict[str, dict],
) -> dict:
    if not extraction.items:
        return {
            "passed": False,
            "issues": [
                {"line_number": None, "field": "items", "code": "NO_ITEMS"},
            ],
        }

    issues = []
    seen_skus: set[str] = set()

    for line_number, item in enumerate(extraction.items, start=1):
        sku = item.sku
        quantity = item.quantity

        sku_code = None
        if sku is None:
            sku_code = "MISSING_SKU"
        else:
            product = products_by_sku.get(sku)
            if product is None:
                sku_code = "SKU_NOT_FOUND"
            elif product["is_active"] is False:
                sku_code = "SKU_INACTIVE"

        if sku_code is not None:
            issues.append({
                "line_number": line_number,
                "field": "sku",
                "code": sku_code,
            })

        quantity_code = None
        if quantity is None:
            quantity_code = "MISSING_QUANTITY"
        elif quantity <= 0:
            quantity_code = "INVALID_QUANTITY"

        if quantity_code is not None:
            issues.append({
                "line_number": line_number,
                "field": "quantity",
                "code": quantity_code,
            })

        if sku is not None:
            if sku in seen_skus:
                issues.append({
                    "line_number": line_number,
                    "field": "sku",
                    "code": "DUPLICATE_SKU",
                })
            else:
                seen_skus.add(sku)

    return {"passed": not issues, "issues": issues}


from sqlalchemy.orm import Session

from app.database import engine
from app.product_repository import find_product_by_sku


def check_purchase_order_quality_from_db(
    extraction: PurchaseOrderExtraction,
) -> dict:
    products_by_sku = {}
    queried_skus: set[str] = set()

    with Session(engine) as session:
        for item in extraction.items:
            sku = item.sku
            if sku is None or sku in queried_skus:
                continue

            queried_skus.add(sku)
            product = find_product_by_sku(session, sku)

            if product is not None:
                products_by_sku[sku] = {
                    "is_active": product.is_active,
                }

    return check_purchase_order_quality(extraction, products_by_sku)