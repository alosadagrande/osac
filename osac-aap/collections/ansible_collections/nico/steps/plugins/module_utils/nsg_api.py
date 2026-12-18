"""NICo NSG lifecycle for the SecurityGroups of one OSAC bare-metal instance.

The NSG body comes from ``nsg.translate_security_groups``. NICo allows one NSG
per Instance, so each BMI owns one NSG with the union of its groups.
"""

import time
from hashlib import sha256
from urllib.parse import quote
from uuid import UUID

from ansible_collections.nico.steps.plugins.module_utils.fnn import (
    NicoError, NicoHTTPError, get_or_none,
)

_FIELDS = ("direction", "protocol", "action", "priority", "sourcePrefix", "destinationPrefix")


def stable_nsg_id(tenant_id, bmi_uid, site_id):
    # NICo accepts a caller-supplied ID on create. Derive it from the BMI so
    # an uncertain POST is resolved by GET, as for the FNN VPC.
    digest = sha256(("nsg\x00" + tenant_id + "\x00" + bmi_uid + "\x00" + site_id).encode()).digest()
    return str(UUID(bytes=digest[:16], version=4))


def _path(nsg_id):
    return "network-security-group/" + quote(nsg_id, safe="")


def _ports(value):
    # NICo stores a single port "22" as "22-22".
    if value in (None, ""):
        return None
    value = str(value)
    return value if "-" in value else f"{value}-{value}"


def _rule_key(rule):
    return tuple(rule.get(field) for field in _FIELDS) + (
        _ports(rule.get("sourcePortRange")), _ports(rule.get("destinationPortRange")))


def _matches(nsg, body):
    labels = nsg.get("labels") or {}
    return (sorted(_rule_key(rule) for rule in nsg.get("rules") or []) ==
            sorted(_rule_key(rule) for rule in body["rules"]) and
            bool(nsg.get("statefulEgress")) == bool(body["statefulEgress"]) and
            (nsg.get("description") or "") == body.get("description", "") and
            all(labels.get(key) == value for key, value in body["labels"].items()))


def _check_owner(nsg, nsg_id, body, tenant_id):
    if (nsg.get("id") != nsg_id or nsg.get("name") != body["name"] or nsg.get("siteId") != body["siteId"] or
            nsg.get("tenantId") != tenant_id or
            (nsg.get("labels") or {}).get("osacOwnerId") != body["labels"]["osacOwnerId"]):
        raise NicoError("NICo NSG identity, owner or Site does not match the OSAC bare-metal instance")


def ensure_nsg(client, nsg_id, body):
    """Create or update the BMI NSG so its rules match the translated body."""
    path = _path(nsg_id)
    nsg = get_or_none(client, "tenant", path)
    if nsg is None:
        try:
            client.request("tenant", "POST", "network-security-group", dict(body, id=nsg_id))
        except NicoHTTPError as exc:
            # 409 for this ID means an earlier attempt created it; 409 for the
            # name with another ID means someone else owns the name.
            if exc.status != 409 or get_or_none(client, "tenant", path) is None:
                raise NicoError(f"NICo NSG {body['name']} could not be created: {exc}") from exc
        except NicoError as exc:
            if get_or_none(client, "tenant", path) is None:
                raise NicoError(f"NSG create outcome is uncertain; inspect NICo NSG {nsg_id}: {exc}") from exc
        nsg = get_or_none(client, "tenant", path)
        if nsg is None:
            raise NicoError(f"NICo NSG {nsg_id} is absent after create")
    _check_owner(nsg, nsg_id, body, client.params["tenant_id"])
    if not _matches(nsg, body):
        client.request("tenant", "PATCH", path,
                       {key: body[key] for key in ("description", "rules", "statefulEgress", "labels")})
    return nsg_id


def attach_nsg(client, instance_id, nsg_id, timeout, interval):
    """Attach the NSG to the Instance and wait until the DPU applied it.

    NICo reports the result only in the Instance propagation details. Right
    after a rule update of an NSG that is already attached, those details can
    still show the previous synchronization: NICo exposes no version for it.
    """
    path = "instance/" + quote(instance_id, safe="")
    instance = get_or_none(client, "tenant", path)
    if instance is None:
        raise NicoError("NICo Instance disappeared before its NSG was attached")
    if instance.get("networkSecurityGroupId") != nsg_id:
        client.request("tenant", "PATCH", path, {"networkSecurityGroupId": nsg_id})
    deadline = time.monotonic() + timeout
    while True:
        instance = get_or_none(client, "tenant", path) or {}
        details = instance.get("networkSecurityGroupPropagationDetails") or {}
        if instance.get("networkSecurityGroupId") == nsg_id:
            if details.get("status") == "Synchronized" and details.get("detailedStatus") == "Full":
                return details
            if details.get("status") == "Error":
                raise NicoError(f"NICo could not apply NSG {nsg_id}: {details.get('details') or details.get('detailedStatus')}")
        if time.monotonic() >= deadline:
            raise NicoError(f"NICo did not apply NSG {nsg_id} to Instance {instance_id} before timeout "
                            f"(status {details.get('status')}, {details.get('detailedStatus')})")
        time.sleep(interval)


def remove_nsg(client, nsg_id, owner_id, timeout, interval):
    """Delete the BMI NSG once nothing references it (NICo returns 412 before)."""
    path = _path(nsg_id)
    nsg = get_or_none(client, "tenant", path)
    if nsg is None:
        return False
    if (nsg.get("labels") or {}).get("osacOwnerId") != owner_id:
        raise NicoError("refusing to remove a NICo NSG owned by another resource")
    deadline = time.monotonic() + timeout
    while True:
        try:
            client.request("tenant", "DELETE", path)
        except NicoHTTPError as exc:
            if exc.status == 404:
                return True
            if exc.status != 412:
                raise
            if time.monotonic() >= deadline:
                raise NicoError(f"NICo NSG {nsg_id} is still attached; retry the delete") from exc
            time.sleep(interval)
            continue
        while get_or_none(client, "tenant", path) is not None:
            if time.monotonic() >= deadline:
                raise NicoError(f"NICo has not confirmed deletion of NSG {nsg_id}")
            time.sleep(interval)
        return True
