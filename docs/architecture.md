# 后端架构与工程规范

本次改造以当前代码和 [icey1287/SuperMew 的固定版本](https://github.com/icey1287/SuperMew/tree/e2ebabe81e066e0498bdb58000942ef5199d338c)为依据。采用其领域模块、集中配置、单一实现、迁移与质量门禁思路，保留当前应用规模和 MySQL 技术路线。

## 模块边界

后端按 `fastapi-agent-architecture` 规范组织，业务域垂直拆分在 `backend/modules/<domain>/` 下，模块内部遵循单向依赖 **`router` → `service` → `repository` → `models`**。

| 模块 | 拥有的职责 | 调用方向 |
| --- | --- | --- |
| `main.py` | 组装应用、配置中间件与 CORS、`lifespan` 资源启停与服务启动 | 业务模块路由、配置、基础设施、RAG/Agent 清理入口 |
| `core` | 配置校验（`config.py`）、统一日志（`logging.py`）、业务异常基类与处理器（`exceptions.py`）、认证依赖（`security.py`） | 基础设施与 `modules/auth/models.py` |
| `infra` | 数据库（`database.py`、`migrate.py`）、缓存（`cache.py`）、向量存储（`milvus.py`、`version_vectors.py`）、Embedding、父分块适配与统一模型工厂（`llm.py`） | 外部驱动、配置和 ORM 模型 |
| `common` | 跨模块 ORM 基类（`models.py`）、时间工具（`time.py`）、上传限流与响应头中间件 | 禁止反向依赖 `modules/*`、`agents`、`rag` |
| `modules/auth` | 注册、登录、刷新令牌轮换、重放撤销、入口防护与限流中间件 | `router` → `service` → `repository` → `models` |
| `modules/chat` | 会话管理、原始消息缓存、可恢复流式 `ChatRun` 与对话调度 | `router` → `service` → `agents/orchestrator`、`repository` |
| `modules/knowledge` | 知识库管理、成员 RBAC 授权与能力探测 | `router` → `service` → `repository` → `models` |
| `modules/documents` | 不可变文档版本、持久任务、租约校验发布、范围检索适配与独立索引 worker | `router` → `service` → `repository` → `modules/knowledge`、`infra` |
| `modules/health` | 存活检查与 MySQL / Redis / Milvus / Worker 就绪探针 | `router` → `service` → `infra` |
| `agents` | 懒创建对话 Agent、会话累计摘要、流式编排、工具集与 Tavily 联网研究 | `infra/llm`、`rag`、`modules/chat/repository` |
| `rag` | LangGraph 检索图、混合召回与重排、父级自动合并、请求级上下文隔离与 `close_rag()` | `infra`、`rag/models` |
| `migrations` | Alembic 数据库版本历史（`env.py` 统一加载 `common.models.Base` 及全部模块模型） | SQLAlchemy / Alembic |
| `deploy` / `scripts` | Docker Compose 部署配置与本地启动脚本 | 独立于应用运行时 |

RAG、基础设施和公共层不反向导入 HTTP 路由或 Agent 运行时；各业务模块路由通过 `Depends(get_*_service)` 获取服务，测试通过 FastAPI `dependency_overrides` 注入替身。

```mermaid
flowchart TD
    Vue[现有 Vue 页面] --> Routes[FastAPI 路由与身份校验]
    Routes --> Chat[ChatService]
    Routes --> Docs[DocumentService]
    Chat --> Runtime[Agent 运行与会话摘要]
    Runtime --> Memory[ConversationStorage]
    Runtime --> Tools[知识库与天气工具]
    Tools --> RAG[RAG 图与检索]
    Docs --> Catalog[MySQL 版本目录与任务]
    Worker[独立索引 worker] --> Catalog
    Worker --> Loader[解析与三级分块]
    Worker --> Writer[版本父分块及叶子向量写入]
    Runtime --> Web[Tavily 搜索和网页提取]
    Memory --> SQL[(MySQL)]
    Memory --> Redis[(Redis)]
    RAG --> SQL
    RAG --> Milvus[(Milvus)]
    Writer --> SQL
    Writer --> Milvus
    Writer --> Embedding[BGE / BM25]
    RAG --> Embedding
    Runtime --> LLM[统一模型工厂]
    RAG --> LLM
```

## 关键实现约定

1. **配置统一读取。** `core/config.py` 从仓库根目录读取 `.env`，环境变量可覆盖文件。相对存储路径始终以仓库根目录解析。密码与密钥使用 `SecretStr`，配置对象打印时隐藏其值。MySQL 驱动、JWT 密钥、上下文窗口、CORS 和正数参数有明确校验。
2. **导入与运行分离。** 导入 `backend.main:app` 不会连接 MySQL/Milvus、创建 Agent、加载 torch 或下载模型。启动阶段校验数据库和 JWT 配置；模型凭据在首次使用时检查。关闭阶段在 `lifespan` 中统一调用 `close_rag()`、`close_agents()`、`close_database()` 和 `cache.close()`。
3. **每项操作一套实现。** 同步和后台文档接口都调用 `DocumentService.start_upload` / `delete` 创建持久任务；独立 worker（`python -m backend.modules.documents.worker`）执行索引。新能力应加入对应业务模块 `service.py` / `repository.py`，不在路由中复制存储流程。
4. **异步路径保持可调度。** 文档解析、向量写入、Redis 访问和密码计算在线程中执行；MySQL 使用 asyncmy。同步检索工具需要在临时事件循环中读取父分块，因此暂时保留 SQLAlchemy `NullPool`，避免跨事件循环复用连接。全面异步化 RAG 后再改用连接池。
5. **请求状态隔离。** `rag/context.py` 用 ContextVar 隔离不同请求，并用同一请求内的可变对象将 trace、工具次数和 SSE 队列传入子任务及线程。工具次数更新使用线程锁，避免并行工具绕过次数限制。
6. **原始会话与摘要分离。** 消息行保存用户和助手原文，摘要写入会话 metadata；摘要失败保留原文，摘要更新沿用覆盖游标的并发检查。
7. **文件操作有边界。** 上传按块保存、限制大小并清理临时文件；源文件放在知识库/文档/版本路径下。解析和构建失败不会清理当前版本。检索过滤由数据库中的当前版本与授权生成，文件名不作为跨知识库身份。
8. **错误可定位。** 业务异常统一继承 `core/exceptions.py` 中的 `ApplicationError(message, status_code, code)`，响应同时包含 `detail`、`code` 和 `message` 字段以兼容现有 Vue 前端；未知错误在服务器日志中记录，响应中返回稳定信息。SSE 保留 `content / rag_step / trace / error / [DONE]` 格式。响应附带请求 ID。

## 配置与资源生命周期

`create_app()` 只组装应用。lifespan 先检查配置，再根据 `DATABASE_AUTO_CREATE` 决定是否补建缺失表。默认关闭自动建表，通过 Alembic 建表和升级。显式开启自动建表仅用于临时开发环境，不能代替迁移更新已有表。应用部署按源码检出运行，前端由仓库中的 `frontend` 目录提供。

`GET /health/live` 返回进程存活状态，不连接依赖。`GET /health/ready` 检查 MySQL、Redis、Milvus 和索引 worker 心跳/构建配置。MySQL、Milvus 或必需 worker 不可用返回 503；启用限流时 Redis 不可用同样返回 503，拒绝绕过限流。仅显式关闭限流时，Redis 故障允许降级。就绪检查不创建向量集合。

## 数据库迁移

`migrations/versions/0001_baseline.py` 固化本次改造前已有的五张业务表：users、chat_sessions、chat_messages、parent_chunks、user_memories。迁移历史不导入实时 ORM 定义，后续修改模型时新建 revision：

```powershell
uv run --no-sync alembic revision --autogenerate -m "describe schema change"
# 检查生成的迁移后再执行
uv run --no-sync alembic upgrade head
```

全新空数据库直接 `upgrade head`。离线检查 SQL：

```powershell
uv run --no-sync alembic upgrade head --sql
```

### 现有数据库接入

先保存数据库备份，确认当前表结构与模型一致，然后执行：

```powershell
uv run --no-sync python -m backend.infra.migrate adopt
```

工具先比较当前模型和冻结的 0001 基线。匹配旧五表结构时标记 0001，匹配完整当前模型时标记 head；已有 Alembic 记录时不重新标记。不重建业务表、不修改业务数据。旧库接入后执行 `alembic upgrade head` 升级到 0002。表结构不一致时拒绝接入，需要检查差异并编写针对现状的迁移。已接入 Alembic 的数据库继续使用 `alembic upgrade head`。

接入成功后，在 `.env` 中设置 `DATABASE_AUTO_CREATE=false`，以后通过迁移调整结构。当前自动补建仅负责不存在的表，不会更新已有表的列、约束或索引。这个流程与 [Alembic 的现有结构版本标记方式](https://alembic.sqlalchemy.org/en/latest/cookbook.html#building-an-up-to-date-database-from-scratch)一致，并额外检查模型与数据库是否匹配。

## 检查与开发工作流

```powershell
uv sync --inexact --group dev
uv run --no-sync ruff check
uv run --no-sync ruff format --check
uv run --no-sync pytest
```

`pyproject.toml` 限定与现有代码 API 一致的 LangChain 1.x 依赖范围，`uv.lock` 记录实际解析版本。CI 在 Python 3.12 上执行静态检查、格式检查、离线测试和 MySQL 迁移 SQL 编译。

测试覆盖模块依赖方向、无网络导入、配置、认证边界、HTTP 合同、请求间 trace/队列隔离、上传失败清理、迁移升级/回退、旧库接入，以及现有会话摘要和检索指标。SQLite 测试验证 ORM 与迁移行为；MySQL 方言离线编译验证建表 SQL。真实 MySQL 锁行为、Milvus 索引和 LLM 输出质量需要通过实际环境联调或检索评测验证。

## 旧路径映射

| 原路径（含历史水平分层） | 当前唯一实现 |
| --- | --- |
| `backend/app.py`、`backend/api.py` | `backend/main.py` |
| `backend/core/settings.py`、`backend/core/errors.py` | `backend/core/config.py`、`backend/core/exceptions.py`、`backend/core/logging.py` |
| `backend/providers/llm.py`、`backend/db/migrate.py` | `backend/infra/llm.py`、`backend/infra/migrate.py` |
| `backend/db/models.py` | `backend/common/models.py` + 各 `modules/*/models.py` + `rag/models.py` |
| `backend/routers/auth.py`、`backend/auth/*`、`backend/schemas/auth.py` | `backend/modules/auth/{router,service,repository,models,schemas,exceptions,middleware}.py` |
| `backend/routers/chat.py`、`backend/agent/{memory,runs}.py`、`backend/schemas/chat.py` | `backend/modules/chat/{router,service,repository,runs,models,schemas,exceptions}.py` |
| `backend/routers/knowledge.py`、`backend/documents/catalog.py`（知识库部分） | `backend/modules/knowledge/{router,service,repository,models,schemas,exceptions}.py` |
| `backend/routers/documents.py`、`backend/documents/*`、`backend/schemas/documents.py` | `backend/modules/documents/{router,service,repository,models,schemas,exceptions,loader,retrieval_scope,worker,bootstrap}.py` |
| `backend/routers/health.py` | `backend/modules/health/{router,service}.py` |
| `backend/agent/{factory,runtime,tools}.py`、`backend/web_research/*` | `backend/agents/{__init__,orchestrator,tools,web_research}.py` |
| `backend/rag/retrieval.py` | `backend/rag/retriever.py` |
| `docker-compose.yml` | `deploy/docker-compose.yml` |

原 `/auth/*`、`/chat`、`/chat/stream`、`/sessions*`、`/documents*` URL 和主要响应字段保留，现有 Vue 页面继续直接使用。内部旧文件不增加多套转发实现，仓库内脚本已更新到当前路径。

## 当前版本与权限协议

`0002_secure_catalog` 仅添加认证版本号和新的业务表，不改原五表数据。新增表为 refresh_tokens、knowledge_bases、knowledge_memberships、documents、document_versions、index_jobs、version_parent_chunks、worker_heartbeats、system_state。

所有知识库由管理员创建和维护，所有管理员可维护所有库。普通用户只有明确 membership 才能检索，包括 `kb_default`；`visibility=shared` 是历史分类，不能绕过授权。旧 writer 记录也不赋予普通用户写权限，新授权接口仅接受 reader 或撤销。路由、目录、检索、父级扩展与任务进度均检查知识库范围。未授权范围返回 404，已授权普通用户的维护请求返回 403。知识库范围在 SSE 头发送前验证，实际检索和父级扩展时再次验证。

Document.current_version_id 是发布权威。上传先保存不可变源文件、创建候选 DocumentVersion 与 IndexJob。worker 用数据库时间领取租约，按 parse → parent_store → vector_store → verify → publish 执行；检索只读取 current 的已发布版本。分块 ID 包含版本 ID，向量按版本和知识库过滤；旧语料按目录记录的精确 ID 过滤。候选失败不影响 current。发布事务锁住文档，验证 pending 指针、publication_fence、租约 owner、generation、到期时间，再切换指针。

worker 的阶段和进度持久化，但进程重启后会从该不可变版本重新构建，使用确定 ID 和 upsert 重入，不依赖进程中的检查点。候选写入不先删除版本向量，避免旧 SDK 调用在新持有者发布后删除当前数据。旧持有者不能提交发布事务。租约过期任务可重领，临时故障退避重试，超过次数进入 dead_letter。

新文档使用独立 Milvus 原生 BM25 集合，不写旧 BM25 文件。发布后默认保留旧版本 3600 秒供在途请求读取，随后按版本清理。删除先清空 current/pending 并增加发布栅栏，立即从后续检索移除，再排入清理任务。清理等待同版本尚未过期的索引租约。导入的历史版本保留物理向量、父分块和源文件，防止改变评测语料；逻辑退役仍对 HTTP 检索生效。CLI 评测不传 RetrievalScope，继续使用原检索路径。

授权检索按集合合并当前版本，使用“知识库与版本 ID 配对”的过滤条件，在同一轮 Dense/BM25 混合检索中计算全局 RRF 排名。旧集合按所有授权叶块 ID 合并查询，并为结果恢复其所属版本与知识库。为限制过滤表达式大小，每批最多包含 1024 个版本或旧叶块 ID；每批各保留 `candidate_k` 个候选，不比较不同集合或批次的局部 RRF 分数，也不在合并候选时截断。全部去重候选共同参与 Reranker 评分，排序后仅保留前 `candidate_k` 个候选，再执行父块合并和最终 Top-K 截断。未配置 Reranker 或重排服务失败时，保留各路内部排名并轮流交织候选作为降级顺序；混合来源和分批查询在重排前的候选总数可以超过 `candidate_k`，进入父块合并的候选仍受该预算限制。

## 浏览器认证与联网研究

访问 JWT 默认 15 分钟，仅存在前端内存。刷新令牌默认 7 天，Cookie 为 HttpOnly、SameSite=Lax、Path=/auth；服务端只存 SHA-256 摘要。刷新事务以 User → RefreshToken 顺序加锁并轮换，未到期旧令牌重放会增加 auth_version 并撤销该用户全部刷新令牌。访问认证同时检查 auth_version 和活跃的设备 family。当前设备 logout 撤销当前 family；logout-all 撤销全部设备。旧 JWT 缺少新字段时要求重新登录。

前端使用单次刷新 Promise 和浏览器 Web Locks 协调标签页刷新，authEpoch 防止换号后重试旧请求，退出标记防止网络失败后的隐式恢复。认证入口有来源、正文大小、JSON 类型与读取超时限制。Redis 原子计数按 HMAC 后的 IP、用户名、已签名用户限流；存储故障时拒绝请求。模型 Markdown 经过本地 DOMPurify，再限制外链协议。CSP 保留现有 Vue 模板编译需要的 unsafe-eval 和样式需要的 unsafe-inline；后续前端构建化后可进一步收紧。

联网仅在本轮显式勾选且配置密钥时启用。Tavily Search 建立本轮来源表，模型只接收 S1 等编号、标题、域名和短摘要；Extract 只解析当前来源编号，通过 Tavily 官方接口获取相关段落，不在应用服务器直接抓任意 URL。每轮最多 6 次调用，返回体、段落与总字节有限额。最终引用由服务端按来源表解析，拒绝未知编号或替换伪造目标链接。来源标题/URL 可以进入本轮 trace，密钥、原始搜索词与网页全文不进入 trace。普通问答继续 token 流；联网回答校验引用后输出正文，并持续发送工具进度。

## 保留的后续工作

聊天已通过 ChatRun 和稳定消息 ID 保存生成快照，支持浏览器断线后重新订阅；完整事件日志、模型中断状态续跑、独立 Vue/Vite 构建和细化运维监控仍属于后续能力。不修改现有评测文件、数据与历史结果。
