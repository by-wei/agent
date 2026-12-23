"""实现文档版本与索引任务的业务规则，协调仓储与下层能力。"""

import asyncio
import hashlib
from pathlib import Path
from uuid import uuid4

from fastapi.responses import JSONResponse

from backend.core.config import get_settings
from backend.modules.documents.exceptions import (
    DocumentIndexFailedError,
    EmptyFileError,
    FileTooLargeError,
    InvalidFilenameError,
)
from backend.modules.documents.repository import DocumentRepository, document_repository
from backend.modules.knowledge.models import DEFAULT_KB

RESERVED_FILENAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
SUPPORTED_EXTENSIONS = {".pdf", ".docx", ".xlsx", ".xls", ".txt"}


# 限制文件名长度、扩展名和路径分隔符，提前拒绝不受支持的上传。
def validate_filename(filename: str) -> str:
    name = (filename or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    has_invalid_char = any(ord(c) < 32 or c in '<>:"|?*' for c in name)
    stem = name.split(".", 1)[0].upper()
    if (
        not name
        or name in {".", ".."}
        or len(name.encode("utf-8")) > 200
        or has_invalid_char
        or stem in RESERVED_FILENAMES
    ):
        raise InvalidFilenameError("文件名无效")
    if Path(name).suffix.lower() not in SUPPORTED_EXTENSIONS:
        raise InvalidFilenameError("仅支持 PDF、DOCX、Excel 和 UTF-8 Txt 文档")
    return name


class DocumentService:
    # 注入文档仓储并读取上传存储配置。
    def __init__(self, repository: DocumentRepository = document_repository):
        self.repository = repository
        self.catalog = repository

    # 列出用户在目标知识库中可见的文档状态。
    async def list_documents(self, user, kb_id: str = DEFAULT_KB):
        return await self.repository.list_documents(user, kb_id)

    # 按知识库和任务动作列出持久索引任务。
    async def list_jobs(self, user, kb_id: str = DEFAULT_KB, action: str = "index"):
        return await self.repository.list_jobs(user, kb_id, action=action)

    # 查询并校验单个文档任务的访问权限。
    async def get_job(self, user, job_id: str):
        return await self.repository.job(user, job_id)

    # 读取当前用户可访问文档的版本历史。
    async def list_versions(self, user, document_id: str):
        return await self.repository.versions(user, document_id)

    # 校验权限与文件，将内容分块写入暂存文件后提交持久索引任务。
    async def start_upload(self, upload, user, kb_id: str = DEFAULT_KB):
        async with self.repository.factory() as db:
            await self.repository.base(db, kb_id, user, write=True)
        filename = validate_filename(upload.filename)
        directory = get_settings().upload_dir
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f".uploading-{uuid4().hex}-{filename}"
        size = 0
        digest = hashlib.sha256()
        try:
            with path.open("wb") as output:
                while True:
                    chunk = await upload.read(1024 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > get_settings().max_upload_bytes:
                        raise FileTooLargeError()
                    digest.update(chunk)
                    await asyncio.to_thread(output.write, chunk)
            if not size:
                raise EmptyFileError()
            job_id, document_id, version_id = await self.repository.submit(
                user, kb_id, filename, path, digest.hexdigest()
            )
            return {
                "job_id": job_id,
                "filename": filename,
                "message": "文档已保存，持久化索引任务已入队",
                "document_id": document_id,
                "version_id": version_id,
                "knowledge_base_id": kb_id,
            }
        finally:
            path.unlink(missing_ok=True)

    # 复用后台上传任务并等待终态，保持同步上传接口的既有行为。
    async def upload(self, upload, user, kb_id: str = DEFAULT_KB):
        submitted = await self.start_upload(upload, user, kb_id)
        for _ in range(240):
            job = await self.repository.job(user, submitted["job_id"])
            if job["durable_status"] == "completed":
                return {
                    "filename": submitted["filename"],
                    "chunks_processed": job["total_chunks"],
                    "message": "文档新版本已完整入库并发布",
                }
            if job["status"] == "failed":
                raise DocumentIndexFailedError("文档处理失败：" + (job["error"] or "INDEX_FAILED"))
            await asyncio.sleep(0.5)
        return JSONResponse(submitted, status_code=202)

    # 校验文件名并提交文档退役任务，由独立工作进程清理资源。
    async def delete(self, filename: str, user, kb_id: str = DEFAULT_KB):
        filename = validate_filename(filename)
        job_id = await self.repository.retire(user, kb_id, filename)
        return {
            "job_id": job_id,
            "filename": filename,
            "chunks_deleted": 0,
            "message": "文档已撤销检索权限，后台将清理对应版本",
        }


document_service = DocumentService()
