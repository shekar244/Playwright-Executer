#!/usr/bin/env bash
# Deploy one Amplify component independently to OpenShift or Kubernetes.
#
# Authentication is performed by the Azure deployment-step template:
#   OpenShift: OC_SERVER + secret OC_TOKEN
#   Kubernetes: KUBECONFIG downloaded from an Azure secure file
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
TARGET="${DEPLOYMENT_TARGET:?DEPLOYMENT_TARGET is required (openshift|kubernetes)}"
COMPONENT="${1:?component is required: qea|insights|coordinator|runners|infrastructure}"
NAMESPACE="${DEPLOY_NAMESPACE:?DEPLOY_NAMESPACE is required}"
REGISTRY="${JFROG_REGISTRY:?JFROG_REGISTRY is required}"
REPOSITORY="${JFROG_REPO:?JFROG_REPO is required}"
IMAGE_TAG="${IMAGE_TAG:-latest}"
if [ "$TARGET" = "openshift" ]; then
  RUNNER_BROWSERS="${RUNNER_BROWSERS:-edge,chromium,firefox,webkit}"
else
  RUNNER_BROWSERS="${RUNNER_BROWSERS:-chromium,firefox,webkit}"
fi
RUNNER_REPLICAS="${RUNNER_REPLICAS:-1}"
REGISTRY_ROOT="${REGISTRY}/${REPOSITORY}"

case "$COMPONENT" in
  qea|insights|coordinator|runners|infrastructure) ;;
  *) echo "Unknown component: $COMPONENT" >&2; exit 1 ;;
esac
if ! [[ "$IMAGE_TAG" =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$ ]]; then
  echo "IMAGE_TAG is not a valid container tag" >&2
  exit 1
fi
validate_browsers() {
  local browser
  for browser in $(printf '%s' "$RUNNER_BROWSERS" | tr ',' ' '); do
    case "$browser" in
      edge|chrome|chromium|firefox|webkit) ;;
      *) echo "Unsupported runner browser: $browser" >&2; exit 1 ;;
    esac
  done
}

image_for() {
  case "$1" in
    qea) echo "${REGISTRY_ROOT}/amplify-qea-grid:${IMAGE_TAG}" ;;
    insights) echo "${REGISTRY_ROOT}/jira-hub:${IMAGE_TAG}" ;;
    coordinator) echo "${REGISTRY_ROOT}/playwright-coordinator:${IMAGE_TAG}" ;;
    runners) echo "${REGISTRY_ROOT}/playwright-runner:${IMAGE_TAG}" ;;
    *) return 1 ;;
  esac
}

render_openshift() {
  local file="$1"
  local image="${2:-}"
  if [ -n "$image" ]; then
    sed -e "s|image: .*|image: ${image}|" -e "s|\${NAMESPACE}|${NAMESPACE}|g" "$file"
  else
    sed -e "s|\${NAMESPACE}|${NAMESPACE}|g" "$file"
  fi
}

render_kubernetes() {
  local file="$1"
  local image="${2:-}"
  if [ -n "$image" ]; then
    sed "s|image: .*|image: ${image}|" "$file"
  else
    cat "$file"
  fi
}

deploy_openshift() {
  command -v oc >/dev/null || { echo "oc CLI is required on this agent" >&2; exit 1; }
  oc project "$NAMESPACE" >/dev/null
  case "$COMPONENT" in
    infrastructure)
      render_openshift "$ROOT/opns/amplify-pvc.yaml" | oc apply -f -
      render_openshift "$ROOT/opns/grid-01-postgres.yaml" | oc apply -f -
      ;;
    qea)
      render_openshift "$ROOT/opns/amplify-service.yaml" | oc apply -f -
      render_openshift "$ROOT/opns/amplify-route.yaml" | oc apply -f -
      render_openshift "$ROOT/opns/amplify-deployment.yaml" "$(image_for qea)" | oc apply -f -
      oc rollout status deployment/amplify-qea-grid --timeout=240s
      ;;
    insights)
      local host
      host="$(oc get route amplify-qea-grid -o jsonpath='{.spec.host}')"
      render_openshift "$ROOT/opns/amplify-deployment-insights.yaml" "$(image_for insights)" | oc apply -f -
      render_openshift "$ROOT/opns/amplify-route-insights.yaml" |
        sed "s|AMPLIFY_HOST|${host}|g" | oc apply -f -
      oc rollout status deployment/jira-hub --timeout=240s
      ;;
    coordinator)
      render_openshift "$ROOT/opns/grid-02-coordinator.yaml" "$(image_for coordinator)" | oc apply -f -
      oc rollout status deployment/central-coordinator --timeout=240s
      ;;
    runners)
      command -v oc >/dev/null
      local browser has_keda=0
      if oc api-resources --api-group=keda.sh -o name 2>/dev/null | grep -q .; then
        has_keda=1
      fi
      validate_browsers
      for browser in $(printf '%s' "$RUNNER_BROWSERS" | tr ',' ' '); do
        if [ "$has_keda" = "1" ]; then
          oc process -f "$ROOT/opns/grid-04-keda-scaledjob.yaml" \
            -p BROWSER="$browser" -p REGISTRY="$REGISTRY_ROOT" -p IMAGE_TAG="$IMAGE_TAG" |
            oc apply -f -
          echo "Runner $browser (ScaledJob) -> $REGISTRY_ROOT/playwright-runner-$browser:$IMAGE_TAG"
        else
          oc process -f "$ROOT/opns/grid-03-runner-deployment.yaml" \
            -p BROWSER="$browser" -p REGISTRY="$REGISTRY_ROOT" -p IMAGE_TAG="$IMAGE_TAG" \
            -p REPLICAS="$RUNNER_REPLICAS" |
            oc apply -f -
          oc rollout status "deployment/playwright-${browser}-runner" --timeout=180s
          echo "Runner $browser (persistent Deployment) -> $REGISTRY_ROOT/playwright-runner-$browser:$IMAGE_TAG"
        fi
      done
      ;;
  esac
}

deploy_kubernetes_runners() {
  local selected
  validate_browsers
  selected="$(mktemp)"
  python3 - "$ROOT/k8s/grid-runners/scaledjobs.yaml" "$selected" "$RUNNER_BROWSERS" "$REGISTRY_ROOT" "$IMAGE_TAG" <<'PY'
from pathlib import Path
import re
import sys

source, output, selected, registry, tag = sys.argv[1:]
parts = Path(source).read_text().split("\n---\n")
wanted = {item.strip() for item in selected.split(",") if item.strip()}
out = [parts[0]]  # TriggerAuthentication
for part in parts[1:]:
    name = re.search(r"name:\s+playwright-([A-Za-z0-9_-]+)-autoscaler", part)
    if not name or name.group(1) not in wanted:
        continue
    browser = name.group(1)
    image = f"{registry}/playwright-runner-{browser}:{tag}"
    part = re.sub(
        r"^(\\s*image:\\s+).*playwright-runner-[^\\s:]+:?.*$",
        r"\\g<1>" + image,
        part,
        flags=re.MULTILINE,
    )
    out.append(part)
Path(output).write_text("\n---\n".join(out) + "\n")
if len(out) == 1:
    raise SystemExit("No selected runner ScaledJobs were found")
PY
  kubectl -n "$NAMESPACE" apply -f "$selected"
  rm -f "$selected"
}

deploy_kubernetes() {
  command -v kubectl >/dev/null || { echo "kubectl is required on this agent" >&2; exit 1; }
  kubectl config use-context "$(kubectl config current-context)" >/dev/null
  kubectl get namespace "$NAMESPACE" >/dev/null 2>&1 || kubectl create namespace "$NAMESPACE"
  case "$COMPONENT" in
    infrastructure)
      kubectl -n "$NAMESPACE" apply -f "$ROOT/k8s/amplify-pvc.yaml"
      kubectl -n "$NAMESPACE" apply -f "$ROOT/k8s/grid-postgres/postgres.yaml"
      ;;
    qea)
      kubectl -n "$NAMESPACE" apply -f "$ROOT/k8s/amplify-pvc.yaml"
      render_kubernetes "$ROOT/k8s/amplify-deployment.yaml" "$(image_for qea)" |
        kubectl -n "$NAMESPACE" apply -f -
      kubectl -n "$NAMESPACE" apply -f "$ROOT/k8s/amplify-service.yaml"
      kubectl -n "$NAMESPACE" apply -f "$ROOT/k8s/amplify-ingress.yaml"
      kubectl -n "$NAMESPACE" rollout status deployment/amplify-qea-grid --timeout=240s
      ;;
    insights)
      render_kubernetes "$ROOT/k8s/amplify-deployment-insights.yaml" "$(image_for insights)" |
        kubectl -n "$NAMESPACE" apply -f -
      kubectl -n "$NAMESPACE" apply -f "$ROOT/k8s/amplify-service.yaml"
      kubectl -n "$NAMESPACE" apply -f "$ROOT/k8s/amplify-ingress.yaml"
      kubectl -n "$NAMESPACE" rollout status deployment/jira-hub --timeout=240s
      ;;
    coordinator)
      render_kubernetes "$ROOT/k8s/grid-coordinator/coordinator.yaml" "$(image_for coordinator)" |
        kubectl -n "$NAMESPACE" apply -f -
      kubectl -n "$NAMESPACE" rollout status deployment/central-coordinator --timeout=240s
      ;;
    runners)
      deploy_kubernetes_runners
      ;;
  esac
}

case "$TARGET" in
  openshift) deploy_openshift ;;
  kubernetes) deploy_kubernetes ;;
  *) echo "DEPLOYMENT_TARGET must be openshift or kubernetes" >&2; exit 1 ;;
esac
