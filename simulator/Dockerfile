# Build context is the repository root: the simulator reuses the backend's telemetry contract types.
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /srv

COPY simulator/pyproject.toml ./simulator-pyproject.toml
RUN python -c "import tomllib; print(chr(10).join(tomllib.load(open('simulator-pyproject.toml','rb'))['project']['dependencies']))" > /tmp/requirements.txt \
 && pip install -r /tmp/requirements.txt

COPY simulator/simulator ./simulator
# Only the contract modules (base types + fixture source), not the backend application.
COPY backend/app/__init__.py ./app/__init__.py
COPY backend/app/telemetry/__init__.py backend/app/telemetry/base.py backend/app/telemetry/fixture.py ./app/telemetry/

RUN useradd --system --uid 10001 opspilot
USER opspilot

EXPOSE 8001
CMD ["python", "-m", "simulator.run", "gateway", "--port", "8001"]
