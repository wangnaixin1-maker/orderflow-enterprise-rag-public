"""Submit one index execution after parsing has committed; no import-time IO."""
import logging
from uuid import uuid4

from sqlalchemy.orm import Session

from app.database import engine
from app.document_models import Document, DocumentVersion
from app.document_service import create_document_index_run
from app.rag_config import (
    COLLECTION_NAME, EMBEDDING_MODEL, EMBEDDING_DIGEST, EMBEDDING_DIMENSION,
    INDEX_CHUNK_SIZE, INDEX_OVERLAP,
)

logger = logging.getLogger(__name__)


def submit_document_index(document_version_id: int, source_processing_run_id: int) -> dict:
    """Create/commit/close, then publish. An uncertain publish is never retried here."""
    result = {'document_version_id': document_version_id,
              'source_processing_run_id': source_processing_run_id,
              'index_run_id': None, 'task_id': None}
    commit_started = False
    try:
        with Session(engine) as session:
            version = session.get(DocumentVersion, document_version_id)
            document = session.get(Document, version.document_id) if version is not None else None
            if document is None or document.purpose != 'KNOWLEDGE' or version.parse_status != 'SUCCESS':
                return dict(result, submission_status='SKIPPED')
            run = create_document_index_run(
                session, document.user_id, document_version_id, source_processing_run_id,
                COLLECTION_NAME, EMBEDDING_MODEL, EMBEDDING_DIGEST, EMBEDDING_DIMENSION,
                INDEX_CHUNK_SIZE, INDEX_OVERLAP,
            )
            if run is None:
                return dict(result, submission_status='SKIPPED')
            result['index_run_id'] = run.id
            commit_started = True
            session.commit()
    except Exception as exc:
        state = 'CREATE_UNCONFIRMED' if commit_started else 'CREATE_FAILED'
        logger.error('索引记录提交未完成，版本=%s，解析=%s，索引=%s，结果=%s，异常类型=%s',
                     document_version_id, source_processing_run_id, result['index_run_id'], state, type(exc).__name__)
        return dict(result, submission_status=state)

    result['task_id'] = str(uuid4())
    try:
        # Local import prevents document_service/tasks from forming a top-level cycle.
        from app.tasks import process_document_index
        process_document_index.apply_async(
            args=[document_version_id, result['index_run_id']], task_id=result['task_id'],
        )
    except Exception as exc:
        logger.error('索引投递结果未确认，版本=%s，解析=%s，索引=%s，任务=%s，异常类型=%s',
                     document_version_id, source_processing_run_id, result['index_run_id'], result['task_id'], type(exc).__name__)
        return dict(result, submission_status='PUBLISH_UNCONFIRMED')
    logger.info('索引已提交，版本=%s，解析=%s，索引=%s，任务=%s',
                document_version_id, source_processing_run_id, result['index_run_id'], result['task_id'])
    return dict(result, submission_status='SUBMITTED')
