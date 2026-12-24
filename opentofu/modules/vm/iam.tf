# Copyright (c) 2024, 2026, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v1.0 as shown at http://oss.oracle.com/licenses/upl.
# spell-checker: disable

resource "oci_identity_dynamic_group" "compute_dynamic_group" {
  compartment_id = var.tenancy_id
  name           = "${var.label_prefix}-compute-dyngrp"
  description    = "${var.label_prefix} Dynamic Group - Computes"
  matching_rule  = "All {instance.compartment.id = '${var.compartment_id}', instance.id = '${oci_core_instance.instance.id}'}"
  provider       = oci.home_region
}

resource "oci_identity_policy" "identity_node_policies" {
  compartment_id = var.tenancy_id
  name           = "${var.label_prefix}-compute-instance-policy"
  description    = "${var.label_prefix} InstancePrinciples"
  statements = compact([
    contains(["ADB", "ADB-S"], var.db_conn.db_type) ? "allow dynamic-group ${oci_identity_dynamic_group.compute_dynamic_group.name} to use autonomous-database-family in compartment id ${var.compartment_id} where target.id = '${var.db_ocid}'" : null,
    "allow dynamic-group ${oci_identity_dynamic_group.compute_dynamic_group.name} to use generative-ai-family in compartment id ${var.compartment_id}",
    var.object_storage_bucket != "" ? "allow dynamic-group ${oci_identity_dynamic_group.compute_dynamic_group.name} to read objectstorage-namespaces in compartment id ${var.compartment_id}" : null,
    var.object_storage_bucket != "" ? "allow dynamic-group ${oci_identity_dynamic_group.compute_dynamic_group.name} to inspect buckets in compartment id ${var.compartment_id}" : null,
    var.object_storage_bucket != "" ? "allow dynamic-group ${oci_identity_dynamic_group.compute_dynamic_group.name} to read objects in compartment id ${var.compartment_id} where target.bucket.name = '${var.object_storage_bucket}'" : null,
  ])
  provider = oci.home_region
}
