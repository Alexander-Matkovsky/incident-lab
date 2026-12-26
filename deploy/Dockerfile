# One image for every process: api, worker, edge and the schema migration.
# The process is chosen by the command; the default is the API.
#
# Build from the repository root:  docker build -f deploy/Dockerfile -t incident-lab:dev .

# ---- build: resolve and install dependencies ---------------------------------------------------
# Both stages use the same base, so the virtual environment built here finds the same
# interpreter at the same path in the final image. The Debian release is named so that a
# new Debian arrives as a reviewed change, not as a surprise.
FROM python:3.13-slim-trixie AS build

# uv is one static binary, copied from its official image.
# 0.12.0 is the version that wrote uv.lock; CI installs the same one.
COPY --from=ghcr.io/astral-sh/uv:0.12.0 /uv /usr/local/bin/uv

# never: use the interpreter of this image instead of downloading another one.
# Bytecode is compiled now because the root filesystem is read-only at run time.
ENV UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1

WORKDIR /app

# Dependencies first: this layer is rebuilt only when the lock file changes, not on every code edit.
# The extras are what containers need and the laptop lab does not: PostgreSQL and OTLP export.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project --extra postgres --extra otlp

# Then the project itself. pyproject.toml names README.md, so the build backend needs it.
# The project is installed as a link to /app/src, which is why the final stage copies src/ too.
COPY README.md ./
COPY src ./src
RUN uv sync --frozen --no-dev --extra postgres --extra otlp

# ---- runtime: the virtual environment, the source, nothing else --------------------------------
FROM python:3.13-slim-trixie

# A passwd entry for uid 10001, because libpq looks up the current user when it connects.
# pip goes: nothing is installed at run time, and the copies of urllib3, msgpack and setuptools
# it carries inside itself were the only findings of the image scan.
RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid 10001 --no-create-home --home-dir /app app \
    && python -m pip uninstall --yes --quiet --root-user-action=ignore pip

# Unbuffered so a log line reaches the collector before a crash, not after.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app
# Copied as root, so the service user can read its code but cannot change it.
COPY --from=build /app/.venv ./.venv
COPY --from=build /app/src ./src

# Numeric, so Kubernetes can check runAsNonRoot without reading /etc/passwd.
USER 10001:10001

# The API port. The worker serves metrics on 9100; the edge serves 8443 and 9101.
EXPOSE 8000

# No HEALTHCHECK here: Compose and Kubernetes each define probes for the process they start.
CMD ["python", "-m", "incidentlab.api"]
