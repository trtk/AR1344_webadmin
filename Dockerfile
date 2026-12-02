FROM python:3.12-slim
RUN pip install --no-cache-dir paramiko==3.5.1
WORKDIR /app
COPY app/ /app/
RUN useradd -r -u 10001 kaon && mkdir -p /data && chown -R kaon /app /data
USER kaon
ENV PORT=8080 PYTHONUNBUFFERED=1 DATA_DIR=/data
EXPOSE 8080
CMD ["python", "-I", "/app/server.py"]
