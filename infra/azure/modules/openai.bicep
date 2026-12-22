// ---------------------------------------------------------------------------
// Azure OpenAI account + model deployments for the QA team's agents.
// The API key goes straight into Key Vault under the name the VM turns into
// OAPW_SECRET__OAPW_LLM__AZURE_OPENAI (the app's provider key); it never leaves Azure.
// Each deployment's tokens-per-minute capacity is its spend brake: 30 = 30K TPM.
// ---------------------------------------------------------------------------

@description('Region for the Azure OpenAI account (the models must be offered there).')
param location string

@description('Tags applied to every resource.')
param tags object

@description('Globally unique account name; also used as the custom subdomain.')
param name string

@description('Model deployments, created one at a time. Each: name, model, version, sku, capacityK (thousands of tokens per minute).')
param deployments {
  name: string
  model: string
  version: string
  sku: ('GlobalStandard' | 'Standard' | 'DataZoneStandard')
  @minValue(1)
  capacityK: int
}[]

@description('Key Vault that receives the API key.')
param keyVaultName string

resource account 'Microsoft.CognitiveServices/accounts@2025-06-01' = {
  name: name
  location: location
  tags: tags
  kind: 'OpenAI'
  sku: { name: 'S0' }
  properties: {
    customSubDomainName: name
    publicNetworkAccess: 'Enabled'
    disableLocalAuth: false
  }
}

// Deployments on one account cannot be created in parallel.
@batchSize(1)
resource modelDeployments 'Microsoft.CognitiveServices/accounts/deployments@2025-06-01' = [
  for d in deployments: {
    parent: account
    name: d.name
    sku: {
      name: d.sku
      capacity: d.capacityK
    }
    properties: {
      model: {
        format: 'OpenAI'
        name: d.model
        version: d.version
      }
      versionUpgradeOption: 'OnceNewDefaultVersionAvailable'
      raiPolicyName: 'Microsoft.DefaultV2'
    }
  }
]

resource vault 'Microsoft.KeyVault/vaults@2025-05-01' existing = {
  name: keyVaultName
}

resource apiKeySecret 'Microsoft.KeyVault/vaults/secrets@2025-05-01' = {
  parent: vault
  name: 'oapw-secret--oapw-llm--azure-openai'
  properties: {
    value: account.listKeys().key1
    contentType: 'text/plain'
  }
}

output endpoint string = account.properties.endpoint
output deploymentNames string[] = [for (d, i) in deployments: modelDeployments[i].name]
