<script lang="ts">
  import type { Snippet } from 'svelte';
  import type { ExplorerSelectionSummary } from '$lib/explorer-selection';

  let {
    summary,
    itemLabel = 'item',
    sizePrefix = '',
    clearLabel = 'Bersihkan',
    showClear = true,
    sticky = true,
    variant = 'sky',
    testId,
    disabled = false,
    onclear,
    actions,
  }: {
    summary: ExplorerSelectionSummary;
    itemLabel?: string;
    sizePrefix?: string;
    clearLabel?: string;
    showClear?: boolean;
    sticky?: boolean;
    variant?: 'sky' | 'violet';
    testId?: string;
    disabled?: boolean;
    onclear?: () => void;
    actions?: Snippet;
  } = $props();

  let containerClass = $derived(
    variant === 'violet'
      ? sticky
        ? 'sticky bottom-2 z-20 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-violet-300 bg-violet-50/95 px-3 py-1.5 text-xs shadow-md backdrop-blur dark:border-violet-800 dark:bg-violet-950/95'
        : 'flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-[var(--line)] bg-violet-50 px-2.5 py-1.5 text-xs dark:bg-violet-950'
      : sticky
        ? 'sticky bottom-2 z-20 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-sky-300 bg-sky-50/95 px-3 py-1.5 text-xs shadow-md backdrop-blur dark:border-sky-800 dark:bg-sky-950/95'
        : 'flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-[var(--line)] bg-sky-50 px-2.5 py-1.5 text-xs dark:bg-sky-950'
  );
</script>

{#if summary.count > 0}
  <div
    data-testid={testId}
    data-partial={summary.partial ? 'true' : 'false'}
    class={containerClass}
  >
    <span class="font-bold">
      {summary.count} {itemLabel} dipilih{#if summary.sizeLabel}{' · '}{#if sizePrefix && summary.hasKnownBytes}{sizePrefix}{/if}{summary.sizeLabel}{/if}
    </span>
    <div class="flex flex-wrap items-center gap-1.5">
      {@render actions?.()}
      {#if showClear && onclear}
        <button
          type="button"
          class="button !min-h-0 !px-2 !py-1 text-xs"
          {disabled}
          onclick={onclear}
        >
          {clearLabel}
        </button>
      {/if}
    </div>
  </div>
{/if}
