#!/usr/bin/env bash
# (Re)starts the app and its TLS proxy. Run by oapw.service at boot and by oapw-deploy.sh.
#   oapw-app    the QA Agent Team image; data in /srv/oapw/home (the VM's disk)
#   oapw-caddy  HTTPS on 443 with a Let's Encrypt certificate for the VM's DNS name
set -euo pipefail

# shellcheck source=/dev/null
source /opt/oapw/host.env   # OAPW_FQDN, IMAGE, APP_MEMORY
image="${IMAGE:?IMAGE missing from /opt/oapw/host.env}"

/opt/oapw/oapw-secrets.sh

docker network inspect oapw >/dev/null 2>&1 || docker network create oapw >/dev/null

if ! docker pull "$image"; then
  echo "could not pull $image (is the package public? see docs/azure-deployment.md)" >&2
  docker image inspect "$image" >/dev/null 2>&1 || exit 1
fi

# The data folder belongs to the image's (non-root) user.
uid="$(docker run --rm --entrypoint id "$image" -u)"
install -d -o "$uid" -g "$uid" -m 0700 /srv/oapw/home

# First boot only: the app-wide settings (provider, models, embeddings). Later changes are
# made on the app's System page and kept.
settings=/srv/oapw/home/settings.json
if [[ ! -f "$settings" && -f /opt/oapw/settings.seed.json ]]; then
  install -o "$uid" -g "$uid" -m 0600 /opt/oapw/settings.seed.json "$settings"
fi

docker rm -f oapw-app >/dev/null 2>&1 || true
docker run -d --name oapw-app --network oapw --restart unless-stopped --init \
  --memory "${APP_MEMORY:-3g}" --shm-size 256m \
  --env-file /opt/oapw/app.env \
  --env-file /run/oapw/secrets.env \
  -v /srv/oapw/home:/data/oapw \
  "$image" >/dev/null

docker rm -f oapw-caddy >/dev/null 2>&1 || true
docker run -d --name oapw-caddy --network oapw --restart unless-stopped \
  -p 80:80 -p 443:443 \
  -e OAPW_FQDN="${OAPW_FQDN:?}" \
  -v /opt/oapw/Caddyfile:/etc/caddy/Caddyfile:ro \
  -v /srv/oapw/caddy:/data \
  caddy:2 >/dev/null

# Old images fill the disk; keep only what is running.
docker image prune -f >/dev/null 2>&1 || true
echo "started $image for https://${OAPW_FQDN}"
