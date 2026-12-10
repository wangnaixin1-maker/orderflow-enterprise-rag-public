from sqlalchemy import Select, Update, desc
from sqlalchemy.orm import Session
from app.document_models import DocumentProcessingRun
from app.document_models import Document, DocumentVersion,DocumentIndexRun
from sqlalchemy import func

from app.rag_config import EMBEDDING_DIGEST,EMBEDDING_MODEL,COLLECTION_NAME,EMBEDDING_DIMENSION


def _positive(value):
    return type(value) is int and value > 0


def _source_ok(source):
    return source is not None and source.status == 'SUCCESS' and isinstance(source.result_path, str) and bool(source.result_path.strip())


def _latest(session, model, version_id, *, lock=False):
    statement = Select(model).where(model.document_version_id == version_id).order_by(model.id.desc()).limit(1)
    if lock:
        statement = statement.with_for_update().execution_options(populate_existing=True)
    return session.scalar(statement)


def document_search_reason(session, version, *, purpose, config=None):
    """The list and retrieval use the same latest-version/batch qualification."""
    source = _latest(session, DocumentProcessingRun, version.id) if purpose=='KNOWLEDGE' and version is not None and version.parse_status=='SUCCESS' else None
    run = _latest(session, DocumentIndexRun, version.id) if _source_ok(source) else None
    return document_search_reason_from_rows(version,purpose=purpose,source=source,run=run,config=config)


def document_search_reason_from_rows(version, *, purpose, source, run, config=None):
    """Same qualification for bounded joined lists, without per-row queries."""
    if purpose != 'KNOWLEDGE': return 'NOT_KNOWLEDGE'
    if version is None: return 'NO_VERSION'
    if version.parse_status != 'SUCCESS': return 'PARSE_NOT_READY'
    if not _source_ok(source): return 'PARSE_NOT_READY'
    if run is None or run.status != 'SUCCESS': return 'INDEX_NOT_READY'
    if run.source_processing_run_id != source.id: return 'INDEX_STALE'
    expected = config or (COLLECTION_NAME, EMBEDDING_MODEL, EMBEDDING_DIGEST, EMBEDDING_DIMENSION)
    if (run.collection_name, run.model_name, run.model_digest, run.dimension) != expected: return 'INDEX_STALE'
    if not _positive(run.chunk_size) or type(run.overlap) is not int or not 0 <= run.overlap < run.chunk_size: return 'INDEX_STALE'
    if not _positive(run.chunk_count) or not _positive(run.indexed_count) or run.chunk_count != run.indexed_count: return 'INDEX_NOT_READY'
    return 'READY'


def list_searchable_index_batches(
    session: Session, user_id: int, *, collection_name=COLLECTION_NAME,
    model_name=EMBEDDING_MODEL, model_digest=EMBEDDING_DIGEST, dimension=EMBEDDING_DIMENSION,
) -> list[dict]:
    """Select newest first, then qualify; never fall back to an older success."""
    if not _positive(user_id):
        raise ValueError('用户编号必须为正整数')
    if not all(isinstance(v, str) and v.strip() for v in [collection_name, model_name, model_digest]) or not _positive(dimension):
        raise ValueError('检索配置不合法')
    qualified = []
    with session.no_autoflush:
        versions = session.scalars(Select(DocumentVersion).join(Document).where(
            Document.user_id == user_id, Document.purpose == 'KNOWLEDGE',
        ).order_by(DocumentVersion.document_id, DocumentVersion.version_number.desc(), DocumentVersion.id.desc())).all()
        seen = set()
        for version in versions:
            if version.document_id in seen:
                continue
            seen.add(version.document_id)
            if document_search_reason(session, version, purpose='KNOWLEDGE', config=(collection_name, model_name, model_digest, dimension)) != 'READY':
                continue
            run = _latest(session, DocumentIndexRun, version.id)
            qualified.append({'document_id': version.document_id, 'document_version_id': version.id, 'index_run_id': run.id})
    return qualified

def _locked_eligible(session, document_version_id, index_run_id, status):
    # Every cooperating creator also locks this version before inserting a run.
    version = session.get(DocumentVersion, document_version_id, with_for_update=True, populate_existing=True)
    if version is None:
        return None
    run = session.get(DocumentIndexRun, index_run_id, with_for_update=True, populate_existing=True)
    if run is None or run.document_version_id != version.id or run.status != status or version.parse_status != 'SUCCESS':
        return None
    latest_index = _latest(session, DocumentIndexRun, version.id, lock=True)
    if latest_index is None or latest_index.id != run.id:
        return None
    latest_source = _latest(session, DocumentProcessingRun, version.id, lock=True)
    if not _source_ok(latest_source) or latest_source.id != run.source_processing_run_id:
        return None
    return run


def create_document_records(
    session: Session,
    user_id: int,
    title: str,
    purpose: str,
    file_info: dict,
) -> DocumentVersion:
    """创建文档和第一版记录，返回版本对象；事务由调用方提交。"""
    transform_name=title.strip()
    if len(transform_name)<1 or len(transform_name)>100 :
        raise ValueError("标题长度不合格")
    purpose_kown=["KNOWLEDGE","PURCHASE_ORDER"]
    if purpose not in purpose_kown:
        raise ValueError("不支持的文档用途")
    document=Document(
        user_id=user_id,
        purpose=purpose,
        title=transform_name,

    )
    session.add(document)
    session.flush()
    documentversion=DocumentVersion(
        document_id=document.id,
        version_number=1,
        original_filename=file_info["original_filename"],
        storage_path=file_info["storage_path"],
        file_size=file_info["file_size"],
        sha256=file_info["sha256"],
        parse_status="PENDING",
    )
    session.add(documentversion)
    session.flush()
    return documentversion

def create_document_version(
    session: Session,
    user_id: int,
    document_id: int,
    file_info: dict,
) -> DocumentVersion | None:
    """为本人文档创建下一版本；事务由调用方提交。"""
    if user_id <=0 or document_id <=0:
        raise ValueError
    session_document=session.get(Document,document_id,with_for_update=True)
    if not session_document or session_document.user_id != user_id:
        return  None
    statement = (
        Select(DocumentVersion)
        .where(DocumentVersion.document_id == document_id)
        .order_by(DocumentVersion.version_number.desc())
        .limit(1)
        .with_for_update()
    )


    Version=session.scalar(statement)


    if not Version:
        Version_number=1
    else:
        Version_number=Version.version_number+1
    documentversion=DocumentVersion(
        document_id=document_id,
        original_filename=file_info["original_filename"],
        storage_path=file_info["storage_path"],
        file_size=file_info["file_size"],
        sha256=file_info["sha256"],
        parse_status="PENDING",
        version_number=Version_number,

    )
    session.add(documentversion)
    session.flush()
    return documentversion








def create_document_processing_run(
    session: Session,
    user_id: int,
    document_version_id: int,
) -> DocumentProcessingRun | None:
    """检查版本归属，创建待处理记录；事务由调用方提交。"""
    if document_version_id <=0:
        raise ValueError("文档版本ID必须大于零")
    version = session.get(
        DocumentVersion,
        document_version_id,
        with_for_update=True,
    )
    if version is None:
        return None
    select_document=Select(Document).where(Document.id==version.document_id)
    scalar_document=session.scalar(select_document)
    if not scalar_document or scalar_document.user_id != user_id:
        return None
    document_processing_run=DocumentProcessingRun(
        document_version_id=version.id,
        status="PENDING",
    )
    version.parse_status="PENDING"
    session.add(document_processing_run)
    session.flush()
    return document_processing_run
def claim_document_processing_run(
    session: Session,
    document_version_id: int,
    processing_run_id: int,
) -> bool:
    """领取待处理记录；成功返回 True，事务由调用方提交。"""
    version = session.get(DocumentVersion,document_version_id,with_for_update=True)
    if version is None:
        return False
    processing_run = session.get(
        DocumentProcessingRun,
        processing_run_id,
    )
    if processing_run is None:
        return False
    if processing_run.document_version_id!=version.id or processing_run.status!="PENDING":
        return False
    statement = (
        Select(DocumentProcessingRun)
        .where(
            DocumentProcessingRun.document_version_id == version.id,
        )
        .order_by(DocumentProcessingRun.id.desc())
        .limit(1)
    )
    latest_run = session.scalar(statement)

    if latest_run is None:
        return False

    if latest_run.id != processing_run.id:
        processing_run.status = "FAILED"
        processing_run.error_message = "已被新的解析任务替代"
        processing_run.finished_at = func.now()
        return False
    processing_run.status = "RUNNING"
    processing_run.started_at = func.now()
    version.parse_status = "RUNNING"
    return True

def complete_document_processing_run(
    session: Session,
    document_version_id: int,
    processing_run_id: int,
    result_path: str,
) -> bool:
    """核对执行资格，发布解析结果；事务由调用方提交。"""
    if result_path.strip() == "":
        raise ValueError("解析结果路径不能为空")

    # 锁住本次要处理的文档版本。
    version = session.get(
        DocumentVersion,
        document_version_id,
        with_for_update=True,
    )
    if version is None:
        return False

    # 本次任务对应的处理记录：成功或失败都更新它。
    current_run = session.get(
        DocumentProcessingRun,
        processing_run_id,
    )
    if current_run is None:
        return False

    if current_run.document_version_id != version.id:
        return False

    if current_run.status != "RUNNING":
        return False

    # 同一个版本的最新处理记录：用来核对执行资格。
    statement = (
        Select(DocumentProcessingRun)
        .where(
            DocumentProcessingRun.document_version_id == version.id,
        )
        .order_by(DocumentProcessingRun.id.desc())
        .limit(1)
    )
    latest_run = session.scalar(statement)

    if latest_run is None:
        return False

    # 本次任务已被新请求替代，只结束本次记录。
    if latest_run.id != current_run.id:
        current_run.status = "FAILED"
        current_run.error_message = "已被新的解析任务替代"
        current_run.finished_at = func.now()
        return False

    # 本次任务仍有资格，登记结果并更新版本状态。
    current_run.status = "SUCCESS"
    current_run.result_path = result_path
    current_run.error_message = None
    current_run.finished_at = func.now()
    version.parse_status = "SUCCESS"

    return True

def fail_document_processing_run(
    session: Session,
    document_version_id: int,
    processing_run_id: int,
    error_message: str,
) -> bool:
    """登记本次解析失败，按执行资格更新版本状态；事务由调用方提交。"""
    if error_message.strip() == "":
        raise ValueError("错误摘要不能为空")
    processing_record=session.get(
        DocumentProcessingRun,
        processing_run_id)
    version=session.get(DocumentVersion,document_version_id,with_for_update=True)
    if version is None:
        return False
    if processing_record is None:
        return False
    if processing_record.document_version_id != version.id:
        return False
    if processing_record.status != "RUNNING":
        return False
    processing_record.status = "FAILED"
    processing_record.error_message = error_message
    processing_record.result_path=None
    processing_record.finished_at = func.now()
    statement=Select(DocumentProcessingRun).where(
        DocumentProcessingRun.document_version_id==document_version_id).order_by(DocumentProcessingRun.id.desc()).limit(1)
    latest_run = session.scalar(statement)
    if latest_run is not None and latest_run.id == processing_record.id:
        version.parse_status = "FAILED"

    return True
def list_user_documents(
    session: Session,
    user_id: int,
    last_id: int | None = None,
    limit: int = 20,
    *, title: str | None = None,
) -> dict:
    """分页查询指定用户的文档，最新创建的排在前面。"""
    if user_id<=0 or limit<1 or limit>100:
        raise ValueError("参数不合法")
    latest_version_id = (
        Select(DocumentVersion.id)
        .where(DocumentVersion.document_id == Document.id)
        .order_by(DocumentVersion.version_number.desc(), DocumentVersion.id.desc())
        .limit(1).correlate(Document).scalar_subquery()
    )
    select_documents = (
        Select(Document, DocumentVersion)
        .outerjoin(DocumentVersion, DocumentVersion.id == latest_version_id)
        .where(Document.user_id == user_id)
        .order_by(Document.id.desc()).limit(limit)
    )
    if last_id is not None:
        if last_id <= 0:
            raise ValueError("参数不合法")
        else:
            select_documents = select_documents.where(Document.id < last_id)
    if title:
        select_documents = select_documents.where(Document.title.contains(title.strip(), autoescape=True))
    all_rows = session.execute(select_documents.limit(limit + 1)).all()
    rows = all_rows[:limit]
    total_query = Select(func.count()).select_from(Document).where(Document.user_id == user_id)
    if title: total_query = total_query.where(Document.title.contains(title.strip(), autoescape=True))
    total = session.scalar(total_query)

    version_ids = [version.id for document, version in rows if version is not None]
    latest_runs = dict(session.execute(
        Select(DocumentProcessingRun.document_version_id, func.max(DocumentProcessingRun.id))
        .where(DocumentProcessingRun.document_version_id.in_(version_ids))
        .group_by(DocumentProcessingRun.document_version_id)
    ).all()) if version_ids else {}
    latest_index_ids = (
        Select(func.max(DocumentIndexRun.id))
        .where(DocumentIndexRun.document_version_id.in_(version_ids))
        .group_by(DocumentIndexRun.document_version_id)
    )
    latest_indexes = {
        row.document_version_id: public_document_index_status(row)
        for row in session.scalars(Select(DocumentIndexRun).where(DocumentIndexRun.id.in_(latest_index_ids)))
    } if version_ids else {}
    document_list = []
    for mv, version in rows:
        document_dict={}
        document_dict["id"]=mv.id
        document_dict["title"]=mv.title
        document_dict["purpose"]=mv.purpose
        document_dict["created_at"]=mv.created_at
        reason = document_search_reason(session, version, purpose=mv.purpose)
        document_dict.update(can_view=True, can_search=reason == 'READY', search_reason=reason)
        document_dict["latest_version"] = None if version is None else {
            "version_id": version.id,
            "version_number": version.version_number,
            "original_filename": version.original_filename,
            "file_size": version.file_size,
            "parse_status": version.parse_status,
            "latest_processing_run_id": latest_runs.get(version.id),
            "latest_index_run": latest_indexes.get(version.id),
        }
        document_list.append(document_dict)
    next_last_id = None
    if len(all_rows) > limit and document_list:
        next_last_id = document_list[-1]["id"]

    return {
        "items": document_list,
        "total": total,
        "next_last_id": next_last_id,
    }


def public_document_index_status(run: DocumentIndexRun) -> dict:
    """Only owned-list callers expose this summary; no internal paths or raw errors."""
    return {
        'index_run_id': run.id, 'source_processing_run_id': run.source_processing_run_id,
        'status': run.status, 'chunk_count': run.chunk_count, 'indexed_count': run.indexed_count,
        'error_message': '索引构建失败，请按索引编号核对服务日志。' if run.error_message else None,
        'created_at': run.created_at, 'started_at': run.started_at, 'finished_at': run.finished_at,
    }
def get_document_processing_status(
    session: Session,
    user_id: int,
    processing_run_id: int,
) -> dict | None:
    """查询本人文档的一次解析记录，返回处理状态和时间。"""
    if processing_run_id <=0 or user_id<=0:
        raise ValueError("参数不合法")
    statement=session.get(
        DocumentProcessingRun,
        processing_run_id, )
    if statement is None:
        return None
    version=session.get(DocumentVersion,statement.document_version_id)
    if version is None:
        return None
    document=session.get(Document,version.document_id)
    if document is None or document.user_id != user_id:
        return None
    return {
        "processing_run_id": processing_run_id,
        "document_version_id": statement.document_version_id,
        "status": statement.status,
        "error_message": statement.error_message,
        "created_at": statement.created_at,
        "started_at": statement.started_at,
        "finished_at": statement.finished_at,
    }


def create_document_index_run(
    session: Session,
    user_id: int,
    document_version_id: int,
    source_processing_run_id: int,
    collection_name: str,
    model_name: str,
    model_digest: str,
    dimension: int,
    chunk_size: int = 800,
    overlap: int = 100,
) -> DocumentIndexRun | None:
    """检查文档归属和解析来源，创建待索引记录；事务由调用方提交。"""
    if document_version_id <= 0 or user_id<=0 or source_processing_run_id<=0:
        raise ValueError("参数错误")
    new_collection_name=collection_name.strip()
    new_model_name=model_name.strip()
    new_model_digest=model_digest.strip()
    if new_model_name=="":
        raise   ValueError()
    if new_model_digest=="":
        raise ValueError()
    if new_collection_name=="":
        raise ValueError()
    if dimension<=0:
        raise ValueError()
    if chunk_size<=0 or overlap<0 or overlap>=chunk_size:
        raise ValueError()
    Version=session.get(DocumentVersion,document_version_id,with_for_update=True)
    if Version is None:
        return None
    processing_document=session.get(DocumentProcessingRun,source_processing_run_id)
    if processing_document is None:
        return None
    processing_status=processing_document.status
    result_path=processing_document.result_path
    processing_document_version=processing_document.document_version_id

    if not Version:
        return None
    document_id=Version.document_id
    document=session.get(Document,document_id)
    if document is None:
        return None
    document_user_id=document.user_id
    if document_user_id!=user_id:
        return None
    document_purpose=document.purpose
    if document_purpose!="KNOWLEDGE":
        return None

    if not processing_document:
        return None
    if processing_document_version!=document_version_id:
        return None
    if processing_status!="SUCCESS":
        return None
    if result_path is None or result_path.strip() == "":
        return None
    documentindexrun = DocumentIndexRun(
        document_version_id=document_version_id,
        source_processing_run_id=source_processing_run_id,
        collection_name=collection_name,
        model_name=model_name,
        model_digest=model_digest,
        dimension=dimension,
        chunk_size=chunk_size,
        overlap=overlap,
        status="PENDING",
        chunk_count=None,
        indexed_count=None,
        error_message=None,
        started_at=None,
        finished_at=None,
    )

    session.add(documentindexrun)
    session.flush()

    return documentindexrun


def claim_document_index_run(
    session: Session,
    document_version_id: int,
    index_run_id: int,
) -> bool:
    """核对最新索引及解析来源，领取待处理记录；事务由调用方提交。"""
    if document_version_id <= 0 or index_run_id <= 0:
        raise ValueError("文档版本ID和索引记录ID必须大于零")

    # 先锁定文档版本。
    Version = session.get(
        DocumentVersion,
        document_version_id,
        with_for_update=True,
    )
    if Version is None:
        return False

    # 读取并锁定本次索引记录。
    indexrun = session.get(
        DocumentIndexRun,
        index_run_id,
        with_for_update=True,
    )
    if indexrun is None:
        return False

    if indexrun.document_version_id != Version.id:
        return False

    if indexrun.status != "PENDING":
        return False

    if Version.parse_status != "SUCCESS":
        return False

    # 核对本次索引使用的解析记录。
    index_processing_id = indexrun.source_processing_run_id

    processing = session.get(
        DocumentProcessingRun,
        index_processing_id,
        with_for_update=True,
    )
    if processing is None:
        return False

    if processing.document_version_id != document_version_id:
        return False

    if processing.status != "SUCCESS":
        return False

    if (
        processing.result_path is None
        or processing.result_path.strip() == ""
    ):
        return False

    # 找到该版本最后创建的索引记录。
    # 不提前筛选状态或解析来源。
    latest_index_statement = (
        Select(DocumentIndexRun)
        .where(
            DocumentIndexRun.document_version_id == document_version_id,
        )
        .order_by(DocumentIndexRun.id.desc())
        .limit(1)
        .with_for_update()
    )
    latest_index = session.scalar(latest_index_statement)

    if latest_index is None:
        return False

    if latest_index.id != index_run_id:
        return False

    # 找到该版本最后创建的解析记录。
    # 不提前筛选 SUCCESS，避免回退到旧的成功解析。
    latest_processing_statement = (
        Select(DocumentProcessingRun)
        .where(
            DocumentProcessingRun.document_version_id == document_version_id,
        )
        .order_by(DocumentProcessingRun.id.desc())
        .limit(1)
        .with_for_update()
    )
    latest_processing = session.scalar(latest_processing_statement)

    if latest_processing is None:
        return False

    if latest_processing.id != index_processing_id:
        return False

    # 全部检查通过，领取本次索引任务。
    indexrun.status = "RUNNING"
    indexrun.started_at = func.now()
    indexrun.finished_at = None
    indexrun.error_message = None
    indexrun.chunk_count = None
    indexrun.indexed_count = None

    session.add(indexrun)
    session.flush()

    return True

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.document_models import DocumentIndexRun, DocumentVersion


def complete_document_index_run(session: Session, document_version_id: int, index_run_id: int,
                                chunk_count: int, indexed_count: int) -> bool:
    if not _positive(document_version_id) or not _positive(index_run_id):
        raise ValueError('记录编号必须为正整数')
    if not _positive(chunk_count) or not _positive(indexed_count) or chunk_count != indexed_count:
        return False
    with session.no_autoflush:
        run = _locked_eligible(session, document_version_id, index_run_id, 'RUNNING')
    if run is None:
        return False
    run.status = 'SUCCESS'
    run.chunk_count = chunk_count
    run.indexed_count = indexed_count
    run.error_message = None
    run.finished_at = func.now()
    session.flush()
    return True

def fail_document_index_run(
    session: Session,
    document_version_id: int,
    index_run_id: int,
    error_message: str,
) -> bool:
    """登记本次索引失败；事务由调用方提交。"""
    if document_version_id <= 0 or index_run_id <= 0:
        raise ValueError("记录编号必须大于零")

    error_text = error_message.strip()
    if error_text == "":
        raise ValueError("错误摘要不能为空")

    version = session.get(
        DocumentVersion,
        document_version_id,
        with_for_update=True,
    )
    if version is None:
        return False

    index_run = session.get(
        DocumentIndexRun,
        index_run_id,
        with_for_update=True,
    )
    if index_run is None:
        return False

    if index_run.document_version_id != document_version_id:
        return False

    if index_run.status != "RUNNING":
        return False

    index_run.status = "FAILED"
    index_run.error_message = error_text
    index_run.finished_at = func.now()

    session.flush()

    return True


