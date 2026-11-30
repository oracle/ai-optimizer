# Copyright (c) 2024, 2026, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v1.0 as shown at http://oss.oracle.com/licenses/upl.
# spell-checker: disable

resource "oci_identity_dynamic_group" "compute_dynamic_group" {
  compartment_id = var.tenancy_id
  name           = format("%s-compute-dyngrp", var.label_prefix)
  description    = format("%s Dynamic Group - Computes", var.label_prefix)
  matching_rule = format(
    "All {instance.compartment.id = '%s', instance.id = '%s'}",
    var.compartment_id, oci_core_instance.instance.id
  )
  provider = oci.home_region
}

resource "oci_identity_policy" "identity_node_policies" {
  compartment_id = var.tenancy_id
  name           = format("%s-compute-instance-policy", var.label_prefix)
  description    = format("%s InstancePrinciples", var.label_prefix)
  statements = compact([
    contains(["ADB", "ADB-S"], var.db_conn.db_type) ? format(
      "allow dynamic-group %s to use autonomous-database-family in compartment id %s where target.id = '%s'",
      oci_identity_dynamic_group.compute_dynamic_group.name, var.compartment_id, var.db_ocid
    ) : null,
    format(
      "allow dynamic-group %s to use generative-ai-family in compartment id %s",
      oci_identity_dynamic_group.compute_dynamic_group.name, var.compartment_id
    ),
    var.object_storage_bucket != "" ? format(
      "allow dynamic-group %s to read objectstorage-namespaces in compartment id %s",
      oci_identity_dynamic_group.compute_dynamic_group.name, var.compartment_id
    ) : null,
    var.object_storage_bucket != "" ? format(
      "allow dynamic-group %s to inspect buckets in compartment id %s",
      oci_identity_dynamic_group.compute_dynamic_group.name, var.compartment_id
    ) : null,
    var.object_storage_bucket != "" ? format(
      "allow dynamic-group %s to read objects in compartment id %s where target.bucket.name = '%s'",
      oci_identity_dynamic_group.compute_dynamic_group.name, var.compartment_id, var.object_storage_bucket
    ) : null,
  ])
  provider = oci.home_region
}
