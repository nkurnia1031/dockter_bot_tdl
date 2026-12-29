# tme3bot Agent Context

Verify live repository state first with `git status --short` and `git log -5 --oneline --decorate`. Treat source code and `.env.*.example` as authoritative over README.

## Workflow & Interaction Rules

- **First step (`/ask-matt`)**: Before acting on any actionable request (code, bugs, docs, tests, GitHub, production, or deploy), read `.agents/skills/ask-matt/SKILL.md` and follow the routed skill. Ask Matt selects a workflow; it does not authorize external side effects.
- **Interactive questions**: Whenever asking the user to clarify requirements or pick design options (including `/grilling`), use the interactive multiple-choice tool (`ask_question`) instead of plain-text lists.
- **Git branch**: Work directly on `main` (verify `git branch --show-current` is `main`); never create feature branches or separate worktrees. Stage only task-related files and preserve unrelated local changes.
- **Final step (Two-axis review, commit & push)**: Before finishing any code, config, or deploy change, run a two-axis `code-review` (*Standards* against [CODING_STANDARDS.md](CODING_STANDARDS.md) + *Spec*), fix findings, then commit and push to `origin/main` and watch CI runs.

## Verification

Run applicable checks before committing (when local runtimes are unavailable, verify via `python3 -m py_compile` + `git diff --check` locally and monitor GitHub Actions CI):

```bash
python -m compileall -q tme3bot utility bot.py run.py
python -m unittest discover -s tests -v
cd web && pnpm check && pnpm test && pnpm build
git diff --check
```

If `graphify` is installed locally, use `graphify query "<question>"` when `graphify-out/graph.json` exists and run `graphify update .` after source edits; keep `graphify-out/` unstaged and uncommitted.

## Security & Core Invariants

- Report secret config keys (`.env*`, `workers.json`, tokens, cookie secrets, utility passwords, `.tdl` sessions, cookies/signed URLs) strictly as `configured`/`missing`; never print or log secret values.
- Derive profile authorization strictly from numeric Telegram user ID in `identity.json` (unknown users may only run `Check Profile` / `/check_profil`); route every command, text input, and callback through authorization.
- Validate all utility paths inside `/workspace` via `resolve()` and `relative_to()`.
- Keep CI strictly isolated from production: GitHub Actions tests use fixtures and local/isolated servers only—never production URLs, credentials, browser sessions, or cookies.
- Maintain Python 3.10 / Ubuntu 22.04 compatibility and add tests for new behavior.

## Context Pointers

Load only the reference matching your branch of work:

- **Code review & standards** (every review pass): [CODING_STANDARDS.md](CODING_STANDARDS.md)
- **Architecture & cross-file contracts** (Aria2 Links chain, retry routes, resolver registry, log-snapshot shape, `DATABASE_ROOT`): [docs/agents/codebase-map.md](docs/agents/codebase-map.md)
- **Feature & domain rules** (TargetPicker, profile layout, queues, Download Manager, Utility, Telegram UI): [docs/agents/domain-rules.md](docs/agents/domain-rules.md)
- **Deployment & SSH runbooks** (Gateway Full, static Web deploy/rollback, remote workers): [docs/agents/deploy-runbook.md](docs/agents/deploy-runbook.md)
- **Historical production state** (mTLS, worker1–5 inventory, Kasm, prior rollouts): [docs/agents/handoff-notes.md](docs/agents/handoff-notes.md)
- **Authorized production browser sessions** (Trusted Device enrollment & Playwright helper): [docs/agents/trusted-device.md](docs/agents/trusted-device.md)
- **Redis/RQ incidents & Gateway health**: [docs/agents/redis-queue-audit.md](docs/agents/redis-queue-audit.md)
- **Profile canary & TDL cutover runbooks**: [docs/agents/profile-canary-verification.md](docs/agents/profile-canary-verification.md), [docs/agents/tdl-cutover-snapshot-and-rollback.md](docs/agents/tdl-cutover-snapshot-and-rollback.md)
- **Planned worker restart supervisor** (design plan only, not implementation approval): [docs/agents/worker-restart-supervisor-plan.md](docs/agents/worker-restart-supervisor-plan.md)
- **Domain terminology & ADRs** (single-context repo): [GLOSSARY.md](GLOSSARY.md), [docs/agents/domain.md](docs/agents/domain.md), [docs/adr/](docs/adr/)
- **Issues & triage labels** (GitHub Issues): [docs/agents/issue-tracker.md](docs/agents/issue-tracker.md), [docs/agents/triage-labels.md](docs/agents/triage-labels.md)
