FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg curl \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir onnxruntime numpy
WORKDIR /app
COPY server.py ai_upscale.py ./
COPY public ./public
RUN curl -sL -o realesr-general-x4v3.onnx \
    "https://huggingface.co/julienkay/Real-ESRGAN-onnx/resolve/main/onnx/realesr-general-x4v3.onnx" \
    && ls -lh realesr-general-x4v3.onnx
ENV PORT=8080
EXPOSE 8080
CMD ["python3", "server.py"]
