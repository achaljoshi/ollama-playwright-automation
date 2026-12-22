#!/usr/bin/env bash
# Switches the app to another image and restarts it. Called by the "Azure deploy" workflow
# through az vm run-command:  /opt/oapw/oapw-deploy.sh ghcr.io/<owner>/<repo>:<git sha>
# With no argument it only restarts (for example after a secret changed in Key Vault).
set -euo pipefail

image="${1:-}"
if [[ -n "$image" ]]; then
  if [[ ! "$image" =~ ^[a-z0-9./_-]+(:[A-Za-z0-9._-]+)?$ ]]; then
    echo "refusing image reference: $image" >&2
    exit 2
  fi
  sed -i -E "s|^IMAGE=.*|IMAGE=${image}|" /opt/oapw/host.env
fi
systemctl restart oapw.service
systemctl --no-pager --lines=5 status oapw.service || true
docker ps --format '{{.Names}}  {{.Image}}  {{.Status}}'
