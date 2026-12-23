"""定义文档版本与索引任务的数据库模型、关联和约束。"""

from datetime import datetime

from sqlalchemy import (
    JSON,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from backend.common.models import Base, CreatedAtMixin, UpdatedAtMixin


class Document(Base, CreatedAtMixin):
    __tablename__ = "documents"
    __table_args__ = (
        UniqueConstraint("knowledge_base_id", "filename", name="uq_kb_document_filename"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    knowledge_base_id: Mapped[str] = mapped_column(ForeignKey("knowledge_bases.id"), index=True)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    # 当前已发布版本指针，只有候选校验通过后才切换。
    current_version_id: Mapped[str | None] = mapped_column(String(64))
    # 正在构建的候选版本，不对普通检索开放。
    pending_version_id: Mapped[str | None] = mapped_column(String(64))
    # 每次新上传递增的发布栅栏，阻止旧候选覆盖较新上传。
    publication_fence: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # 退役标记；设置后立即移出检索范围，实际清理由后台完成。
    retired: Mapped[bool] = mapped_column(default=False, nullable=False)


class DocumentVersion(Base, CreatedAtMixin):
    __tablename__ = "document_versions"
    __table_args__ = (
        UniqueConstraint("document_id", "version_number", name="uq_document_version_number"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    document_id: Mapped[str] = mapped_column(ForeignKey("documents.id"), index=True)
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    publication_fence: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(30), default="pending", nullable=False)
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    build_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    source_path: Mapped[str] = mapped_column(String(1024), nullable=False)
    collection_name: Mapped[str] = mapped_column(String(255), nullable=False)
    legacy: Mapped[bool] = mapped_column(default=False, nullable=False)
    manifest: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    published_at: Mapped[datetime | None] = mapped_column(DateTime)


class IndexJob(Base, CreatedAtMixin, UpdatedAtMixin):
    __tablename__ = "index_jobs"
    __table_args__ = (
        Index("ix_index_jobs_claim", "status", "next_retry_at", "lease_until"),
        UniqueConstraint("version_id", "action", name="uq_version_job_action"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    version_id: Mapped[str] = mapped_column(ForeignKey("document_versions.id"), index=True)
    action: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(String(30), default="pending", nullable=False)
    stage: Mapped[str] = mapped_column(String(30), default="pending", nullable=False)
    # 已领取执行的次数，用于重试与死信判断。
    attempt: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # 每次领取递增的租约代次，用于拒绝旧工作进程的迟到写入。
    lease_generation: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # 当前领取任务的工作进程标识。
    lease_owner: Mapped[str | None] = mapped_column(String(150))
    # 租约到期时间，以数据库时间为准。
    lease_until: Mapped[datetime | None] = mapped_column(DateTime)
    # 下一次允许领取的时间，兼用于延迟清理。
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime)
    progress: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    error_code: Mapped[str | None] = mapped_column(String(80))


class VersionParentChunk(Base):
    __tablename__ = "version_parent_chunks"

    chunk_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    version_id: Mapped[str] = mapped_column(ForeignKey("document_versions.id"), index=True)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)


class WorkerHeartbeat(Base):
    __tablename__ = "worker_heartbeats"

    worker_id: Mapped[str] = mapped_column(String(150), primary_key=True)
    build_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    heartbeat_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class SystemState(Base):
    __tablename__ = "system_state"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)
