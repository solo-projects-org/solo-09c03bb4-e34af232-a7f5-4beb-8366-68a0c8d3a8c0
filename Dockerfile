FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /srv

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY app ./app
COPY samples ./samples

# SQLite 数据文件位置（挂卷持久化）
ENV DB_PATH=/data/app.db

# 两种查询（上下界、见证表）共用的并发上限；可在 compose 中覆盖
ENV QUERY_CONCURRENCY=2

VOLUME ["/data"]

EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
