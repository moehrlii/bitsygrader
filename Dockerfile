#   docker build -t bitsygrader .                                Hub service (default target)
#   docker build -t bitsygrader-singleuser --target singleuser . User server with the JupyterLab extension

ARG SINGLEUSER_BASE_IMAGE=quay.io/jupyter/base-notebook:hub-5.5.1

FROM node:22-slim AS node

FROM ghcr.io/astral-sh/uv:0.14.0 AS uv


# Python environment from
FROM python:3.12-slim AS build

COPY --from=uv /uv /usr/local/bin/uv
COPY --from=node /usr/local/bin/node /usr/local/bin/node

ENV UV_PROJECT_ENVIRONMENT=/opt/bitsygrader \
    UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PATH=/opt/bitsygrader/bin:$PATH

WORKDIR /src

COPY pyproject.toml uv.lock ./
COPY executors/systemd/pyproject.toml executors/systemd/
RUN uv sync --locked --no-cache --no-dev --no-install-workspace \
        --extra postgres --extra sentry --extra opentelemetry

COPY package.json yarn.lock .yarnrc.yml ./
RUN jlpm install --immutable

COPY tsconfig.json ./
COPY src/ src/
COPY style/ style/
RUN jlpm build:prod

COPY README.md LICENSE ./
COPY etc/ etc/
COPY bitsygrader/ bitsygrader/
RUN uv build --no-cache --wheel --out-dir /dist \
    && uv pip install --no-cache --no-deps --python /opt/bitsygrader /dist/*.whl


# JupyterLab image for user servers
FROM ${SINGLEUSER_BASE_IMAGE} AS singleuser

COPY --from=build /dist/ /tmp/dist/
# Constrain pip to the packages of the base image
RUN pip list --format=freeze > /tmp/constraints.txt \
    && pip install --no-cache-dir --constraint /tmp/constraints.txt /tmp/dist/*.whl \
    && rm /tmp/constraints.txt


# Hub service
FROM python:3.12-slim AS service

COPY --from=build /opt/bitsygrader /opt/bitsygrader
COPY docker/bitsygrader_config.py /etc/bitsygrader/bitsygrader_config.py
RUN install -d -o 10001 -g 10001 /var/lib/bitsygrader

ENV PATH=/opt/bitsygrader/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/tmp \
    JUPYTERHUB_SERVICE_NAME=bitsygrader \
    JUPYTERHUB_SERVICE_PREFIX=/services/bitsygrader/

WORKDIR /var/lib/bitsygrader

# Numeric, because runAsNonRoot can't verify user names
USER 10001:10001

EXPOSE 10101

# The service shuts down cleanly on SIGINT, but ignores SIGTERM when it runs as PID 1
STOPSIGNAL SIGINT

ENTRYPOINT ["bitsygrader"]
CMD ["serve", "--config=/etc/bitsygrader/bitsygrader_config.py", "--host=0.0.0.0", "--port=10101"]
