#!/usr/bin/env bash
# Creates and pushes a PUBLIC GitHub repository using an existing gh login.
set -eu
cd "$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"

if ! command -v gh >/dev/null 2>&1; then
  echo "GitHub CLI is required: install it from https://cli.github.com/ and run gh auth login." >&2
  exit 1
fi
if ! gh auth status >/dev/null 2>&1; then
  echo "Please complete gh auth login, then rerun this script." >&2
  exit 1
fi
if test -n "$(git status --porcelain)"; then
  echo "Working tree has uncommitted changes; review and commit them before publishing." >&2
  exit 1
fi
if git remote get-url origin >/dev/null 2>&1; then
  echo "An origin remote already exists; refusing to create or change a repository." >&2
  exit 1
fi

repository="${1:-architect-practical-tasks}"
gh repo create "$repository" \
  --public \
  --description "Architecture practical tasks: room booking assessment and resumable HTTP downloader" \
  --source=. \
  --remote=origin \
  --push
gh repo view --json url --jq .url

