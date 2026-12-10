# NICo FNN network realization pilot (retired)

The first FNN pilot created the NICo VPC and VPC Prefix from the bare-metal
instance job (`NICO_BMAAS_FNN_AUTO_CREATE`), with private
`BareMetalPlacementTarget` selection and one tenant IP Block
(`NICO_BMAAS_IP_BLOCK_ID`). That mode was removed.

NICo is now the OSAC fabric manager for the pilot: the OSAC VirtualNetwork and
Subnet create their NICo IP Block, Allocation, VPC and VPC Prefix, and a
bare-metal instance attaches to the Prefix of its Subnet. Use the
[NICo fabric manager Launchpad demo](nico-fnn-fabric-manager-demo.md).

Credentials with pre-created VPC and Prefix IDs (`NICO_BMAAS_VPC_ID`,
`NICO_BMAAS_VPC_PREFIX_ID`) still work.
