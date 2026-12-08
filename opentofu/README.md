# Oracle AI Optimizer - OpenTofu/Terraform Infrastructure as Code

This directory contains the OpenTofu/Terraform configuration for deploying the Oracle AI Optimizer on Oracle Cloud Infrastructure (OCI).

## Directory Structure

```
opentofu/
├── README.md                    # This file
├── TESTING.md                   # CI/CD testing documentation
├── .gitignore                   # Portable .gitignore (works standalone)
├── examples/                    # Example variable files; **see note below**
│   ├── README.md                # Documentation for examples
│   ├── vm-new-adb.tfvars        # VM with new ADB
│   ├── k8s-new-adb.tfvars       # Kubernetes with new ADB
│   └── ...                      # Other scenarios
├── *.tf                         # Main Terraform configuration
├── versions.tf                  # Track Versions; **see note below**
├── modules/                     # Terraform modules
│   ├── network/
│   ├── kubernetes/
│   └── ...
└── cfgmgt/                      # Configuration management scripts
```

### version.tf

The `version.tf` file is automatically updated during the release cycle.
The contents should otherwise be `app_version = "0.0.0"` to indicate a non-release.

### Example Variable Files

The `examples/` directory contains variable files with placeholder credentials for:

1. **Documentation** - Demonstrates different deployment scenarios
2. **Manual Testing** - Templates for testing with real OCI credentials
3. **Quick Start** - Copy as starting point for real deployments

**Important:** These files contain **placeholder OCIDs and credentials** and will not work for actual deployments. Replace with your real OCI credentials before running `tofu plan`.

See [`examples/README.md`](examples/README.md) for details on each scenario.

## Packaging IaC Stack

The IaC is packaged and attached to each release using GitHub Actions. Below is the manual procedure:

1. Zip the IaC with Archives
    ```bash
    zip -r ai-optimizer-iac.zip . \
      -x ".terraform*" "*/.terraform*" \
      -x "terraform.tfstate*" "*/terraform.tfstate*" "terraform.tfvars*" "*/terraform.tfvars*" \
      -x "cfgmgt/stage/*.*" "*.tfplan*" "examples/*" "*.md" ".gitignore" "*pycache*"
    ```

The archive includes the project-local OCI provider packages under `terraform.d/plugins`.

## Quick Start

### 1. Prerequisites

- OpenTofu/Terraform 1.5+
- OCI account with permission to create the selected infrastructure
- Permission to read users and manage applications, groups, and grants in the deploying OCI user's identity domain
- OCI CLI configured (optional, for easier setup)

### 2. Configure Variables

```bash
# Option A: Use an example as template
cp examples/vm-new-adb.tfvars terraform.tfvars

# Option B: Create from scratch
cat > terraform.tfvars << EOF
tenancy_ocid     = "ocid1.tenancy.oc1..aaa..."
compartment_ocid = "ocid1.compartment.oc1..aaa..."
user_ocid        = "ocid1.user.oc1..aaa..."
fingerprint      = "xx:xx:xx:..."
region           = "us-phoenix-1"
private_key_path = "./private_key.pem"

infrastructure   = "VM"
# ... other variables
EOF
```

### Authentication

`optimizer_authentication` selects one authority:

- `oci_oidc` provisions OCI IAM OIDC and is the default;
- `external_oidc` consumes an existing OIDC registration;
- `local_database` uses Oracle database accounts.

Changing this value starts a fresh authentication realm. The apply preserves infrastructure and shared application data while removing the previous users, sessions, authentication audit records, user workspaces, and user-owned embedding jobs. Switching away from database authentication locks managed member database accounts.

For external OIDC, provide the issuer, audience, required scopes, Admin subject, confidential client ID, and client secret through the `external_oidc_*` variables. The provider must issue signed JWT access tokens for the configured audience. AI Optimizer does not deploy or manage the provider.

Register `https://<client-host>/oauth2callback` as both the callback and post-logout redirect with the provider. The generated OCI secret or supplied external secret is stored in OpenTofu state, so protect state and plan artifacts.

With `local_database`, retrieve the sensitive Client login after apply:

```bash
tofu output -json optimizer_database_login
```

### 3. Deploy

```bash
# Initialize
tofu init

# Preview changes
tofu plan

# Apply
tofu apply

# (Optional) Destroy when done
tofu destroy
```

## Portability

This `opentofu/` directory is **designed to be portable** and can be copied to other projects or used standalone. It includes:

- ✅ Standalone `.gitignore` - Works when copied to another repo
- ✅ Self-contained modules - Remove modules if not applicable
- ✅ Example variable files - Safe placeholder credentials for testing
- ✅ Comprehensive documentation - Self-contained
- ✅ CI/CD testing configs - GitHub Actions workflow examples

### Using in Another Project

To use this infrastructure in another project:

1. **Copy the entire directory:**
   ```bash
   cp -r opentofu/ /path/to/your/project/
   cd /path/to/your/project/opentofu/
   ```

2. **Remove modules that are not required (e.g. VM infrastructure):**
   ```bash
   cd /path/to/your/project/opentofu/
   rm module_vm.tf
   rm -rf modules/vm
   ```

3. **Start with an example:**
   ```bash
   cp examples/vm-new-adb.tfvars terraform.tfvars
   # Edit terraform.tfvars with your real OCI credentials
   ```

4. **Deploy:**
   ```bash
   tofu init
   tofu plan
   tofu apply
   ```

With the default `oci_oidc` selection, the apply enables public access to the selected identity domain's signing certificate and registers an access-controlled OAuth application. The applying user becomes AI Optimizer Admin and is the initial member of the stack's `AIO_<label>_Users` group. The group has access to the application. Manage additional members in OCI IAM.

With a new Autonomous Database, the stack also provisions the database OAuth resource, Server confidential client, and runtime account for Agent Memory. Configure the identity domain to add the `group` claim to access tokens requesting this Optimizer application's `invoke` scope. The claim value is `$user.groups.*.display`. Reuse a compatible rule on shared domains. [Configure OCI IAM custom claims](https://docs.oracle.com/en-us/iaas/Content/Identity/api-getstarted/custom-claims-token.htm).

## Testing

See [`TESTING.md`](TESTING.md) for manual testing requirements. **CI validates syntax only** - infrastructure logic must be tested with real OCI credentials before merging changes.

## Documentation

- **[TESTING.md](TESTING.md)** - CI/CD testing strategy and workflow details
- **[examples/README.md](examples/README.md)** - Example variable files documentation

## Support

For issues or questions:

1. Check the documentation in this directory
2. Review the example files in `examples/`
