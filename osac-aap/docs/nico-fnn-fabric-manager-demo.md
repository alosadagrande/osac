# Launchpad demo · One tenant subnet from OSAC to a GB300

As `tenant1_user`, create a VirtualNetwork and Subnet. Switch to the NICo terminal **before requesting hardware** and verify the corresponding Ready FNN VPC and exact prefix. Request a GB300, match its physical interface to that same prefix, and SSH to the address OSAC reports.

The outputs below are **expected shapes** for the fabric-manager run. Angle brackets denote values assigned during your run. The earlier Launchpad SSH transcript used the placement-target implementation.

## 1. Site operator · allocate the tenant supernet

OSAC networks for this site come from one **tenant supernet**, `10.182.0.0/16` (`NICO_BMAAS_TENANT_SUPERNET` in the pilot credential). The site operator prepares it once:

1. Add the supernet to `site_fabric_prefixes` in the NICo site configuration and apply it. NICo then installs a blackhole route for it in every VPC VRF, which keeps VPCs isolated, and creates a provider root IP block named `site-fabric-ipv4-10-182-0-0-16`. NICo recreates that block if it is deleted.
2. Allocate the whole root block to the NICo tenant. NICo can only allocate a size, not a chosen CIDR, so a full grant (`constraintValue: 16`) gives the tenant a derived IP block with exactly the supernet. Every OSAC Subnet prefix is cut from that block.

On **control-plane-2**, authenticate `nicocli` for organization `ncx`. On this lab, `make vault-admin-cert` in the NICo deployment checkout renews the 24-hour CLI certificate. Keep this shell open.

```bash
site=d88d241d-a727-49c9-9fbb-521595a4eaa5
tenant=284a8abb-f12f-45b8-b124-4207c35cefb8
nicocli --org ncx instance-type get fce88359-c3bc-48b7-8029-b0f4466a2538 | jq '{id,name,siteId,status}'
nicocli --org ncx operating-system get 3403dd3c-83c3-474a-b62b-1aeaddf81ac4 |
  jq '{id,name,status,siteAssociations:[.siteAssociations[] | {siteId:.site.id,status}]}'
root=$(nicocli --org ncx ip-block list | jq -er '.[] | select(.name == "site-fabric-ipv4-10-182-0-0-16" and .tenantId == null) | .id')
cat > /tmp/osac-supernet-alloc.json <<EOF
{"name":"osac-tenant1-supernet","siteId":"$site","tenantId":"$tenant",
 "allocationConstraints":[{"resourceType":"IPBlock","resourceTypeId":"$root","constraintType":"Reserved","constraintValue":16}]}
EOF
nicocli --org ncx allocation create --data-file /tmp/osac-supernet-alloc.json
nicocli --org ncx ip-block list |
  jq '[.[] | select(.prefix == "10.182.0.0" and .prefixLength == 16) | {id,name,tenantId,status}]'
```

Expect the Ready `gb300-nvl72` Instance Type and the CentOS operating system synced to its site, and two `10.182.0.0/16` blocks: the root with `tenantId: null` and the derived block of tenant `284a8abb-f12f-45b8-b124-4207c35cefb8`. Skip the `allocation create` if the derived block already exists. The installer checks it and prints this command when it is missing.

Choose **two nonoverlapping CIDRs** inside the supernet: the onboarding default network (`10.182.0.0/24` by default) and this workload, for example `10.182.1.0/24`. OSAC rejects a VirtualNetwork that overlaps an older one, also across OSAC tenants, because all of them share the tenant block.

## 2. OSAC admin · install the NICo deployment

Use a **fresh Launchpad pilot VM or fresh dev-full Kind cluster** with NICo connectivity. The deployment NetworkClass is immutable once created. Keep the previous pilot available for comparison. The VM needs normal dev-full tooling, Docker, uv, Python with PyYAML, jq, and the pilot credential files. See the [dev-full installer guide](../../osac-installer/README.md).

```bash
cd "$HOME/src/osac"
branch=osac-7351-nico-fnn-pilot
git fetch https://github.com/vladikr/osac.git "$branch"
git switch "$branch" || git switch -c "$branch" FETCH_HEAD
git merge --ff-only FETCH_HEAD
export KUBECONFIG="$HOME/.kube/osac-dev-kind-root.kubeconfig"
export KIND_EXPERIMENTAL_PROVIDER=docker
test -s "$HOME/.local/share/nico-pilot/ca-bundle.crt" &&
  test -s "$HOME/.local/share/nico-pilot/ncx-service-secret.txt"
# Optional: the default network is 10.182.0.0/24, a /24 through /28 inside
# the tenant supernet.
# export NICO_PILOT_DEFAULT_CIDR=10.182.0.0/24
make -C osac-installer install-infra PLATFORM=kind PROFILE=dev-full NS=osac
make -C osac-installer install-nico-fabric-pilot PLATFORM=kind PROFILE=dev-full NS=osac
```

For a redeploy on this NICo installation, use the same default CIDR and repeat the last command. The installer builds the branch images, configures AWX and checks the NICo hardware allocation before enabling the network jobs. Allow onboarding to provision the default network. Capture the workload separately using its OSAC UUID.

```bash
helm -n osac status osac | head -n 7
helm -n osac status osac-devstack | head -n 7
kubectl -n osac get deploy osac-operator bmf-operator-controller-manager awx-task
kubectl -n osac get cm osac-network-fabric-manager-nico -o json | jq .data
helm -n osac get values osac -o json | jq .global.networking
bash osac-installer/scripts/dev-full/validate-nico-placement-target.sh --show
kubectl -n osac get cm osac-nico-tenant-bindings -o jsonpath='{.data.bindings\.yaml}'
```

Expected registration is `name=nico`, `capabilities=ipv4`. The private inspector prints the actual NetworkClass, the GB300 pool and the tenant supernet. The binding selects AWX credentials by OSAC tenant, hardware type and site. Its operating-system entry maps `centos-stream-10` to the provider OS.

```json
{"kind":"NetworkClass","id":"<network-class>","fabric_manager":"nico","k8s_manager":null,"defaults":{"subnet_ipv4_cidr":"10.182.0.0/24"},"state":"NETWORK_CLASS_STATE_READY"}
{"kind":"BareMetalInstanceType","id":"nico-gb300-nvl72","pool":{"site_id":"d88d241d-a727-49c9-9fbb-521595a4eaa5","instance_type_id":"fce88359-c3bc-48b7-8029-b0f4466a2538"}}
{"kind":"NICoTenantSupernet","cidr":"10.182.0.0/16"}
```

## 3. Tenant · create a network

On the **pilot VM**, use the tenant's public CLI session. On a fresh session, obtain the CA and log in through the dev-full public endpoint with the browser/device flow as `tenant1_user`. Verify the dev-full hostnames resolve from the VM and the browser used for login.

```bash
kubectl -n osac get cm ca-bundle -o jsonpath='{.data.bundle\.pem}' > "$HOME/.local/share/nico-pilot/osac-ca.pem"
osac login --ca-file "$HOME/.local/share/nico-pilot/osac-ca.pem" --flow device https://fulfillment-api.osac.localhost:8443
osac whoami
osac get baremetalinstancecatalogitems nico-gb300-fnn-pilot
osac describe baremetalinstancetype nico-gb300-nvl72
osac get diskimages centos-stream-10
```

Expect `tenant1`, the published pilot catalog item, the shared arm64 GB300 offering with port `data-0`, and the available tenant image. For a transcript, start `script -q "$HOME/fnn-$(hostname -s)-$(date +%s).log"` in each terminal **before** setting the variables for the recording.

```bash
read -rp 'Workload CIDR inside 10.182.0.0/16 (for example 10.182.1.0/24): ' cidr
demo="fnn-$(date +%m%d-%H%M%S)"
wait_state() {
  local kind=$1 name=$2 wanted=$3 deadline=$((SECONDS + ${4:-900})) state
  while ((SECONDS < deadline)); do
    state=$(osac get "$kind" "$name" -o json | jq -er '.status.state') || return 1
    case "$state" in
      "$wanted") echo "$name $state"; return 0 ;;
      *FAILED*|*ERROR*) echo "$name $state" >&2; return 1 ;;
    esac
    sleep 5
  done
  echo "Timed out waiting for $kind $name ($state)" >&2
  return 1
}
osac create virtualnetwork --name "$demo-vpc" --ipv4-cidr "$cidr" &&
  wait_state virtualnetworks "$demo-vpc" VIRTUAL_NETWORK_STATE_READY
```

```bash
osac create subnet --name "$demo-subnet" --virtual-network "$demo-vpc" --ipv4-cidr "$cidr" &&
  wait_state subnets "$demo-subnet" SUBNET_STATE_READY
read -rp 'CIDR that may SSH to the tray (the address the tray sees for the pilot VM): ' ssh_cidr
osac create securitygroup --name "$demo-sg" --virtual-network "$demo-vpc" \
  --ingress "protocol=tcp,port-from=22,port-to=22,ipv4-cidr=$ssh_cidr" \
  --egress protocol=tcp,port-from=80,port-to=80,ipv4-cidr=0.0.0.0/0 \
  --egress protocol=tcp,port-from=443,port-to=443,ipv4-cidr=0.0.0.0/0 \
  --egress protocol=udp,port-from=53,port-to=53,ipv4-cidr=0.0.0.0/0 \
  --egress protocol=icmp,ipv4-cidr=0.0.0.0/0 &&
  wait_state securitygroups "$demo-sg" SECURITY_GROUP_STATE_READY
vn=$(osac get virtualnetworks "$demo-vpc" -o json | jq -er .id)
subnet=$(osac get subnets "$demo-subnet" -o json | jq -er .id)
sg=$(osac get securitygroups "$demo-sg" -o json | jq -er .id)
```

Here the Subnet uses the whole VirtualNetwork CIDR. A Subnet can also be any range inside it, for example `10.182.1.16/28`; a range outside the VirtualNetwork fails. A VirtualNetwork outside the supernet, or overlapping an older one, reaches `VIRTUAL_NETWORK_STATE_FAILED` before NICo creates anything for it.

NICo enforces the security group on the tray's DPU as one NSG per bare-metal instance, the union of its groups, attached once the instance is Ready. NICo makes only egress TCP/UDP rules with ports stateful, so:

- every ingress rule gets a reply rule (egress from the same ports to the same CIDR), and egress ICMP gets an inbound ICMP reply rule;
- a rule with protocol `all`, or TCP/UDP without ports, cannot be enforced: the security group reaches `SECURITY_GROUP_STATE_FAILED` and `osac describe securitygroup` shows why. The NetworkClass default group (`egress all`) is such a group;
- one NSG expands to at most 200 DPU rules (ports × prefixes, reply rules included).

VM and cluster attachments to this site's FNN subnet are outside the implemented path.

## 4. Admin and site operator · prove the network exists before compute

**Pilot VM.** Inspect the two Kubernetes CRs by OSAC UUID. Save the CR names for cleanup.

```bash
cr_for() {
  kubectl -n osac get "$1" -l "osac.openshift.io/$2-uuid=$3" -o json |
    jq -er 'select(.items | length == 1) | .items[0].metadata.name'
}
vncr=$(cr_for virtualnetwork virtualnetwork "$vn")
sncr=$(cr_for subnet subnet "$subnet")
sgcr=$(cr_for securitygroup securitygroup "$sg")
for obj in "virtualnetwork/$vncr" "subnet/$sncr"; do
  kubectl -n osac get "$obj" -o json |
    jq '{kind,phase:.status.phase,backendNetworkId:.status.backendNetworkId,nico:.status.nico,
         jobs:[.status.provisioningJobs[]? | {jobID,state}]}'
done
kubectl -n osac get securitygroup "$sgcr" -o json | jq '.status.conditions'
```

Expected abbreviated output. The two occurrences of `<vpc>` and of `<block>` refer to the same NICo UUIDs. `<block>` is the tenant block of the supernet, shared by every OSAC network of the site.

```text
VirtualNetwork  Ready  backendNetworkId=<vpc>
  nico: {siteId:<site>, tenantId:<NICo tenant>, vpcId:<vpc>,
         ipBlockId:<block>, observedCidr:<workload CIDR>}
Subnet          Ready  backendNetworkId=<prefix>
  nico: {siteId:<site>, tenantId:<NICo tenant>, vpcId:<vpc>, vpcPrefixId:<prefix>,
         ipBlockId:<block>, observedCidr:<workload CIDR>}
```

**NICo hub.** Copy the two provider IDs from CR status into this terminal. Read both objects while there is still no demo BMI.

```bash
read -rp 'VPC ID from VirtualNetwork status: ' vpc
read -rp 'Prefix ID from Subnet status: ' prefix
nicocli --org ncx vpc get "$vpc" | jq '{id,siteId,tenantId,status,routingProfile,networkVirtualizationType,labels}'
nicocli --org ncx vpc-prefix list | jq --arg id "$prefix" \
  '[.[] | select(.id == $id) | {id,name,status,vpcId,siteId,prefix,ipBlockId}]'
```

Expect a Ready `FNN` VPC with routing profile `external`, ownership label `osacVirtualNetworkId=<vn>`, and one matching Ready prefix with `name=osac-<subnet>` and `ipBlockId=<block>`. Each provider object has an owning OSAC network CR. These CRs replace the earlier pilot's separate network records.

## 5. Tenant · request the tray and log in

**Pilot VM.** This command allocates a real machine. Use the public key from the key pair you will use to log in.

```bash
key="$HOME/.ssh/nico-fnn-pilot"
mkdir -p "$HOME/.ssh"
if [[ ! -e "$key" && ! -e "$key.pub" ]]; then ssh-keygen -q -t ed25519 -N '' -f "$key"; fi
catalog=$(osac get baremetalinstancecatalogitems nico-gb300-fnn-pilot -o json | jq -er .id)
osac create baremetalinstance --name "$demo" --catalog-item "$catalog" \
  --instance-type nico-gb300-nvl72 --disk-image centos-stream-10 --ssh-key "$(cat "$key.pub")" \
  --network-attachment "subnet=$subnet,interface=data-0,primary,security-groups=$sg"
bmi=$(osac get baremetalinstances "$demo" -o json | jq -er .id)
wait_state baremetalinstances "$bmi" BARE_METAL_INSTANCE_STATE_RUNNING 2700
kubectl -n osac get baremetalinstance "bmi-$bmi" -o json |
  jq '{phase:.status.phase,site:.metadata.annotations["osac.openshift.io/placement-site-id"],
       pool:.metadata.annotations["osac.openshift.io/placement-nico-instance-type-id"],
       nicoInstanceID:.status.nicoInstanceID,nicoMachineID:.status.nicoMachineID,
       jobs:[.status.provisioningJobs[]? | {jobID,type,state}]}'
osac get baremetalinstances "$bmi" -o json | jq '{id,state:.status.state,interfaces:.status.network_attachment_statuses}'
```

Expect the Kubernetes BMI to show `Ready`, a successful provision job, the mapped pool and the selected machine. OSAC reports a primary `data-0` attachment on `<subnet>`. The earlier hardware run took about 18 minutes from NICo creation to boot completion.

**NICo hub.** Compare the instance to the VPC and prefix recorded in scene 4.

```bash
read -rp 'NICo instance ID from the BMI: ' instance
actual=$(nicocli --org ncx instance get "$instance")
jq -e --arg v "$vpc" --arg p "$prefix" 'select(.status == "Ready" and .vpcId == $v and
  any(.interfaces[]; .isPhysical and .vpcPrefixId == $p)) |
  {id,machineId,instanceTypeId,operatingSystemId,vpcId,interfaces:[.interfaces[] | {ipAddresses,vpcPrefixId}]}' <<<"$actual"
machine=$(jq -er .machineId <<<"$actual")
```

**Pilot VM.** Use the IP reported by OSAC. It should match the NICo interface above.

```bash
ip=$(osac get baremetalinstances "$bmi" -o json |
  jq -er '.status.network_attachment_statuses[] | select(.primary) | .ip_address')
ssh -i "$key" -o BatchMode=yes -o ConnectTimeout=8 -o StrictHostKeyChecking=accept-new "cloud-user@$ip" \
  'hostname; . /etc/os-release; echo "$PRETTY_NAME"; uname -m'
```

Expected guest output is `osac-<Kubernetes BMI UID>`, `CentOS Stream 10 (Coughlan)`, and `aarch64`.

## 6. Verify deletion by ownership

**Pilot VM.** Release the machine and wait for deprovisioning.

```bash
osac delete baremetalinstances "$bmi" &&
  kubectl -n osac wait --for=delete "baremetalinstance/bmi-$bmi" --timeout=45m
```

**NICo hub.** Expect an empty instance result, a machine returning to `Ready` with `instanceId=null`, and the workload prefix still present. The tenant owns the network independently of the machine.

```bash
nicocli --org ncx instance list | jq --arg id "$instance" '[.[] | select(.id == $id) | .id]'
nicocli machine get "$machine" | jq '{id,status,instanceId}'
nicocli --org ncx vpc-prefix list | jq --arg id "$prefix" '[.[] | select(.id == $id) | {id,status}]'
```

**Pilot VM.** Delete this run's security group, subnet and virtual network in order. If the API still sees the previous object's deletion in progress, let Fulfillment finish and repeat the rejected command.

```bash
osac delete securitygroups "$sg" && kubectl -n osac wait --for=delete "securitygroup/$sgcr" --timeout=15m
osac delete subnets "$subnet" && kubectl -n osac wait --for=delete "subnet/$sncr" --timeout=15m
osac delete virtualnetworks "$vn" && kubectl -n osac wait --for=delete "virtualnetwork/$vncr" --timeout=15m
```

**NICo hub.** Both queries should return `[]`. The onboarding default network has different IDs and remains available, and so does the tenant supernet block.

```bash
nicocli --org ncx vpc-prefix list | jq --arg id "$prefix" '[.[] | select(.id == $id) | .id]'
nicocli --org ncx vpc list | jq --arg id "$vpc" '[.[] | select(.id == $id) | .id]'
```
