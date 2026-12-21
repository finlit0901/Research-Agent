FROM python:3.13-slim-bookworm

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 TZ=Asia/Seoul \
    OPENBLAS_NUM_THREADS=1 TOKENIZERS_PARALLELISM=false \
    RESEARCH_PDF_FONT=/usr/share/fonts/truetype/nanum/NanumGothic.ttf \
    RESEARCH_PDF_FONT_BOLD=/usr/share/fonts/truetype/nanum/NanumGothicBold.ttf

RUN apt-get update && apt-get install -y --no-install-recommends fonts-nanum libgomp1 ca-certificates \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements/linux.lock.txt /app/requirements-linux.lock.txt
RUN pip install --no-cache-dir -r requirements-linux.lock.txt && pip check
COPY app.py cli.py langgraph.json pyproject.toml /app/
COPY research /app/research
COPY scripts/__init__.py scripts/service.py /app/scripts/
COPY config/collection_jobs.example.json /app/config/
COPY web /app/web
COPY deploy/studio_launcher.py /app/deploy/studio_launcher.py
RUN groupadd --gid 1001 research && useradd --uid 1001 --gid research --create-home research \
    && mkdir -p /app/data /app/output /app/.langgraph_api \
    && touch /app/.env \
    && chown -R research:research /app
USER research
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8501", "--no-access-log"]
