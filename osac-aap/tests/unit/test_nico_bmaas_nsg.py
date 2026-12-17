"""The NSG of an OSAC bare-metal instance: create, update, attach and release."""

import importlib.util
from pathlib import Path

import pytest
from ansible_collections.nico.steps.plugins.module_utils import nsg_api
from ansible_collections.nico.steps.plugins.module_utils.fnn import NicoError, NicoHTTPError
from ansible_collections.nico.steps.plugins.module_utils.nsg import translate_security_groups

MODULE_PATH = (
    Path(__file__).resolve().parents[2]
    / "collections/ansible_collections/nico/steps/plugins/modules/bare_metal_instance.py"
)
SPEC = importlib.util.spec_from_file_location("nico_nsg_bmi", MODULE_PATH)
bmi = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bmi)

SSH = {"id": "sg-ssh", "ingress": [{"protocol": "tcp", "portFrom": 22, "portTo": 22, "sourceCidr": "10.180.0.0/16"}]}
WEB = {"id": "sg-web", "egress": [{"protocol": "tcp", "portFrom": 443, "portTo": 443, "destinationCidr": "0.0.0.0/0"}]}


class FakeNico:
    """NICo NSGs and one Instance; the DPU applies an attached NSG on the next read."""

    def __init__(self, propagation="Synchronized"):
        self.params = {"tenant_id": "nico-tenant-id"}
        self.nsgs = {}
        self.instance = {"id": "instance-id", "networkSecurityGroupId": None,
                         "networkSecurityGroupPropagationDetails": None}
        self.propagation = propagation
        self.calls = []
        self.attached_reads = 0

    def request(self, scope, method, path, body=None):
        assert scope == "tenant"
        self.calls.append((method, path))
        kind, _, key = path.partition("/")
        if kind == "network-security-group":
            return self._nsg(method, key, body)
        if path == "instance/instance-id":
            if method == "PATCH":
                self.instance["networkSecurityGroupId"] = body["networkSecurityGroupId"] or None
                self.instance["networkSecurityGroupPropagationDetails"] = {"status": "Synchronizing"}
                return 200, self.instance
            if self.instance["networkSecurityGroupId"]:
                self.attached_reads += 1
                if self.attached_reads > 1:
                    self.instance["networkSecurityGroupPropagationDetails"] = {
                        "status": self.propagation, "detailedStatus": "Full", "details": "dpu rejected"}
            return 200, self.instance
        raise AssertionError((method, path, body))

    def _nsg(self, method, key, body):
        if method == "POST":
            if body["id"] in self.nsgs:
                raise NicoHTTPError(409, "exists", {"id": body["id"]})
            # NICo stores a single port as a range.
            rules = [dict(rule) for rule in body["rules"]]
            self.nsgs[body["id"]] = {**body, "rules": rules, "tenantId": "nico-tenant-id", "status": "Pending"}
            return 201, self.nsgs[body["id"]]
        if key not in self.nsgs:
            raise NicoHTTPError(404, "not found")
        if method == "GET":
            return 200, self.nsgs[key]
        if method == "PATCH":
            self.nsgs[key].update(body)
            return 200, self.nsgs[key]
        if method == "DELETE":
            if self.instance["networkSecurityGroupId"] == key:
                raise NicoHTTPError(412, "Cannot delete NetworkSecurityGroup, one or more Instances have attached it")
            del self.nsgs[key]
            return 202, None
        raise AssertionError((method, key))


def body(*groups):
    return translate_security_groups("bmi-uid", list(groups), site_id="site-id")


def test_stable_id_depends_on_tenant_bmi_and_site():
    first = nsg_api.stable_nsg_id("t", "bmi", "site")
    assert first == nsg_api.stable_nsg_id("t", "bmi", "site")
    assert first != nsg_api.stable_nsg_id("t", "other", "site")


def test_ensure_creates_once_and_updates_only_on_change():
    nico = FakeNico()
    nsg_id = nsg_api.stable_nsg_id("nico-tenant-id", "bmi-uid", "site-id")

    nsg_api.ensure_nsg(nico, nsg_id, body(SSH))
    nsg_api.ensure_nsg(nico, nsg_id, body(SSH))
    assert [call for call in nico.calls if call[0] in ("POST", "PATCH")] == [("POST", "network-security-group")]

    # NICo normalizes "22-22"; a stored "22" must not trigger an update.
    nico.nsgs[nsg_id]["rules"][0]["destinationPortRange"] = "22"
    nsg_api.ensure_nsg(nico, nsg_id, body(SSH))
    assert not any(call[0] == "PATCH" for call in nico.calls)

    nsg_api.ensure_nsg(nico, nsg_id, body(SSH, WEB))
    assert nico.calls[-1] == ("PATCH", "network-security-group/" + nsg_id)
    assert len(nico.nsgs[nsg_id]["rules"]) == 3


def test_ensure_adopts_after_an_uncertain_create():
    nico = FakeNico()
    original = nico.request

    def lost_reply(scope, method, path, payload=None):
        result = original(scope, method, path, payload)
        if method == "POST":
            raise NicoError("connection closed")
        return result

    nico.request = lost_reply
    nsg_id = nsg_api.stable_nsg_id("nico-tenant-id", "bmi-uid", "site-id")
    assert nsg_api.ensure_nsg(nico, nsg_id, body(SSH)) == nsg_id


def test_ensure_refuses_an_nsg_of_another_owner():
    nico = FakeNico()
    nsg_id = nsg_api.stable_nsg_id("nico-tenant-id", "bmi-uid", "site-id")
    nsg_api.ensure_nsg(nico, nsg_id, body(SSH))
    nico.nsgs[nsg_id]["labels"]["osacOwnerId"] = "someone-else"
    with pytest.raises(NicoError, match="identity, owner"):
        nsg_api.ensure_nsg(nico, nsg_id, body(SSH))


def test_attach_waits_until_the_dpu_applied_the_nsg():
    nico = FakeNico()
    details = nsg_api.attach_nsg(nico, "instance-id", "nsg-id", timeout=5, interval=0)
    assert details["status"] == "Synchronized"
    assert ("PATCH", "instance/instance-id") in nico.calls
    nico.calls.clear()
    nsg_api.attach_nsg(nico, "instance-id", "nsg-id", timeout=5, interval=0)
    assert ("PATCH", "instance/instance-id") not in nico.calls


def test_attach_reports_a_propagation_error():
    with pytest.raises(NicoError, match="could not apply NSG nsg-id: dpu rejected"):
        nsg_api.attach_nsg(FakeNico(propagation="Error"), "instance-id", "nsg-id", timeout=5, interval=0)


def test_remove_waits_for_the_instance_to_release_the_nsg():
    nico = FakeNico()
    nsg_id = nsg_api.stable_nsg_id("nico-tenant-id", "bmi-uid", "site-id")
    nsg_api.ensure_nsg(nico, nsg_id, body(SSH))
    nico.instance["networkSecurityGroupId"] = nsg_id
    with pytest.raises(NicoError, match="still attached"):
        nsg_api.remove_nsg(nico, nsg_id, "bmi-uid", timeout=0, interval=0)
    nico.instance["networkSecurityGroupId"] = None
    assert nsg_api.remove_nsg(nico, nsg_id, "bmi-uid", timeout=5, interval=0) is True
    assert nsg_api.remove_nsg(nico, nsg_id, "bmi-uid", timeout=5, interval=0) is False


def test_remove_refuses_an_nsg_of_another_owner():
    nico = FakeNico()
    nsg_id = nsg_api.stable_nsg_id("nico-tenant-id", "bmi-uid", "site-id")
    nsg_api.ensure_nsg(nico, nsg_id, body(SSH))
    with pytest.raises(NicoError, match="owned by another resource"):
        nsg_api.remove_nsg(nico, nsg_id, "another-bmi", timeout=5, interval=0)


def test_untranslatable_groups_fail_before_any_nico_call():
    class NoCalls:
        params = {"bmi_uid": "bmi-uid", "site_id": "site-id", "nsg_max_rules": 200, "fnn_managed": True,
                  "security_groups": [{"id": "sg-all", "egress": [{"protocol": "all", "destinationCidr": "0.0.0.0/0"}]}],
                  "name": "osac-bmi-uid", "instance_type_id": "type-id", "target_machine_id": "",
                  "operating_system_id": "os-id", "user_data": "", "ssh_public_key": ""}

        def request(self, *args, **kwargs):
            raise AssertionError("no NICo call expected")

    progress = {}
    with pytest.raises(NicoError, match="SecurityGroups cannot be enforced on NICo: .*protocol ALL"):
        bmi.ensure_present(NoCalls(), progress)
    assert progress["outcome"] == bmi.OUTCOME_NOT_CREATED


def test_security_groups_need_a_fabric_managed_network():
    class NoCalls(FakeNico):
        pass

    client = NoCalls()
    client.params = {"bmi_uid": "bmi-uid", "site_id": "site-id", "nsg_max_rules": 200, "fnn_managed": False,
                     "security_groups": [SSH], "name": "osac-bmi-uid", "instance_type_id": "type-id",
                     "target_machine_id": "", "operating_system_id": "os-id", "user_data": "", "ssh_public_key": ""}
    with pytest.raises(NicoError, match="only on a fabric-managed FNN network"):
        bmi.ensure_present(client, {})
