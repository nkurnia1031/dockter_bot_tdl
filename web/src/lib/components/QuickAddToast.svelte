<script lang="ts">
  import { page } from '$app/state';
  import { quickAdd } from '$lib/quick-add.svelte';
  import { Activity, CheckCircle2, X } from '@lucide/svelte';

  const onActivityPage = $derived(page.url.pathname.startsWith('/activity'));
</script>

{#if quickAdd.toast}
  <div
    class="fixed bottom-4 left-4 right-4 z-[99] mx-auto flex max-w-md items-center justify-between gap-3 rounded-2xl border border-emerald-400/40 bg-[var(--panel-strong)] px-3.5 py-2.5 text-xs shadow-2xl sm:left-auto sm:right-4 sm:mx-0"
    role="status"
    aria-live="polite"
    data-testid="quick-add-toast"
  >
    <div class="flex min-w-0 items-center gap-2">
      <CheckCircle2 size={16} class="shrink-0 text-emerald-500" />
      <span class="truncate font-semibold">{quickAdd.toast.message}</span>
    </div>
    <div class="flex shrink-0 items-center gap-1.5">
      {#if !onActivityPage}
        <a
          href="/activity/"
          class="button primary !min-h-0 !px-2.5 !py-1 text-[11px]"
          onclick={() => quickAdd.dismissToast()}
        >
          <Activity size={12} />Lihat di Aktivitas
        </a>
      {/if}
      <button
        type="button"
        class="icon-button !h-6 !w-6"
        aria-label="Tutup notifikasi"
        onclick={() => quickAdd.dismissToast()}
      >
        <X size={13} />
      </button>
    </div>
  </div>
{/if}
