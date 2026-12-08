FROM --platform=$BUILDPLATFORM denoland/deno:2.9.8 AS challenge
ARG TARGETARCH
WORKDIR /build
COPY challenge/package.json challenge/deno.lock challenge/challenge.mjs ./
RUN case "$TARGETARCH" in \
      amd64) target=x86_64-unknown-linux-gnu ;; \
      arm64) target=aarch64-unknown-linux-gnu ;; \
      *) echo "unsupported architecture: $TARGETARCH" >&2; exit 1 ;; \
    esac \
 && deno install --frozen \
 && deno compile --frozen --no-prompt --target "$target" --allow-env=WS_NO_BUFFER_UTIL,WS_NO_UTF_8_VALIDATE --output challenge challenge.mjs

FROM searxng/searxng:2026.11.23-a7163d091
LABEL io.modelcontextprotocol.server.name="io.github.Belluxx/sharp-search"
COPY --from=challenge /build/challenge /app/challenge
COPY --chown=searxng:searxng searxng/settings.yml /etc/searxng/settings.yml
# pypdfium2 reads PDFs; the image's venv may come without pip.
USER root
RUN (/usr/local/searxng/.venv/bin/python -m pip --version || /usr/local/searxng/.venv/bin/python -m ensurepip) >/dev/null 2>&1 \
 && /usr/local/searxng/.venv/bin/python -m pip install --no-cache-dir pypdfium2
COPY src/*.py /app/
# Inside the container the HTTP transport listens on every interface; publish it on the host's loopback only.
ENV SHARP_HTTP_HOST=0.0.0.0 SHARP_CACHE_DIR=/tmp/sharp-search
USER searxng
ENTRYPOINT ["/usr/local/searxng/.venv/bin/python", "/app/server.py"]
