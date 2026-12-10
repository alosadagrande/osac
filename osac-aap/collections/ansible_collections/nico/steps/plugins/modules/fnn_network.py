#!/usr/bin/python
"""Create or remove the NICo object owned by one OSAC networking CR."""

import os
import time
from urllib.parse import quote

from ansible.module_utils.basic import AnsibleModule
from ansible_collections.nico.steps.plugins.module_utils.fnn import (
    NicoClient, NicoError, NicoHTTPError, _named_prefixes, _stable_vpc_id,
    check_network_overlap, ensure_prefix, ensure_vpc, find_tenant_block, get_or_none,
    validate_subnet_block, validate_vn_cidr,
)


DOCUMENTATION = r"""
---
module: fnn_network
short_description: Reconcile the NICo FNN VPC or prefix owned by an OSAC network resource
description:
  - Verifies provider identity and waits for creation or deletion at the configured site.
  - A VirtualNetwork must be inside the tenant supernet and must not overlap
    an older NICo VirtualNetwork. It owns an FNN VPC; its NICo IP Block is the
    tenant block that the provider allocated for the supernet.
  - A Subnet must be inside its VirtualNetwork. It owns a VPC Prefix with its
    exact CIDR, cut from that IP Block.
options:
  resource:
    description: Current OSAC Kubernetes resource including metadata, spec and status.
    required: true
    type: dict
  kind:
    description: Kind of the owning OSAC resource.
    choices: [VirtualNetwork, Subnet]
    required: true
    type: str
  state:
    description: Desired provider object state.
    choices: [present, absent]
    required: true
    type: str
  parent_network:
    description:
      - NICo identity of the parent VirtualNetwork (its C(status.nico)).
      - Required for a Subnet.
    type: dict
    default: {}
  peer_networks:
    description:
      - VirtualNetwork resources of this OSAC installation, to reject an
        overlapping VirtualNetwork.
    type: list
    elements: dict
    default: []
"""


def remove(client, path, obj):
    if obj is None:
        return
    if obj.get("status") != "Deleting":
        try:
            client.request("tenant", "DELETE", path)
        except NicoHTTPError as error:
            if error.status != 404:
                raise
    deadline = time.monotonic() + client.params["timeout"]
    while get_or_none(client, "tenant", path) is not None:
        if time.monotonic() >= deadline:
            raise NicoError("NICo has not confirmed deletion")
        time.sleep(client.params["poll_interval"])


def _parent_block(identity, state, saved, parent):
    # A Subnet cuts its prefix from the IP Block of its VirtualNetwork. On
    # delete the parent can already be gone, so fall back to the saved block.
    if all(parent.get(k) == identity[k] for k in ("siteId", "tenantId", "vpcId")) and parent.get("ipBlockId"):
        return parent["ipBlockId"]
    if state == "absent" and saved.get("ipBlockId"):
        return saved["ipBlockId"]
    raise NicoError("parent VirtualNetwork has no NICo IP Block for the configured tenant, site and VPC")


def reconcile(client, kind, state, saved, parent=None, peers=None):
    p = client.params
    parent = parent or {}
    vpc_id = _stable_vpc_id(p["osac_tenant_id"], p["osac_virtual_network_id"], p["site_id"])
    identity = {"siteId": p["site_id"], "tenantId": p["tenant_id"], "vpcId": vpc_id}
    if kind == "Subnet":
        identity.update(ipBlockId=_parent_block(identity, state, saved, parent),
                        observedCidr=p["osac_subnet_cidr"])
    if saved and any(saved.get(k) != v for k, v in identity.items()):
        raise NicoError("saved network identity differs from the configured tenant, site or network")

    if state == "present" and kind == "VirtualNetwork":
        network = validate_vn_cidr(p["osac_virtual_network_cidr"], p["tenant_supernet"])
        check_network_overlap(network, p["osac_resource_uid"], p["osac_resource_created"], peers or [])
        ip_block_id = find_tenant_block(client, p["tenant_supernet"])
        if saved.get("ipBlockId") and saved["ipBlockId"] != ip_block_id:
            raise NicoError("NICo IP Block differs from saved provider identity")
        ensure_vpc(client, create=True)
        return dict(identity, ipBlockId=ip_block_id, observedCidr=str(network))
    if state == "present":
        if not parent.get("observedCidr"):
            raise NicoError("parent VirtualNetwork has no observed CIDR")
        ensure_vpc(client, create=False)
        subnet = validate_subnet_block(client, identity["ipBlockId"], parent["observedCidr"])
        identity["vpcPrefixId"] = ensure_prefix(client, vpc_id, identity["ipBlockId"], subnet,
                                                saved.get("vpcPrefixId"))
        return identity

    vpc_path = "vpc/" + vpc_id
    vpc = get_or_none(client, "tenant", vpc_path)
    if vpc is not None and (
        vpc.get("id") != vpc_id or vpc.get("siteId") != p["site_id"]
        or vpc.get("tenantId") != p["tenant_id"] or vpc.get("networkVirtualizationType") != "FNN"
        or (vpc.get("labels") or {}).get("osacTenant") != p["osac_tenant_id"]
        or (vpc.get("labels") or {}).get("osacVirtualNetworkId") != p["osac_virtual_network_id"]
    ):
        raise NicoError("refusing to remove a network with different ownership")
    if kind == "VirtualNetwork":
        remove(client, vpc_path, vpc)
        return {}
    name = "osac-" + p["osac_subnet_id"]
    matches = _named_prefixes(client, vpc_id, name) if vpc else []
    keys = {row["id"] for row in matches}
    if saved.get("vpcPrefixId"):
        keys.add(saved["vpcPrefixId"])
    if len(keys) > 1:
        raise NicoError("ambiguous NICo prefix ownership")
    if keys:
        path = "vpc-prefix/" + quote(keys.pop(), safe="")
        prefix = get_or_none(client, "tenant", path)
        if prefix and (not vpc or prefix.get("name") != name or prefix.get("vpcId") != vpc_id or
                       prefix.get("siteId") != p["site_id"] or prefix.get("ipBlockId") != identity["ipBlockId"]
                       or prefix.get("prefix") != p["osac_subnet_cidr"]):
            raise NicoError("refusing to remove a prefix with different ownership or CIDR")
        remove(client, path, prefix)
    return {}


def main():
    module = AnsibleModule(argument_spec={
        "resource": {"type": "dict", "required": True},
        "kind": {"type": "str", "choices": ["VirtualNetwork", "Subnet"], "required": True},
        "state": {"type": "str", "choices": ["present", "absent"], "required": True},
        "parent_network": {"type": "dict", "default": {}},
        "peer_networks": {"type": "list", "elements": "dict", "default": []},
    })
    resource = module.params["resource"]
    kind, state = module.params["kind"], module.params["state"]
    try:
        env = {key: os.environ["NICO_BMAAS_" + key.upper()] for key in (
            "api_url", "token_url", "tenant_org", "tenant_id", "osac_tenant_id",
            "site_id", "routing_profile", "tenant_supernet",
        )}
        metadata = resource["metadata"]
        labels = metadata["labels"]
        if metadata["annotations"]["osac.openshift.io/tenant"] != env["osac_tenant_id"]:
            raise NicoError("resource tenant differs from the authorized NICo binding")
        env.update(
            token_host=os.getenv("NICO_BMAAS_TOKEN_HOST", ""), allow_http=False,
            tenant_auth={"client_id": os.environ["NICO_BMAAS_TENANT_CLIENT_ID"],
                         "client_secret": os.environ["NICO_BMAAS_TENANT_CLIENT_SECRET"]},
            timeout=600, poll_interval=5,
        )
        if kind == "Subnet":
            env.update(osac_virtual_network_id=resource["spec"]["virtualNetwork"],
                       osac_subnet_id=labels["osac.openshift.io/subnet-uuid"],
                       osac_subnet_cidr=resource["spec"]["ipv4Cidr"])
        else:
            env.update(osac_virtual_network_id=labels["osac.openshift.io/virtualnetwork-uuid"],
                       osac_virtual_network_cidr=resource["spec"]["ipv4Cidr"],
                       osac_resource_uid=metadata["uid"],
                       osac_resource_created=metadata["creationTimestamp"])
        if any(not value for key, value in env.items() if key not in ("allow_http", "token_host")):
            raise NicoError("NICo provider configuration or resource identity is incomplete")
        identity = reconcile(NicoClient(env), kind, state, resource.get("status", {}).get("nico") or {},
                             module.params["parent_network"], module.params["peer_networks"])
        module.exit_json(network=identity)
    except (KeyError, NicoError) as error:
        module.fail_json(msg=str(error))


if __name__ == "__main__":
    main()
