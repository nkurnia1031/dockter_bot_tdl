<script lang="ts">
  import { ChevronLeft, ChevronRight } from '@lucide/svelte';
  import type { ExplorerPagination } from '$lib/explorer-selection';

  let {
    pagination,
    onpagechange,
    showJumpToPage = false,
    pageSizeOptions,
    onpagesizechange,
    testId,
    ariaLabel,
    prevLabel = 'Sebelumnya',
    nextLabel = 'Berikutnya',
    pageLabelPrefix = 'Hal.',
    showNavWhenSinglePage = true,
  }: {
    pagination: ExplorerPagination<unknown>;
    onpagechange: (page: number) => void;
    showJumpToPage?: boolean;
    pageSizeOptions?: number[];
    onpagesizechange?: (pageSize: number) => void;
    testId?: string;
    ariaLabel?: string;
    prevLabel?: string;
    nextLabel?: string;
    pageLabelPrefix?: string;
    showNavWhenSinglePage?: boolean;
  } = $props();

  let jumpPageInput = $state<string | number>(1);

  $effect(() => {
    jumpPageInput = pagination.page;
  });

  function handleJumpSubmit(event: SubmitEvent) {
    event.preventDefault();
    const parsed = Number.parseInt(String(jumpPageInput ?? '').trim(), 10);
    onpagechange(Number.isNaN(parsed) ? 1 : parsed);
  }
</script>

<div
  data-testid={testId}
  aria-label={ariaLabel}
  class="flex flex-wrap items-center justify-between gap-2 text-xs"
>
  <div class="flex flex-wrap items-center gap-2">
    <span class="muted">
      Menampilkan {pagination.startIndex}–{pagination.endIndex} dari {pagination.totalItems}
    </span>
    {#if pageSizeOptions && pageSizeOptions.length > 0 && onpagesizechange}
      <label class="inline-flex items-center gap-1 text-[11px] font-semibold text-[var(--muted)]">
        <span>Per halaman</span>
        <select
          class="field !min-h-0 !w-auto !px-2 !py-0.5 text-xs"
          aria-label="Jumlah per halaman"
          value={String(pagination.pageSize)}
          onchange={(event) => onpagesizechange(Number(event.currentTarget.value))}
        >
          {#each pageSizeOptions as option}
            <option value={String(option)}>{option <= 0 ? 'Semua' : option}</option>
          {/each}
        </select>
      </label>
    {/if}
  </div>

  {#if showNavWhenSinglePage || pagination.totalPages > 1}
    <div class="flex flex-wrap items-center gap-1.5">
      <button
        type="button"
        class="button !min-h-0 !px-2 !py-1 text-xs"
        disabled={pagination.page <= 1}
        onclick={() => onpagechange(pagination.page - 1)}
      >
        <ChevronLeft size={13} /> {prevLabel}
      </button>
      <span class="px-1 font-semibold">
        {pageLabelPrefix} {pagination.page} / {pagination.totalPages}
      </span>
      <button
        type="button"
        class="button !min-h-0 !px-2 !py-1 text-xs"
        disabled={pagination.page >= pagination.totalPages}
        onclick={() => onpagechange(pagination.page + 1)}
      >
        {nextLabel} <ChevronRight size={13} />
      </button>
      {#if showJumpToPage}
        <form class="flex items-center gap-1" novalidate onsubmit={handleJumpSubmit}>
          <input
            type="number"
            min="1"
            max={pagination.totalPages}
            class="field !min-h-0 !w-14 !px-1.5 !py-0.5 text-center text-xs"
            aria-label="Lompat ke halaman"
            bind:value={jumpPageInput}
          />
          <button type="submit" class="button secondary !min-h-0 !px-2 !py-1 text-xs">
            Lompat
          </button>
        </form>
      {/if}
    </div>
  {/if}
</div>
