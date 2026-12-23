# SuperMew

基于 **FastAPI + LangChain / LangGraph + MySQL + Redis + Milvus** 构建的多知识库智能问答与文档版本管理平台。

围绕私有知识库问答场景，提供 **RBAC 权限隔离、文档异步版本化零中断发布、断线可恢复流式对话、自省式混合检索（CRAG + Rerank + Auto-merging）** 以及可选的 **Tavily 受控联网研究** 能力。

---

## 核心特性

- **文档版本化与零中断发布**：上传文档持久化到 MySQL 任务队列，由独立索引 Worker 异步完成多格式解析（PDF / DOCX / XLS / XLSX / TXT）、三级父子分块与向量入库；校验全部写入摘要一致后通过版本指针原子切换，更新或构建失败期间旧版本持续可检索。
- **断线可恢复的流式对话（ChatRun）**：将模型生成任务与 HTTP SSE 连接解耦，后台定时持久化生成进度与稳定消息 ID；页面刷新、切页或临时断网重连后可按修订号续传，支持主动停止与服务重启中断兜底。
- **自适应混合检索与重排**：支持 `BAAI/bge-m3` 密集向量 + Milvus 原生中文 BM25 双路 RRF 召回、Cross-Encoder Reranker 精排、两级父块自动合并（Auto-merging），并通过 LangGraph 编排“初检 → 相关性评分 → Step-back / HyDE 查询改写扩展”。
- **长对话滑动摘要**：原始聊天记录与检索证据完整留存；对话超过窗口阈值时按完整轮次增量生成累计摘要并带游标锁更新，防止上下文膨胀或并发覆盖。
- **受控联网研究（可选）**：集成 Tavily Search & Extract，内置 SSRF 与密钥泄露防护、单轮调用次数与字节预算控制，以及回答内 `[S1]` 引用编号的服务端强校验。
- **安全与工程化治理**：管理员建库与 `reader` 角色授权隔离、Access JWT + HttpOnly Refresh Cookie 双令牌轮换与重放吊销、Redis Lua 原子限流；严格遵循单向分层（`router → service → repository → models`），配套 Alembic 版本化数据库迁移。

---

## 系统架构

```mermaid
flowchart LR
    UI["Vue 3 前端"] --> API["FastAPI 服务 (鉴权 / 限流 / 路由)"]
    API --> Chat["ChatService & ChatRun (可恢复流式对话)"]
    API --> Docs["DocumentService (版本目录 & 任务提交)"]
    Chat --> Agent["LangChain Agent (滑动摘要 & 工具调用)"]
    Agent --> RAG["LangGraph RAG 图 (混合召回 / 重排 / 父块合并)"]
    Agent --> Web["Tavily 联网研究 (预算控制 & 引用校验)"]
    Docs --> MySQL[("MySQL 8.4 (业务表 / 任务队列 / 父块)")]
    Worker["独立索引 Worker (租约领取 / 校验 / 原子发布)"] --> MySQL
    Worker --> Milvus[("Milvus 2.5 (BGE-M3 + 原生中文 BM25)")]
    RAG --> MySQL
    RAG --> Milvus
    Chat --> Redis[("Redis 7 (缓存 & 分布式限流)")]
    API --> Redis
```

完整分层约定、数据流与权限协议见 [架构与工程规范](docs/architecture.md)。

---

## 检索评测效果

基于 50 题分层检索评测集（`eval/retrieval_dataset_50.json`，覆盖直查、口语改写、条件消歧、多证据 4 类题型，Top-5 / `candidate_k=15` 同候选池对比）：

| 检索方案 | Hit@5 | MRR@5 | Recall@5 | 说明 |
| :--- | :---: | :---: | :---: | :--- |
| 基线：`BGE-M3` + BM25 + RRF | 90.00% | 0.6697 | 81.33% | 双路混合召回 |
| + `Qwen3-Reranker-0.6B` | 96.00% | 0.7707 | 95.33% | 召回最高，首位排序较弱 |
| **+ `BAAI/bge-reranker-v2-m3`（选定）** | **96.00% (+6.0 pp)** | **0.8917 (+33.1%)** | **93.67% (+12.33 pp)** | 综合排序表现最优 |

运行评测与复现步骤见 [评测指南](eval/README.md)。

---

## 技术栈

| 层次 | 选型 |
| :--- | :--- |
| 后端框架 | Python 3.12、FastAPI、Uvicorn、Pydantic / pydantic-settings |
| AI 与编排 | LangChain 1.x、LangGraph、OpenAI 兼容模型接口、Tavily API |
| 检索与模型 | Milvus 2.5（HNSW + 原生中文 BM25）、`BAAI/bge-m3`、`BAAI/bge-reranker-v2-m3` |
| 数据与缓存 | MySQL 8.4（SQLAlchemy 2.0 Async + `asyncmy` + Alembic）、Redis 7 |
| 前端页面 | Vue 3、Marked、Highlight.js、DOMPurify（由 FastAPI 静态托管） |
| 工程工具 | uv、Ruff、Alembic、Docker Compose |

---

## 项目结构

```text
SuperMew/
├── backend/
│   ├── main.py              # FastAPI 入口、lifespan 资源管理、中间件与路由注册
│   ├── core/                # 分域配置 (config.py)、日志、异常映射、JWT 认证依赖
│   ├── infra/               # MySQL / Alembic 接入、Redis、Milvus、Embedding、模型工厂
│   ├── common/              # ORM 基类、UTC 时间工具、上传限流与安全响应头中间件
│   ├── modules/             # 垂直业务域 (router -> service -> repository -> models)
│   │   ├── auth/            # 注册登录、双令牌轮换、重放撤销、入口防护与限流
│   │   ├── chat/            # 会话管理、消息缓存、可恢复流式任务 (ChatRun)
│   │   ├── knowledge/       # 知识库管理与成员 RBAC 授权
│   │   ├── documents/       # 文档版本、持久索引队列、原子发布与独立 Worker
│   │   └── health/          # 存活检查 (/health/live) 与依赖就绪探针 (/health/ready)
│   ├── agents/              # Agent 编排、滑动窗口累计摘要、工具与 Tavily 联网研究
│   └── rag/                 # LangGraph 检索图、混合召回与重排、父块合并、上下文隔离
├── migrations/              # Alembic 数据库版本迁移 (0001 ~ 0005)
├── deploy/                  # Docker Compose 依赖编排 (MySQL / Redis / Milvus / Attu)
├── scripts/                 # 本地一键启动脚本 (start_local.ps1)
├── frontend/                # Vue 3 前端静态资源
├── eval/                    # 50 题检索评测集与评测脚本
└── docs/                    # 架构与工程规范说明 (architecture.md)
```

---

## 快速开始

### 1. 环境准备

需要 **Python 3.12+**、**uv** 与 **Docker Compose**。

```powershell
# 安装依赖（保留虚拟环境中已有学习包可加 --inexact）
uv sync --inexact --group dev

# 生成本地环境配置
Copy-Item .env.example .env
```

编辑 `.env`，填写必填配置：`MYSQL_ROOT_PASSWORD`、`DATABASE_URL`、`JWT_SECRET_KEY`、`API_KEY`（兼容旧名 `ARK_API_KEY`）、`MODEL`、`BASE_URL`。

- 生成强随机 JWT 密钥：
  ```powershell
  uv run --no-sync python -c "import secrets; print(secrets.token_urlsafe(48))"
  ```
- 如需管理员注册，填写 `ADMIN_INVITE_CODE`；如需开启联网研究，填写 `TAVILY_API_KEY`；如需开启精排，填写 `RERANK_MODEL`、`RERANK_BINDING_HOST`、`RERANK_API_KEY`。
- 本地 Embedding 默认只读 `models/hub` 缓存；首次下载模型时可临时设 `EMBEDDING_LOCAL_FILES_ONLY=false`。

### 2. 启动中间件并执行迁移

```powershell
# 在仓库根目录启动 MySQL / Redis / Milvus / etcd / MinIO / Attu
docker compose -p supermew --env-file .env -f deploy/docker-compose.yml up -d
docker compose -p supermew --env-file .env -f deploy/docker-compose.yml ps

# 全新数据库执行迁移（已有未接入 Alembic 的旧库请先查看 docs/architecture.md）
uv run --no-sync alembic upgrade head
```

### 3. 启动后端 API 与索引 Worker

分别在两个终端运行：

```powershell
# 终端 1：启动 API 服务
uv run --no-sync python -m backend.main

# 终端 2：启动独立文档索引 Worker
uv run --no-sync python -m backend.modules.documents.worker
```

Windows 下也可使用一键脚本同时拉起中间件、API 与 Worker：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/start_local.ps1 -StartDependencies
```

开发热重载：

```powershell
uv run --no-sync uvicorn backend.main:app --host 127.0.0.1 --port 8000 --reload
```

### 4. 访问入口

- **Web 界面**：`http://127.0.0.1:8000/`（若修改了 `.env` 中的 `APP_PORT`，请替换为对应端口）
- **OpenAPI 文档**：`http://127.0.0.1:8000/docs`
- **健康检查**：`GET /health/live`（存活）、`GET /health/ready`（检查 MySQL / Redis / Milvus / Worker 心跳）

---

## 权限与使用说明

- **角色分工**：所有知识库（含默认库 `kb_default`）均由管理员创建和维护；普通用户注册登录后需由管理员在文档管理页按用户名授予 `reader` 权限，才可检索对应知识库。
- **登录会话**：采用短期内存 Access JWT（默认 15 分钟）+ HttpOnly Refresh Cookie（默认 7 天）；HTTPS 部署时请将 `AUTH_COOKIE_SECURE` 设为 `true` 并配置精确的 `CORS_ALLOW_ORIGINS`。
- **联网研究**：在 `.env` 配置 `TAVILY_API_KEY` 并保留 `WEB_RESEARCH_ENABLED=true` 后，前端可按需勾选“联网研究”。联网模式下模型仅能读取本轮搜索登记的来源编号，回答中的 `[S1]` 引用由服务端校验并替换为真实链接。

---

## 代码规范与迁移检查

```powershell
uv run --no-sync ruff check
uv run --no-sync ruff format --check
uv run --no-sync alembic upgrade head --sql
```

---

## 更多文档与参考

- **架构与迁移细节**：[docs/architecture.md](docs/architecture.md)
- **检索评测指南**：[eval/README.md](eval/README.md)
- **参考致谢**：本项目在个人既有知识库代码基础上，参考了 [icey1287/SuperMew](https://github.com/icey1287/SuperMew)（`e2ebabe81e066e0498bdb58000942ef5199d338c`）的领域分层、文档版本发布与联网研究思路进行重构与演进。
