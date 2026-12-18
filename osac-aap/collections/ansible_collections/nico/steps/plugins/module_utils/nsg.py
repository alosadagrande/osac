"""Pure translation from OSAC SecurityGroup rules to a NICo NSG body.

Baseline: NICo 2.4, confirmed manually on 2026-12-17.

- ``statefulEgress`` is reflexive for egress TCP/UDP rules that carry a
  destination port: replies to instance-initiated flows return alone.
- ICMP and portless TCP/UDP are NOT stateful; their replies need explicit
  opposite-direction rules.
- Inbound connections are NEVER stateful: every ingress rule needs a
  synthesized reply rule (service port on the source side, destination
  scoped to the ingress source CIDR to bound the documented deviation).
- Every rule expands on the DPU as src-ports x dst-ports x src-prefixes x
  dst-prefixes against ``max_network_security_group_size`` (200 by
  default); the expansion is pre-computed here so the caller rejects early
  with a useful message instead of relying on the hub's HTTP 400.

OSAC SecurityGroups are stateful by contract, so a rule that cannot be
translated exactly rejects the whole group ("apply exactly or fail").
"""

from __future__ import annotations

from collections.abc import Iterable
from ipaddress import ip_network
from typing import Any

#: Site default for [network_security_group] max_network_security_group_size.
MAX_EXPANDED_RULES = 200

#: NICo accepts priorities 0-60000; all generated rules are PERMIT and the
#: implicit deny closes the policy, so ordering is cosmetic. Deterministic
#: priorities keep reconciles idempotent.
_PRIORITY_START = 100
_PRIORITY_STEP = 10

_TCP = "TCP"
_UDP = "UDP"
_ICMP = "ICMP"
_KNOWN_PROTOCOLS = frozenset({_TCP, _UDP, _ICMP})
_ANY_PREFIX = "0.0.0.0/0"
#: NICo limits an NSG description to 1024 characters.
_DESCRIPTION_MAX = 1024


class NsgTranslationError(Exception):
    """A SecurityGroup cannot be translated exactly to a NICo NSG."""


def _pick(rule: dict[str, Any], *names: str, default: Any = None) -> Any:
    for name in names:
        if rule.get(name) not in (None, ""):
            return rule[name]
    return default


def _normalize_rule(rule: dict[str, Any], direction: str) -> tuple[str, str | None, int | None, int | None]:
    """Return (protocol, cidr, port_from, port_to) from a CR/REST rule dict.

    The SecurityGroup CR keeps the peer CIDR in sourceCidr for ingress rules
    and in destinationCidr for egress rules; the API uses ipv4_cidr.
    """
    protocol = str(_pick(rule, "protocol", "Protocol", default="")).upper()
    if protocol.startswith("PROTOCOL_"):
        protocol = protocol[len("PROTOCOL_") :]
    peer = "sourceCidr" if direction == "ingress" else "destinationCidr"
    cidr = _pick(rule, peer, "ipv4Cidr", "ipv4_cidr", "cidr")
    port_from = _pick(rule, "portFrom", "port_from")
    port_to = _pick(rule, "portTo", "port_to", default=port_from)
    return protocol, cidr, port_from, port_to


def _validate(protocol: str, cidr: str | None, port_from: Any, port_to: Any) -> str | None:
    """Return a rejection reason for the rule, or None when it translates."""
    if protocol == "ALL":
        return (
            "protocol ALL cannot be translated: NICo has no all-protocol "
            "stateful ACL; split the rule into tcp/udp/icmp rules"
        )
    if protocol not in _KNOWN_PROTOCOLS:
        shown = protocol or "<empty>"
        return f"unsupported protocol '{shown}'"
    try:
        network = ip_network(cidr)
    except (TypeError, ValueError):
        return f"'{cidr}' is not a valid CIDR"
    if network.version != 4:
        return f"IPv6 CIDR '{cidr}' is not supported (NICo rules are IPv4-only)"
    if protocol in (_TCP, _UDP):
        if port_from is None or port_to is None:
            return (
                f"portless {protocol} rule cannot be translated exactly: "
                "NICo stateful egress requires a destination port"
            )
        if not 1 <= int(port_from) <= 65535 or not 1 <= int(port_to) <= 65535:
            return f"ports must be within 1-65535, got {port_from}-{port_to}"
        if int(port_from) > int(port_to):
            return f"port_from ({port_from}) must be <= port_to ({port_to})"
    return None


def _rule_expansion(rule: dict[str, Any]) -> int:
    """DPU expansion of one generated rule: ports x prefixes (one prefix each)."""
    ports = rule.get("sourcePortRange") or rule.get("destinationPortRange")
    if ports is None:
        return 1
    start, end = str(ports).split("-")
    return int(end) - int(start) + 1


def _rule(
    name: str, direction: str, protocol: str, priority: int, source: str, destination: str, **ports: str
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "name": name,
        "direction": direction,
        "protocol": protocol,
        "action": "PERMIT",
        "priority": priority,
        "sourcePrefix": source,
        "destinationPrefix": destination,
    }
    body.update(ports)
    return body


def translate_rules(bmi_rules: Iterable[dict[str, Any]], prefix: str = "sg") -> tuple[list[dict[str, Any]], int]:
    """Translate OSAC rules ('ingress'/'egress' keyed dicts) into NICo rules.

    Returns (nico_rules, total_expansion) and raises NsgTranslationError
    collecting every rejection reason.
    """
    errors: list[str] = []
    generated: list[dict[str, Any]] = []
    for index, entry in enumerate(bmi_rules):
        direction = entry["direction"]
        # g<group>-r<rule> names point at the OSAC SecurityGroup and its rule.
        base = entry.get("name", f"{prefix}{index}")
        protocol, cidr, port_from, port_to = _normalize_rule(entry["rule"], direction)
        reason = _validate(protocol, cidr, port_from, port_to)
        if reason:
            errors.append(f"{entry.get('source', f'{direction} rule #{index}')}: {reason}")
            continue
        priority = _PRIORITY_START + _PRIORITY_STEP * (len(generated) + 1)
        if direction == "ingress":
            if protocol in (_TCP, _UDP):
                generated.append(
                    _rule(
                        f"{base}-in",
                        "INGRESS",
                        protocol,
                        priority,
                        str(cidr),
                        _ANY_PREFIX,
                        destinationPortRange=f"{port_from}-{port_to}",
                    )
                )
                # Inbound is never stateful: synthesize the reply leg, with
                # the destination scoped to the trusted source CIDR.
                generated.append(
                    _rule(
                        f"{base}-in-reply",
                        "EGRESS",
                        protocol,
                        priority + 1,
                        _ANY_PREFIX,
                        str(cidr),
                        sourcePortRange=f"{port_from}-{port_to}",
                    )
                )
            else:
                generated.append(_rule(f"{base}-in", "INGRESS", _ICMP, priority, str(cidr), _ANY_PREFIX))
                generated.append(
                    _rule(f"{base}-in-reply", "EGRESS", _ICMP, priority + 1, _ANY_PREFIX, str(cidr))
                )
        else:
            if protocol in (_TCP, _UDP):
                # Reflexive: the reply returns through statefulEgress.
                generated.append(
                    _rule(
                        f"{base}-out",
                        "EGRESS",
                        protocol,
                        priority,
                        _ANY_PREFIX,
                        str(cidr),
                        destinationPortRange=f"{port_from}-{port_to}",
                    )
                )
            else:
                # Egress ICMP is not stateful: synthesize the inbound reply.
                generated.append(_rule(f"{base}-out", "EGRESS", _ICMP, priority, _ANY_PREFIX, str(cidr)))
                generated.append(
                    _rule(f"{base}-out-reply", "INGRESS", _ICMP, priority + 1, str(cidr), _ANY_PREFIX)
                )
    if errors:
        raise NsgTranslationError("; ".join(errors))
    # Two OSAC rules may translate to the same NICo rule (union of groups):
    # deduplicate on the wire fields to save the expansion budget.
    unique: list[dict[str, Any]] = []
    seen: set[tuple[tuple[str, Any], ...]] = set()
    for rule in generated:
        key = tuple(sorted((k, v) for k, v in rule.items() if k not in ("name", "priority")))
        if key not in seen:
            seen.add(key)
            unique.append(rule)
    for position, rule in enumerate(unique):
        rule["priority"] = _PRIORITY_START + _PRIORITY_STEP * (position + 1)
    expansion = sum(_rule_expansion(rule) for rule in unique)
    return unique, expansion


def _describe(sg_ids: list[str]) -> str:
    """Map each g<N> rule prefix to its OSAC SecurityGroup ID.

    The description is informational: the BMI keeps the authoritative list.
    A label cannot hold it (255 characters per value, 10 labels per object).
    """
    text = "OSAC SecurityGroups:"
    for index, sg_id in enumerate(sg_ids):
        item = f" g{index}={sg_id}"
        if len(text) + len(item) > _DESCRIPTION_MAX - 16:
            return text + f" (+{len(sg_ids) - index} more)"
        text += item
    return text


def translate_security_groups(
    bmi_uid: str,
    security_groups: Iterable[dict[str, Any]],
    site_id: str | None = None,
    max_expanded_rules: int = MAX_EXPANDED_RULES,
) -> dict[str, Any]:
    """Translate the union of OSAC SecurityGroups into one NICo NSG body.

    security_groups: iterable of dicts with 'id' and 'ingress'/'egress'
    rule lists (CR camelCase or REST snake_case field spellings accepted).
    Returns a NICo create/update body (no version; the caller merges it on
    update). Raises NsgTranslationError when any rule cannot be translated
    exactly or the expansion budget is exceeded.
    """
    entries: list[dict[str, Any]] = []
    sg_ids: list[str] = []
    # Sort by ID so the same set of groups gives the same body in any order.
    groups = sorted(security_groups, key=lambda group: str(group.get("id", group.get("name", ""))))
    for group_index, group in enumerate(groups):
        sg_id = str(group.get("id", group.get("name", f"sg{group_index}")))
        sg_ids.append(sg_id)
        rule_index = 0
        for direction in ("ingress", "egress"):
            for rule in group.get(direction, []) or []:
                entries.append({"direction": direction, "rule": rule, "name": f"g{group_index}-r{rule_index}",
                                "source": f"SecurityGroup {sg_id} {direction} rule {rule_index}"})
                rule_index += 1
    rules, expansion = translate_rules(entries)
    if expansion > max_expanded_rules:
        raise NsgTranslationError(
            f"translated rules expand to {expansion} DPU rules, above the "
            f"site limit of {max_expanded_rules}; reduce port ranges or split the security groups"
        )
    body: dict[str, Any] = {
        "name": f"osac-{bmi_uid}",
        "description": _describe(sg_ids),
        "labels": {"osacOwnerId": bmi_uid, "osacOwnerKind": "baremetalinstance"},
        "statefulEgress": True,
        "rules": rules,
    }
    if site_id:
        body["siteId"] = site_id
    return body
