#!/usr/bin/env bash
# Install or upgrade the Launchpad pilot with NICo as the OSAC fabric manager.
# No NICo Instance, Machine, Site, or hub-cluster resource is changed here.
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
installer_dir="$(cd "${script_dir}/../.." && pwd)"
repo_dir="$(cd "${installer_dir}/.." && pwd)"
source "${installer_dir}/scripts/lib.sh"

namespace="${NS:?NS is required}"
kind_cluster="${KIND_CLUSTER_NAME:-osac-dev}"
github_repo="${NICO_PILOT_GITHUB_REPO:-vladikr/osac}"
branch="${NICO_PILOT_BRANCH:-osac-7351-nico-fnn-pilot}"
container_tool="${NICO_PILOT_CONTAINER_TOOL:-docker}"
default_cidr="${NICO_PILOT_DEFAULT_CIDR:-10.182.0.0/24}"
# Every OSAC VirtualNetwork gets its own NICo IP Block inside this supernet,
# which the site reserves in site_fabric_prefixes. Keep it in sync with
# NICO_BMAAS_TENANT_SUPERNET in configure-nico-fnn-pilot.py.
tenant_supernet="10.182.0.0/16"

fail() { echo "ERROR: $*" >&2; exit 1; }

[[ "${github_repo}" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || fail "invalid GitHub owner/repository"
[[ "${branch}" =~ ^[A-Za-z0-9._/-]+$ ]] || fail "invalid pilot branch"
git check-ref-format --branch "${branch}" >/dev/null || fail "invalid Git branch"
[[ "${namespace}" =~ ^[a-z0-9]([-a-z0-9]*[a-z0-9])?$ ]] || fail "invalid namespace"
[[ "${kind_cluster}" =~ ^[a-z0-9]([-a-z0-9]*[a-z0-9])?$ ]] || fail "invalid Kind cluster name"
[[ "${container_tool}" == docker || "${container_tool}" == podman ]] || fail "container tool must be docker or podman"
[[ -n "${KUBECONFIG:-}" && -f "${KUBECONFIG}" ]] || fail "set KUBECONFIG to the VM's Kind kubeconfig"

for command in git kubectl helm make "${container_tool}"; do
  command -v "${command}" >/dev/null || fail "missing command: ${command}"
done
context="$(kubectl config current-context)"
[[ "${context}" == "kind-${kind_cluster}" ]] || fail "Kubernetes context is ${context}; expected kind-${kind_cluster}"
kubectl -n "${namespace}" get node "${kind_cluster}-control-plane" >/dev/null || fail "Kind control-plane node is absent"
bmf_deployment="bmf-operator-controller-manager"
[[ "${namespace}" == osac && "${kind_cluster}" == osac-dev ]] || fail "expected Launchpad osac on kind-osac-dev"
# The default network is an OSAC VirtualNetwork too, so it needs its own
# range inside the tenant supernet.
python3 - "${default_cidr}" "${tenant_supernet}" <<'PYTHON' || fail "set NICO_PILOT_DEFAULT_CIDR to a canonical /24 through /28 inside ${tenant_supernet}"
from ipaddress import ip_network
import sys
try:
    network = ip_network(sys.argv[1])
except ValueError:
    sys.exit(1)
sys.exit(0 if network.version == 4 and 24 <= network.prefixlen <= 28 and network.subnet_of(ip_network(sys.argv[2])) else 1)
PYTHON
[[ -s "${HOME}/.local/share/nico-pilot/ca-bundle.crt" && -s "${HOME}/.local/share/nico-pilot/ncx-service-secret.txt" ]] || fail "missing NICo pilot credential files"
# Fail closed on Helm errors and preserve an existing singleton NetworkClass.
releases="$(helm -n "${namespace}" list --all --filter '^osac$' -o json)"
if [[ "$(jq -er 'length' <<<"${releases}")" != 0 ]]; then
  helm -n "${namespace}" get values osac -o json | jq -e --arg cidr "${default_cidr}" '
    .global.networking.fabricManager == "nico" and
    .global.networking.networkClass.defaults.subnetIPv4CIDR == $cidr' >/dev/null ||
    fail "existing deployment uses another manager or default subnet. Use a fresh pilot cluster or the original default CIDR"
fi

[[ "$(git -C "${repo_dir}" branch --show-current)" == "${branch}" ]] || fail "check out ${branch} before redeploying"
[[ -z "$(git -C "${repo_dir}" status --porcelain)" ]] || fail "working tree is dirty; commit or move changes first"

repo_url="https://github.com/${github_repo}.git"
git -C "${repo_dir}" fetch --no-tags "${repo_url}" "${branch}"
git -C "${repo_dir}" merge --ff-only FETCH_HEAD
revision="$(git -C "${repo_dir}" rev-parse HEAD)"
tag="${revision:0:12}"
service_repository="ghcr.io/osac-project/fulfillment-service"
service_image="${service_repository}:${tag}"
operator_repository="ghcr.io/osac-project/osac-operator"
operator_image="${operator_repository}:${tag}"
ee_image="ghcr.io/osac-project/osac-aap:${tag}"
bmf_repository="ghcr.io/osac-project/bare-metal-fulfillment-operator"
bmf_image="${bmf_repository}:${tag}"
catalog_url="https://raw.githubusercontent.com/${github_repo}/${revision}/osac-aap/collections/ansible_collections/osac/config_as_code/roles/aap/vars/controller.yml"

echo "Deploying NICo pilot from ${github_repo}:${branch} at ${revision} (default network ${default_cidr})"
make -C "${repo_dir}/fulfillment-service" image-build IMG="${service_image}" VERSION="${revision}" CONTAINER_TOOL="${container_tool}"
make -C "${repo_dir}/fulfillment-service" kind-load-image IMG="${service_image}" CONTAINER_TOOL="${container_tool}" KIND_CLUSTER_NAME="${kind_cluster}" NS="${namespace}"
make -C "${repo_dir}/osac-operator" image-build IMG="${operator_image}" CONTAINER_TOOL="${container_tool}"
make -C "${repo_dir}/osac-operator" kind-load-image IMG="${operator_image}" CONTAINER_TOOL="${container_tool}" KIND_CLUSTER_NAME="${kind_cluster}" NS="${namespace}"
make -C "${repo_dir}/osac-aap" execution-environment-build IMG="${ee_image}" CONTAINER_TOOL="${container_tool}"
make -C "${repo_dir}/osac-aap" kind-load-image IMG="${ee_image}" CONTAINER_TOOL="${container_tool}" KIND_CLUSTER_NAME="${kind_cluster}" NS="${namespace}"
make -C "${repo_dir}/bare-metal-fulfillment-operator" image-build IMG="${bmf_image}" CONTAINER_TOOL="${container_tool}"
make -C "${repo_dir}/bare-metal-fulfillment-operator" kind-load-image IMG="${bmf_image}" CONTAINER_TOOL="${container_tool}" KIND_CLUSTER_NAME="${kind_cluster}" NS="${namespace}"

devfull_values="-f values/dev/kind-instance-devfull.yaml"
devstack_values="${devfull_values} --set-string awx.executionEnvironment.image=${ee_image} --set-string awx.project.scmUrl=${repo_url} --set-string awx.project.scmBranch=${branch} --set-string awx.project.controllerVarsUrl=${catalog_url}"
osac_values="${devfull_values} -f values/dev/kind-instance-nico-pilot.yaml --set bmf.replicaCount=1"
osac_values="${osac_values} --set-string service.images.service.repository=${service_repository} --set-string service.images.service.tag=${tag} --set-string operator.image.repository=${operator_repository} --set-string operator.image.tag=${tag} --set-string bmf.image.repository=${bmf_repository} --set-string bmf.image.tag=${tag}"

osac_values+=" -f values/dev/kind-instance-nico-fabric.yaml"
osac_values+=" --set-string global.networking.networkClass.defaults.virtualNetworkIPv4CIDR=${default_cidr}"
osac_values+=" --set-string global.networking.networkClass.defaults.subnetIPv4CIDR=${default_cidr}"
# Bootstrap the API before AWX config-as-code. Defer reconciliation until
# job templates, credentials and site validation are ready.
if ! jq -e 'any(.[]; .status == "deployed")' <<<"${releases}" >/dev/null; then
  make -C "${installer_dir}" install-osac PLATFORM=kind PROFILE=dev-full NS="${namespace}" \
    INSTANCE_VALUES_EXTRA="${osac_values} --set operator.controllers.networking=false --set bmf.replicaCount=0"
fi

make -C "${installer_dir}" install-devstack PLATFORM=kind PROFILE=dev-full NS="${namespace}" KIND_CLUSTER_NAME="${kind_cluster}" CONTAINER_TOOL="${container_tool}" INSTANCE_VALUES_EXTRA="${devstack_values}"
bash "${script_dir}/seed-nico-bmi-pilot.sh"
NICO_PILOT_EXPECTED_REVISION="${revision}" python3 "${script_dir}/configure-nico-fnn-pilot.py"
make -C "${installer_dir}" install-osac PLATFORM=kind PROFILE=dev-full NS="${namespace}" KIND_CLUSTER_NAME="${kind_cluster}" CONTAINER_TOOL="${container_tool}" INSTANCE_VALUES_EXTRA="${osac_values}"

kubectl -n "${namespace}" rollout restart deployment "${bmf_deployment}"
kubectl -n "${namespace}" rollout status deployment "${bmf_deployment}" --timeout=5m
echo "NICo pilot active: revision ${revision}; BMF ${bmf_image}"
