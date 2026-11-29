# Update this digest deliberately, then rerun connected and offline rebuild checks.
FROM ubuntu:24.04@sha256:2198e4c65076e9cb0b3d695219df667c0e3b0072da64ca3c2648aca17dcecaf5
COPY [".", "/workspace/checkout with spaces/"]
WORKDIR /workspace/checkout with spaces
# Keep each pocket's original archive first and retain its Ubuntu signing key.
RUN set -e; \
    for origin in archive security; do \
        list="/etc/apt/${origin}-mirrors.txt"; \
        printf 'http://%s.ubuntu.com/ubuntu/\tpriority:1\n' "$origin" > "$list"; \
        cat tests/rebuild/ubuntu-fallback-mirrors.txt >> "$list"; \
        sed -i -E "s|^URIs: http://${origin}[.]ubuntu[.]com/ubuntu/?$|URIs: mirror+file:$list|" /etc/apt/sources.list.d/ubuntu.sources; \
    done
RUN bash bin/linux-host.sh install && \
    mkdir /tmp/empty-skel && \
    useradd --create-home --skel /tmp/empty-skel --uid 1100 --shell /bin/bash rebuild && \
    chown -R rebuild:rebuild /workspace
USER rebuild
ENV HOME=/home/rebuild
RUN bash bin/docker-rebuild-verify.sh provision
CMD ["bash", "bin/docker-rebuild-verify.sh", "offline"]
