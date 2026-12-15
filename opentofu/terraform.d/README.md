# Project-local OCI provider

OpenTofu resolves the `9-patched.1` pin for `local.project/ai-optimizer/oci` to
`9.0.0-patched.1`. The [source patch](9.0.0-patched.1.patch) applies to upstream
OCI provider commit `2e05bde70bf6bcd4d0820384e6baa860e3625d35` (v9.15.0) and
contains three changes.

- Object Storage bucket cleanup before deletion from `b7403d8539`.
- Imported certificate plan and lifecycle handling from `97a2cbc137`.
- Identity Domains application deactivation before deletion, adapted from PR
  #2469 to use App Status Changer.

The main root uses this provider for the managed Object Storage bucket, the
load balancer certificate, and the Optimizer and Agent Memory Identity Domains
applications.

| Package | SHA-256 |
| --- | --- |
| `darwin_arm64` | `c9de990b173087b5b798a5342f49bfde244611948761090959a5f6010a5723ea` |
| `linux_amd64` | `efa5e298560b00b3e952b6e16603c592cf947378b27bd7b7947ed4380eac8213` |

The archives were built with Go 1.27.5 using `CGO_ENABLED=0` and
`go build -mod=vendor -buildvcs=false -trimpath -ldflags="-s -w"`
for each platform. Each archive contains the executable
`terraform-provider-oci_v9.0.0-patched.1` at its root.
