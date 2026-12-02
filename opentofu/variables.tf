# Copyright (c) 2024, 2026, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v1.0 as shown at http://oss.oracle.com/licenses/upl.
# spell-checker: disable

#########################################################################
# NOTE!! Variables specific to modules are in thier own module_*.tf file
#########################################################################

// Standard Default Vars
variable "deploy_optimizer" {
  description = "Determines if the AI Optimizer and Toolkit is deployed"
  type        = bool
  default     = true
}

variable "optimizer_version" {
  description = "Version to deploy: 'Stable' (latest release), 'Experimental' (main branch), or 'Branch' (specified Git branch)."
  type        = string
  default     = "Stable"
  validation {
    condition     = contains(["Stable", "Experimental", "Branch"], var.optimizer_version)
    error_message = "optimizer_version must be 'Stable', 'Experimental', or 'Branch'."
  }
}

variable "optimizer_branch" {
  description = "Git branch name to deploy from (required when optimizer_version = 'Branch')."
  type        = string
  default     = ""
}

variable "optimizer_authentication" {
  description = "Authentication authority: OCI IAM OIDC, an externally managed OIDC provider, or Oracle database accounts."
  type        = string
  default     = "oci_oidc"
  validation {
    condition     = contains(["oci_oidc", "external_oidc", "local_database"], var.optimizer_authentication)
    error_message = "optimizer_authentication must be 'oci_oidc', 'external_oidc', or 'local_database'."
  }
}

variable "external_oidc_issuer" {
  description = "Exact token issuer for an externally managed OIDC provider."
  type        = string
  default     = ""
}

variable "external_oidc_discovery_url" {
  description = "Optional OIDC discovery endpoint. Defaults to the issuer's well-known OpenID configuration URL."
  type        = string
  default     = ""
}

variable "external_oidc_audience" {
  description = "Audience required in external OIDC access tokens for AI Optimizer Server."
  type        = string
  default     = ""
}

variable "external_oidc_required_scopes" {
  description = "Scopes required in external OIDC access tokens."
  type        = set(string)
  default     = []
}

variable "external_oidc_admin_subject" {
  description = "Exact external OIDC subject mapped to the reserved AI Optimizer Admin."
  type        = string
  default     = ""
}

variable "external_oidc_client_id" {
  description = "Confidential OIDC client identifier used by the Streamlit client."
  type        = string
  default     = ""
}

variable "external_oidc_client_secret" {
  description = "Confidential OIDC client secret used by the Streamlit client."
  type        = string
  default     = ""
  sensitive   = true
}

check "optimizer_branch_required" {
  assert {
    condition     = var.optimizer_version != "Branch" || var.optimizer_branch != ""
    error_message = "optimizer_branch must be set when optimizer_version is 'Branch'."
  }
}

variable "tenancy_ocid" {
  description = "The Tenancy ID of the OCI Cloud Account in which to create the resources."
  type        = string
}

variable "compartment_ocid" {
  description = "The compartment in which to create OCI Resources."
  type        = string
}

variable "region" {
  description = "The OCI Region where resources will be created."
  type        = string
}

variable "user_ocid" {
  description = "The ID of the User that terraform will use to create the resources."
  type        = string
  default     = ""
}

variable "current_user_ocid" {
  description = "DO NOT SET!  This is strictly used for OCI ORM Installs."
  type        = string
  default     = ""
}

variable "fingerprint" {
  description = "Fingerprint of the API private key to use with OCI API."
  type        = string
  default     = ""
}

variable "private_key" {
  description = "The contents of the private key file to use with OCI API. This takes precedence over private_key_path if both are specified in the provider."
  sensitive   = true
  type        = string
  default     = null
}

variable "private_key_path" {
  description = "The path to the OCI API private key."
  type        = string
  default     = ""
}

// Infrastructure Type/Label
variable "label_prefix" {
  description = "Alpha Numeric (less than 12 characters) string that will be prepended to all resources. Leave blank to auto-generate."
  type        = string
  default     = ""
  validation {
    condition     = can(regex("^[a-zA-Z0-9]*$", var.label_prefix)) || length(var.label_prefix) < 12
    error_message = "Must be Alpha Numeric and less than 12 characters."
  }
}

variable "infrastructure" {
  description = "Choose between a full Kubernetes, a light-weight Virtual Machine, or AlwaysFree deployment."
  type        = string
  default     = "VM"
  validation {
    condition     = contains(["Kubernetes", "VM", "AlwaysFree"], var.infrastructure)
    error_message = "Must be either Kubernetes, VM, or AlwaysFree."
  }
}

// Database
variable "byo_db_type" {
  description = "Bring Your Own Database - Type"
  type        = string
  default     = ""
  validation {
    condition     = contains(["", "ADB-S", "OTHER"], var.byo_db_type)
    error_message = "Must be either ADB-S or OTHER."
  }
}

variable "byo_db_password" {
  description = "Bring Your Own Database - Password"
  type        = string
  default     = ""
  sensitive   = true
}

variable "byo_adb_ocid" {
  description = "Bring Your Own Autonomous Database - OCID"
  type        = string
  default     = ""
}

variable "byo_odb_host" {
  description = "Bring Your Own Other Database - Hostname"
  type        = string
  default     = ""
}

variable "byo_odb_port" {
  description = "Bring Your Own Other Database - Port"
  type        = number
  default     = 1521
  validation {
    condition     = var.byo_odb_port >= 1 && var.byo_odb_port <= 65535
    error_message = "byo_odb_port must be between 1 and 65535."
  }
}

variable "byo_odb_service" {
  description = "Bring Your Own Other Database - Service Name"
  type        = string
  default     = ""
}

variable "adb_version" {
  description = "Autonomous Database Version"
  type        = string
  default     = "26ai"
  validation {
    condition     = contains(["26ai"], var.adb_version)
    error_message = "Must be 26ai."
  }
}

variable "adb_ecpu_core_count" {
  description = "Choose how many ECPU cores will be elastically allocated."
  type        = number
  default     = 2
  validation {
    condition     = var.adb_ecpu_core_count >= 2 && var.adb_ecpu_core_count <= 512
    error_message = "ADB ECPU count must be between 2 and 512"
  }
}

variable "adb_data_storage_size_in_gb" {
  description = "Choose ADB Database Data Storage Size in gigabytes."
  type        = number
  default     = 20
  validation {
    condition     = var.adb_data_storage_size_in_gb >= 20 && var.adb_data_storage_size_in_gb <= 393216
    error_message = "Must be equal or greater than 20 and equal or less than 393216."
  }
}

variable "adb_is_cpu_auto_scaling_enabled" {
  type    = bool
  default = true
}

variable "adb_is_storage_auto_scaling_enabled" {
  type    = bool
  default = true
}

variable "adb_license_model" {
  description = "Choose Autonomous Database license model."
  type        = string
  default     = "LICENSE_INCLUDED"
  validation {
    condition     = contains(["LICENSE_INCLUDED", "BRING_YOUR_OWN_LICENSE"], var.adb_license_model)
    error_message = "Must be either LICENSE_INCLUDED or BRING_YOUR_OWN_LICENSE."
  }
}

variable "adb_edition" {
  # Only Applicable when adb_license_model=BYOL
  description = "Oracle Database Edition that applies to the Autonomous databases (BYOL)."
  type        = string
  default     = "ENTERPRISE_EDITION"
  validation {
    condition     = contains(["", "ENTERPRISE_EDITION", "STANDARD_EDITION"], var.adb_edition)
    error_message = "Must be either ENTERPRISE_EDITION or STANDARD_EDITION."
  }
}

variable "adb_whitelist_cidrs" {
  # This is a string and not a list to support ORM/MP input, it will be converted to a list in locals
  description = "Comma separated string of CIDR blocks from which the ADB can be accessed."
  type        = string
  default     = ""
  validation {
    condition     = can(regex("$|((25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9]).(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9]).(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9]).(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])/(3[0-2]|[1-2]?[0-9])(,?)( ?)){1,}$", var.adb_whitelist_cidrs))
    error_message = "Must be a comma separated string of valid CIDRs."
  }
}

variable "adb_networking" {
  description = "Choose the Autonomous Database Network Access."
  type        = string
  default     = "SECURE_ACCESS"
  validation {
    condition     = contains(["PRIVATE_ENDPOINT_ACCESS", "SECURE_ACCESS"], var.adb_networking)
    error_message = "Must be either PRIVATE_ENDPOINT_ACCESS or SECURE_ACCESS."
  }
}

// Compute - Either VM or Node Workers
variable "compute_cpu_shape" {
  description = "Choose the shape of the CPU Computes."
  type        = string
  default     = "VM.Standard.E5.Flex"
  validation {
    condition     = contains(["VM.Standard.E5.Flex", "VM.Standard.E4.Flex", "VM.Standard.A1.Flex", "VM.Standard.A2.Flex"], var.compute_cpu_shape)
    error_message = "Must be either VM.Standard.E5.Flex (x86), VM.Standard.E4.Flex (x86), VM.Standard.A1.Flex (ARM), or VM.Standard.A2.Flex (ARM)"
  }
}

variable "compute_cpu_ocpu" {
  description = "The initial number of CPU(s) for the Computes."
  type        = number
  default     = 2
}

variable "compute_gpu_shape" {
  description = "Choose the shape of the GPU Computes."
  type        = string
  default     = "VM.GPU.A10.1"
  validation {
    condition     = contains(["VM.GPU.A10.1", "VM.GPU.A10.2"], var.compute_gpu_shape)
    error_message = "Must be either VM.GPU.A10.1, or VM.GPU.A10.2."
  }
}

// LoadBalancer
variable "lb_min_shape" {
  description = "LoadBalancer minimum bandwidth (Mbps)."
  type        = number
  default     = 10
}

variable "lb_max_shape" {
  description = "LoadBalancer maximum bandwidth (Mbps)."
  type        = number
  default     = 10
}

// TLS
variable "ssl_mode" {
  description = "TLS certificate mode: 'self-signed' (auto-generated cert) or 'provided' (user-supplied cert/key)."
  type        = string
  default     = "self-signed"
  validation {
    condition     = contains(["self-signed", "provided"], var.ssl_mode)
    error_message = "ssl_mode must be 'self-signed' or 'provided'."
  }
}

variable "ssl_hostname" {
  description = "Public DNS hostname for the load balancer TLS listener."
  type        = string
  default     = ""
  validation {
    condition = var.ssl_hostname == "" || can(regex(
      "^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+$",
      var.ssl_hostname,
    ))
    error_message = "ssl_hostname must be a DNS hostname without a scheme, port, path, or trailing dot."
  }
}

variable "ssl_certificate" {
  description = "PEM-encoded TLS certificate (required when ssl_mode = 'provided')."
  type        = string
  default     = ""
  sensitive   = true
}

variable "ssl_private_key" {
  description = "PEM-encoded TLS private key (required when ssl_mode = 'provided')."
  type        = string
  default     = ""
  sensitive   = true
}

check "ssl_provided_requires_cert_and_key" {
  assert {
    condition     = var.ssl_mode != "provided" || (var.ssl_certificate != "" && var.ssl_private_key != "")
    error_message = "ssl_certificate and ssl_private_key must be set when ssl_mode is 'provided'."
  }
}

check "ssl_requires_hostname" {
  assert {
    condition     = var.ssl_mode != "provided" || var.ssl_hostname != ""
    error_message = "ssl_hostname must be set when ssl_mode is 'provided'."
  }
}

// NSGs
variable "client_allowed_cidrs" {
  description = "Comma separated string of CIDR blocks from which the application client can be accessed."
  type        = string
  default     = "0.0.0.0/0"
  validation {
    condition     = can(regex("$|((25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9]).(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9]).(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9]).(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])/(3[0-2]|[1-2]?[0-9])(,?)( ?)){1,}$", var.client_allowed_cidrs))
    error_message = "Must be a comma separated string of valid CIDRs."
  }
}

variable "server_allowed_cidrs" {
  description = "Comma separated string of CIDR blocks from which the application server can be accessed."
  type        = string
  default     = "127.0.0.0/8"
  validation {
    condition     = can(regex("$|((25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9]).(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9]).(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9]).(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])/(3[0-2]|[1-2]?[0-9])(,?)( ?)){1,}$", var.server_allowed_cidrs))
    error_message = "Must be a comma separated string of valid CIDRs."
  }
}

variable "prov_object_storage" {
  description = "If enabled, OCI corpus source will be limited to this bucket."
  type        = bool
  default     = false
}
