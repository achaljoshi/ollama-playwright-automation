// QA Agent Team on Azure — the one parameter file. No secrets, names of your projects,
// subscription or tenant IDs here: the "Azure infra" workflow supplies them from its
// GitHub Environment ("azure") as environment variables, read with readEnvironmentVariable().
//
//   AZURE_DNS_LABEL       DNS label: https://<label>.<region>.cloudapp.azure.com
//   AZURE_LOCATION        region (default uksouth)
//   IMAGE                 set by the workflow: ghcr.io/<owner>/<repo>:latest
//   ADMIN_SSH_PUBLIC_KEY  set by the workflow: a throwaway key (private half discarded)
//   DEPLOYER_OID          set by the workflow: the deploy identity's object ID
//   OPERATOR_OBJECT_IDS_JSON  set by the workflow from OPERATOR_OBJECT_IDS (comma-separated
//                         Entra object IDs of people who manage secrets)
//   ALERT_EMAIL           budget alerts (blank = no budget)
using 'main.bicep'

param location = readEnvironmentVariable('AZURE_LOCATION', 'uksouth')
param namePrefix = 'qateam'
param dnsLabel = readEnvironmentVariable('AZURE_DNS_LABEL')
param image = readEnvironmentVariable('IMAGE')
param adminSshPublicKey = readEnvironmentVariable('ADMIN_SSH_PUBLIC_KEY')
param deployerPrincipalId = readEnvironmentVariable('DEPLOYER_OID')
param operatorPrincipalIds = json(readEnvironmentVariable('OPERATOR_OBJECT_IDS_JSON', '[]'))

// Free tier: 750 hours/month of one B1s, B2ats v2 or B2pts v2 VM on a free account, plus
// a 64 GiB P6 SSD. 1 GiB of memory: tests run one browser at a time, helped by swap.
// If runs are too slow, 'Standard_B2s' (2 vCPU, 4 GiB) is the first paid size.
param vmSize = 'Standard_B2ats_v2'
param osDiskSizeGB = 64
param swapGB = 4
param appMemory = '3g'

// Azure OpenAI is pay per use (no free tier). Check what the region offers first:
//   az cognitiveservices model list -l <region> --query "[].{model:model.name, version:model.version}" -o table
// capacityK (thousands of tokens per minute) is the spend brake.
param openAiLocation = readEnvironmentVariable('AZURE_LOCATION', 'uksouth')
param openAiDeployments = [
  { name: 'strong', model: 'gpt-6-sol', version: '2026-09-22', sku: 'GlobalStandard', capacityK: 30 }
  { name: 'fast', model: 'gpt-6-luna', version: '2026-09-22', sku: 'GlobalStandard', capacityK: 30 }
]

// Budget in the subscription's billing currency; alerts at 50 %, 100 % and forecast 100 %.
param monthlyBudget = 10
param budgetStartDate = '2027-01-01'
param alertEmail = readEnvironmentVariable('ALERT_EMAIL', '')
