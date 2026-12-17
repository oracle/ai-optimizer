"""
Copyright (c) 2024, 2026, Oracle and/or its affiliates.
Licensed under the Universal Permissive License v1.0 as shown at http://oss.oracle.com/upl.

Shared Oracle test-container fixture.
"""

import contextlib
import shutil
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Generator

import pytest

TEST_DB_CONFIG = {
    "db_username": "PYTEST",
    "db_password": "OrA_41_3xPl0d3r",
    "db_dsn": "//localhost:1525/FREEPDB1",
}

ORACLE_IMAGE = "container-registry.oracle.com/database/free:latest-lite"
CONTAINER_NAME = "server-test-oracle"
READY_LOG_MARKER = "DATABASE IS READY TO USE!"


@contextmanager
def _oracle_container() -> Generator:
    from docker import from_env
    from docker.errors import DockerException

    try:
        client = from_env()
    except DockerException as exc:  # pragma: no cover - unit tests mock this
        pytest.skip(f"Docker not available: {exc}", allow_module_level=True)

    _remove_existing(client)

    temp_dir = Path(tempfile.mkdtemp(prefix="server_db_startup_"))
    temp_dir.chmod(0o755)
    container = None
    try:
        _write_startup_scripts(temp_dir)
        container = client.containers.run(
            ORACLE_IMAGE,
            name=CONTAINER_NAME,
            environment={
                "ORACLE_PWD": TEST_DB_CONFIG["db_password"],
                "ORACLE_PDB": TEST_DB_CONFIG["db_dsn"].rsplit("/", maxsplit=1)[-1],
            },
            ports={"1521/tcp": int(TEST_DB_CONFIG["db_dsn"].split(":")[1].split("/")[0])},
            volumes={str(temp_dir.absolute()): {"bind": "/opt/oracle/scripts/startup", "mode": "ro"}},
            detach=True,
        )
        _wait_for_ready(container)
        yield container
    finally:
        if container is not None:
            try:
                container.stop(timeout=60)
                container.remove()
            except DockerException:
                pass
            time.sleep(1)
        shutil.rmtree(temp_dir, ignore_errors=True)


def _write_startup_scripts(temp_dir: Path) -> None:
    sql_content = f"""
    alter system set vector_memory_size=512M scope=spfile;

    alter session set container=FREEPDB1;
    CREATE TABLESPACE IF NOT EXISTS USERS DATAFILE '/opt/oracle/oradata/FREE/FREEPDB1/users_01.dbf' SIZE 512M;
    ALTER DATABASE DATAFILE '/opt/oracle/oradata/FREE/FREEPDB1/users_01.dbf' AUTOEXTEND ON NEXT 64M MAXSIZE 2G;
    CREATE USER IF NOT EXISTS "{TEST_DB_CONFIG["db_username"]}" IDENTIFIED BY {TEST_DB_CONFIG["db_password"]}
        DEFAULT TABLESPACE "USERS"
        TEMPORARY TABLESPACE "TEMP";
    GRANT "DB_DEVELOPER_ROLE" TO "{TEST_DB_CONFIG["db_username"]}";
    GRANT EXECUTE ON SYS.DBMS_AQ TO "{TEST_DB_CONFIG["db_username"]}";
    ALTER USER "{TEST_DB_CONFIG["db_username"]}" DEFAULT ROLE ALL;
    ALTER USER "{TEST_DB_CONFIG["db_username"]}" QUOTA UNLIMITED ON USERS;

    GRANT CREATE DATA ROLE TO "{TEST_DB_CONFIG["db_username"]}";
    GRANT DROP DATA ROLE TO "{TEST_DB_CONFIG["db_username"]}";
    GRANT CREATE END USER TO "{TEST_DB_CONFIG["db_username"]}";
    GRANT ALTER END USER TO "{TEST_DB_CONFIG["db_username"]}";
    GRANT DROP END USER TO "{TEST_DB_CONFIG["db_username"]}";
    GRANT CREATE DATA GRANT TO "{TEST_DB_CONFIG["db_username"]}";
    GRANT ADMINISTER ANY DATA GRANT TO "{TEST_DB_CONFIG["db_username"]}";
    GRANT CREATE END USER CONTEXT TO "{TEST_DB_CONFIG["db_username"]}";
    GRANT CREATE END USER SECURITY CONTEXT TO "{TEST_DB_CONFIG["db_username"]}";
    GRANT SELECT ON DBA_DATA_ROLES TO "{TEST_DB_CONFIG["db_username"]}";
    GRANT SELECT ON DBA_DATA_ROLE_GRANTS TO "{TEST_DB_CONFIG["db_username"]}";
    GRANT SELECT ON DBA_END_USERS TO "{TEST_DB_CONFIG["db_username"]}";
    CREATE ROLE AIO_DDS_ROLE;
    GRANT CREATE SESSION TO AIO_DDS_ROLE;
    GRANT AIO_DDS_ROLE TO "{TEST_DB_CONFIG["db_username"]}" WITH ADMIN OPTION;
    GRANT GRANT ANY DATA ROLE TO "{TEST_DB_CONFIG["db_username"]}";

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
        l_queue := '"{TEST_DB_CONFIG["db_username"]}".' || q.queue_name;
        SELECT COUNT(*) INTO l_count
          FROM all_queues
         WHERE owner = '{TEST_DB_CONFIG["db_username"]}'
           AND name = q.queue_name;
        IF l_count = 0 THEN
            DBMS_AQADM.CREATE_TRANSACTIONAL_EVENT_QUEUE(
                queue_name => l_queue,
                queue_payload_type => 'RAW',
                multiple_consumers => FALSE,
                max_retries => 3,
                comment => 'AI Optimizer durable automation work'
            );
        END IF;

        SELECT COUNT(*) INTO l_count
          FROM all_queues
         WHERE owner = '{TEST_DB_CONFIG["db_username"]}'
           AND name = q.exception_name;
        IF l_count = 0 THEN
            DBMS_AQADM.CREATE_EQ_EXCEPTION_QUEUE(
                queue_name => l_queue,
                exception_queue_name => q.exception_name
            );
        END IF;
        SELECT enqueue_enabled, dequeue_enabled
          INTO l_enqueue_enabled, l_dequeue_enabled
          FROM all_queues
         WHERE owner = '{TEST_DB_CONFIG["db_username"]}'
           AND name = q.queue_name;
        IF TRIM(l_enqueue_enabled) <> 'YES' OR TRIM(l_dequeue_enabled) <> 'YES' THEN
            DBMS_AQADM.START_QUEUE(queue_name => l_queue);
        END IF;
      END LOOP;
    END;
    /

    EXIT;
    """

    (temp_dir / "01_db_user.sql").write_text(sql_content, encoding="UTF-8")


def _wait_for_ready(container, timeout: int = 300) -> None:
    import oracledb

    start = time.time()
    last_error = None
    while time.time() - start < timeout:
        logs = container.logs(tail=200).decode("utf-8", errors="ignore")
        if READY_LOG_MARKER in logs:
            try:
                with (
                    oracledb.connect(
                        user=TEST_DB_CONFIG["db_username"],
                        password=TEST_DB_CONFIG["db_password"],
                        dsn=TEST_DB_CONFIG["db_dsn"],
                    ) as connection,
                    connection.cursor() as cursor,
                ):
                    cursor.execute(
                        "SELECT COUNT(*) FROM user_queues WHERE name IN "
                        "('AIO_JOB_WORK_QUEUE','AIO_JOB_WORK_EXCEPTION_QUEUE',"
                        "'AIO_JOB_EVALUATION_QUEUE','AIO_JOB_EVAL_EXCEPTION_QUEUE',"
                        "'AIO_SCHEDULE_TICK_QUEUE','AIO_SCHEDULE_TICK_EXCEPTION') "
                        "AND TRIM(dequeue_enabled) = 'YES'"
                    )
                    if cursor.fetchone()[0] == 6:
                        return
            except oracledb.Error as exc:
                last_error = exc
        time.sleep(5)
    if last_error is not None:
        raise TimeoutError(f"Oracle test user could not log in: {last_error}")
    raise TimeoutError("Oracle container did not become ready in time")


def _remove_existing(client) -> None:
    from docker.errors import DockerException

    try:
        existing = client.containers.list(all=True, filters={"name": CONTAINER_NAME})
    except DockerException:
        return
    for container in existing:
        with contextlib.suppress(DockerException):
            container.remove(force=True)
        time.sleep(1)


@pytest.fixture(scope="session")
def oracle_db_container() -> Generator:
    """Start one Oracle database for the complete pytest session."""
    with _oracle_container() as container:
        yield container
