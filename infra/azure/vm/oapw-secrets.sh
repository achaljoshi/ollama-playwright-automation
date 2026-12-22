#!/usr/bin/env bash
# Reads the app's secrets from Key Vault with the VM's managed identity and writes them,
# for the app container only, to /run/oapw/secrets.env (tmpfs, mode 0600). Nothing is
# written to disk and no value is printed.
#
# A Key Vault secret named  oapw-secret--<service>--<key>  becomes the environment variable
# OAPW_SECRET__<SERVICE>__<KEY>  (upper-cased, dashes to underscores), which the app's env
# secret backend reads. Example: oapw-secret--oapw-llm--voyage -> OAPW_SECRET__OAPW_LLM__VOYAGE.
# infra/azure/scripts/set-secret.sh writes names in this form.
set -euo pipefail

# shellcheck source=/dev/null
source /opt/oapw/host.env   # KEY_VAULT_NAME
: "${KEY_VAULT_NAME:?KEY_VAULT_NAME missing from /opt/oapw/host.env}"

install -d -m 0700 /run/oapw
tmp="$(mktemp /run/oapw/secrets.XXXXXX)"
chmod 600 "$tmp"
trap 'rm -f "$tmp"' EXIT

token=""
for attempt in 1 2 3 4 5 6; do  # the identity can take a minute after the VM is created
  token="$(curl -sf -H Metadata:true \
    "http://169.254.169.254/metadata/identity/oauth2/token?api-version=2018-02-01&resource=https%3A%2F%2Fvault.azure.net" \
    | jq -r '.access_token // empty' || true)"
  [[ -n "$token" ]] && break
  echo "managed identity token not ready (attempt $attempt)" >&2
  sleep 10
done
[[ -n "$token" ]] || { echo "no managed identity token" >&2; exit 1; }

count=0
url="https://${KEY_VAULT_NAME}.vault.azure.net/secrets?api-version=7.4"
while [[ -n "$url" ]]; do
  page="$(curl -sf -H "Authorization: Bearer $token" "$url")"
  while IFS= read -r id; do
    name="${id##*/}"
    case "${name,,}" in oapw-secret--*) ;; *) continue ;; esac
    value="$(curl -sf -H "Authorization: Bearer $token" "${id}?api-version=7.4" | jq -r '.value')"
    if [[ "$value" == *$'\n'* ]]; then
      echo "skipping $name: the value has a line break" >&2
      continue
    fi
    var="$(tr 'a-z-' 'A-Z_' <<<"$name")"
    printf '%s=%s\n' "$var" "$value" >>"$tmp"
    count=$((count + 1))
  done < <(jq -r '.value[] | select(.attributes.enabled) | .id' <<<"$page")
  url="$(jq -r '.nextLink // empty' <<<"$page")"
done

mv "$tmp" /run/oapw/secrets.env
trap - EXIT
echo "loaded $count secret(s) from $KEY_VAULT_NAME"
