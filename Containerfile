# Containerfile
# One shared image for the web process and every background job. Each Quadlet unit selects its
# role via Exec=, following a "one image, Exec-selected roles" design.
# ENTRYPOINT is bare `python`; each unit supplies the `-m scripts...` module invocation.
# Dependencies come from uv.lock, so production runs the versions CI tested and an old tag builds
# the same again. The base images are pinned for the same reason; deploy/Containerfile.civic uses
# the same two digests. Pin the digest of the multi-platform index (what
# `docker buildx imagetools inspect <image>` prints first), never of one platform's manifest: that
# builds on one CPU architecture only.
FROM ghcr.io/astral-sh/uv:0.13.5@sha256:32a7bb39b496babbd997b0a39a4d66c126bdaf5661b302bf6f06abda8deca6ff AS uv
FROM docker.io/library/python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76
# Take CA trust store fixes, which the pinned base image may predate.
RUN apt-get update \
    && apt-get install -y --no-install-recommends --only-upgrade ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_PYTHON_DOWNLOADS=never UV_NO_CACHE=1
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
COPY scripts ./scripts
RUN uv sync --locked --no-dev --extra ai --extra email --no-editable
ENV PATH="/app/.venv/bin:$PATH"
# Build-time smoke test: fail loudly here, not at 3am in prod, if an import is unsatisfied.
RUN python -c "import beehive.web.app, scripts.diagnose_partymap_civic, scripts.run_collector, scripts.run_jobs, scripts.run_web, scripts.run_research_worker, scripts.setup_partymap_civic"
ARG BEEHIVE_REVISION=dev
ENV BEEHIVE_REVISION=$BEEHIVE_REVISION
ENTRYPOINT ["python"]
