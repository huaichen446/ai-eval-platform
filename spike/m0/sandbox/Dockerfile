FROM python:3.11-slim-bookworm@sha256:239247b4474bd06f64928957080b8b3f0e6b889288c1d1c9cbe77ad489628254

COPY requirements.txt /opt/m0/requirements.txt
RUN python -m pip install --no-cache-dir --disable-pip-version-check \
      --only-binary=:all: --require-hashes -r /opt/m0/requirements.txt \
    && python -m pip check

RUN groupadd -g 10001 m0 && useradd --uid 10001 --gid 10001 --create-home m0 \
    && install -d -o m0 -g m0 -m 0700 /workspace
ENV HOME=/home/m0 PYTHONDONTWRITEBYTECODE=1 LITELLM_LOCAL_MODEL_COST_MAP=True
WORKDIR /workspace
USER m0
CMD ["tail", "-f", "/dev/null"]
