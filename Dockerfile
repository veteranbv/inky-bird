# syntax=docker/dockerfile:1.7

FROM ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f AS uv

FROM python:3.14.11-slim-bookworm@sha256:b295aff0442bf828c71e01c8e6f4eab2076635fd84acc31099132efda6baffb7 AS python-base

FROM python-base AS build
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
COPY docs/browser-access.md ./docs/browser-access.md
RUN uv sync --locked --no-dev --extra controller --no-editable

FROM python-base AS tool-downloads
ARG TARGETARCH
ARG CODEX_VERSION=0.179.0
ARG CODEX_AMD64_SHA256=8b465d21c85547983e2b4c789f5c05075b746fcff7cd67455b65481c78c93e74
ARG CODEX_ARM64_SHA256=822d7addc8c196cb61a6e34a6f5f95bbd8a60932c348784e70d6535582097a04
ARG CODEX_LICENSE_SHA256=d17f227e4df5da1600391338865ce0f3055211760a36688f816941d58232d8dc
ARG CODEX_NOTICE_SHA256=9d71575ecfd9a843fc1677b0efb08053c6ba9fd686a0de1a6f5382fd3c220915
ARG GH_VERSION=2.98.0
ARG GH_AMD64_SHA256=3b8ac6b30336802fc1a858d7c084e11cdf24ac1a761ca90b68022d7d729208de
ARG GH_ARM64_SHA256=cf689084f3a3618f7eae4a2420d335d74626d65f5e594b9828d125d69f800d86
ARG GH_LICENSE_SHA256=6da4adc42392c8485e40b4251c7e332fc3352df1947c9ffade71dd60b14a7a4f
RUN apt-get update \
    && apt-get install --yes --no-install-recommends ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*
RUN set -eux; \
    case "${TARGETARCH}" in \
      amd64) codex_arch=x86_64; codex_sha="${CODEX_AMD64_SHA256}"; gh_arch=amd64; gh_sha="${GH_AMD64_SHA256}" ;; \
      arm64) codex_arch=aarch64; codex_sha="${CODEX_ARM64_SHA256}"; gh_arch=arm64; gh_sha="${GH_ARM64_SHA256}" ;; \
      *) echo "Unsupported architecture: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    fetch() { curl -fsSL --retry 5 --retry-all-errors --retry-delay 3 --connect-timeout 10 "$1" -o "$2"; }; \
    mkdir -p /out/licenses/codex /out/licenses/github-cli; \
    codex_archive=/tmp/codex.tar.gz; \
    fetch "https://github.com/openai/codex/releases/download/rust-v${CODEX_VERSION}/codex-${codex_arch}-unknown-linux-musl.tar.gz" "${codex_archive}"; \
    printf '%s  %s\n' "${codex_sha}" "${codex_archive}" | sha256sum -c -; \
    tar -xzf "${codex_archive}" -C /out; \
    mv "/out/codex-${codex_arch}-unknown-linux-musl" /out/codex; \
    fetch "https://raw.githubusercontent.com/openai/codex/rust-v${CODEX_VERSION}/LICENSE" /out/licenses/codex/LICENSE; \
    fetch "https://raw.githubusercontent.com/openai/codex/rust-v${CODEX_VERSION}/NOTICE" /out/licenses/codex/NOTICE; \
    printf '%s  %s\n' "${CODEX_LICENSE_SHA256}" /out/licenses/codex/LICENSE | sha256sum -c -; \
    printf '%s  %s\n' "${CODEX_NOTICE_SHA256}" /out/licenses/codex/NOTICE | sha256sum -c -; \
    gh_archive=/tmp/gh.tar.gz; \
    fetch "https://github.com/cli/cli/releases/download/v${GH_VERSION}/gh_${GH_VERSION}_linux_${gh_arch}.tar.gz" "${gh_archive}"; \
    printf '%s  %s\n' "${gh_sha}" "${gh_archive}" | sha256sum -c -; \
    tar -xzf "${gh_archive}" -C /tmp; \
    mv "/tmp/gh_${GH_VERSION}_linux_${gh_arch}/bin/gh" /out/gh; \
    mv "/tmp/gh_${GH_VERSION}_linux_${gh_arch}/LICENSE" /out/licenses/github-cli/LICENSE; \
    printf '%s  %s\n' "${GH_LICENSE_SHA256}" /out/licenses/github-cli/LICENSE | sha256sum -c -; \
    chmod 0755 /out/codex /out/gh; \
    chmod 0644 /out/licenses/codex/LICENSE /out/licenses/codex/NOTICE /out/licenses/github-cli/LICENSE

FROM python-base AS runtime
ARG VCS_REF=unknown
ARG BUILD_DATE=unknown
LABEL org.opencontainers.image.title="Inky Bird Controller" \
      org.opencontainers.image.description="Discovery, generation, review, publication, and catalog serving for Inky Bird" \
      org.opencontainers.image.source="https://github.com/veteranbv/inky-bird" \
      org.opencontainers.image.revision="${VCS_REF}" \
      org.opencontainers.image.created="${BUILD_DATE}" \
      org.opencontainers.image.licenses="MIT"
RUN apt-get update \
    && apt-get install --yes --no-install-recommends bubblewrap ca-certificates git \
    && rm -rf /var/lib/apt/lists/* \
    && bwrap --version \
    && groupadd --gid 10001 inky \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin inky
COPY --from=build /app/.venv /app/.venv
COPY --from=tool-downloads /out/codex /usr/local/bin/codex
COPY --from=tool-downloads /out/gh /usr/local/bin/gh
COPY --from=tool-downloads /out/licenses/ /usr/share/licenses/inky-bird-frame/third-party/
COPY LICENSE THIRD_PARTY_NOTICES.md /usr/share/licenses/inky-bird-frame/
COPY --chown=10001:10001 catalog /app/catalog
RUN mkdir -p \
      /data \
      /home/inky/.codex \
      /home/inky/.config/git \
      /home/inky/.config/gh \
    && chown -R inky:inky /data /home/inky
ENV PATH=/app/.venv/bin:/usr/local/bin:/usr/bin:/bin \
    HOME=/home/inky \
    CODEX_HOME=/home/inky/.codex \
    GIT_CONFIG_GLOBAL=/home/inky/.config/git/config \
    PYTHONUNBUFFERED=1
USER 10001:10001
WORKDIR /data
EXPOSE 8793
ENTRYPOINT ["inky-bird"]
CMD ["serve", "--config", "/data/config.toml"]
