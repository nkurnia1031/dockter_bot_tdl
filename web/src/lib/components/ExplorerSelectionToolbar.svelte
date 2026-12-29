<script lang="ts">
  let {
    pageSelectableCount,
    allMatchingCount,
    allPageSelected,
    allMatchingSelected,
    disabled = false,
    showHint = true,
    hintText = 'Shift+Klik atau seret baris untuk block select',
    ontogglepage,
    ontoggleall,
  }: {
    pageSelectableCount: number;
    allMatchingCount: number;
    allPageSelected: boolean;
    allMatchingSelected: boolean;
    disabled?: boolean;
    showHint?: boolean;
    hintText?: string;
    ontogglepage: () => void;
    ontoggleall: () => void;
  } = $props();
</script>

<div class="flex flex-wrap items-center justify-between gap-2 text-xs">
  <div class="flex flex-wrap items-center gap-1.5">
    <button
      type="button"
      class="button !min-h-0 !px-2 !py-1 text-xs {allPageSelected ? '' : 'secondary'}"
      aria-pressed={allPageSelected}
      disabled={disabled || pageSelectableCount <= 0}
      onclick={ontogglepage}
    >
      Pilih halaman ini ({pageSelectableCount})
    </button>
    <button
      type="button"
      class="button !min-h-0 !px-2 !py-1 text-xs {allMatchingSelected ? '' : 'secondary'}"
      aria-pressed={allMatchingSelected}
      disabled={disabled || allMatchingCount <= 0}
      onclick={ontoggleall}
    >
      Pilih semua hasil ({allMatchingCount})
    </button>
  </div>
  {#if showHint}
    <span class="muted text-[11px]">{hintText}</span>
  {/if}
</div>
