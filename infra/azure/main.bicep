// ---------------------------------------------------------------------------
// QA Agent Team on Azure: one small Linux VM (free-tier size by default) running the
// app in Docker behind a Caddy HTTPS proxy, Key Vault for every secret, Azure OpenAI
// for the agents, and a cost budget. Deployed into one resource group by the
// "Azure infra" workflow; see docs/azure-deployment.md.
//
//   Internet ──443/80──► Public IP (<dnsLabel>.<region>.cloudapp.azure.com)
//                          └─ VM ─ Caddy (Let's Encrypt) ─► app container (login required)
//                                    │ managed identity          │ data: /srv/oapw (VM disk)
//                                    ▼                           ▼
//                                Key Vault ──secrets──► env   Azure OpenAI, Voyage, app under test
//
// No SSH port is opened: administration goes through az vm run-command.
// ---------------------------------------------------------------------------

targetScope = 'resourceGroup'

@description('Region for every resource except Azure OpenAI.')
param location string = resourceGroup().location

@description('Short name used in resource names (lowercase letters and digits).')
@minLength(3)
@maxLength(12)
param namePrefix string = 'qateam'

@description('DNS label of the public IP: the app is at https://<dnsLabel>.<location>.cloudapp.azure.com.')
@minLength(3)
@maxLength(60)
param dnsLabel string

@description('VM size. Free-tier sizes (750 h/month on a free account): Standard_B1s, Standard_B2ats_v2 (x64), Standard_B2pts_v2 (Arm, needs an arm64 image). All have 1 GiB of memory; Standard_B2s (4 GiB) is the first paid step up.')
param vmSize string = 'Standard_B2ats_v2'

@description('OS disk size in GiB. 64 GiB Premium SSD (P6) is in the free account allowance.')
param osDiskSizeGB int = 64

@description('Swap file size in GiB (the free sizes have 1 GiB of memory).')
@minValue(0)
param swapGB int = 4

@description('Memory limit for the app container (RAM + swap beyond it).')
param appMemory string = '3g'

@description('Container image to start until the first deploy sets one, e.g. ghcr.io/<owner>/<repo>:latest.')
param image string

@description('SSH public key for the admin user. The workflow passes a throwaway key whose private half is discarded: nobody can sign in over SSH.')
@secure()
param adminSshPublicKey string

@description('Object ID of the deploy identity (GitHub Actions service principal).')
param deployerPrincipalId string

@description('Object IDs of people who may read and write the app secrets in Key Vault.')
param operatorPrincipalIds string[] = []

@description('Region for Azure OpenAI (the models must be offered there).')
param openAiLocation string = location

@description('Azure OpenAI deployments. The app uses the deployment named "strong" for design, review and code, and "fast" for quick steps.')
param openAiDeployments {
  name: string
  model: string
  version: string
  sku: ('GlobalStandard' | 'Standard' | 'DataZoneStandard')
  capacityK: int
}[]

@description('Monthly budget in the billing currency (0 = no budget).')
param monthlyBudget int = 10

@description('First day of the first budget month (yyyy-MM-01). Cannot change once created.')
param budgetStartDate string = ''

@description('E-mail that receives budget alerts (blank = no budget).')
param alertEmail string = ''

@description('Tags applied to every resource.')
param tags object = {
  app: 'qa-agent-team'
  managedBy: 'bicep'
}

var suffix = substring(uniqueString(resourceGroup().id), 0, 5)
var vmName = 'vm-${namePrefix}'
var keyVaultName = 'kv-${namePrefix}-${suffix}'
var openAiName = 'oai-${namePrefix}-${suffix}'
var fqdn = '${dnsLabel}.${location}.cloudapp.azure.com'
var isArm = contains(toLower(vmSize), 'pts') || contains(toLower(vmSize), 'ps_')

// ── Network ──────────────────────────────────────────────────────────────────

resource nsg 'Microsoft.Network/networkSecurityGroups@2024-05-01' = {
  name: 'nsg-${namePrefix}'
  location: location
  tags: tags
  properties: {
    securityRules: [
      {
        name: 'allow-https'
        properties: {
          priority: 100
          direction: 'Inbound'
          access: 'Allow'
          protocol: 'Tcp'
          sourceAddressPrefix: 'Internet'
          sourcePortRange: '*'
          destinationAddressPrefix: '*'
          destinationPortRange: '443'
        }
      }
      {
        // Let's Encrypt validates on port 80; Caddy redirects everything else to HTTPS.
        name: 'allow-http-acme'
        properties: {
          priority: 110
          direction: 'Inbound'
          access: 'Allow'
          protocol: 'Tcp'
          sourceAddressPrefix: 'Internet'
          sourcePortRange: '*'
          destinationAddressPrefix: '*'
          destinationPortRange: '80'
        }
      }
    ]
  }
}

resource vnet 'Microsoft.Network/virtualNetworks@2024-05-01' = {
  name: 'vnet-${namePrefix}'
  location: location
  tags: tags
  properties: {
    addressSpace: { addressPrefixes: ['10.60.0.0/24'] }
    subnets: [
      {
        name: 'vm'
        properties: {
          addressPrefix: '10.60.0.0/26'
          networkSecurityGroup: { id: nsg.id }
        }
      }
    ]
  }
}

resource publicIp 'Microsoft.Network/publicIPAddresses@2024-05-01' = {
  name: 'pip-${namePrefix}'
  location: location
  tags: tags
  sku: { name: 'Standard' }
  properties: {
    publicIPAllocationMethod: 'Static'
    dnsSettings: { domainNameLabel: dnsLabel }
  }
}

resource nic 'Microsoft.Network/networkInterfaces@2024-05-01' = {
  name: 'nic-${namePrefix}'
  location: location
  tags: tags
  properties: {
    ipConfigurations: [
      {
        name: 'ipconfig1'
        properties: {
          subnet: { id: vnet.properties.subnets[0].id }
          privateIPAllocationMethod: 'Dynamic'
          publicIPAddress: { id: publicIp.id }
        }
      }
    ]
  }
}

// ── Key Vault ────────────────────────────────────────────────────────────────

resource vault 'Microsoft.KeyVault/vaults@2025-05-01' = {
  name: keyVaultName
  location: location
  tags: tags
  properties: {
    tenantId: subscription().tenantId
    sku: { family: 'A', name: 'standard' }
    enableRbacAuthorization: true
    enableSoftDelete: true
    softDeleteRetentionInDays: 7
    publicNetworkAccess: 'Enabled'
  }
}

// ── Azure OpenAI (writes its key into Key Vault) ─────────────────────────────

module openAi 'modules/openai.bicep' = {
  name: 'openai'
  params: {
    location: openAiLocation
    tags: tags
    name: openAiName
    deployments: openAiDeployments
    keyVaultName: vault.name
  }
}

// ── VM ───────────────────────────────────────────────────────────────────────

resource vm 'Microsoft.Compute/virtualMachines@2024-07-01' = {
  name: vmName
  location: location
  tags: tags
  identity: { type: 'SystemAssigned' }
  properties: {
    hardwareProfile: { vmSize: vmSize }
    osProfile: {
      computerName: vmName
      adminUsername: 'azureuser'
      linuxConfiguration: {
        disablePasswordAuthentication: true
        ssh: {
          publicKeys: [
            {
              path: '/home/azureuser/.ssh/authorized_keys'
              keyData: adminSshPublicKey
            }
          ]
        }
        patchSettings: {
          patchMode: 'AutomaticByPlatform'
          assessmentMode: 'AutomaticByPlatform'
        }
      }
    }
    storageProfile: {
      imageReference: {
        publisher: 'Canonical'
        offer: 'ubuntu-24_04-lts'
        sku: isArm ? 'server-arm64' : 'server'
        version: 'latest'
      }
      osDisk: {
        name: 'osdisk-${namePrefix}'
        createOption: 'FromImage'
        diskSizeGB: osDiskSizeGB
        managedDisk: { storageAccountType: 'Premium_LRS' }
        deleteOption: 'Delete'
      }
    }
    networkProfile: {
      networkInterfaces: [{ id: nic.id }]
    }
    // Trusted launch is not offered on Arm sizes.
    securityProfile: isArm
      ? null
      : {
          securityType: 'TrustedLaunch'
          uefiSettings: { secureBootEnabled: true, vTpmEnabled: true }
        }
    diagnosticsProfile: {
      bootDiagnostics: { enabled: true } // managed storage, no extra account
    }
  }
}

// ── Roles: the VM reads secrets; operators and the deploy identity manage them ─

var secretsUser = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '4633458b-17de-408a-b874-0445c86b69e6')
var secretsOfficer = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', 'b86a8fe4-44ce-4948-aee5-eccb2c155cd7')

resource vmReadsSecrets 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: vault
  name: guid(vault.id, vm.id, secretsUser)
  properties: {
    roleDefinitionId: secretsUser
    principalId: vm.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

resource deployerManagesSecrets 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: vault
  name: guid(vault.id, deployerPrincipalId, secretsOfficer)
  properties: {
    roleDefinitionId: secretsOfficer
    principalId: deployerPrincipalId
    principalType: 'ServicePrincipal'
  }
}

resource operatorsManageSecrets 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for oid in operatorPrincipalIds: {
    scope: vault
    name: guid(vault.id, oid, secretsOfficer)
    properties: {
      roleDefinitionId: secretsOfficer
      principalId: oid
      principalType: 'User'
    }
  }
]

// ── VM setup (managed run command: re-runs when the script or settings change) ─

var hostEnv = 'KEY_VAULT_NAME=${keyVaultName}\nOAPW_FQDN=${fqdn}\nIMAGE=${image}\nAPP_MEMORY=${appMemory}\n'
var appEnv = join([
  'OAPW_HOME=/data/oapw'
  'OAPW_WEB_HOST=0.0.0.0'
  'OAPW_WEB_EXTRA_HOSTS=${fqdn}'
  'OAPW_WEB_AUTH=1'
  'OAPW_WEB_COOKIE_SECURE=1'
  'OAPW_SECRET_BACKEND=env+file'
  'OAPW_DISABLE_LLM_ASSERT_CACHE=1'
  'ANONYMIZED_TELEMETRY=False'
  ''
], '\n')
var settingsSeed = string({
  provider: 'azure_openai'
  embeddings: 'voyage'
  rag: { rerank: true }
  providers: {
    azure_openai: {
      endpoint: openAi.outputs.endpoint
      api_version: ''
      models: { strong: 'strong', code: 'strong', fast: 'fast' }
    }
  }
})

var setupScript = reduce(
  [
    { key: '__SWAP_GB__', value: string(swapGB) }
    { key: '__HOST_ENV__', value: base64(hostEnv) }
    { key: '__APP_ENV__', value: base64(appEnv) }
    { key: '__SETTINGS__', value: base64(settingsSeed) }
    { key: '__SECRETS_SH__', value: base64(loadTextContent('vm/oapw-secrets.sh')) }
    { key: '__UP_SH__', value: base64(loadTextContent('vm/oapw-up.sh')) }
    { key: '__DEPLOY_SH__', value: base64(loadTextContent('vm/oapw-deploy.sh')) }
    { key: '__CADDYFILE__', value: base64(loadTextContent('vm/Caddyfile')) }
    { key: '__SERVICE__', value: base64(loadTextContent('vm/oapw.service')) }
  ],
  loadTextContent('vm/setup.sh'),
  (script, item) => replace(script, item.key, item.value)
)

resource setup 'Microsoft.Compute/virtualMachines/runCommands@2024-07-01' = {
  parent: vm
  name: 'oapw-setup'
  location: location
  tags: tags
  properties: {
    source: { script: setupScript }
    asyncExecution: false
    timeoutInSeconds: 3600
    treatFailureAsDeploymentFailure: true
  }
  dependsOn: [vmReadsSecrets]
}

// ── Budget ───────────────────────────────────────────────────────────────────

module budget 'modules/budget.bicep' = if (monthlyBudget > 0 && !empty(alertEmail) && !empty(budgetStartDate)) {
  name: 'budget'
  params: {
    name: 'budget-${namePrefix}'
    amount: monthlyBudget
    startDate: budgetStartDate
    contactEmails: [alertEmail]
  }
}

output appUrl string = 'https://${fqdn}'
output vmName string = vm.name
output keyVaultName string = vault.name
output openAiEndpoint string = openAi.outputs.endpoint
