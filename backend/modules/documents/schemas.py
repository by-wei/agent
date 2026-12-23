"""定义文档列表接口的响应数据结构。"""

from pydantic import BaseModel


class DocumentInfo(BaseModel):
    document_id: str | None = None
    version_id: str | None = None
    knowledge_base_id: str | None = None
    version_number: int | None = None
    indexing_status: str | None = None
    pending_job_id: str | None = None
    filename: str
    file_type: str
    chunk_count: int
    uploaded_at: str | None = None


class DocumentListResponse(BaseModel):
    documents: list[DocumentInfo]
