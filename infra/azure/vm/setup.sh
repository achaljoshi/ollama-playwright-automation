#!/usr/bin/env bash
# VM setup, run by infra/azure/main.bicep as a managed run command (re-runs whenever this
# script or its settings change). Idempotent. The __PLACEHOLDERS__ are filled in by Bicep
# with base64 text; no secret is ever part of this script.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

swap_gb="__SWAP_GB__"

# 1. Swap: the free VM sizes have 1 GiB of memory; Chromium + the app need more.
if [[ ! -f /swapfile ]]; then
  fallocate -l "${swap_gb}G" /swapfile
  chmod 600 /swapfile
  mkswap /swapfile >/dev/null
  echo '/swapfile none swap sw 0 0' >>/etc/fstab
fi
swapon --show | grep -q /swapfile || swapon /swapfile
sysctl -q vm.swappiness=60

# 2. Packages.
if ! command -v docker >/dev/null || ! command -v jq >/dev/null; then
  apt-get update -q
  apt-get install -y -q docker.io jq curl
fi
systemctl enable --now docker

# 3. Files. IMAGE is kept as the last deploy set it.
install -d -m 0755 /opt/oapw /srv/oapw /srv/oapw/caddy
current_image=""
[[ -f /opt/oapw/host.env ]] && current_image="$(sed -nE 's/^IMAGE=(.+)$/\1/p' /opt/oapw/host.env)"

put() { # base64, path, mode
  local tmp
  tmp="$(mktemp)"
  base64 -d <<<"$1" >"$tmp"
  install -m "$3" "$tmp" "$2"
  rm -f "$tmp"
}
put '__HOST_ENV__' /opt/oapw/host.env 0644
put '__APP_ENV__' /opt/oapw/app.env 0644
put '__SETTINGS__' /opt/oapw/settings.seed.json 0600
put '__SECRETS_SH__' /opt/oapw/oapw-secrets.sh 0755
put '__UP_SH__' /opt/oapw/oapw-up.sh 0755
put '__DEPLOY_SH__' /opt/oapw/oapw-deploy.sh 0755
put '__CADDYFILE__' /opt/oapw/Caddyfile 0644
put '__SERVICE__' /etc/systemd/system/oapw.service 0644

if [[ -n "$current_image" ]]; then
  sed -i -E "s|^IMAGE=.*|IMAGE=${current_image}|" /opt/oapw/host.env
fi

# 4. Service. The first infra run comes before the first image build: then the app
# starts on the next deploy (systemd also retries every minute).
systemctl daemon-reload
systemctl enable oapw.service
if ! systemctl restart oapw.service; then
  echo "app not started yet: run the 'Azure deploy' workflow (or check: journalctl -u oapw)"
fi
echo "setup done"
