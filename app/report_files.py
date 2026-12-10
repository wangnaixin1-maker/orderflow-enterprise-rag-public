from openpyxl import Workbook


def write_order_report_excel(
    rows: list[dict],
    file_path: str,
) -> str:
    # 由你完成
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "订单报表"
    worksheet.append(["订单ID", "用户ID", "订单状态", "订单总金额"])
    for row in rows:
        id=row["id"]
        user_id=row["user_id"]
        status=row["status"]
        total_price=str(row["total_amount"])
        worksheet.append([id, user_id, status, total_price])
    workbook.save(file_path)
    return str(file_path)
