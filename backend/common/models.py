"""定义全部业务 ORM 模型共用的 SQLAlchemy 声明式基类与通用时间戳 Mixin。"""

from datetime import datetime

from sqlalchemy import DateTime, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    """全部业务 ORM 模型的声明式基类。"""

    def __repr__(self) -> str:
        """只输出类名与主键，避免在日志中意外暴露密码哈希或大段文本。"""
        cls_name = self.__class__.__name__
        pk = getattr(self, "id", None)
        return f"<{cls_name} id={pk!r}>"


class CreatedAtMixin:
    """由数据库兜底生成的 UTC 创建时间（连接层统一 SET time_zone = '+00:00'）。"""

    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        server_default=func.now(),
        nullable=False,
    )


class UpdatedAtMixin:
    """由数据库兜底生成与更新的 UTC 修改时间。"""

    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )
