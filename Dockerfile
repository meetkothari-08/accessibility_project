# Shared test server. Hugging Face Spaces builds this automatically;
# locally: docker build -t oaktrust . && docker run -p 7860:7860 -e APP_PASSWORD=... oaktrust
FROM python:3.12-slim

# Tesseract lets the metadata tab read scanned PDFs
RUN apt-get update \
 && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-eng \
 && rm -rf /var/lib/apt/lists/*

# Hugging Face Spaces runs containers as user 1000
RUN useradd -m -u 1000 user
USER user
ENV HOME=/home/user \
    PATH=/home/user/.local/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PDFA11Y_HOSTED=1 \
    PDFA11Y_DATA=/home/user/data \
    PORT=7860
WORKDIR /home/user/app

COPY --chown=user requirements.txt .
RUN pip install --no-cache-dir --user -r requirements.txt

COPY --chown=user . .
EXPOSE 7860
CMD ["python", "serve.py"]
