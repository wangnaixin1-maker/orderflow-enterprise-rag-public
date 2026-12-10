"""Immutable, version-specific workbooks with authenticated content association."""

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import hmac
from io import BytesIO
import json
import os
from pathlib import Path, PurePosixPath
from uuid import uuid4

from openpyxl import load_workbook

from app.report_files import write_order_report_excel


HEADERS = ["订单ID", "用户ID", "订单状态", "订单总金额"]
DETAIL_HEADERS = ["订单ID", "商品ID", "数量", "下单单价"]
MAX_FILE_BYTES = 64 * 1024 * 1024


class ArtifactError(ValueError):
    pass


def report_root():
    return Path(os.getenv("ORDERFLOW_REPORT_ROOT", str(Path(__file__).resolve().parents[1] / "exports/order_runs"))).resolve()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def relative_path(run):
    return f"run_{run['id']}/v_{run['execution_version']}/orders.xlsx"


def safe_path(relative):
    if type(relative) is not str or "\\" in relative or ":" in relative:
        raise ArtifactError("UNSAFE_REPORT_PATH")
    parts = PurePosixPath(relative)
    if parts.is_absolute() or any(part in {".", ".."} for part in parts.parts):
        raise ArtifactError("UNSAFE_REPORT_PATH")
    root = report_root()
    path = (root / relative).resolve()
    if not path.is_relative_to(root) or path == root:
        raise ArtifactError("UNSAFE_REPORT_PATH")
    return path


def signature(metadata):
    # Reuse the existing server secret source, never a key supplied by a request.
    key = os.environ["ORDERFLOW_JWT_SECRET"].encode("utf-8")
    return hmac.new(key, b"orderflow-report-v1\0" + canonical(metadata), "sha256").hexdigest()


@dataclass(frozen=True)
class Artifact:
    relative: str
    row_count: int
    sha256: str
    data: bytes


def validate_artifact(run, *, require_registered=False):
    expected = relative_path(run)
    relative = run.get("file_path") or expected
    if relative != expected:
        raise ArtifactError("UNSAFE_REPORT_PATH")
    path = safe_path(relative)
    try:
        if not path.is_file():
            raise ArtifactError("REPORT_FILE_MISSING")
        if path.stat().st_size > MAX_FILE_BYTES:
            raise ArtifactError("REPORT_FILE_TOO_LARGE")
        data = path.read_bytes()
    except FileNotFoundError as error:
        raise ArtifactError("REPORT_FILE_MISSING") from error
    except OSError as error:
        raise ArtifactError("REPORT_FILE_UNREADABLE") from error
    digest = sha256(data).hexdigest()
    if require_registered and (run.get("file_sha256") != digest or run.get("row_count") is None):
        raise ArtifactError("REPORT_CHECKSUM_MISMATCH")
    try:
        workbook = load_workbook(BytesIO(data), read_only=True, data_only=False)
        try:
            if workbook.sheetnames not in (["订单报表"], ["订单报表", "订单明细"]):
                raise ValueError("sheets")
            values = list(workbook["订单报表"].values)
            if not values or list(values[0]) != HEADERS:
                raise ValueError("headers")
            rows = [list(row) for row in values[1:]]
            for row in rows:
                if (len(row) != 4 or any(type(x) is not int or x <= 0 for x in row[:2])
                        or row[2] not in {"PENDING", "CONFIRMED", "CANCELLED"} or type(row[3]) is not str):
                    raise ValueError("rows")
            metadata = json.loads(workbook.properties.identifier)
            details = None
            if len(workbook.sheetnames) == 2:
                detail_values = list(workbook["订单明细"].values)
                if not detail_values or list(detail_values[0]) != DETAIL_HEADERS:
                    raise ValueError("detail headers")
                details = [list(row) for row in detail_values[1:]]
                _validate_details(details, {row[0] for row in rows})
        finally:
            workbook.close()
        expected_metadata = dict(run_id=run["id"], execution_version=run["execution_version"],
                                 request_fingerprint=run["request_fingerprint"], row_count=len(rows),
                                 content_sha256=sha256(canonical(rows)).hexdigest())
        if details is not None:
            expected_metadata.update(detail_count=len(details), detail_sha256=sha256(canonical(details)).hexdigest())
        if set(metadata) != {"association", "signature"} or metadata["association"] != expected_metadata:
            raise ValueError("association")
        if not hmac.compare_digest(metadata["signature"], signature(expected_metadata)):
            raise ValueError("signature")
        if require_registered and len(rows) != run["row_count"]:
            raise ValueError("count")
    except Exception as error:
        # Workbook parsers have several exception types. Do not expose their messages.
        raise ArtifactError("INVALID_REPORT_FILE") from error
    return Artifact(relative, len(rows), digest, data)


def _validate_details(details, order_ids):
    for row in details:
        if (len(row) != 4 or any(type(value) is not int or value <= 0 for value in row[:3])
                or row[0] not in order_ids or type(row[3]) is not str):
            raise ValueError("detail row")
        try:
            price = Decimal(row[3])
        except InvalidOperation as error:
            raise ValueError("detail price") from error
        if not price.is_finite() or price < 0:
            raise ValueError("detail price")


def write_artifact(run, rows, *, details=None, still_current=lambda: True):
    final = safe_path(relative_path(run))
    final.parent.mkdir(parents=True, exist_ok=True)
    temporary = final.parent / (".tmp-" + uuid4().hex + ".xlsx")
    try:
        write_order_report_excel(rows, str(temporary))
        workbook = load_workbook(temporary)
        try:
            values = [[row["id"], row["user_id"], row["status"], str(row["total_amount"])] for row in rows]
            association = dict(run_id=run["id"], execution_version=run["execution_version"],
                               request_fingerprint=run["request_fingerprint"], row_count=len(rows),
                               content_sha256=sha256(canonical(values)).hexdigest())
            if details is not None:
                detail_values = [[row["order_id"], row["product_id"], row["quantity"], str(row["unit_price"])]
                                 for row in details]
                _validate_details(detail_values, {row[0] for row in values})
                sheet = workbook.create_sheet("订单明细")
                sheet.append(DETAIL_HEADERS)
                for row in detail_values:
                    sheet.append(row)
                association.update(detail_count=len(detail_values),
                                   detail_sha256=sha256(canonical(detail_values)).hexdigest())
            workbook.properties.identifier = canonical({"association": association, "signature": signature(association)}).decode()
            workbook.save(temporary)
        finally:
            workbook.close()
        with temporary.open("r+b") as stream:
            os.fsync(stream.fileno())
        if not still_current():
            raise ArtifactError("STALE_EXECUTION")
        # A hard link atomically publishes without replacing an existing valid file.
        try:
            os.link(temporary, final)
        except FileExistsError:
            pass
        return validate_artifact(run)
    finally:
        temporary.unlink(missing_ok=True)
