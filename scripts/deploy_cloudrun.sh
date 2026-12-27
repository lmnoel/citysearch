#!/usr/bin/env bash
set -euo pipefail

# Deploy CitySearch as a single scale-to-zero Cloud Run service.
# Required: GCP_PROJECT
# Optional: GCP_REGION (default: us-west1), SERVICE_NAME (default: citysearch),
#           ARTIFACT_REPO (default: citysearch), CUSTOM_DOMAIN (default: unset)

: "${GCP_PROJECT:?Set GCP_PROJECT to your Google Cloud project ID}"
GCP_REGION="${GCP_REGION:-us-west1}"
SERVICE_NAME="${SERVICE_NAME:-citysearch}"
ARTIFACT_REPO="${ARTIFACT_REPO:-citysearch}"
CUSTOM_DOMAIN="${CUSTOM_DOMAIN:-}"

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
IMAGE="${GCP_REGION}-docker.pkg.dev/${GCP_PROJECT}/${ARTIFACT_REPO}/${SERVICE_NAME}:latest"

command -v gcloud >/dev/null 2>&1 || {
  echo "Error: gcloud CLI is not installed." >&2
  exit 1
}

echo "Ensuring Artifact Registry repository '${ARTIFACT_REPO}' exists in ${GCP_REGION}..."
if ! gcloud artifacts repositories describe "${ARTIFACT_REPO}" \
  --project="${GCP_PROJECT}" \
  --location="${GCP_REGION}" >/dev/null 2>&1; then
  gcloud artifacts repositories create "${ARTIFACT_REPO}" \
    --project="${GCP_PROJECT}" \
    --location="${GCP_REGION}" \
    --repository-format=docker \
    --description="CitySearch container images"
fi

echo "Building and pushing ${IMAGE} via Cloud Build..."
gcloud builds submit "${REPO_ROOT}" \
  --project="${GCP_PROJECT}" \
  --config="${REPO_ROOT}/cloudbuild.yaml" \
  --substitutions="_IMAGE=${IMAGE}"

echo "Deploying Cloud Run service '${SERVICE_NAME}' (max-instances=1, min-instances=0)..."
gcloud run deploy "${SERVICE_NAME}" \
  --project="${GCP_PROJECT}" \
  --region="${GCP_REGION}" \
  --image="${IMAGE}" \
  --allow-unauthenticated \
  --max-instances=1 \
  --min-instances=0 \
  --concurrency=4 \
  --memory=2Gi \
  --timeout=60

if [[ -n "${CUSTOM_DOMAIN}" ]]; then
  echo "Checking custom domain mapping for ${CUSTOM_DOMAIN}..."
  if ! gcloud beta run domain-mappings describe \
    --project="${GCP_PROJECT}" \
    --region="${GCP_REGION}" \
    --domain="${CUSTOM_DOMAIN}" >/dev/null 2>&1; then
    gcloud beta run domain-mappings create \
      --project="${GCP_PROJECT}" \
      --region="${GCP_REGION}" \
      --service="${SERVICE_NAME}" \
      --domain="${CUSTOM_DOMAIN}"
  else
    echo "Domain mapping for ${CUSTOM_DOMAIN} already exists."
  fi
fi

SERVICE_URL="$(gcloud run services describe "${SERVICE_NAME}" \
  --project="${GCP_PROJECT}" \
  --region="${GCP_REGION}" \
  --format='value(status.url)')"
echo "Deployed: ${SERVICE_URL}"
