FROM python:3.12-slim

# External converter tools the engine picks up automatically:
#   LibreOffice -> doc/docx/odt/xls/xlsx/ods/ppt/pptx/odp/rtf/pdf/html/csv
#   Pandoc      -> md/rst/tex/html/docx/odt/epub
#   poppler     -> pdf text extraction, librsvg -> svg rasterisation
#   p7zip       -> 7z archives, ghostscript -> pdf/eps helpers
RUN apt-get update && apt-get install -y --no-install-recommends \
        libreoffice-writer libreoffice-calc libreoffice-impress \
        pandoc poppler-utils librsvg2-bin p7zip-full ghostscript \
        fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .

ENV HOST=0.0.0.0 \
    PORT=8080 \
    DATA_DIR=/app/data \
    ENGINE_COUNT=6 \
    WORKERS_PER_ENGINE=5 \
    JOBS_PER_WORKER=20 \
    JOBS_PER_ENGINE=100

EXPOSE 8080
VOLUME ["/app/data"]
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health')"
CMD ["python", "app.py"]
