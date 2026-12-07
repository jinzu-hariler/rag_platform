FROM python:3.13-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TESSERACT_CMD=/usr/bin/tesseract

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        poppler-utils \
        libreoffice-writer \
        tesseract-ocr \
        tesseract-ocr-chi-sim \
        tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml ./
RUN python -m pip install --no-cache-dir 'setuptools>=68' \
    && python -c 'import tomllib; print(" ".join(tomllib.load(open("pyproject.toml", "rb"))["project"]["dependencies"]))' \
        | xargs python -m pip install --no-cache-dir

COPY src ./src
COPY resources ./resources
RUN python -m pip install --no-deps --no-build-isolation . \
    && useradd --uid 1000 --create-home screen

USER 1000:1000
EXPOSE 9663 8663
ENTRYPOINT ["python", "-m", "uvicorn", "web.screen:create_app", "--factory", "--app-dir", "/app/src", "--host", "0.0.0.0"]
