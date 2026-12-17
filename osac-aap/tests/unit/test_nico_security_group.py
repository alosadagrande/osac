"""The NICo fabric manager validates a SecurityGroup and refreshes the NSGs of its BMIs."""

import importlib.util
from pathlib import Path

import pytest
from ansible_collections.nico.steps.plugins.module_utils.fnn import NicoError, NicoHTTPError
from ansible_collections.nico.steps.plugins.module_utils.nsg import translate_security_groups
from ansible_collections.nico.steps.plugins.module_utils.nsg_api import ensure_nsg, stable_nsg_id

MODULE_PATH = (
    Path(__file__).resolve().parents[2]
    / "collections/ansible_collections/nico/steps/plugins/modules/security_group.py"
)
SPEC = importlib.util.spec_from_file_location("nico_security_group", MODULE_PATH)
manager = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(manager)

PARAMS = {"tenant_id": "nico-tenant-id", "site_id": "site-id", "osac_tenant_id": "tenant1", "nsg_max_rules": 200}


class FakeNico:
    def __init__(self):
        self.params = dict(PARAMS)
        self.nsgs = {}
        self.patches = []

    def request(self, scope, method, path, body=None):
        assert scope == "tenant"
        key = path.partition("/")[2]
        if method == "POST":
            self.nsgs[body["id"]] = {**body, "tenantId": "nico-tenant-id"}
            return 201, self.nsgs[body["id"]]
        if key not in self.nsgs:
            raise NicoHTTPError(404, "not found")
        if method == "PATCH":
            self.patches.append(key)
            self.nsgs[key].update(body)
        return 200, self.nsgs[key]


def security_group(uid, ingress=(), egress=()):
    return {"metadata": {"name": uid, "labels": {"osac.openshift.io/securitygroup-uuid": uid},
                         "annotations": {"osac.openshift.io/tenant": "tenant1"}},
            "spec": {"ingressRules": list(ingress), "egressRules": list(egress)}}


def bmi(uid, refs, tenant="tenant1", deleting=False):
    metadata = {"name": "bmi-" + uid, "uid": uid, "annotations": {"osac.openshift.io/tenant": tenant}}
    if deleting:
        metadata["deletionTimestamp"] = "2026-12-17T10:00:00Z"
    return {"metadata": metadata, "spec": {"networkAttachments": [{"securityGroupRefs": refs}]}}


SSH = {"protocol": "tcp", "portFrom": 22, "portTo": 22, "sourceCidr": "10.180.0.0/16"}
WEB = {"protocol": "tcp", "portFrom": 443, "portTo": 443, "destinationCidr": "0.0.0.0/0"}


def existing_nsg(nico, uid, groups):
    nsg_id = stable_nsg_id("nico-tenant-id", uid, "site-id")
    ensure_nsg(nico, nsg_id, translate_security_groups(uid, groups, "site-id"))
    return nsg_id


def test_untranslatable_group_fails_before_any_nico_call():
    nico = FakeNico()
    nico.request = None
    group = security_group("sg-all", egress=[{"protocol": "all", "destinationCidr": "0.0.0.0/0"}])
    with pytest.raises(NicoError, match="SecurityGroup cannot be enforced on NICo: .*protocol ALL"):
        manager.reconcile(nico, group, [bmi("b1", ["sg-all"])], [])


def test_rule_change_updates_the_nsg_of_every_bmi_that_uses_the_group():
    nico = FakeNico()
    ssh, web = security_group("sg-ssh", ingress=[SSH]), security_group("sg-web", egress=[WEB])
    first = existing_nsg(nico, "b1", [manager._group(ssh), manager._group(web)])
    existing_nsg(nico, "b2", [manager._group(web)])
    nico.patches.clear()
    changed_ssh = security_group("sg-ssh", ingress=[dict(SSH, portFrom=2222, portTo=2222)])

    refreshed = manager.reconcile(nico, changed_ssh, [bmi("b1", ["sg-ssh", "sg-web"]), bmi("b2", ["sg-web"])],
                                  [ssh, web])

    assert refreshed == ["bmi-b1"]
    assert nico.patches == [first]
    ports = {rule.get("destinationPortRange") for rule in nico.nsgs[first]["rules"]}
    assert "2222-2222" in ports and "22-22" not in ports


def test_bmis_without_an_nsg_or_being_deleted_or_of_another_tenant_are_skipped():
    nico = FakeNico()
    ssh = security_group("sg-ssh", ingress=[SSH])
    existing_nsg(nico, "deleting", [manager._group(ssh)])
    existing_nsg(nico, "foreign", [manager._group(ssh)])
    nico.patches.clear()
    changed = security_group("sg-ssh", ingress=[dict(SSH, sourceCidr="10.0.0.0/8")])

    refreshed = manager.reconcile(nico, changed, [
        bmi("not-ready", ["sg-ssh"]), bmi("deleting", ["sg-ssh"], deleting=True),
        bmi("foreign", ["sg-ssh"], tenant="tenant2")], [ssh])

    assert refreshed == [] and nico.patches == []


def test_a_union_over_the_rule_budget_names_the_bmi():
    nico = FakeNico()
    wide = security_group("sg-wide", egress=[dict(WEB, portFrom=1, portTo=199)])
    ssh = security_group("sg-ssh", ingress=[SSH])
    existing_nsg(nico, "b1", [manager._group(ssh)])
    with pytest.raises(NicoError, match="BareMetalInstance bmi-b1 cannot be enforced on NICo: .*expand to 201"):
        manager.reconcile(nico, security_group("sg-ssh", ingress=[dict(SSH, portFrom=1, portTo=1)]),
                          [bmi("b1", ["sg-ssh", "sg-wide"])], [ssh, wide])
