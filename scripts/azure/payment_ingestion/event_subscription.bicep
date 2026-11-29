targetScope = 'resourceGroup'

@description('Storage account name created by main.bicep.')
param storageAccountName string
@description('Function App name created by main.bicep and published with the Event Grid trigger.')
param functionAppName string
@description('Raw Blob container created by main.bicep.')
param rawContainerName string = 'raw-documents'
@description('Dead-letter container created by main.bicep.')
param deadLetterContainerName string = 'eventgrid-dead-letter'

resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' existing = {
  name: storageAccountName
}

resource systemTopic 'Microsoft.EventGrid/systemTopics@2022-06-15' existing = {
  name: '${functionAppName}-storage-topic'
}

resource functionApp 'Microsoft.Web/sites@2024-04-01' existing = {
  name: functionAppName
}

resource eventSubscription 'Microsoft.EventGrid/systemTopics/eventSubscriptions@2022-06-15' = {
  parent: systemTopic
  name: '${functionAppName}-blob-created'
  properties: {
    destination: {
      endpointType: 'AzureFunction'
      properties: {
        resourceId: '${functionApp.id}/functions/process_blob_created'
        maxEventsPerBatch: 1
        preferredBatchSizeInKilobytes: 64
      }
    }
    filter: {
      includedEventTypes: [ 'Microsoft.Storage.BlobCreated' ]
      subjectBeginsWith: '/blobServices/default/containers/${rawContainerName}/'
      isSubjectCaseSensitive: true
    }
    retryPolicy: { maxDeliveryAttempts: 20, eventTimeToLiveInMinutes: 1440 }
    deadLetterWithResourceIdentity: {
      identity: { type: 'SystemAssigned' }
      deadLetterDestination: {
        endpointType: 'StorageBlob'
        properties: { resourceId: storage.id, blobContainerName: deadLetterContainerName }
      }
    }
  }
}

output eventSubscriptionId string = eventSubscription.id
