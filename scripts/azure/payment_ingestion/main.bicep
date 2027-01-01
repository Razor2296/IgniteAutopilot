targetScope = 'resourceGroup'

@description('Azure region for event-driven payment ingestion.')
param location string = resourceGroup().location
@description('Globally unique Storage account name.')
param storageAccountName string
@description('Globally unique Linux Function App name.')
param functionAppName string
@description('UTC NCRONTAB generated from AUTOPILOT_RECONCILE_TIMES by recovery_schedule.py.')
@minLength(1)
param recoverySchedule string
@description('Name of the existing Key Vault containing runtime secrets.')
param keyVaultName string = 'kvigniteautopilot'
@description('Existing Application Insights component in this resource group.')
param appInsightsName string = 'appi-ignite-autopilot'
@description('API Management base URL for Ignite extraction and job polling.')
param igniteApiUrl string = 'https://ignite-autopilot-apim.azure-api.net/ignite'
@description('Principal ID of the existing Autopilot cloud identity that uploads validated email attachments.')
param autopilotUploaderPrincipalId string
@description('Container for validated Gmail attachments.')
param rawContainerName string = 'raw-documents'
@description('Private staging container for files explicitly attached to MCP agent runs.')
param mcpUploadContainerName string = 'mcp-staging'
@description('Container for Event Grid delivery dead letters.')
param deadLetterContainerName string = 'eventgrid-dead-letter'
@description('Bounded scale limit for cost and Neon capacity.')
param maximumInstanceCount int = 5

var functionPlanName = '${functionAppName}-flex'
var deploymentContainerName = 'function-deployments'
var keyVaultUri = keyVault.properties.vaultUri
var roleStorageBlobDataOwner = 'b7e6dc6d-f1e8-4753-8033-0f276bb0955b'
var roleStorageBlobDataContributor = 'ba92f5b4-2d11-453d-a403-e96b0029c9fe'
var roleStorageQueueDataContributor = '974c5e8b-45b9-4653-ba55-5f855dd0fb88'
var roleStorageTableDataContributor = '0a9a7e1f-b9d0-4cc4-a60d-0319b160aaa3'
var roleKeyVaultSecretsUser = '4633458b-17de-408a-b874-0445c86b69e6'

resource keyVault 'Microsoft.KeyVault/vaults@2023-07-01' existing = {
  name: keyVaultName
}

resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' = {
  name: storageAccountName
  location: location
  sku: { name: 'Standard_LRS' }
  kind: 'StorageV2'
  properties: {
    accessTier: 'Hot'
    allowBlobPublicAccess: false
    allowSharedKeyAccess: false
    minimumTlsVersion: 'TLS1_2'
    supportsHttpsTrafficOnly: true
  }
}

resource blobService 'Microsoft.Storage/storageAccounts/blobServices@2023-05-01' = {
  parent: storage
  name: 'default'
}

resource rawContainer 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = {
  parent: blobService
  name: rawContainerName
  properties: { publicAccess: 'None' }
}

resource mcpUploadContainer 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = {
  parent: blobService
  name: mcpUploadContainerName
  properties: { publicAccess: 'None' }
}

resource deadLetterContainer 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = {
  parent: blobService
  name: deadLetterContainerName
  properties: { publicAccess: 'None' }
}

resource deploymentContainer 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = {
  parent: blobService
  name: deploymentContainerName
  properties: { publicAccess: 'None' }
}

resource appInsights 'Microsoft.Insights/components@2020-02-02' existing = {
  name: appInsightsName
}

resource plan 'Microsoft.Web/serverfarms@2024-04-01' = {
  name: functionPlanName
  location: location
  kind: 'functionapp'
  sku: { name: 'FC1', tier: 'FlexConsumption' }
  properties: { reserved: true }
}

resource functionApp 'Microsoft.Web/sites@2024-04-01' = {
  name: functionAppName
  location: location
  kind: 'functionapp,linux'
  identity: { type: 'SystemAssigned' }
  properties: {
    serverFarmId: plan.id
    httpsOnly: true
    functionAppConfig: {
      deployment: {
        storage: {
          type: 'blobContainer'
          value: '${storage.properties.primaryEndpoints.blob}${deploymentContainerName}'
          authentication: { type: 'SystemAssignedIdentity' }
        }
      }
      runtime: { name: 'python', version: '3.11' }
      scaleAndConcurrency: {
        maximumInstanceCount: maximumInstanceCount
        instanceMemoryMB: 2048
      }
    }
    siteConfig: {
      appSettings: [
        { name: 'AzureWebJobsStorage__accountName', value: storage.name }
        { name: 'AzureWebJobsStorage__credential', value: 'managedidentity' }
        { name: 'APPLICATIONINSIGHTS_CONNECTION_STRING', value: appInsights.properties.ConnectionString }
        { name: 'AUTOPILOT_DATABASE_URL', value: '@Microsoft.KeyVault(SecretUri=${keyVaultUri}secrets/AUTOPILOT-DATABASE-URL)' }
        { name: 'IGNITE_API_KEY', value: '@Microsoft.KeyVault(SecretUri=${keyVaultUri}secrets/IGNITE-API-KEY)' }
        { name: 'AUTOPILOT_APIM_IGNITE_KEY', value: '@Microsoft.KeyVault(SecretUri=${keyVaultUri}secrets/AUTOPILOT-APIM-IGNITE-KEY)' }
        { name: 'IGNITE_API_URL', value: igniteApiUrl }
        { name: 'AUTOPILOT_BLOB_ACCOUNT_URL', value: storage.properties.primaryEndpoints.blob }
        { name: 'AUTOPILOT_BLOB_RESOURCE_ID', value: storage.id }
        { name: 'AUTOPILOT_EVENTGRID_TOPIC_RESOURCE_ID', value: systemTopic.id }
        { name: 'AUTOPILOT_FUNCTION_RESOURCE_ID', value: resourceId('Microsoft.Web/sites', functionAppName) }
        { name: 'AUTOPILOT_APPINSIGHTS_RESOURCE_ID', value: appInsights.id }
        { name: 'AUTOPILOT_AZURE_REGION', value: location }
        { name: 'AUTOPILOT_BLOB_RAW_CONTAINER', value: rawContainerName }
        { name: 'AUTOPILOT_FUNCTION_MAX_DOCUMENT_BYTES', value: '26214400' }
        { name: 'AUTOPILOT_FUNCTION_RETRY_AFTER_SECONDS', value: '300' }
        { name: 'AUTOPILOT_FUNCTION_RECOVERY_SCHEDULE', value: recoverySchedule }
        { name: 'AUTOPILOT_FUNCTION_RECOVERY_MAX_ATTEMPTS', value: '5' }
      ]
    }
  }
  dependsOn: [deploymentContainer]
}

resource functionKeyVaultRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(keyVault.id, functionApp.id, roleKeyVaultSecretsUser)
  scope: keyVault
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roleKeyVaultSecretsUser)
    principalId: functionApp.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

resource uploaderBlobRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(rawContainer.id, autopilotUploaderPrincipalId, roleStorageBlobDataContributor)
  scope: rawContainer
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roleStorageBlobDataContributor)
    principalId: autopilotUploaderPrincipalId
    principalType: 'ServicePrincipal'
  }
}

resource mcpUploadBlobRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(mcpUploadContainer.id, autopilotUploaderPrincipalId, roleStorageBlobDataContributor)
  scope: mcpUploadContainer
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roleStorageBlobDataContributor)
    principalId: autopilotUploaderPrincipalId
    principalType: 'ServicePrincipal'
  }
}

resource blobDataRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(rawContainer.id, functionApp.id, roleStorageBlobDataContributor)
  scope: rawContainer
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roleStorageBlobDataContributor)
    principalId: functionApp.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

resource hostBlobRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(storage.id, functionApp.id, roleStorageBlobDataOwner)
  scope: storage
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roleStorageBlobDataOwner)
    principalId: functionApp.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

resource hostQueueRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(storage.id, functionApp.id, roleStorageQueueDataContributor)
  scope: storage
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roleStorageQueueDataContributor)
    principalId: functionApp.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

resource hostTableRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(storage.id, functionApp.id, roleStorageTableDataContributor)
  scope: storage
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roleStorageTableDataContributor)
    principalId: functionApp.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

resource systemTopic 'Microsoft.EventGrid/systemTopics@2022-06-15' = {
  name: '${functionAppName}-storage-topic'
  location: location
  identity: { type: 'SystemAssigned' }
  properties: { source: storage.id, topicType: 'Microsoft.Storage.StorageAccounts' }
}

resource eventGridDeadLetterRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(storage.id, systemTopic.id, roleStorageBlobDataContributor)
  scope: storage
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roleStorageBlobDataContributor)
    principalId: systemTopic.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

output storageAccountUrl string = storage.properties.primaryEndpoints.blob
output rawContainer string = rawContainerName
output functionName string = functionApp.name
output functionPlanSku string = plan.sku.name
output functionInstanceMemoryMB int = 2048
output eventGridTopicId string = systemTopic.id
