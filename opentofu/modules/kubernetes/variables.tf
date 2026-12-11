# Copyright (c) 2024, 2026, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v1.0 as shown at http://oss.oracle.com/licenses/upl.
# spell-checker: disable

variable "tenancy_id" {
  type = string
}

variable "compartment_id" {
  type = string
}

variable "vcn_id" {
  type = string
}

variable "oci_services" {
  description = "OCI Services Network object containing id, name, and cidr_block"
  type = object({
    cidr_block = string
    id         = string
    name       = string
  })
}

variable "public_subnet_id" {
  type = string
}

variable "private_subnet_id" {
  type = string
}

variable "orm_install" {
  type = bool
}

variable "lb" {
  type = object({
    id             = string
    compartment_id = string
    ip_address_details = list(object({
      ip_address = string
    }))
    shape_details = list(object({
      minimum_bandwidth_in_mbps = number
      maximum_bandwidth_in_mbps = number
    }))
  })
}

variable "region" {
  type = string
}

variable "availability_domains" {
  type = list(any)
}

variable "label_prefix" {
  type = string
}

variable "db_ocid" {
  type = string
}
variable "db_name" {
  type = string
}

variable "db_conn" {
  type = object({
    db_type  = string
    username = string
    password = string
    service  = string
  })
  validation {
    condition = alltrue([
      trimspace(var.db_conn.username) != "",
      trimspace(var.db_conn.password) != "",
      trimspace(var.db_conn.service) != "",
    ])
    error_message = "db_conn must provide a non-empty username, password, and service."
  }
}

variable "kubernetes_version" {
  type = string
}

variable "node_pool_gpu_deploy" {
  type = bool
}

variable "cpu_node_pool_size" {
  type = number
}

variable "gpu_node_pool_size" {
  type = number
}

variable "compute_gpu_shape" {
  type = string
}

variable "compute_os_ver" {
  type = string
}

variable "compute_cpu_shape" {
  type = string
}

variable "compute_cpu_ocpu" {
  type = number
}

variable "lb_nsg_id" {
  type = string
}

variable "api_endpoint_allowed_cidrs" {
  type    = string
  default = ""
}

variable "run_cfgmgt" {
  type = bool
}

variable "byo_ocir_url" {
  type = string
}

variable "is_observability_enabled" {
  type = bool
}

variable "use_cluster_addons" {
  type    = bool
  default = true
}

variable "optimizer_version" {
  type = string
}

variable "optimizer_branch" {
  type = string
}

variable "app_version" {
  type = string
}

variable "deploy_optimizer" {
  type    = bool
  default = true
}

variable "ssl_cert_pem" {
  type      = string
  default   = ""
  sensitive = true
}

variable "ssl_key_pem" {
  type      = string
  default   = ""
  sensitive = true
}

variable "ssl_hostname" {
  type = string
}

variable "lb_certificate_ocid" {
  type = string
}

variable "client_cookie_secret" {
  description = "Streamlit signed-cookie key supplied explicitly by OpenTofu so the value remains stable across deployment renders."
  type        = string
  sensitive   = true
}

variable "oidc_issuer" {
  type = string
}

variable "oidc_discovery_url" {
  type = string
}

variable "oidc_audience" {
  type = string
}

variable "oidc_required_scopes" {
  type = set(string)
}

variable "oidc_client_id" {
  type = string
}

variable "oidc_client_secret" {
  type      = string
  sensitive = true
}

variable "memory_oci" {
  type      = map(string)
  sensitive = true
  default   = {}
}

variable "oidc_redirect_uri" {
  type = string
}

variable "oidc_admin_subject" {
  type = string
}

variable "oidc_public_server_url" {
  type = string
}

variable "object_storage_bucket" {
  type    = string
  default = ""
}

variable "namespace" {
  type = string
}
