-- Shared Oracle integration and image-smoke bootstrap.
-- SQL*Plus arguments: 1 = application username, 2 = application password.
WHENEVER SQLERROR EXIT SQL.SQLCODE

ALTER SESSION SET CONTAINER=FREEPDB1;
CREATE TABLESPACE IF NOT EXISTS USERS
  DATAFILE '/opt/oracle/oradata/FREE/FREEPDB1/users_01.dbf' SIZE 512M;
ALTER DATABASE DATAFILE '/opt/oracle/oradata/FREE/FREEPDB1/users_01.dbf'
  AUTOEXTEND ON NEXT 64M MAXSIZE 2G;
CREATE USER IF NOT EXISTS "&1" IDENTIFIED BY &2
  DEFAULT TABLESPACE USERS
  TEMPORARY TABLESPACE TEMP;

GRANT DB_DEVELOPER_ROLE TO "&1";
GRANT CREATE ROLE TO "&1";
GRANT EXECUTE ON SYS.DBMS_AQ TO "&1";
ALTER USER "&1" DEFAULT ROLE ALL;
ALTER USER "&1" QUOTA UNLIMITED ON USERS;

GRANT CREATE DATA ROLE TO "&1";
GRANT DROP DATA ROLE TO "&1";
GRANT CREATE END USER TO "&1";
GRANT ALTER END USER TO "&1";
GRANT DROP END USER TO "&1";
GRANT CREATE DATA GRANT TO "&1";
GRANT ADMINISTER ANY DATA GRANT TO "&1";
GRANT CREATE END USER CONTEXT TO "&1";
GRANT CREATE END USER SECURITY CONTEXT TO "&1";
GRANT SELECT ON DBA_DATA_ROLES TO "&1";
GRANT SELECT ON DBA_DATA_ROLE_GRANTS TO "&1";
GRANT SELECT ON DBA_END_USERS TO "&1";
CREATE ROLE AIO_DDS_ROLE;
GRANT CREATE SESSION TO AIO_DDS_ROLE;
GRANT AIO_DDS_ROLE TO "&1" WITH ADMIN OPTION;
GRANT GRANT ANY DATA ROLE TO "&1";

DECLARE
  l_count PLS_INTEGER;
  l_enqueue_enabled VARCHAR2(8);
  l_dequeue_enabled VARCHAR2(8);
  l_queue VARCHAR2(255);
BEGIN
  FOR q IN (
    SELECT 'AIO_JOB_WORK_QUEUE' AS queue_name, 'AIO_JOB_WORK_EXCEPTION_QUEUE' AS exception_name FROM dual
    UNION ALL
    SELECT 'AIO_JOB_EVALUATION_QUEUE', 'AIO_JOB_EVAL_EXCEPTION_QUEUE' FROM dual
    UNION ALL
    SELECT 'AIO_SCHEDULE_TICK_QUEUE', 'AIO_SCHEDULE_TICK_EXCEPTION' FROM dual
  ) LOOP
    l_queue := '"&1".' || q.queue_name;
    SELECT COUNT(*) INTO l_count FROM all_queues
     WHERE owner = UPPER('&1') AND name = q.queue_name;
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
     WHERE owner = UPPER('&1') AND name = q.exception_name;
    IF l_count = 0 THEN
      DBMS_AQADM.CREATE_EQ_EXCEPTION_QUEUE(
        queue_name => l_queue,
        exception_queue_name => q.exception_name
      );
    END IF;
    SELECT enqueue_enabled, dequeue_enabled
      INTO l_enqueue_enabled, l_dequeue_enabled
      FROM all_queues
     WHERE owner = UPPER('&1') AND name = q.queue_name;
    IF TRIM(l_enqueue_enabled) <> 'YES' OR TRIM(l_dequeue_enabled) <> 'YES' THEN
      DBMS_AQADM.START_QUEUE(queue_name => l_queue);
    END IF;
  END LOOP;
END;
/
