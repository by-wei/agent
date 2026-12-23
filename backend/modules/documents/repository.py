"""封装文档版本与索引任务的数据查询和持久化操作。"""

import hashlib
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

from sqlalchemy import DateTime, and_, func, or_, select, update

from backend.common.time import utc_iso
from backend.core.config import get_settings
from backend.infra.database import AsyncSessionLocal
from backend.modules.auth.models import User
from backend.modules.documents.exceptions import (
    DocumentNotFoundError,
    IndexJobNotFoundError,
    OwnershipLost,
    RetrievalAuthInvalidError,
    TooManyKnowledgeBasesError,
)
from backend.modules.documents.models import (
    Document,
    DocumentVersion,
    IndexJob,
    WorkerHeartbeat,
)
from backend.modules.knowledge.models import DEFAULT_KB
from backend.modules.knowledge.repository import KnowledgeRepository

TERMINAL = {"completed", "failed", "dead_letter", "cancelled"}


# 生成带业务前缀的随机唯一标识。
def identity(prefix: str) -> str:
    return prefix + "_" + uuid4().hex


# 读取数据库当前时间，使租约与重试判断采用同一时间来源。
async def db_now(db):
    result = await db.execute(select(func.now(type_=DateTime)))
    return result.scalar_one()


# 生成当前索引构建配置指纹，避免配置不同的工作进程混用任务。
def build_fingerprint() -> str:
    s = get_settings()
    return hashlib.sha256(
        f"v2|three-level-v1|{s.embedding_model}|{s.dense_embedding_dim}|milvus-bm25-v1".encode()
    ).hexdigest()


@dataclass(frozen=True)
class RetrievalTarget:
    # 当前允许检索的发布版本。
    version_id: str
    # 授权所属知识库，必须与版本组合校验。
    knowledge_base_id: str
    collection: str
    # 是否使用旧集合及显式分块白名单。
    legacy: bool
    # 旧语料允许召回的叶子分块编号。
    leaf_ids: tuple[str, ...]
    # 旧语料允许向上扩展的父块编号。
    parent_ids: tuple[str, ...]


class DocumentRepository:
    # 注入会话工厂与知识库仓储，集中处理文档目录事务。
    def __init__(
        self,
        factory=AsyncSessionLocal,
        knowledge_repo: KnowledgeRepository | None = None,
    ):
        self.factory = factory
        self.knowledge = knowledge_repo or KnowledgeRepository()

    # 委托知识库仓储检查读取、写入或管理权限。
    async def base(self, db, kb_id: str, user, *, write: bool = False, manage: bool = False):
        return await self.knowledge.require_access(db, kb_id, user, write=write, manage=manage)

    # 为指定旧版本安排幂等清理任务，可按需要立即执行。
    async def _cleanup(self, db, version, now, *, immediate: bool = False):
        stmt = select(IndexJob).where(
            IndexJob.version_id == version.id,
            IndexJob.action == "cleanup",
        )
        existing = (await db.execute(stmt)).scalar_one_or_none()
        due = (
            now
            if immediate
            else now + timedelta(seconds=get_settings().index_cleanup_grace_seconds)
        )
        if existing is None:
            existing = IndexJob(
                id=identity("job"),
                version_id=version.id,
                action="cleanup",
                status="pending",
                stage="cleanup",
                next_retry_at=due,
                progress={},
            )
            db.add(existing)
        elif immediate and existing.status not in {"completed", "running"}:
            existing.next_retry_at = due
            existing.status = "pending"
        return existing

    # 登记不可变上传版本与索引任务，使用锁和发布栅栏处理重复及并发提交。
    async def submit(self, user, kb_id: str, filename: str, source: Path, sha256: str):
        # 记录已移动的版本源文件，事务未提交时负责回滚清理。
        created_source = None
        # 只有持久任务已提交或命中幂等结果时才视为成功。
        committed = False
        try:
            async with self.factory() as db, db.begin():
                await self.base(db, kb_id, user, write=True)
                await self.knowledge.lock_base(db, kb_id)
                doc_stmt = (
                    select(Document)
                    .where(Document.knowledge_base_id == kb_id, Document.filename == filename)
                    .with_for_update()
                )
                doc = (await db.execute(doc_stmt)).scalar_one_or_none()
                if doc is None:
                    doc = Document(
                        id=identity("doc"),
                        knowledge_base_id=kb_id,
                        filename=filename,
                        publication_fence=0,
                        retired=False,
                    )
                    db.add(doc)
                    await db.flush()
                for version_id in (doc.pending_version_id, doc.current_version_id):
                    version = await db.get(DocumentVersion, version_id) if version_id else None
                    if (
                        version is not None
                        and version.status in {"pending", "building", "published"}
                        and version.content_sha256 == sha256
                        and version.build_fingerprint == build_fingerprint()
                    ):
                        job_stmt = select(IndexJob).where(
                            IndexJob.version_id == version.id,
                            IndexJob.action == "index",
                        )
                        job = (await db.execute(job_stmt)).scalar_one()
                        source.unlink(missing_ok=True)
                        committed = True
                        return job.id, doc.id, version.id
                # 1. 相同内容与构建指纹会复用任务；运行到这里时开始建立新候选。
                now = await db_now(db)
                if doc.pending_version_id:
                    previous = await db.get(DocumentVersion, doc.pending_version_id)
                    previous.status = "superseded"
                    await db.execute(
                        update(IndexJob)
                        .where(
                            IndexJob.version_id == previous.id,
                            IndexJob.action == "index",
                            IndexJob.status.in_(["pending", "retry"]),
                        )
                        .values(status="cancelled")
                    )
                    await self._cleanup(db, previous, now, immediate=True)
                doc.publication_fence += 1
                # 2. 递增栅栏后分配新版本，源文件按知识库、文档和版本隔离。
                version_id = identity("ver")
                target = get_settings().upload_dir / kb_id / doc.id / version_id / filename
                target.parent.mkdir(parents=True, exist_ok=True)
                source.replace(target)
                created_source = target
                version = DocumentVersion(
                    id=version_id,
                    document_id=doc.id,
                    version_number=doc.publication_fence,
                    publication_fence=doc.publication_fence,
                    status="pending",
                    content_sha256=sha256,
                    build_fingerprint=build_fingerprint(),
                    source_path=str(target),
                    collection_name=get_settings().version_collection,
                    legacy=False,
                    manifest={},
                )
                db.add(version)
                await db.flush()
                # 3. 同一事务中登记索引任务并设置待发布指针，供独立进程接手。
                job = IndexJob(
                    id=identity("job"),
                    version_id=version.id,
                    action="index",
                    status="pending",
                    stage="parse",
                    progress={},
                )
                db.add(job)
                doc.pending_version_id = version.id
                doc.retired = False
                result = job.id, doc.id, version.id
            committed = True
            return result
        finally:
            if not committed and created_source is not None:
                created_source.unlink(missing_ok=True)

    # 查询知识库文档与当前任务，组装前端需要的文档状态。
    async def list_documents(self, user, kb_id: str) -> list[dict]:
        async with self.factory() as db:
            await self.base(db, kb_id, user)
            docs_stmt = (
                select(Document)
                .where(Document.knowledge_base_id == kb_id, Document.retired.is_(False))
                .order_by(Document.filename)
            )
            docs = (await db.execute(docs_stmt)).scalars().all()
            result = []
            for doc in docs:
                current = None
                if doc.current_version_id:
                    current = await db.get(DocumentVersion, doc.current_version_id)
                pending = None
                if doc.pending_version_id:
                    pending = await db.get(DocumentVersion, doc.pending_version_id)
                if current is None and pending is None:
                    continue
                job = None
                if pending:
                    job_stmt = select(IndexJob).where(
                        IndexJob.version_id == pending.id,
                        IndexJob.action == "index",
                    )
                    job = (await db.execute(job_stmt)).scalar_one_or_none()
                result.append(
                    {
                        "filename": doc.filename,
                        "file_type": Path(doc.filename).suffix.lstrip(".").upper(),
                        "chunk_count": len(current.manifest.get("leaf_ids", [])) if current else 0,
                        "document_id": doc.id,
                        "knowledge_base_id": kb_id,
                        "version_id": current.id if current else None,
                        "version_number": current.version_number if current else None,
                        "indexing_status": job.status if job else None,
                        "pending_job_id": job.id if job else None,
                        "uploaded_at": utc_iso(current.created_at) if current else None,
                    }
                )
            return result

    # 在权限检查后返回文档历史版本与当前发布指针。
    async def versions(self, user, document_id: str) -> list[dict]:
        async with self.factory() as db:
            doc = await db.get(Document, document_id)
            if doc is None or doc.retired:
                raise DocumentNotFoundError()
            await self.base(db, doc.knowledge_base_id, user)
            stmt = (
                select(DocumentVersion)
                .where(DocumentVersion.document_id == doc.id)
                .order_by(DocumentVersion.version_number.desc())
            )
            rows = (await db.execute(stmt)).scalars().all()
            return [
                {
                    "id": v.id,
                    "version_number": v.version_number,
                    "status": v.status,
                    "current": v.id == doc.current_version_id,
                    "chunk_count": len(v.manifest.get("leaf_ids", [])),
                    "content_sha256": v.content_sha256,
                    "created_at": utc_iso(v.created_at),
                }
                for v in rows
            ]

    # 校验知识库权限并查询单个持久任务。
    async def job(self, user, job_id: str) -> dict:
        async with self.factory() as db:
            job = await db.get(IndexJob, job_id)
            if job is None:
                raise IndexJobNotFoundError()
            version = await db.get(DocumentVersion, job.version_id)
            doc = await db.get(Document, version.document_id)
            await self.base(db, doc.knowledge_base_id, user)
            return self.job_payload(job, doc.filename)

    # 将任务阶段、进度和错误转换为兼容前端的响应字段。
    @staticmethod
    def job_payload(job, filename: str) -> dict:
        progress = job.progress or {}
        labels = {
            "upload": "文件保存",
            "parse": "解析与分块",
            "parent_store": "父级分块入库",
            "vector_store": "向量化入库",
            "verify": "索引完整性校验",
            "publish": "原子发布新版本",
            "cleanup": "清理已退役版本",
        }
        stage_keys = (
            ["upload", "parse", "parent_store", "vector_store", "verify", "publish"]
            if job.action == "index"
            else ["cleanup"]
        )
        stage = job.stage if job.stage in stage_keys else stage_keys[0]
        completed = job.status == "completed"
        failed = job.status in {"failed", "dead_letter", "cancelled"}
        position = stage_keys.index(stage)

        if completed:
            message = "处理完成"
            public_status = job.status
        elif failed:
            message = "处理失败，请查看错误码"
            public_status = "failed"
        elif job.status == "retry":
            message = "等待重试"
            public_status = "pending"
        elif job.status == "running":
            message = "正在处理"
            public_status = job.status
        else:
            message = "等待后台处理"
            public_status = job.status

        steps = []
        for i, key in enumerate(stage_keys):
            if completed or i < position:
                step_percent = 100
                step_status = "completed"
            elif i == position and failed:
                step_percent = 0
                step_status = "failed"
            elif i == position and job.status == "running":
                step_percent = 5
                step_status = "running"
            else:
                step_percent = 0
                step_status = "pending"
            steps.append(
                {
                    "key": key,
                    "label": labels[key],
                    "percent": step_percent,
                    "status": step_status,
                    "message": message if i == position else "",
                }
            )

        return {
            "job_id": job.id,
            "filename": filename,
            "status": public_status,
            "durable_status": job.status,
            "current_step": stage,
            "message": message,
            "total_chunks": progress.get("total_chunks", 0),
            "processed_chunks": progress.get("processed_chunks", 0),
            "error": job.error_code,
            "attempt": job.attempt,
            "created_at": utc_iso(job.created_at),
            "updated_at": utc_iso(job.updated_at),
            "steps": steps,
        }

    # 按知识库和任务类型查询最近任务并格式化。
    async def list_jobs(self, user, kb_id: str, action: str = "index") -> list[dict]:
        async with self.factory() as db:
            await self.base(db, kb_id, user)
            stmt = (
                select(IndexJob, Document.filename)
                .join(DocumentVersion, DocumentVersion.id == IndexJob.version_id)
                .join(Document, Document.id == DocumentVersion.document_id)
                .where(Document.knowledge_base_id == kb_id, IndexJob.action == action)
                .order_by(IndexJob.created_at.desc())
                .limit(100)
            )
            rows = (await db.execute(stmt)).all()
            return [self.job_payload(job, filename) for job, filename in rows]

    # 立即撤销文档发布范围，安排版本清理并取消过时索引任务。
    async def retire(self, user, kb_id: str, filename: str):
        async with self.factory() as db, db.begin():
            await self.base(db, kb_id, user, write=True)
            doc_stmt = (
                select(Document)
                .where(Document.knowledge_base_id == kb_id, Document.filename == filename)
                .with_for_update()
            )
            doc = (await db.execute(doc_stmt)).scalar_one_or_none()
            if doc is None or doc.retired:
                raise DocumentNotFoundError()
            now = await db_now(db)
            versions_stmt = select(DocumentVersion).where(
                DocumentVersion.document_id == doc.id,
                DocumentVersion.status != "cleaned",
            )
            versions = (await db.execute(versions_stmt)).scalars().all()
            jobs = []
            for version in versions:
                version.status = "retired"
                await db.execute(
                    update(IndexJob)
                    .where(
                        IndexJob.version_id == version.id,
                        IndexJob.action == "index",
                        IndexJob.status.in_(["pending", "retry"]),
                    )
                    .values(status="cancelled")
                )
                jobs.append(await self._cleanup(db, version, now, immediate=True))
            doc.current_version_id = None
            doc.pending_version_id = None
            doc.publication_fence += 1
            doc.retired = True
            await db.flush()
            return jobs[0].id if jobs else None

    # 复核用户认证版本和知识库授权，生成当前可检索的已发布版本列表。
    async def targets(self, user_id: int, kb_ids=None, auth_version: int | None = None):
        ids = list(dict.fromkeys(kb_ids if kb_ids is not None else [DEFAULT_KB]))
        if len(ids) > 20:
            raise TooManyKnowledgeBasesError()
        async with self.factory() as db:
            user = await db.get(User, user_id)
            if user is None or (auth_version is not None and user.auth_version != auth_version):
                raise RetrievalAuthInvalidError()
            for kb_id in ids:
                await self.base(db, kb_id, user)
            stmt = (
                select(DocumentVersion, Document.knowledge_base_id)
                .join(Document, Document.current_version_id == DocumentVersion.id)
                .where(
                    Document.knowledge_base_id.in_(ids),
                    Document.retired.is_(False),
                    DocumentVersion.status == "published",
                )
            )
            rows = (await db.execute(stmt)).all()
            return tuple(
                RetrievalTarget(
                    v.id,
                    kb,
                    v.collection_name,
                    v.legacy,
                    tuple(v.manifest.get("leaf_ids", [])),
                    tuple(v.manifest.get("parent_ids", [])),
                )
                for v, kb in rows
            )

    # 加锁领取待执行或租约过期任务，更新租约代次和工作进程归属。
    async def claim(self, worker_id: str):
        async with self.factory() as db, db.begin():
            now = await db_now(db)
            # 待处理、待重试或租约过期的运行任务都可进入领取候选。
            is_waiting = IndexJob.status.in_(["pending", "retry"])
            is_lease_expired = and_(IndexJob.status == "running", IndexJob.lease_until <= now)
            is_retry_due = or_(IndexJob.next_retry_at.is_(None), IndexJob.next_retry_at <= now)
            # 跳过已被其他事务锁定的行，避免工作进程互相阻塞。
            jobs_stmt = (
                select(IndexJob)
                .where(or_(is_waiting, is_lease_expired), is_retry_due)
                .order_by(IndexJob.created_at)
                .with_for_update(skip_locked=True)
                .limit(20)
            )
            jobs = (await db.execute(jobs_stmt)).scalars().all()
            for job in jobs:
                if job.action == "cleanup":
                    running_stmt = select(IndexJob.id).where(
                        IndexJob.version_id == job.version_id,
                        IndexJob.action == "index",
                        IndexJob.status == "running",
                        IndexJob.lease_until > now,
                    )
                    if (await db.execute(running_stmt)).first():
                        continue
                version = await db.get(DocumentVersion, job.version_id)
                if job.action == "index" and version.build_fingerprint != build_fingerprint():
                    continue
                if job.action == "index" and version.status not in {"pending", "building"}:
                    job.status = "cancelled"
                    continue
                if job.attempt >= get_settings().index_job_max_attempts:
                    job.status = "dead_letter"
                    job.error_code = "ATTEMPTS_EXHAUSTED"
                    if job.action == "index":
                        version.status = "failed"
                        await db.execute(
                            update(Document)
                            .where(
                                Document.id == version.document_id,
                                Document.pending_version_id == version.id,
                            )
                            .values(pending_version_id=None)
                        )
                        await self._cleanup(db, version, now, immediate=True)
                    continue
                job.attempt += 1
                job.lease_generation += 1
                job.lease_owner = worker_id
                job.lease_until = now + timedelta(seconds=get_settings().index_job_lease_seconds)
                job.status = "running"
                if job.action == "index":
                    version.status = "building"
                await db.flush()
                return {
                    "id": job.id,
                    "version_id": job.version_id,
                    "action": job.action,
                    "generation": job.lease_generation,
                    "owner": worker_id,
                }
        return None

    # 校验任务租约、工作进程与代次，拒绝失去所有权的写入。
    async def owned(self, db, claim, *, lock: bool = False):
        now = await db_now(db)
        query = select(IndexJob).where(
            IndexJob.id == claim["id"],
            IndexJob.status == "running",
            IndexJob.lease_owner == claim["owner"],
            IndexJob.lease_generation == claim["generation"],
            IndexJob.lease_until > now,
        )
        if lock:
            query = query.with_for_update()
        job = (await db.execute(query)).scalar_one_or_none()
        if job is None:
            raise OwnershipLost("STALE_WORKER")
        return job

    # 在确认租约有效后延长当前任务的租约期限。
    async def heartbeat(self, claim) -> None:
        async with self.factory() as db, db.begin():
            job = await self.owned(db, claim, lock=True)
            job.lease_until = await db_now(db) + timedelta(
                seconds=get_settings().index_job_lease_seconds
            )

    # 验证任务所有权及候选有效性，再更新执行阶段与进度。
    async def stage(self, claim, stage: str, progress=None) -> None:
        async with self.factory() as db, db.begin():
            job = await self.owned(db, claim, lock=True)
            version = await db.get(DocumentVersion, job.version_id)
            doc = await db.get(Document, version.document_id)
            if job.action == "index" and (
                doc.pending_version_id != version.id
                or doc.publication_fence != version.publication_fence
                or doc.retired
            ):
                job.status = "cancelled"
            else:
                job.stage = stage
                if progress is not None:
                    job.progress = progress
                return
        raise OwnershipLost("CANDIDATE_SUPERSEDED")

    # 在同一事务中校验发布栅栏，切换当前版本并安排旧版本清理。
    async def publish(self, claim, manifest: dict) -> bool:
        async with self.factory() as db, db.begin():
            version = await db.get(DocumentVersion, claim["version_id"])
            doc_stmt = select(Document).where(Document.id == version.document_id).with_for_update()
            doc = (await db.execute(doc_stmt)).scalar_one()
            # 1. 持有文档行锁后复核租约；随后检查候选指针和发布栅栏。
            job = await self.owned(db, claim, lock=True)
            if (
                doc.pending_version_id != version.id
                or doc.publication_fence != version.publication_fence
                or doc.retired
                or version.status != "building"
            ):
                job.status = "cancelled"
                return False
            now = await db_now(db)
            # 2. 校验通过后登记旧版本清理，再原子切换当前发布指针。
            previous = None
            if doc.current_version_id:
                previous = await db.get(DocumentVersion, doc.current_version_id)
            if previous is not None:
                previous.status = "superseded"
                await self._cleanup(db, previous, now)
            version.manifest = manifest
            version.status = "published"
            version.published_at = now
            doc.current_version_id = version.id
            doc.pending_version_id = None
            job.status = "completed"
            job.stage = "publish"
            job.error_code = None
            return True

    # 登记任务错误，按次数指数退避重试或标记最终失败。
    async def fail(self, claim, code: str, retryable: bool = True) -> None:
        async with self.factory() as db, db.begin():
            version = await db.get(DocumentVersion, claim["version_id"])
            doc_stmt = select(Document).where(Document.id == version.document_id).with_for_update()
            doc = (await db.execute(doc_stmt)).scalar_one()
            job = await self.owned(db, claim, lock=True)
            if job.action == "index" and (doc.pending_version_id != version.id or doc.retired):
                job.status = "cancelled"
                return
            now = await db_now(db)
            job.error_code = code
            if retryable and job.attempt < get_settings().index_job_max_attempts:
                job.status = "retry"
                job.next_retry_at = now + timedelta(
                    seconds=get_settings().index_retry_seconds * 2 ** (job.attempt - 1)
                )
            else:
                job.status = "dead_letter" if retryable else "failed"
                if job.action == "index":
                    version.status = "failed"
                    doc.pending_version_id = None
                    await self._cleanup(db, version, now, immediate=True)

    # 登记工作进程的存活时间与构建配置指纹。
    async def worker_heartbeat(self, worker_id: str) -> None:
        async with self.factory() as db, db.begin():
            row = await db.get(WorkerHeartbeat, worker_id)
            if row is None:
                row = WorkerHeartbeat(
                    worker_id=worker_id,
                    build_fingerprint=build_fingerprint(),
                    heartbeat_at=await db_now(db),
                )
                db.add(row)
            else:
                row.heartbeat_at = await db_now(db)
                row.build_fingerprint = build_fingerprint()

    # 检查是否存在心跳新鲜且构建配置匹配的索引工作进程。
    async def worker_ready(self) -> bool:
        async with self.factory() as db:
            now = await db_now(db)
            stmt = (
                select(WorkerHeartbeat.worker_id)
                .where(
                    WorkerHeartbeat.heartbeat_at > now - timedelta(seconds=30),
                    WorkerHeartbeat.build_fingerprint == build_fingerprint(),
                )
                .limit(1)
            )
            result = await db.execute(stmt)
            return result.first() is not None


document_repository = DocumentRepository()
