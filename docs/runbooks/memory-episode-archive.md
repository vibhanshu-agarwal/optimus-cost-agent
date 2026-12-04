# Memory episode archive: inventory and orphaned scopes

The task-history archive (Plan 12.16, migration 003) keeps one plaintext row per settled checkpoint in
`optimus_usage.memory_episode`, in the Gateway's usage ledger. Users browse and purge their own project's rows with
`/memory episodes` and `/memory episodes purge <episode>`. The host supplies the project from the session's registration, so a
user can never name another one.

Some rows can no longer be reached that way. Their project registration is gone, or a mapped restore left them with the
source registration, as `/memory` help explains. Those rows are an **orphaned scope**. First try to get the original identity
back through the project registry's authenticated recovery. If that is not possible, the local database operator can erase the
scope with this procedure. Optimus has no ACP command that deletes a whole scope, and none should be added.

The orphan inventory and purge below run in `psql`, connected as the archive table owner role. The inventory only reads.
The purge changes rows only from live to purged: the table's guard trigger refuses deletes, truncation and any other change.

## Before first launch: check the ledger role

Run this preflight on the intended ledger database **as the configured Gateway accounting user**, with the same
connection settings and search path the Gateway uses. Normally use `psql -X` with `PGOPTIONS` unset to match the
Gateway role and database defaults; if the Gateway sets connection options, match those instead. Check `current_user` and `current_database()` against that
configuration. Do not use a superuser to stand in for the Gateway role. It reads catalog and ledger metadata, not
episode text. Any SQL error, unexpected identity, missing object, or inaccessible table is a stop, not a pass.

```sql
SELECT current_user, current_database(), current_schema(), current_setting('search_path'),
       (SELECT rolsuper FROM pg_roles WHERE rolname = current_user) AS superuser,
       to_regclass('optimus_usage_schema_migrations') AS inventory,
       (SELECT n.nspname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE c.oid = to_regclass('optimus_usage_schema_migrations')) AS inventory_schema;
```

Confirm `superuser` matches the configured role; do not substitute a superuser. The inventory must exist and
`inventory_schema` must equal `current_schema()` before continuing.
If it is missing, in another schema, or the schema is missing, stop and arrange initial ledger setup; this procedure
covers an existing 001/002 ledger. The unqualified inventory name and search path must resolve the same way for
the Gateway. Then run:

<!-- runbook-sql: migration-preflight -->
```sql
SELECT has_schema_privilege(current_user, current_schema(), 'CREATE') AS inventory_schema_create,
       has_table_privilege(current_user, 'optimus_usage_schema_migrations', 'SELECT') AS inventory_select,
       has_table_privilege(current_user, 'optimus_usage_schema_migrations', 'INSERT') AS inventory_insert,
       has_schema_privilege(current_user, 'optimus_usage', 'USAGE') AS usage_schema_usage,
       has_schema_privilege(current_user, 'optimus_usage', 'CREATE') AS usage_schema_create,
       has_language_privilege(current_user, 'plpgsql', 'USAGE') AS plpgsql_usage,
       has_table_privilege(current_user, 'optimus_usage.ledger_instance', 'SELECT') AS ledger_select,
       has_table_privilege(current_user, 'optimus_usage.ledger_instance', 'INSERT') AS ledger_insert;
```

First check `inventory_select`, `usage_schema_usage`, and `ledger_select`. If any is false, do not launch: have
the database owner grant the missing access using the examples below, then rerun. Next, run:

<!-- runbook-sql: migration-status -->
```sql
WITH expected(filename, sha256) AS (VALUES
    ('001_durable_capture.sql', '90b54892de149c8e6b73bfbdd5ea6f59cd0523c22e0b7c8f79c446e557cded77'), -- pragma: allowlist secret - migration integrity hash
    ('002_savings_report.sql', '3186ff75eb04a0bef1d00e746ff57f167cb0c3badffbfedf78f081c09ae2ff38'), -- pragma: allowlist secret - migration integrity hash
    ('003_memory_episodes.sql', '1b5f2a3448314c111e6a03212ea4533b3872ba5a600ef6b3fb7bd71eebfa50f1') -- pragma: allowlist secret - migration integrity hash
)
SELECT e.filename, CASE WHEN m.filename IS NULL THEN 'missing'
                        WHEN m.sha256 = e.sha256 THEN 'matched' ELSE 'mismatch' END AS status
  FROM expected e LEFT JOIN optimus_usage_schema_migrations m ON m.filename = e.filename
 ORDER BY e.filename;
SELECT count(*) AS ledger_instances FROM optimus_usage.ledger_instance;
```

This query uses the pins of this version. Before use, verify they match the deployed version's
`src/optimus_gateway/usage_store.py`; a different deployed version requires its own preflight. 001 and 002
must report `matched`. A mismatched digest, an inaccessible inventory, or a missing 001/002
is a stop for the database operator. If 003 reports `matched`, it is already applied. If it reports `missing`,
003 is pending. A `mismatch` for any migration is a stop; never change the inventory to make it pass.

In both cases `inventory_schema_create`, `inventory_select`, `usage_schema_usage`, and `ledger_select` must be
true. The runner executes `CREATE TABLE IF NOT EXISTS` even when the inventory exists, so it still needs CREATE on
that schema. If the ledger instance count is zero, `ledger_insert` must also be true. For pending 003,
`inventory_insert`, `usage_schema_create`, and `plpgsql_usage` must be true as well. These are effective privileges of the login,
including role membership. If any required value is false, have the database owner grant the configured role the
corresponding schema CREATE or USAGE, language USAGE, or table SELECT or INSERT; grant on the actual inventory schema/table and
`optimus_usage.ledger_instance`, not on an assumed search path. For pending 003, CREATE on `optimus_usage` lets
the role create the table, function, its triggers and indexes. Use quoted identifiers when issuing GRANTs for role or
schema names that require them. Do not grant superuser.

When 003 is pending, inspect these object names before launch. Each must be null; a non-null result is an
unrecorded conflict, so stop and have the database operator investigate rather than dropping or recording it:

<!-- runbook-sql: migration-conflicts -->
```sql
SELECT to_regclass('optimus_usage.memory_episode') AS episode_table,
       to_regclass('optimus_usage.memory_episode_recent') AS episode_index,
       to_regtype('optimus_usage.memory_episode') AS episode_type,
       to_regprocedure('optimus_usage.memory_episode_guard()') AS episode_guard;
```

When 003 is already applied, migration readiness alone does not prove archive access: the migration may have been
applied by a different role. Check archive permissions separately and have the table owner grant missing SELECT,
INSERT or UPDATE to the Gateway role. If the table is absent or this query errors, stop and investigate.

<!-- runbook-sql: archive-permissions -->
```sql
SELECT has_table_privilege(current_user, 'optimus_usage.memory_episode', 'SELECT') AS archive_select,
       has_table_privilege(current_user, 'optimus_usage.memory_episode', 'INSERT') AS archive_insert,
       has_table_privilege(current_user, 'optimus_usage.memory_episode', 'UPDATE') AS archive_update;
```

For example, the relevant object or language owner can use these statements, substituting the verified schema and configured role
identifiers and issuing only the grants indicated by the results:

```sql
GRANT CREATE ON SCHEMA <inventory_schema> TO <gateway_role>;
GRANT SELECT ON TABLE <inventory_schema>.optimus_usage_schema_migrations TO <gateway_role>;
GRANT INSERT ON TABLE <inventory_schema>.optimus_usage_schema_migrations TO <gateway_role>;
GRANT USAGE ON SCHEMA optimus_usage TO <gateway_role>;
GRANT CREATE ON SCHEMA optimus_usage TO <gateway_role>;
GRANT USAGE ON LANGUAGE plpgsql TO <gateway_role>;
GRANT SELECT ON TABLE optimus_usage.ledger_instance TO <gateway_role>;
GRANT INSERT ON TABLE optimus_usage.ledger_instance TO <gateway_role>;
GRANT SELECT ON TABLE optimus_usage.memory_episode TO <gateway_role>;
GRANT INSERT ON TABLE optimus_usage.memory_episode TO <gateway_role>;
GRANT UPDATE ON TABLE optimus_usage.memory_episode TO <gateway_role>;
```

Do not issue a statement when its privilege is not required by the conditions above; these
examples are not a complete set of runtime accounting or archive grants. Rerun the preflight after any change.
This is a grants preflight, not a migration or a guarantee of successful launch. Unrecorded conflicting objects,
changed search paths, unavailable files, concurrent changes, other missing privileges, and digest mismatch can still
stop migration. It does not check all runtime accounting permissions or production role grants unless run against that
actual role and database. Correct the cause before launch; do not alter the migration record or objects to bypass it.

## 1. Inventory: metadata only

This lists each project's row counts and time range. It never shows a summary.

<!-- runbook-sql: inventory -->
```sql
SELECT ledger_instance_id FROM optimus_usage.ledger_instance ORDER BY created_at LIMIT 1;
SELECT project_id,
       count(*) FILTER (WHERE summary IS NOT NULL) AS live,
       count(*) FILTER (WHERE summary IS NULL) AS purged,
       min(recorded_at) AS first_recorded,
       max(recorded_at) AS last_recorded
  FROM optimus_usage.memory_episode
 GROUP BY project_id
 ORDER BY project_id;
```

Keep this output. Step 5 compares the sibling projects with it.

## 2. Approval

Write down two values and get them approved separately, by whoever owns the data, before going on:

- the exact ledger instance ID, from the first query;
- the exact project ID of the orphaned scope.

Approval of one project never covers another, and approval for one ledger never covers another database.

## 3. Stop every archive writer

The archive lane runs inside each Gateway process that uses this ledger. Its queue is held in that process's memory. Stopping
the process drains it: the queue is discarded, and nothing is backfilled later.

1. Close every Optimus client on every machine that uses this ledger: every IDE window or agent session.
2. Stop every Gateway process that uses this ledger.
3. Check that no other session is connected to the database. This must return no rows apart from your own tools:

<!-- runbook-sql: sessions -->
```sql
SELECT pid, usename, application_name, client_addr, state
  FROM pg_stat_activity
 WHERE datname = current_database() AND pid <> pg_backend_pid();
```

Start nothing until step 5 is finished.

## 4. Purge the scope in one synchronous transaction

Set the approved values, then make a fresh action ID. It is the purge receipt every row keeps:

```sql
\set project_id 'the-approved-project-id'
\set ledger_id 'the-approved-ledger-instance-id'
SELECT md5(random()::text) || md5(random()::text) AS action \gset
```

Then run this block as it is. The `UPDATE` changes nothing in a database whose ledger instance is not the approved one, and
nothing unless the commit will be durable: `synchronous_commit` is `local`, `fsync` is `on` and the table is logged.

<!-- runbook-sql: purge-scope -->
```sql
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL synchronous_commit = 'local';
SHOW synchronous_commit;
SHOW fsync;
SELECT relpersistence FROM pg_class WHERE oid = 'optimus_usage.memory_episode'::regclass;
UPDATE optimus_usage.memory_episode
   SET summary = NULL, summary_sha256 = NULL, purged_at = now(), purge_action = :'action'
 WHERE project_id = :'project_id'
   AND summary IS NOT NULL
   AND (SELECT ledger_instance_id FROM optimus_usage.ledger_instance ORDER BY created_at LIMIT 1) = :'ledger_id'
   AND current_setting('synchronous_commit') = 'local'
   AND current_setting('fsync') = 'on'
   AND (SELECT relpersistence FROM pg_class WHERE oid = 'optimus_usage.memory_episode'::regclass) = 'p';
COMMIT;
```

Then check the three outputs: `synchronous_commit` must say `local`, `fsync` must say `on`, and `relpersistence` must be `p`
(a logged table). If any differs, the `UPDATE` changed no row and nothing was purged: stop and fix the database first. Record
the `UPDATE` row count and the effective setting.

## 5. Verify after a restart

Restart PostgreSQL. Then run this check and step 1's inventory again:

<!-- runbook-sql: verify -->
```sql
SELECT count(*) FILTER (WHERE summary IS NOT NULL) AS live,
       count(*) FILTER (WHERE summary IS NULL) AS markers
  FROM optimus_usage.memory_episode
 WHERE project_id = :'project_id';
```

`live` must be 0 and `markers` must be the scope's earlier total. Every other project's counts must equal step 1's. Only then
start the Gateways and clients again.

## What a purge cannot reach

A purge replaces the live row's text in the table, and its commit is durable. Copies outside the table can still hold the old
plaintext:

- the database's write-ahead log, until it is recycled;
- old row versions, until autovacuum or `VACUUM` reclaims them;
- any database backup, dump or snapshot taken before the purge.

**Accounting restores must leave the archive out.** A restore of an older dump or snapshot brings back rows that were purged
since, even with the same ledger instance ID. When you restore the usage ledger, exclude the archive table: dump with
`--exclude-table=optimus_usage.memory_episode`, or remove its entry from the `pg_restore -L` list. Recovery copies, memory
backups, exports and imports never contain episodes or outcome history.
