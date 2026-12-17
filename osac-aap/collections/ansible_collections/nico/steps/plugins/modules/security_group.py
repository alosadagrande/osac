#!/usr/bin/python
"""Validate an OSAC SecurityGroup for NICo and refresh the NSGs of its BMIs."""

import os

from ansible.module_utils.basic import AnsibleModule
from ansible_collections.nico.steps.plugins.module_utils.fnn import NicoClient, NicoError, get_or_none
from ansible_collections.nico.steps.plugins.module_utils.nsg import (
    MAX_EXPANDED_RULES, NsgTranslationError, translate_security_groups,
)
from ansible_collections.nico.steps.plugins.module_utils.nsg_api import ensure_nsg, stable_nsg_id


DOCUMENTATION = r"""
---
module: security_group
short_description: Enforce an OSAC SecurityGroup through the NSGs of its NICo bare-metal instances
description:
  - Translates the SecurityGroup alone, so a group that NICo cannot enforce
    fails when it is created or changed, before a BMI uses it.
  - NICo allows one NSG per Instance, so each BMI owns an NSG with the union
    of its groups. After a rule change, updates the NSG of every BMI that uses
    the group. A BMI without an NSG yet gets it from its own job once Ready.
options:
  resource:
    description: Current SecurityGroup resource.
    required: true
    type: dict
  bare_metal_instances:
    description: BareMetalInstance resources of the namespace.
    type: list
    elements: dict
    default: []
  security_groups:
    description: SecurityGroup resources of the namespace, for the other groups of each BMI.
    type: list
    elements: dict
    default: []
"""

_ID_LABEL = "osac.openshift.io/securitygroup-uuid"
_TENANT = "osac.openshift.io/tenant"


def _group(resource):
    spec = resource.get("spec") or {}
    return {"id": ((resource.get("metadata") or {}).get("labels") or {}).get(_ID_LABEL, ""),
            "ingress": spec.get("ingressRules") or [], "egress": spec.get("egressRules") or []}


def _refs(bmi):
    attachments = (bmi.get("spec") or {}).get("networkAttachments") or []
    return list((attachments[0] if attachments else {}).get("securityGroupRefs") or [])


def reconcile(client, resource, bare_metal_instances, security_groups):
    p = client.params
    own = _group(resource)
    if not own["id"]:
        raise NicoError("SecurityGroup has no OSAC ID label")
    try:
        translate_security_groups("validation", [own], p["site_id"], p["nsg_max_rules"])
    except NsgTranslationError as exc:
        raise NicoError(f"SecurityGroup cannot be enforced on NICo: {exc}") from exc

    groups = {group["id"]: group for group in map(_group, security_groups) if group["id"]}
    groups[own["id"]] = own
    refreshed = []
    for bmi in bare_metal_instances:
        metadata = bmi.get("metadata") or {}
        refs = _refs(bmi)
        if (own["id"] not in refs or metadata.get("deletionTimestamp") or
                (metadata.get("annotations") or {}).get(_TENANT) != p["osac_tenant_id"]):
            continue
        nsg_id = stable_nsg_id(p["tenant_id"], metadata["uid"], p["site_id"])
        if get_or_none(client, "tenant", "network-security-group/" + nsg_id) is None:
            continue
        missing = [ref for ref in refs if ref not in groups]
        if missing:
            raise NicoError(f"BareMetalInstance {metadata.get('name')} references unknown SecurityGroups {missing}")
        try:
            body = translate_security_groups(metadata["uid"], [groups[ref] for ref in refs],
                                             p["site_id"], p["nsg_max_rules"])
        except NsgTranslationError as exc:
            raise NicoError(f"SecurityGroups of BareMetalInstance {metadata.get('name')} "
                            f"cannot be enforced on NICo: {exc}") from exc
        ensure_nsg(client, nsg_id, body)
        refreshed.append(metadata.get("name"))
    return refreshed


def main():
    module = AnsibleModule(argument_spec={
        "resource": {"type": "dict", "required": True},
        "bare_metal_instances": {"type": "list", "elements": "dict", "default": []},
        "security_groups": {"type": "list", "elements": "dict", "default": []},
    })
    resource = module.params["resource"]
    try:
        env = {key: os.environ["NICO_BMAAS_" + key.upper()] for key in (
            "api_url", "token_url", "tenant_org", "tenant_id", "osac_tenant_id", "site_id",
        )}
        if ((resource.get("metadata") or {}).get("annotations") or {}).get(_TENANT) != env["osac_tenant_id"]:
            raise NicoError("SecurityGroup tenant differs from the authorized NICo binding")
        env.update(
            token_host=os.getenv("NICO_BMAAS_TOKEN_HOST", ""), allow_http=False,
            tenant_auth={"client_id": os.environ["NICO_BMAAS_TENANT_CLIENT_ID"],
                         "client_secret": os.environ["NICO_BMAAS_TENANT_CLIENT_SECRET"]},
            nsg_max_rules=int(os.getenv("NICO_BMAAS_NSG_MAX_RULES") or MAX_EXPANDED_RULES),
        )
        if any(not value for key, value in env.items() if key not in ("allow_http", "token_host")):
            raise NicoError("NICo provider configuration or resource identity is incomplete")
        refreshed = reconcile(NicoClient(env), resource, module.params["bare_metal_instances"],
                              module.params["security_groups"])
        module.exit_json(changed=bool(refreshed), refreshed=refreshed)
    except (KeyError, NicoError) as error:
        module.fail_json(msg=str(error))


if __name__ == "__main__":
    main()
