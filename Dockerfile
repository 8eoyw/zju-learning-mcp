FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.9.18 /uv /usr/local/bin/uv
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    ZJU_DATA_DIR=/data ZJU_MCP_LOG_DIR=/data/logs ZJU_COURSES_DIR=/courses ZJU_OUT=/courses \
    ZJU_MCP_HOST=0.0.0.0 ZJU_MCP_PORT=8460
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates tzdata poppler-utils libreoffice-core libreoffice-impress \
    libreoffice-writer fonts-noto-cjk git curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/zju-mcp
ARG ZJU_CLI_REF=main
RUN git init vendor/zju-learning-cli \
    && git -C vendor/zju-learning-cli fetch --depth=1 https://github.com/8eoyw/zju-learning-cli.git "$ZJU_CLI_REF" \
    && git -C vendor/zju-learning-cli checkout --detach FETCH_HEAD \
    && rm -rf vendor/zju-learning-cli/.git \
    && printf '%s\n' '#!/bin/sh' 'exec python /opt/zju-mcp/vendor/zju-learning-cli/zju.py "$@"' > /usr/local/bin/zju \
    && chmod 755 /usr/local/bin/zju
COPY pyproject.toml README.md LICENSE ./
COPY zju_mcp/ zju_mcp/
RUN uv pip install --system --no-cache '.[zju,ocr]' \
    && groupadd -g 10001 app && useradd -m -u 10001 -g app app \
    && install -d -m 0700 -o app -g app /data /courses /home/app/.config/zju-learning

ENV HOME=/home/app
USER app
RUN zju --help > /dev/null && test -w /data && test -w /courses
EXPOSE 8460
CMD ["python", "-m", "zju_mcp"]
