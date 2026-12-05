FROM python:3.12-slim

# 零依赖：只用标准库，不 pip install 任何包，镜像约 130 MB，冷启动 1–2 秒
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app
COPY app.py /app/app.py

EXPOSE 8080
CMD ["python", "/app/app.py"]
