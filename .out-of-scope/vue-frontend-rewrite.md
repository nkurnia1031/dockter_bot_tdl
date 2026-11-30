# Vue Frontend Rewrite

The Vue 3/Vite rewrite and its linked page migrations are no longer part of the
active UI direction. The supported Web application remains SvelteKit 5 with
Svelte 5 and `adapter-static`; all routes are prerendered for static hosting,
with no production Node runtime. The current static release and its rollback
were verified against this architecture.

Reopen this direction only after a maintainer records a new decision to replace
the current Svelte static application.

## Prior requests

- #116: Rebuild TME3Bot UI with Vue and new operations design
- #117–#128: Vue application foundation, page migrations, and static release
  cutover
