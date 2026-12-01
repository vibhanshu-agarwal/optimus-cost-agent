# Memory episode archive: inventory and orphaned scopes

The task-history archive (Plan 12.16, migration 003) keeps one plaintext row per settled checkpoint in
`optimus_usage.memory_episode`, in the Gateway's usage ledger. Users browse and purge their own project's rows with
`/memory episodes` and `/memory episodes purge <episode>`. The host supplies the project from the session's registration, so a
user can never name another one.

Some rows can no longer be reached that way. Their project registration is gone, or a mapped restore left them with the
source registration, as `/memory` help explains. Those rows are an **orphaned scope**. First try to get the original identity
back through the project registry's authenticated recovery. If that is not possible, the local database operator can erase the
scope with this procedure. Optimus has no ACP command that deletes a whole scope, and none should be added.

Everything here runs in `psql`, connected to the ledger database as its owner role. The inventory only reads. The purge changes
rows only from live to purged: the table's guard trigger refuses deletes, truncation and any other change.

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
