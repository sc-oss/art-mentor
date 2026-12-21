# syntax=docker/dockerfile:1

# 构建源：默认国内镜像；海外部署可在 .env 覆盖为官方源
ARG NPM_REGISTRY=https://registry.npmmirror.com/
ARG PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple

# --------------------------------------------------------------------------- #
# 1) 前端构建
# --------------------------------------------------------------------------- #
FROM node:22-alpine AS frontend
ARG NPM_REGISTRY
WORKDIR /app/front

COPY front/package.json front/package-lock.json ./
RUN npm ci --no-audit --no-fund --registry="$NPM_REGISTRY"

COPY front/ ./
RUN npm run build-only

# --------------------------------------------------------------------------- #
# 2) Web：Nginx 静态托管 + /api、/health 反向代理
# --------------------------------------------------------------------------- #
FROM nginx:1.27-alpine AS web
COPY docker/nginx.conf /etc/nginx/conf.d/default.conf
RUN sed -i 's/\r$//' /etc/nginx/conf.d/default.conf
COPY --from=frontend /app/front/dist /usr/share/nginx/html
EXPOSE 80

# --------------------------------------------------------------------------- #
# 3) 后端运行时：构建期生成 SQLite / 控制线 / 位次 / 语料，启动期灌 RAG
# --------------------------------------------------------------------------- #
FROM python:3.12-slim AS runtime
ARG PIP_INDEX_URL

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1 \
    LANG=C.UTF-8 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN python -m pip install -r requirements.txt -i "$PIP_INDEX_URL"

COPY . .

# 不依赖任何 API Key：只用仓库里的 xlsx / 种子语料 / 位次 JSON 生成静态数据
RUN mkdir -p data logs \
    && python scripts/build_hunan_scores.py \
    && python scripts/build_hunan_control_lines.py \
    && python scripts/seed_rank_data.py \
    && python scripts/gen_hunan_corpus.py \
    && python scripts/gen_hunan_control_corpus.py \
    && rm -f data/art_mentor.db data/art_mentor.db-journal data/art_mentor.db-wal data/art_mentor.db-shm data/.auth_secret \
    && rm -rf data/rag_local data/uploads \
    && cp -a data /opt/seed-data

COPY --from=frontend /app/front/dist ./front/dist
COPY docker/entrypoint.sh /app/docker/entrypoint.sh
RUN sed -i 's/\r$//' /app/docker/entrypoint.sh \
    && chmod +x /app/docker/entrypoint.sh

EXPOSE 8080

ENTRYPOINT ["/app/docker/entrypoint.sh"]
CMD ["python", "main.py"]
