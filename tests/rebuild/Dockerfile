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
ENV DOTFILES_REVIEW_PREFIX=${HOME}/.local/share/dotfiles-review DOTFILES_REVIEW_CACHE=${HOME}/.cache/dotfiles-review
ENV UV_CACHE_DIR=${DOTFILES_REVIEW_CACHE}/uv UV_PYTHON_INSTALL_DIR=${DOTFILES_REVIEW_PREFIX}/python \
    RUSTUP_HOME=${DOTFILES_REVIEW_PREFIX}/rustup CARGO_HOME=${DOTFILES_REVIEW_PREFIX}/cargo \
    PATH=${DOTFILES_REVIEW_PREFIX}/bin:${DOTFILES_REVIEW_PREFIX}/cargo/bin:${PATH}

# Seed the disposable checkout and home before bootstrapping the locked Python.
RUN ["git", "init", "-q"]
RUN ["git", "add", "."]
RUN ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "Disposable rebuild source"]
RUN ["mkdir", "-p", "/home/rebuild/.agents/skills/unrelated-skill"]
COPY --chown=rebuild:rebuild <<EOF /home/rebuild/unrelated-file
preserve
EOF
COPY --chown=rebuild:rebuild <<EOF /home/rebuild/.zshrc.local
export DOTFILES_LOCAL_MARKER=preserve
EOF
COPY --chown=rebuild:rebuild <<EOF /home/rebuild/.agents/skills/unrelated-skill/SKILL.md
local skill
EOF
RUN ["bash", "bin/linux-review.sh", "setup"]
RUN ["/home/rebuild/.local/share/dotfiles-review/venv/bin/python", "-m", "pytest", "-q", "--noconftest", "scripts/docker_rebuild_fixture.py::test_provision"]
ENV UV_OFFLINE=1 UV_PYTHON_DOWNLOADS=never
CMD ["/home/rebuild/.local/share/dotfiles-review/venv/bin/python", "-m", "pytest", "-q", "--noconftest", "scripts/docker_rebuild_fixture.py::test_offline"]
