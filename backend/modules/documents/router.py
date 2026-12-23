"""定义文档版本与索引任务的 HTTP 路由，完成依赖注入并调用服务层。"""

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile

from backend.core.security import get_current_user
from backend.modules.auth.models import User
from backend.modules.documents.schemas import DocumentInfo, DocumentListResponse
from backend.modules.documents.service import DocumentService, document_service

router = APIRouter(prefix="/documents", tags=["documents"])


# 校验当前用户拥有管理员维护权限。
def get_document_writer(user: User = Depends(get_current_user)) -> User:
    if user.role != "admin":
        raise HTTPException(403, "仅管理员可维护知识库文档")
    return user


# 提供可被测试替换的文档服务依赖。
def get_document_service() -> DocumentService:
    return document_service


# 返回指定知识库中的文档列表。
@router.get("", response_model=DocumentListResponse)
async def list_documents(
    knowledge_base_id: str = "kb_default",
    user: User = Depends(get_current_user),
    service: DocumentService = Depends(get_document_service),
):
    return DocumentListResponse(
        documents=[DocumentInfo(**d) for d in await service.list_documents(user, knowledge_base_id)]
    )


# 接收上传文件并返回可轮询的索引任务。
@router.post("/upload/async")
async def start_upload(
    file: UploadFile = File(...),
    knowledge_base_id: str = "kb_default",
    user: User = Depends(get_document_writer),
    service: DocumentService = Depends(get_document_service),
):
    return await service.start_upload(file, user, knowledge_base_id)


# 接收上传文件并等待后台索引任务完成。
@router.post("/upload")
async def upload(
    file: UploadFile = File(...),
    knowledge_base_id: str = "kb_default",
    user: User = Depends(get_document_writer),
    service: DocumentService = Depends(get_document_service),
):
    return await service.upload(file, user, knowledge_base_id)


# 返回指定知识库中的上传索引任务列表。
@router.get("/upload/jobs")
async def list_jobs(
    knowledge_base_id: str = "kb_default",
    user: User = Depends(get_current_user),
    service: DocumentService = Depends(get_document_service),
):
    return await service.list_jobs(user, knowledge_base_id)


# 读取上传任务状态并校验当前用户的访问权限。
@router.get("/upload/jobs/{job_id}")
async def upload_job(
    job_id: str,
    user: User = Depends(get_current_user),
    service: DocumentService = Depends(get_document_service),
):
    return await service.get_job(user, job_id)


# 读取删除任务状态并校验当前用户的访问权限。
@router.get("/delete/jobs/{job_id}")
async def delete_job(
    job_id: str,
    user: User = Depends(get_current_user),
    service: DocumentService = Depends(get_document_service),
):
    return await service.get_job(user, job_id)


# 提交后台删除任务并立即返回任务标识。
@router.delete("/delete/async/{filename}")
async def delete_async(
    filename: str,
    knowledge_base_id: str = "kb_default",
    user: User = Depends(get_document_writer),
    service: DocumentService = Depends(get_document_service),
):
    return await service.delete(filename, user, knowledge_base_id)


# 通过兼容接口提交文档删除操作。
@router.delete("/{filename}")
async def delete(
    filename: str,
    knowledge_base_id: str = "kb_default",
    user: User = Depends(get_document_writer),
    service: DocumentService = Depends(get_document_service),
):
    return await service.delete(filename, user, knowledge_base_id)


# 返回指定文档的历史版本与当前发布状态。
@router.get("/by-id/{document_id}/versions")
async def versions(
    document_id: str,
    user: User = Depends(get_current_user),
    service: DocumentService = Depends(get_document_service),
):
    return {"versions": await service.list_versions(user, document_id)}
