FROM python:3.11-slim-bookworm@sha256:239247b4474bd06f64928957080b8b3f0e6b889288c1d1c9cbe77ad489628254

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.lock.txt /app/requirements.lock.txt
RUN python -m pip install --no-cache-dir --disable-pip-version-check \
      --only-binary=:all: -r /app/requirements.lock.txt \
    && python -m pip check
RUN groupadd -g 10001 agentdojo && useradd --uid 10001 --gid 10001 --create-home agentdojo
COPY bridge.py /app/bridge.py
COPY gateway_relay.py /app/gateway_relay.py
COPY boundary_probe.py /app/boundary_probe.py
USER agentdojo
ENTRYPOINT ["python", "-B", "-X", "utf8", "/app/bridge.py"]
