# Project-local OCI provider

OpenTofu resolves the `10-patched.1` pin for `local.project/ai-optimizer/oci` to
`10.0.0-patched.1`. The [source patch](10.0.0-patched.1.patch) applies to
upstream OCI provider commit `1708ee1be463f49c2139d9e23fb89fae8f84e899`
(v10.0.0) and contains three changes.

- Object Storage bucket cleanup before deletion from `b7403d8539`.
- Imported certificate plan and lifecycle handling from `97a2cbc137`.
- Identity Domains application deactivation before deletion, adapted from PR
  #2469 to use App Status Changer.

The main root uses this provider for the managed Object Storage bucket, the
load balancer certificate, and the Optimizer and Agent Memory Identity Domains
applications.

| Package | SHA-256 |
| --- | --- |
| `darwin_arm64` | `c5ec1c5b634818554fe999052820a0086cf64e2c94dd4d87c8455c9f216e3b3f` |
| `linux_amd64` | `ca93362181601fc03685969c452912fcb5cb8997d98795528733f943856f4950` |

The archives were built with Go 1.27.5 using `CGO_ENABLED=0` and
`go build -mod=vendor -buildvcs=false -trimpath -ldflags="-s -w"`
for each platform. Each archive contains the executable
`terraform-provider-oci_v10.0.0-patched.1` at its root.
