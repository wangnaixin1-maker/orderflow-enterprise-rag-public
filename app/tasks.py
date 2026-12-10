import json



from qdrant_client import QdrantClient
from app.celery_app import celery_app
from pathlib import Path
from sqlalchemy import Select
from sqlalchemy.orm import Session
import logging
from app.database import engine
from app.document_models import DocumentVersion, DocumentProcessingRun,Document,DocumentIndexRun
from app.document_parser import extract_document
from app.document_service import claim_document_processing_run, fail_document_processing_run, \
    complete_document_processing_run, claim_document_index_run, complete_document_index_run, fail_document_index_run
from app.document_storage import save_document_parse_result
from app.embedding_client import embed_texts
from app.models import Order
from app.rag_config import QDRANT_URL
from app.rag_ingest import build_document_chunks, build_chunk_id
from app.report_files import write_order_report_excel
from app.retrieval_repository import save_chunk_vectors, verify_chunk_vectors

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
from app.document_paths import DOCUMENT_STORAGE_ROOT, stored_path
from app.document_paths import DOCUMENT_RESULT_ROOT
@celery_app.task
def collect_order_report_data() -> list[dict]:
    with Session(engine) as session:
        db_select_orders=Select(Order).order_by(Order.id)
        db_scalar_orders=session.scalars(db_select_orders).all()
        item_liebiao=[]
        for item in db_scalar_orders:
            item_zidian={}
            item_zidian["id"] = item.id
            item_zidian["user_id"]=item.user_id
            item_zidian["status"]=item.status
            item_zidian["total_amount"]=str(item.total_amount)
            item_liebiao.append(item_zidian)

        return item_liebiao

@celery_app.task(
    bind=True,
    autoretry_for=(ConnectionError,),
    retry_kwargs={"max_retries": 2},
    default_retry_delay=5,
)
def report_retry_probe(self, fail_times: int) -> str:
    movement_retry_conunt=self.request.retries
    if movement_retry_conunt<fail_times:
        raise ConnectionError("模拟报表临时故障")
    else:
        return ("报表任务执行成功")

@celery_app.task
def add_numbers(a: int, b: int) -> int:
    return a + b

@celery_app.task(bind=True)
def export_order_report(self) -> dict:
    collect_all_order=collect_order_report_data()
    task_id=self.request.id
    filename=f"order_{task_id}.xlsx"
    file_path=f"/app/exports/{filename}"
    write_order_report_excel(collect_all_order,file_path)
    return {"filename":filename,
            "row_count":len(collect_all_order),
            }

@celery_app.task(
    bind=True,
    max_retries=2,
    default_retry_delay=5,
)
def process_document_version(
        self,
        document_version_id: int,
        processing_run_id: int,
) -> dict:



    """领取解析任务，提取并保存文本，登记处理结果。"""
    with Session(engine) as session:
        result=claim_document_processing_run(session,document_version_id,processing_run_id)
        if result==True:
            version=session.get(DocumentVersion,document_version_id)
            version_path=version.storage_path
            session.commit()
        else:
            # 领取失败也可能已将旧记录标为“已替代”，事务仍由任务提交。
            session.commit()
            return {"status": "SKIPPED", "processing_run_id": processing_run_id}
    store_name = None
    try:
        file_path=stored_path(DOCUMENT_STORAGE_ROOT,version_path)
        parsed_result=extract_document(file_path,document_version_id)
        store_name=save_document_parse_result(parsed_result,processing_run_id,DOCUMENT_RESULT_ROOT)
        with Session(engine) as session:
            result_document=complete_document_processing_run(session,document_version_id,processing_run_id,store_name)
            session.commit()
        if result_document==True:
            # Parsing SUCCESS is already committed. Index submission must never
            # enter the parse-failure/retry handler, even if its own setup fails.
            try:
                from app.document_index_submission import submit_document_index
                index_submission = submit_document_index(document_version_id, processing_run_id)
            except Exception as exc:
                logger.error('解析已成功，索引提交入口异常，版本=%s，解析=%s，异常类型=%s',
                             document_version_id, processing_run_id, type(exc).__name__)
                index_submission = {'submission_status': 'CREATE_FAILED', 'index_run_id': None, 'task_id': None}
            return {"status": "SUCCESS", "processing_run_id": processing_run_id,
                    "index_submission": index_submission}
        elif result_document==False:
            (DOCUMENT_RESULT_ROOT / store_name).unlink(missing_ok=True)
            return {"status": "SKIPPED", "processing_run_id": processing_run_id}
        else:
            session.commit()
            return {
                "status": "SKIPPED",
                "processing_run_id": processing_run_id,
            }


    except Exception as e:
        error_message = str(e).strip()
        if error_message == "":
            error_message = "文档解析失败"

        logger.exception(
            f"文档解析失败，版本={document_version_id}，"
            f"处理记录={processing_run_id}，结果文件={store_name}"
        )

        error_status = isinstance(e, (ConnectionError, TimeoutError))
        retry_ready = False

        if error_status == True and self.request.retries < self.max_retries:
            try:
                with Session(engine) as session:
                    set_Documentvesrsion = session.get(
                        DocumentVersion,
                        document_version_id,
                        with_for_update=True,
                    )
                    set_Documentprocessingrun = session.get(
                        DocumentProcessingRun,
                        processing_run_id,
                    )

                    if (
                        set_Documentvesrsion is not None
                        and set_Documentprocessingrun is not None
                        and set_Documentprocessingrun.document_version_id
                        == set_Documentvesrsion.id
                        and set_Documentprocessingrun.status == "RUNNING"
                    ):
                        statement = (
                            Select(DocumentProcessingRun)
                            .where(
                                DocumentProcessingRun.document_version_id
                                == set_Documentvesrsion.id,
                            )
                            .order_by(DocumentProcessingRun.id.desc())
                            .limit(1)
                        )
                        laster_run = session.scalar(statement)

                        if (
                            laster_run is not None
                            and laster_run.id == processing_run_id
                        ):
                            set_Documentprocessingrun.status = "PENDING"
                            set_Documentprocessingrun.error_message = error_message
                            set_Documentprocessingrun.started_at = None
                            set_Documentprocessingrun.finished_at = None
                            set_Documentvesrsion.parse_status = "PENDING"

                            session.commit()
                            retry_ready = True

            except Exception:
                logger.exception("恢复待重试状态失败")

        if retry_ready == True:
            raise self.retry(exc=e)

        try:
            with Session(engine) as session:
                fail_document_processing_run(
                    session,
                    document_version_id,
                    processing_run_id,
                    error_message,
                )
                session.commit()
        except Exception:
            logger.exception("登记解析失败状态失败")

        raise

@celery_app.task
def process_document_index(
        document_version_id: int,
        index_run_id: int,
) -> dict:
    """领取索引任务，生成并写入向量，回读核对后登记结果。"""
    client = None
    claimed = False
    try:
        with Session(engine) as session:
            index_run=claim_document_index_run(session,document_version_id,index_run_id)
            if index_run==False:
                logger.info("索引领取跳过，版本=%s，索引记录=%s", document_version_id, index_run_id)
                return {
                    "status": "SKIPPED",
                    "document_version_id": document_version_id,
                    "index_run_id": index_run_id,
                }

            version=session.get(DocumentVersion,document_version_id,with_for_update=True)
            version_document_id=version.document_id
            get_document=session.get(Document,version_document_id)
            user_id=get_document.user_id
            get_Documentindexrun=session.get(DocumentIndexRun,index_run_id,with_for_update=True)
            processing_id=get_Documentindexrun.source_processing_run_id
            get_processing=session.get(DocumentProcessingRun,processing_id,with_for_update=True)
            result_path=get_processing.result_path
            collection_name=get_Documentindexrun.collection_name
            model_name = get_Documentindexrun.model_name
            model_digest=get_Documentindexrun.model_digest
            dimension=get_Documentindexrun.dimension
            chunk_size=get_Documentindexrun.chunk_size
            overlap=get_Documentindexrun.overlap
            session.commit()
            claimed = True
        client = QdrantClient(
            url=QDRANT_URL,
            timeout=10.0,
        )
        storage_root = DOCUMENT_RESULT_ROOT.resolve()
        full_path = (storage_root / result_path).resolve()
        if not full_path.is_relative_to(storage_root):
            raise ValueError("解析结果路径不合法")

        if not full_path.is_file():
            raise FileNotFoundError("解析结果文件不存在")

        with full_path.open("r", encoding="utf-8") as source:
            parsed_result = json.load(source)
        if (
            not isinstance(parsed_result, dict)
            or type(parsed_result.get("document_version_id")) is not int
            or parsed_result["document_version_id"] != document_version_id
        ):
            raise ValueError("解析结果的文档版本不匹配")

        text_list = build_document_chunks(parsed_result, chunk_size, overlap)

        if not text_list:
            raise ValueError("文档没有可索引片段")


        chunk_count=len(text_list)
        for_embed=[]
        for chunk in text_list:
            chunk["chunk_id"] = build_chunk_id(chunk)
            for_embed.append(chunk["text"])
        vecoter_list=embed_texts(for_embed,model_name,model_digest,dimension)
        logger.info(
            "索引向量化完成，版本=%s，索引记录=%s，模型=%s，向量数=%s",
            document_version_id, index_run_id, model_name, len(vecoter_list),
        )

        save_message = save_chunk_vectors(
            client=client,
            collection_name=collection_name,
            user_id=user_id,
            index_run_id=index_run_id,
            chunks=text_list,
            vectors=vecoter_list,
            model_name=model_name,
            model_digest=model_digest,
            dimension=dimension,
        )

        review_message = verify_chunk_vectors(
            client=client,
            collection_name=collection_name,
            user_id=user_id,
            index_run_id=index_run_id,
            chunks=text_list,
            dimension=dimension,
        )
        with Session(engine) as session:
            if save_message == review_message and save_message==chunk_count and review_message==chunk_count:
                index_result = complete_document_index_run(session, document_version_id, index_run_id, chunk_count,
                                                           review_message)
                session.commit()
                if index_result == False:
                    return {
                        "status": "SKIPPED",
                        "document_version_id": document_version_id,
                        "index_run_id": index_run_id,
                    }
                if index_result == True:
                    return {
                        "status": "SUCCESS",
                        "document_version_id": document_version_id,
                        "index_run_id": index_run_id,
                        "chunk_count": chunk_count,
                        "indexed_count": review_message,
                    }
                raise RuntimeError("索引完成登记未返回有效结果")
            else:
                raise RuntimeError("索引片段数量不完整")
    except Exception as exc:
        error_message = str(exc).strip()
        if error_message == "":
            error_message = "文档索引失败"

        logger.exception(
            "文档索引失败，版本=%s，索引记录=%s",
            document_version_id,
            index_run_id,
        )

        if claimed:
            try:
                with Session(engine) as session:
                    fail_document_index_run(
                        session,
                        document_version_id,
                        index_run_id,
                        error_message,
                    )
                    session.commit()
            except Exception:
                logger.exception("登记索引失败状态失败")

        raise
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                logger.exception("关闭索引客户端失败")









    # except Exception as e:
    #     error_message = str(e).strip()
    #     if error_message == "":
    #         error_message = "文档解析失败"
    #     logger.exception(
    #         f"文档解析失败，版本={document_version_id}，"
    #         f"处理记录={processing_run_id}，结果文件={store_name}"
    #     error_status = isinstance(e, (ConnectionError, TimeoutError))
    #     if error_status==True:
    #     if self.request.retries < self.max_retries:
    #     with Session(engine) as session:
    #         set_Documentvesrsion = session.get(DocumentVersion, document_version_id)
    #     set_Documentprocessingrun = session.get(DocumentProcessingRun, processing_run_id)
    #     if set_Documentvesrsion is not None and set_Documentprocessingrun is not None:
    #         if
    #     set_Documentprocessingrun.document_version_id == set_Documentvesrsion.id:
    #     if set_Documentprocessingrun.status == "RUNNING":
    #         statement = Select(DocumentProcessingRun).where(
    #             DocumentProcessingRun.document_version_id == set_Documentvesrsion.id).order_by(
    #             DocumentProcessingRun.id.desc()).limit(1)
    #     laster_run = session.scalar(statement)
    #     if laster_run.id == processing_run_id:
    #         set_Documentprocessingrun.status == "PENDING"
    #     set_Documentprocessingrun.error_message =error_message
    #     set_Documentprocessingrun.started_at = None
    #     set_Documentprocessingrun.finished_at = None
    #     set_Documentvesrsion.parse_status = "PENDING"
    #     session.commit()
    #     raise self.retry(exc=e)
    #
    #
    #
    #     )
    #     try:
    #         with Session(engine) as session:
    #             fail_document_processing_run(session,document_version_id,processing_run_id,error_message)
    #             session.commit()
    #
    #     except Exception:
    #         logger.exception("登记解析失败状态失败")
    #
    #     raise
