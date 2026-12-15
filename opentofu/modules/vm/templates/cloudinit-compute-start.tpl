#cloud-config
# Copyright (c) 2024, 2026, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v1.0 as shown at http://oss.oracle.com/licenses/upl.

runcmd:
  - su - oracleai -c 'cd /app && AIO_ENV=vm TNS_ADMIN=/app/tns_admin /app/.venv/bin/python -m server.app.auth.setup' || exit 1
  - semanage fcontext -a -t bin_t "/app(/.*)?"
  - restorecon -RF /app
  - systemctl daemon-reexec
  - systemctl daemon-reload
  - systemctl enable ai-optimizer.service
  - systemctl start ai-optimizer.service
  - rm /tmp/app_setup.sh /tmp/root_setup.sh
