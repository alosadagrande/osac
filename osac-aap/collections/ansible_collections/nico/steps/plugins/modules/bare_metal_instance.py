#!/usr/bin/python
"""Manage one OSAC-owned NICo Instance and verify its Machine release.

The REST create operation is deliberately never retried by this module. A
caller must durably record its create intent before setting create_allowed;
after an uncertain response, inspect the Site's Core allocation before
allowing another POST. This module can adopt one REST-visible Instance with
the same BMI UID, but an empty REST list does not prove Core did not allocate.
"""

from __future__ import annotations

import time
from ipaddress import IPv4Address, ip_address, ip_network
from urllib.parse import quote

from ansible_collections.nico.steps.plugins.module_utils.fnn import (
    _stable_vpc_id, NicoClient, NicoError, NicoHTTPError, get_or_none,
)
from ansible_collections.nico.steps.plugins.module_utils.nsg import (
    NsgTranslationError, translate_security_groups,
)
from ansible_collections.nico.steps.plugins.module_utils.nsg_api import (
    attach_nsg, ensure_nsg, remove_nsg, stable_nsg_id,
)
import yaml
from ansible.module_utils.basic import AnsibleModule


DOCUMENTATION = r"""
---
module: bare_metal_instance
short_description: Manage an OSAC-owned NICo bare-metal Instance
description:
  - Creates or adopts exactly one NICo Instance for a BMI UID.
  - Deletes an Instance and verifies its original Machine is unassigned Ready.
  - With security_groups, enforces the union of the OSAC SecurityGroups as one
    NICo NSG attached to the Ready Instance, and deletes that NSG after the
    Instance is gone.
  - A create request is never retried after an uncertain outcome.
options:
  state:
    choices: [present, absent]
    required: true
    type: str
  api_url:
    required: true
    type: str
  token_url:
    required: true
    type: str
  token_host:
    type: str
  allow_http:
    type: bool
    default: false
  tenant_org:
    required: true
    type: str
  provider_org:
    required: true
    type: str
  tenant_auth:
    required: true
    type: dict
  provider_auth:
    required: true
    type: dict
  tenant_id:
    required: true
    type: str
  bmi_uid:
    required: true
    type: str
  instance_id:
    type: str
  machine_id:
    type: str
  create_allowed:
    type: bool
    default: false
  name:
    type: str
  vpc_id:
    type: str
  instance_type_id:
    type: str
  target_machine_id:
    type: str
    description:
      - Administrator-selected Machine for targeted creation. Use instead of instance_type_id.
      - The NICo tenant account must permit targeted Instance creation at the VPC's Site.
  subnet_id:
    type: str
  vpc_prefix_id:
    type: str
  fnn_managed:
    description: Attach to the VPC and exact prefix provisioned by the OSAC fabric manager.
    type: bool
    default: false
  security_groups:
    description:
      - OSAC SecurityGroups of the BMI network attachment, each with C(id),
        C(ingress) and C(egress) rules as in the SecurityGroup CR.
      - Omit or leave empty to manage no NSG.
    type: list
    elements: dict
    default: []
  nsg_max_rules:
    description: Site C(max_network_security_group_size), the DPU rule budget of one NSG.
    type: int
    default: 200
  nsg_timeout:
    description: Seconds to wait for NICo to apply the NSG, and to release it on delete.
    type: int
    default: 900
  osac_tenant_id:
    type: str
  osac_virtual_network_id:
    type: str
  osac_subnet_id:
    type: str
  osac_subnet_cidr:
    type: str
  site_id:
    type: str
  ip_block_id:
    description: Tenant IP Block of the parent OSAC VirtualNetwork, for a fabric-managed network.
    type: str
  network_virtualization_type:
    choices: [ETHERNET_VIRTUALIZER, FNN, FLAT]
    default: ETHERNET_VIRTUALIZER
    type: str
  flat_ipv4_cidr:
    type: str
    description:
      - Expected OSAC Subnet CIDR for the one Flat network attachment.
      - The assigned NICo HostInband address must fall within this range.
  operating_system_id:
    type: str
    description:
      - Approved NICo Operating System for the BMI DiskImage. Required for create.
      - Before a create, the module verifies it is a Ready templated iPXE definition synced to the
        VPC's Site that delivers the Instance user data through the tenant cloud-init datasource.
  user_data:
    type: str
    description:
      - Tenant user data. Must be a single-document C(#cloud-config) mapping, which NICo requires
        when phone-home is enabled. Scripts, Jinja templates, archives and other formats are rejected.
  ssh_public_key:
    type: str
    description:
      - Tenant SSH public key. It is added to the cloud-config C(ssh_authorized_keys) of the default user.
  phone_home_enabled:
    type: bool
    default: true
    description:
      - When true, NICo reports the Instance Ready only after the booted OS phones home.
      - When false, Ready proves allocation only, not an installed and booted OS.
  timeout:
    type: int
    default: 2700
  poll_interval:
    type: int
    default: 10
author:
  - OSAC contributors
"""


def instance_path(instance_id):
    return "instance/" + quote(instance_id, safe="")


def machine_path(machine_id):
    return "machine/" + quote(machine_id, safe="")


def machine_has_blocking_health_alert(machine):
    health = machine.get("health")
    if not isinstance(health, dict) or not isinstance(health.get("alerts"), list):
        raise NicoError("Ready Machine has no aggregate health alerts; retain BMI finalizer")
    for alert in health["alerts"]:
        if not isinstance(alert, dict):
            raise NicoError("Ready Machine has invalid aggregate health alerts; retain BMI finalizer")
        classifications = alert.get("classifications")
        if not isinstance(classifications, list) or not all(isinstance(item, str) for item in classifications):
            raise NicoError("Ready Machine has invalid health alert classifications; retain BMI finalizer")
        if "PreventAllocations" in classifications:
            return True
    return False


def assert_owned(instance, params, machine_id=None):
    if instance.get("tenantId") != params["tenant_id"]:
        raise NicoError("Instance tenant does not match configured NICo tenant")
    if (instance.get("labels") or {}).get("osacBmiUid") != params["bmi_uid"]:
        raise NicoError("Instance BMI UID ownership label does not match")
    if machine_id and instance.get("machineId") != machine_id:
        raise NicoError("Instance Machine ID differs from the saved BMI Machine ID")


def wait_for_instance(client, instance_id, timeout, interval, progress=None):
    deadline = time.monotonic() + timeout
    while True:
        instance = get_or_none(client, "tenant", instance_path(instance_id))
        if instance is None:
            raise NicoError("Instance vanished while waiting for Ready")
        if progress is not None and instance.get("machineId"):
            # Keep the allocated Machine so a later failure can still be released.
            progress["machine_id"] = instance["machineId"]
        status = instance.get("status")
        if status in ("Ready", "BootCompleted"):
            return instance
        if status in ("Error", "Terminating", "Terminated"):
            raise NicoError(f"Instance {instance_id} reached {status} while waiting for Ready")
        if time.monotonic() >= deadline:
            raise NicoError(f"Instance {instance_id} did not reach Ready before timeout")
        time.sleep(interval)


# iPXE variable that NICo sets on every boot. The PXE service behind it returns
# the user data of the Instance assigned to the requesting Machine.
TENANT_CLOUD_INIT_URL = "${tenant-cloudinit-url}"


def delivers_user_data(client, os_definition):
    """Whether the OS boot passes the Instance user data to the installed OS.

    The cloud-init datasource can be a template parameter (for example ds for
    qcow-image) or part of the template itself (for example ubuntu-autoinstall).
    """
    for parameter in os_definition.get("ipxeTemplateParameters") or []:
        if TENANT_CLOUD_INIT_URL in str(parameter.get("value") or ""):
            return True
    template_id = os_definition.get("ipxeTemplateId")
    if not template_id:
        return False
    template = get_or_none(client, "tenant", "ipxe-template/" + quote(template_id, safe=""))
    return template is not None and TENANT_CLOUD_INIT_URL in str(template.get("template") or "")


def check_operating_system(client, operating_system_id, site_id):
    """Fail before any create unless the approved OS can boot and report at this Site."""
    os_definition = get_or_none(client, "tenant", "operating-system/" + quote(operating_system_id, safe=""))
    if os_definition is None:
        raise NicoError(f"NICo Operating System {operating_system_id} not found")
    if os_definition.get("status") != "Ready":
        raise NicoError(f"NICo Operating System {operating_system_id} is not Ready")
    if os_definition.get("type") != "TemplatedIpxe":
        raise NicoError(f"NICo Operating System {operating_system_id} is not a templated iPXE definition")
    # The OS phone-home flag is not checked: the Instance create sends its own
    # phoneHomeEnabled, which takes precedence and makes NICo inject phone-home.
    # The OS must, however, carry the user data (SSH key and phone-home block)
    # to the installed OS, or the Instance can never become Ready.
    if not delivers_user_data(client, os_definition):
        raise NicoError(f"NICo Operating System {operating_system_id} does not deliver user data to the "
                        f"installed OS (no {TENANT_CLOUD_INIT_URL} cloud-init datasource)")
    synced = any((association.get("site") or {}).get("id") == site_id and association.get("status") == "Synced"
                 for association in os_definition.get("siteAssociations") or [])
    if not site_id or not synced:
        raise NicoError(f"NICo Operating System {operating_system_id} is not synced to the VPC's Site")


def validate_network_configuration(params):
    mode = params["network_virtualization_type"]
    subnet_id, prefix_id = params["subnet_id"], params["vpc_prefix_id"]
    flat_cidr = params["flat_ipv4_cidr"]
    if mode == "FLAT":
        if subnet_id or prefix_id:
            raise NicoError("FLAT requires no NICo Subnet or VPC Prefix ID")
        if not flat_cidr:
            raise NicoError("FLAT requires the expected OSAC Subnet IPv4 CIDR")
        try:
            network = ip_network(flat_cidr, strict=True)
        except ValueError as exc:
            raise NicoError("FLAT expected IPv4 CIDR is invalid") from exc
        if network.version != 4:
            raise NicoError("FLAT expected CIDR must be IPv4")
    elif mode == "ETHERNET_VIRTUALIZER":
        if not subnet_id or prefix_id or flat_cidr:
            raise NicoError("ETHERNET_VIRTUALIZER requires only a NICo Subnet ID")
    elif mode == "FNN":
        if not prefix_id or subnet_id or flat_cidr:
            raise NicoError("FNN requires only a NICo VPC Prefix ID")
    else:
        raise NicoError("unsupported NICo VPC network virtualization type")


def assigned_ip(instance, params):
    if params["network_virtualization_type"] == "FLAT":
        if instance.get("autoNetwork") is not True:
            raise NicoError("Ready FLAT Instance does not report autoNetwork true")
        expected = ip_network(params["flat_ipv4_cidr"])
        matching = []
        for interface in instance.get("interfaces") or []:
            for value in interface.get("ipAddresses") or []:
                try:
                    address = ip_address(value)
                except ValueError as exc:
                    raise NicoError("Ready FLAT Instance reports an invalid IP address") from exc
                if isinstance(address, IPv4Address) and address in expected:
                    matching.append(value)
        if len(matching) != 1:
            raise NicoError("Ready FLAT Instance has no unique address in the bound OSAC Subnet CIDR")
        return matching[0]

    network_key = "subnetId" if params["network_virtualization_type"] == "ETHERNET_VIRTUALIZER" else "vpcPrefixId"
    network_id = params["subnet_id"] or params["vpc_prefix_id"]
    matching = [interface for interface in instance.get("interfaces") or []
                if interface.get(network_key) == network_id]
    if len(matching) != 1 or not matching[0].get("ipAddresses"):
        raise NicoError("Ready Instance has no unique configured interface with an assigned IP address")
    return matching[0]["ipAddresses"][0]


CLOUD_CONFIG_HEADER = "#cloud-config"


def compose_user_data(user_data, ssh_public_key):
    """Build the NICo Instance user data from the tenant user data and SSH key.

    Returns None when there is nothing to send; NICo then generates a minimal
    cloud-config with only its phone-home block. NICo injects phone-home into
    the returned document, so it must stay a single #cloud-config mapping.
    """
    if not user_data and not ssh_public_key:
        return None
    document = {}
    if user_data:
        first_line = user_data.lstrip().split("\n", 1)[0].strip()
        if first_line != CLOUD_CONFIG_HEADER:
            raise NicoError("tenant user data must start with #cloud-config; scripts, Jinja templates, "
                            "archives and other cloud-init formats are not supported for NICo BMIs")
        try:
            documents = list(yaml.safe_load_all(user_data))
        except yaml.YAMLError as exc:
            raise NicoError("tenant user data is not valid cloud-config YAML") from exc
        # A header-only document parses to no document at all.
        documents = documents or [None]
        if len(documents) != 1 or not isinstance(documents[0], (dict, type(None))):
            raise NicoError("tenant user data must be a single cloud-config YAML mapping")
        document = documents[0] or {}
    if ssh_public_key:
        keys = document.setdefault("ssh_authorized_keys", [])
        if not isinstance(keys, list):
            raise NicoError("tenant user data ssh_authorized_keys must be a list")
        if ssh_public_key not in keys:
            keys.append(ssh_public_key)
        # Top-level keys apply to the default user. Tenant-defined users replace
        # it unless the list keeps "default", so keep it for the OSAC key.
        users = document.get("users")
        if users is not None:
            if not isinstance(users, list):
                raise NicoError("tenant user data users must be a list")
            if "default" not in users:
                users.insert(0, "default")
    return CLOUD_CONFIG_HEADER + "\n" + yaml.safe_dump(document, sort_keys=False, default_flow_style=False)


# Create outcomes reported on failure, so the BMI controller knows whether a
# NICo Instance may exist and must be released on delete.
OUTCOME_NOT_CREATED = "NotCreated"  # Failed before the create POST.
OUTCOME_UNCERTAIN = "Uncertain"  # The create POST outcome is unknown.
OUTCOME_CREATED = "Created"  # The Instance exists; its IDs are reported when known.

# Create POST responses where NICo validated and refused the request, so no
# Instance exists. A conflict (409) or server error keeps the outcome uncertain.
CREATE_REJECTED_STATUSES = (400, 403, 422)


def ensure_present(client, progress=None):
    params = client.params
    progress = {} if progress is None else progress
    progress.update(outcome=OUTCOME_NOT_CREATED, instance_id="", machine_id="")
    for key in ("name",):
        if not params[key]:
            raise NicoError(f"{key} is required for Instance create")
    target_machine_id = params["target_machine_id"]
    if bool(params["instance_type_id"]) == bool(target_machine_id):
        raise NicoError("configure exactly one of instance_type_id or target_machine_id")
    if not params["operating_system_id"]:
        raise NicoError("operating_system_id is required")
    # Validate tenant input before any NICo call, including network creation.
    user_data = compose_user_data(params["user_data"], params["ssh_public_key"])
    nsg_body = None
    if params.get("security_groups"):
        if not params.get("fnn_managed"):
            raise NicoError("SecurityGroups are enforced only on a fabric-managed FNN network")
        try:
            nsg_body = translate_security_groups(params["bmi_uid"], params["security_groups"],
                                                 params["site_id"], params["nsg_max_rules"])
        except NsgTranslationError as exc:
            raise NicoError(f"SecurityGroups cannot be enforced on NICo: {exc}") from exc
    if params.get("fnn_managed"):
        if params["network_virtualization_type"] != "FNN":
            raise NicoError("fabric-managed FNN requires an existing VPC and Prefix")
        check_operating_system(client, params["operating_system_id"], params["site_id"])
        pool = get_or_none(client, "tenant", "instance/type/" + quote(params["instance_type_id"], safe=""))
        if not pool or pool.get("siteId") != params["site_id"] or pool.get("status") != "Ready":
            raise NicoError("hardware pool is unavailable at the network site")
        prefix = get_or_none(client, "tenant", "vpc-prefix/" + quote(params["vpc_prefix_id"], safe=""))
        if not prefix or (prefix.get("status"), prefix.get("vpcId"), prefix.get("ipBlockId"), prefix.get("siteId"), prefix.get("prefix")) != (
                "Ready", params["vpc_id"], params["ip_block_id"], params["site_id"], params["osac_subnet_cidr"]):
            raise NicoError("NICo Prefix does not match the Ready OSAC Subnet")
        if params["vpc_id"] != _stable_vpc_id(params["osac_tenant_id"], params["osac_virtual_network_id"], params["site_id"]):
            raise NicoError("NICo VPC does not match the OSAC network at the selected site")
    if not params["vpc_id"]:
        raise NicoError("vpc_id is required for Instance create")
    validate_network_configuration(params)
    vpc = get_or_none(client, "tenant", "vpc/" + quote(params["vpc_id"], safe=""))
    if vpc is None or vpc.get("tenantId") != params["tenant_id"]:
        raise NicoError("configured NICo VPC is absent or belongs to another tenant")
    if vpc.get("networkVirtualizationType") != params["network_virtualization_type"]:
        raise NicoError("configured NICo VPC network type differs from BMI backend mode")

    if params["instance_id"]:
        progress.update(outcome=OUTCOME_CREATED, instance_id=params["instance_id"], machine_id=params["machine_id"])
        instance = get_or_none(client, "tenant", instance_path(params["instance_id"]))
        if instance is None:
            raise NicoError("saved Instance ID is absent; refusing a second create")
        assert_owned(instance, params, params["machine_id"])
        changed = False
    else:
        # Query the stable name so a large tenant's paginated Instance list
        # cannot hide an existing BMI-owned Instance on a later page.
        _, listed = client.request("tenant", "GET", "instance?name=" + quote(params["name"], safe=""))
        matches = [item for item in listed if (item.get("labels") or {}).get("osacBmiUid") == params["bmi_uid"]]
        if len(matches) > 1:
            raise NicoError("multiple NICo Instances have this BMI UID label")
        if matches:
            instance = matches[0]
            assert_owned(instance, params)
            progress.update(outcome=OUTCOME_CREATED, instance_id=instance.get("id") or "",
                            machine_id=instance.get("machineId") or "")
            changed = False
        else:
            if not params["create_allowed"]:
                raise NicoError("Instance not found; create intent must be durably authorized before POST")
            if target_machine_id:
                machine = get_or_none(client, "provider", machine_path(target_machine_id))
                if machine is None:
                    raise NicoError("target Machine is absent from provider inventory")
                if not vpc.get("siteId") or machine.get("siteId") != vpc["siteId"]:
                    raise NicoError("target Machine and configured VPC are not at the same Site")
                if machine.get("status") != "Ready" or machine.get("instanceId") is not None:
                    raise NicoError("target Machine is not unassigned Ready")
            check_operating_system(client, params["operating_system_id"], vpc.get("siteId"))
            body = {"name": params["name"], "tenantId": params["tenant_id"],
                    "vpcId": params["vpc_id"],
                    "labels": {"osacBmiUid": params["bmi_uid"]},
                    "phoneHomeEnabled": params["phone_home_enabled"]}
            body["machineId" if target_machine_id else "instanceTypeId"] = target_machine_id or params["instance_type_id"]
            if params["network_virtualization_type"] == "FLAT":
                body["autoNetwork"] = True
            else:
                interface = {"isPhysical": True}
                interface["subnetId" if params["subnet_id"] else "vpcPrefixId"] = params["subnet_id"] or params["vpc_prefix_id"]
                body["interfaces"] = [interface]
            body["operatingSystemId"] = params["operating_system_id"]
            if user_data is not None:
                body["userData"] = user_data
            progress["outcome"] = OUTCOME_UNCERTAIN
            try:
                _, instance = client.request("tenant", "POST", "instance", body)
            except NicoHTTPError as exc:
                if exc.status in CREATE_REJECTED_STATUSES:
                    # NICo validated and refused the request: nothing was created.
                    progress["outcome"] = OUTCOME_NOT_CREATED
                    raise NicoError("NICo rejected the Instance create: " + str(exc)) from exc
                raise NicoError("Instance create outcome requires Site verification before another POST: " + str(exc)) from exc
            except NicoError as exc:
                raise NicoError("Instance create outcome requires Site verification before another POST: " + str(exc)) from exc
            changed = True
    instance_id = instance.get("id")
    if not instance_id:
        raise NicoError("NICo Instance response has no ID; verify Site allocation before retrying")
    progress.update(outcome=OUTCOME_CREATED, instance_id=instance_id)
    if instance.get("machineId"):
        progress["machine_id"] = instance["machineId"]
    instance = wait_for_instance(client, instance_id, params["timeout"], params["poll_interval"], progress)
    assert_owned(instance, params, params["machine_id"])
    if instance.get("vpcId") != params["vpc_id"]:
        raise NicoError("Ready Instance VPC differs from the configured BMI backend")
    if target_machine_id:
        if instance.get("machineId") != target_machine_id:
            raise NicoError("Ready Instance Machine differs from the configured target Machine")
    elif instance.get("instanceTypeId") != params["instance_type_id"]:
        raise NicoError("Ready Instance Type differs from the configured BMI backend")
    address = assigned_ip(instance, params)
    machine_id = instance.get("machineId")
    if not machine_id:
        raise NicoError("Ready NICo Instance has no Machine ID")
    nsg_id = ""
    if nsg_body is not None:
        # Attach only to a Ready Instance: an NSG during provisioning can block
        # PXE, the image download and the phone-home.
        progress["machine_id"] = machine_id
        nsg_id = ensure_nsg(client, stable_nsg_id(params["tenant_id"], params["bmi_uid"], params["site_id"]), nsg_body)
        attach_nsg(client, instance_id, nsg_id, params["nsg_timeout"], params["poll_interval"])
    return {"changed": changed, "instance_id": instance_id, "machine_id": machine_id,
            "vpc_id": params["vpc_id"], "vpc_prefix_id": params["vpc_prefix_id"],
            "ip_address": address, "nsg_id": nsg_id,
            "status": instance["status"]}


def _release_nsg(client):
    # The BMI NSG is free once its Instance is gone; NICo returns 412 before.
    params = client.params
    if params.get("site_id"):
        remove_nsg(client, stable_nsg_id(params["tenant_id"], params["bmi_uid"], params["site_id"]),
                   params["bmi_uid"], params["nsg_timeout"], params["poll_interval"])


def ensure_absent(client):
    params = client.params
    instance_id, machine_id = params["instance_id"], params["machine_id"]
    if not instance_id:
        raise NicoError("saved Instance ID is required for safe delete")
    instance = get_or_none(client, "tenant", instance_path(instance_id))
    if instance is not None:
        assert_owned(instance, params, machine_id)
        if instance.get("status") not in ("Terminating", "Terminated"):
            client.request("tenant", "DELETE", instance_path(instance_id))
    changed = instance is not None
    deadline = time.monotonic() + params["timeout"]
    while True:
        instance = get_or_none(client, "tenant", instance_path(instance_id))
        if instance is None and not machine_id:
            # The create failed before NICo assigned a Machine, so the Instance
            # never held a tray and its absence completes the cleanup.
            _release_nsg(client)
            return {"changed": changed, "instance_id": instance_id, "machine_id": "", "status": "Released"}
        if instance is None:
            machine = get_or_none(client, "provider", machine_path(machine_id))
            if machine is None:
                raise NicoError("saved Machine is absent from provider inventory")
            if machine.get("status") == "Ready" and machine.get("instanceId") is None:
                # Machine GET includes aggregate health. The separate health-report
                # endpoint is diagnostic and may be unavailable during cleanup.
                if not machine_has_blocking_health_alert(machine):
                    _release_nsg(client)
                    return {"changed": changed, "instance_id": instance_id, "machine_id": machine_id,
                            "status": "Released"}
        if time.monotonic() >= deadline:
            raise NicoError(f"NICo cleanup incomplete for Instance {instance_id} and Machine {machine_id}; retain BMI finalizer")
        time.sleep(params["poll_interval"])


def main():
    auth_options = dict(type="dict", required=True, no_log=True)
    module = AnsibleModule(argument_spec=dict(
        state=dict(type="str", required=True, choices=["present", "absent"]),
        api_url=dict(type="str", required=True), token_url=dict(type="str", required=True),
        token_host=dict(type="str", default=""), allow_http=dict(type="bool", default=False),
        tenant_org=dict(type="str", required=True), provider_org=dict(type="str", required=True),
        tenant_auth=auth_options, provider_auth=auth_options,
        tenant_id=dict(type="str", required=True), bmi_uid=dict(type="str", required=True),
        instance_id=dict(type="str", default=""), machine_id=dict(type="str", default=""),
        create_allowed=dict(type="bool", default=False), name=dict(type="str", default=""),
        vpc_id=dict(type="str", default=""), instance_type_id=dict(type="str", default=""),
        target_machine_id=dict(type="str", default=""),
        subnet_id=dict(type="str", default=""), vpc_prefix_id=dict(type="str", default=""),
        fnn_managed=dict(type="bool", default=False),
        security_groups=dict(type="list", elements="dict", default=[]),
        nsg_max_rules=dict(type="int", default=200), nsg_timeout=dict(type="int", default=900),
        osac_tenant_id=dict(type="str", default=""),
        osac_virtual_network_id=dict(type="str", default=""),
        osac_subnet_id=dict(type="str", default=""),
        osac_subnet_cidr=dict(type="str", default=""),
        site_id=dict(type="str", default=""), ip_block_id=dict(type="str", default=""),
        network_virtualization_type=dict(type="str", default="ETHERNET_VIRTUALIZER",
                                         choices=["ETHERNET_VIRTUALIZER", "FNN", "FLAT"]),
        flat_ipv4_cidr=dict(type="str", default=""),
        operating_system_id=dict(type="str", default=""),
        user_data=dict(type="str", default="", no_log=True), ssh_public_key=dict(type="str", default=""),
        phone_home_enabled=dict(type="bool", default=True),
        timeout=dict(type="int", default=2700), poll_interval=dict(type="int", default=10),
    ), supports_check_mode=False)
    progress = {"outcome": OUTCOME_NOT_CREATED, "instance_id": "", "machine_id": ""}
    try:
        if module.params["timeout"] <= 0 or module.params["poll_interval"] <= 0:
            raise NicoError("timeout and poll_interval must be positive")
        client = NicoClient(module.params)
        if module.params["state"] == "present":
            result = ensure_present(client, progress)
        else:
            result = ensure_absent(client)
        module.exit_json(**result)
    except NicoError as exc:
        failure = {"msg": str(exc)}
        if module.params["state"] == "present":
            failure.update(nico_create_outcome=progress["outcome"], instance_id=progress["instance_id"],
                           machine_id=progress["machine_id"])
        module.fail_json(**failure)


if __name__ == "__main__":
    main()
