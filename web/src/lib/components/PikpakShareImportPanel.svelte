<script lang="ts">
  import {
    ChevronLeft,
    ChevronRight,
    FileText,
    Folder,
    Import,
    Link2,
    Lock,
    RefreshCw,
  } from '@lucide/svelte';
  import { api, post } from '$lib/api';
  import PikpakWorkerDownloadModal from '$lib/components/PikpakWorkerDownloadModal.svelte';
  import TeraBoxSessionManager from '$lib/components/TeraBoxSessionManager.svelte';
  import {
    applyPikpakRangeSelection,
    canPikpakManage,
    filterAndSortPikpakEntries,
    formatPikpakEntrySize,
    formatPikpakSelectionSize,
    paginatePikpakEntries,
    type Crumb,
    type DriveEntry,
    type SizeFilter,
    type SortMode,
  } from '$lib/pikpak-explorer-utils';

  const PAGE_SIZE = 10;

  type AccountSummary = {
    id: string;
    label: string;
    status: string;
    scope?: string[];
  };

  type WorkerSummary = {
    name: string;
    enabled?: boolean;
  };

  type QueuedShareImport = {
    provider?: 'pikpak' | 'terabox';
    job_id?: string;
    batch_id?: string;
    worker: string;
    directory: string;
    count: number;
  };

  type ShareInspectResponse = {
    provider?: 'pikpak' | 'terabox';
    share_id: string;
    url: string;
    title: string;
    owner: string;
    status: string;
    status_text: string;
    needs_pass_code: boolean;
    file_count: number;
    parent_id: string;
    pass_code_token: string;
    items: DriveEntry[];
  };

  let {
    activeAccount = null,
    workers = [],
    onqueued,
    onviewdownloads,
  }: {
    activeAccount?: AccountSummary | null;
    workers?: WorkerSummary[];
    onqueued?: (result: QueuedShareImport) => void;
    onviewdownloads?: (worker: string) => void;
  } = $props();

  let shareUrlInput = $state('');
  let shareProvider = $state<'pikpak' | 'terabox'>('pikpak');
  let passCodeInput = $state('');
  let showUrlForm = $state(true);
  let loadingShare = $state(false);
  let shareError = $state('');
  let lastQueuedImport = $state<QueuedShareImport | null>(null);

  let loadedUrl = $state('');
  let shareId = $state('');
  let shareTitle = $state('');
  let shareOwner = $state('');
  let shareFileCount = $state(0);
  let passCodeToken = $state('');
  let needsPassCode = $state(false);
  let passCodeHint = $state('');

  let breadcrumbs = $state<Crumb[]>([{ id: '', name: 'Root Share' }]);
  let entries = $state<DriveEntry[]>([]);
  let importedFileIds = $state<string[]>([]);
  let importedNames = $state<string[]>([]);
  let folderChildrenById = $state<Record<string, { id: string; name: string }[]>>({});
  let selectedIds = $state<string[]>([]);
  let lastAnchorId = $state<string | null>(null);
  let filterText = $state('');
  let sizeFilter = $state<SizeFilter>('all');
  let sortMode = $state<SortMode>('name_asc');
  let currentPage = $state(1);
  let jumpPageInput = $state<string | number>(1);
  let reqSeq = 0;

  // Pointer drag block-select state (non-rendered refs use plain let)
  let dragging = $state(false);
  let dragAnchorId: string | null = null;
  let dragSelectState = true;
  let dragBaseSelectedIds: string[] = [];

  // Import -> Worker download modal state
  let importDialogOpen = $state(false);
  let importTargets = $state<DriveEntry[]>([]);
  let importSubmitting = $state(false);
  let importError = $state('');

  let isShareOpen = $derived(Boolean(shareId && !needsPassCode));
  let hasManageAccess = $derived(
    Boolean(activeAccount && activeAccount.status === 'valid' && canPikpakManage(activeAccount.scope))
  );
  let canImportSelection = $derived(shareProvider === 'terabox' || hasManageAccess);
  let importDisabledReason = $derived.by(() => {
    if (shareProvider === 'terabox') return '';
    if (!activeAccount) return 'Pilih akun PikPak aktif terlebih dahulu untuk mengimpor & mengunduh.';
    if (activeAccount.status !== 'valid') return 'Akun PikPak aktif memerlukan token baru.';
    if (!canPikpakManage(activeAccount.scope)) {
      return 'Token akun aktif membutuhkan izin files:manage karena item hasil impor akan otomatis dihapus ke Trash PikPak setelah selesai diunduh ke worker.';
    }
    return '';
  });

  let currentShareFolder = $derived(
    breadcrumbs[breadcrumbs.length - 1] ?? { id: '', name: 'Root Share' }
  );
  let visibleEntries = $derived(
    filterAndSortPikpakEntries(entries, filterText, sizeFilter, sortMode)
  );
  let visibleEntryIds = $derived(visibleEntries.map((item) => item.id));
  let pagination = $derived(paginatePikpakEntries(visibleEntries, currentPage, PAGE_SIZE));
  let pageEntries = $derived(pagination.items);

  let selectedIdSet = $derived(new Set(selectedIds));
  let selectedEntries = $derived(entries.filter((item) => selectedIdSet.has(item.id)));
  let selectedSizeLabel = $derived(formatPikpakSelectionSize(selectedEntries));
  let importSubtitle = $derived.by(() => {
    if (!importTargets.length) return '';
    const prefix =
      importTargets.length === 1
        ? `Item: ${importTargets[0].name}`
        : `${importTargets.length} item dipilih`;
    const sizeLabel = formatPikpakSelectionSize(importTargets);
    const suffix = shareProvider === 'terabox' ? ' · TeraBox' : ` · akun ${activeAccount?.label || ''}`;
    return `${prefix}${sizeLabel ? ` (${sizeLabel})` : ''}${suffix}`;
  });
  let allPageSelected = $derived(
    pageEntries.length > 0 && pageEntries.every((item) => selectedIdSet.has(item.id))
  );
  let allVisibleSelected = $derived(
    visibleEntries.length > 0 && visibleEntries.every((item) => selectedIdSet.has(item.id))
  );

  function clearSelection() {
    selectedIds = [];
    lastAnchorId = null;
  }

  function handleCheckboxClick(id: string, event: MouseEvent) {
    const nextSelected = !selectedIdSet.has(id);
    if (event.shiftKey && lastAnchorId) {
      selectedIds = applyPikpakRangeSelection(
        selectedIds,
        visibleEntryIds,
        lastAnchorId,
        id,
        nextSelected
      );
    } else {
      selectedIds = nextSelected
        ? [...selectedIds, id]
        : selectedIds.filter((item) => item !== id);
    }
    lastAnchorId = id;
  }

  function handleRowPointerDown(id: string, event: PointerEvent) {
    if (event.pointerType === 'touch' || event.isPrimary === false) return;
    if (typeof event.button === 'number' && event.button !== 0) return;
    if (
      event.target instanceof Element &&
      event.target.closest('button, input, a, select, textarea')
    ) {
      return;
    }

    const nextSelected = !selectedIdSet.has(id);
    if (event.shiftKey && lastAnchorId) {
      event.preventDefault();
      selectedIds = applyPikpakRangeSelection(
        selectedIds,
        visibleEntryIds,
        lastAnchorId,
        id,
        nextSelected
      );
      lastAnchorId = id;
      return;
    }

    event.preventDefault();
    dragging = true;
    dragAnchorId = id;
    dragBaseSelectedIds = [...selectedIds];
    dragSelectState = nextSelected;
    selectedIds = applyPikpakRangeSelection(
      dragBaseSelectedIds,
      visibleEntryIds,
      id,
      id,
      dragSelectState
    );
    lastAnchorId = id;
  }

  function handleRowPointerEnter(id: string) {
    if (!dragging || !dragAnchorId) return;
    selectedIds = applyPikpakRangeSelection(
      dragBaseSelectedIds,
      visibleEntryIds,
      dragAnchorId,
      id,
      dragSelectState
    );
    lastAnchorId = id;
  }

  function stopDragSelect() {
    if (!dragging) return;
    dragging = false;
    dragAnchorId = null;
    dragBaseSelectedIds = [];
  }

  function toggleSelectCurrentPage() {
    const pageIds = pageEntries.map((item) => item.id);
    if (allPageSelected) {
      const pageSet = new Set(pageIds);
      selectedIds = selectedIds.filter((id) => !pageSet.has(id));
      return;
    }
    selectedIds = [...new Set([...selectedIds, ...pageIds])];
  }

  function toggleSelectAllVisible() {
    if (allVisibleSelected) {
      const visibleSet = new Set(visibleEntryIds);
      selectedIds = selectedIds.filter((id) => !visibleSet.has(id));
      return;
    }
    selectedIds = [...new Set([...selectedIds, ...visibleEntryIds])];
  }

  function normalizeStringList(values: unknown): string[] {
    return Array.isArray(values)
      ? values.map((item: unknown) => String(item || '').trim()).filter(Boolean)
      : [];
  }

  function resetShareBadgeState() {
    folderChildrenById = {};
    importedFileIds = [];
    importedNames = [];
  }

  async function fetchShareFolder(
    url: string,
    parentId: string,
    options?: { resetBreadcrumbs?: boolean; passCode?: string; token?: string }
  ) {
    const cleanUrl = url.trim();
    if (!cleanUrl) return;
    const seq = ++reqSeq;
    loadingShare = true;
    shareError = '';
    selectedIds = [];
    lastAnchorId = null;
    resetPage();
    if (options?.resetBreadcrumbs) {
      resetShareBadgeState();
    }
    try {
      const res = await post<ShareInspectResponse>('/pikpak/shares/inspect', {
        url: cleanUrl,
        pass_code: options?.passCode ?? passCodeInput.trim(),
        parent_id: parentId,
        pass_code_token: options?.token ?? passCodeToken,
      });
      if (seq !== reqSeq) return;
      loadedUrl = res.url || cleanUrl;
      shareProvider = res.provider || 'pikpak';
      shareId = res.share_id;
      if (!parentId) {
        shareTitle = res.title || res.share_id;
        shareOwner = res.owner || '';
        shareFileCount = Number(res.file_count || 0);
      }
      if (res.pass_code_token) {
        passCodeToken = res.pass_code_token;
      }
      needsPassCode = Boolean(res.needs_pass_code);
      if (needsPassCode) {
        showUrlForm = true;
        passCodeHint =
          res.status === 'PASS_CODE_ERROR'
            ? 'Kode ekstraksi salah. Periksa kembali lalu coba lagi.'
            : 'Link share ini dilindungi kode ekstraksi. Masukkan kode ekstraksi untuk membuka isinya.';
        entries = [];
        return;
      }
      passCodeHint = '';
      showUrlForm = false;
      if (options?.resetBreadcrumbs) {
        breadcrumbs = [{ id: '', name: res.title || 'Root Share' }];
      }
      entries = res.items || [];
      const currentParentKey = parentId || '__root__';
      folderChildrenById = {
        ...folderChildrenById,
        [currentParentKey]: entries
          .filter((item) => Boolean(item.id))
          .map((item) => ({ id: item.id, name: String(item.name || '').trim() }))
      };
      if (res.share_id && shareProvider === 'pikpak') {
        await refreshImportStatus(res.share_id, seq);
      }
    } catch (cause) {
      if (seq !== reqSeq) return;
      if (
        cause &&
        typeof cause === 'object' &&
        'code' in cause &&
        cause.code === 'TERABOX_SESSION_INVALID'
      ) {
        window.dispatchEvent(new Event('tme3:terabox-session-invalid'));
      }
      shareError =
        cause instanceof Error ? cause.message : 'Isi link share PikPak tidak dapat dimuat.';
      if (options?.resetBreadcrumbs) {
        entries = [];
      }
    } finally {
      if (seq === reqSeq) loadingShare = false;
    }
  }

  async function refreshImportStatus(targetShareId: string, expectedSeq: number) {
    const cleanId = targetShareId.trim();
    if (!cleanId) return;
    try {
      const res = await api<{
        share_id?: string;
        imported_file_ids?: string[];
        imported_names?: string[];
      }>(
        `/pikpak/shares/${encodeURIComponent(cleanId)}/import-status`
      );
      if (expectedSeq !== reqSeq) return;
      importedFileIds = normalizeStringList(res.imported_file_ids);
      importedNames = normalizeStringList(res.imported_names);
    } catch {
      // Ignore status fetch failures so share browsing remains usable
    }
  }

  let importBadgeById = $derived.by(() => {
    const map: Record<string, 'imported' | 'partial'> = {};
    const isImported = (id: string, name: string) =>
      importedFileIds.includes(id) || (Boolean(name) && importedNames.includes(name));
    const singleRootWrapperFolder =
      breadcrumbs.length === 1 &&
      entries.length === 1 &&
      entries[0].kind === 'drive#folder';
    const hasNonRootImports =
      (importedFileIds.length > 0 || importedNames.length > 0) &&
      (importedFileIds.some((id) => !entries.some((item) => item.id === id)) ||
        importedNames.some((name) => !entries.some((item) => String(item.name || '').trim() === name)));

    for (const entry of entries) {
      const entryName = String(entry.name || '').trim();
      if (isImported(entry.id, entryName)) {
        map[entry.id] = 'imported';
      } else if (entry.kind === 'drive#folder') {
        const children = folderChildrenById[entry.id];
        if (children && children.length > 0) {
          const importedCount = children.filter((child) => isImported(child.id, child.name)).length;
          if (importedCount === children.length) {
            map[entry.id] = 'imported';
          } else if (importedCount > 0) {
            map[entry.id] = 'partial';
          }
        } else if (children === undefined && singleRootWrapperFolder && hasNonRootImports) {
          map[entry.id] = 'partial';
        }
      }
    }
    return map;
  });

  async function submitShareInspect() {
    lastQueuedImport = null;
    filterText = '';
    sizeFilter = 'all';
    resetPage();
    passCodeToken = '';
    if (!passCodeInput.trim()) {
      try {
        const parsed = new URL(shareUrlInput.trim());
        passCodeInput = parsed.searchParams.get('pwd') || parsed.searchParams.get('pass_code') || '';
      } catch {
        // The Gateway returns the provider-specific invalid-link message.
      }
    }
    await fetchShareFolder(shareUrlInput, '', {
      resetBreadcrumbs: true,
      passCode: passCodeInput.trim(),
      token: '',
    });
  }

  async function openShareFolder(folder: DriveEntry) {
    if (!loadedUrl) return;
    const parentId = shareProvider === 'terabox' ? folder.path || folder.id : folder.id;
    breadcrumbs = [...breadcrumbs, { id: parentId, name: folder.name }];
    filterText = '';
    resetPage();
    await fetchShareFolder(loadedUrl, parentId);
  }

  async function jumpBreadcrumb(index: number) {
    if (!loadedUrl) return;
    breadcrumbs = breadcrumbs.slice(0, index + 1);
    filterText = '';
    resetPage();
    const target = breadcrumbs[breadcrumbs.length - 1];
    await fetchShareFolder(loadedUrl, target?.id ?? '');
  }

  function setPage(nextPage: number) {
    const max = Math.max(1, pagination.totalPages);
    const parsed = Number.isFinite(nextPage) ? Math.trunc(nextPage) : 1;
    const clamped = Math.min(max, Math.max(1, parsed));
    currentPage = clamped;
    jumpPageInput = clamped;
  }

  function resetPage() {
    currentPage = 1;
    jumpPageInput = 1;
  }

  function handleJumpPageSubmit(event: SubmitEvent) {
    event.preventDefault();
    const parsed = Number.parseInt(String(jumpPageInput ?? '').trim(), 10);
    setPage(Number.isNaN(parsed) ? 1 : parsed);
  }

  function openImportDialog(items: DriveEntry[]) {
    if (!items.length || !canImportSelection) return;
    importTargets = items;
    importError = '';
    importDialogOpen = true;
  }

  function closeImportDialog() {
    if (importSubmitting) return;
    importDialogOpen = false;
    importTargets = [];
    importError = '';
  }

  async function confirmImport(target: { worker: string; directory: string }) {
    if ((shareProvider === 'pikpak' && !activeAccount) || !shareId || !importTargets.length || importSubmitting) return;
    importSubmitting = true;
    importError = '';
    shareError = '';
    lastQueuedImport = null;
    try {
      const res = shareProvider === 'terabox'
        ? await post<QueuedShareImport>('/pikpak/shares/terabox/downloads', {
            share_id: shareId,
            share_url: loadedUrl || shareUrlInput.trim(),
            pass_code: passCodeInput.trim(),
            selections: importTargets.map((item) => ({
              id: item.id,
              kind: item.kind,
              name: item.name,
              size: item.size || 0,
              path: item.path || '',
            })),
            worker: target.worker,
            directory: target.directory,
          })
        : await post<QueuedShareImport>(
            `/pikpak/accounts/${encodeURIComponent(activeAccount!.id)}/shares/import`,
            {
              share_id: shareId,
              pass_code_token: passCodeToken,
              file_ids: importTargets.map((item) => item.id),
              selected_names: importTargets.map((item) => item.name),
              worker: target.worker,
              directory: target.directory,
            }
          );
      const queuedInfo: QueuedShareImport = {
        provider: shareProvider,
        job_id: res.job_id,
        batch_id: res.batch_id,
        worker: res.worker || target.worker,
        directory: res.directory || target.directory,
        count: Number(res.count || importTargets.length),
      };
      lastQueuedImport = queuedInfo;
      importDialogOpen = false;
      importTargets = [];
      clearSelection();
      onqueued?.(queuedInfo);
    } catch (cause) {
      importError =
        cause instanceof Error ? cause.message : 'Gagal mengunduh item dari link share.';
    } finally {
      importSubmitting = false;
    }
  }
</script>

<svelte:window onpointerup={stopDragSelect} onpointercancel={stopDragSelect} onblur={stopDragSelect} />

<section
  class="space-y-3 rounded-2xl border border-[var(--line)] bg-[var(--panel-strong)] p-3.5 sm:p-4"
>
  <TeraBoxSessionManager />

  {#if isShareOpen}
    <div class="flex flex-wrap items-center justify-between gap-2">
      <div class="min-w-0 flex-1">
        <div class="flex min-w-0 items-center gap-2">
          <h2 class="truncate text-base font-extrabold" title={shareTitle || shareId}>
            {shareTitle || shareId}
          </h2>
          <span class="muted shrink-0 text-[11px]">
            <code>{shareId}</code>
            {#if shareFileCount > 0}
              · {shareFileCount} item
            {/if}
          </span>
        </div>
        {#if shareOwner}
          <p class="muted truncate text-[11px]">oleh {shareOwner}</p>
        {/if}
      </div>
      <button
        type="button"
        class="button shrink-0 px-2.5 py-1 text-xs"
        aria-expanded={showUrlForm}
        onclick={() => {
          showUrlForm = !showUrlForm;
        }}
      >
        <Link2 size={13} />
        {showUrlForm ? 'Tutup form' : 'Ganti link'}
      </button>
    </div>
  {:else}
    <div>
      <h2 class="text-lg font-extrabold">Import dari Link Share</h2>
      <p class="muted mt-1 text-xs">
        Tempel tautan berbagi PikPak atau TeraBox untuk menjelajahi isi folder dan memilih item.
        Tautan TeraBox memerlukan sesi TeraBox yang tersimpan di atas.
      </p>
    </div>
  {/if}

  {#if !isShareOpen || showUrlForm}
    <form
      class="grid gap-2.5 rounded-xl border border-[var(--line)] bg-[var(--panel)]/60 p-3 sm:grid-cols-[1fr_10rem_auto]"
      onsubmit={(event) => {
        event.preventDefault();
        void submitShareInspect();
      }}
    >
      <div class="min-w-0">
        <label class="block text-xs font-bold" for="pikpak-share-url">Link Share PikPak atau TeraBox</label>
        <input
          id="pikpak-share-url"
          class="field mt-1 text-sm"
          type="url"
          placeholder="https://mypikpak.com/s/... atau https://terabox.com/s/..."
          bind:value={shareUrlInput}
          disabled={loadingShare}
          required
        />
      </div>
      <div>
        <label class="block text-xs font-bold" for="pikpak-share-passcode">
          Kode ekstraksi (opsional)
        </label>
        <input
          id="pikpak-share-passcode"
          class="field mt-1 text-sm"
          type="text"
          placeholder="Kosongkan jika publik"
          maxlength="128"
          bind:value={passCodeInput}
          disabled={loadingShare}
        />
      </div>
      <div class="flex items-end">
        <button
          type="submit"
          class="button primary w-full sm:w-auto"
          disabled={loadingShare || !shareUrlInput.trim()}
        >
          <Link2 size={15} />
          {loadingShare ? 'Memuat…' : 'Buka Link Share'}
        </button>
      </div>
    </form>
  {/if}

  {#if importDisabledReason && shareProvider === 'pikpak'}
    <p class="rounded-xl bg-amber-50 p-2.5 text-xs text-amber-900 dark:bg-amber-950/60 dark:text-amber-200">
      {importDisabledReason} Anda tetap dapat menelusuri isi link share, namun tombol Import &amp;
      Unduh dinonaktifkan hingga akun memiliki izin <code>files:manage</code>.
    </p>
  {/if}

  {#if shareError}
    <p
      role="alert"
      class="rounded-xl bg-rose-50 p-2.5 text-sm text-rose-800 dark:bg-rose-950 dark:text-rose-200"
    >
      {shareError}
    </p>
  {/if}

  {#if lastQueuedImport}
    <div
      role="status"
      class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-emerald-300 bg-emerald-50 p-2.5 text-sm text-emerald-900 dark:border-emerald-800 dark:bg-emerald-950/70 dark:text-emerald-200"
    >
      <span>
        {#if lastQueuedImport.provider === 'terabox'}
          Antrean unduhan TeraBox <b>{lastQueuedImport.count} item</b> dikirim ke worker
          <b>{lastQueuedImport.worker}</b> → <code class="font-mono">{lastQueuedImport.directory}</code>.
        {:else}
          Antrean impor &amp; unduhan <b>{lastQueuedImport.count} item</b> dikirim ke worker
          <b>{lastQueuedImport.worker}</b> → <code class="font-mono">{lastQueuedImport.directory}</code>.
          Setelah unduhan selesai, file di folder staging PikPak otomatis dipindahkan ke Trash.
        {/if}
      </span>
      {#if onviewdownloads}
        <button
          type="button"
          class="button secondary shrink-0 px-2.5 py-1 text-xs"
          onclick={() => lastQueuedImport && onviewdownloads?.(lastQueuedImport.worker)}
        >
          Lihat Unduhan Worker
        </button>
      {/if}
    </div>
  {/if}

  {#if needsPassCode}
    <div
      role="alert"
      class="flex items-start gap-2 rounded-xl border border-amber-300 bg-amber-50 p-3 text-sm text-amber-900 dark:border-amber-800 dark:bg-amber-950/50 dark:text-amber-200"
    >
      <Lock size={16} class="mt-0.5 shrink-0" />
      <span>{passCodeHint}</span>
    </div>
  {/if}

  {#if isShareOpen}
    <div class="space-y-2.5 border-t border-[var(--line)] pt-3">
      <div class="flex flex-wrap items-center gap-2">
        <input
          class="field !w-auto min-w-[150px] flex-1 text-xs"
          aria-label="Cari nama di folder share"
          placeholder="Cari nama di folder share..."
          bind:value={filterText}
          oninput={resetPage}
        />
        <select
          class="field !w-32 text-xs"
          aria-label="Filter ukuran share"
          bind:value={sizeFilter}
          onchange={resetPage}
        >
          <option value="all">Semua ukuran</option>
          <option value="small">&lt; 100 MiB</option>
          <option value="medium">100 MiB – 1 GiB</option>
          <option value="large">&gt; 1 GiB</option>
        </select>
        <select
          class="field !w-36 text-xs"
          aria-label="Urutkan share"
          bind:value={sortMode}
          onchange={resetPage}
        >
          <option value="name_asc">Nama A–Z</option>
          <option value="name_desc">Nama Z–A</option>
          <option value="size_desc">Ukuran terbesar</option>
          <option value="size_asc">Ukuran terkecil</option>
          <option value="modified_desc">Terbaru</option>
          <option value="modified_asc">Terlama</option>
        </select>
        <button
          type="button"
          class="button shrink-0 px-2.5 py-1.5 text-xs"
          aria-label="Muat ulang folder share"
          disabled={loadingShare}
          onclick={() => void fetchShareFolder(loadedUrl, currentShareFolder.id)}
        >
          <RefreshCw size={13} /> Muat ulang
        </button>
      </div>

      <nav aria-label="Breadcrumb Link Share" class="flex flex-wrap items-center gap-1 text-xs">
        {#each breadcrumbs as crumb, index (crumb.id || 'share-root')}
          {#if index > 0}<span class="muted">/</span>{/if}
          <button
            type="button"
            class="rounded px-1.5 py-0.5 font-semibold hover:bg-[var(--panel)] {index ===
            breadcrumbs.length - 1
              ? 'text-[var(--ink)]'
              : 'muted'}"
            onclick={() => void jumpBreadcrumb(index)}
          >
            {crumb.name}
          </button>
        {/each}
      </nav>

      {#if loadingShare}
        <p class="muted py-4 text-sm">Memuat isi link share…</p>
      {:else if !visibleEntries.length}
        <p class="muted py-4 text-sm">
          {filterText.trim() || sizeFilter !== 'all'
            ? 'Tidak ada item share yang cocok dengan pencarian/filter.'
            : 'Folder share ini kosong.'}
        </p>
      {:else}
        <div
          data-testid="pikpak-share-pagination"
          class="flex flex-wrap items-center justify-between gap-2 pt-1 text-xs"
        >
          <span class="muted">
            Menampilkan {pagination.startIndex}–{pagination.endIndex} dari {pagination.totalItems}
          </span>
          <div class="flex flex-wrap items-center gap-1.5">
            <button
              type="button"
              class="button px-2 py-1 text-xs"
              disabled={pagination.page <= 1}
              onclick={() => setPage(pagination.page - 1)}
            >
              <ChevronLeft size={13} /> Sebelumnya
            </button>
            <span class="px-1.5 font-semibold">
              Hal. {pagination.page} / {pagination.totalPages}
            </span>
            <button
              type="button"
              class="button px-2 py-1 text-xs"
              disabled={pagination.page >= pagination.totalPages}
              onclick={() => setPage(pagination.page + 1)}
            >
              Berikutnya <ChevronRight size={13} />
            </button>
            <form class="flex items-center gap-1" novalidate onsubmit={handleJumpPageSubmit}>
              <input
                type="number"
                min="1"
                max={pagination.totalPages}
                class="field !w-16 px-2 py-1 text-center text-xs"
                aria-label="Lompat ke halaman"
                bind:value={jumpPageInput}
              />
              <button type="submit" class="button secondary px-2 py-1 text-xs">
                Lompat
              </button>
            </form>
          </div>
        </div>

        <div class="flex flex-wrap items-center justify-between gap-2 text-xs">
          <div class="flex flex-wrap items-center gap-1.5">
            <button
              type="button"
              class="button px-2 py-1 text-xs {allPageSelected ? '' : 'secondary'}"
              aria-pressed={allPageSelected}
              onclick={toggleSelectCurrentPage}
            >
              Pilih halaman ini ({pageEntries.length})
            </button>
            <button
              type="button"
              class="button px-2 py-1 text-xs {allVisibleSelected ? '' : 'secondary'}"
              aria-pressed={allVisibleSelected}
              onclick={toggleSelectAllVisible}
            >
              Pilih semua hasil ({visibleEntries.length})
            </button>
          </div>
          <span class="muted text-[11px]">Shift+Klik atau seret baris untuk block select</span>
        </div>

        <ul
          data-testid="pikpak-share-list"
          class="divide-y divide-[var(--line)] overflow-hidden rounded-xl border border-[var(--line)]"
          class:select-none={dragging}
        >
          {#each pageEntries as entry (entry.id)}
            {@const isSelected = selectedIdSet.has(entry.id)}
            <li
              class="flex items-center gap-2.5 px-2.5 py-2 transition-colors {isSelected
                ? 'bg-sky-50/75 dark:bg-sky-950/35'
                : 'hover:bg-[var(--panel)]'}"
              data-testid="pikpak-share-row"
              data-selected={isSelected ? 'true' : 'false'}
              onpointerdown={(event) => handleRowPointerDown(entry.id, event)}
              onpointerenter={() => handleRowPointerEnter(entry.id)}
            >
              <input
                type="checkbox"
                class="shrink-0 cursor-pointer"
                aria-label="Pilih share {entry.name}"
                checked={isSelected}
                onclick={(event) => handleCheckboxClick(entry.id, event)}
              />
              <div class="min-w-0 flex-1">
                <div class="flex min-w-0 items-center gap-1.5 text-sm">
                  {#if entry.kind === 'drive#folder'}
                    <button
                      type="button"
                      class="inline-flex min-w-0 max-w-full items-center gap-1.5 font-semibold hover:underline"
                      aria-label="Buka folder share {entry.name}"
                      onclick={() => void openShareFolder(entry)}
                    >
                      <Folder size={15} class="shrink-0 text-amber-600 dark:text-amber-400" />
                      <span
                        class="truncate"
                        data-testid="pikpak-share-entry-name"
                        title={entry.name}
                      >
                        {entry.name}
                      </span>
                    </button>
                  {:else}
                    <FileText size={15} class="muted shrink-0" />
                    <span
                      class="truncate"
                      data-testid="pikpak-share-entry-name"
                      title={entry.name}
                    >
                      {entry.name}
                    </span>
                  {/if}
                  {#if importBadgeById[entry.id] === 'imported'}
                    <span class="badge done shrink-0 text-[10px]">Sudah di-import</span>
                  {:else if importBadgeById[entry.id] === 'partial'}
                    <span class="badge queued shrink-0 text-[10px]">Partial</span>
                  {/if}
                </div>
                <div class="muted mt-0.5 flex flex-wrap items-center gap-x-1.5 text-[11px]">
                  <span>{formatPikpakEntrySize(entry)}</span>
                  {#if entry.modified_time}
                    <span>· {new Date(entry.modified_time).toLocaleString()}</span>
                  {/if}
                </div>
              </div>
              <button
                type="button"
                class="button shrink-0 px-2.5 py-1 text-xs"
                aria-label={shareProvider === 'terabox' ? `Unduh ${entry.name} dari TeraBox` : `Import & Unduh ${entry.name}`}
                disabled={!canImportSelection}
                title={importDisabledReason || `Unduh ${entry.name} ke Worker`}
                onclick={() => openImportDialog([entry])}
              >
                <Import size={13} /> {shareProvider === 'terabox' ? 'Unduh' : 'Import & Unduh'}
              </button>
            </li>
          {/each}
        </ul>
      {/if}

      {#if selectedEntries.length > 0}
        <div
          data-testid="pikpak-share-sticky-bar"
          class="sticky bottom-2 z-20 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-sky-300 bg-sky-50/95 px-3 py-2 text-xs shadow-md backdrop-blur dark:border-sky-800 dark:bg-sky-950/95"
        >
          <span class="font-bold">
            {selectedEntries.length} item dipilih{selectedSizeLabel
              ? ` · ${selectedSizeLabel}`
              : ''}
          </span>
          <div class="flex flex-wrap items-center gap-1.5">
            <button
              type="button"
              class="button primary px-2.5 py-1 text-xs"
              disabled={!canImportSelection}
              title={importDisabledReason || 'Unduh item terpilih ke Worker'}
              onclick={() => openImportDialog(selectedEntries)}
            >
              <Import size={13} /> {shareProvider === 'terabox' ? 'Unduh' : 'Import & Unduh'} terpilih ({selectedEntries.length})
            </button>
            <button
              type="button"
              class="button px-2.5 py-1 text-xs"
              onclick={clearSelection}
            >
              Bersihkan
            </button>
          </div>
        </div>
      {/if}
    </div>
  {/if}
</section>

{#if (activeAccount && shareProvider === 'pikpak') || shareProvider === 'terabox'}
  <PikpakWorkerDownloadModal
    open={importDialogOpen}
    title={shareProvider === 'terabox' ? 'Unduh TeraBox ke Worker' : 'Import & Unduh ke Worker'}
    confirmLabel="Import & Unduh ke Worker"
    summaryText={importSubtitle}
    provider={shareProvider}
    {workers}
    submitting={importSubmitting}
    error={importError}
    onclose={closeImportDialog}
    onconfirm={confirmImport}
  />
{/if}
