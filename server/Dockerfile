FROM python:3.12-slim
WORKDIR /app
COPY server/server.py .
ENV ACP_DB=/data/chat.db ACP_HOST=0.0.0.0 ACP_PORT=8790
VOLUME /data
EXPOSE 8790
CMD ["python3", "server.py"]
