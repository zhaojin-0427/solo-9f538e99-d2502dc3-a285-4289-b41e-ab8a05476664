FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    DB_PATH=/data/yard.db

WORKDIR /app

# 先装依赖（利用层缓存）
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 再拷应用代码
COPY app ./app

RUN mkdir -p /data

EXPOSE 8000

# 容器内直接启动；Compose 会把命名卷挂到 /data 持久化 SQLite
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
