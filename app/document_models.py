from sqlalchemy import (
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    func,
)
from sqlalchemy import UniqueConstraint
from app.models import Bass
from sqlalchemy import Text

class Document(Bass):
    __tablename__ = "documents"
    id=Column(Integer, primary_key=True)
    user_id=Column(Integer, ForeignKey("users.id"),nullable=False,index=True)
    title=Column(String(100),nullable=False)
    purpose=Column(String(20),nullable=False)
    created_at=Column(DateTime,nullable=False,server_default=func.now())
# id	Integer	主键
# user_id	Integer	外键指向 users.id，不能为空，建立索引；表示文档所属用户
# title	String(100)	不能为空；文档显示名称
# purpose	String(20)	不能为空；文档用途
# created_at	DateTime	不能为空，数据库默认使用 func.now()
#
#
# purpose 先约定两个值：
# - "KNOWLEDGE"：制度等知识资料，供后续 RAG 检索。
# - "PURCHASE_ORDER"：采购单，供后续提取业务字段。


class DocumentVersion(Bass):
    __tablename__ = "document_versions"
    __table_args__ = (
        UniqueConstraint(
            "document_id",
            "version_number",
            name="uq_document_versions_document_version",
        ),
    )
    id=Column(Integer, primary_key=True)
    document_id=Column(Integer, ForeignKey("documents.id"),nullable=False,index=True)
    version_number=Column(Integer,nullable=False)
    original_filename=Column(String(255),nullable=False)
    storage_path=Column(String(500),nullable=False)
    file_size=Column(Integer,nullable=False)
    sha256=Column(String(64),nullable=False)

    parse_status=Column(String(20),nullable=False,server_default="PENDING")
    created_at = Column(
        DateTime,
        nullable=False,
        server_default=func.now(),
    )

# id	Integer	主键
# document_id	Integer	外键指向 documents.id，不能为空，建立索引
# version_number	Integer	不能为空；文档内的版本号，例如1、2
# original_filename	String(255)	不能为空；上传时的原始文件名
# storage_path	String(500)	不能为空；受控存储目录下的相对路径
# file_size	Integer	不能为空；文件大小，单位为字节
# sha256	String(64)	不能为空；文件内容的 SHA-256 指纹，用来比较内容是否相同
# parse_status	String(20)	不能为空，数据库默认值为 "PENDING"
# created_at	DateTime	不能为空，数据库默认使用 func.now()
#
#
# 解析状态先约定为：PENDING、RUNNING、SUCCESS、FAILED，分别表示等待、处理中、成功、失败。


class DocumentProcessingRun(Bass):
    __tablename__ = "document_processing_runs"
    id=Column(Integer, primary_key=True)
    document_version_id=Column(Integer, ForeignKey("document_versions.id"),nullable=False,index=True)
    status=Column(String(20),nullable=False,server_default="PENDING")
    error_message=Column(Text,nullable=True)
    result_path=Column(String(500),nullable=True)
    created_at=Column(DateTime,nullable=False,server_default=func.now())
    started_at=Column(DateTime,nullable=True)
    finished_at=Column(DateTime,nullable=True)
# id	Integer	主键
# document_version_id	Integer	外键指向 document_versions.id，不能为空，建立普通索引
# status	String(20)	不能为空，数据库默认值为 "PENDING"
# error_message	Text	可以为空；保存处理失败原因
# result_path	String(500)	可以为空；解析结果文件的相对路径
# created_at	DateTime	不能为空，数据库默认使用 func.now()
# started_at	DateTime	可以为空；实际开始处理的时间
# finished_at	DateTime	可以为空；成功或失败的结束时间

class DocumentIndexRun(Bass):
    __tablename__ = "document_index_runs"
    id=Column(Integer, primary_key=True)
    document_version_id = Column(
        Integer,
        ForeignKey("document_versions.id"),
        nullable=False,
        index=True,
    )
    source_processing_run_id=Column(Integer, ForeignKey("document_processing_runs.id"),nullable=False,index=True)
    collection_name=Column(String(255),nullable=False)
    model_name=Column(String(255),nullable=False)
    model_digest=Column(String(64),nullable=False)
    dimension=Column(Integer,nullable=False)
    chunk_size=Column(Integer,nullable=False)
    overlap=Column(Integer,nullable=False)
    status=Column(String(20),nullable=False,server_default="PENDING")
    chunk_count=Column(Integer,nullable=True)
    indexed_count=Column(Integer,nullable=True)
    error_message=Column(Text,nullable=True)
    created_at=Column(DateTime,nullable=False,server_default=func.now())
    started_at=Column(DateTime,nullable=True)
    finished_at=Column(DateTime,nullable=True)

# 字段	类型与要求	用途
# id	Integer，主键	本次索引执行编号
# document_version_id	Integer，非空、索引、外键指向 document_versions.id	索引哪一个文件版本
# source_processing_run_id	Integer，非空、索引、外键指向 document_processing_runs.id	使用哪次解析的结果
# collection_name	String(255)，非空	写入哪个向量集合
# model_name	String(100)，非空	嵌入模型名称
# model_digest	String(64)，非空	嵌入模型版本摘要
# dimension	Integer，非空	向量维度
# chunk_size	Integer，非空	本次切片长度
# overlap	Integer，非空	本次重叠长度
# status	String(20)，非空，数据库默认 "PENDING"	索引执行状态
# chunk_count	Integer，允许为空	本次预期片段数
# indexed_count	Integer，允许为空	本次经过核对的写入数量
# error_message	Text，允许为空	失败原因
# created_at	DateTime，非空，数据库默认 func.now()	创建时间
# started_at	DateTime，允许为空	开始时间
# finished_at	DateTime，允许为空	结束时间
#
#
# status 使用四个值：`PENDING`、`RUNNING`、`SUCCESS`、`FAILED`。


from sqlalchemy import Column, ForeignKey, Integer, JSON, String, UniqueConstraint


class PurchaseOrderReview(Bass):
    __tablename__ = "purchase_order_reviews"
    __table_args__ = (UniqueConstraint("creation_key", name="uq_purchase_review_creation_key"),)

    id = Column(Integer, primary_key=True)
    document_version_id = Column(
        Integer, ForeignKey(DocumentVersion.__table__.c.id), nullable=False
    )
    processing_run_id = Column(
        Integer, ForeignKey(DocumentProcessingRun.__table__.c.id), nullable=False
    )
    current_revision = Column(Integer, nullable=False, default=1)
    status = Column(String(24), nullable=False, default="PENDING_REVIEW")
    semantic_review = Column(JSON, nullable=False)
    assigned_reviewer_id = Column(Integer, nullable=True)
    # Nullable for legacy/manual records; new production creation uses a stable origin key.
    creation_key = Column(String(64), nullable=True)

    # id
    # 审核记录
    # ID，修订函数收到的
    # review_id
    # 就是这个值
    # document_version_id
    # 原始采购单的文档版本
    # ID
    # processing_run_id
    # 生成原文解析结果的那次运行
    # ID
    # current_revision
    # 当前使用的审核修订号，例如第
    # 2
    # 版
    # status
    # 当前审核状态，例如
    # PENDING_REVIEW（待审核）
    # semantic_review
    # 第
    # 39
    # 课针对原始提取结果给出的语义复核报告，例如「提取为
    # 120，原文写的是
    # 12」

class PurchaseOrderReviewRevision(Bass):
    __tablename__ = "purchase_order_review_revisions"
    __table_args__ = (
        UniqueConstraint("review_id", "revision", name="uq_po_review_revision"),
    )

    id = Column(Integer, primary_key=True)
    review_id = Column(
        Integer, ForeignKey(PurchaseOrderReview.__table__.c.id), nullable=False
    )
    revision = Column(Integer, nullable=False)
    extraction = Column(JSON, nullable=False)
    rule_report = Column(JSON, nullable=False)
    revised_by = Column(Integer, nullable=False)
    decision = Column(String(24), nullable=True)
    decided_by = Column(Integer, nullable=True)
    decided_at = Column(DateTime, nullable=True)

    # id
    # 这条修订记录自己的数据库主键
    # review_id
    # 它属于哪条审核主记录，对应主表的
    # id
    # revision
    # 它是这次审核的第几版，例如
    # 1
    # 或
    # 2
    # extraction
    # 这一版的完整采购单明细，包括
    # SKU、数量、备注和原文引用
    # rule_report
    # 针对这一版明细跑出的规则检查结果，例如
    # SKU
    # 是否有效、数量是否合法
    # revised_by
    # 保存这一版的操作人用户
    # ID
