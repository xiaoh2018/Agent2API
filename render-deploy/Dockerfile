# Agent2API on Render free tier, persisted to Backblaze B2 via Litestream.
FROM aimodcc/agent2api:latest

RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends rclone \
    && rm -rf /var/lib/apt/lists/*

COPY --from=litestream/litestream:0.5 /usr/local/bin/litestream /usr/local/bin/litestream
COPY litestream.yml /etc/litestream.yml
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh /usr/local/bin/litestream

ENV AGENT2API_SELF_UPDATE=0 \
    AGENT2API_IMAGE_CACHE_MB=32 \
    AGENT2API_IMAGE_COMPRESS_CACHE_MB=32 \
    TZ=Asia/Shanghai

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
