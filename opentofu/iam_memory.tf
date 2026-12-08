# Copyright (c) 2024, 2026, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v1.0 as shown at http://oss.oracle.com/upl.

locals {
  uses_oci_memory    = local.uses_oci_oidc && var.byo_db_type == ""
  memory_db_audience = "${local.oidc_audience}agent-memory/"
  memory_db_scope    = "${local.memory_db_audience}connect"
  memory_oci = local.uses_oci_memory ? {
    group            = oci_identity_domains_group.optimizer_users[0].display_name
    scope            = local.memory_db_scope
    client_id        = oci_identity_domains_app.memory_server[0].name
    client_secret    = oci_identity_domains_app.memory_server[0].client_secret
    db_app_id        = oci_identity_domains_app.memory_database[0].id
    db_client_id     = oci_identity_domains_app.memory_database[0].name
    db_client_secret = oci_identity_domains_app.memory_database[0].client_secret
    runtime_user     = "AIO_MEMORY_RUNTIME"
    runtime_password = random_password.memory_runtime[0].result
  } : {}
}

resource "random_password" "memory_runtime" {
  count   = local.uses_oci_memory ? 1 : 0
  length  = 28
  special = false
}

resource "oci_identity_domains_app" "memory_database" {
  count             = local.uses_oci_memory ? 1 : 0
  idcs_endpoint     = local.optimizer_identity_domain.url
  schemas           = ["urn:ietf:params:scim:schemas:oracle:idcs:App"]
  display_name      = "${local.label_prefix} Agent Memory Database"
  active            = true
  client_type       = "confidential"
  is_oauth_client   = true
  is_oauth_resource = true
  allowed_grants    = ["client_credentials"]
  audience          = local.memory_db_audience
  trust_scope       = "Explicit"
  force_delete      = true

  based_on_template {
    value = "CustomWebAppTemplateId"
  }

  scopes {
    value            = "connect"
    display_name     = "Connect to Agent Memory database"
    requires_consent = false
  }

  lifecycle {
    ignore_changes = [schemas]
  }
  provider = oci-patched.home_region
}

resource "oci_identity_domains_app" "memory_server" {
  count           = local.uses_oci_memory ? 1 : 0
  idcs_endpoint   = local.optimizer_identity_domain.url
  schemas         = ["urn:ietf:params:scim:schemas:oracle:idcs:App"]
  display_name    = "${local.label_prefix} Agent Memory Server"
  active          = true
  client_type     = "confidential"
  is_oauth_client = true
  allowed_grants  = ["client_credentials"]
  trust_scope     = "Explicit"
  force_delete    = true

  based_on_template {
    value = "CustomWebAppTemplateId"
  }

  allowed_scopes {
    fqs = "${oci_identity_domains_app.memory_database[0].audience}connect"
  }

  lifecycle {
    ignore_changes = [schemas]
  }

  provider = oci-patched.home_region
}
