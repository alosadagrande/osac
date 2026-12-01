/*
Copyright (c) 2026 Red Hat Inc.

Licensed under the Apache License, Version 2.0 (the "License"); you may not use this file except in compliance with the
License. You may obtain a copy of the License at

  http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software distributed under the License is distributed on an
"AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the License for the specific
language governing permissions and limitations under the License.
*/

package servers

import (
	"net/netip"

	. "github.com/onsi/ginkgo/v2"
	. "github.com/onsi/gomega"
	grpccodes "google.golang.org/grpc/codes"
	grpcstatus "google.golang.org/grpc/status"
	"google.golang.org/protobuf/types/known/timestamppb"

	privatev1 "github.com/osac-project/osac/proto/gen/osac/private/v1"
)

var _ = Describe("selectNicoPlacementTarget", func() {
	const tenant = "tenant1"
	subnet := netip.MustParsePrefix("10.181.0.32/28")

	target := func(id string, ready bool, block string, types ...string) *privatev1.BareMetalPlacementTarget {
		var mappings []*privatev1.BareMetalPlacementInstanceTypeMapping
		for _, t := range types {
			mappings = append(mappings, &privatev1.BareMetalPlacementInstanceTypeMapping{
				OsacInstanceTypeId: t, NicoInstanceTypeId: "fce88359-c3bc-48b7-8029-b0f4466a2538",
			})
		}
		status := &privatev1.BareMetalPlacementTargetStatus{Ready: ready, ObservedIpBlockCidr: block}
		if ready {
			status.ValidatedFingerprint = "fingerprint"
			status.ValidatedAt = timestamppb.Now()
		}
		return &privatev1.BareMetalPlacementTarget{
			Id:       id,
			Metadata: &privatev1.Metadata{Tenant: tenant},
			Spec: &privatev1.BareMetalPlacementTargetSpec{
				OsacTenantId: tenant, SiteId: "site-a", NetworkConfigRef: "fnn", ProviderConfigRef: "pool",
				InstanceTypeMappings: mappings,
			},
			Status: status,
		}
	}

	It("selects the Ready target whose IP Block contains the Subnet", func() {
		selected, providerType, err := selectNicoPlacementTarget([]*privatev1.BareMetalPlacementTarget{
			target("other-block", true, "10.180.65.0/24", "gb300"),
			target("match", true, "10.181.0.0/24", "gb300"),
		}, tenant, "gb300", subnet)
		Expect(err).NotTo(HaveOccurred())
		Expect(selected.GetId()).To(Equal("match"))
		Expect(providerType).To(Equal("fce88359-c3bc-48b7-8029-b0f4466a2538"))
	})

	DescribeTable("explains why no target can serve the BMI",
		func(targets []*privatev1.BareMetalPlacementTarget, code grpccodes.Code, message string) {
			_, _, err := selectNicoPlacementTarget(targets, tenant, "gb300", subnet)
			Expect(grpcstatus.Code(err)).To(Equal(code))
			Expect(err.Error()).To(ContainSubstring(message))
		},
		Entry("hardware not offered to the tenant",
			[]*privatev1.BareMetalPlacementTarget{target("t", true, "10.181.0.0/24", "other-type")},
			grpccodes.FailedPrecondition, "not offered to this tenant"),
		Entry("only an unready target offers the hardware",
			[]*privatev1.BareMetalPlacementTarget{target("t", false, "10.181.0.0/24", "gb300")},
			grpccodes.Unavailable, "temporarily unavailable"),
		Entry("Subnet outside every Ready IP Block",
			[]*privatev1.BareMetalPlacementTarget{target("t", true, "10.180.65.0/24", "gb300")},
			grpccodes.FailedPrecondition, "this Subnet cannot be used"),
		Entry("two Ready targets contain the Subnet",
			[]*privatev1.BareMetalPlacementTarget{
				target("a", true, "10.181.0.0/24", "gb300"), target("b", true, "10.181.0.0/16", "gb300"),
			},
			grpccodes.FailedPrecondition, "more than one compatible"),
	)
})

var _ = Describe("nicoPrefixOverlaps", func() {
	target := &privatev1.BareMetalPlacementTarget{
		Spec: &privatev1.BareMetalPlacementTargetSpec{SiteId: "site-a", NetworkConfigRef: "fnn"},
	}
	requested := netip.MustParsePrefix("10.181.0.32/28")

	prefix := func(subnet, site, config, cidr string, state privatev1.NetworkRealizationState) *privatev1.NetworkRealization {
		return &privatev1.NetworkRealization{
			Metadata: &privatev1.Metadata{},
			Spec: &privatev1.NetworkRealizationSpec{
				OsacSubnetId: subnet, SiteId: site, NetworkConfigRef: config, RequestedCidr: cidr,
			},
			Status: &privatev1.NetworkRealizationStatus{State: state},
		}
	}
	pending := privatev1.NetworkRealizationState_NETWORK_REALIZATION_STATE_PENDING
	deleted := privatev1.NetworkRealizationState_NETWORK_REALIZATION_STATE_DELETED

	DescribeTable("detects a realized Prefix of another Subnet in the same block",
		func(realization *privatev1.NetworkRealization, overlaps bool) {
			Expect(nicoPrefixOverlaps([]*privatev1.NetworkRealization{realization}, "sn-b", target, requested)).To(Equal(overlaps))
		},
		Entry("same CIDR, other Subnet", prefix("sn-a", "site-a", "fnn", "10.181.0.32/28", pending), true),
		Entry("containing CIDR, other Subnet", prefix("sn-a", "site-a", "fnn", "10.181.0.0/24", pending), true),
		Entry("same Subnet is reused", prefix("sn-b", "site-a", "fnn", "10.181.0.32/28", pending), false),
		Entry("disjoint CIDR", prefix("sn-a", "site-a", "fnn", "10.181.0.48/28", pending), false),
		Entry("other site", prefix("sn-a", "site-b", "fnn", "10.181.0.32/28", pending), false),
		Entry("other network configuration", prefix("sn-a", "site-a", "other", "10.181.0.32/28", pending), false),
		Entry("deleted realization", prefix("sn-a", "site-a", "fnn", "10.181.0.32/28", deleted), false),
		Entry("VPC realization (no Subnet)", prefix("", "site-a", "fnn", "", pending), false),
	)
})
