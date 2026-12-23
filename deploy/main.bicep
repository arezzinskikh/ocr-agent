// Minimum-cost Azure deployment of the OCR product trial.
//
//   core    Container App (scale 0..N): website + trial API + OCR worker + Redis, all in ONE replica.
//   ollama  Container App on a serverless T4 GPU (scale to zero, per-second billing); models live on an Azure Files share.
//   ACR (Basic), Log Analytics (daily cap), Storage (file share), budget alert.
//
// Nothing here runs when nobody uses the site, except the small fixed items (ACR, storage, logs).
// Deploy in two steps (the pipeline does it): deployApps=false creates the registry, then images are built, then deployApps=true.
targetScope = 'resourceGroup'

@description('Region. Must offer serverless T4 GPUs: swedencentral, westus3, eastus, australiaeast, francecentral, ...')
param location string = 'swedencentral'

@description('Short lowercase prefix for resource names (letters/digits).')
@minLength(3)
@maxLength(12)
param prefix string = 'ocrdemo'

@description('false = infrastructure only (before the images exist).')
param deployApps bool = true

@description('Image tag (git SHA) for the core and ollama images.')
param imageTag string = 'latest'

@description('Vision/extraction model pulled into the share on first start.')
param model string = 'qwen3.5:4b'

@description('Trial limits (0 = unlimited). Every analysis costs GPU seconds: keep these low on a small budget.')
param demoPerIpHour int = 6
param demoDailyCap int = 60

@description('Monthly budget in USD and the e-mail addresses to warn at 50/80/100%.')
param budgetAmount int = 50
param budgetContacts array = []
param budgetStart string = utcNow('yyyy-MM-01')

@description('Keep one core replica warm (costs about one small container 24/7). 0 = scale to zero.')
@minValue(0)
@maxValue(1)
param coreMinReplicas int = 0

var uniq = uniqueString(resourceGroup().id)
var acrName = '${prefix}${uniq}'
var storageName = take('${prefix}${uniq}', 24)
var envName = '${prefix}-env'
var gpuProfile = 'gpu-t4'
var tags = { app: 'ocr-demo', managedBy: 'bicep' }

resource logs 'Microsoft.OperationalInsights/workspaces@2023-09-01' = {
  name: '${prefix}-logs'
  location: location
  tags: tags
  properties: {
    sku: { name: 'PerGB2018' }
    retentionInDays: 30
    workspaceCapping: { dailyQuotaGb: 1 }
  }
}

resource acr 'Microsoft.ContainerRegistry/registries@2023-07-01' = {
  name: acrName
  location: location
  tags: tags
  sku: { name: 'Basic' }
  properties: { adminUserEnabled: false }
}

resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: '${prefix}-id'
  location: location
  tags: tags
}

// AcrPull
resource pull 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(acr.id, identity.id, '7f951dda-4ed3-4680-a7ca-43fe172d538d')
  scope: acr
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '7f951dda-4ed3-4680-a7ca-43fe172d538d')
  }
}

resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' = {
  name: storageName
  location: location
  tags: tags
  sku: { name: 'Standard_LRS' }
  kind: 'StorageV2'
  properties: {
    minimumTlsVersion: 'TLS1_2'
    allowBlobPublicAccess: false
    supportsHttpsTrafficOnly: true
    allowSharedKeyAccess: true // Container Apps mounts Azure Files with the account key
  }
}

resource files 'Microsoft.Storage/storageAccounts/fileServices@2023-05-01' = {
  parent: storage
  name: 'default'
}

resource share 'Microsoft.Storage/storageAccounts/fileServices/shares@2023-05-01' = {
  parent: files
  name: 'ollama-models'
  properties: { shareQuota: 20, enabledProtocols: 'SMB' }
}

resource env 'Microsoft.App/managedEnvironments@2024-03-01' = {
  name: envName
  location: location
  tags: tags
  properties: {
    appLogsConfiguration: {
      destination: 'log-analytics'
      logAnalyticsConfiguration: {
        customerId: logs.properties.customerId
        sharedKey: logs.listKeys().primarySharedKey
      }
    }
    workloadProfiles: [
      { name: 'Consumption', workloadProfileType: 'Consumption' }
      { name: gpuProfile, workloadProfileType: 'Consumption-GPU-NC8as-T4' }
    ]
  }
}

resource envStorage 'Microsoft.App/managedEnvironments/storages@2024-03-01' = {
  parent: env
  name: 'ollamamodels'
  properties: {
    azureFile: {
      accountName: storage.name
      accountKey: storage.listKeys().keys[0].value
      shareName: share.name
      accessMode: 'ReadWrite'
    }
  }
}

var registries = [
  { server: acr.properties.loginServer, identity: identity.id }
]
var appIdentity = {
  type: 'UserAssigned'
  userAssignedIdentities: { '${identity.id}': {} }
}

resource ollama 'Microsoft.App/containerApps@2024-03-01' = if (deployApps) {
  name: '${prefix}-ollama'
  location: location
  tags: tags
  identity: appIdentity
  dependsOn: [ pull ]
  properties: {
    managedEnvironmentId: env.id
    workloadProfileName: gpuProfile
    configuration: {
      activeRevisionsMode: 'Single'
      registries: registries
      ingress: { external: false, targetPort: 11434, transport: 'http', allowInsecure: true } // internal only, plain http inside the environment
    }
    template: {
      containers: [
        {
          name: 'ollama'
          image: '${acr.properties.loginServer}/ocr-ollama:${imageTag}'
          resources: { cpu: 8, memory: '56Gi' }
          env: [
            { name: 'OLLAMA_PRELOAD', value: model }
          ]
          volumeMounts: [ { volumeName: 'models', mountPath: '/models' } ]
          probes: [
            { type: 'Startup', httpGet: { path: '/api/version', port: 11434 }, initialDelaySeconds: 5, periodSeconds: 5, failureThreshold: 120 }
          ]
        }
      ]
      volumes: [ { name: 'models', storageType: 'AzureFile', storageName: envStorage.name } ]
      scale: {
        minReplicas: 0
        maxReplicas: 1
        rules: [ { name: 'http', http: { metadata: { concurrentRequests: '4' } } } ]
      }
    }
  }
}

var demoEnv = [
  { name: 'DEMO_ENABLED', value: '1' }
  { name: 'DEMO_MODE', value: 'balanced' }
  { name: 'DEMO_MODEL', value: model }
  { name: 'EXTRACT_MODEL', value: model }
  { name: 'DEMO_PER_IP_HOUR', value: string(demoPerIpHour) }
  { name: 'DEMO_DAILY_CAP', value: string(demoDailyCap) }
  { name: 'DEMO_JOB_TIMEOUT', value: '200' } // GPU cold start fits inside; the ingress allows 240s
  { name: 'TRUST_PROXY', value: '1' }
  { name: 'SITE_DIR', value: '/app/site/dist' }
  { name: 'EDGE_ONLY_DEMO', value: '1' }
  { name: 'OLLAMA_HOST', value: 'http://${prefix}-ollama' }
  { name: 'OLLAMA_MAX_CONCURRENCY', value: '2' }
  { name: 'REDIS_URL', value: 'redis://localhost:6379/0' }
  { name: 'OCR_DB_PATH', value: '/tmp/app.db' }
  { name: 'OCR_UPLOADS_DIR', value: '/tmp/uploads' }
]

resource core 'Microsoft.App/containerApps@2024-03-01' = if (deployApps) {
  name: '${prefix}-core'
  location: location
  tags: tags
  identity: appIdentity
  dependsOn: [ pull ]
  properties: {
    managedEnvironmentId: env.id
    workloadProfileName: 'Consumption'
    configuration: {
      activeRevisionsMode: 'Single'
      registries: registries
      ingress: { external: true, targetPort: 8000, transport: 'auto', allowInsecure: false }
    }
    template: {
      containers: [
        {
          name: 'api'
          image: '${acr.properties.loginServer}/ocr-core:${imageTag}'
          command: [ 'uvicorn', 'api_server:app', '--host', '0.0.0.0', '--port', '8000' ]
          resources: { cpu: json('1.0'), memory: '2Gi' }
          env: demoEnv
          probes: [
            { type: 'Readiness', httpGet: { path: '/healthz', port: 8000 }, periodSeconds: 5 }
            { type: 'Liveness', httpGet: { path: '/healthz', port: 8000 }, periodSeconds: 30, failureThreshold: 3 }
          ]
        }
        {
          name: 'worker'
          image: '${acr.properties.loginServer}/ocr-core:${imageTag}'
          command: [ 'python3', 'worker.py' ]
          resources: { cpu: json('1.5'), memory: '3Gi' }
          env: demoEnv
        }
        {
          name: 'redis'
          image: '${acr.properties.loginServer}/redis:7-alpine'
          command: [ 'redis-server', '--save', '', '--appendonly', 'no', '--maxmemory', '256mb' ]
          resources: { cpu: json('0.25'), memory: '0.5Gi' }
        }
      ]
      scale: {
        minReplicas: coreMinReplicas
        maxReplicas: 2
        rules: [ { name: 'http', http: { metadata: { concurrentRequests: '4' } } } ]
      }
    }
  }
}

resource budget 'Microsoft.Consumption/budgets@2023-05-01' = if (!empty(budgetContacts)) {
  name: '${prefix}-monthly'
  properties: {
    category: 'Cost'
    amount: budgetAmount
    timeGrain: 'Monthly'
    timePeriod: { startDate: budgetStart }
    notifications: {
      at50: { enabled: true, operator: 'GreaterThan', threshold: 50, thresholdType: 'Actual', contactEmails: budgetContacts }
      at80: { enabled: true, operator: 'GreaterThan', threshold: 80, thresholdType: 'Actual', contactEmails: budgetContacts }
      at100: { enabled: true, operator: 'GreaterThan', threshold: 100, thresholdType: 'Forecasted', contactEmails: budgetContacts }
    }
  }
}

output acrName string = acr.name
output acrLoginServer string = acr.properties.loginServer
output siteUrl string = deployApps ? 'https://${core!.properties.configuration.ingress.fqdn}' : ''
