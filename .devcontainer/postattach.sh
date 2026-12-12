#!/bin/zsh

# Sync the project into the system environment, asserting the lockfile is up to date
uv sync --locked

# Auto set up remote when pushing new branches
git config --global push.autoSetupRemote true

# Allow git (and so pre-commit) to work in the mounted repository
git config --global --replace-all safe.directory /workspace

# Install precommit hooks
pre-commit install && pre-commit install -t commit-msg

# Add aliases to zshrc file (once only, because this script runs on every attach)
if ! grep -q '# django-gcp aliases' ~/.zshrc; then
    cat >> ~/.zshrc <<'ALIASES'

# django-gcp aliases to avoid typing "python manage.py" repeatedly
alias dj="python manage.py"
alias djmm="python manage.py makemigrations"
alias djm="python manage.py migrate"
alias djr="python manage.py runserver"
alias djreset="python manage.py reset_db -c"
alias djsh="python manage.py shell_plus"
alias djsm="python manage.py showmigrations"
alias djt="pytest"
alias dju="python manage.py show_urls"
ALIASES
fi
