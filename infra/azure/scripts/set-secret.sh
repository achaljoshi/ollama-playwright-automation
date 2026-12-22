#!/usr/bin/env bash
# Stores one of the app's secrets in Key Vault (typed hidden, never on the command line),
# then restarts the app so it reads it.
#
#   infra/azure/scripts/set-secret.sh <service> <key> [--no-restart]
#
# <service> and <key> are the names the app uses (the same as in the OS keyring locally):
#   oapw:llm        voyage                      Voyage AI key (knowledge base embeddings)
#   oapw:atlassian  <your Atlassian e-mail>     Jira/Confluence API token
#   oapw:persona    <project>:<env>:<persona>   a test user's password
#   oapw:connector  <project>:<name>            a knowledge connector's token
# The Azure OpenAI key is put there by the infrastructure; you don't set it.
#
# Needs: az login, and the variables AZURE_RESOURCE_GROUP (default rg-qateam) and
# AZURE_VM_NAME (default vm-qateam) if you changed them.
set -euo pipefail

service="${1:?usage: set-secret.sh <service> <key> [--no-restart]}"
key="${2:?usage: set-secret.sh <service> <key> [--no-restart]}"
restart=true
[[ "${3:-}" == "--no-restart" ]] && restart=false

rg="${AZURE_RESOURCE_GROUP:-rg-qateam}"
vm="${AZURE_VM_NAME:-vm-qateam}"
vault="$(az keyvault list -g "$rg" --query "[?starts_with(name, 'kv-')].name | [0]" -o tsv)"
[[ -n "$vault" ]] || { echo "no Key Vault in $rg (run the Azure infra workflow first)" >&2; exit 1; }

slug() { tr '[:upper:]' '[:lower:]' <<<"$1" | sed -E 's/[^a-z0-9]+/-/g; s/^-+//; s/-+$//'; }
name="oapw-secret--$(slug "$service")--$(slug "$key")"
if (( ${#name} > 127 )); then echo "name too long for Key Vault: $name" >&2; exit 1; fi

read -r -s -p "Value for ${service} / ${key} (hidden, blank = delete): " value
echo
if [[ -z "$value" ]]; then
  az keyvault secret delete --vault-name "$vault" --name "$name" -o none
  echo "Deleted $name from $vault"
else
  tmp="$(mktemp)"
  chmod 600 "$tmp"
  trap 'rm -f "$tmp"' EXIT
  printf '%s' "$value" >"$tmp"
  unset value
  az keyvault secret set --vault-name "$vault" --name "$name" --file "$tmp" --encoding utf-8 -o none
  echo "Stored $name in $vault"
fi

if $restart; then
  echo "Restarting the app so it reads the change (about a minute)..."
  az vm run-command invoke -g "$rg" -n "$vm" --command-id RunShellScript \
    --scripts "/opt/oapw/oapw-deploy.sh" --query "value[0].message" -o tsv | tail -n 5
fi
