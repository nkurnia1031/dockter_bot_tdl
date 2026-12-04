<script lang="ts">
  import { onMount } from 'svelte';
  import {
    exportCompletionText,
    exportNotices,
    exportQuickAction,
    exportResultValue,
    isActiveExportStatus,
    quickCompletionDetails
  } from '$lib/export-notices.svelte';
  import { ArrowUpRight, CheckCircle2, CircleAlert, Clock3, LoaderCircle, X } from '@lucide/svelte';

  onMount(() => exportNotices.attach());
</script>

{#if exportNotices.items.length}
  <div
    class="export-notice-viewport pointer-events-none flex flex-col items-end gap-2.5"
    aria-live="polite"
    aria-atomic="false"
  >
    {#each exportNotices.items as notice (notice.job.id)}
      {@const value = exportResultValue(notice.job)}
      {@const isActive = isActiveExportStatus(notice.job.status)}
      {@const action = exportQuickAction(notice)}
      <section
        class={`pointer-events-auto w-full overflow-hidden rounded-2xl border bg-[var(--panel)] shadow-2xl transition ${
          notice.job.status === 'succeeded'
            ? 'border-emerald-300 dark:border-emerald-800'
            : notice.job.status === 'failed'
            ? 'border-rose-300 dark:border-rose-800'
            : 'border-violet-300 dark:border-violet-800'
        }`}
        role="alert"
        onmouseenter={() => exportNotices.pauseAutoDismiss(notice.job.id)}
        onmouseleave={() => exportNotices.resumeAutoDismiss(notice.job.id)}
        onfocusin={() => exportNotices.pauseAutoDismiss(notice.job.id)}
        onfocusout={() => exportNotices.resumeAutoDismiss(notice.job.id)}
      >
        <div class="flex items-start gap-3 p-3.5">
          <div
            class={`grid size-9 shrink-0 place-items-center rounded-xl ${
              notice.job.status === 'succeeded'
                ? 'bg-emerald-100 text-emerald-700 dark:bg-emerald-950 dark:text-emerald-300'
                : notice.job.status === 'failed'
                ? 'bg-rose-100 text-rose-700 dark:bg-rose-950 dark:text-rose-300'
                : 'bg-violet-100 text-violet-700 dark:bg-violet-950 dark:text-violet-300'
            }`}
          >
            {#if notice.job.status === 'succeeded'}
              <CheckCircle2 size={20} />
            {:else if notice.job.status === 'failed'}
              <CircleAlert size={20} />
            {:else}
              <LoaderCircle size={20} class="animate-spin" />
            {/if}
          </div>
          <div class="min-w-0 flex-1">
            <div class="flex items-center justify-between gap-2">
              <b class="text-sm">
                {notice.job.status === 'succeeded'
                  ? 'Export selesai'
                  : notice.job.status === 'failed'
                  ? 'Export gagal'
                  : notice.job.status === 'running'
                  ? 'Export berjalan'
                  : 'Export masuk antrean'}
              </b>
              <button
                type="button"
                class="rounded-lg p-1 text-[var(--muted)] hover:bg-[var(--brand-soft)]"
                onclick={() => exportNotices.dismiss(notice.job.id)}
                aria-label="Tutup notifikasi export"
              >
                <X size={16} />
              </button>
            </div>
            {#if notice.job.status === 'succeeded'}
              <p class="mt-1 text-sm font-semibold">{exportCompletionText(notice.job)}</p>
              {#if quickCompletionDetails(value)}
                <p class="muted mt-1 text-xs">{quickCompletionDetails(value)}</p>
              {/if}
              {#if value.chat_ref || notice.chatRefHint || value.requested_label}
                <p class="muted mt-1 truncate text-xs">
                  {value.chat_ref || notice.chatRefHint || ''}{value.requested_label ? ` · ${value.requested_label}` : ''}
                </p>
              {/if}
              {#if action}
                <div class="mt-2 flex items-center justify-between gap-2">
                  <a
                    href={action.href}
                    class="inline-flex items-center gap-1 rounded-lg border border-emerald-300/70 bg-emerald-50 px-2.5 py-1 text-xs font-bold text-emerald-700 transition hover:bg-emerald-100 dark:border-emerald-800 dark:bg-emerald-950/60 dark:text-emerald-300 dark:hover:bg-emerald-950"
                    onclick={() => exportNotices.dismiss(notice.job.id)}
                  >
                    {action.label}
                    <ArrowUpRight size={13} />
                  </a>
                  <span class="muted text-[11px]">Tutup otomatis 8 dtk</span>
                </div>
              {/if}
            {:else if notice.job.status === 'failed'}
              <p class="mt-1 text-sm text-rose-600 dark:text-rose-300">
                {notice.job.error?.message || 'Worker tidak dapat menyelesaikan export.'}
              </p>
            {:else}
              <p class="muted mt-1 text-sm">
                {notice.job.progress?.message || 'Menunggu worker yang dipilih.'}
              </p>
              <p class="muted mt-1.5 flex items-center gap-1 font-mono text-[11px]">
                <Clock3 size={12} />{notice.job.id.substring(0, 12)}
              </p>
            {/if}
          </div>
        </div>
        {#if isActive}
          <div class="h-1 bg-violet-100 dark:bg-violet-950">
            <div class="h-full w-1/2 rounded-full bg-violet-600"></div>
          </div>
        {/if}
      </section>
    {/each}
  </div>
{/if}

<style>
  .export-notice-viewport {
    position: fixed;
    top: calc(65px + 0.75rem);
    inset-inline-start: 1rem;
    inset-inline-end: 1rem;
    z-index: 60;
    width: min(390px, calc(100vw - 2rem));
    max-height: calc(100vh - 65px - 1.5rem);
    max-height: calc(100dvh - 65px - 1.5rem);
    overflow-y: auto;
    overscroll-behavior: contain;
  }

  @media (max-width: 760px) {
    .export-notice-viewport {
      top: calc(58px + 0.65rem);
      max-height: calc(100vh - 58px - 1.3rem);
      max-height: calc(100dvh - 58px - 1.3rem);
    }
  }

  @media (min-width: 640px) {
    .export-notice-viewport {
      inset-inline-start: auto;
      inset-inline-end: max(1rem, env(safe-area-inset-right));
    }
  }
</style>
