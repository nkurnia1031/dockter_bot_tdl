# Asymmetric Job Result Compaction and Split Terminal Retention

When jobs complete, worker telemetry previously persisted uncompressed per-item result lists (often duplicated across top-level fields, `details`, `summary`, and `job_events`), raw `TME3_PROGRESS` marker lines, and full 1 MiB `log.snapshot` payloads regardless of outcome. We decided to separate terminal retention quotas (`20` newest `succeeded` jobs vs. `30` newest `failed`/`cancelled` jobs) and compact persisted job artifacts asymmetrically by outcome: `succeeded` jobs retain only aggregate counts and mandatory functional outputs with zero logs, while `failed` and `cancelled` jobs keep error summaries, problematic/unresolved items, failed/last command outputs, and a capped 300-line / 128 KiB log tail stripped of `TME3_PROGRESS` lines; Gateway startup also runs an idempotent compaction pass over legacy `succeeded` rows.

## Considered Options

- **View-time serialization filtering only**: Rejected because SQLite `storage.db` would continue accumulating 1 MiB logs and duplicated per-item JSON blobs across `jobs` and `job_events`, and a burst of 20 succeeded jobs would still evict failed jobs needed for debugging.
- **Strict full deletion of all terminal arrays on every job**: Rejected because `failed`/`cancelled` `storage_upload` and `storage_reconcile` jobs rely on positional item indices (`item_index`) for safe per-file retry/reconciliation, and `succeeded` jobs still back explicit UI/domain features (`flatten` preview fingerprints, `backup_verify` reports, `safelink_resolve` URLs, `export`/`quick_mode` metadata, and `storage_download` `public_url` entries).

## Consequences

- `retry_started` rows in `job_events` must always survive compaction on both `succeeded` and `failed`/`cancelled` jobs because shared export cursor leases and retry attempt counters compute attempt numbers from them.
- Worker outbox replay matching (`_persisted_worker_event`) normalizes incoming terminal `event.result` payloads through the same compactor before comparing against stored `jobs.result`, and `POST /internal/v1/jobs/{id}/events` reads insertion boolean directly from the store instead of checking `len(events) > before` (since terminal compaction shrinks `job_events`).
- Unresolved `storage_upload` jobs collapse `succeeded`/`skipped` entries in `items` to two-key `{"status": ..., "retryable": false}` stubs while keeping exact array indices, and `prune_terminal_history` protects any `storage_reconcile` job referenced by a kept `storage_upload` item's `reconciliation.job_id`.
- Legacy `failed` and `cancelled` rows are untouched by startup migration so existing failure evidence stays intact until rotated naturally under the 30-job error cap.
