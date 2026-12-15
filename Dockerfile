FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY server.py .
COPY public ./public
ENV PORT=8080
EXPOSE 8080
CMD ["python3", "server.py"]
