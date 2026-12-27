#!/usr/bin/env bash
set -euo pipefail

# Deploy CitySearch as a single scale-to-zero Cloud Run service with a persistent GCS cache bucket.
# Required: GCP_PROJECT
# Optional: GCP_REGION (default: us-west1), SERVICE_NAME (default: citysearch),
#           ARTIFACT_REPO (default: citysearch), CACHE_BUCKET (default: <project>-citysearch-cache),
#           CUSTOM_DOMAIN (default: unset), USER_AGENT (default: citysearch-web/0.1)

: "${GCP_PROJECT:?Set GCP_PROJECT to your Google Cloud project ID}"
GCP_REGION="${GCP_REGION:-us-west1}"
SERVICE_NAME="${SERVICE_NAME:-citysearch}"
ARTIFACT_REPO="${ARTIFACT_REPO:-citysearch}"
CACHE_BUCKET="${CACHE_BUCKET:-${GCP_PROJECT}-citysearch-cache}"
CUSTOM_DOMAIN="${CUSTOM_DOMAIN:-}"
USER_AGENT="${USER_AGENT:-citysearch-web/0.1}"
if [[ "${USER_AGENT}" == *,* ]]; then
  echo "Error: USER_AGENT must not contain commas." >&2
  exit 1
fi
SA_NAME="${SERVICE_NAME}-run"
SA_EMAIL="${SA_NAME}@${GCP_PROJECT}.iam.gserviceaccount.com"

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
GIT_SHA="$(git -C "${REPO_ROOT}" rev-parse --short HEAD 2>/dev/null || date +%Y%m%d%H%M%S)"
IMAGE="${GCP_REGION}-docker.pkg.dev/${GCP_PROJECT}/${ARTIFACT_REPO}/${SERVICE_NAME}:${GIT_SHA}"

command -v gcloud >/dev/null 2>&1 || {
  echo "Error: gcloud CLI is not installed." >&2
  exit 1
}

echo "Ensuring minimal-privilege service account '${SA_EMAIL}' exists..."
if ! gcloud iam service-accounts describe "${SA_EMAIL}" --project="${GCP_PROJECT}" >/dev/null 2>&1; then
  gcloud iam service-accounts create "${SA_NAME}" \
    --project="${GCP_PROJECT}" \
    --display-name="CitySearch Cloud Run runtime"
fi

echo "Ensuring private GCS cache bucket 'gs://${CACHE_BUCKET}' exists (read-only base/, bounded 7-day layers/)..."
if ! gcloud storage buckets describe "gs://${CACHE_BUCKET}" --project="${GCP_PROJECT}" >/dev/null 2>&1; then
  gcloud storage buckets create "gs://${CACHE_BUCKET}" \
    --project="${GCP_PROJECT}" \
    --location="${GCP_REGION}" \
    --uniform-bucket-level-access \
    --public-access-prevention
fi
LIFECYCLE_FILE="$(mktemp)"
trap 'rm -f "${LIFECYCLE_FILE}"' EXIT
cat > "${LIFECYCLE_FILE}" <<'EOF'
{
  "rule": [
    {
      "action": { "type": "Delete" },
      "condition": { "age": 7, "matchesPrefix": ["layers/"] }
    }
  ]
}
EOF
gcloud storage buckets update "gs://${CACHE_BUCKET}" --lifecycle-file="${LIFECYCLE_FILE}"
# Runtime SA: read-only on base/ (protects .gpickle trust boundary), create+read only on layers/ (no overwrite/delete).
gcloud storage buckets add-iam-policy-binding "gs://${CACHE_BUCKET}" \
  --member="serviceAccount:${SA_EMAIL}" \
  --role="roles/storage.objectViewer" \
  --condition="expression=resource.name.startsWith('projects/_/buckets/${CACHE_BUCKET}/objects/base/'),title=citysearch-read-base,description=Read-only access to base cache snapshot" >/dev/null
gcloud storage buckets add-iam-policy-binding "gs://${CACHE_BUCKET}" \
  --member="serviceAccount:${SA_EMAIL}" \
  --role="roles/storage.objectViewer" \
  --condition="expression=resource.name.startsWith('projects/_/buckets/${CACHE_BUCKET}/objects/layers/'),title=citysearch-read-layers,description=Read access to cached computed layers" >/dev/null
gcloud storage buckets add-iam-policy-binding "gs://${CACHE_BUCKET}" \
  --member="serviceAccount:${SA_EMAIL}" \
  --role="roles/storage.objectCreator" \
  --condition="expression=resource.name.startsWith('projects/_/buckets/${CACHE_BUCKET}/objects/layers/'),title=citysearch-create-layers,description=Write-once access to cached computed layers (no overwrite or delete)" >/dev/null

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

AR_POLICY_FILE="$(mktemp)"
trap 'rm -f "${LIFECYCLE_FILE}" "${AR_POLICY_FILE}"' EXIT
cat > "${AR_POLICY_FILE}" <<'EOF'
[
  {
    "name": "delete-untagged-old",
    "action": { "type": "Delete" },
    "condition": { "tagState": "UNTAGGED", "olderThan": "604800s" }
  },
  {
    "name": "delete-old-versions",
    "action": { "type": "Delete" },
    "condition": { "tagState": "ANY", "olderThan": "2592000s" }
  },
  {
    "name": "keep-recent",
    "action": { "type": "Keep" },
    "mostRecentVersions": { "keepCount": 3 }
  }
]
EOF
gcloud artifacts repositories set-cleanup-policies "${ARTIFACT_REPO}" \
  --project="${GCP_PROJECT}" \
  --location="${GCP_REGION}" \
  --policy="${AR_POLICY_FILE}" >/dev/null

echo "Building and pushing ${IMAGE} via Cloud Build..."
gcloud builds submit "${REPO_ROOT}" \
  --project="${GCP_PROJECT}" \
  --config="${REPO_ROOT}/cloudbuild.yaml" \
  --substitutions="_IMAGE=${IMAGE}"

echo "Deploying Cloud Run service '${SERVICE_NAME}' (max-instances=1, min-instances=0, cpu=1, memory=2Gi)..."
gcloud run deploy "${SERVICE_NAME}" \
  --project="${GCP_PROJECT}" \
  --region="${GCP_REGION}" \
  --image="${IMAGE}" \
  --service-account="${SA_EMAIL}" \
  --allow-unauthenticated \
  --max-instances=1 \
  --min-instances=0 \
  --cpu=1 \
  --cpu-boost \
  --concurrency=4 \
  --memory=2Gi \
  --timeout=60 \
  --update-env-vars="CITYSEARCH_GCS_BUCKET=${CACHE_BUCKET},CITYSEARCH_USER_AGENT=${USER_AGENT}"

# Cap service-level maxScale too (Cloud Console displays this separately from revision --max-instances).
gcloud beta run services update "${SERVICE_NAME}" \
  --project="${GCP_PROJECT}" \
  --region="${GCP_REGION}" \
  --max=1 >/dev/null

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
echo "Note: base/ in gs://${CACHE_BUCKET} is read-only to the Cloud Run SA. Pre-seed it once from your local cache with: CACHE_BUCKET=${CACHE_BUCKET} ./scripts/seed_gcs_base.sh"
echo "Reminder: configure a GCP Billing Budget alert in Cloud Console and a lifecycle rule on the Cloud Build staging bucket."
