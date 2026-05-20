# 项目说明
**This article is based on the supermew project by another blogger, icey1287. The original author is icey1287**

# SuperMew 启动步骤
目前改动之处：将数据库PostgreSQL更换成MySQL
默认使用异步 MySQL、Redis、Milvus 和 FastAPI 后端。

## 1. 前置环境

- Python 3.12+
- uv
- Docker Desktop 或 Docker Engine + Docker Compose

## 2. 准备环境变量

项目根目录需要有 `.env`。如果还没有，可以复制模板：

```powershell
Copy-Item .env.example .env
```

确认下面几项至少已配置：

```env
DATABASE_URL=mysql+asyncmy://root:123456%40abc@127.0.0.1:3306/langchain_app?charset=utf8mb4
REDIS_URL=redis://127.0.0.1:6379/0
MILVUS_HOST=127.0.0.1
MILVUS_PORT=19530
ARK_API_KEY=your_ark_api_key
MODEL=your_model_name
BASE_URL=https://your-llm-endpoint/v1
JWT_SECRET_KEY=replace-with-strong-random-secret
ADMIN_INVITE_CODE=supermew-admin-2026
```

注意：`123456@abc` 在 URL 中要写成 `123456%40abc`，否则 `@` 会被当成连接串分隔符。

## 3. 安装 Python 依赖

推荐使用 uv：

```powershell
uv sync
```

如果不用 uv：

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -U pip
pip install -e .
```

## 4. 启动基础服务

在项目根目录执行：

```powershell
docker compose up -d
```

检查服务状态：

```powershell
docker compose ps
```

常用端口：

- MySQL: `127.0.0.1:3306`
- Redis: `127.0.0.1:6379`
- Milvus: `127.0.0.1:19530`
- Attu: `http://127.0.0.1:8080`
- MinIO Console: `http://127.0.0.1:9001`

## 5. 启动后端和前端

当前 FastAPI 会把 `frontend` 目录挂载到根路径，所以只需要启动后端：

```powershell
uv run uvicorn backend.app:app --host 0.0.0.0 --port 8000 --reload
```

或者：

```powershell
uv run python backend/app.py
```

访问地址：

- 页面入口：`http://127.0.0.1:8000/`
- API 文档：`http://127.0.0.1:8000/docs`

## 6. 首次使用

1. 打开 `http://127.0.0.1:8000/`。
2. 注册普通用户，或使用 `.env` 中的 `ADMIN_INVITE_CODE` 注册管理员。
3. 管理员可以上传文档，文档向量会写入 Milvus，父级分块和会话数据会写入 MySQL。

## 7. 常见问题

如果后端提示 `DATABASE_URL must use the async MySQL driver`，请确认连接串以 `mysql+asyncmy://` 开头。

如果后端提示数据库不存在，请确认 `docker-compose.yml` 中 `MYSQL_DATABASE` 是 `langchain_app`，并且 MySQL 容器是重新创建后的容器。必要时可以停止服务后删除旧的 `volumes/mysql` 数据目录，再重新执行 `docker compose up -d`。

如果端口被占用，可以修改 `docker-compose.yml` 的端口映射，或停止本机已有的 MySQL、Redis、Milvus 服务。
