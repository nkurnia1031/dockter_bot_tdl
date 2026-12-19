<script lang="ts">
  import { goto } from '$app/navigation';
  import { page } from '$app/state';
  import { onMount, tick } from 'svelte';
  import { Download, FileDown } from '@lucide/svelte';
  import ExportPage from './ExportPage.svelte';
  import DownloadsPage from './DownloadsPage.svelte';

  type WorkspaceTab = 'export' | 'download';

  let {
    initialTab = 'export',
    legacyRoute = false,
  }: {
    initialTab?: WorkspaceTab;
    legacyRoute?: boolean;
  } = $props();

  let exportTabBtn = $state<HTMLButtonElement | null>(null);
  let downloadTabBtn = $state<HTMLButtonElement | null>(null);

  function parseTab(raw: string | null | undefined, fallback: WorkspaceTab): WorkspaceTab {
    const clean = String(raw || '').trim().toLowerCase();
    if (clean === 'export' || clean === 'download') return clean;
    return fallback;
  }

  let activeTab = $derived.by(() => {
    if (legacyRoute) return initialTab;
    return parseTab(page.url.searchParams.get('tab'), initialTab);
  });

  let exportJobId = $derived((page.url.searchParams.get('export_job_id') || '').trim());

  onMount(() => {
    if (!legacyRoute) return;
    const url = new URL(page.url);
    url.pathname = '/export-download/';
    url.searchParams.set('tab', initialTab);
    void goto(`${url.pathname}${url.search}${url.hash}`, { replaceState: true, keepFocus: true, noScroll: true });
  });

  async function selectTab(next: WorkspaceTab) {
    if (activeTab === next) return;
    const url = new URL(page.url);
    url.searchParams.set('tab', next);
    await goto(`${url.pathname}${url.search}`, { keepFocus: true, noScroll: true });
  }

  async function clearExportJobId() {
    const url = new URL(page.url);
    url.searchParams.delete('export_job_id');
    await goto(`${url.pathname}${url.search}`, { replaceState: true, keepFocus: true, noScroll: true });
  }

  async function handleTabKeydown(event: KeyboardEvent, current: WorkspaceTab) {
    let next: WorkspaceTab | null = null;
    if (event.key === 'ArrowRight' || event.key === 'ArrowLeft') {
      next = current === 'export' ? 'download' : 'export';
    } else if (event.key === 'Home') {
      next = 'export';
    } else if (event.key === 'End') {
      next = 'download';
    } else if (event.key === 'Enter' || event.key === ' ') {
      event.preventDefault();
      await selectTab(current);
      return;
    }
    if (!next) return;
    event.preventDefault();
    await selectTab(next);
    await tick();
    if (next === 'export') exportTabBtn?.focus();
    else downloadTabBtn?.focus();
  }
</script>

<section class="min-w-0 space-y-5">
  <header class="flex flex-wrap items-end justify-between gap-4">
    <div class="min-w-0">
      <p class="eyebrow">EXPORT &amp; DOWNLOAD</p>
      <h1 class="mt-1.5 text-2xl font-black tracking-tight sm:text-3xl">Export &amp; Download</h1>
      <p class="muted mt-1 text-sm">
        Buat export baru, pantau hasil artifact, dan antrekan unduhan dalam satu workspace.
      </p>
    </div>

    {#if !legacyRoute}
      <div
        role="tablist"
        aria-label="Workspace Export dan Download"
        class="inline-flex max-w-full flex-wrap items-center gap-1 rounded-xl border border-[var(--line)] bg-[var(--panel)] p-1"
      >
        <button
          bind:this={exportTabBtn}
          id="workspace-tab-export"
          type="button"
          role="tab"
          aria-selected={activeTab === 'export'}
          aria-controls="workspace-panel-export"
          tabindex={activeTab === 'export' ? 0 : -1}
          class={`inline-flex items-center gap-1.5 rounded-lg px-3.5 py-2 text-xs font-bold transition-colors sm:text-sm ${
            activeTab === 'export'
              ? 'bg-[var(--brand-soft)] text-[var(--brand)] shadow-sm'
              : 'muted hover:text-[var(--ink)]'
          }`}
          onclick={() => void selectTab('export')}
          onkeydown={(e) => void handleTabKeydown(e, 'export')}
        >
          <FileDown size={15} />
          <span>Export</span>
        </button>
        <button
          bind:this={downloadTabBtn}
          id="workspace-tab-download"
          type="button"
          role="tab"
          aria-selected={activeTab === 'download'}
          aria-controls="workspace-panel-download"
          tabindex={activeTab === 'download' ? 0 : -1}
          class={`inline-flex items-center gap-1.5 rounded-lg px-3.5 py-2 text-xs font-bold transition-colors sm:text-sm ${
            activeTab === 'download'
              ? 'bg-[var(--brand-soft)] text-[var(--brand)] shadow-sm'
              : 'muted hover:text-[var(--ink)]'
          }`}
          onclick={() => void selectTab('download')}
          onkeydown={(e) => void handleTabKeydown(e, 'download')}
        >
          <Download size={15} />
          <span>Download</span>
        </button>
      </div>
    {/if}
  </header>

  {#if !legacyRoute}
    <div
      id="workspace-panel-export"
      role="tabpanel"
      aria-labelledby="workspace-tab-export"
      hidden={activeTab !== 'export'}
      inert={activeTab !== 'export'}
    >
      <ExportPage embedded={true} />
    </div>

    <div
      id="workspace-panel-download"
      role="tabpanel"
      aria-labelledby="workspace-tab-download"
      hidden={activeTab !== 'download'}
      inert={activeTab !== 'download'}
    >
      <DownloadsPage
        embedded={true}
        {exportJobId}
        onClearExportJobId={() => void clearExportJobId()}
      />
    </div>
  {/if}
</section>
