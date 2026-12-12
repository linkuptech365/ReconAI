FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Asia/Shanghai \
    HOST=0.0.0.0 \
    FINANCE_CONFIG=/app/config/config.yaml

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# 数据库、备份、上传文件和配置都放在挂载卷里，容器重建不丢数据
RUN mkdir -p /app/data /app/backups /app/uploads /app/config
VOLUME ["/app/data", "/app/backups", "/app/uploads", "/app/config"]

EXPOSE 5000

CMD ["python", "app.py"]
