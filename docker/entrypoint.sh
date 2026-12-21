#!/bin/sh
set -eu

APP_DIR="/app"
DATA_DIR="${ART_MENTOR_DATA_DIR:-/app/data}"
SEED_DIR="/opt/seed-data"

mkdir -p "$DATA_DIR" "$DATA_DIR/uploads" "$DATA_DIR/rag_local" "$APP_DIR/logs"

# 首次挂载空数据卷时，从镜像内种子恢复静态数据（SQLite / 语料 / 位次快照）
for file in hunan_scores.sqlite hunan_2026_art_tongkao_rank.json; do
    if [ ! -f "$DATA_DIR/$file" ] && [ -f "$SEED_DIR/$file" ]; then
        cp -a "$SEED_DIR/$file" "$DATA_DIR/$file"
    fi
done
for dir in corpus corpus_hunan; do
    if [ ! -d "$DATA_DIR/$dir" ] && [ -d "$SEED_DIR/$dir" ]; then
        cp -a "$SEED_DIR/$dir" "$DATA_DIR/$dir"
    fi
done

# 首次启动自动灌 RAG（需要 .env 中的 DASHSCOPE / EMBEDDING 配置）
if [ "${REBUILD_RAG:-0}" = "1" ] || { [ "${RAG_AUTO_INGEST:-1}" = "1" ] && [ ! -f "$DATA_DIR/.rag_initialized" ]; }; then
    if [ "${REBUILD_RAG:-0}" = "1" ]; then
        rm -f "$DATA_DIR/.rag_initialized"
    fi
    echo "[entrypoint] 正在建立 RAG 索引（data/corpus + data/corpus_hunan）..."
    if python -m app.agent.rag.ingest --path data/corpus --path data/corpus_hunan --rebuild; then
        touch "$DATA_DIR/.rag_initialized"
        echo "[entrypoint] RAG 索引完成"
    else
        echo "[entrypoint] WARN: RAG 索引失败；应用仍会启动，请检查 .env 的 embedding / DASHSCOPE 配置" >&2
    fi
fi

exec "$@"
