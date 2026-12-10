"""Deterministic fixtures, restricted to orderflow_incident_lab.

No API/worker/JWT imports or schema changes. Keep the local write-ahead journal
until cleanup: it is the ownership record for tables without batch columns.
"""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
from decimal import Decimal
import hashlib
import json
import math
import os
from pathlib import Path
import random
import re
import sys
import time

from sqlalchemy import delete, func, insert, inspect, select, text, update
from sqlalchemy.exc import SQLAlchemyError

from app.models import InventoryMovement, Order, OrderItem, Product, User

TARGET_DB = "orderflow_incident_lab"
VERSION = 1
TABLES = {
    "users": User.__table__,
    "products": Product.__table__,
    "orders": Order.__table__,
    "order_items": OrderItem.__table__,
    "inventory_movements": InventoryMovement.__table__,
}
DELETE_ORDER = ("order_items", "inventory_movements", "orders", "products", "users")
STATUS_WEIGHTS = {"PENDING": 40, "CONFIRMED": 35, "SHIPPED": 15, "CANCELLED": 10}
RULES = {
    "status_percent": STATUS_WEIGHTS,
    "users": "80% of draws target the first ceil(20% * users) users",
    "products": "70% of draws target the first ceil(10% * products) products; distinct per order",
    "items": "2 or 3 distinct active products, quantity 1..5; Decimal price snapshots",
    "stock": "opening = all CONFIRMED/SHIPPED demand + deterministic buffer 50..200",
    "cancelled": "cancelled from PENDING; no stock movements",
}
DEFAULT_MANIFEST_DIR = Path(__file__).resolve().parents[1] / ".incident-data"
MAX_BATCH_LENGTH = 20  # lab_ + batch + _p000000 must fit products.sku VARCHAR(32).
PAGING_OFFSETS = (0, 1000, 10000, 50000, 90000)
PAGING_INDEX = "idx_orders_user_status_id"


class SeedError(Exception):
    pass


def log(message):
    print(message, flush=True)


def atomic_json(path, value):
    """Flush a same-directory temporary file, then atomically replace the journal."""
    path = Path(path)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as stream:
        json.dump(value, stream, ensure_ascii=False, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def read_json(path):
    with Path(path).open(encoding="utf-8") as stream:
        return json.load(stream)


def check_target(connection):
    actual = connection.scalar(text("SELECT DATABASE()"))
    if actual != TARGET_DB:
        raise SeedError(f"拒绝操作：SELECT DATABASE()={actual!r}，必须是 {TARGET_DB}")
    return actual


def identity(connection):
    url = connection.engine.url
    return {"database": check_target(connection), "host": url.host,
            "port": url.port, "username": url.username}


def order_index_audit(connection, required=False):
    """Read and acknowledge the manual index; never issue index DDL."""
    check_target(connection)
    indexes = inspect(connection).get_indexes("orders")
    known = next((index for index in indexes if index["name"] == PAGING_INDEX), None)
    if known and (known["column_names"] != ["user_id", "status", "id"] or known["unique"]):
        raise SeedError(f"{PAGING_INDEX} 的实际定义不是非唯一 (user_id, status, id)；停止操作。")
    if required and known is None:
        raise SeedError(f"未找到预期的手工索引 {PAGING_INDEX}；本工具不会创建或删除索引。")
    return {"database": TARGET_DB, "table": "orders", "indexes": indexes,
            "known_manual_index": known, "schema_changes": "none"}


@contextmanager
def lab_lock(connection):
    check_target(connection)
    acquired = connection.scalar(text("SELECT GET_LOCK(:name, 0)"),
                                 {"name": "orderflow_incident_lab_seed_v1"})
    connection.commit()
    if acquired != 1:
        raise SeedError("另一个演练数据工具正在运行；本次没有写入。")
    try:
        yield
    finally:
        connection.rollback()
        connection.execute(text("SELECT RELEASE_LOCK(:name)"),
                           {"name": "orderflow_incident_lab_seed_v1"})
        connection.commit()


def chunks(values, size=1000):
    for offset in range(0, len(values), size):
        yield values[offset:offset + size]


def row_digest(table, row):
    # Stock evolves in later chunks; validation reconciles it with movements.
    fields = {column.name: row[column.name] for column in TABLES[table].columns
              if not (table == "products" and column.name == "stock")}
    payload = json.dumps(fields, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


def fetch_rows(connection, table, ids, lock=False):
    rows = []
    for group in chunks(ids):
        statement = select(TABLES[table]).where(TABLES[table].c.id.in_(group))
        if lock:
            statement = statement.with_for_update()
        rows.extend(dict(row) for row in connection.execute(statement).mappings())
    return rows


def load_ownership(folder, connection, allow_missing=False, lock=False):
    """Reconcile prepared/committed chunks with DB state after a possible crash."""
    owned = {name: {} for name in TABLES}
    missing = Counter()
    drift = []
    for path in sorted(folder.glob("chunk-*.json")):
        journal = read_json(path)
        for name, entries in journal["rows"].items():
            expected = {entry["id"]: entry["sha256"] for entry in entries}
            if owned[name].keys() & expected.keys():
                raise SeedError(f"清单存在重复 ID：{name} / {path.name}")
            rows = fetch_rows(connection, name, list(expected), lock=lock)
            for row in rows:
                if row_digest(name, row) != expected[row["id"]]:
                    if lock:
                        raise SeedError(f"数据已变更或 ID 被复用：{name}.id={row['id']}；停止操作。")
                    drift.append(f"{name}.id={row['id']}")
                owned[name][row["id"]] = row
            absent = len(expected) - len(rows)
            missing[name] += absent
            if absent and journal["state"] == "committed" and not allow_missing and lock:
                raise SeedError(f"已提交清单缺失记录：{name} 缺 {absent} 条；停止操作。")
    return owned, dict(missing), drift


def commit_chunk(connection, folder, number, label, writer):
    """Journal allocated IDs BEFORE commit; a crash cannot hide committed ownership."""
    path = folder / f"chunk-{number:06d}.json"
    if path.exists():
        raise SeedError(f"清单文件已存在：{path}；请先 cleanup。")
    with connection.begin():
        check_target(connection)
        ids = writer()
        journal = {"state": "prepared", "label": label, "rows": {}}
        for name, values in ids.items():
            journal["rows"][name] = [
                {"id": row["id"], "sha256": row_digest(name, row)}
                for row in fetch_rows(connection, name, values)
            ]
        atomic_json(path, journal)
    journal["state"] = "committed"
    atomic_json(path, journal)


def insert_rows(connection, model, rows):
    """Retrieve each PK; never infer contiguous AUTO_INCREMENT IDs."""
    result = []
    for row in rows:
        row_id = connection.execute(insert(model), row).inserted_primary_key[0]
        result.append(row_id)
    return result


def parameters(args):
    params = {"seed": args.seed, "users": args.users, "products": args.products,
              "orders": args.orders, "batch_size": args.batch_size}
    # Keep legacy manifests and default generator output unchanged.
    if args.deep_pending_orders:
        params.update(deep_pending_orders=args.deep_pending_orders, deep_user_index=args.deep_user_index)
    return params


def normalized_parameters(params):
    result = dict(params)
    result.setdefault("deep_pending_orders", 0)
    result.setdefault("deep_user_index", 1)
    return result


def generator_rules(params):
    rules = dict(RULES)
    if params.get("deep_pending_orders", 0):
        rules.pop("status_percent")
        rules["reserved_pending_orders"] = params["deep_pending_orders"]
        rules["deep_user_index"] = params["deep_user_index"]
        rules["remaining_status_percent"] = dict(STATUS_WEIGHTS)
        rules["users"] = ("Reserved PENDING orders belong only to the designated batch user; "
                          "remaining orders exclude that user, with 80% draws to the first "
                          "ceil(20% * remaining users) others and 20% draws to all others.")
    return rules


def build_plan(params):
    rng = random.Random(params["seed"])
    prices = [Decimal(rng.randint(100, 50000)) / 100 for _ in range(params["products"])]
    buffers = [rng.randint(50, 200) for _ in prices]
    reserved = params.get("deep_pending_orders", 0)
    deep_user = params.get("deep_user_index", 1)
    remaining = params["orders"] - reserved
    statuses = []
    for status, percent in STATUS_WEIGHTS.items():
        statuses.extend([status] * (remaining * percent // 100))
    statuses.extend(["PENDING"] * (remaining - len(statuses)))
    if reserved:
        statuses = [("PENDING", True)] * reserved + [(status, False) for status in statuses]
    rng.shuffle(statuses)
    demand = [0] * len(prices)
    plans = []
    hot_users = math.ceil(params["users"] * .2)
    hot_products = math.ceil(params["products"] * .1)
    other_users = [index for index in range(params["users"]) if index != deep_user]

    def choose(size, hot, probability):
        return rng.randrange(hot if rng.random() < probability else size)

    for entry in statuses:
        if reserved:
            status, is_reserved = entry
            user = (deep_user if is_reserved else other_users[
                choose(len(other_users), math.ceil(len(other_users) * .2), .8)])
        else:
            status = entry
            user = choose(params["users"], hot_users, .8)
        count = rng.randint(2, 3)
        selected = []
        while len(selected) < count:
            product = choose(params["products"], hot_products, .7)
            if product not in selected:
                selected.append(product)
        items = [(product, rng.randint(1, 5), prices[product]) for product in selected]
        total = sum((quantity * price for _, quantity, price in items), Decimal("0.00"))
        plans.append({"user": user, "status": status, "items": items, "total": total})
        if status in ("CONFIRMED", "SHIPPED"):
            for product, quantity, _ in items:
                demand[product] += quantity
    return {"prices": prices, "opening": [a + b for a, b in zip(demand, buffers)],
            "orders": plans, "items": sum(len(p["items"]) for p in plans),
            "deductions": sum(len(p["items"]) for p in plans
                              if p["status"] in ("CONFIRMED", "SHIPPED"))}


def reference_errors(connection, owned):
    """Find unowned inbound references, including manually added rows."""
    links = (("orders", "user_id", "users"),
             ("order_items", "order_id", "orders"),
             ("order_items", "product_id", "products"),
             ("inventory_movements", "product_id", "products"))
    errors = []
    for child, column, parent in links:
        for group in chunks(list(owned[parent])):
            statement = select(TABLES[child].c.id, TABLES[child].c[column]).where(
                TABLES[child].c[column].in_(group))
            for row in connection.execute(statement):
                if row.id not in owned[child]:
                    errors.append(f"{child}.id={row.id} -> {parent}.id={row[1]}")
    return errors


def analyze(owned, prefix, params, complete):
    """Check current rows with Decimal arithmetic, independently of the generator."""
    users, products, orders, items, movements = (owned[name] for name in TABLES)
    errors = Counter()
    totals = Counter()
    item_products = set()
    item_counts = Counter()
    user_counts = Counter(order["user_id"] for order in orders.values())
    user_status_counts = Counter((order["user_id"], order["status"]) for order in orders.values())
    product_counts = Counter()
    movement_sum = Counter()
    opening_counts = Counter()
    expected_out = {}
    actual_out = {}
    for row in items.values():
        order = orders.get(row["order_id"])
        product = products.get(row["product_id"])
        if order is None or product is None:
            errors["broken_foreign_keys"] += 1
        if row["quantity"] <= 0 or row["unit_price"] < 0:
            errors["invalid_items"] += 1
        if product and not product["is_active"]:
            errors["inactive_order_products"] += 1
        key = (row["order_id"], row["product_id"])
        if key in item_products:
            errors["duplicate_order_products"] += 1
        item_products.add(key)
        totals[row["order_id"]] += row["quantity"] * row["unit_price"]
        item_counts[row["order_id"]] += 1
        product_counts[row["product_id"]] += 1
        if order and order["status"] in ("CONFIRMED", "SHIPPED"):
            reason = f"{prefix}out:{row['order_id']}:{row['product_id']}"
            expected_out[reason] = (row["product_id"], -row["quantity"])
    for row in orders.values():
        if row["user_id"] not in users:
            errors["broken_foreign_keys"] += 1
        if row["status"] not in STATUS_WEIGHTS:
            errors["invalid_status"] += 1
        if totals[row["id"]] != row["total_amount"]:
            errors["amount_mismatch_orders"] += 1
        if item_counts[row["id"]] not in (2, 3):
            errors["invalid_item_count_orders"] += 1
    for row in movements.values():
        pid = row["product_id"]
        if pid not in products:
            errors["broken_foreign_keys"] += 1
        movement_sum[pid] += row["change_quantity"]
        if row["reason"] == f"{prefix}opening:{pid}":
            opening_counts[pid] += 1
            if row["change_quantity"] <= 0:
                errors["invalid_opening_movements"] += 1
        else:
            if row["reason"] in actual_out:
                errors["duplicate_deduction_movements"] += 1
            actual_out[row["reason"]] = (pid, row["change_quantity"])
    errors["deduction_mismatch"] = sum(expected_out.get(key) != actual_out.get(key)
                                       for key in expected_out.keys() | actual_out.keys())
    for row in products.values():
        errors["negative_stock_products"] += row["stock"] < 0
        errors["stock_movement_mismatch_products"] += row["stock"] != movement_sum[row["id"]]
        errors["invalid_opening_movements"] += opening_counts[row["id"]] != 1
        errors["invalid_batch_markers"] += not row["sku"].startswith(prefix)
    for row in users.values():
        errors["invalid_batch_markers"] += not row["username"].startswith(prefix)
    if complete:
        for name, expected in (("users", params["users"]), ("products", params["products"]),
                               ("orders", params["orders"])):
            errors["unexpected_counts"] += len(owned[name]) != expected
        errors["missing_roles"] += not {"admin", "employee"}.issubset(
            {row["role"] for row in users.values()})
    hot_user_ids = set(sorted(users)[:math.ceil(params["users"] * .2)])
    hot_product_ids = set(sorted(products)[:math.ceil(params["products"] * .1)])
    for key in ("amount_mismatch_orders", "negative_stock_products",
                "stock_movement_mismatch_products", "broken_foreign_keys"):
        errors[key] += 0
    report = {
        "counts": {name: len(rows) for name, rows in owned.items()},
        "status_counts": dict(Counter(row["status"] for row in orders.values())),
        "role_counts": dict(Counter(row["role"] for row in users.values())),
        "user_distribution": [
            {"id": row["id"], "username": row["username"], "orders": user_counts[row["id"]],
             "statuses": {status: user_status_counts[row["id"], status] for status in STATUS_WEIGHTS}}
            for row in sorted(users.values(), key=lambda row: row["username"])],
        "top_users": [{"id": uid, "username": users[uid]["username"], "orders": count}
                      for uid, count in user_counts.most_common(10) if uid in users],
        "top_products": [{"id": pid, "sku": products[pid]["sku"], "item_lines": count}
                         for pid, count in product_counts.most_common(10) if pid in products],
        "hot_user_order_share": round(sum(user_counts[i] for i in hot_user_ids) / max(1, len(orders)), 4),
        "hot_product_item_share": round(sum(product_counts[i] for i in hot_product_ids) / max(1, len(items)), 4),
        "errors": dict(errors),
    }
    if params.get("deep_pending_orders", 0):
        username = f"{prefix}u{params['deep_user_index']:06d}"
        selected = [row for row in report["user_distribution"] if row["username"] == username]
        report["deep_paging_user"] = selected[0] if len(selected) == 1 else None
        if complete:
            errors["deep_paging_user_mismatch"] = int(len(selected) != 1)
            if selected:
                errors["deep_paging_pending_mismatch"] = int(
                    selected[0]["statuses"]["PENDING"] != params["deep_pending_orders"]
                    or selected[0]["orders"] != params["deep_pending_orders"])
            report["errors"] = dict(errors)
    return report


def validation(connection, folder, manifest, allow_missing=False, lock=False):
    check_target(connection)
    owned, missing, drift = load_ownership(folder, connection, allow_missing, lock)
    report = analyze(owned, manifest["prefix"], manifest["parameters"],
                     complete=manifest["state"] == "complete")
    references = reference_errors(connection, owned)
    report["external_references"] = references
    report["changed_rows"] = drift
    report["missing_journal_rows"] = missing
    if manifest["state"] == "complete":
        report["errors"]["unexpected_item_count"] = (
            len(owned["order_items"]) != manifest["expected_items"])
        report["errors"]["unexpected_movement_count"] = (
            len(owned["inventory_movements"]) != manifest["expected_movements"])
    report["batch"] = manifest["batch"]
    report["database"] = TARGET_DB
    report["state"] = manifest["state"]
    report["ok"] = (not any(report["errors"].values()) and not references and not drift
                    and not any(missing.values()) and manifest["state"] == "complete")
    return owned, report


def save_report(folder, name, report):
    atomic_json(folder / name, report)
    log(json.dumps(report, ensure_ascii=False, indent=2))


def seed(connection, args, folder):
    params = parameters(args)
    manifest_path = folder / "manifest.json"
    current_identity = identity(connection)
    indexes = order_index_audit(connection, required=bool(params.get("deep_pending_orders")))
    connection.commit()
    if params.get("deep_pending_orders"):
        log("已读取 orders 实际索引：" + json.dumps(indexes, ensure_ascii=False))
    if manifest_path.exists():
        manifest = read_json(manifest_path)
        check_manifest(manifest, args.batch, current_identity)
        recorded, requested = (normalized_parameters(values)
                               for values in (manifest["parameters"], params))
        differences = {key: {"recorded": recorded.get(key), "requested": requested.get(key)}
                       for key in sorted(recorded.keys() | requested.keys())
                       if recorded.get(key) != requested.get(key)}
        if differences:
            raise SeedError("同批次参数不同（改用新批次名）："
                            + json.dumps(differences, ensure_ascii=False))
        if manifest["state"] != "cleaned":
            if manifest["state"] != "complete":
                raise SeedError("批次尚未完成；请先 validate 查看已提交范围，然后 cleanup 再 seed。")
            owned, report = validation(connection, folder, manifest)
            if not report["ok"]:
                save_report(folder, "validation.json", report)
                raise SeedError("重复执行前验证未通过；没有新增记录。")
            password = os.getenv("ORDERFLOW_SEED_PASSWORD")
            if password:
                from app.security import verify_password
                if not verify_password(password, next(iter(owned["users"].values()))["hashed_password"]):
                    raise SeedError("ORDERFLOW_SEED_PASSWORD 与本批已有登录密码不同；没有修改密码。")
            connection.commit()
            log("同一批次、同一参数已存在且验证通过；新增记录数=0。")
            save_report(folder, "validation.json", report)
            return
        archive = folder / f"cleaned-{time.time_ns()}"
        archive.mkdir()
        for old in folder.glob("*.json"):
            old.replace(archive / old.name)
    password = os.getenv("ORDERFLOW_SEED_PASSWORD")
    if not password:
        raise SeedError("首次 seed 需要设置非空 ORDERFLOW_SEED_PASSWORD（不会打印明文）。")
    prefix = f"lab_{args.batch}_"
    for name, column in (("users", "username"), ("products", "sku")):
        if connection.scalar(select(func.count()).select_from(TABLES[name]).where(
                TABLES[name].c[column].startswith(prefix, autoescape=True))):
            raise SeedError(f"发现 {name} 已有同前缀记录但无有效完成清单；拒绝接管。")
    connection.commit()
    folder.mkdir(parents=True, exist_ok=True)
    if list(folder.glob("chunk-*.json")):
        raise SeedError("存在无主写前日志；请保留目录并人工核对，拒绝覆盖。")
    started = time.perf_counter()
    log(f"开始规划批次 {args.batch}，orders={params['orders']}。")
    plan = build_plan(params)
    rules = generator_rules(params)
    manifest = {"version": VERSION, "batch": args.batch, "prefix": prefix,
                "identity": current_identity, "parameters": params, "rules": rules,
                "order_index_audit": indexes,
                "state": "in_progress", "expected_items": plan["items"],
                "expected_movements": params["products"] + plan["deductions"]}
    atomic_json(manifest_path, manifest)
    from app.security import hash_password
    log(f"生成 {args.batch}；状态/热点规则：{json.dumps(rules, ensure_ascii=False)}")
    user_ids, product_ids = [], []
    number = 0
    try:
        for offset in range(0, params["users"], params["batch_size"]):
            values = [{"username": f"{prefix}u{i:06d}", "hashed_password": hash_password(password),
                       "role": "admin" if i % 10 == 0 else "employee"}
                      for i in range(offset, min(offset + params["batch_size"], params["users"]))]

            def write_users():
                values_ids = insert_rows(connection, User, values)
                user_ids.extend(values_ids)
                return {"users": values_ids}

            number += 1
            commit_chunk(connection, folder, number, "users", write_users)
            log(f"已提交 users={len(user_ids)}/{params['users']}，耗时 {time.perf_counter()-started:.2f}s")
        for offset in range(0, params["products"], params["batch_size"]):
            indices = list(range(offset, min(offset + params["batch_size"], params["products"])))

            def write_products():
                values_ids = insert_rows(connection, Product, [
                    {"sku": f"{prefix}p{i:06d}", "name": f"演练商品 {args.batch} {i:06d}",
                     "price": plan["prices"][i], "stock": plan["opening"][i], "is_active": True}
                    for i in indices])
                product_ids.extend(values_ids)
                movement_ids = insert_rows(connection, InventoryMovement, [
                    {"product_id": pid, "change_quantity": plan["opening"][i],
                     "reason": f"{prefix}opening:{pid}"} for i, pid in zip(indices, values_ids)])
                return {"products": values_ids, "inventory_movements": movement_ids}

            number += 1
            commit_chunk(connection, folder, number, "products/opening", write_products)
            log(f"已提交 products={len(product_ids)}/{params['products']}，耗时 {time.perf_counter()-started:.2f}s")
        for offset in range(0, params["orders"], params["batch_size"]):
            order_plans = plan["orders"][offset:offset + params["batch_size"]]

            def write_orders():
                ids = {"orders": [], "order_items": [], "inventory_movements": []}
                deductions = Counter()
                all_items, all_movements = [], []
                for order_plan in order_plans:
                    oid = insert_rows(connection, Order, [{"user_id": user_ids[order_plan["user"]],
                        "status": order_plan["status"], "total_amount": order_plan["total"]}])[0]
                    ids["orders"].append(oid)
                    for index, quantity, price in order_plan["items"]:
                        pid = product_ids[index]
                        all_items.append({"order_id": oid, "product_id": pid,
                                          "quantity": quantity, "unit_price": price})
                        if order_plan["status"] in ("CONFIRMED", "SHIPPED"):
                            deductions[pid] += quantity
                            all_movements.append({"product_id": pid, "change_quantity": -quantity,
                                                  "reason": f"{prefix}out:{oid}:{pid}"})
                ids["order_items"] = insert_rows(connection, OrderItem, all_items)
                ids["inventory_movements"] = insert_rows(connection, InventoryMovement, all_movements)
                for pid, quantity in deductions.items():
                    result = connection.execute(update(Product).where(
                        Product.id == pid, Product.stock >= quantity, Product.is_active.is_(True)
                    ).values(stock=Product.stock - quantity))
                    if result.rowcount != 1:
                        raise SeedError(f"商品 {pid} 库存不足或已停用；当前事务回滚。")
                return ids

            number += 1
            commit_chunk(connection, folder, number, f"orders:{offset}:{offset+len(order_plans)}", write_orders)
            log(f"已提交 orders={offset+len(order_plans)}/{params['orders']}，耗时 {time.perf_counter()-started:.2f}s")
        del plan  # Release the large plan before reading back all persisted rows.
        manifest["state"] = "complete"
        _, report = validation(connection, folder, manifest)
        connection.commit()
        save_report(folder, "validation.json", report)
        if not report["ok"]:
            raise SeedError("生成后的数据库一致性检查失败。")
        manifest["elapsed_seconds"] = round(time.perf_counter() - started, 3)
        manifest["counts"] = report["counts"]
        atomic_json(manifest_path, manifest)
        log(f"完成并验证 {args.batch}，实际耗时 {manifest['elapsed_seconds']}s；清单：{folder}")
    except BaseException:
        connection.rollback()
        manifest["state"] = "incomplete"
        log(f"批次未完成；已提交范围以 {folder} 的 chunk 日志与实际数据库为准。")
        try:
            atomic_json(manifest_path, manifest)
        except OSError:
            log("无法更新批次状态文件；保留现有写前日志，不要删除目录。")
        committed = Counter()
        uncertain = []
        for path in sorted(folder.glob("chunk-*.json")):
            journal = read_json(path)
            if journal["state"] == "committed":
                committed.update({name: len(rows) for name, rows in journal["rows"].items()})
            else:
                uncertain.append(journal["label"])
        log("已确认提交数量：" + json.dumps(committed, ensure_ascii=False))
        log("提交结果需查询数据库核对的事务：" + json.dumps(uncertain, ensure_ascii=False))
        log(f"执行 validate --batch {args.batch} 查看统计；cleanup --batch {args.batch} 清理后重试。")
        raise


def check_manifest(manifest, batch, current_identity):
    if manifest.get("version") != VERSION or manifest.get("batch") != batch:
        raise SeedError("清单版本或批次不匹配；停止操作。")
    if manifest["identity"] != current_identity:
        raise SeedError("清单的主机、账号或数据库与当前连接不一致；停止操作。")


def cleanup(connection, folder, manifest):
    started = time.perf_counter()
    recovering = manifest["state"] in ("cleaning", "cleaned")
    owned, report = validation(connection, folder, manifest, allow_missing=recovering, lock=True)
    if report["external_references"]:
        log(json.dumps(report["external_references"], ensure_ascii=False, indent=2))
        raise SeedError("存在不属于本批的引用；没有删除任何记录。")
    if report["errors"]["stock_movement_mismatch_products"]:
        raise SeedError("本批商品库存与本批流水不一致；请先核对人工变更，停止清理。")
    if any(report["errors"].values()):
        log(json.dumps(report["errors"], ensure_ascii=False))
        raise SeedError("本批数据或清单不完整；停止清理，请先核对 validate 报告。")
    if manifest["state"] == "cleaned":
        if any(report["counts"].values()):
            raise SeedError("已清理清单仍有记录；停止操作。")
        log("本批已经清理，剩余记录数=0。")
        connection.commit()
        return
    # Recover safely if DB commit succeeds but the final manifest update fails.
    manifest["state"] = "cleaning"
    atomic_json(folder / "manifest.json", manifest)
    deleted = {}
    for name in DELETE_ORDER:
        check_target(connection)
        deleted[name] = 0
        for group in chunks(list(owned[name])):
            result = connection.execute(delete(TABLES[name]).where(TABLES[name].c.id.in_(group)))
            deleted[name] += result.rowcount
        log(f"清理事务中 {name}={deleted[name]}，尚未提交")
    connection.commit()
    remaining = {}
    for name in TABLES:
        remaining[name] = len(fetch_rows(connection, name, list(owned[name])))
    connection.commit()
    if any(remaining.values()):
        raise SeedError("清理提交后仍有本批记录；请检查清单和数据库。")
    manifest["state"] = "cleaned"
    atomic_json(folder / "manifest.json", manifest)
    save_report(folder, "cleanup.json", {"batch": manifest["batch"], "database": TARGET_DB,
                "deleted": deleted, "remaining": remaining,
                "elapsed_seconds": round(time.perf_counter() - started, 3), "ok": True})


def paging_samples(connection, folder, manifest, offsets=PAGING_OFFSETS):
    """Export literal SQL from live IDs; preparation only, not a business query API."""
    started = time.perf_counter()
    if not manifest["parameters"].get("deep_pending_orders"):
        raise SeedError("本批没有指定深分页用户；不能导出深分页样本。")
    index_report = order_index_audit(connection, required=True)
    owned, report = validation(connection, folder, manifest)
    del owned
    save_report(folder, "validation.json", report)
    if not report["ok"]:
        raise SeedError("批次验证未通过，未导出分页样本。")
    user = report["deep_paging_user"]
    uid = int(user["id"])
    table = "orderflow_incident_lab.orders"
    condition = f"user_id = {uid} AND status = 'PENDING'"
    selection = f"SELECT id, user_id, status, total_amount FROM {table}"
    actual_pending = connection.scalar(text(f"SELECT COUNT(*) FROM {table} WHERE {condition}"))
    if actual_pending != user["statuses"]["PENDING"]:
        raise SeedError("该用户实际 PENDING 数量与批次验证结果不符；未导出样本。")
    samples = []
    sql_lines = [
        "-- Generated from live database IDs; no EXPLAIN or performance claims.",
        f"-- Batch: {manifest['batch']}; user: {user['username']}; user_id: {uid}",
        f"-- Actual PENDING orders: {actual_pending}; page size: 20; id DESC.",
        "-- Boundary OFFSET queries are preparation only. Keep them out of the cursor API.",
        "",
    ]
    for offset in offsets:
        boundary = None
        boundary_sql = None
        if offset:
            boundary_sql = (f"SELECT id FROM {table} WHERE {condition} "
                            f"ORDER BY id DESC LIMIT 1 OFFSET {offset - 1};")
            boundary = connection.scalar(text(boundary_sql))
            if boundary is None:
                raise SeedError(f"OFFSET {offset} 的上一条记录不存在。")
            boundary = int(boundary)
        offset_sql = (f"{selection} WHERE {condition} "
                      f"ORDER BY id DESC LIMIT 20 OFFSET {offset};")
        cursor_condition = condition + (f" AND id < {boundary}" if boundary is not None else "")
        cursor_sql = f"{selection} WHERE {cursor_condition} ORDER BY id DESC LIMIT 20;"
        offset_rows = connection.execute(text(offset_sql)).all()
        cursor_rows = connection.execute(text(cursor_sql)).all()
        if len(offset_rows) != 20 or offset_rows != cursor_rows:
            raise SeedError(f"OFFSET {offset} 与游标样本不等价或不足 20 条；未导出成功样本。")
        samples.append({"offset": offset, "boundary_id": boundary, "boundary_sql": boundary_sql,
                        "offset_sql": offset_sql, "cursor_sql": cursor_sql,
                        "result_ids": [row.id for row in offset_rows], "equivalent": True})
        sql_lines.append(f"-- OFFSET {offset}")
        if boundary_sql:
            sql_lines.extend(["-- Preparation only: previous row at OFFSET n-1.", boundary_sql,
                              f"-- Actual boundary id: {boundary}"])
        else:
            sql_lines.append("-- First page: no cursor boundary.")
        sql_lines.extend([offset_sql, cursor_sql, ""])
    connection.commit()
    sql_text = "\n".join(sql_lines)
    destination = folder / "paging-samples.sql"
    temporary = destination.with_suffix(".sql.tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(sql_text)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, destination)
    summary = {"batch": manifest["batch"], "database": TARGET_DB,
               "user": user, "actual_pending_orders": actual_pending,
               "batch_counts": report["counts"], "batch_validation_errors": report["errors"],
               "order_index_audit": index_report, "samples": samples,
               "seed_elapsed_seconds": manifest.get("elapsed_seconds"),
               "sample_preparation_seconds": round(time.perf_counter() - started, 3), "ok": True}
    save_report(folder, "paging-samples.json", summary)
    log(f"SQL 样本已保存：{destination}")
    log(sql_text)
    return summary


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("seed", "validate", "cleanup", "paging-samples"):
        command = commands.add_parser(name)
        command.add_argument("--batch", required=True, help="1..20 lowercase ASCII letters/digits/_/-")
        command.add_argument("--manifest-dir", type=Path, default=DEFAULT_MANIFEST_DIR)
        if name == "seed":
            command.add_argument("--seed", type=int, default=20261020)
            command.add_argument("--users", type=int, default=100)
            command.add_argument("--products", type=int, default=1000)
            command.add_argument("--orders", type=int, default=50000)
            command.add_argument("--deep-pending-orders", type=int, default=0,
                                 help="reserve this many PENDING orders for one batch user")
            command.add_argument("--deep-user-index", type=int, default=1,
                                 help="zero-based batch user ordinal, never a database primary key")
            command.add_argument("--batch-size", type=int, default=1000,
                                 help="users/products/orders per commit; children share the transaction")
    args = parser.parse_args(argv)
    if not re.fullmatch(rf"[a-z0-9][a-z0-9_-]{{0,{MAX_BATCH_LENGTH - 1}}}", args.batch):
        parser.error("--batch 必须为 1..20 位小写字母/数字/_/-，首位为字母或数字")
    if args.command == "seed":
        if not 2 <= args.users <= 999999 or not 3 <= args.products <= 999999:
            parser.error("users 必须为 2..999999，products 必须为 3..999999")
        if args.orders <= 0 or not 1 <= args.batch_size <= 10000:
            parser.error("orders 必须大于零，batch-size 必须为 1..10000")
        if not 0 <= args.deep_user_index < args.users:
            parser.error("deep-user-index 必须是本批用户的有效零基序号")
        if args.deep_pending_orders < 0 or (
                args.deep_pending_orders and args.orders - args.deep_pending_orders < 10):
            parser.error("deep-pending-orders 必须非负，并至少给其他用户留 10 张订单以包含其他状态")
        if not args.deep_pending_orders and args.deep_user_index != 1:
            parser.error("deep-user-index 需要与非零 deep-pending-orders 同时设置")
    return args


def main(argv=None):
    args = parse_args(argv)
    started = time.perf_counter()
    try:
        if not os.getenv("ORDERFLOW_DB_PASSWORD"):
            raise SeedError("缺少非空 ORDERFLOW_DB_PASSWORD；未连接数据库，未写入数据。")
        from app.database import engine
        folder = args.manifest_dir.resolve() / args.batch
        with engine.connect() as connection, lab_lock(connection):
            log(f"已核实 SELECT DATABASE()={TARGET_DB}")
            if args.command == "seed":
                seed(connection, args, folder)
            else:
                manifest = read_json(folder / "manifest.json")
                check_manifest(manifest, args.batch, identity(connection))
                connection.commit()
                if args.command == "cleanup":
                    cleanup(connection, folder, manifest)
                elif args.command == "paging-samples":
                    paging_samples(connection, folder, manifest)
                else:
                    _, report = validation(connection, folder, manifest,
                        allow_missing=manifest["state"] in ("cleaned", "cleaning"))
                    connection.commit()
                    if manifest["state"] == "cleaned":
                        report["ok"] = not any(report["counts"].values())
                    save_report(folder, "validation.json", report)
                    if not report["ok"]:
                        raise SeedError("批次验证未通过（未完成的批次也返回非零状态）。")
        log(f"命令总耗时 {time.perf_counter() - started:.3f}s")
        return 0
    except (SeedError, OSError, ValueError, KeyError) as error:
        log(f"失败：{error}")
        return 1
    except SQLAlchemyError as error:
        # Never print SQL parameters, hashes, URLs or credentials from DB exceptions.
        code = getattr(getattr(error, "orig", None), "args", [None])[0]
        log(f"数据库操作失败：{type(error).__name__}，错误码={code if isinstance(code, int) else 'unknown'}。")
        log("当前事务已回滚；已提交数据请按批次清单 validate / cleanup。")
        return 1
    except KeyboardInterrupt:
        log("已中断；当前事务回滚，已提交数据请按批次清单 validate / cleanup。")
        return 130


if __name__ == "__main__":
    sys.exit(main())
