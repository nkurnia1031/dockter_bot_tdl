# Coding Standards (Review Checklist)

Judgement-call standards enforced during the two-axis `code-review` pass. Mechanical checks run in CI (`pnpm check`, Vitest, `unittest`, `compileall`). Consult [GLOSSARY.md](GLOSSARY.md) for canonical terms and [docs/adr/](docs/adr/) for architectural decisions (especially ADR 0005 and ADR 0012).

## Svelte 5 & Web UI

- **Key `$effect` on primitive IDs over polled stores**: Store polling replaces item objects on every tick. Key modal/drawer `$effect` blocks on primitive identity (e.g., `open` + `item?.uid`), read the object inside `untrack(() => item)`, and guard async responses with a request-sequence counter so polling never resets active tabs, wipes filter inputs, or causes duplicate requests.
- **Zero new `svelte-check` warnings**: Avoid introducing a11y click/keyboard warnings or deprecated `class:` directives (existing Svelte 5 deprecation warnings in older files currently prevent enabling `--fail-on-warnings` globally).
- **No raw JSON or uncollapsed error logs in Ringkasan**: Present structured summary facts first. Wrap raw JSON (`payload`/`result`/`error`) and multi-line error logs (`error_log`, excerpts) inside collapsible `<details>` (see `GLOSSARY.md` *Detail kegagalan job*).
- **Shared modals stay mounted**: When hiding page-level triggers (e.g., `ActiveJobMiniTray` or floating Quick Download FAB on `/activity/`), keep shared modal components such as `<QuickDownloadWizard />` mounted in `Shell.svelte`.
- **Per-item guards & blob cleanup**: Guard storage per-item Retry buttons with `!isActive && status === 'failed' && raw?.retryable === true`. Defer `URL.revokeObjectURL(url)` with `setTimeout(..., 1000)` after programmatic downloads.

## Gateway Lite Mode (ADR 0005)

Every new or modified Activity / Job view must comply with [docs/adr/0005-gateway-lite-mode.md](docs/adr/0005-gateway-lite-mode.md):

- Gate raw log views, `/jobs/{id}/events`, `/jobs/{id}/log-snapshot`, `errorExcerpt`, `Raw JSON`, Getlink `error_log`, `/jobs/metrics`, and `/aria2/links/tasks` behind `!isLite`.
- Hide `backup_node` jobs when `isLite === true`.
- Stop background polling when idle (0 active jobs) or when `document.visibilityState === 'hidden'`; use 10s polling while active and provide a manual `POST /jobs/refresh-active` button.

## Python Backend & Worker State

- **Atomic SQLite task transitions**: Never delete an existing task record before its replacement enqueue succeeds. Update status to terminal first, enqueue the replacement, and delete the old row only after enqueue succeeds with a new ID.
- **Guard terminal and transient states**: Reject `cancel` on `complete` tasks; reject `remove` and `retry` on `resolving`, `held`, `refreshing`, or live active states; propagate non-`GID_NOT_FOUND` RPC failures instead of silently marking live downloads as `removed`.
- **No signed-URL persistence or leakage**: Omit query strings and fragments when persisting `source_url` for plain direct URLs; redact URLs in `error_message` and worker logs.
- **Align `job_dict.retryable` with retry routes**: Keep `tme3bot/api/backend.py` retryability consistent with each retry endpoint (including excluding ambiguous-only results rejected with HTTP 409) and verify `Idempotency-Key` headers on `chat_send` / `safelink_resolve` retries (see [docs/agents/codebase-map.md](docs/agents/codebase-map.md)).

## Testing Safety

- **No vacuous assertions**: Every test asserting an element is hidden (e.g., `queryByTestId(...)`) must target an attribute or accessible role that actually exists on the rendered component.
- **Await async hydration**: Use `findBy*` or `waitFor` after triggering fetches inside modals or drawers before asserting hydrated content.
