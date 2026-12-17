#cloud-config
# Copyright (c) 2024, 2026, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v1.0 as shown at http://oss.oracle.com/licenses/upl.
# spell-checker: disable

package_update: false
# Packages are installed via /tmp/install_packages.sh (provided by the
# compute template, see cloudinit-compute.tpl). Cloud-config's `packages:`
# fires before the OCI VCN resolver is reliably ready.

write_files:
%{ if length(memory_oci) > 0 ~}
  - path: /run/aio-memory-db-setup.sh
    permissions: '0700'
    content: |
      #!/bin/bash
      set -eu
      export AIO_AUTH_SETUP_PRIV_USERNAME=ADMIN
      export AIO_AUTH_SETUP_PRIV_PASSWORD=$(printf '%s' '${base64encode(db_password)}' | base64 -d)
      export AIO_MEMORY_OCI_DB_APP_ID=$(printf '%s' '${base64encode(memory_oci.db_app_id)}' | base64 -d)
      export AIO_MEMORY_OCI_DB_CLIENT_ID=$(printf '%s' '${base64encode(memory_oci.db_client_id)}' | base64 -d)
      export AIO_MEMORY_OCI_DB_CLIENT_SECRET=$(printf '%s' '${base64encode(memory_oci.db_client_secret)}' | base64 -d)
      cd /app
      runuser -u oracleai -- env AIO_ENV=vm TNS_ADMIN=/app/tns_admin \
        /app/.venv/bin/python -m server.app.auth.setup --memory-database-only
%{ endif ~}
  - path: /tmp/db_priv_sql.sh
    permissions: '0755'
    content: |
      export API_SERVER_HOST=$(hostname -f)
      export DB_DBA_USER='${db_dba_user}'
      export AIO_DB_USERNAME='AI_OPTIMIZER'
      export AIO_DB_PASSWORD='${db_password}'
      export AIO_DB_DSN='${db_service}'

      echo "Starting Database Configuration"
      sql /nolog <<EOF
      WHENEVER SQLERROR EXIT 1
      WHENEVER OSERROR EXIT 1
      set cloudconfig /app/tns_admin/wallet.zip
      connect $DB_DBA_USER/$AIO_DB_PASSWORD@$AIO_DB_DSN
      DECLARE
        l_conn_user VARCHAR2(255);
        l_user      VARCHAR2(255);
        l_tblspace  VARCHAR2(255);
        package_missing EXCEPTION;
        PRAGMA EXCEPTION_INIT(package_missing, -4042);
      BEGIN
        BEGIN
            SELECT user INTO l_conn_user FROM DUAL;
            SELECT username INTO l_user FROM DBA_USERS WHERE USERNAME='$AIO_DB_USERNAME';
        EXCEPTION WHEN no_data_found THEN
            EXECUTE IMMEDIATE 'CREATE USER "$AIO_DB_USERNAME" IDENTIFIED BY "$AIO_DB_PASSWORD"';
        END;
        SELECT default_tablespace INTO l_tblspace FROM dba_users WHERE username = '$AIO_DB_USERNAME';
        EXECUTE IMMEDIATE 'ALTER USER "$AIO_DB_USERNAME" QUOTA UNLIMITED ON ' || l_tblspace;
        EXECUTE IMMEDIATE 'GRANT DB_DEVELOPER_ROLE TO "$AIO_DB_USERNAME"';
        EXECUTE IMMEDIATE 'GRANT CREATE ROLE TO "$AIO_DB_USERNAME"';
        EXECUTE IMMEDIATE 'GRANT EXECUTE ON SYS.DBMS_AQ TO "$AIO_DB_USERNAME"';
        BEGIN
          EXECUTE IMMEDIATE 'GRANT EXECUTE ON DBMS_CLOUD_AI TO "$AIO_DB_USERNAME"';
          EXECUTE IMMEDIATE 'GRANT EXECUTE ON DBMS_CLOUD_PIPELINE TO "$AIO_DB_USERNAME"';
        EXCEPTION WHEN package_missing THEN
          DBMS_OUTPUT.PUT_LINE('DBMS_CLOUD Packages do not exist, skipping grants.');
        END;
        EXECUTE IMMEDIATE 'ALTER USER "$AIO_DB_USERNAME" DEFAULT ROLE ALL';
      END;
      /
      DECLARE
        l_count PLS_INTEGER;
        l_enqueue_enabled VARCHAR2(8);
        l_dequeue_enabled VARCHAR2(8);
        l_queue VARCHAR2(511);
      BEGIN
        FOR q IN (
          SELECT 'AIO_JOB_WORK_QUEUE' AS queue_name, 'AIO_JOB_WORK_EXCEPTION_QUEUE' AS exception_name FROM dual
          UNION ALL
          SELECT 'AIO_JOB_EVALUATION_QUEUE', 'AIO_JOB_EVAL_EXCEPTION_QUEUE' FROM dual
          UNION ALL
          SELECT 'AIO_SCHEDULE_TICK_QUEUE', 'AIO_SCHEDULE_TICK_EXCEPTION' FROM dual
        ) LOOP
        l_queue := '"$AIO_DB_USERNAME".' || q.queue_name;
        SELECT COUNT(*) INTO l_count FROM all_queues
         WHERE owner = UPPER('$AIO_DB_USERNAME') AND name = q.queue_name;
        IF l_count = 0 THEN
          DBMS_AQADM.CREATE_TRANSACTIONAL_EVENT_QUEUE(
            queue_name => l_queue,
            queue_payload_type => 'RAW',
            multiple_consumers => FALSE,
            max_retries => 3,
            comment => 'AI Optimizer durable automation work'
          );
        END IF;
        SELECT COUNT(*) INTO l_count FROM all_queues
         WHERE owner = UPPER('$AIO_DB_USERNAME') AND name = q.exception_name;
        IF l_count = 0 THEN
          DBMS_AQADM.CREATE_EQ_EXCEPTION_QUEUE(
            queue_name => l_queue,
            exception_queue_name => q.exception_name
          );
        END IF;
        SELECT enqueue_enabled, dequeue_enabled
          INTO l_enqueue_enabled, l_dequeue_enabled
          FROM all_queues
         WHERE owner = UPPER('$AIO_DB_USERNAME') AND name = q.queue_name;
        IF TRIM(l_enqueue_enabled) <> 'YES' OR TRIM(l_dequeue_enabled) <> 'YES' THEN
          DBMS_AQADM.START_QUEUE(queue_name => l_queue);
        END IF;
        END LOOP;
      END;
      /
      -- Deep Data Security privileges (Oracle AI Database 26ai). Applied independently and tolerant
      -- of failure, so provisioning continues unchanged on databases that do not support Deep Data
      -- Security (each unsupported grant errors and is skipped). AIO_DDS_ROLE is a standard role
      -- carrying CREATE SESSION: the app grants it to local data roles at creation, so end users
      -- assigned those data roles can connect (connect-as). CREATE ROLE re-runs error harmlessly.
      BEGIN
        FOR g IN (SELECT column_value AS stmt FROM TABLE(sys.odcivarchar2list(
          'GRANT CREATE DATA ROLE TO "$AIO_DB_USERNAME"',
          'GRANT DROP DATA ROLE TO "$AIO_DB_USERNAME"',
          'GRANT CREATE END USER TO "$AIO_DB_USERNAME"',
          'GRANT ALTER END USER TO "$AIO_DB_USERNAME"',
          'GRANT DROP END USER TO "$AIO_DB_USERNAME"',
          'GRANT CREATE DATA GRANT TO "$AIO_DB_USERNAME"',
          'GRANT ADMINISTER ANY DATA GRANT TO "$AIO_DB_USERNAME"',
          'GRANT CREATE END USER CONTEXT TO "$AIO_DB_USERNAME"',
          'GRANT CREATE END USER SECURITY CONTEXT TO "$AIO_DB_USERNAME"',
          'GRANT SELECT ON DBA_DATA_ROLES TO "$AIO_DB_USERNAME"',
          'GRANT SELECT ON DBA_DATA_ROLE_GRANTS TO "$AIO_DB_USERNAME"',
          'GRANT SELECT ON DBA_END_USERS TO "$AIO_DB_USERNAME"',
          'CREATE ROLE AIO_DDS_ROLE',
          'GRANT CREATE SESSION TO AIO_DDS_ROLE',
          'GRANT AIO_DDS_ROLE TO "$AIO_DB_USERNAME" WITH ADMIN OPTION',
          'GRANT GRANT ANY DATA ROLE TO "$AIO_DB_USERNAME"'
        ))) LOOP
          BEGIN
            EXECUTE IMMEDIATE g.stmt;
          EXCEPTION WHEN OTHERS THEN
            DBMS_OUTPUT.PUT_LINE('Skipping (Deep Data Security unavailable?): ' || g.stmt || ' -> ' || SQLERRM);
          END;
        END LOOP;
      END;
      /
      BEGIN
        DBMS_NETWORK_ACL_ADMIN.APPEND_HOST_ACE(
          host => '$API_SERVER_HOST',
          ace  => xs\$ace_type(
            privilege_list => xs\$name_list('http', 'connect', 'resolve'),
            principal_name => '$AIO_DB_USERNAME',
            principal_type => xs_acl.ptype_db
          )
        );
      END;
      /
      EOF

  - path: /tmp/db_setup.sh
    permissions: '0755'
    content: |
      #!/bin/bash
      set -e

      if [ ${db_type} == "ADB" ]; then
        export OCI_CLI_AUTH=instance_principal
        umask 077
        wallet_dir=/app/tns_admin
        mkdir -p "$wallet_dir"
        wallet_tmp=$(mktemp -d "$wallet_dir/.wallet.XXXXXX")
        trap 'rm -rf -- "$wallet_tmp"' EXIT

        for attempt in {1..40}; do
          echo "Downloading ADB Wallet for ${db_name} (attempt $attempt of 40)..."
          if oci db autonomous-database generate-wallet --autonomous-database-id ${db_ocid} \
            --password '${db_password}' --file "$wallet_tmp/wallet.zip"; then
            unzip -o "$wallet_tmp/wallet.zip" -d "$wallet_dir"
            mv -f "$wallet_tmp/wallet.zip" "$wallet_dir/wallet.zip"
            exit 0
          fi
          rm -f "$wallet_tmp/wallet.zip"
          sleep 15
        done
        echo "Could not download the ADB wallet for ${db_name}." >&2
        exit 1
      else
        echo "Database is not ADB... skipping."
      fi

runcmd:
  - /tmp/install_packages.sh policycoreutils-python-utils python39-oci-cli jdk-26-headless sqlcl || exit 1
  - su - oracleai -c '/tmp/db_setup.sh && /tmp/db_priv_sql.sh' || exit 1
%{ if length(memory_oci) > 0 ~}
  - /run/aio-memory-db-setup.sh && rm /run/aio-memory-db-setup.sh || exit 1
%{ endif ~}
  - rm /tmp/db_setup.sh /tmp/db_priv_sql.sh
