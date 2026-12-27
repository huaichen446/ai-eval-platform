# syntax=docker/dockerfile:1
FROM docker:27-cli AS dockercli
FROM python:3.11-slim-bookworm@sha256:239247b4474bd06f64928957080b8b3f0e6b889288c1d1c9cbe77ad489628254

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1
COPY --from=dockercli /usr/local/bin/docker /usr/local/bin/docker
WORKDIR /app
COPY pyproject.toml uv.lock /app/
COPY src /app/src
RUN python -m pip install --no-cache-dir uv==0.13.6 \
    && UV_PROJECT_ENVIRONMENT=/opt/venv UV_PYTHON_DOWNLOADS=never \
       uv sync --project /app --frozen --no-dev \
    && uv pip check --python /opt/venv/bin/python
ENV PATH="/opt/venv/bin:${PATH}"
COPY configs /app/configs
COPY suites /app/suites
COPY cases /app/cases
COPY spike/m0/sandbox /app/spike/m0/sandbox
RUN mkdir -p /app/runs
