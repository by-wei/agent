"""定义知识库与成员授权接口的请求校验与响应数据结构。"""

from pydantic import BaseModel, Field


class CreateKnowledgeBase(BaseModel):
    name: str = Field(min_length=1, max_length=150)


class MembershipRequest(BaseModel):
    username: str = Field(min_length=1, max_length=100)
    role: str | None = None
