<script lang="ts">
  import { onDestroy, onMount, untrack } from 'svelte';
  import {
    ChevronDown,
    ChevronUp,
    FileText,
    Folder,
    FolderOpen,
    Import,
    RefreshCw,
    RotateCcw,
    Trash2,
  } from '@lucide/svelte';
  import { api, post, remove } from '$lib/api';
  import ExplorerPagination from '$lib/components/ExplorerPagination.svelte';
  import ExplorerSelectionBar from '$lib/components/ExplorerSelectionBar.svelte';
  import ExplorerSelectionToolbar from '$lib/components/ExplorerSelectionToolbar.svelte';
  import PikpakWorkerDownloadModal from '$lib/components/PikpakWorkerDownloadModal.svelte';
  import { createExplorerSelection } from '$lib/explorer-selection.svelte';
  import {
    driveEntryToExplorerEntry,
    formatPikpakBytes,
    formatPikpakEntrySize,
    type Crumb,
    type SizeFilter,
    type SortMode,
  } from '$lib/pikpak-explorer-utils';
  import {
    buildSharedLinkFolderEntries,
    expandSelectedNodesToFileKeys,
    FAILED_SHARED_STATUSES,
    matchesStatusFilter,
    type SharedLinkBadgeKind,
    type SharedLinkFileItem,
    type SharedLinkNode,
    type SharedLinkStatusFilter,
  } from '$lib/shared-link-tree';

  const PAGE_SIZE = 10;
  const POLL_INTERVAL_MS = 10_000;

  type WorkerSummary = {
    name: string;
    enabled?: boolean;
  };

  type AccountSummary = {
    id: string;
    label: string;
    status: string;
  };

  type SharedLinkSummary = {
    link_id: string;
    provider: string;
    share_id: string;
    title: string;
    url_display: string;
    has_pass_code: boolean;
    has_token: boolean;
    total_bytes: number;
    total_files: number;
    completed_files: number;
    failed_files: number;
    active_files: number;
    pending_files: number;
    downloaded_bytes: number;
    estimated_exceeds_6gb: boolean;
    size_complete: boolean;
    saved_reason: string;
    last_worker: string;
    last_directory: string;
    last_route: string;
    last_batch_id: string;
    account_id: string;
    created_at: string;
    updated_at: string;
  };

  type SharedLinkDetail = SharedLinkSummary & {
    files: SharedLinkFileItem[];
  };

  let {
    workers = [],
    activeAccount = null,
    onqueued,
  }: {
    workers?: WorkerSummary[];
    activeAccount?: AccountSummary | null;
    onqueued?: (info: { worker: string; provider: string; count: number }) => void;
  } = $props();

  let links = $state<SharedLinkSummary[]>([]);
  let loadingList = $state(false);
  let listError = $state('');
  let actionNotice = $state('');
  let actionError = $state('');

  let selectedLinkId = $state('');
  let detail = $state<SharedLinkDetail | null>(null);
  let loadingDetail = $state(false);
  let loadingFolder = $state(false);
  let syncingDetail = $state(false);
  let detailError = $state('');
  let deletingId = $state('');

  // Explorer navigation & filters (matching PikpakShareImportPanel)
  type ShareCrumb = Crumb & { folderKey?: string };
  let breadcrumbs = $state<ShareCrumb[]>([{ id: '', name: 'Root Share', folderKey: '' }]);
  let statusFilter = $state<SharedLinkStatusFilter>('all');

  // Download modal state
  let downloadModalOpen = $state(false);
  let downloadTargetKeys = $state<string[]>([]);
  let downloadSummaryText = $state('');
  let downloadRoute = $state<'non' | 'tor'>('non');
  let downloadSubmitting = $state(false);
  let downloadError = $state('');

  let listSeq = 0;
  let detailSeq = 0;
  let browseSeq = 0;
  let pollTimer: ReturnType<typeof setInterval> | null = null;
  const hydratedFolderKeys = new Set<string>();

  let currentFolder = $derived(breadcrumbs[breadcrumbs.length - 1] ?? { id: '', name: 'Root Share', folderKey: '' });

  function hasUnhydratedChildFolders(files: SharedLinkFileItem[], folderPath: string): boolean {
    const prefix = folderPath.replace(/^\/+|\/+$/g, '');
    const prefixParts = prefix ? prefix.split('/').filter(Boolean) : [];
    for (const f of files) {
      if (f.kind !== 'folder') continue;
      const rel = String(f.relative_path || f.file_name || '')
        .replace(/\\/g, '/')
        .replace(/^\/+|\/+$/g, '');
      const parts = rel ? rel.split('/').filter(Boolean) : [];
      if (parts.length !== prefixParts.length + 1) continue;
      let match = true;
      for (let i = 0; i < prefixParts.length; i += 1) {
        if (parts[i] !== prefixParts[i]) {
          match = false;
          break;
        }
      }
      if (!match) continue;
      const size = f.size_bytes ?? 0;
      const count = f.item_count ?? 0;
      if (size <= 0 && count <= 0) return true;
    }
    return false;
  }

  let folderEntries = $derived.by(() => {
    if (!detail) return [];
    const nodes = buildSharedLinkFolderEntries(detail.files ?? [], currentFolder.id);
    if (statusFilter === 'all') return nodes;
    return nodes.filter((node) => matchesStatusFilter(node, statusFilter));
  });

  let explorerEntries = $derived(
    folderEntries.map((node) => ({
      ...driveEntryToExplorerEntry(node),
      raw: node,
    }))
  );

  const selection = createExplorerSelection<SharedLinkNode>(() => explorerEntries, {
    initialPageSize: PAGE_SIZE,
    initialSortMode: 'name_asc',
  });

  let pageNodes = $derived(selection.pageEntries.map((item) => item.raw!));
  let selectedNodes = $derived(selection.selectedEntries.map((item) => item.raw!));

  let failedFileKeys = $derived(
    (detail?.files ?? [])
      .filter((f) => f.kind !== 'folder' && FAILED_SHARED_STATUSES.has(f.status))
      .map((f) => f.file_key)
  );

  let isAria2Provider = $derived(
    detail?.provider === 'bunkr' || detail?.provider === 'vidoy' || detail?.provider === 'ucdrive'
  );

  let modalProvider = $derived<'pikpak' | 'terabox' | 'yandex' | 'bunkr' | 'vidoy' | 'ucdrive'>(
    detail?.provider === 'terabox' ||
      detail?.provider === 'yandex' ||
      detail?.provider === 'bunkr' ||
      detail?.provider === 'vidoy' ||
      detail?.provider === 'ucdrive'
      ? detail.provider
      : 'pikpak'
  );

  function providerLabel(provider: string): string {
    switch (provider) {
      case 'pikpak':
        return 'PikPak';
      case 'terabox':
        return 'TeraBox';
      case 'yandex':
        return 'Yandex';
      case 'bunkr':
        return 'Bunkr';
      case 'vidoy':
        return 'Vidoy';
      case 'ucdrive':
        return 'UC Drive';
      default:
        return provider;
    }
  }

  function badgeMeta(badge: SharedLinkBadgeKind): { label: string; cls: string } | null {
    switch (badge) {
      case 'active':
        return { label: 'Dalam job', cls: 'badge running' };
      case 'active_partial':
        return { label: 'Dalam job · Partial', cls: 'badge queued' };
      case 'imported':
        return { label: 'Sudah di-import', cls: 'badge done' };
      case 'partial':
        return { label: 'Partial', cls: 'badge queued' };
      case 'failed':
        return {
          label: 'Gagal',
          cls: 'rounded px-1.5 py-0.5 font-bold bg-rose-100 text-rose-800 dark:bg-rose-950 dark:text-rose-200',
        };
      case 'cancelled':
        return {
          label: 'Batal',
          cls: 'rounded px-1.5 py-0.5 font-bold bg-amber-100 text-amber-800 dark:bg-amber-950 dark:text-amber-200',
        };
      default:
        return null;
    }
  }

  function formatBytes(value: number | null | undefined): string {
    if (value === null || value === undefined || value < 0) return '—';
    return formatPikpakBytes(value);
  }

  function stopPolling() {
    if (pollTimer !== null) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
  }

  function syncPollingState() {
    stopPolling();
    if (!selectedLinkId || !detail || detail.active_files <= 0) return;
    if (typeof document !== 'undefined' && document.hidden) return;
    pollTimer = setInterval(() => {
      if (typeof document !== 'undefined' && document.hidden) return;
      if (!selectedLinkId || !detail || detail.active_files <= 0) {
        stopPolling();
        return;
      }
      void loadDetail(selectedLinkId, true, true);
    }, POLL_INTERVAL_MS);
  }

  async function loadList() {
    const seq = ++listSeq;
    loadingList = true;
    listError = '';
    try {
      const res = await api<{ items?: SharedLinkSummary[] }>('/shared-links');
      if (seq !== listSeq) return;
      links = Array.isArray(res?.items) ? res.items : [];
      if (selectedLinkId && !links.some((l) => l.link_id === selectedLinkId)) {
        selectedLinkId = '';
        detail = null;
        browseSeq += 1;
        loadingFolder = false;
        hydratedFolderKeys.clear();
        breadcrumbs = [{ id: '', name: 'Root Share', folderKey: '' }];
        stopPolling();
      }
    } catch (cause) {
      if (seq !== listSeq) return;
      listError = cause instanceof Error ? cause.message : 'Gagal memuat daftar shared link.';
    } finally {
      if (seq === listSeq) loadingList = false;
    }
  }

  async function loadDetail(linkId: string, sync = false, quiet = false) {
    if (!linkId) return;
    const seq = ++detailSeq;
    if (sync) syncingDetail = true;
    if (!quiet) loadingDetail = true;
    detailError = '';
    try {
      const query = sync ? (quiet ? '?sync=true&seed_history=false' : '?sync=true') : '';
      const res = await api<{ item: SharedLinkDetail }>(
        `/shared-links/${encodeURIComponent(linkId)}${query}`
      );
      if (seq !== detailSeq || selectedLinkId !== linkId) return;
      detail = res.item;
      if (breadcrumbs.length === 1) {
        breadcrumbs = [{ id: '', name: res.item.title || 'Root Share', folderKey: '' }];
      }
      downloadRoute = res.item.last_route === 'tor' ? 'tor' : 'non';
      links = links.map((l) => (l.link_id === res.item.link_id ? { ...l, ...res.item } : l));
      syncPollingState();
      if (
        !quiet &&
        breadcrumbs.length === 1 &&
        !isAria2Provider &&
        !hydratedFolderKeys.has('__root__') &&
        hasUnhydratedChildFolders(res.item.files ?? [], '')
      ) {
        void runFolderBrowse('', '', 'Gagal memperbarui struktur dari sumber.');
      }
    } catch (cause) {
      if (seq !== detailSeq) return;
      detailError = cause instanceof Error ? cause.message : 'Gagal memuat detail shared link.';
    } finally {
      if (seq === detailSeq) {
        loadingDetail = false;
        syncingDetail = false;
      }
    }
  }

  function toggleOpen(link: SharedLinkSummary) {
    actionError = '';
    actionNotice = '';
    browseSeq += 1;
    loadingFolder = false;
    hydratedFolderKeys.clear();
    selection.resetForFolderChange({ clearQuery: true });
    selection.setSizeFilter('all');
    selection.setSortMode('name_asc');
    statusFilter = 'all';
    if (selectedLinkId === link.link_id) {
      selectedLinkId = '';
      detail = null;
      breadcrumbs = [{ id: '', name: 'Root Share', folderKey: '' }];
      stopPolling();
      return;
    }
    selectedLinkId = link.link_id;
    detail = null;
    breadcrumbs = [{ id: '', name: link.title || 'Root Share', folderKey: '' }];
    downloadRoute = link.last_route === 'tor' ? 'tor' : 'non';
  }

  async function runFolderBrowse(folderKey: string, folderPath: string, errorFallback: string) {
    if (!detail) return;
    const targetLinkId = detail.link_id;
    const seq = ++browseSeq;
    loadingFolder = true;
    detailError = '';
    try {
      const res = await post<{ item: SharedLinkDetail }>(
        `/shared-links/${encodeURIComponent(targetLinkId)}/browse`,
        { folder_key: folderKey, folder_path: folderPath }
      );
      if (seq !== browseSeq || selectedLinkId !== targetLinkId) return;
      hydratedFolderKeys.add(folderKey || '__root__');
      detail = res.item;
      links = links.map((l) => (l.link_id === res.item.link_id ? { ...l, ...res.item } : l));
    } catch (cause) {
      if (seq !== browseSeq) return;
      detailError = cause instanceof Error ? cause.message : errorFallback;
    } finally {
      if (seq === browseSeq) loadingFolder = false;
    }
  }

  async function openFolder(node: SharedLinkNode) {
    if (node.kind !== 'drive#folder') return;
    selection.resetForFolderChange({ clearQuery: true });
    breadcrumbs = [...breadcrumbs, { id: node.folderPath, name: node.name, folderKey: node.folderKey }];
    if (!detail || isAria2Provider || !node.folderKey) return;
    const needsHydration =
      !node.scanned ||
      (!hydratedFolderKeys.has(node.folderKey) &&
        hasUnhydratedChildFolders(detail.files ?? [], node.folderPath));
    if (needsHydration) {
      await runFolderBrowse(
        node.folderKey,
        node.folderPath,
        'Gagal memuat isi subfolder dari sumber.'
      );
    }
  }

  async function refreshFromSource() {
    if (!detail || isAria2Provider || loadingFolder) return;
    const targetPath = currentFolder.id || '';
    const targetKey = currentFolder.folderKey || '';
    await runFolderBrowse(targetKey, targetPath, 'Gagal memperbarui struktur dari sumber.');
  }

  function jumpBreadcrumb(index: number) {
    if (index < 0 || index >= breadcrumbs.length) return;
    browseSeq += 1;
    loadingFolder = false;
    selection.resetForFolderChange({ clearQuery: true });
    breadcrumbs = breadcrumbs.slice(0, index + 1);
  }

  $effect(() => {
    const id = selectedLinkId;
    if (!id) return;
    untrack(() => {
      void loadDetail(id, true, false);
    });
  });

  function openDownloadDialogForNodes(nodes: SharedLinkNode[]) {
    if (!detail || nodes.length === 0) return;
    const keys = expandSelectedNodesToFileKeys(nodes);
    if (keys.length === 0) return;
    downloadTargetKeys = keys;
    downloadSummaryText =
      nodes.length === 1
        ? `${nodes[0].name} (${keys.length} file)`
        : `${nodes.length} item terpilih (${keys.length} file)`;
    downloadError = '';
    downloadModalOpen = true;
  }

  function openRetryFailedDialog() {
    if (!detail || failedFileKeys.length === 0) return;
    downloadTargetKeys = [...failedFileKeys];
    downloadSummaryText = `${failedFileKeys.length} file gagal / batal dari ${detail.title}`;
    downloadError = '';
    downloadModalOpen = true;
  }

  function closeDownloadDialog() {
    if (downloadSubmitting) return;
    downloadModalOpen = false;
    downloadTargetKeys = [];
    downloadError = '';
  }

  async function confirmDownload(target: {
    worker: string;
    directory: string;
    includeShareRoot?: boolean;
  }) {
    if (!detail || downloadTargetKeys.length === 0 || downloadSubmitting) return;
    downloadSubmitting = true;
    downloadError = '';
    actionError = '';
    actionNotice = '';
    try {
      const payload: Record<string, unknown> = {
        worker: target.worker,
        directory: target.directory,
        route: downloadRoute,
        file_keys: downloadTargetKeys,
        include_share_root: Boolean(target.includeShareRoot),
      };
      if (detail.provider === 'pikpak' && (detail.account_id || activeAccount?.id)) {
        payload.account_id = detail.account_id || activeAccount?.id;
      }
      const res = await post<{ count: number; worker: string }>(
        `/shared-links/${encodeURIComponent(detail.link_id)}/retry`,
        payload
      );
      downloadModalOpen = false;
      downloadTargetKeys = [];
      selection.clearSelection();
      actionNotice = `${res.count} file dikirim ke worker ${res.worker} → ${target.directory}.`;
      onqueued?.({ worker: res.worker, provider: detail.provider, count: res.count });
      await loadDetail(detail.link_id, false, true);
    } catch (cause) {
      downloadError = cause instanceof Error ? cause.message : 'Gagal mengirim unduhan ke worker.';
    } finally {
      downloadSubmitting = false;
    }
  }

  async function deleteEntry(link: SharedLinkSummary) {
    if (deletingId) return;
    deletingId = link.link_id;
    actionError = '';
    actionNotice = '';
    try {
      await remove(`/shared-links/${encodeURIComponent(link.link_id)}`);
      links = links.filter((l) => l.link_id !== link.link_id);
      if (selectedLinkId === link.link_id) {
        selectedLinkId = '';
        detail = null;
        browseSeq += 1;
        loadingFolder = false;
        hydratedFolderKeys.clear();
        breadcrumbs = [{ id: '', name: 'Root Share', folderKey: '' }];
        stopPolling();
      }
      actionNotice = `Entry "${link.title}" dihapus dari daftar (file di workspace tidak disentuh).`;
    } catch (cause) {
      actionError = cause instanceof Error ? cause.message : 'Gagal menghapus entry shared link.';
    } finally {
      deletingId = '';
    }
  }

  function handleExternalChange() {
    void loadList();
  }

  function handleVisibilityChange() {
    if (document.hidden) {
      stopPolling();
    } else {
      syncPollingState();
    }
  }

  onMount(() => {
    void loadList();
    if (typeof window !== 'undefined') {
      window.addEventListener('tme3:shared-links-changed', handleExternalChange);
    }
    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', handleVisibilityChange);
    }
  });

  onDestroy(() => {
    stopPolling();
    if (typeof window !== 'undefined') {
      window.removeEventListener('tme3:shared-links-changed', handleExternalChange);
    }
    if (typeof document !== 'undefined') {
      document.removeEventListener('visibilitychange', handleVisibilityChange);
    }
  });
</script>

<svelte:window
  onpointerup={selection.stopDragSelect}
  onpointercancel={selection.stopDragSelect}
  onblur={selection.stopDragSelect}
/>

<section
  aria-label="Daftar Shared Link Tersimpan"
  class="space-y-3 rounded-2xl border border-[var(--line)] bg-[var(--panel-strong)] p-3.5 sm:p-4"
>
  <div class="flex flex-wrap items-center justify-between gap-2">
    <div>
      <h2 class="text-base font-extrabold">Shared Link Map (&gt; 6 GB &amp; Manual)</h2>
      <p class="muted text-xs">
        Folder berestimasi &gt; 6 GiB disimpan otomatis agar isi folder, status unduhan, dan unduh ulang selalu tersedia.
        Hapus hanya menghapus entry list, tidak menghapus file di workspace.
      </p>
    </div>
    <button
      type="button"
      class="button secondary px-2.5 py-1.5 text-xs"
      disabled={loadingList}
      onclick={() => void loadList()}
    >
      <RefreshCw size={13} />
      {loadingList ? 'Memuat…' : 'Muat ulang'}
    </button>
  </div>

  {#if listError}
    <p role="alert" class="rounded-xl bg-rose-50 p-2.5 text-xs text-rose-800 dark:bg-rose-950 dark:text-rose-200">
      {listError}
    </p>
  {/if}
  {#if actionError}
    <p role="alert" class="rounded-xl bg-rose-50 p-2.5 text-xs text-rose-800 dark:bg-rose-950 dark:text-rose-200">
      {actionError}
    </p>
  {/if}
  {#if actionNotice}
    <p role="status" class="rounded-xl bg-emerald-50 p-2.5 text-xs text-emerald-800 dark:bg-emerald-950 dark:text-emerald-200">
      {actionNotice}
    </p>
  {/if}

  {#if loadingList && links.length === 0}
    <p class="muted text-xs">Memuat daftar shared link…</p>
  {:else if links.length === 0}
    <p class="muted rounded-xl border border-dashed border-[var(--line)] p-4 text-center text-xs">
      Belum ada shared link tersimpan. Link folder &gt; 6 GiB akan muncul otomatis di sini, atau klik
      <strong>Simpan ke List</strong> saat pratinjau.
    </p>
  {:else}
    <div class="space-y-2">
      {#each links as link (link.link_id)}
        <article class="rounded-xl border border-[var(--line)] bg-[var(--panel)]/60 p-3">
          <div class="flex flex-wrap items-start justify-between gap-2">
            <div class="min-w-0 flex-1 space-y-1">
              <div class="flex flex-wrap items-center gap-1.5">
                <span class="rounded bg-sky-100 px-1.5 py-0.5 text-[10px] font-bold uppercase text-sky-900 dark:bg-sky-950 dark:text-sky-200">
                  {providerLabel(link.provider)}
                </span>
                {#if link.estimated_exceeds_6gb}
                  <span class="rounded bg-amber-100 px-1.5 py-0.5 text-[10px] font-bold text-amber-900 dark:bg-amber-950 dark:text-amber-200">
                    &gt; 6 GB
                  </span>
                {:else}
                  <span class="rounded bg-slate-200 px-1.5 py-0.5 text-[10px] font-bold text-slate-800 dark:bg-slate-800 dark:text-slate-200">
                    Manual
                  </span>
                {/if}
                <h3 class="truncate text-sm font-bold" title={link.title}>{link.title}</h3>
              </div>
              <p class="muted truncate font-mono text-[11px]" title={link.url_display}>{link.url_display}</p>
              <div class="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px]">
                <span class="font-semibold">
                  {formatBytes(link.total_bytes)}{link.size_complete ? '' : '+'}
                </span>
                <span class="text-emerald-700 dark:text-emerald-300">Selesai: {link.completed_files}</span>
                <span class="text-rose-700 dark:text-rose-300">Gagal: {link.failed_files}</span>
                <span class="text-sky-700 dark:text-sky-300">Aktif: {link.active_files}</span>
                <span class="muted">Belum: {link.pending_files}</span>
                {#if link.last_worker}
                  <span class="muted">Worker: <code>{link.last_worker}</code></span>
                {/if}
              </div>
            </div>
            <div class="flex shrink-0 items-center gap-1.5">
              <button
                type="button"
                class="button secondary px-2.5 py-1 text-xs"
                aria-expanded={selectedLinkId === link.link_id}
                onclick={() => toggleOpen(link)}
              >
                <FolderOpen size={13} />
                Lihat Isi
                {#if selectedLinkId === link.link_id}
                  <ChevronUp size={13} />
                {:else}
                  <ChevronDown size={13} />
                {/if}
              </button>
              <button
                type="button"
                class="button secondary px-2 py-1 text-xs text-rose-700 dark:text-rose-300"
                aria-label={`Hapus ${link.title}`}
                disabled={deletingId === link.link_id}
                onclick={() => void deleteEntry(link)}
              >
                <Trash2 size={13} />
                Hapus
              </button>
            </div>
          </div>

          {#if selectedLinkId === link.link_id}
            <div class="mt-3 space-y-2.5 border-t border-[var(--line)] pt-3">
              {#if detailError}
                <p role="alert" class="rounded-lg bg-rose-50 p-2 text-xs text-rose-800 dark:bg-rose-950 dark:text-rose-200">
                  {detailError}
                </p>
              {/if}

              {#if loadingDetail && !detail}
                <p class="muted py-4 text-sm">Memuat isi link share…</p>
              {:else if detail}
                <div class="flex flex-wrap items-center gap-2">
                  <input
                    class="field !w-auto min-w-[150px] flex-1 text-xs"
                    aria-label="Cari nama di folder share tersimpan"
                    placeholder="Cari nama di folder share..."
                    value={selection.query}
                    oninput={(event) => selection.setQuery(event.currentTarget.value)}
                  />
                  <select
                    class="field !w-32 text-xs"
                    aria-label="Filter ukuran share tersimpan"
                    value={selection.sizeFilter}
                    onchange={(event) => selection.setSizeFilter(event.currentTarget.value as SizeFilter)}
                  >
                    <option value="all">Semua ukuran</option>
                    <option value="small">&lt; 100 MiB</option>
                    <option value="medium">100 MiB – 1 GiB</option>
                    <option value="large">&gt; 1 GiB</option>
                  </select>
                  <select
                    class="field !w-32 text-xs"
                    aria-label="Filter status share tersimpan"
                    value={statusFilter}
                    onchange={(event) => {
                      statusFilter = event.currentTarget.value as SharedLinkStatusFilter;
                      selection.resetPage();
                    }}
                  >
                    <option value="all">Semua status</option>
                    <option value="failed">Gagal ({failedFileKeys.length})</option>
                    <option value="active">Aktif ({detail.active_files})</option>
                    <option value="pending">Belum ({detail.pending_files})</option>
                    <option value="complete">Selesai ({detail.completed_files})</option>
                  </select>
                  <select
                    class="field !w-36 text-xs"
                    aria-label="Urutkan share tersimpan"
                    value={selection.sortMode}
                    onchange={(event) => selection.setSortMode(event.currentTarget.value as SortMode)}
                  >
                    <option value="name_asc">Nama A–Z</option>
                    <option value="name_desc">Nama Z–A</option>
                    <option value="size_desc">Ukuran terbesar</option>
                    <option value="size_asc">Ukuran terkecil</option>
                    <option value="modified_desc">Terbaru</option>
                    <option value="modified_asc">Terlama</option>
                  </select>
                  {#if isAria2Provider}
                    <select
                      class="field !w-24 text-xs"
                      aria-label="Rute jaringan share tersimpan"
                      bind:value={downloadRoute}
                    >
                      <option value="non">Direct</option>
                      <option value="tor">Tor</option>
                    </select>
                  {/if}
                  <button
                    type="button"
                    class="button shrink-0 px-2.5 py-1.5 text-xs"
                    aria-label="Sinkronkan status folder share tersimpan"
                    disabled={syncingDetail}
                    onclick={() => detail && void loadDetail(detail.link_id, true, false)}
                  >
                    <RefreshCw size={13} />
                    {syncingDetail ? 'Sync…' : 'Muat ulang'}
                  </button>
                  {#if !isAria2Provider}
                    <button
                      type="button"
                      class="button secondary shrink-0 px-2.5 py-1.5 text-xs"
                      aria-label="Perbarui daftar folder dan ukuran dari sumber"
                      disabled={loadingFolder}
                      onclick={() => void refreshFromSource()}
                    >
                      <RefreshCw size={13} />
                      {loadingFolder ? 'Memperbarui…' : 'Refresh sumber'}
                    </button>
                  {/if}
                  {#if failedFileKeys.length > 0}
                    <button
                      type="button"
                      class="button primary shrink-0 px-2.5 py-1.5 text-xs"
                      onclick={openRetryFailedDialog}
                    >
                      <RotateCcw size={13} />
                      Download ulang gagal ({failedFileKeys.length})
                    </button>
                  {/if}
                </div>

                <nav aria-label="Breadcrumb Shared Link Tersimpan" class="flex flex-wrap items-center gap-1 text-xs">
                  {#each breadcrumbs as crumb, index (crumb.id || 'saved-share-root')}
                    {#if index > 0}<span class="muted">/</span>{/if}
                    <button
                      type="button"
                      class="rounded px-1.5 py-0.5 font-semibold hover:bg-[var(--panel)] {index ===
                      breadcrumbs.length - 1
                        ? 'text-[var(--ink)]'
                        : 'muted'}"
                      onclick={() => jumpBreadcrumb(index)}
                    >
                      {crumb.name}
                    </button>
                  {/each}
                </nav>

                {#if loadingFolder}
                  <p class="muted py-4 text-sm">Memuat isi folder dari sumber…</p>
                {:else if !selection.visibleEntries.length}
                  <p class="muted py-4 text-sm">
                    {selection.query.trim() || selection.sizeFilter !== 'all' || statusFilter !== 'all'
                      ? 'Tidak ada item share yang cocok dengan pencarian/filter.'
                      : 'Folder share ini kosong.'}
                  </p>
                {:else}
                  <div class="pt-1">
                    <ExplorerPagination
                      pagination={selection.pagination}
                      showJumpToPage
                      testId="saved-share-pagination"
                      onpagechange={selection.setPage}
                    />
                  </div>

                  <ExplorerSelectionToolbar
                    pageSelectableCount={selection.pageSelectableEntries.length}
                    allMatchingCount={selection.selectableEntries.length}
                    allPageSelected={selection.allPageSelected}
                    allMatchingSelected={selection.allVisibleSelected}
                    ontogglepage={selection.toggleSelectCurrentPage}
                    ontoggleall={selection.toggleSelectAllMatching}
                  />

                  <ul
                    data-testid="saved-share-list"
                    class="divide-y divide-[var(--line)] overflow-hidden rounded-xl border border-[var(--line)] {selection.dragging ? 'select-none' : ''}"
                  >
                    {#each pageNodes as node (node.id)}
                      <li
                        class="flex items-center gap-2.5 px-2.5 py-2 transition-colors {selection.isSelected(node.id)
                          ? 'bg-sky-50/75 dark:bg-sky-950/35'
                          : 'hover:bg-[var(--panel)]'}"
                        data-testid="saved-share-row"
                        data-selected={selection.isSelected(node.id) ? 'true' : 'false'}
                        onpointerdown={(event) => selection.handleRowPointerDown(node.id, event)}
                        onpointerenter={() => selection.handleRowPointerEnter(node.id)}
                      >
                        <input
                          type="checkbox"
                          class="shrink-0 cursor-pointer"
                          aria-label={`Pilih ${node.name}`}
                          checked={selection.isSelected(node.id)}
                          onclick={(event) => selection.handleCheckboxClick(node.id, event)}
                        />
                        <div class="min-w-0 flex-1">
                          <div class="flex min-w-0 items-center gap-1.5 text-sm">
                            {#if node.kind === 'drive#folder'}
                              <button
                                type="button"
                                class="inline-flex min-w-0 max-w-full items-center gap-1.5 font-semibold hover:underline"
                                aria-label={`Buka folder ${node.name}`}
                                onclick={() => openFolder(node)}
                              >
                                <Folder size={15} class="shrink-0 text-amber-600 dark:text-amber-400" />
                                <span
                                  class="truncate"
                                  data-testid="saved-share-entry-name"
                                  title={node.name}
                                >
                                  {node.name}
                                </span>
                              </button>
                            {:else}
                              <FileText size={15} class="muted shrink-0" />
                              <span
                                class="truncate"
                                data-testid="saved-share-entry-name"
                                title={node.name}
                              >
                                {node.name}
                              </span>
                            {/if}
                            {#if badgeMeta(node.badge)}
                              <span class="shrink-0 text-[10px] {badgeMeta(node.badge)?.cls}">
                                {badgeMeta(node.badge)?.label}
                              </span>
                            {/if}
                          </div>
                          <div class="muted mt-0.5 flex flex-wrap items-center gap-x-1.5 text-[11px]">
                            <span>{formatPikpakEntrySize(node)}</span>
                            {#if node.kind === 'drive#folder'}
                              {#if node.counts.complete > 0}
                                <span class="text-emerald-700 dark:text-emerald-300">· {node.counts.complete} selesai</span>
                              {/if}
                              {#if node.counts.failed > 0}
                                <span class="text-rose-700 dark:text-rose-300">· {node.counts.failed} gagal</span>
                              {/if}
                            {:else if node.worker}
                              <span>· {node.worker}</span>
                            {/if}
                          </div>
                          {#if node.error_message}
                            <details class="mt-1 text-[11px] text-rose-700 dark:text-rose-300">
                              <summary class="cursor-pointer font-semibold">Lihat error</summary>
                              <p class="mt-0.5 break-words font-mono">{node.error_message}</p>
                            </details>
                          {/if}
                        </div>
                        <button
                          type="button"
                          class="button shrink-0 px-2.5 py-1 text-xs"
                          aria-label={`Unduh ${node.name}`}
                          onclick={() => openDownloadDialogForNodes([node])}
                        >
                          <Import size={13} /> {detail.provider === 'pikpak' ? 'Import & Unduh' : 'Unduh'}
                        </button>
                      </li>
                    {/each}
                  </ul>
                {/if}

                <ExplorerSelectionBar
                  summary={selection.selectionSummary}
                  testId="saved-share-sticky-bar"
                  onclear={selection.clearSelection}
                >
                  {#snippet actions()}
                    <button
                      type="button"
                      class="button primary px-2.5 py-1 text-xs"
                      onclick={() => openDownloadDialogForNodes(selectedNodes)}
                    >
                      <Import size={13} /> {detail?.provider === 'pikpak' ? 'Import & Unduh' : 'Unduh'} terpilih ({selectedNodes.length})
                    </button>
                  {/snippet}
                </ExplorerSelectionBar>
              {/if}
            </div>
          {/if}
        </article>
      {/each}
    </div>
  {/if}
</section>

{#if detail}
  <PikpakWorkerDownloadModal
    open={downloadModalOpen}
    title={`Unduh ${providerLabel(detail.provider)} ke Worker`}
    confirmLabel="Mulai Unduh ke Worker"
    summaryText={downloadSummaryText}
    provider={modalProvider}
    {workers}
    defaultWorker={detail.last_worker}
    defaultDirectory={detail.last_directory}
    submitting={downloadSubmitting}
    error={downloadError}
    onclose={closeDownloadDialog}
    onconfirm={confirmDownload}
  />
{/if}
