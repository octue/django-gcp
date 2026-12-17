# The windpioneers dev image provides python, uv, node (LTS), zsh with oh-my-zsh, biome, ruff, direnv,
# actionlint, shellcheck and the austin profiler.
#   Find releases at https://github.com/windpioneers/gdal-python/releases
FROM windpioneers/gdal-python:identical-worm-gdal-3.13.3-python-3.13-dev

# Install the project into the system environment instead of a .venv (the container is already isolated)
ENV UV_PROJECT_ENVIRONMENT="/usr/local/"

# Store zsh history in a directory mapped from the host (see docker-compose.developer-example.yml),
# so that history persists over container rebuilds
ENV HISTFILE=/command-history/.zsh_history

# Install tflint (used by the terraform_tflint pre-commit hook)
ARG TFLINT_VERSION=v0.66.0
RUN arch="$(dpkg --print-architecture)" && \
    curl -fsSLo /tmp/tflint.zip "https://github.com/terraform-linters/tflint/releases/download/${TFLINT_VERSION}/tflint_linux_${arch}.zip" && \
    unzip -o /tmp/tflint.zip -d /usr/local/bin && \
    chmod +x /usr/local/bin/tflint && \
    rm /tmp/tflint.zip

# Install apt packages used by Claude Code features
# bubblewrap: process sandbox (reduced capability in containers)
# socat: proxied network access for domain allowlists
# jq: useful for writing hooks directly in settings.json
RUN apt-get update -y && \
    apt-get install -y --no-install-recommends jq bubblewrap socat && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/*

# Ensure the vscode user owns its local bin and share directories (used by `uv tool install` and Claude Code)
RUN mkdir -p /home/vscode/.local/share /home/vscode/.local/bin && \
    chown -R vscode:vscode /home/vscode/.local

USER vscode
