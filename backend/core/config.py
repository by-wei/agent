"""按业务域分层管理应用配置，统一读取根目录 .env 并提供启动校验。"""

from functools import lru_cache
from pathlib import Path
from typing import Any

from pydantic import (
    AliasChoices,
    Field,
    SecretStr,
    computed_field,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url

# 基于当前文件向上两级定位仓库根目录，不依赖启动命令所在目录。
PROJECT_ROOT = Path(__file__).resolve().parents[2]
_UNSET = object()


def _resolve_project_path(value: Any) -> Path:
    """将相对存储路径解析为以仓库根目录为基准的绝对路径。"""
    path = Path(value).expanduser()
    return path if path.is_absolute() else PROJECT_ROOT / path


class EnvSettings(BaseSettings):
    """公共配置基类，统一指定仓库根目录的 .env 加载规则。"""

    model_config = SettingsConfigDict(
        env_file=(PROJECT_ROOT / ".env",),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
        populate_by_name=True,
    )


class AppSettings(EnvSettings):
    """应用监听、日志级别与跨域来源配置。"""

    name: str = Field(default="SuperMew API", validation_alias=AliasChoices("APP_NAME", "name"))
    host: str = Field(default="127.0.0.1", validation_alias=AliasChoices("APP_HOST", "host"))
    port: int = Field(
        default=8000, ge=1, le=65535, validation_alias=AliasChoices("APP_PORT", "port")
    )
    log_level: str = Field(default="INFO", validation_alias=AliasChoices("LOG_LEVEL", "log_level"))
    cors_allow_origins: str = Field(
        default=(
            "http://127.0.0.1:8000,http://localhost:8000,"
            "http://127.0.0.1:5173,http://localhost:5173"
        ),
        validation_alias=AliasChoices("CORS_ALLOW_ORIGINS", "cors_allow_origins"),
    )

    # 将逗号分隔的来源配置转换为已去空白的来源列表。
    @computed_field
    @property
    def cors_origins(self) -> list[str]:
        return [origin.strip() for origin in self.cors_allow_origins.split(",") if origin.strip()]

    # 拒绝在携带 Cookie 凭据模式下使用通配跨域来源。
    @model_validator(mode="after")
    def validate_cors_origins(self):
        if "*" in self.cors_origins:
            raise ValueError("CORS_ALLOW_ORIGINS cannot include '*' with credentials enabled")
        return self


class DatabaseSettings(EnvSettings):
    """MySQL 数据库连接与建表策略配置。"""

    # 仅开发环境显式开启自动补建表；正式结构变更通过 Alembic 迁移完成。
    auto_create: bool = Field(
        default=False, validation_alias=AliasChoices("DATABASE_AUTO_CREATE", "auto_create")
    )
    url: SecretStr = Field(
        default=SecretStr(""), validation_alias=AliasChoices("DATABASE_URL", "url")
    )

    # 确认数据库连接使用受支持的异步 MySQL 驱动。
    def validate(self) -> str:
        raw_url = self.url.get_secret_value()
        if not raw_url:
            raise RuntimeError("DATABASE_URL is required")
        if make_url(raw_url).drivername != "mysql+asyncmy":
            raise RuntimeError("DATABASE_URL must use the async MySQL driver mysql+asyncmy://")
        return raw_url


class RedisSettings(EnvSettings):
    """Redis 缓存、超时与任务状态保留时间配置。"""

    url: SecretStr = Field(
        default=SecretStr("redis://127.0.0.1:6379/0"),
        validation_alias=AliasChoices("REDIS_URL", "url"),
    )
    # 隔离缓存命名空间，防止不同环境或应用的键相互覆盖。
    key_prefix: str = Field(
        default="supermew", validation_alias=AliasChoices("REDIS_KEY_PREFIX", "key_prefix")
    )
    cache_ttl_seconds: int = Field(
        default=300,
        gt=0,
        validation_alias=AliasChoices("REDIS_CACHE_TTL_SECONDS", "cache_ttl_seconds"),
    )
    timeout_seconds: float = Field(
        default=2,
        gt=0,
        validation_alias=AliasChoices("REDIS_TIMEOUT_SECONDS", "timeout_seconds"),
    )
    job_state_ttl_seconds: int = Field(
        default=86400,
        gt=0,
        validation_alias=AliasChoices("JOB_STATE_TTL_SECONDS", "job_state_ttl_seconds"),
    )


class LLMSettings(EnvSettings):
    """对话、评分与调用重试配置。"""

    # API_KEY 优先读取，同时兼容历史变量名 ARK_API_KEY。
    api_key: SecretStr = Field(
        default=SecretStr(""),
        validation_alias=AliasChoices("API_KEY", "ARK_API_KEY", "api_key"),
    )
    chat_model: str = Field(
        default="",
        validation_alias=AliasChoices("MODEL", "CHAT_MODEL", "chat_model", "model"),
    )
    base_url: str = Field(default="", validation_alias=AliasChoices("BASE_URL", "base_url"))
    grade_model: str = Field(
        default="", validation_alias=AliasChoices("GRADE_MODEL", "grade_model")
    )
    timeout_seconds: float = Field(
        default=60,
        gt=0,
        validation_alias=AliasChoices("MODEL_TIMEOUT_SECONDS", "timeout_seconds"),
    )
    max_retries: int = Field(
        default=2, ge=0, validation_alias=AliasChoices("MODEL_MAX_RETRIES", "max_retries")
    )

    @property
    def model(self) -> str:
        """兼容旧调用，分组配置继续以 chat_model 为实际字段。"""
        return self.chat_model


class RAGSettings(EnvSettings):
    """Milvus、向量模型、BM25、重排与自动合并检索配置。"""

    milvus_host: str = Field(
        default="127.0.0.1", validation_alias=AliasChoices("MILVUS_HOST", "milvus_host")
    )
    milvus_port: int = Field(
        default=19530,
        ge=1,
        le=65535,
        validation_alias=AliasChoices("MILVUS_PORT", "milvus_port"),
    )
    # 旧语料与评测集合，新上传版本使用独立集合。
    milvus_collection: str = Field(
        default="embeddings_collection",
        validation_alias=AliasChoices("MILVUS_COLLECTION", "milvus_collection"),
    )
    milvus_timeout_seconds: float = Field(
        default=10,
        gt=0,
        validation_alias=AliasChoices("MILVUS_TIMEOUT_SECONDS", "milvus_timeout_seconds"),
    )
    # 密集向量维度必须与模型输出及集合结构一致。
    dense_embedding_dim: int = Field(
        default=1024,
        gt=0,
        validation_alias=AliasChoices("DENSE_EMBEDDING_DIM", "dense_embedding_dim"),
    )
    embedding_model: str = Field(
        default="BAAI/bge-m3", validation_alias=AliasChoices("EMBEDDING_MODEL", "embedding_model")
    )
    embedding_device: str = Field(
        default="cpu", validation_alias=AliasChoices("EMBEDDING_DEVICE", "embedding_device")
    )
    # 默认只读取本地模型文件，避免启动期间自动下载。
    embedding_local_files_only: bool = Field(
        default=True,
        validation_alias=AliasChoices("EMBEDDING_LOCAL_FILES_ONLY", "embedding_local_files_only"),
    )
    model_cache_dir: Path = Field(
        default=PROJECT_ROOT / "models",
        validation_alias=AliasChoices("MODEL_CACHE_DIR", "model_cache_dir"),
    )
    # 旧语料的 BM25 统计文件；新版本索引使用服务端 BM25。
    bm25_state_path: Path = Field(
        default=PROJECT_ROOT / "data/bm25_state.json",
        validation_alias=AliasChoices("BM25_STATE_PATH", "bm25_state_path"),
    )
    # 重排模型、服务地址与密钥共同决定重排能力是否启用。
    rerank_model: str = Field(
        default="", validation_alias=AliasChoices("RERANK_MODEL", "rerank_model")
    )
    rerank_binding_host: str = Field(
        default="", validation_alias=AliasChoices("RERANK_BINDING_HOST", "rerank_binding_host")
    )
    rerank_api_key: SecretStr = Field(
        default=SecretStr(""), validation_alias=AliasChoices("RERANK_API_KEY", "rerank_api_key")
    )
    auto_merge_enabled: bool = Field(
        default=True, validation_alias=AliasChoices("AUTO_MERGE_ENABLED", "auto_merge_enabled")
    )
    # 同父块的最少命中子块数，达到后尝试向上合并。
    auto_merge_threshold: int = Field(
        default=2,
        gt=0,
        validation_alias=AliasChoices("AUTO_MERGE_THRESHOLD", "auto_merge_threshold"),
    )
    leaf_retrieve_level: int = Field(
        default=3,
        ge=1,
        le=3,
        validation_alias=AliasChoices("LEAF_RETRIEVE_LEVEL", "leaf_retrieve_level"),
    )

    @field_validator("bm25_state_path", "model_cache_dir", mode="before")
    @classmethod
    def resolve_storage_path(cls, value: Any) -> Path:
        return _resolve_project_path(value)

    # 根据主机和端口拼接向量数据库连接地址。
    @computed_field
    @property
    def milvus_uri(self) -> str:
        return f"http://{self.milvus_host}:{self.milvus_port}"


class ChatContextSettings(EnvSettings):
    """单会话上下文滑动窗口与累计摘要配置。"""

    # 超过此原文数量时触发摘要，近期保留数必须更小。
    context_max_messages: int = Field(
        default=50,
        gt=0,
        validation_alias=AliasChoices("CONTEXT_MAX_MESSAGES", "context_max_messages"),
    )
    context_keep_recent: int = Field(
        default=10,
        gt=0,
        validation_alias=AliasChoices("CONTEXT_KEEP_RECENT", "context_keep_recent"),
    )

    @model_validator(mode="after")
    def validate_context_limits(self):
        if self.context_keep_recent >= self.context_max_messages:
            raise ValueError("CONTEXT_KEEP_RECENT must be smaller than CONTEXT_MAX_MESSAGES")
        return self


class AuthSettings(EnvSettings):
    """身份认证、JWT 签名、刷新 Cookie 与入口限流配置。"""

    # 身份令牌签名配置，启动时必须通过密钥有效性校验。
    jwt_secret_key: SecretStr = Field(
        default=SecretStr(""), validation_alias=AliasChoices("JWT_SECRET_KEY", "jwt_secret_key")
    )
    jwt_algorithm: str = Field(
        default="HS256", validation_alias=AliasChoices("JWT_ALGORITHM", "jwt_algorithm")
    )
    jwt_expire_minutes: int = Field(
        default=15, gt=0, validation_alias=AliasChoices("JWT_EXPIRE_MINUTES", "jwt_expire_minutes")
    )
    admin_invite_code: SecretStr = Field(
        default=SecretStr(""),
        validation_alias=AliasChoices("ADMIN_INVITE_CODE", "admin_invite_code"),
    )
    password_pbkdf2_rounds: int = Field(
        default=310000,
        ge=100000,
        validation_alias=AliasChoices("PASSWORD_PBKDF2_ROUNDS", "password_pbkdf2_rounds"),
    )
    refresh_days: int = Field(
        default=7, ge=1, le=90, validation_alias=AliasChoices("AUTH_REFRESH_DAYS", "refresh_days")
    )
    # 控制刷新凭据是否仅经加密连接传输。
    cookie_secure: bool = Field(
        default=False, validation_alias=AliasChoices("AUTH_COOKIE_SECURE", "cookie_secure")
    )
    cookie_name: str = Field(
        default="supermew_refresh",
        validation_alias=AliasChoices("AUTH_COOKIE_NAME", "cookie_name"),
    )
    # 认证请求独立限制大小，避免在凭据校验前读取大量数据。
    body_limit_bytes: int = Field(
        default=16384,
        ge=1024,
        validation_alias=AliasChoices("AUTH_BODY_LIMIT_BYTES", "body_limit_bytes"),
    )
    # 启用时缓存故障会拒绝受保护请求，避免绕过限流。
    rate_limit_enabled: bool = Field(
        default=True, validation_alias=AliasChoices("RATE_LIMIT_ENABLED", "rate_limit_enabled")
    )
    rate_limit_hmac_key: SecretStr = Field(
        default=SecretStr(""),
        validation_alias=AliasChoices("RATE_LIMIT_HMAC_KEY", "rate_limit_hmac_key"),
    )

    # 获取签名密钥并拒绝空值或强度不足的配置。
    def signing_key(self) -> str:
        key = self.jwt_secret_key.get_secret_value().strip()
        if len(key) < 32 or key in {
            "replace-with-strong-random-secret",
            "change-this-secret",
            "your-secret-key",
        }:
            raise RuntimeError("JWT_SECRET_KEY must be a strong secret of at least 32 characters")
        return key


class DocumentSettings(EnvSettings):
    """文档上传存储、不可变版本集合与独立索引 worker 配置。"""

    upload_dir: Path = Field(
        default=PROJECT_ROOT / "data/documents",
        validation_alias=AliasChoices("UPLOAD_DIR", "upload_dir"),
    )
    # 上传文件的最大字节数，中间件还会预留表单封装开销。
    max_upload_bytes: int = Field(
        default=50 * 1024 * 1024,
        gt=0,
        validation_alias=AliasChoices("MAX_UPLOAD_BYTES", "max_upload_bytes"),
    )
    # 新上传文档的独立版本集合，禁止与旧评测集合重名。
    version_collection: str = Field(
        default="supermew_document_versions",
        validation_alias=AliasChoices("VERSION_COLLECTION", "version_collection"),
    )
    index_worker_required: bool = Field(
        default=True,
        validation_alias=AliasChoices("INDEX_WORKER_REQUIRED", "index_worker_required"),
    )
    # 任务租约、最大尝试次数与退避时间决定故障后的恢复方式。
    index_job_lease_seconds: int = Field(
        default=60,
        ge=15,
        validation_alias=AliasChoices("INDEX_JOB_LEASE_SECONDS", "index_job_lease_seconds"),
    )
    index_job_max_attempts: int = Field(
        default=3,
        ge=1,
        le=10,
        validation_alias=AliasChoices("INDEX_JOB_MAX_ATTEMPTS", "index_job_max_attempts"),
    )
    index_retry_seconds: int = Field(
        default=10,
        ge=1,
        validation_alias=AliasChoices("INDEX_RETRY_SECONDS", "index_retry_seconds"),
    )
    # 旧版本发布替换后的清理宽限期，避免立即移除仍在读取的数据。
    index_cleanup_grace_seconds: int = Field(
        default=3600,
        ge=0,
        validation_alias=AliasChoices("INDEX_CLEANUP_GRACE_SECONDS", "index_cleanup_grace_seconds"),
    )

    @field_validator("upload_dir", mode="before")
    @classmethod
    def resolve_upload_dir(cls, value: Any) -> Path:
        return _resolve_project_path(value)


class WebResearchSettings(EnvSettings):
    """Tavily 联网研究凭据与单轮调用预算配置。"""

    tavily_api_key: SecretStr = Field(
        default=SecretStr(""), validation_alias=AliasChoices("TAVILY_API_KEY", "tavily_api_key")
    )
    enabled: bool = Field(
        default=True, validation_alias=AliasChoices("WEB_RESEARCH_ENABLED", "enabled")
    )
    timeout_seconds: float = Field(
        default=20,
        gt=0,
        le=60,
        validation_alias=AliasChoices("WEB_TIMEOUT_SECONDS", "timeout_seconds"),
    )
    # 单请求联网调用预算与单次搜索结果上限。
    max_calls: int = Field(
        default=6, ge=1, le=10, validation_alias=AliasChoices("WEB_MAX_CALLS", "max_calls")
    )
    max_results: int = Field(
        default=3, ge=1, le=5, validation_alias=AliasChoices("WEB_MAX_RESULTS", "max_results")
    )


class WeatherSettings(EnvSettings):
    """高德天气工具配置。"""

    amap_weather_api: str = Field(
        default="", validation_alias=AliasChoices("AMAP_WEATHER_API", "amap_weather_api")
    )
    amap_api_key: SecretStr = Field(
        default=SecretStr(""), validation_alias=AliasChoices("AMAP_API_KEY", "amap_api_key")
    )


_SECTION_TYPES: dict[str, type[EnvSettings]] = {
    "app": AppSettings,
    "db": DatabaseSettings,
    "redis": RedisSettings,
    "llm": LLMSettings,
    "rag": RAGSettings,
    "chat_context": ChatContextSettings,
    "auth": AuthSettings,
    "documents": DocumentSettings,
    "web": WebResearchSettings,
    "weather": WeatherSettings,
}


def _build_flat_field_map() -> dict[str, tuple[str, str]]:
    """根据子配置的大写环境变量别名，自动构建向后兼容的平铺属性映射。"""
    mapping: dict[str, tuple[str, str]] = {}
    for section, cls in _SECTION_TYPES.items():
        for field_name, info in cls.model_fields.items():
            alias = info.validation_alias
            choices = alias.choices if isinstance(alias, AliasChoices) else (field_name.upper(),)
            for choice in choices:
                if isinstance(choice, str) and choice.isupper():
                    mapping[choice.lower()] = (section, field_name)
    return mapping


_FLAT_FIELD_MAP = _build_flat_field_map()


class Settings(BaseSettings):
    """按领域聚合的全部运行时配置，并兼容历史平铺属性读写。"""

    model_config = SettingsConfigDict(extra="ignore")

    app: AppSettings = Field(default_factory=AppSettings)
    db: DatabaseSettings = Field(default_factory=DatabaseSettings)
    redis: RedisSettings = Field(default_factory=RedisSettings)
    llm: LLMSettings = Field(default_factory=LLMSettings)
    rag: RAGSettings = Field(default_factory=RAGSettings)
    chat_context: ChatContextSettings = Field(default_factory=ChatContextSettings)
    auth: AuthSettings = Field(default_factory=AuthSettings)
    documents: DocumentSettings = Field(default_factory=DocumentSettings)
    web: WebResearchSettings = Field(default_factory=WebResearchSettings)
    weather: WeatherSettings = Field(default_factory=WeatherSettings)

    def __init__(self, _env_file: Any = _UNSET, **data: Any) -> None:
        # 将平铺覆盖参数分派到对应子域，并透传 _env_file 以便离线测试隔离本机 .env。
        section_overrides: dict[str, dict[str, Any]] = {}
        explicit_sections: dict[str, Any] = {}
        extra_data: dict[str, Any] = {}

        for key, value in data.items():
            if key in _SECTION_TYPES:
                explicit_sections[key] = value
            elif key in _FLAT_FIELD_MAP:
                section, field_name = _FLAT_FIELD_MAP[key]
                section_overrides.setdefault(section, {})[field_name] = value
            else:
                extra_data[key] = value

        env_kwargs = {} if _env_file is _UNSET else {"_env_file": _env_file}
        assembled: dict[str, Any] = {}
        for section, cls in _SECTION_TYPES.items():
            if section in explicit_sections:
                raw = explicit_sections[section]
                if isinstance(raw, dict):
                    assembled[section] = cls(
                        **env_kwargs, **{**raw, **section_overrides.get(section, {})}
                    )
                else:
                    assembled[section] = raw
            elif section in section_overrides or _env_file is not _UNSET:
                assembled[section] = cls(**env_kwargs, **section_overrides.get(section, {}))

        super().__init__(**assembled, **extra_data)

    def __getattr__(self, name: str) -> Any:
        target = _FLAT_FIELD_MAP.get(name)
        if target is not None:
            section, field_name = target
            return getattr(getattr(self, section), field_name)
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")

    def model_copy(self, *, update: dict[str, Any] | None = None, deep: bool = False) -> "Settings":
        """支持按子域或历史平铺键进行不可变副本更新。"""
        if not update:
            return super().model_copy(deep=deep)

        nested_updates: dict[str, dict[str, Any]] = {}
        direct_updates: dict[str, Any] = {}
        for key, value in update.items():
            if key in _FLAT_FIELD_MAP:
                section, field_name = _FLAT_FIELD_MAP[key]
                nested_updates.setdefault(section, {})[field_name] = value
            else:
                direct_updates[key] = value

        for section, sub_update in nested_updates.items():
            base = direct_updates.get(section, getattr(self, section))
            direct_updates[section] = base.model_copy(update=sub_update, deep=deep)
        return super().model_copy(update=direct_updates, deep=deep)

    @classmethod
    def env_keys(cls) -> set[str]:
        """汇总全部子域声明的环境变量键，用于校对 .env.example 模板完整性。"""
        keys: set[str] = set()
        for section_cls in _SECTION_TYPES.values():
            for field_name, info in section_cls.model_fields.items():
                alias = info.validation_alias
                choices = (
                    alias.choices if isinstance(alias, AliasChoices) else (field_name.upper(),)
                )
                for choice in choices:
                    if isinstance(choice, str) and choice.isupper():
                        keys.add(choice)
        return keys

    # 兼容历史属性访问：跨域来源列表与 Milvus 连接地址。
    @property
    def cors_origins(self) -> list[str]:
        return self.app.cors_origins

    @property
    def milvus_uri(self) -> str:
        return self.rag.milvus_uri

    # 确认数据库连接使用受支持的异步 MySQL 驱动。
    def validate_database(self) -> str:
        return self.db.validate()

    # 获取签名密钥并拒绝空值或强度不足的配置。
    def signing_key(self) -> str:
        return self.auth.signing_key()

    # 执行应用启动前必须通过的数据库与签名配置检查。
    def validate_startup(self) -> None:
        self.db.validate()
        self.auth.signing_key()


# 读取并缓存集中配置，供各模块复用同一配置对象。
@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


# 便捷全局配置实例，便于模块直接引用。
settings = get_settings()
