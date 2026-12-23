"""定义聊天会话与回答生成接口的请求校验与响应数据结构。"""

from pydantic import BaseModel, Field


class ChatRequest(BaseModel):
    request_id: str | None = Field(default=None, min_length=1, max_length=64)
    knowledge_base_ids: list[str] | None = None
    web_research: bool = False
    message: str
    session_id: str | None = Field(default="default_session", min_length=1, max_length=120)


class RetrievedChunk(BaseModel):
    document_version_id: str | None = None
    knowledge_base_id: str | None = None
    chunk_id: str | None = None
    content_sha256: str | None = None
    filename: str
    page_number: str | int | None = None
    text: str | None = None
    score: float | None = None
    rrf_rank: int | None = None
    rerank_score: float | None = None


class RagTrace(BaseModel):
    web_sources: list[dict[str, str]] | None = None
    tool_used: bool
    tool_name: str
    query: str | None = None
    expanded_query: str | None = None
    step_back_question: str | None = None
    step_back_answer: str | None = None
    expansion_type: str | None = None
    hypothetical_doc: str | None = None
    retrieval_stage: str | None = None
    grade_score: str | None = None
    grade_route: str | None = None
    rewrite_needed: bool | None = None
    rewrite_strategy: str | None = None
    rewrite_query: str | None = None
    rerank_enabled: bool | None = None
    rerank_applied: bool | None = None
    rerank_model: str | None = None
    rerank_endpoint: str | None = None
    rerank_error: str | None = None
    retrieval_mode: str | None = None
    retrieval_error: str | None = None
    auto_merge_error: str | None = None
    candidate_k: int | None = None
    leaf_retrieve_level: int | None = None
    auto_merge_enabled: bool | None = None
    auto_merge_applied: bool | None = None
    auto_merge_threshold: int | None = None
    auto_merge_replaced_chunks: int | None = None
    auto_merge_steps: int | None = None
    retrieved_chunks: list[RetrievedChunk] | None = None
    initial_retrieved_chunks: list[RetrievedChunk] | None = None
    expanded_retrieved_chunks: list[RetrievedChunk] | None = None


class ChatResponse(BaseModel):
    response: str
    rag_trace: RagTrace | None = None


class MessageInfo(BaseModel):
    id: int | None = None
    run_id: str | None = None
    generation_status: str | None = None
    generation_error: str | None = None
    rag_steps: list[dict] | None = None
    type: str
    content: str
    timestamp: str
    rag_trace: RagTrace | None = None


class SessionMessagesResponse(BaseModel):
    messages: list[MessageInfo]
    active_run: dict | None = None


class SessionInfo(BaseModel):
    session_id: str
    updated_at: str
    message_count: int


class SessionListResponse(BaseModel):
    sessions: list[SessionInfo]


class SessionDeleteResponse(BaseModel):
    session_id: str
    message: str
