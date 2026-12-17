"""
Copyright (c) 2026, Oracle and/or its affiliates.
Licensed under the Universal Permissive License v1.0 as shown at http://oss.oracle.com/licenses/upl.

Ordered, checksum-verified CORE schema migrations.
"""

import asyncio
import hashlib
import json
import time
from dataclasses import dataclass
from uuid import uuid4

import oracledb

from .sql import execute_sql

_STRICT_DDL_ERROR_CODES = frozenset()
_MIGRATION_LOCK_TIMEOUT_SECONDS = 60
_MIGRATION_LOCK_LEASE_SECONDS = 90
_MIGRATION_LOCK_POLL_SECONDS = 0.25

MIGRATION_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS aio_schema_migrations (
    version     NUMBER(9) NOT NULL,
    name        VARCHAR2(255) NOT NULL,
    applied_at  TIMESTAMP(9) WITH TIME ZONE DEFAULT SYSTIMESTAMP NOT NULL,
    checksum    VARCHAR2(64) NOT NULL,
    CONSTRAINT aio_schema_migrations_pk PRIMARY KEY (version),
    CONSTRAINT aio_schema_migrations_name_uq UNIQUE (name)
)
"""

MIGRATION_LOCK_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS aio_schema_migration_lock (
    lock_id     NUMBER(1) NOT NULL,
    owner       VARCHAR2(64) NOT NULL,
    expires_at  TIMESTAMP(9) WITH TIME ZONE NOT NULL,
    CONSTRAINT aio_schema_migration_lock_pk PRIMARY KEY (lock_id),
    CONSTRAINT aio_schema_migration_lock_singleton_ck CHECK (lock_id = 1)
)
"""

_REFRESH_MIGRATION_LOCK = f"""
DECLARE
BEGIN
    UPDATE aio_schema_migration_lock
       SET expires_at = SYSTIMESTAMP + INTERVAL '{_MIGRATION_LOCK_LEASE_SECONDS}' SECOND
     WHERE lock_id = 1
       AND owner = :owner;
    IF SQL%ROWCOUNT = 0 THEN
        RAISE_APPLICATION_ERROR(-20001, 'CORE schema migration lock ownership was lost');
    END IF;
END;
"""


class SchemaMigrationError(RuntimeError):
    """Raised when the registered migrations do not match CORE state."""


@dataclass(frozen=True)
class SchemaMigration:
    """One immutable, ordered CORE schema migration."""

    version: int
    name: str
    statements: tuple[str, ...] = ()
    required_tables: frozenset[str] = frozenset()
    required_indexes: frozenset[str] = frozenset()

    @property
    def checksum(self) -> str:
        """Return a stable digest of every declarative migration input."""
        payload = {
            "version": self.version,
            "name": self.name,
            "statements": self.statements,
            "required_tables": sorted(self.required_tables),
            "required_indexes": sorted(self.required_indexes),
        }
        canonical = json.dumps(payload, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
        return hashlib.sha256(canonical.encode()).hexdigest()


_BASELINE_TABLES = frozenset(
    {
        "AIO_SETTINGS",
        "AIO_TESTSETS",
        "AIO_TESTSET_QA",
        "AIO_EVALUATIONS",
        "AIO_EMBED_JOBS",
        "AIO_AUTH_AUTHORITY",
        "AIO_USERS",
        "AIO_AUTH_SESSIONS",
        "AIO_AUTH_AUDIT",
        "AIO_MEMORY_STORES",
        "AIO_MEMORY_ACTIVE_THREADS",
        "AIO_MEMORY_PENDING_TURNS",
    }
)

_BASELINE_INDEXES = frozenset(
    {
        "AIO_EMBED_JOBS_CLIENT_IX",
        "AIO_EMBED_JOBS_STATUS_IX",
        "AIO_EMBED_JOBS_TARGET_DB_IX",
        "AIO_AUTH_SESSIONS_USER_IX",
        "AIO_AUTH_SESSIONS_EXPIRY_IX",
        "AIO_AUTH_AUDIT_USER_IX",
        "AIO_MEMORY_STORES_CREATOR_IX",
        "AIO_MEMORY_ACTIVE_THREADS_STORE_IX",
        "AIO_MEMORY_PENDING_TURNS_OWNER_IX",
    }
)

_DEFINITION_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS aio_definitions (
        definition_id    VARCHAR2(64) NOT NULL,
        kind             VARCHAR2(32) NOT NULL,
        name             VARCHAR2(255) NOT NULL,
        description      VARCHAR2(2000),
        current_revision NUMBER(9) NOT NULL,
        enabled          BOOLEAN DEFAULT TRUE NOT NULL,
        archived         BOOLEAN DEFAULT FALSE NOT NULL,
        created          TIMESTAMP(9) WITH TIME ZONE DEFAULT SYSTIMESTAMP NOT NULL,
        updated          TIMESTAMP(9) WITH TIME ZONE DEFAULT SYSTIMESTAMP NOT NULL,
        CONSTRAINT aio_definitions_pk PRIMARY KEY (definition_id),
        CONSTRAINT aio_definitions_revision_ck CHECK (current_revision > 0),
        CONSTRAINT aio_definitions_kind_ck CHECK (
            kind IN ('agent', 'task', 'pipeline', 'skill', 'guardrail', 'evaluation', 'execution_profile')
        )
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS aio_definition_revisions (
        definition_id VARCHAR2(64) NOT NULL,
        revision      NUMBER(9) NOT NULL,
        schema_version NUMBER(9) NOT NULL,
        spec          JSON NOT NULL,
        content_hash  VARCHAR2(64) NOT NULL,
        created       TIMESTAMP(9) WITH TIME ZONE DEFAULT SYSTIMESTAMP NOT NULL,
        CONSTRAINT aio_definition_revisions_pk PRIMARY KEY (definition_id, revision),
        CONSTRAINT aio_definition_revisions_definition_fk FOREIGN KEY (definition_id)
            REFERENCES aio_definitions(definition_id) ON DELETE CASCADE,
        CONSTRAINT aio_definition_revisions_revision_ck CHECK (revision > 0),
        CONSTRAINT aio_definition_revisions_schema_ck CHECK (schema_version > 0)
    )
    """,
    """
    DECLARE
        l_count PLS_INTEGER;
    BEGIN
        SELECT COUNT(*) INTO l_count
          FROM user_constraints
         WHERE constraint_name = 'AIO_DEFINITIONS_CURRENT_FK';
        IF l_count = 0 THEN
            EXECUTE IMMEDIATE
                'ALTER TABLE aio_definitions ADD CONSTRAINT aio_definitions_current_fk ' ||
                'FOREIGN KEY (definition_id, current_revision) ' ||
                'REFERENCES aio_definition_revisions(definition_id, revision) ' ||
                'DEFERRABLE INITIALLY DEFERRED';
        END IF;
    END;
    """,
    """
    CREATE TABLE IF NOT EXISTS aio_definition_dependencies (
        owner_definition_id      VARCHAR2(64) NOT NULL,
        owner_revision           NUMBER(9) NOT NULL,
        dependency_definition_id VARCHAR2(64) NOT NULL,
        dependency_revision      NUMBER(9) NOT NULL,
        relation                 VARCHAR2(32) NOT NULL,
        CONSTRAINT aio_definition_dependencies_pk PRIMARY KEY (
            owner_definition_id, owner_revision,
            dependency_definition_id, dependency_revision, relation
        ),
        CONSTRAINT aio_definition_dependencies_owner_fk
            FOREIGN KEY (owner_definition_id, owner_revision)
            REFERENCES aio_definition_revisions(definition_id, revision) ON DELETE CASCADE,
        CONSTRAINT aio_definition_dependencies_target_fk
            FOREIGN KEY (dependency_definition_id, dependency_revision)
            REFERENCES aio_definition_revisions(definition_id, revision)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS aio_definitions_lookup_ix
        ON aio_definitions (kind, archived, enabled, name)
    """,
    """
    CREATE INDEX IF NOT EXISTS aio_definition_dependencies_target_ix
        ON aio_definition_dependencies (dependency_definition_id, dependency_revision)
    """,
)

_DEFINITION_ACTOR_STATEMENTS = (
    """
    DECLARE
        l_count PLS_INTEGER;
    BEGIN
        SELECT COUNT(*) INTO l_count
          FROM user_tab_columns
         WHERE table_name = 'AIO_DEFINITIONS'
           AND column_name = 'CREATED_BY';
        IF l_count = 0 THEN
            EXECUTE IMMEDIATE 'ALTER TABLE aio_definitions ADD created_by RAW(16)';
        END IF;

        SELECT COUNT(*) INTO l_count
          FROM user_tab_columns
         WHERE table_name = 'AIO_DEFINITIONS'
           AND column_name = 'UPDATED_BY';
        IF l_count = 0 THEN
            EXECUTE IMMEDIATE 'ALTER TABLE aio_definitions ADD updated_by RAW(16)';
        END IF;

        SELECT COUNT(*) INTO l_count
          FROM user_constraints
         WHERE constraint_name = 'AIO_DEFINITIONS_CREATED_BY_FK';
        IF l_count = 0 THEN
            EXECUTE IMMEDIATE
                'ALTER TABLE aio_definitions ADD CONSTRAINT aio_definitions_created_by_fk ' ||
                'FOREIGN KEY (created_by) REFERENCES aio_users(user_id) ON DELETE SET NULL';
        END IF;

        SELECT COUNT(*) INTO l_count
          FROM user_constraints
         WHERE constraint_name = 'AIO_DEFINITIONS_UPDATED_BY_FK';
        IF l_count = 0 THEN
            EXECUTE IMMEDIATE
                'ALTER TABLE aio_definitions ADD CONSTRAINT aio_definitions_updated_by_fk ' ||
                'FOREIGN KEY (updated_by) REFERENCES aio_users(user_id) ON DELETE SET NULL';
        END IF;
    END;
    """,
    """
    CREATE INDEX IF NOT EXISTS aio_definitions_created_by_ix
        ON aio_definitions (created_by)
    """,
)

_AUTOMATION_JOB_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS aio_jobs (
        job_id               RAW(16) NOT NULL,
        submitted_by_user_id RAW(16) NOT NULL,
        target_definition_id VARCHAR2(64) NOT NULL,
        target_revision      NUMBER(9) NOT NULL,
        target_kind          VARCHAR2(32) NOT NULL,
        status               VARCHAR2(32) NOT NULL,
        input                JSON NOT NULL,
        output               JSON,
        execution_snapshot   JSON NOT NULL,
        error                JSON,
        cancel_requested     BOOLEAN DEFAULT FALSE NOT NULL,
        rerun_of_job_id      RAW(16),
        created              TIMESTAMP(9) WITH TIME ZONE DEFAULT SYSTIMESTAMP NOT NULL,
        queued               TIMESTAMP(9) WITH TIME ZONE,
        started              TIMESTAMP(9) WITH TIME ZONE,
        finished             TIMESTAMP(9) WITH TIME ZONE,
        CONSTRAINT aio_jobs_pk PRIMARY KEY (job_id),
        CONSTRAINT aio_jobs_user_fk FOREIGN KEY (submitted_by_user_id)
            REFERENCES aio_users(user_id),
        CONSTRAINT aio_jobs_target_fk FOREIGN KEY (target_definition_id, target_revision)
            REFERENCES aio_definition_revisions(definition_id, revision),
        CONSTRAINT aio_jobs_rerun_fk FOREIGN KEY (rerun_of_job_id)
            REFERENCES aio_jobs(job_id),
        CONSTRAINT aio_jobs_kind_ck CHECK (target_kind IN ('agent', 'task', 'pipeline')),
        CONSTRAINT aio_jobs_status_ck CHECK (
            status IN ('QUEUED', 'RUNNING', 'CANCEL_REQUESTED', 'SUCCEEDED', 'FAILED', 'CANCELLED')
        )
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS aio_job_steps (
        step_id       RAW(16) NOT NULL,
        job_id        RAW(16) NOT NULL,
        node_name     VARCHAR2(64) NOT NULL,
        definition_id VARCHAR2(64) NOT NULL,
        revision      NUMBER(9) NOT NULL,
        status        VARCHAR2(32) NOT NULL,
        input         JSON NOT NULL,
        output        JSON,
        error         JSON,
        attempt_count NUMBER(9) DEFAULT 0 NOT NULL,
        created       TIMESTAMP(9) WITH TIME ZONE DEFAULT SYSTIMESTAMP NOT NULL,
        queued        TIMESTAMP(9) WITH TIME ZONE,
        started       TIMESTAMP(9) WITH TIME ZONE,
        finished      TIMESTAMP(9) WITH TIME ZONE,
        CONSTRAINT aio_job_steps_pk PRIMARY KEY (step_id),
        CONSTRAINT aio_job_steps_job_fk FOREIGN KEY (job_id)
            REFERENCES aio_jobs(job_id) ON DELETE CASCADE,
        CONSTRAINT aio_job_steps_definition_fk FOREIGN KEY (definition_id, revision)
            REFERENCES aio_definition_revisions(definition_id, revision),
        CONSTRAINT aio_job_steps_node_uq UNIQUE (job_id, node_name),
        CONSTRAINT aio_job_steps_attempt_ck CHECK (attempt_count >= 0),
        CONSTRAINT aio_job_steps_status_ck CHECK (
            status IN ('WAITING', 'QUEUED', 'RUNNING', 'SUCCEEDED', 'FAILED', 'CANCELLED')
        )
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS aio_job_attempts (
        attempt_id       RAW(16) NOT NULL,
        step_id          RAW(16) NOT NULL,
        attempt_number   NUMBER(9) NOT NULL,
        worker_id        VARCHAR2(255) NOT NULL,
        queue_message_id RAW(16),
        status           VARCHAR2(32) NOT NULL,
        usage            JSON,
        error            JSON,
        started          TIMESTAMP(9) WITH TIME ZONE DEFAULT SYSTIMESTAMP NOT NULL,
        finished         TIMESTAMP(9) WITH TIME ZONE,
        CONSTRAINT aio_job_attempts_pk PRIMARY KEY (attempt_id),
        CONSTRAINT aio_job_attempts_step_fk FOREIGN KEY (step_id)
            REFERENCES aio_job_steps(step_id) ON DELETE CASCADE,
        CONSTRAINT aio_job_attempts_number_uq UNIQUE (step_id, attempt_number),
        CONSTRAINT aio_job_attempts_number_ck CHECK (attempt_number > 0),
        CONSTRAINT aio_job_attempts_status_ck CHECK (
            status IN ('RUNNING', 'SUCCEEDED', 'FAILED', 'INTERRUPTED', 'CANCELLED')
        )
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS aio_job_events (
        event_sequence NUMBER GENERATED BY DEFAULT AS IDENTITY,
        event_id       RAW(16) NOT NULL,
        job_id         RAW(16) NOT NULL,
        step_id        RAW(16),
        event_type     VARCHAR2(64) NOT NULL,
        payload        JSON NOT NULL,
        created        TIMESTAMP(9) WITH TIME ZONE DEFAULT SYSTIMESTAMP NOT NULL,
        CONSTRAINT aio_job_events_pk PRIMARY KEY (event_sequence),
        CONSTRAINT aio_job_events_id_uq UNIQUE (event_id),
        CONSTRAINT aio_job_events_job_fk FOREIGN KEY (job_id)
            REFERENCES aio_jobs(job_id) ON DELETE CASCADE,
        CONSTRAINT aio_job_events_step_fk FOREIGN KEY (step_id)
            REFERENCES aio_job_steps(step_id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS aio_job_artifacts (
        artifact_id RAW(16) NOT NULL,
        job_id      RAW(16) NOT NULL,
        step_id     RAW(16),
        name        VARCHAR2(255) NOT NULL,
        media_type  VARCHAR2(255) NOT NULL,
        content     CLOB NOT NULL,
        size_bytes  NUMBER(12) NOT NULL,
        created     TIMESTAMP(9) WITH TIME ZONE DEFAULT SYSTIMESTAMP NOT NULL,
        CONSTRAINT aio_job_artifacts_pk PRIMARY KEY (artifact_id),
        CONSTRAINT aio_job_artifacts_job_fk FOREIGN KEY (job_id)
            REFERENCES aio_jobs(job_id) ON DELETE CASCADE,
        CONSTRAINT aio_job_artifacts_step_fk FOREIGN KEY (step_id)
            REFERENCES aio_job_steps(step_id) ON DELETE CASCADE,
        CONSTRAINT aio_job_artifacts_size_ck CHECK (size_bytes >= 0)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS aio_guardrail_results (
        result_id               RAW(16) NOT NULL,
        job_id                  RAW(16) NOT NULL,
        step_id                 RAW(16) NOT NULL,
        guardrail_definition_id VARCHAR2(64) NOT NULL,
        guardrail_revision      NUMBER(9) NOT NULL,
        placement               VARCHAR2(16) NOT NULL,
        status                  VARCHAR2(16) NOT NULL,
        report                  JSON NOT NULL,
        created                 TIMESTAMP(9) WITH TIME ZONE DEFAULT SYSTIMESTAMP NOT NULL,
        CONSTRAINT aio_guardrail_results_pk PRIMARY KEY (result_id),
        CONSTRAINT aio_guardrail_results_job_fk FOREIGN KEY (job_id)
            REFERENCES aio_jobs(job_id) ON DELETE CASCADE,
        CONSTRAINT aio_guardrail_results_step_fk FOREIGN KEY (step_id)
            REFERENCES aio_job_steps(step_id) ON DELETE CASCADE,
        CONSTRAINT aio_guardrail_results_definition_fk
            FOREIGN KEY (guardrail_definition_id, guardrail_revision)
            REFERENCES aio_definition_revisions(definition_id, revision),
        CONSTRAINT aio_guardrail_results_placement_ck CHECK (placement IN ('INPUT', 'OUTPUT')),
        CONSTRAINT aio_guardrail_results_status_ck CHECK (status IN ('PASSED', 'FAILED', 'ERROR'))
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS aio_worker_heartbeats (
        worker_id    VARCHAR2(255) NOT NULL,
        status       VARCHAR2(16) NOT NULL,
        concurrency  NUMBER(6) NOT NULL,
        active_tasks NUMBER(6) NOT NULL,
        started      TIMESTAMP(9) WITH TIME ZONE DEFAULT SYSTIMESTAMP NOT NULL,
        updated      TIMESTAMP(9) WITH TIME ZONE DEFAULT SYSTIMESTAMP NOT NULL,
        CONSTRAINT aio_worker_heartbeats_pk PRIMARY KEY (worker_id),
        CONSTRAINT aio_worker_heartbeats_status_ck CHECK (status IN ('STARTING', 'READY', 'STOPPING')),
        CONSTRAINT aio_worker_heartbeats_counts_ck CHECK (
            concurrency > 0 AND active_tasks >= 0 AND active_tasks <= concurrency
        )
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS aio_jobs_user_history_ix
        ON aio_jobs (submitted_by_user_id, created DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS aio_jobs_status_ix
        ON aio_jobs (status, created)
    """,
    """
    CREATE INDEX IF NOT EXISTS aio_job_steps_job_status_ix
        ON aio_job_steps (job_id, status)
    """,
    """
    CREATE INDEX IF NOT EXISTS aio_job_attempts_step_ix
        ON aio_job_attempts (step_id, attempt_number DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS aio_job_events_job_ix
        ON aio_job_events (job_id, event_sequence)
    """,
    """
    CREATE INDEX IF NOT EXISTS aio_job_artifacts_job_ix
        ON aio_job_artifacts (job_id, created)
    """,
    """
    CREATE INDEX IF NOT EXISTS aio_worker_heartbeats_updated_ix
        ON aio_worker_heartbeats (updated)
    """,
)

MIGRATIONS = (
    SchemaMigration(
        version=1,
        name="baseline_core_schema",
        required_tables=_BASELINE_TABLES,
        required_indexes=_BASELINE_INDEXES,
    ),
    SchemaMigration(
        version=2,
        name="versioned_definition_registry",
        statements=_DEFINITION_STATEMENTS,
        required_tables=frozenset({"AIO_DEFINITIONS", "AIO_DEFINITION_REVISIONS", "AIO_DEFINITION_DEPENDENCIES"}),
        required_indexes=frozenset({"AIO_DEFINITIONS_LOOKUP_IX", "AIO_DEFINITION_DEPENDENCIES_TARGET_IX"}),
    ),
    SchemaMigration(
        version=3,
        name="definition_actor_audit",
        statements=_DEFINITION_ACTOR_STATEMENTS,
        required_tables=frozenset({"AIO_DEFINITIONS"}),
        required_indexes=frozenset({"AIO_DEFINITIONS_CREATED_BY_IX"}),
    ),
    SchemaMigration(
        version=4,
        name="durable_automation_jobs",
        statements=_AUTOMATION_JOB_STATEMENTS,
        required_tables=frozenset(
            {
                "AIO_JOBS",
                "AIO_JOB_STEPS",
                "AIO_JOB_ATTEMPTS",
                "AIO_JOB_EVENTS",
                "AIO_JOB_ARTIFACTS",
                "AIO_GUARDRAIL_RESULTS",
                "AIO_WORKER_HEARTBEATS",
            }
        ),
        required_indexes=frozenset(
            {
                "AIO_JOBS_USER_HISTORY_IX",
                "AIO_JOBS_STATUS_IX",
                "AIO_JOB_STEPS_JOB_STATUS_IX",
                "AIO_JOB_ATTEMPTS_STEP_IX",
                "AIO_JOB_EVENTS_JOB_IX",
                "AIO_JOB_ARTIFACTS_JOB_IX",
                "AIO_WORKER_HEARTBEATS_UPDATED_IX",
            }
        ),
    ),
    SchemaMigration(
        version=5,
        name="automation_evaluation_results",
        statements=(
            """
            CREATE TABLE IF NOT EXISTS aio_job_evaluations (
                evaluation_id RAW(16) NOT NULL,
                job_id RAW(16) NOT NULL,
                step_id RAW(16) NOT NULL,
                definition_id VARCHAR2(64) NOT NULL,
                revision NUMBER(9) NOT NULL,
                status VARCHAR2(16) NOT NULL,
                report JSON,
                created TIMESTAMP(9) WITH TIME ZONE DEFAULT SYSTIMESTAMP NOT NULL,
                finished TIMESTAMP(9) WITH TIME ZONE,
                CONSTRAINT aio_job_evaluations_pk PRIMARY KEY (evaluation_id),
                CONSTRAINT aio_job_evaluations_job_fk FOREIGN KEY (job_id)
                    REFERENCES aio_jobs(job_id) ON DELETE CASCADE,
                CONSTRAINT aio_job_evaluations_step_fk FOREIGN KEY (step_id)
                    REFERENCES aio_job_steps(step_id) ON DELETE CASCADE,
                CONSTRAINT aio_job_evaluations_def_fk FOREIGN KEY (definition_id, revision)
                    REFERENCES aio_definition_revisions(definition_id, revision),
                CONSTRAINT aio_job_evaluations_unique UNIQUE (step_id, definition_id, revision),
                CONSTRAINT aio_job_evaluations_status_ck CHECK (status IN ('QUEUED', 'SUCCEEDED', 'FAILED'))
            )
            """,
            "CREATE INDEX IF NOT EXISTS aio_job_evaluations_job_ix ON aio_job_evaluations (job_id, created)",
        ),
        required_tables=frozenset({"AIO_JOB_EVALUATIONS"}),
        required_indexes=frozenset({"AIO_JOB_EVALUATIONS_JOB_IX"}),
    ),
    SchemaMigration(
        version=6,
        name="automation_schedules_and_notifications",
        statements=(
            """
            CREATE TABLE IF NOT EXISTS aio_schedules (
                schedule_id RAW(16) NOT NULL,
                owner_user_id RAW(16) NOT NULL,
                name VARCHAR2(255) NOT NULL,
                target_definition_id VARCHAR2(64) NOT NULL,
                target_revision NUMBER(9) NOT NULL,
                cron_expression VARCHAR2(255) NOT NULL,
                timezone VARCHAR2(128) NOT NULL,
                input JSON NOT NULL,
                enabled BOOLEAN DEFAULT TRUE NOT NULL,
                misfire_policy VARCHAR2(16) NOT NULL,
                catch_up_limit NUMBER(4) DEFAULT 1 NOT NULL,
                next_run_at TIMESTAMP(9) WITH TIME ZONE NOT NULL,
                notify_states JSON NOT NULL,
                last_error VARCHAR2(2000),
                created TIMESTAMP(9) WITH TIME ZONE DEFAULT SYSTIMESTAMP NOT NULL,
                updated TIMESTAMP(9) WITH TIME ZONE DEFAULT SYSTIMESTAMP NOT NULL,
                CONSTRAINT aio_schedules_pk PRIMARY KEY (schedule_id),
                CONSTRAINT aio_schedules_owner_fk FOREIGN KEY (owner_user_id) REFERENCES aio_users(user_id),
                CONSTRAINT aio_schedules_target_fk FOREIGN KEY (target_definition_id, target_revision)
                    REFERENCES aio_definition_revisions(definition_id, revision),
                CONSTRAINT aio_schedules_misfire_ck CHECK (misfire_policy IN ('skip', 'run_once', 'catch_up')),
                CONSTRAINT aio_schedules_catchup_ck CHECK (catch_up_limit BETWEEN 1 AND 100)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS aio_schedule_fires (
                schedule_id RAW(16) NOT NULL,
                scheduled_for TIMESTAMP(9) NOT NULL,
                job_id RAW(16) NOT NULL,
                created TIMESTAMP(9) WITH TIME ZONE DEFAULT SYSTIMESTAMP NOT NULL,
                CONSTRAINT aio_schedule_fires_pk PRIMARY KEY (schedule_id, scheduled_for),
                CONSTRAINT aio_schedule_fires_schedule_fk FOREIGN KEY (schedule_id)
                    REFERENCES aio_schedules(schedule_id) ON DELETE CASCADE,
                CONSTRAINT aio_schedule_fires_job_fk FOREIGN KEY (job_id) REFERENCES aio_jobs(job_id) ON DELETE CASCADE,
                CONSTRAINT aio_schedule_fires_job_uq UNIQUE (job_id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS aio_notifications (
                notification_id RAW(16) NOT NULL,
                owner_user_id RAW(16) NOT NULL,
                job_id RAW(16) NOT NULL,
                event_type VARCHAR2(16) NOT NULL,
                created TIMESTAMP(9) WITH TIME ZONE DEFAULT SYSTIMESTAMP NOT NULL,
                read_at TIMESTAMP(9) WITH TIME ZONE,
                CONSTRAINT aio_notifications_pk PRIMARY KEY (notification_id),
                CONSTRAINT aio_notifications_owner_fk FOREIGN KEY (owner_user_id) REFERENCES aio_users(user_id),
                CONSTRAINT aio_notifications_job_fk FOREIGN KEY (job_id) REFERENCES aio_jobs(job_id) ON DELETE CASCADE,
                CONSTRAINT aio_notifications_event_ck CHECK (event_type IN ('SUCCEEDED', 'FAILED', 'CANCELLED')),
                CONSTRAINT aio_notifications_job_event_uq UNIQUE (job_id, event_type)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS aio_job_notification_preferences (
                job_id RAW(16) NOT NULL,
                owner_user_id RAW(16) NOT NULL,
                notify_states JSON NOT NULL,
                CONSTRAINT aio_job_notify_pref_pk PRIMARY KEY (job_id),
                CONSTRAINT aio_job_notify_pref_job_fk FOREIGN KEY (job_id)
                    REFERENCES aio_jobs(job_id) ON DELETE CASCADE,
                CONSTRAINT aio_job_notify_pref_owner_fk FOREIGN KEY (owner_user_id) REFERENCES aio_users(user_id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS aio_notification_delivery_attempts (
                attempt_id RAW(16) NOT NULL,
                notification_id RAW(16) NOT NULL,
                channel VARCHAR2(32) NOT NULL,
                status VARCHAR2(16) NOT NULL,
                attempted_at TIMESTAMP(9) WITH TIME ZONE DEFAULT SYSTIMESTAMP NOT NULL,
                CONSTRAINT aio_notify_attempt_pk PRIMARY KEY (attempt_id),
                CONSTRAINT aio_notify_attempt_notification_fk FOREIGN KEY (notification_id)
                    REFERENCES aio_notifications(notification_id) ON DELETE CASCADE,
                CONSTRAINT aio_notify_attempt_status_ck CHECK (status IN ('DELIVERED', 'FAILED'))
            )
            """,
            """
            CREATE OR REPLACE TRIGGER aio_notify_in_app_delivery
            AFTER INSERT ON aio_notifications
            FOR EACH ROW
            BEGIN
                INSERT INTO aio_notification_delivery_attempts
                    (attempt_id, notification_id, channel, status)
                VALUES (SYS_GUID(), :NEW.notification_id, 'in_app', 'DELIVERED');
            END;
            """,
            """
            CREATE OR REPLACE TRIGGER aio_job_notify_terminal
            AFTER UPDATE OF status ON aio_jobs
            FOR EACH ROW
            BEGIN
                IF :NEW.status IN ('SUCCEEDED', 'FAILED', 'CANCELLED') AND :OLD.status <> :NEW.status THEN
                    INSERT INTO aio_notifications (notification_id, owner_user_id, job_id, event_type)
                    SELECT SYS_GUID(), :NEW.submitted_by_user_id, :NEW.job_id, :NEW.status
                      FROM dual
                     WHERE EXISTS (
                         SELECT 1 FROM aio_job_notification_preferences p,
                             JSON_TABLE(p.notify_states, '$[*]' COLUMNS (event_state VARCHAR2(16) PATH '$')) states
                          WHERE p.job_id = :NEW.job_id AND states.event_state = :NEW.status
                     );
                END IF;
            END;
            """,
            "CREATE INDEX IF NOT EXISTS aio_schedules_due_ix ON aio_schedules (enabled, next_run_at)",
            "CREATE INDEX IF NOT EXISTS aio_schedules_owner_ix ON aio_schedules (owner_user_id, created)",
            "CREATE INDEX IF NOT EXISTS aio_notifications_owner_ix "
            "ON aio_notifications (owner_user_id, read_at, created)",
            """
            DECLARE
                job_count PLS_INTEGER;
            BEGIN
                SELECT COUNT(*) INTO job_count FROM user_scheduler_jobs WHERE job_name = 'AIO_SCHEDULE_TICK';
                IF job_count = 0 THEN
                    DBMS_SCHEDULER.CREATE_JOB(
                        job_name => 'AIO_SCHEDULE_TICK',
                        job_type => 'PLSQL_BLOCK',
                        job_action => q'~
                            DECLARE
                                due_count PLS_INTEGER;
                                options DBMS_AQ.ENQUEUE_OPTIONS_T;
                                properties DBMS_AQ.MESSAGE_PROPERTIES_T;
                                message_id RAW(16);
                            BEGIN
                                SELECT COUNT(*) INTO due_count FROM aio_schedules
                                 WHERE enabled = TRUE AND next_run_at <= SYSTIMESTAMP;
                                IF due_count > 0 THEN
                                    options.visibility := DBMS_AQ.ON_COMMIT;
                                    properties.exception_queue := SYS_CONTEXT('USERENV','CURRENT_SCHEMA')
                                        || '.AIO_SCHEDULE_TICK_EXCEPTION';
                                    DBMS_AQ.ENQUEUE(queue_name => 'AIO_SCHEDULE_TICK_QUEUE', enqueue_options => options,
                                        message_properties => properties, payload => UTL_RAW.CAST_TO_RAW('tick'),
                                        msgid => message_id);
                                    COMMIT;
                                END IF;
                            END;~',
                        start_date => SYSTIMESTAMP,
                        repeat_interval => 'FREQ=MINUTELY;INTERVAL=1;BYSECOND=0',
                        enabled => TRUE,
                        auto_drop => FALSE
                    );
                END IF;
            END;
            """,
        ),
        required_tables=frozenset(
            {
                "AIO_SCHEDULES",
                "AIO_SCHEDULE_FIRES",
                "AIO_NOTIFICATIONS",
                "AIO_JOB_NOTIFICATION_PREFERENCES",
                "AIO_NOTIFICATION_DELIVERY_ATTEMPTS",
            }
        ),
        required_indexes=frozenset({"AIO_SCHEDULES_DUE_IX", "AIO_SCHEDULES_OWNER_IX", "AIO_NOTIFICATIONS_OWNER_IX"}),
    ),
    SchemaMigration(
        version=7,
        name="automation_request_idempotency",
        statements=(
            """
            CREATE TABLE IF NOT EXISTS aio_automation_requests (
                user_id RAW(16) NOT NULL,
                operation VARCHAR2(16) NOT NULL,
                key_hash VARCHAR2(64) NOT NULL,
                request_hash VARCHAR2(64) NOT NULL,
                result_id VARCHAR2(64) NOT NULL,
                created TIMESTAMP(9) WITH TIME ZONE DEFAULT SYSTIMESTAMP NOT NULL,
                CONSTRAINT aio_automation_requests_pk PRIMARY KEY (user_id, operation, key_hash),
                CONSTRAINT aio_automation_requests_user_fk FOREIGN KEY (user_id)
                    REFERENCES aio_users(user_id) ON DELETE CASCADE
            )
            """,
            "CREATE INDEX IF NOT EXISTS aio_automation_requests_created_ix ON aio_automation_requests (created)",
        ),
        required_tables=frozenset({"AIO_AUTOMATION_REQUESTS"}),
        required_indexes=frozenset({"AIO_AUTOMATION_REQUESTS_CREATED_IX"}),
    ),
    SchemaMigration(
        version=8,
        name="automation_artifact_provenance",
        statements=(
            """
            DECLARE
                column_count PLS_INTEGER;
            BEGIN
                SELECT COUNT(*) INTO column_count FROM user_tab_columns
                WHERE table_name='AIO_JOB_ARTIFACTS' AND column_name='ATTEMPT_ID';
                IF column_count = 0 THEN
                    EXECUTE IMMEDIATE 'ALTER TABLE aio_job_artifacts ADD (attempt_id RAW(16))';
                END IF;
                SELECT COUNT(*) INTO column_count FROM user_tab_columns
                WHERE table_name='AIO_JOB_ARTIFACTS' AND column_name='SHA256';
                IF column_count = 0 THEN
                    EXECUTE IMMEDIATE 'ALTER TABLE aio_job_artifacts ADD (sha256 VARCHAR2(64))';
                END IF;
                SELECT COUNT(*) INTO column_count FROM user_constraints
                WHERE table_name='AIO_JOB_ARTIFACTS' AND constraint_name='AIO_ARTIFACT_ATTEMPT_FK';
                IF column_count = 0 THEN
                    EXECUTE IMMEDIATE 'ALTER TABLE aio_job_artifacts ADD CONSTRAINT aio_artifact_attempt_fk '
                        || 'FOREIGN KEY (attempt_id) REFERENCES aio_job_attempts(attempt_id) ON DELETE CASCADE';
                END IF;
            END;
            """,
            "CREATE INDEX IF NOT EXISTS aio_job_artifacts_attempt_ix ON aio_job_artifacts (attempt_id)",
        ),
        required_tables=frozenset({"AIO_JOB_ARTIFACTS"}),
        required_indexes=frozenset({"AIO_JOB_ARTIFACTS_ATTEMPT_IX"}),
    ),
)


def _catalog_query(object_type: str, names: frozenset[str]) -> str:
    quoted_names = ", ".join(f"'{name}'" for name in sorted(names))
    catalog = {"table": "user_tables", "index": "user_indexes"}[object_type]
    return f"SELECT {object_type}_name FROM {catalog} WHERE {object_type}_name IN ({quoted_names})"


async def _verify_postconditions(conn: oracledb.AsyncConnection, migration: SchemaMigration) -> None:
    table_rows = await execute_sql(
        conn,
        _catalog_query("table", migration.required_tables),
        ignored_error_codes=_STRICT_DDL_ERROR_CODES,
    )
    index_rows = await execute_sql(
        conn,
        _catalog_query("index", migration.required_indexes),
        ignored_error_codes=_STRICT_DDL_ERROR_CODES,
    )
    present_tables = {row[0].upper() for row in table_rows or []}
    present_indexes = {row[0].upper() for row in index_rows or []}
    missing = sorted((migration.required_tables - present_tables) | (migration.required_indexes - present_indexes))
    if missing:
        raise SchemaMigrationError(
            f"CORE schema migration {migration.version} ({migration.name}) is incomplete; missing {', '.join(missing)}"
        )


def _validate_registry(migrations: tuple[SchemaMigration, ...]) -> None:
    versions = [migration.version for migration in migrations]
    names = [migration.name for migration in migrations]
    if versions != list(range(1, len(migrations) + 1)):
        raise SchemaMigrationError("CORE schema migration versions must be contiguous and start at 1")
    if len(names) != len(set(names)):
        raise SchemaMigrationError("CORE schema migration names must be unique")


def _database_error_code(exc: oracledb.DatabaseError) -> int | None:
    if not exc.args:
        return None
    return getattr(exc.args[0], "code", None)


async def _acquire_migration_lock(conn: oracledb.AsyncConnection) -> str:
    """Claim the persistent migration lease without requiring DBMS_LOCK grants."""
    owner = uuid4().hex
    deadline = time.monotonic() + _MIGRATION_LOCK_TIMEOUT_SECONDS
    while True:
        await execute_sql(
            conn,
            "DELETE FROM aio_schema_migration_lock WHERE lock_id = 1 AND expires_at < SYSTIMESTAMP",
            ignored_error_codes=_STRICT_DDL_ERROR_CODES,
        )
        try:
            await execute_sql(
                conn,
                f"""
                INSERT INTO aio_schema_migration_lock (lock_id, owner, expires_at)
                VALUES (1, :owner, SYSTIMESTAMP + INTERVAL '{_MIGRATION_LOCK_LEASE_SECONDS}' SECOND)
                """,
                binds={"owner": owner},
                ignored_error_codes=_STRICT_DDL_ERROR_CODES,
            )
            return owner
        except oracledb.DatabaseError as exc:
            if _database_error_code(exc) != 1:
                raise
        if time.monotonic() >= deadline:
            raise SchemaMigrationError("Timed out waiting for the CORE schema migration lock")
        await asyncio.sleep(_MIGRATION_LOCK_POLL_SECONDS)


async def _refresh_migration_lock(conn: oracledb.AsyncConnection, owner: str) -> None:
    await execute_sql(
        conn,
        _REFRESH_MIGRATION_LOCK,
        binds={"owner": owner},
        ignored_error_codes=_STRICT_DDL_ERROR_CODES,
    )


async def _release_migration_lock(conn: oracledb.AsyncConnection, owner: str) -> None:
    await execute_sql(
        conn,
        "DELETE FROM aio_schema_migration_lock WHERE lock_id = 1 AND owner = :owner",
        binds={"owner": owner},
        ignored_error_codes=_STRICT_DDL_ERROR_CODES,
    )


async def run_schema_migrations(
    conn: oracledb.AsyncConnection,
    migrations: tuple[SchemaMigration, ...] = MIGRATIONS,
) -> None:
    """Apply pending migrations once and reject changed or unknown history."""
    _validate_registry(migrations)
    await execute_sql(conn, MIGRATION_TABLE_DDL, ignored_error_codes=_STRICT_DDL_ERROR_CODES)
    await execute_sql(conn, MIGRATION_LOCK_TABLE_DDL, ignored_error_codes=_STRICT_DDL_ERROR_CODES)
    owner = await _acquire_migration_lock(conn)
    try:
        rows = await execute_sql(
            conn,
            "SELECT version, name, checksum FROM aio_schema_migrations ORDER BY version",
            ignored_error_codes=_STRICT_DDL_ERROR_CODES,
        )
        applied = {int(version): (name, checksum) for version, name, checksum in rows or []}
        known_versions = {migration.version for migration in migrations}
        unknown_versions = sorted(set(applied) - known_versions)
        if unknown_versions:
            raise SchemaMigrationError(
                f"CORE schema contains migrations newer than this application: {unknown_versions}"
            )

        for migration in migrations:
            await _refresh_migration_lock(conn, owner)
            recorded = applied.get(migration.version)
            if recorded is not None:
                if recorded != (migration.name, migration.checksum):
                    raise SchemaMigrationError(
                        f"CORE schema migration {migration.version} does not match its registered checksum"
                    )
                await _verify_postconditions(conn, migration)
                continue

            for statement in migration.statements:
                await execute_sql(conn, statement, ignored_error_codes=_STRICT_DDL_ERROR_CODES)
                await _refresh_migration_lock(conn, owner)
            await _verify_postconditions(conn, migration)
            await execute_sql(
                conn,
                """
                INSERT INTO aio_schema_migrations (version, name, checksum)
                VALUES (:version, :name, :checksum)
                """,
                binds={"version": migration.version, "name": migration.name, "checksum": migration.checksum},
                ignored_error_codes=_STRICT_DDL_ERROR_CODES,
            )
    finally:
        await _release_migration_lock(conn, owner)
