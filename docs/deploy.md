# 服务器部署（Docker Compose 一键部署）

本文档面向 Linux 服务器部署。完成后只需要维护 `.env` 和一个 `docker compose` 项目目录。

## 1. 前置条件

- 一台可访问百炼（DashScope）与博查（Bocha）外网的 Linux 服务器
- Docker Engine 24+、Docker Compose v2（`docker compose version` 可用）
- 服务器 80 端口（或自定义 `WEB_PORT`）可访问；建议准备域名
- 可选：腾讯云/阿里云安全组放行 80/443，后端 8080 **不对外暴露**

## 2. 三步启动

```bash
git clone https://github.com/sc-oss/art-mentor.git
cd art-mentor
cp .env.example .env
# 编辑 .env：至少填写 DASHSCOPE_API_KEY、BOCHA_API_KEY、ADMIN_PASSWORD、AUTH_SECRET
docker compose up -d --build
```

首次构建和启动会自动完成：

1. 构建前端（Node 阶段）；
2. 安装后端依赖（Python 3.12）；
3. 用仓库中的 xlsx / 种子语料 / 位次 JSON 生成：
   - `data/hunan_scores.sqlite`（投档线 + 控制线 + 位次）
   - `data/corpus_hunan/`（湖南摘要语料）
4. 首次启动容器时把种子数据复制到持久化卷 `/app/data`；
5. 首次启动自动建立 RAG 索引（需要 `.env` 中的 LLM/Embedding Key，可能需要 1~3 分钟）；
6. 启动 FastAPI 与 Nginx，Nginx 托管前端并反代 `/api`、`/health`。

查看启动进度：

```bash
docker compose logs -f app
```

看到 RAG 索引完成并出现 Uvicorn 监听后访问：

- 用户端：`http://<服务器IP或域名>/`
- 管理端：`http://<服务器IP或域名>/admin/knowledge`（用户端右上角按钮已移除，直接访问该路径）
- 管理端账号密码来自 `.env` 的 `ADMIN_USERNAME` / `ADMIN_PASSWORD`

> 第一次启动较慢主要是 RAG 灌库；之后重启不会重复灌库。

## 3. 必须配置的 `.env`

| 变量 | 说明 |
| --- | --- |
| `DASHSCOPE_API_KEY` | 百炼模型 + 默认 embedding Key |
| `BOCHA_API_KEY` | 博查联网搜索 Key |
| `ADMIN_PASSWORD` | 管理端强密码；为空时管理端登录禁用 |
| `AUTH_SECRET` | Cookie 签名密钥，建议随机长字符串 |
| `ADMIN_USERNAME` | 管理端账号，默认 `admin` |
| `WEB_PORT` | 宿主机 Nginx 端口，默认 `80` |
| `RAG_AUTO_INGEST` | 首次启动是否自动灌 RAG，默认 `1` |
| `APP_ENV` | 走 HTTPS 时设为 `production`，让 Cookie 带 Secure；纯 HTTP 内网保持 `development` |
| `EMBEDDING_BASE_URL` / `EMBEDDING_API_KEY` | 可选：私有 embedding 服务，如内网 bge-m3 |
| `REDIS_URL` / `POSTGRES_DSN` / `MILVUS_HOST` | 可选：外部存储；不填则自动降级 SQLite/本地向量库 |

密钥只保存在服务器 `.env`，不要提交到 Git，也不要贴进日志。

Docker 构建默认使用国内下载源（pip 清华镜像、npm npmmirror）；海外部署可在 `.env` 覆盖：

```ini
PIP_INDEX_URL=https://pypi.org/simple
NPM_REGISTRY=https://registry.npmjs.org/
```

修改后重新执行 `docker compose build` / `docker compose up -d --build` 即可。

## 4. 数据卷与更新

- 持久化卷：`art_mentor_data` 挂载到 `/app/data`，保存：
  - `hunan_scores.sqlite`、`corpus/`、`corpus_hunan/`
  - `rag_local/` 本地向量/索引
  - `art_mentor.db` 会话/画像记忆
  - `uploads/` 管理端上传文档
  - `.auth_secret`、`.rag_initialized` 等运行标记
- 修改 `.env` 后重启：

```bash
docker compose up -d --force-recreate
```

- 重建 RAG 索引（例如更新语料或 embedding 配置后）：

```bash
REBUILD_RAG=1 docker compose up -d --force-recreate
```

> 重建 RAG 会清空现有分块并按 `data/corpus` + `data/corpus_hunan` 重新灌入；管理端上传过的文档需要在管理端重新灌库。

- 完全重置运行时数据（会删除会话、上传文件、RAG 索引；**不可恢复**）：

```bash
docker compose down -v
docker compose up -d --build
```

- 更新代码：

```bash
git pull
docker compose up -d --build
```

> 数据卷存在时不会覆盖已有 SQLite；只有空卷才会复制镜像内的种子数据。

## 5. HTTPS（生产建议）

当前 `docker-compose.yml` 的 Nginx 直接监听 HTTP 80。公网使用时建议在前面加一层 HTTPS：

- 方案 A：在宿主机用 Caddy/Nginx 反向代理到本项目的 `web` 容器 80 端口，并申请证书；
- 方案 B：使用云负载均衡/Cloudflare 终止 TLS，回源到服务器 80；
- 方案 C：自行给当前 Nginx 加 443 证书配置。

使用 HTTPS 时在 `.env` 设置：

```ini
APP_ENV=production
```

这样用户设备 Cookie 与管理端会话 Cookie 才会带 `Secure` 标记。若只在内网通过 HTTP 访问，保持默认 `development`。

## 6. 可选外部基础设施

默认一键部署**不会**启动 Redis/Postgres/Milvus，后端会自动降级为 SQLite + 本地向量库 + 内存/本地 checkpointer。

如需启用可选服务：

```bash
docker compose -f docker-compose.infra.yml up -d
```

然后在 `.env` 填入容器网络内的服务名地址：

```ini
REDIS_URL=redis://redis:6379/0
POSTGRES_DSN=postgresql://art:art123456@postgres:5432/art_mentor
MILVUS_HOST=milvus
MILVUS_PORT=19530
```

再重建容器：

```bash
docker compose up -d --force-recreate
```

Qdrant 可选：设置 `RAG_BACKEND=qdrant` 与 `QDRANT_URL`；不可达时会自动降级 local。

## 7. 备份与排查

备份数据卷示例（先确认卷名）：

```bash
docker volume ls | grep art_mentor
docker run --rm \
  -v <项目名>_art_mentor_data:/data \
  -v "$PWD":/backup alpine \
  tar czf /backup/art-mentor-data-$(date +%F).tgz -C /data .
```

常用排查：

```bash
docker compose ps
docker compose logs -f app
docker compose logs -f web
docker compose exec app curl -fsS http://127.0.0.1:8080/health
```

- **RAG 首次灌库失败**：检查 `DASHSCOPE_API_KEY`、`EMBEDDING_*`、服务器到 DashScope 的网络；修复后执行 `REBUILD_RAG=1 docker compose up -d --force-recreate`。
- **管理端登录 503/401**：确认 `.env` 已设置 `ADMIN_PASSWORD` 并重启 app；确认没有设置 `APP_ENV=production` 却仍用 HTTP 访问。
- **80 端口被占用**：将 `.env` 的 `WEB_PORT` 改为如 `8088`，重新 `docker compose up -d`。
- **浏览器显示未连接**：看 `/health` 与 app 日志；首次 RAG 灌库期间健康检查尚未通过，等待 `start_period` 或查看日志。

## 8. 安全清单

- 管理端使用强 `ADMIN_PASSWORD`，不要把 `.env` 提交到 Git；
- 公网部署必须使用 HTTPS，并设置 `APP_ENV=production`；
- Docker 只暴露 `web` 端口，后端 8080 只走容器网络；
- 当前 `/docs` 不会通过 Nginx 暴露；如需调试请进入容器或临时改配置；
- 用户端是设备级匿名身份（不是强账号体系），公网多用户场景建议接入正式登录；
- 定期备份 `art_mentor_data` 卷；
- 知识库上传接口仅管理端可用，但仍建议限制管理端来源 IP 或加一层网关鉴权。

## 9. 不通过 Docker 的服务器部署

如果服务器无法安装 Docker，可参照 README 的手动步骤：安装 Python 3.12 + Node 20、构建前端、运行数据脚本、执行 RAG ingest，再用 Nginx 托管 `front/dist` 并反代后端。仓库中所有数据脚本已改为相对项目根目录解析路径，不再依赖 Windows 盘符。
