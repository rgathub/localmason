# The LocalMason server. docs/unraid.md says how to run it.
#
# For Debian instead of Alpine, change the base below to python:3.13-slim-trixie, and the line with
# apk to:
#   RUN apt-get update && apt-get install -y --no-install-recommends git iptables && rm -rf /var/lib/apt/lists/*
# Base images are named by tag, so that a rebuild gets their updates: it can differ from the last one.
ARG BASE=python:3.13-alpine

FROM $BASE AS build
COPY --from=ghcr.io/astral-sh/uv:0.13.17 /uv /usr/local/bin/uv
# Copied, as links into uv's cache would lead nowhere in the final image. And this Python is the one
# that the final image has as well, at the same path.
ENV UV_PROJECT_ENVIRONMENT=/opt/localmason \
    UV_LINK_MODE=copy \
    UV_PYTHON=/usr/local/bin/python3.13 \
    UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1
WORKDIR /src
# First only what the code needs, so that a change to the code does not install it all again.
# --locked: the versions of uv.lock, which are the tested ones, or none.
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --extra server --no-install-project
COPY README.md LICENSE ./
COPY src ./src
RUN uv sync --locked --no-dev --extra server --no-editable

FROM $BASE
# Which of LocalMason's images this is.
LABEL localmason.image=server
# Git fetches the commits that are built from GitHub. iptables sets the rules of a build's network, in
# a container of this image.
RUN apk add --no-cache git ca-certificates iptables
COPY --from=build /opt/localmason /opt/localmason
ENV PATH=/opt/localmason/bin:$PATH
# It stays root, which it needs for the Docker socket and to give each workspace to the user that
# builds run as. There is no VOLUME on purpose: forgetting to mount /data should be an error, and not
# a database in a nameless volume.
EXPOSE 8090
# Unhealthy also means that the server runs and Docker does not answer it. http.client, unlike
# urllib, takes no notice of proxy settings.
HEALTHCHECK --interval=60s --timeout=15s --start-period=30s CMD ["python", "-c", "import http.client, os, sys; c = http.client.HTTPConnection('127.0.0.1', int(os.environ.get('LOCALMASON_PORT') or 8090), timeout=10); c.request('GET', '/api/v1/health'); sys.exit(c.getresponse().status != 200)"]
# Without a shell, which would keep the stop signal to itself.
CMD ["python", "-m", "localmason.server.app"]
