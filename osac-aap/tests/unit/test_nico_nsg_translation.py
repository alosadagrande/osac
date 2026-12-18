"""OSAC SecurityGroup -> NICo NSG translation (baseline: NICo 2.4, 2026-12-17).

Parametric table of the confirmed behaviors:
- egress tcp/udp with a port is reflexive (statefulEgress), exact translation
- icmp and inbound flows are never stateful: synthesized reply rules
- every non-exact shape rejects the whole group (apply exactly or fail)
"""

import pytest
from ansible_collections.nico.steps.plugins.module_utils import nsg
from ansible_collections.nico.steps.plugins.module_utils.nsg import NsgTranslationError, translate_security_groups


def sg(groups):
    return translate_security_groups("bmi-uid", groups, site_id="site-id")


def rule(direction, protocol, cidr="0.0.0.0/0", **extra):
    return {"direction": direction, "rule": {"protocol": protocol, "ipv4Cidr": cidr, **extra}}


def by_name(rules, name):
    matches = [r for r in rules if r["name"] == name]
    assert len(matches) == 1, f"expected exactly one rule named {name}, got {matches}"
    return matches[0]


# --- exact translations ----------------------------------------------------


def test_egress_tcp_single_port_is_exact():
    body = sg([{"id": "sg-a", "egress": [{"protocol": "TCP", "portFrom": 80, "portTo": 80, "ipv4Cidr": "0.0.0.0/0"}]}])
    assert body["statefulEgress"] is True
    assert len(body["rules"]) == 1  # no reply rule: conntrack returns it
    out = body["rules"][0]
    assert out["direction"] == "EGRESS"
    assert out["protocol"] == "TCP"
    assert out["destinationPortRange"] == "80-80"
    assert out["action"] == "PERMIT"


def test_egress_udp_range_is_exact():
    body = sg([{"id": "sg-a", "egress": [{"protocol": "UDP", "portFrom": 53, "portTo": 55, "ipv4Cidr": "10.0.0.0/8"}]}])
    out = body["rules"][0]
    assert out["protocol"] == "UDP"
    assert out["destinationPortRange"] == "53-55"
    assert out["destinationPrefix"] == "10.0.0.0/8"


def test_ingress_tcp_synthesizes_scoped_reply():
    body = sg(
        [{"id": "sg-a", "ingress": [{"protocol": "TCP", "portFrom": 22, "portTo": 22, "ipv4Cidr": "10.180.0.0/16"}]}]
    )
    assert len(body["rules"]) == 2
    incoming = by_name(body["rules"], "g0-r0-in")
    assert incoming["direction"] == "INGRESS"
    assert incoming["sourcePrefix"] == "10.180.0.0/16"
    assert incoming["destinationPortRange"] == "22-22"
    reply = by_name(body["rules"], "g0-r0-in-reply")
    assert reply["direction"] == "EGRESS"
    assert reply["sourcePortRange"] == "22-22"
    # Bounded deviation: the reply leg only reaches the trusted CIDR.
    assert reply["destinationPrefix"] == "10.180.0.0/16"
    assert "destinationPortRange" not in reply


def test_ingress_icmp_synthesizes_icmp_reply():
    body = sg([{"id": "sg-a", "ingress": [{"protocol": "ICMP", "ipv4Cidr": "10.180.0.0/16"}]}])
    assert len(body["rules"]) == 2
    incoming = by_name(body["rules"], "g0-r0-in")
    assert incoming["protocol"] == "ICMP"
    assert incoming["direction"] == "INGRESS"
    reply = by_name(body["rules"], "g0-r0-in-reply")
    assert reply["protocol"] == "ICMP"
    assert reply["direction"] == "EGRESS"
    assert reply["destinationPrefix"] == "10.180.0.0/16"


def test_egress_icmp_synthesizes_inbound_reply():
    body = sg([{"id": "sg-a", "egress": [{"protocol": "ICMP", "ipv4Cidr": "10.180.0.0/16"}]}])
    assert len(body["rules"]) == 2
    out = by_name(body["rules"], "g0-r0-out")
    assert out["direction"] == "EGRESS"
    assert out["destinationPrefix"] == "10.180.0.0/16"
    reply = by_name(body["rules"], "g0-r0-out-reply")
    assert reply["direction"] == "INGRESS"
    assert reply["sourcePrefix"] == "10.180.0.0/16"


# --- union of several groups ----------------------------------------------


def test_union_of_groups_and_labels():
    body = sg(
        [
            {"id": "sg-a", "ingress": [{"protocol": "TCP", "portFrom": 22, "portTo": 22, "ipv4Cidr": "10.0.0.0/8"}]},
            {"id": "sg-b", "egress": [{"protocol": "TCP", "portFrom": 80, "portTo": 80, "ipv4Cidr": "0.0.0.0/0"}]},
        ]
    )
    assert body["name"] == "osac-bmi-uid"
    assert body["labels"]["osacOwnerId"] == "bmi-uid"
    assert body["labels"]["osacOwnerKind"] == "baremetalinstance"
    assert body["labels"] == {"osacOwnerId": "bmi-uid", "osacOwnerKind": "baremetalinstance"}
    assert body["description"] == "OSAC SecurityGroups: g0=sg-a g1=sg-b"
    assert [rule["name"] for rule in body["rules"]] == ["g0-r0-in", "g0-r0-in-reply", "g1-r0-out"]
    assert len(body["rules"]) == 3  # ssh-in + reply + http-out


def test_duplicate_rules_across_groups_are_deduplicated():
    same = {"protocol": "TCP", "portFrom": 22, "portTo": 22, "ipv4Cidr": "10.0.0.0/8"}
    body = sg([{"id": "sg-a", "ingress": [same]}, {"id": "sg-b", "ingress": [dict(same)]}])
    assert len(body["rules"]) == 2  # one pair, not two
    priorities = [r["priority"] for r in body["rules"]]
    assert sorted(priorities) == priorities


def test_translation_is_deterministic():
    groups = [{"id": "sg-a", "ingress": [{"protocol": "TCP", "portFrom": 22, "portTo": 22, "ipv4Cidr": "10.0.0.0/8"}]}]
    assert sg(groups) == sg(groups)


# --- normalization ---------------------------------------------------------


def test_proto_enum_prefix_and_snake_case_are_normalized():
    body = sg(
        [
            {
                "id": "sg-a",
                "egress": [{"protocol": "PROTOCOL_TCP", "port_from": 443, "port_to": 443, "ipv4_cidr": "0.0.0.0/0"}],
            }
        ]
    )
    out = body["rules"][0]
    assert out["protocol"] == "TCP"
    assert out["destinationPortRange"] == "443-443"


# --- rejections ------------------------------------------------------------


@pytest.mark.parametrize(
    "rule_dict,fragment",
    [
        ({"protocol": "ALL", "ipv4Cidr": "0.0.0.0/0"}, "protocol ALL cannot be translated"),
        ({"protocol": "PROTOCOL_UNSPECIFIED", "ipv4Cidr": "0.0.0.0/0"}, "unsupported protocol"),
        ({"protocol": "TCP", "portFrom": 80, "portTo": 80, "ipv4Cidr": "2001:db8::/32"}, "IPv6 CIDR"),
        ({"protocol": "TCP", "portFrom": 80, "portTo": 80, "ipv4Cidr": "not-a-cidr"}, "not a valid CIDR"),
    ],
)
def test_non_translatable_shapes_reject(rule_dict, fragment):
    with pytest.raises(NsgTranslationError, match=fragment):
        sg([{"id": "sg-a", "egress": [rule_dict]}])


def test_portless_tcp_rejects():
    with pytest.raises(NsgTranslationError, match="stateful egress requires a destination port"):
        sg([{"id": "sg-a", "egress": [{"protocol": "TCP", "ipv4Cidr": "0.0.0.0/0"}]}])


def test_all_errors_are_reported_at_once():
    with pytest.raises(NsgTranslationError) as excinfo:
        sg(
            [
                {
                    "id": "sg-a",
                    "egress": [
                        {"protocol": "ALL", "ipv4Cidr": "0.0.0.0/0"},
                        {"protocol": "TCP", "ipv4Cidr": "0.0.0.0/0"},
                    ],
                }
            ]
        )
    message = str(excinfo.value)
    assert "protocol ALL" in message
    assert "destination port" in message


# --- expansion budget ------------------------------------------------------


def test_expansion_over_budget_rejects_with_count():
    # 101 ingress ports -> main (101) + reply (101) = 202 > 200.
    with pytest.raises(NsgTranslationError, match=r"expand to 202 .*limit of 200"):
        sg([{"id": "sg-a", "ingress": [{"protocol": "TCP", "portFrom": 1, "portTo": 101, "ipv4Cidr": "0.0.0.0/0"}]}])


def test_expansion_at_budget_passes():
    # 100 egress ports -> single reflexive rule -> 100 <= 200.
    body = sg([{"id": "sg-a", "egress": [{"protocol": "TCP", "portFrom": 1, "portTo": 100, "ipv4Cidr": "0.0.0.0/0"}]}])
    assert body["rules"][0]["destinationPortRange"] == "1-100"


def test_custom_expansion_limit():
    with pytest.raises(NsgTranslationError, match="limit of 50"):
        translate_security_groups(
            "bmi-uid",
            [{"id": "sg-a", "egress": [{"protocol": "TCP", "portFrom": 1, "portTo": 51, "ipv4Cidr": "0.0.0.0/0"}]}],
            max_expanded_rules=50,
        )


# --- empty union -----------------------------------------------------------


def test_empty_union_translates_to_deny_all():
    body = sg([{"id": "sg-a", "ingress": [], "egress": []}])
    assert body["rules"] == []
    assert body["statefulEgress"] is True  # inert with no rules


def test_module_constants():
    assert nsg.MAX_EXPANDED_RULES == 200


# --- SecurityGroup CR shape ------------------------------------------------


def test_cr_rules_use_source_and_destination_cidr():
    # The role reads SecurityGroup CRs: lowercase protocols and the peer CIDR
    # in sourceCidr (ingress) or destinationCidr (egress).
    body = sg(
        [
            {
                "id": "sg-a",
                "ingress": [{"protocol": "tcp", "portFrom": 22, "portTo": 22, "sourceCidr": "10.180.0.0/16"}],
                "egress": [{"protocol": "udp", "portFrom": 53, "portTo": 53, "destinationCidr": "10.0.0.0/8"}],
            }
        ]
    )
    assert by_name(body["rules"], "g0-r0-in")["sourcePrefix"] == "10.180.0.0/16"
    assert by_name(body["rules"], "g0-r0-in-reply")["destinationPrefix"] == "10.180.0.0/16"
    assert by_name(body["rules"], "g0-r1-out")["destinationPrefix"] == "10.0.0.0/8"
    assert by_name(body["rules"], "g0-r1-out")["protocol"] == "UDP"


def test_cr_rule_without_its_peer_cidr_rejects():
    with pytest.raises(NsgTranslationError, match="'None' is not a valid CIDR"):
        sg([{"id": "sg-a", "ingress": [{"protocol": "tcp", "portFrom": 22, "portTo": 22, "destinationCidr": "10.0.0.0/8"}]}])


def test_group_order_does_not_change_the_body():
    a = {"id": "sg-a", "ingress": [{"protocol": "tcp", "portFrom": 22, "portTo": 22, "sourceCidr": "10.0.0.0/8"}]}
    b = {"id": "sg-b", "egress": [{"protocol": "tcp", "portFrom": 443, "portTo": 443, "destinationCidr": "0.0.0.0/0"}]}
    assert sg([a, b]) == sg([b, a])


def test_description_lists_the_groups_within_the_nico_limit():
    groups = [{"id": f"01a26218-e82a-7256-a20d-6585150000{index:02d}"} for index in range(40)]
    body = sg(groups)
    assert len(body["description"]) <= 1024
    assert body["description"].startswith("OSAC SecurityGroups: g0=01a26218-e82a-7256-a20d-658515000000 g1=")
    assert body["description"].endswith(" more)")
    assert all(len(value) <= 255 for value in body["labels"].values())


def test_rejection_names_the_security_group_and_rule():
    with pytest.raises(NsgTranslationError, match="SecurityGroup sg-b egress rule 1: protocol ALL"):
        sg([{"id": "sg-a", "ingress": [{"protocol": "icmp", "sourceCidr": "10.0.0.0/8"}]},
            {"id": "sg-b", "egress": [{"protocol": "icmp", "destinationCidr": "0.0.0.0/0"},
                                      {"protocol": "all", "destinationCidr": "0.0.0.0/0"}]}])
