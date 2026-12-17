"""FNN realization must use exact OSAC CIDRs and stable ownership."""

import importlib.util
from pathlib import Path
from urllib.parse import parse_qs

import pytest


MODULE_PATH = (
    Path(__file__).resolve().parents[2]
    / "collections/ansible_collections/nico/steps/plugins/modules/bare_metal_instance.py"
)
SPEC = importlib.util.spec_from_file_location("nico_fnn_bmi", MODULE_PATH)
nico = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(nico)


def params(**overrides):
    values = {
        "osac_tenant_id": "tenant1",
        "osac_virtual_network_id": "01a1a8f1-de09-7d30-90ab-53e334041385",
        "osac_subnet_id": "01a1a8f2-22c6-7324-9e28-8e38fd878f3e",
        "osac_subnet_cidr": "10.182.1.16/28",
        "osac_virtual_network_cidr": "10.182.1.0/24",
        "osac_resource_uid": "vn-uid",
        "osac_resource_created": "2026-12-10T10:00:00Z",
        "tenant_supernet": "10.182.0.0/16",
        "site_id": "site-id",
        "ip_block_id": "",
        "tenant_id": "nico-tenant-id",
        "vpc_id": "",
        "vpc_prefix_id": "",
        "subnet_id": "",
        "flat_ipv4_cidr": "",
        "routing_profile": "external",
        "timeout": 1,
        "poll_interval": 1,
    }
    values.update(overrides)
    return values


class FakeClient:
    """A NICo Site where the provider allocated the whole tenant supernet to the tenant."""

    def __init__(self, parameters):
        self.params = parameters
        self.vpc = None
        self.prefix = None
        self.posts = []
        self.deletes = []
        self.blocks = {
            "site-fabric-root": {"id": "site-fabric-root", "name": "site-fabric-ipv4-10-182-0-0-16",
                                 "status": "Ready", "siteId": "site-id", "tenantId": None,
                                 "prefix": "10.182.0.0", "prefixLength": 16},
            "tenant-block-id": {"id": "tenant-block-id", "name": "site-fabric-ipv4-10-182-0-0-16",
                                "status": "Ready", "siteId": "site-id", "tenantId": "nico-tenant-id",
                                "prefix": "10.182.0.0", "prefixLength": 16},
        }

    def request(self, scope, method, path, body=None):
        assert scope == "tenant"
        if method == "GET" and path.startswith("ipblock?"):
            site = parse_qs(path.split("?", 1)[1])["siteId"][0]
            return 200, [block for block in self.blocks.values() if block["siteId"] == site]
        if method == "GET" and path.startswith("ipblock/"):
            if path.split("/", 1)[1] in self.blocks:
                return 200, self.blocks[path.split("/", 1)[1]]
            raise nico.NicoHTTPError(404, "not found")
        if method == "DELETE":
            self.deletes.append(path.split("/", 1)[0])
            if path.startswith("vpc-prefix/"):
                self.prefix = None
            elif path.startswith("vpc/"):
                assert self.prefix is None
                self.vpc = None
            return 204, None
        if method == "GET" and path.startswith("vpc-prefix?"):
            return 200, [self.prefix] if self.prefix else []
        if method == "GET" and path.startswith("vpc-prefix/"):
            if self.prefix:
                return 200, self.prefix
            raise nico.NicoHTTPError(404, "not found")
        if method == "GET" and path.startswith("vpc/"):
            if self.vpc:
                return 200, self.vpc
            raise nico.NicoHTTPError(404, "not found")
        if method == "POST" and path == "vpc":
            self.posts.append((path, body))
            self.vpc = {**body, "tenantId": "nico-tenant-id", "status": "Ready"}
            return 201, self.vpc
        if method == "POST" and path == "vpc-prefix":
            self.posts.append((path, body))
            self.prefix = {**body, "id": "prefix-id", "siteId": "site-id", "status": "Ready"}
            return 201, self.prefix
        raise AssertionError((scope, method, path, body))


def manager():
    from ansible_collections.nico.steps.plugins.modules import fnn_network
    return fnn_network


def peer(name, cidr, created, uid=None, phase="Ready", strategy="nico", deleting=False):
    metadata = {"name": name, "uid": uid or name, "creationTimestamp": created,
                "annotations": {"osac.openshift.io/implementation-strategy": strategy}}
    if deleting:
        metadata["deletionTimestamp"] = "2026-12-10T11:00:00Z"
    return {"metadata": metadata, "spec": {"ipv4Cidr": cidr}, "status": {"phase": phase}}


def test_virtual_network_uses_the_tenant_supernet_block():
    client = FakeClient(params())

    vpc = manager().reconcile(client, "VirtualNetwork", "present", {})

    assert [path for path, _ in client.posts] == ["vpc"]
    assert vpc == {"siteId": "site-id", "tenantId": "nico-tenant-id", "vpcId": client.vpc["id"],
                   "ipBlockId": "tenant-block-id", "observedCidr": "10.182.1.0/24"}
    assert manager().reconcile(client, "VirtualNetwork", "present", vpc) == vpc
    assert len(client.posts) == 1


@pytest.mark.parametrize("cidr", ["10.181.5.0/24", "10.182.1.0/7", "10.182.1.1/24", "fd00::/64"])
def test_virtual_network_outside_the_supernet_makes_no_nico_call(cidr):
    client = FakeClient(params(osac_virtual_network_cidr=cidr))
    client.request = None

    with pytest.raises(nico.NicoError, match="supernet|prefix length|canonical"):
        manager().reconcile(client, "VirtualNetwork", "present", {})


def test_virtual_network_needs_the_provider_allocation():
    client = FakeClient(params())
    del client.blocks["tenant-block-id"]

    with pytest.raises(nico.NicoError, match="no Ready IP Block for the tenant supernet 10.182.0.0/16"):
        manager().reconcile(client, "VirtualNetwork", "present", {})
    assert client.posts == []


def test_virtual_network_rejects_ambiguous_tenant_blocks():
    client = FakeClient(params())
    client.blocks["second"] = dict(client.blocks["tenant-block-id"], id="second")

    with pytest.raises(nico.NicoError, match="multiple NICo tenant IP Blocks"):
        manager().reconcile(client, "VirtualNetwork", "present", {})


def test_overlapping_virtual_networks_keep_the_oldest():
    older = peer("older", "10.182.1.0/25", "2026-12-10T09:00:00Z")
    newer = peer("newer", "10.182.1.128/25", "2026-12-10T11:00:00Z")
    client = FakeClient(params())

    with pytest.raises(nico.NicoError, match="overlaps an existing VirtualNetwork$"):
        manager().reconcile(client, "VirtualNetwork", "present", {}, peers=[older, newer])
    assert client.posts == []
    # The same VirtualNetwork wins against a newer one.
    vpc = manager().reconcile(client, "VirtualNetwork", "present", {}, peers=[newer])
    assert vpc["observedCidr"] == "10.182.1.0/24"


def test_same_creation_time_is_ordered_by_uid():
    client = FakeClient(params())
    same_time = "2026-12-10T10:00:00Z"

    with pytest.raises(nico.NicoError, match="overlaps"):
        manager().reconcile(client, "VirtualNetwork", "present", {},
                            peers=[peer("a", "10.182.1.0/24", same_time, uid="a-uid")])
    manager().reconcile(client, "VirtualNetwork", "present", {},
                        peers=[peer("z", "10.182.1.0/24", same_time, uid="z-uid")])


@pytest.mark.parametrize("ignored", [
    peer("failed", "10.182.1.0/24", "2026-12-10T09:00:00Z", phase="Failed"),
    peer("deleting", "10.182.1.0/24", "2026-12-10T09:00:00Z", deleting=True),
    peer("cudn", "10.182.1.0/24", "2026-12-10T09:00:00Z", strategy="cudn_net"),
    peer("self", "10.182.1.0/24", "2026-12-10T09:00:00Z", uid="vn-uid"),
    peer("apart", "10.182.2.0/24", "2026-12-10T09:00:00Z"),
])
def test_virtual_network_ignores_peers_that_reserve_no_range(ignored):
    client = FakeClient(params())

    manager().reconcile(client, "VirtualNetwork", "present", {}, peers=[ignored])
    assert [path for path, _ in client.posts] == ["vpc"]


def test_creates_exact_prefix_once_and_reuses_it():
    client = FakeClient(params())

    vpc = manager().reconcile(client, "VirtualNetwork", "present", {})
    first = manager().reconcile(client, "Subnet", "present", {}, vpc)
    second = manager().reconcile(client, "Subnet", "present", first, vpc)

    assert first == second
    assert (first["vpcId"], first["vpcPrefixId"], first["ipBlockId"]) == (client.vpc["id"], "prefix-id", "tenant-block-id")
    assert [path for path, _ in client.posts] == ["vpc", "vpc-prefix"]
    assert client.posts[0][1]["networkVirtualizationType"] == "FNN"
    assert client.posts[0][1]["labels"] == {
        "osacTenant": "tenant1", "osacVirtualNetworkId": client.params["osac_virtual_network_id"]}
    assert client.posts[1][1] == {
        "name": "osac-" + client.params["osac_subnet_id"],
        "vpcId": client.vpc["id"], "ipBlockId": "tenant-block-id", "prefix": "10.182.1.16/28"}


def test_subnet_outside_its_virtual_network_is_rejected_before_any_create():
    client = FakeClient(params(osac_subnet_cidr="10.182.2.0/28"))
    vpc = manager().reconcile(client, "VirtualNetwork", "present", {})

    with pytest.raises(nico.NicoError, match="outside its VirtualNetwork CIDR 10.182.1.0/24"):
        manager().reconcile(client, "Subnet", "present", {}, vpc)
    assert [path for path, _ in client.posts] == ["vpc"]


@pytest.mark.parametrize("change", [{"vpcId": "another-vpc"}, {"ipBlockId": ""}])
def test_subnet_rejects_a_parent_from_another_network(change):
    client = FakeClient(params())
    vpc = manager().reconcile(client, "VirtualNetwork", "present", {})

    with pytest.raises(nico.NicoError, match="no NICo IP Block"):
        manager().reconcile(client, "Subnet", "present", {}, dict(vpc, **change))


def test_rejects_vpc_with_different_osac_owner():
    client = FakeClient(params())
    vpc_id = nico._stable_vpc_id("tenant1", client.params["osac_virtual_network_id"], "site-id")
    client.vpc = {
        "id": vpc_id, "name": "osac-" + client.params["osac_virtual_network_id"],
        "labels": {"osacTenant": "someone-else"}, "tenantId": "nico-tenant-id",
        "siteId": "site-id", "networkVirtualizationType": "FNN", "status": "Ready"}
    with pytest.raises(nico.NicoError, match="identity, owner"):
        manager().reconcile(client, "VirtualNetwork", "present", {})
    assert client.posts == []


def test_ambiguous_vpc_create_is_recovered_by_stable_id():
    client = FakeClient(params())
    original = client.request

    def uncertain(scope, method, path, body=None):
        if (method, path) == ("POST", "vpc"):
            original(scope, method, path, body)
            raise nico.NicoError("connection closed")
        return original(scope, method, path, body)

    client.request = uncertain
    assert manager().reconcile(client, "VirtualNetwork", "present", {})["vpcId"] == client.vpc["id"]
    assert [path for path, _ in client.posts] == ["vpc"]


def test_rejects_mismatched_existing_prefix():
    client = FakeClient(params())
    vpc = manager().reconcile(client, "VirtualNetwork", "present", {})
    manager().reconcile(client, "Subnet", "present", {}, vpc)
    client.prefix["prefix"] = "10.182.1.32/28"
    with pytest.raises(nico.NicoError, match="exact CIDR"):
        manager().reconcile(client, "Subnet", "present", {}, vpc)
    assert [path for path, _ in client.posts] == ["vpc", "vpc-prefix"]


def test_instance_create_uses_the_fabric_managed_prefix():
    class InstanceClient(FakeClient):
        def request(self, scope, method, path, body=None):
            if (method, path) == ("GET", "instance/type/type-id"):
                return 200, {"siteId": "site-id", "status": "Ready"}
            if (method, path) == ("GET", "operating-system/os-id"):
                return 200, {
                    "id": "os-id", "status": "Ready", "type": "TemplatedIpxe",
                    "ipxeTemplateParameters": [{"value": "nocloud-net;s=${tenant-cloudinit-url}"}],
                    "siteAssociations": [{"site": {"id": "site-id"}, "status": "Synced"}],
                }
            if (method, path) == ("GET", "instance?name=osac-bmi-uid"):
                return 200, []
            if (method, path) == ("POST", "instance"):
                self.posts.append((path, body))
                return 201, {"id": "instance-id"}
            if (method, path) == ("GET", "instance/instance-id"):
                return 200, {
                    "id": "instance-id", "status": "Ready", "tenantId": "nico-tenant-id",
                    "vpcId": self.vpc["id"], "instanceTypeId": "type-id", "machineId": "machine-id",
                    "labels": {"osacBmiUid": "bmi-uid"},
                    "interfaces": [{"vpcPrefixId": "prefix-id", "ipAddresses": ["10.182.1.17"]}],
                }
            return super().request(scope, method, path, body)

    client = InstanceClient(params(
        name="osac-bmi-uid", bmi_uid="bmi-uid", instance_type_id="type-id",
        target_machine_id="", fnn_managed=True, network_virtualization_type="FNN",
        operating_system_id="os-id", user_data="", ssh_public_key="",
        phone_home_enabled=True, instance_id="", machine_id="", create_allowed=True))
    vpc = manager().reconcile(client, "VirtualNetwork", "present", {})
    subnet = manager().reconcile(client, "Subnet", "present", {}, vpc)
    client.params.update(vpc_id=subnet["vpcId"], vpc_prefix_id=subnet["vpcPrefixId"],
                         ip_block_id=vpc["ipBlockId"])
    client.posts.clear()

    result = nico.ensure_present(client)

    assert result["vpc_id"] == client.vpc["id"]
    assert result["vpc_prefix_id"] == "prefix-id"
    assert result["ip_address"] == "10.182.1.17"
    assert [path for path, _ in client.posts] == ["instance"]
    assert client.posts[-1][1]["interfaces"] == [{"isPhysical": True, "vpcPrefixId": "prefix-id"}]

    client.params["ip_block_id"] = "another-block"
    with pytest.raises(nico.NicoError, match="does not match the Ready OSAC Subnet"):
        nico.ensure_present(client)


def test_fabric_manager_owns_each_resource_lifecycle():
    fnn = manager()
    client = FakeClient(params())

    with pytest.raises(nico.NicoError, match="no NICo IP Block"):
        fnn.reconcile(client, "Subnet", "present", {}, {})
    assert client.posts == []
    vpc = fnn.reconcile(client, "VirtualNetwork", "present", {})
    assert client.prefix is None
    subnet = fnn.reconcile(client, "Subnet", "present", {}, vpc)
    assert subnet["vpcId"] == vpc["vpcId"]
    assert subnet["observedCidr"] == client.params["osac_subnet_cidr"]
    assert fnn.reconcile(client, "Subnet", "present", subnet, vpc) == subnet
    assert len(client.posts) == 2
    with pytest.raises(nico.NicoError, match="saved network identity"):
        fnn.reconcile(client, "Subnet", "absent", dict(subnet, siteId="another-site"), vpc)
    # The parent can be gone on delete; the saved block still proves ownership.
    fnn.reconcile(client, "Subnet", "absent", subnet, {})
    fnn.reconcile(client, "Subnet", "absent", subnet, {})
    assert client.vpc
    fnn.reconcile(client, "VirtualNetwork", "absent", vpc)
    fnn.reconcile(client, "VirtualNetwork", "absent", vpc)
    assert client.vpc is None
    # Deleting a VirtualNetwork never touches the provider's supernet block.
    assert client.deletes == ["vpc-prefix", "vpc"]
    assert set(client.blocks) == {"site-fabric-root", "tenant-block-id"}


def test_virtual_network_from_an_earlier_release_can_be_deleted():
    client = FakeClient(params())
    vpc = manager().reconcile(client, "VirtualNetwork", "present", {})
    # status.nico written before the VirtualNetwork had a block or CIDR.
    legacy = {key: vpc[key] for key in ("siteId", "tenantId", "vpcId")}
    manager().reconcile(client, "VirtualNetwork", "absent", legacy)
    assert client.vpc is None


def test_bmi_enforces_its_security_groups_and_releases_the_nsg():
    class NsgInstanceClient(FakeClient):
        """The Instance becomes Ready; an attached NSG is applied on the next read."""

        def __init__(self, parameters):
            super().__init__(parameters)
            self.nsgs = {}
            self.instance = None

        def request(self, scope, method, path, body=None):
            if (method, path) == ("GET", "instance/type/type-id"):
                return 200, {"siteId": "site-id", "status": "Ready"}
            if (method, path) == ("GET", "operating-system/os-id"):
                return 200, {
                    "id": "os-id", "status": "Ready", "type": "TemplatedIpxe",
                    "ipxeTemplateParameters": [{"value": "nocloud-net;s=${tenant-cloudinit-url}"}],
                    "siteAssociations": [{"site": {"id": "site-id"}, "status": "Synced"}],
                }
            if (method, path) == ("GET", "instance?name=osac-bmi-uid"):
                return 200, []
            if (method, path) == ("POST", "instance"):
                self.posts.append((path, body))
                self.instance = {
                    "id": "instance-id", "status": "Ready", "tenantId": "nico-tenant-id",
                    "vpcId": self.vpc["id"], "instanceTypeId": "type-id", "machineId": "machine-id",
                    "labels": {"osacBmiUid": "bmi-uid"}, "networkSecurityGroupId": None,
                    "interfaces": [{"vpcPrefixId": "prefix-id", "ipAddresses": ["10.182.1.17"]}],
                }
                return 201, {"id": "instance-id"}
            if path == "instance/instance-id":
                if self.instance is None:
                    raise nico.NicoHTTPError(404, "not found")
                if method == "PATCH":
                    self.posts.append(("instance-nsg", body))
                    self.instance["networkSecurityGroupId"] = body["networkSecurityGroupId"]
                    self.instance["networkSecurityGroupPropagationDetails"] = {"status": "Synchronizing"}
                elif method == "DELETE":
                    self.instance = None
                    return 202, None
                elif self.instance.get("networkSecurityGroupId"):
                    self.instance["networkSecurityGroupPropagationDetails"] = {
                        "status": "Synchronized", "detailedStatus": "Full"}
                return 200, self.instance
            if (method, path) == ("GET", "machine/machine-id"):
                assert scope == "provider"
                return 200, {"id": "machine-id", "status": "Ready", "instanceId": None, "health": {"alerts": []}}
            if path.startswith("network-security-group"):
                key = path.partition("/")[2]
                if method == "POST":
                    self.posts.append((path, body))
                    self.nsgs[body["id"]] = {**body, "tenantId": "nico-tenant-id", "status": "Pending"}
                    return 201, self.nsgs[body["id"]]
                if key not in self.nsgs:
                    raise nico.NicoHTTPError(404, "not found")
                if method == "DELETE":
                    if self.instance:
                        raise nico.NicoHTTPError(412, "attached")
                    del self.nsgs[key]
                    return 202, None
                return 200, self.nsgs[key]
            return super().request(scope, method, path, body)

    client = NsgInstanceClient(params(
        name="osac-bmi-uid", bmi_uid="bmi-uid", instance_type_id="type-id",
        target_machine_id="", fnn_managed=True, network_virtualization_type="FNN",
        operating_system_id="os-id", user_data="", ssh_public_key="",
        phone_home_enabled=True, instance_id="", machine_id="", create_allowed=True,
        nsg_max_rules=200, nsg_timeout=5,
        security_groups=[{"id": "sg-ssh", "ingress": [
            {"protocol": "tcp", "portFrom": 22, "portTo": 22, "sourceCidr": "10.180.0.0/16"}]}]))
    original_request = client.request

    def request(scope, method, path, body=None):
        # The machine lookup on delete uses the provider scope.
        if path == "machine/machine-id":
            return original_request("provider", method, path, body)
        assert scope == "tenant", (scope, method, path)
        return original_request(scope, method, path, body)

    vpc = manager().reconcile(client, "VirtualNetwork", "present", {})
    subnet = manager().reconcile(client, "Subnet", "present", {}, vpc)
    client.params.update(vpc_id=subnet["vpcId"], vpc_prefix_id=subnet["vpcPrefixId"], ip_block_id=vpc["ipBlockId"])
    client.posts.clear()
    client.request = request

    result = nico.ensure_present(client)

    nsg_id = nico.stable_nsg_id("nico-tenant-id", "bmi-uid", "site-id")
    assert result["nsg_id"] == nsg_id
    # The NSG is created and attached only after the Instance is Ready.
    assert [path for path, _ in client.posts] == ["instance", "network-security-group", "instance-nsg"]
    assert client.posts[0][1].get("networkSecurityGroupId") is None
    assert client.nsgs[nsg_id]["rules"][0]["sourcePrefix"] == "10.180.0.0/16"

    client.params.update(instance_id="instance-id", machine_id="machine-id")
    nico.ensure_absent(client)
    assert client.instance is None
    assert client.nsgs == {}
