#!/usr/bin/env bash
# Validate the Launchpad pilot's NICo site, hardware pool and tenant
# allocation for the OSAC bare-metal offering. Re-run after provider changes.
# NICo is the OSAC fabric manager. Every OSAC network is cut from the tenant
# IP Block that the provider allocates for the whole tenant supernet.
set -euo pipefail
set +x

namespace="${NS:-osac}"
site_id="d88d241d-a727-49c9-9fbb-521595a4eaa5"
tenant_id="284a8abb-f12f-45b8-b124-4207c35cefb8"
# Keep in sync with TENANT_SUPERNET in configure-nico-fnn-pilot.py.
tenant_supernet="10.182.0.0/16"
api_host="fulfillment-internal-api.${namespace}.svc.cluster.local"
api_port="${NICO_PILOT_PRIVATE_API_PORT:-18001}"
pilot_dir="${HOME}/.local/share/nico-pilot"
tmp_dir="$(mktemp -d)"
port_forward_pid=""
cleanup() {
  if [[ -n "${port_forward_pid}" ]]; then
    kill "${port_forward_pid}" 2>/dev/null || true
    wait "${port_forward_pid}" 2>/dev/null || true
  fi
  rm -rf -- "${tmp_dir}"
}
trap cleanup EXIT
fail() { echo "ERROR: $*" >&2; exit 1; }
umask 077

case "$#" in
  0) ;;
  1) [[ "$1" == --show ]] || fail "usage: $0 [--show]" ;;
  *) fail "usage: $0 [--show]" ;;
esac
[[ -n "${KUBECONFIG:-}" && -f "${KUBECONFIG}" ]] || fail "set KUBECONFIG to the pilot Kind cluster"
[[ "$(kubectl config current-context)" == kind-osac-dev ]] || fail "unexpected Kubernetes context"

kubectl -n "${namespace}" get configmap ca-bundle -o jsonpath='{.data.bundle\.pem}' > "${tmp_dir}/ca.pem"
kubectl -n "${namespace}" get secret fulfillment-controller-credentials \
  -o jsonpath='{.data.client-secret}' | base64 -d > "${tmp_dir}/fulfillment-secret"
client_id="$(kubectl -n "${namespace}" get secret fulfillment-controller-credentials \
  -o jsonpath='{.data.client-id}' | base64 -d)"
issuer="$(kubectl -n "${namespace}" get configmap osac-fulfillment-config \
  -o jsonpath='{.data.OSAC_FULFILLMENT_ISSUER_URL}')"
[[ "${issuer}" == 'https://keycloak.osac.localhost:8443/realms/osac' ]] || fail "unexpected Fulfillment issuer"
curl -fsS --cacert "${tmp_dir}/ca.pem" --resolve 'keycloak.osac.localhost:8443:127.0.0.1' \
  --output "${tmp_dir}/fulfillment-token.json" \
  --data-urlencode grant_type=client_credentials \
  --data-urlencode "client_id=${client_id}" \
  --data-urlencode "client_secret@${tmp_dir}/fulfillment-secret" \
  "${issuer}/protocol/openid-connect/token"
fulfillment_token="$(jq -er '.access_token' "${tmp_dir}/fulfillment-token.json")"

kubectl -n "${namespace}" port-forward svc/fulfillment-internal-api "${api_port}:8001" \
  > "${tmp_dir}/port-forward.log" 2>&1 &
port_forward_pid="$!"
private_api="https://${api_host}:${api_port}/api/private/v1"
api="${private_api}/bare_metal_instance_types/nico-gb300-nvl72"
curl_args=(--silent --show-error --fail --connect-timeout 5 --max-time 30 --cacert "${tmp_dir}/ca.pem"
  --resolve "${api_host}:${api_port}:127.0.0.1" --noproxy "${api_host}"
  -H "Authorization: Bearer ${fulfillment_token}")
for _ in $(seq 1 20); do
  if curl "${curl_args[@]}" --output "${tmp_dir}/target.json" "${api}" 2>/dev/null; then break; fi
  kill -0 "${port_forward_pid}" 2>/dev/null || fail "Fulfillment port-forward exited"
  sleep 1
done
[[ -s "${tmp_dir}/target.json" ]] || fail "the NICo bare-metal offering is not registered"
if [[ "${1:-}" == --show ]]; then
  curl "${curl_args[@]}" "${private_api}/network_classes" |
    jq -e '.items | map(select(.fabric_manager == "nico")) | select(length == 1) | .[0] |
      {kind:"NetworkClass",id,fabric_manager,k8s_manager,defaults:.spec.defaults,state:.status.state}'
  jq '{kind:"BareMetalInstanceType",id,pool:.spec.nico_pool}' "${tmp_dir}/target.json"
  jq -n --arg supernet "${tenant_supernet}" '{kind:"NICoTenantSupernet",cidr:$supernet}'
  exit 0
fi

[[ -s "${pilot_dir}/ca-bundle.crt" && -s "${pilot_dir}/ncx-service-secret.txt" ]] || fail "NICo CA or client secret is missing"
# Launchpad secret files may have a trailing newline.
printf '%s' "$(cat "${pilot_dir}/ncx-service-secret.txt")" > "${tmp_dir}/nico-secret"
curl -fsS --cacert "${pilot_dir}/ca-bundle.crt" --output "${tmp_dir}/nico-token.json" \
  --data-urlencode grant_type=client_credentials \
  --data-urlencode client_id=ncx-service \
  --data-urlencode "client_secret@${tmp_dir}/nico-secret" \
  'https://keycloak-rhbk-operator.apps.nico-hub.nvidialaunchpad.internal/realms/nico/protocol/openid-connect/token'
nico_token="$(jq -er '.access_token' "${tmp_dir}/nico-token.json")"
nico_api="https://nico-rest-api-nico-rest.apps.nico-hub.nvidialaunchpad.internal/v2/org/ncx/nico"
nico_get=(curl -fsS --cacert "${pilot_dir}/ca-bundle.crt" -H "Authorization: Bearer ${nico_token}")
jq -er --arg site "${site_id}" 'select(.metadata.deletion_timestamp == null and
  (.metadata.tenant == "shared" or .metadata.tenant == "tenant1") and .spec.nico_pool.site_id == $site) |
  .spec.nico_pool.instance_type_id | select(length > 0)' "${tmp_dir}/target.json" > "${tmp_dir}/pools" ||
  fail "the offering has no NICo pool at the configured site"
while IFS= read -r pool; do
  "${nico_get[@]}" --output "${tmp_dir}/allocations.json" --get "${nico_api}/allocation" \
    --data-urlencode "siteId=${site_id}" --data-urlencode "tenantId=${tenant_id}" \
    --data-urlencode "resourceType=InstanceType" --data-urlencode "resourceTypeId=${pool}" \
    --data-urlencode "status=Registered" --data-urlencode "pageSize=100"
  jq -e --arg site "${site_id}" --arg tenant "${tenant_id}" --arg pool "${pool}" '
    any(.[]; .siteId == $site and .tenantId == $tenant and .status == "Registered" and
      any(.allocationConstraints[]?; .resourceType == "InstanceType" and .resourceTypeId == $pool))' \
    "${tmp_dir}/allocations.json" >/dev/null || fail "no registered tenant allocation for NICo type ${pool}"
  "${nico_get[@]}" --output "${tmp_dir}/pool.json" "${nico_api}/instance/type/${pool}"
  jq -e --arg site "${site_id}" --arg pool "${pool}" \
    '.id == $pool and .siteId == $site and .status == "Ready"' "${tmp_dir}/pool.json" >/dev/null ||
    fail "NICo type ${pool} is not Ready at the configured site"
done < "${tmp_dir}/pools"
# The provider lists the supernet in site_fabric_prefixes, NICo creates its
# root IP Block, and the provider allocates all of it to the tenant.
"${nico_get[@]}" --output "${tmp_dir}/ip-blocks.json" --get "${nico_api}/ipblock" \
  --data-urlencode "siteId=${site_id}" --data-urlencode "pageSize=100"
jq -e --arg tenant "${tenant_id}" --arg cidr "${tenant_supernet}" '
  [.[] | select(.tenantId == $tenant and .status == "Ready" and "\(.prefix)/\(.prefixLength)" == $cidr)] | length == 1' \
  "${tmp_dir}/ip-blocks.json" >/dev/null || {
  root="$(jq -r --arg cidr "${tenant_supernet}" \
    '[.[] | select(.tenantId == null and "\(.prefix)/\(.prefixLength)" == $cidr) | .id][0] // "<root IP Block ID>"' \
    "${tmp_dir}/ip-blocks.json")"
  echo "Allocate the whole tenant supernet to the NICo tenant, for example:" >&2
  printf '%s\n' "nicocli --org ncx allocation create --data '{\"name\":\"osac-tenant1-supernet\",\"siteId\":\"${site_id}\",\"tenantId\":\"${tenant_id}\",\"allocationConstraints\":[{\"resourceType\":\"IPBlock\",\"resourceTypeId\":\"${root}\",\"constraintType\":\"Reserved\",\"constraintValue\":${tenant_supernet#*/}}]}'" >&2
  fail "the NICo tenant has no Ready IP Block for the tenant supernet ${tenant_supernet}"
}
echo "NICo site ${site_id}, mapped hardware pool and tenant supernet ${tenant_supernet} validated"
