#!/usr/bin/env bash
# One-time setup, run in Azure Cloud Shell (bash) as a user who can create app registrations and assign roles.
#
#   GIT_PROVIDER=github  REPO=my-org/ocr-agent        ./deploy/bootstrap.sh
#   GIT_PROVIDER=gitlab  REPO=my-group/ocr-agent      ./deploy/bootstrap.sh
#
# Creates: resource group, an app registration with a *federated credential* (no secret is ever stored), and the
# smallest roles the pipeline needs on that resource group only. Prints the variables to put in the Git project.
set -euo pipefail

: "${REPO:?set REPO=org/repo (GitHub) or group/project (GitLab)}"
GIT_PROVIDER="${GIT_PROVIDER:-github}"
RG="${RG:-rg-ocr-demo}"
LOCATION="${LOCATION:-swedencentral}"
APP_NAME="${APP_NAME:-ocr-demo-deployer}"
GH_ENV="${GH_ENV:-production}"
GL_REF="${GL_REF:-main}"

SUB_ID="$(az account show --query id -o tsv)"
TENANT_ID="$(az account show --query tenantId -o tsv)"
echo "Subscription $SUB_ID, tenant $TENANT_ID"

for p in Microsoft.App Microsoft.OperationalInsights Microsoft.ContainerRegistry Microsoft.Storage Microsoft.Consumption Microsoft.ManagedIdentity; do
  az provider register --namespace "$p" --wait >/dev/null
done

az group create -n "$RG" -l "$LOCATION" --tags app=ocr-demo >/dev/null
RG_ID="$(az group show -n "$RG" --query id -o tsv)"

APP_ID="$(az ad app list --display-name "$APP_NAME" --query '[0].appId' -o tsv)"
if [ -z "$APP_ID" ]; then APP_ID="$(az ad app create --display-name "$APP_NAME" --query appId -o tsv)"; fi
az ad sp show --id "$APP_ID" >/dev/null 2>&1 || az ad sp create --id "$APP_ID" >/dev/null
OBJ_ID="$(az ad app show --id "$APP_ID" --query id -o tsv)"

case "$GIT_PROVIDER" in
  github) NAME="github-$GH_ENV"; SUBJECT="repo:${REPO}:environment:${GH_ENV}"; ISSUER="https://token.actions.githubusercontent.com" ;;
  gitlab) NAME="gitlab-$GL_REF"; SUBJECT="project_path:${REPO}:ref_type:branch:ref:${GL_REF}"; ISSUER="https://gitlab.com" ;;
  *) echo "GIT_PROVIDER must be github or gitlab"; exit 1 ;;
esac
if ! [ -n "$(az ad app federated-credential list --id "$OBJ_ID" --query "[?name=='$NAME'].name" -o tsv)" ]; then
  az ad app federated-credential create --id "$OBJ_ID" --parameters "{\"name\":\"$NAME\",\"issuer\":\"$ISSUER\",\"subject\":\"$SUBJECT\",\"audiences\":[\"api://AzureADTokenExchange\"]}" >/dev/null
fi

# Contributor on this resource group only, plus the right to grant exactly one role (AcrPull) on it.
az role assignment create --assignee "$APP_ID" --role Contributor --scope "$RG_ID" >/dev/null || true
ACR_PULL=7f951dda-4ed3-4680-a7ca-43fe172d538d
COND="((!(ActionMatches{'Microsoft.Authorization/roleAssignments/write'})) OR (@Request[Microsoft.Authorization/roleAssignments:RoleDefinitionId] ForAnyOfAnyValues:GuidEquals {${ACR_PULL}})) AND ((!(ActionMatches{'Microsoft.Authorization/roleAssignments/delete'})) OR (@Resource[Microsoft.Authorization/roleAssignments:RoleDefinitionId] ForAnyOfAnyValues:GuidEquals {${ACR_PULL}}))"
az role assignment create --assignee "$APP_ID" --role "Role Based Access Control Administrator" --scope "$RG_ID" \
  --condition "$COND" --condition-version 2.0 >/dev/null || true

cat <<EOF

Done. Put these in your Git project (they are identifiers, not secrets):

  AZURE_CLIENT_ID        $APP_ID
  AZURE_TENANT_ID        $TENANT_ID
  AZURE_SUBSCRIPTION_ID  $SUB_ID
  AZURE_RESOURCE_GROUP   $RG
  AZURE_LOCATION         $LOCATION
  BUDGET_EMAILS          (optional) ["you@example.com"]     <- JSON array, to get budget warnings

GitHub:  Settings -> Secrets and variables -> Actions -> Variables.
         Settings -> Environments -> "$GH_ENV" -> Required reviewers: add yourself (manual approval before each deploy).
GitLab:  Settings -> CI/CD -> Variables (type "Variable", not protected is fine, but protect the "$GL_REF" branch).
EOF
