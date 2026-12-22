#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# One-time bootstrap of the Azure deploy identity for the QA Agent Team.
# Idempotent: safe to re-run.
#
#   1. Creates the resource group (default rg-qateam) and registers the providers
#   2. Creates app registration + service principal "github-qateam" (no secret: OIDC)
#   3. Adds a federated credential for GitHub Actions jobs in the "azure" environment
#   4. Assigns on the resource group only:
#        Contributor
#        Role Based Access Control Administrator, constrained so it can only assign
#        Key Vault Secrets User / Officer (what main.bicep needs)
#   5. With `gh` signed in: creates the GitHub Environment "azure" (you as required
#      reviewer, only the given branch may deploy) and sets its variables.
#
# Usage (Owner on the subscription, or Contributor + User Access Administrator, and
# allowed to create app registrations in Entra ID):
#   az login
#   infra/azure/scripts/github-oidc-setup.sh <subscription-id> <dns-label> [location=uksouth] \
#       [owner/repo] [deploy-branch]
# ---------------------------------------------------------------------------
set -euo pipefail

usage="usage: github-oidc-setup.sh <subscription-id> <dns-label> [location] [owner/repo] [deploy-branch]"
subscription_id="${1:?$usage}"
dns_label="${2:?$usage}"
location="${3:-uksouth}"
repo="${4:-$(gh repo view --json nameWithOwner --jq .nameWithOwner 2>/dev/null || true)}"
branch="${5:-azure/qa-agent-team}"
[[ -n "$repo" ]] || { echo "pass owner/repo (gh is not signed in)" >&2; exit 1; }

env_name="azure"
rg="${RESOURCE_GROUP:-rg-qateam}"
app_name="github-qateam"
have_gh=false
if command -v gh >/dev/null && gh auth status >/dev/null 2>&1; then have_gh=true; fi

# Subject GitHub puts in the token: <sub_claim_prefix>:environment:azure.
if [[ -n "${OIDC_SUBJECT:-}" ]]; then
  subject="$OIDC_SUBJECT"
else
  prefix=""
  if $have_gh; then
    prefix="$(gh api "repos/${repo}/actions/oidc/customization/sub" --jq '.sub_claim_prefix // empty' 2>/dev/null || true)"
  fi
  subject="${prefix:-repo:${repo}}:environment:${env_name}"
fi
echo "OIDC subject: $subject"

az account set --subscription "$subscription_id"
tenant_id="$(az account show --query tenantId -o tsv)"

# 1. Resource group + providers
az group create --name "$rg" --location "$location" --tags app=qa-agent-team managedBy=bicep -o none
rg_id="$(az group show --name "$rg" --query id -o tsv)"
echo "Resource group: $rg ($location)"
for ns in Microsoft.Compute Microsoft.Network Microsoft.KeyVault Microsoft.CognitiveServices Microsoft.Consumption; do
  az provider register --namespace "$ns" -o none
done

# 2. App registration + service principal
app_id="$(az ad app list --display-name "$app_name" --query "[0].appId" -o tsv)"
if [[ -z "$app_id" ]]; then
  app_id="$(az ad app create --display-name "$app_name" --sign-in-audience AzureADMyOrg --query appId -o tsv)"
  echo "Created app registration $app_name"
fi
sp_id="$(az ad sp list --filter "appId eq '$app_id'" --query "[0].id" -o tsv)"
[[ -n "$sp_id" ]] || sp_id="$(az ad sp create --id "$app_id" --query id -o tsv)"

# 3. Federated credential
fic_name="github-environment-${env_name}"
fic_params="$(cat <<EOF
{
  "name": "$fic_name",
  "issuer": "https://token.actions.githubusercontent.com",
  "subject": "$subject",
  "description": "GitHub Actions jobs in the $env_name environment",
  "audiences": ["api://AzureADTokenExchange"]
}
EOF
)"
existing_subject="$(az ad app federated-credential list --id "$app_id" --query "[?name=='$fic_name'].subject | [0]" -o tsv)"
if [[ -z "$existing_subject" ]]; then
  az ad app federated-credential create --id "$app_id" --parameters "$fic_params" -o none
  echo "Added federated credential for $subject"
elif [[ "$existing_subject" != "$subject" ]]; then
  az ad app federated-credential update --id "$app_id" --federated-credential-id "$fic_name" \
    --parameters "$fic_params" -o none
  echo "Corrected federated credential subject: $existing_subject -> $subject"
fi

# 4. Role assignments (resource group only)
assign() { # role, [condition]
  local role="$1" condition="${2:-}"
  if [[ -n "$(az role assignment list --assignee "$sp_id" --scope "$rg_id" --role "$role" --query "[0].id" -o tsv)" ]]; then
    echo "Role '$role' already assigned"
    return
  fi
  local args=(--assignee-object-id "$sp_id" --assignee-principal-type ServicePrincipal --role "$role" --scope "$rg_id")
  [[ -n "$condition" ]] && args+=(--condition "$condition" --condition-version 2.0)
  for attempt in 1 2 3 4 5; do  # new service principals take a moment to replicate
    if az role assignment create "${args[@]}" -o none; then
      echo "Assigned '$role'"
      return
    fi
    echo "Retrying role assignment ($attempt)..."
    sleep 15
  done
  echo "Failed to assign $role" >&2
  exit 1
}
kv_secrets_user="4633458b-17de-408a-b874-0445c86b69e6"
kv_secrets_officer="b86a8fe4-44ce-4948-aee5-eccb2c155cd7"
allowed="{${kv_secrets_user}, ${kv_secrets_officer}}"
rbac_condition="((!(ActionMatches{'Microsoft.Authorization/roleAssignments/write'})) OR (@Request[Microsoft.Authorization/roleAssignments:RoleDefinitionId] ForAnyOfAnyValues:GuidEquals ${allowed})) AND ((!(ActionMatches{'Microsoft.Authorization/roleAssignments/delete'})) OR (@Resource[Microsoft.Authorization/roleAssignments:RoleDefinitionId] ForAnyOfAnyValues:GuidEquals ${allowed}))"
assign "Contributor"
assign "Role Based Access Control Administrator" "$rbac_condition"

# The person running this script manages the app's secrets in Key Vault.
operator_oid="$(az ad signed-in-user show --query id -o tsv 2>/dev/null || true)"

# 5. GitHub Environment + variables
vars=(
  "AZURE_CLIENT_ID=${app_id}"
  "AZURE_TENANT_ID=${tenant_id}"
  "AZURE_SUBSCRIPTION_ID=${subscription_id}"
  "AZURE_RESOURCE_GROUP=${rg}"
  "AZURE_LOCATION=${location}"
  "AZURE_DNS_LABEL=${dns_label}"
  "AZURE_VM_NAME=vm-qateam"
  "APP_URL=https://${dns_label}.${location}.cloudapp.azure.com"
  "OPERATOR_OBJECT_IDS=${operator_oid}"
)

if $have_gh; then
  reviewer_id="$(gh api user --jq .id)"
  gh api -X PUT "repos/${repo}/environments/${env_name}" --input - -o /dev/null <<EOF
{"reviewers": [{"type": "User", "id": ${reviewer_id}}],
 "deployment_branch_policy": {"protected_branches": false, "custom_branch_policies": true}}
EOF
  gh api -X POST "repos/${repo}/environments/${env_name}/deployment-branch-policies" \
    -f name="$branch" -f type=branch -o /dev/null 2>/dev/null || true  # exists on re-runs
  echo "GitHub Environment '${env_name}': you approve every job; only '${branch}' may deploy"
  for kv in "${vars[@]}"; do
    gh variable set "${kv%%=*}" --env "$env_name" -R "$repo" --body "${kv#*=}"
  done
  echo "Set GitHub Environment variables for '${env_name}'"
  if [[ -z "$(gh variable list --env "$env_name" -R "$repo" --json name --jq '.[] | select(.name=="ALERT_EMAIL") | .name')" ]]; then
    read -r -p "E-mail for budget alerts (blank = no budget): " alert_email
    [[ -n "$alert_email" ]] && gh variable set ALERT_EMAIL --env "$env_name" -R "$repo" --body "$alert_email"
  fi
else
  echo
  echo "=== Create the GitHub Environment '${env_name}' (Settings → Environments), add yourself as"
  echo "=== required reviewer, allow only branch '${branch}', and set these variables:"
  printf '%s\n' "${vars[@]}"
fi

cat <<EOF

Next (docs/azure-deployment.md):
  1. Actions → "Azure infra" → Run workflow on '${branch}': action what-if, then deploy.
  2. Actions → "Azure deploy" → Run workflow: builds the image and starts the app.
  3. infra/azure/scripts/set-secret.sh for the Voyage key and your app's tokens.
EOF
