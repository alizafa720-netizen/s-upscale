FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg curl \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir onnxruntime numpy
WORKDIR /app
COPY server.py ai_upscale.py ./
COPY public ./public
# Real-ESRGAN general x4v3, official denoise_strength 0.5 blended model
# (pure-denoise model chehre mom-jaisay smooth kar deta tha).
# -f: download fail ho to build ruk jaye, khamoshi se kharab file na lage.
RUN curl -fsSL -o realesr-general-x4v3-dn50.onnx \
    "https://huggingface.co/techycoder/realesrgan-general-x4v3/resolve/main/realesr-general-x4v3-dn50.onnx" \
    && echo "152a44621a7906878d0a580c0347e8bcce78bafeb949af99383fba13e81f253a  realesr-general-x4v3-dn50.onnx" | sha256sum -c - \
    && ls -lh realesr-general-x4v3-dn50.onnx
ENV PORT=8080
EXPOSE 8080
CMD ["python3", "server.py"]
