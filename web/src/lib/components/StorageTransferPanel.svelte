<script lang="ts">
  import { onMount } from 'svelte';
  import { api, post } from '$lib/api';
  import ExplorerPagination from '$lib/components/ExplorerPagination.svelte';
  import ExplorerSelectionBar from '$lib/components/ExplorerSelectionBar.svelte';
  import ExplorerSelectionToolbar from '$lib/components/ExplorerSelectionToolbar.svelte';
  import type { ExplorerSizeFilter, ExplorerSortMode } from '$lib/explorer-selection';
  import { createExplorerSelection } from '$lib/explorer-selection.svelte';
  import { rcloneTypeLabel } from '$lib/rclone-utils';
  import {
    formatTransferEntrySize,
    resolveTransferItemSize,
    transferItemToExplorerEntry,
    type TransferBrowserItem,
    type TransferEndpointKind,
  } from '$lib/storage-transfer-utils';
  import { ArrowLeft, ArrowRight, ArrowUp, File, Folder, Plus, RefreshCw, Send, Trash2 } from '@lucide/svelte';

  let {
    embedded = false,
    onJobSubmitted,
  }: {
    embedded?: boolean;
    onJobSubmitted?: (info?: { message?: string }) => void;
  } = $props();

  let wizardStep = $state<1 | 2>(1);

  const SOURCE_PAGE_SIZE = 10;
  const SOURCE_PAGE_SIZE_OPTIONS = [10, 25, 50, 100];
  const REMOTE_FETCH_LIMIT = 200;
  const MAX_FETCH_PAGES = 100;

  type EndpointKind = TransferEndpointKind;
  type RcloneRemote = { name: string; type: string };
  type BrowserItem = TransferBrowserItem;
  type EndpointDescriptor =
    | { kind: 'rclone'; remote: string; path: string; provider?: string; label: string }
    | { kind: 'workspace'; worker: string; path: string; label: string }
    | { kind: 'telegram'; folder_id: number | null; folder_path: string; label: string };
  type RoutePreviewItem = {
    destination_id: string;
    destination: EndpointDescriptor;
    method: 'provider_side' | 'worker_relay';
    server_side_across_configs?: boolean;
    relay_worker: string;
    label: string;
    note: string;
  };
  type PreviewResponse = {
    mode: 'copy' | 'move' | 'sync';
    worker: string;
    worker_pinned: boolean;
    routes: RoutePreviewItem[];
  };

  let remotes = $state<RcloneRemote[]>([]);
  let workers = $state<string[]>([]);
  let defaultWorker = $state('');
  let telegramConfigured = $state(false);
  let endpointsLoading = $state(false);

  // Source Explorer state
  let srcKind = $state<EndpointKind>('rclone');
  let srcRemote = $state('');
  let srcWorker = $state('');
  let srcPath = $state('');
  let srcTelegramFolderId = $state<number | null>(null);
  let srcTelegramFolderPath = $state('');
  let srcItems = $state<BrowserItem[]>([]);
  let srcLoading = $state(false);
  let srcError = $state('');

  // Destination Explorer state
  let dstKind = $state<EndpointKind>('rclone');
  let dstRemote = $state('');
  let dstWorker = $state('');
  let dstPath = $state('');
  let dstTelegramFolderId = $state<number | null>(null);
  let dstTelegramFolderPath = $state('');
  let dstItems = $state<BrowserItem[]>([]);
  let dstLoading = $state(false);
  let dstError = $state('');
  let destinations = $state<EndpointDescriptor[]>([]);

  // Transfer Options & Route Preview state
  let mode = $state<'copy' | 'move' | 'sync'>('copy');
  let syncConfirmed = $state(false);
  let relayWorker = $state('');
  let preview = $state<PreviewResponse | null>(null);
  let previewLoading = $state(false);
  let previewError = $state('');
  let submitting = $state(false);
  let submitNotice = $state('');
  let submitError = $state('');

  const sourceExplorerEntries = $derived(
    srcItems.map((item) =>
      transferItemToExplorerEntry({
        ...item,
        selectable: isSourceItemSelectable(item),
      })
    )
  );
  const sourceSelection = createExplorerSelection<BrowserItem>(() => sourceExplorerEntries, {
    initialPageSize: SOURCE_PAGE_SIZE,
    initialSortMode: 'name_asc',
    canInteract: () => !srcLoading,
  });
  const sourcePageItems = $derived(sourceSelection.pageEntries.map((entry) => entry.raw!));
  const selectedSourceItems = $derived(sourceSelection.selectedEntries.map((entry) => entry.raw!));

  function isSourceItemSelectable(item: BrowserItem): boolean {
    return srcKind !== 'telegram' || !item.is_dir;
  }

  let lastSelectionSignature = '';
  $effect(() => {
    const signature = sourceSelection.selectedIds.join('\u0000');
    if (signature !== lastSelectionSignature) {
      lastSelectionSignature = signature;
      preview = null;
    }
  });

  const pinnedWorkspaceWorker = $derived.by(() => {
    if (srcKind === 'workspace' && srcWorker) return srcWorker;
    const wsDest = destinations.find((d) => d.kind === 'workspace');
    return wsDest && wsDest.kind === 'workspace' ? wsDest.worker : '';
  });

  function currentSourceEndpoint(): EndpointDescriptor | null {
    if (srcKind === 'rclone') {
      if (!srcRemote) return null;
      const remoteObj = remotes.find((r) => r.name === srcRemote);
      return {
        kind: 'rclone',
        remote: srcRemote,
        provider: remoteObj?.type || '',
        path: srcPath,
        label: srcPath ? `${srcRemote}:/${srcPath}` : `${srcRemote}:/`,
      };
    }
    if (srcKind === 'workspace') {
      if (!srcWorker) return null;
      const wsPath = srcPath || '/workspace';
      return { kind: 'workspace', worker: srcWorker, path: wsPath, label: `${srcWorker}:${wsPath}` };
    }
    return {
      kind: 'telegram',
      folder_id: srcTelegramFolderId,
      folder_path: srcTelegramFolderPath,
      label: srcTelegramFolderPath ? `Telegram:/${srcTelegramFolderPath}` : 'Telegram:/',
    };
  }

  function currentDestinationEndpoint(): EndpointDescriptor | null {
    if (dstKind === 'rclone') {
      if (!dstRemote) return null;
      const remoteObj = remotes.find((r) => r.name === dstRemote);
      return {
        kind: 'rclone',
        remote: dstRemote,
        provider: remoteObj?.type || '',
        path: dstPath,
        label: dstPath ? `${dstRemote}:/${dstPath}` : `${dstRemote}:/`,
      };
    }
    if (dstKind === 'workspace') {
      if (!dstWorker) return null;
      const wsPath = dstPath || '/workspace';
      return { kind: 'workspace', worker: dstWorker, path: wsPath, label: `${dstWorker}:${wsPath}` };
    }
    return {
      kind: 'telegram',
      folder_id: dstTelegramFolderId,
      folder_path: dstTelegramFolderPath,
      label: dstTelegramFolderPath ? `Telegram:/${dstTelegramFolderPath}` : 'Telegram:/',
    };
  }

  async function loadEndpoints() {
    endpointsLoading = true;
    try {
      const res = await api<{
        remotes?: RcloneRemote[];
        workers?: string[];
        default_worker?: string;
        telegram?: { configured?: boolean };
      }>('/storage/transfer/endpoints');
      remotes = Array.isArray(res.remotes) ? res.remotes : [];
      workers = Array.isArray(res.workers) ? res.workers : [];
      defaultWorker = res.default_worker || workers[0] || '';
      telegramConfigured = Boolean(res.telegram?.configured);
      if (!relayWorker) relayWorker = defaultWorker;
      if (!srcRemote && remotes.length) srcRemote = remotes[0].name;
      if (!dstRemote && remotes.length) dstRemote = remotes[Math.min(1, remotes.length - 1)].name;
      if (!srcWorker && workers.length) srcWorker = defaultWorker || workers[0];
      if (!dstWorker && workers.length) dstWorker = defaultWorker || workers[0];
      await Promise.all([loadSourcePane(), loadDestPane()]);
    } catch (cause) {
      previewError = cause instanceof Error ? cause.message : 'Gagal memuat daftar endpoint transfer.';
    } finally {
      endpointsLoading = false;
    }
  }

  async function fetchPaneItems(
    kind: EndpointKind,
    remote: string,
    workerName: string,
    path: string,
    tgFolderId: number | null,
    tgFolderPath: string,
  ): Promise<BrowserItem[]> {
    if (kind === 'rclone') {
      if (!remote) return [];
      const collected: BrowserItem[] = [];
      let offset = 0;
      for (let pageIdx = 0; pageIdx < MAX_FETCH_PAGES; pageIdx += 1) {
        const params = new URLSearchParams({
          remote,
          path,
          limit: String(REMOTE_FETCH_LIMIT),
          offset: String(offset),
        });
        if (workerName || defaultWorker) params.set('worker', workerName || defaultWorker);
        const res = await api<{
          items?: Record<string, any>[];
          total?: number;
          limit?: number;
        }>(`/storage/rclone/browser?${params.toString()}`);
        const batch = Array.isArray(res.items) ? res.items : [];
        for (let idx = 0; idx < batch.length; idx += 1) {
          const entry = batch[idx];
          const isDir = Boolean(entry.is_dir);
          const sizeMeta = resolveTransferItemSize(entry, isDir);
          collected.push({
            key: `rc:${entry.path}:${entry.id || ''}:${offset + idx}`,
            name: String(entry.name || entry.path || ''),
            path: String(entry.path || ''),
            is_dir: isDir,
            ...sizeMeta,
            modified_at: entry.updated_at ?? entry.modified_at ?? null,
          });
        }
        if (batch.length === 0) break;
        offset += batch.length;
        const total = typeof res.total === 'number' && Number.isFinite(res.total) ? res.total : null;
        if (total !== null) {
          if (offset >= total) break;
        } else {
          const effectiveLimit =
            typeof res.limit === 'number' && res.limit > 0 ? res.limit : REMOTE_FETCH_LIMIT;
          if (batch.length < effectiveLimit) break;
        }
      }
      return collected;
    }
    if (kind === 'workspace') {
      if (!workerName) return [];
      const targetPath = path || '/workspace';
      const params = new URLSearchParams({ worker: workerName, path: targetPath });
      const res = await api<{ items?: Record<string, any>[] }>(`/utility/tree?${params.toString()}`);
      return (res.items || []).map((entry, idx) => {
        const isDir = entry.kind === 'directory' || Boolean(entry.is_dir);
        const sizeMeta = resolveTransferItemSize(entry, isDir);
        return {
          key: `ws:${entry.path}:${idx}`,
          name: String(entry.name || ''),
          path: String(entry.path || ''),
          is_dir: isDir,
          ...sizeMeta,
          modified_at: entry.modified_at ?? entry.updated_at ?? null,
          file_count: typeof entry.files === 'number' ? entry.files : null,
          folder_count: typeof entry.directories === 'number' ? entry.directories : null,
        };
      });
    }
    // Telegram Storage: paginate through all folders and items in current folder
    const folderItems: BrowserItem[] = [];
    const fileItems: BrowserItem[] = [];
    const seenFolderIds = new Set<number>();
    const seenItemIds = new Set<number>();
    let offset = 0;
    for (let pageIdx = 0; pageIdx < MAX_FETCH_PAGES; pageIdx += 1) {
      const params = new URLSearchParams({
        scope: 'current',
        limit: String(REMOTE_FETCH_LIMIT),
        offset: String(offset),
      });
      if (tgFolderId !== null) params.set('folder_id', String(tgFolderId));
      const res = await api<{
        folders?: Record<string, any>[];
        items?: Record<string, any>[];
        total_folders?: number;
        total_items?: number;
      }>(`/storage/browser?${params.toString()}`);
      const batchFolders = Array.isArray(res.folders) ? res.folders : [];
      const batchItems = Array.isArray(res.items) ? res.items : [];

      for (let idx = 0; idx < batchFolders.length; idx += 1) {
        const f = batchFolders[idx];
        const folderId = Number(f.id);
        if (Number.isFinite(folderId) && seenFolderIds.has(folderId)) continue;
        if (Number.isFinite(folderId)) seenFolderIds.add(folderId);
        const sizeMeta = resolveTransferItemSize(f, true);
        folderItems.push({
          key: `tg:dir:${f.id}:${folderItems.length}`,
          name: String(f.name || ''),
          path: String(f.path || f.name || ''),
          is_dir: true,
          ...sizeMeta,
          modified_at: f.updated_at ?? null,
          folder_id: Number.isFinite(folderId) ? folderId : null,
          folder_path: String(f.path || f.name || ''),
          file_count: typeof f.file_count === 'number' ? f.file_count : null,
          folder_count: typeof f.folder_count === 'number' ? f.folder_count : null,
        });
      }

      for (let idx = 0; idx < batchItems.length; idx += 1) {
        const it = batchItems[idx];
        const itemId = Number(it.id);
        if (Number.isFinite(itemId) && seenItemIds.has(itemId)) continue;
        if (Number.isFinite(itemId)) seenItemIds.add(itemId);
        const sizeMeta = resolveTransferItemSize(it, false);
        const displayName = String(it.display_name || it.original_name || `item-${it.id}`);
        fileItems.push({
          key: `tg:file:${it.id}:${fileItems.length}`,
          name: displayName,
          path: tgFolderPath ? `${tgFolderPath}/${displayName}` : displayName,
          is_dir: false,
          ...sizeMeta,
          modified_at: it.updated_at ?? null,
          item_id: Number.isFinite(itemId) ? itemId : null,
          folder_id: it.folder_id ?? tgFolderId,
          folder_path: String(it.folder || tgFolderPath || ''),
          keywords: String(it.keywords || ''),
          message_id: it.channel_message_id != null && Number(it.channel_message_id) > 0 && Number.isFinite(Number(it.channel_message_id))
            ? Number(it.channel_message_id)
            : null,
        });
      }

      const step = Math.max(batchFolders.length, batchItems.length);
      if (step === 0) break;
      const totalFolders =
        typeof res.total_folders === 'number' && Number.isFinite(res.total_folders)
          ? res.total_folders
          : null;
      const totalItems =
        typeof res.total_items === 'number' && Number.isFinite(res.total_items)
          ? res.total_items
          : null;
      const moreFolders =
        totalFolders !== null
          ? folderItems.length < totalFolders && batchFolders.length > 0
          : batchFolders.length >= REMOTE_FETCH_LIMIT;
      const moreItems =
        totalItems !== null
          ? fileItems.length < totalItems && batchItems.length > 0
          : batchItems.length >= REMOTE_FETCH_LIMIT;
      if (!moreFolders && !moreItems) break;
      offset += step;
    }
    return [...folderItems, ...fileItems];
  }

  let srcLoadGeneration = 0;
  let dstLoadGeneration = 0;

  async function loadSourcePane(options?: { clearQuery?: boolean }) {
    const reqId = ++srcLoadGeneration;
    srcLoading = true;
    srcError = '';
    sourceSelection.resetForFolderChange({ clearQuery: options?.clearQuery });
    try {
      const next = await fetchPaneItems(srcKind, srcRemote, srcWorker, srcPath, srcTelegramFolderId, srcTelegramFolderPath);
      if (reqId !== srcLoadGeneration) return;
      srcItems = next;
    } catch (cause) {
      if (reqId !== srcLoadGeneration) return;
      srcItems = [];
      srcError = cause instanceof Error ? cause.message : 'Gagal memuat daftar sumber.';
    } finally {
      if (reqId === srcLoadGeneration) srcLoading = false;
    }
  }

  async function loadDestPane() {
    const reqId = ++dstLoadGeneration;
    dstLoading = true;
    dstError = '';
    try {
      const next = await fetchPaneItems(dstKind, dstRemote, dstWorker, dstPath, dstTelegramFolderId, dstTelegramFolderPath);
      if (reqId !== dstLoadGeneration) return;
      dstItems = next;
    } catch (cause) {
      if (reqId !== dstLoadGeneration) return;
      dstItems = [];
      dstError = cause instanceof Error ? cause.message : 'Gagal memuat daftar tujuan.';
    } finally {
      if (reqId === dstLoadGeneration) dstLoading = false;
    }
  }

  function switchSrcKind(next: EndpointKind) {
    srcKind = next;
    if (next === 'telegram' && mode !== 'copy') {
      mode = 'copy';
      syncConfirmed = false;
    }
    srcPath = next === 'workspace' ? '/workspace' : '';
    srcTelegramFolderId = null;
    srcTelegramFolderPath = '';
    preview = null;
    void loadSourcePane({ clearQuery: true });
  }

  function switchDstKind(next: EndpointKind) {
    dstKind = next;
    dstPath = next === 'workspace' ? '/workspace' : '';
    dstTelegramFolderId = null;
    dstTelegramFolderPath = '';
    void loadDestPane();
  }

  function navigateUp(side: 'src' | 'dst') {
    if (side === 'src') {
      if (srcKind === 'workspace') {
        const parts = (srcPath || '/workspace').split('/').filter(Boolean);
        srcPath = parts.length > 1 ? '/' + parts.slice(0, -1).join('/') : '/workspace';
      } else if (srcKind === 'rclone') {
        const parts = srcPath.split('/').filter(Boolean);
        srcPath = parts.slice(0, -1).join('/');
      } else {
        const parts = srcTelegramFolderPath.split('/').filter(Boolean);
        srcTelegramFolderId = null;
        srcTelegramFolderPath = parts.slice(0, -1).join('/');
      }
      void loadSourcePane({ clearQuery: true });
    } else {
      if (dstKind === 'workspace') {
        const parts = (dstPath || '/workspace').split('/').filter(Boolean);
        dstPath = parts.length > 1 ? '/' + parts.slice(0, -1).join('/') : '/workspace';
      } else if (dstKind === 'rclone') {
        const parts = dstPath.split('/').filter(Boolean);
        dstPath = parts.slice(0, -1).join('/');
      } else {
        const parts = dstTelegramFolderPath.split('/').filter(Boolean);
        dstTelegramFolderId = null;
        dstTelegramFolderPath = parts.slice(0, -1).join('/');
      }
      void loadDestPane();
    }
  }

  function openFolder(side: 'src' | 'dst', item: BrowserItem) {
    if (!item.is_dir) return;
    if (side === 'src') {
      if (srcKind === 'telegram') {
        srcTelegramFolderId = item.folder_id ?? null;
        srcTelegramFolderPath = item.folder_path || item.name;
      } else {
        srcPath = item.path;
      }
      void loadSourcePane({ clearQuery: true });
    } else {
      if (dstKind === 'telegram') {
        dstTelegramFolderId = item.folder_id ?? null;
        dstTelegramFolderPath = item.folder_path || item.name;
      } else {
        dstPath = item.path;
      }
      void loadDestPane();
    }
  }

  function addCurrentDestination() {
    const ep = currentDestinationEndpoint();
    if (!ep) return;
    if (destinations.some((d) => d.label === ep.label && d.kind === ep.kind)) return;
    destinations = [...destinations, ep];
    preview = null;
    if (selectedSourceItems.length) {
      void runPreview();
    }
  }

  function removeDestination(index: number) {
    destinations = destinations.filter((_, idx) => idx !== index);
    preview = null;
    if (destinations.length && selectedSourceItems.length) {
      void runPreview();
    }
  }

  function buildRequestBody() {
    const source = currentSourceEndpoint();
    if (!source || !selectedSourceItems.length || !destinations.length) return null;
    const effectiveWorker = pinnedWorkspaceWorker || relayWorker || defaultWorker;
    return {
      mode,
      worker: effectiveWorker,
      source,
      items: selectedSourceItems.map((it) => ({
        path: it.path,
        name: it.name,
        display_name: it.name,
        is_dir: it.is_dir,
        size: it.size ?? 0,
        size_known: it.size_known,
        ...(it.item_id != null ? { item_id: it.item_id } : {}),
        ...(it.message_id != null ? { message_id: it.message_id } : {}),
        ...(it.folder_id != null ? { folder_id: it.folder_id } : {}),
        ...(it.folder_path ? { folder_path: it.folder_path } : {}),
        ...(it.keywords ? { keywords: it.keywords } : {}),
      })),
      destinations,
    };
  }

  let previewGeneration = 0;

  async function runPreview() {
    const body = buildRequestBody();
    const requestId = ++previewGeneration;
    if (!body) {
      preview = null;
      return;
    }
    previewLoading = true;
    previewError = '';
    try {
      const next = await post<PreviewResponse>('/storage/transfer/preview', body);
      if (requestId !== previewGeneration) return;
      preview = next;
    } catch (cause) {
      if (requestId !== previewGeneration) return;
      preview = null;
      previewError = cause instanceof Error ? cause.message : 'Gagal menghitung pratinjau rute transfer.';
    } finally {
      if (requestId === previewGeneration) previewLoading = false;
    }
  }

  async function submitTransfer() {
    const body = buildRequestBody();
    if (!body) return;
    if (mode === 'sync' && !syncConfirmed) {
      submitError = 'Centang konfirmasi Sync terlebih dahulu sebelum menjalankan sinkronisasi.';
      return;
    }
    submitting = true;
    submitError = '';
    submitNotice = '';
    try {
      const payload = mode === 'sync' ? { ...body, sync_confirmed: true } : body;
      const job = await post<{ id: string; worker: string }>('/storage/transfer/jobs', payload);
      submitNotice = `Job transfer #${String(job.id).slice(0, 8)} dikirim ke ${job.worker}.`;
      sourceSelection.clearSelection();
      syncConfirmed = false;
      preview = null;
      if (typeof window !== 'undefined') {
        window.dispatchEvent(new CustomEvent('tme3:jobs-changed'));
      }
      onJobSubmitted?.({ message: submitNotice });
    } catch (cause) {
      submitError = cause instanceof Error ? cause.message : 'Gagal mengirim job transfer.';
    } finally {
      submitting = false;
    }
  }

  onMount(() => {
    void loadEndpoints();
  });
</script>

<svelte:window
  onpointerup={sourceSelection.stopDragSelect}
  onpointercancel={sourceSelection.stopDragSelect}
  onblur={sourceSelection.stopDragSelect}
/>

<section
  class={`flex flex-col gap-2.5 ${
    embedded
      ? 'lg:min-h-0 lg:flex-1 lg:overflow-hidden'
      : 'md:h-[calc(100dvh-16rem)] md:min-h-[360px] md:overflow-hidden'
  }`}
>
  <!-- Compact Wizard Step Indicator -->
  <div
    data-testid="transfer-wizard-steps"
    class="flex shrink-0 flex-wrap items-center gap-1.5 rounded-xl border border-[var(--line)] bg-[var(--panel)] px-2.5 py-1.5 text-xs"
  >
    <button
      type="button"
      aria-current={wizardStep === 1 ? 'step' : undefined}
      class={`inline-flex items-center gap-1.5 rounded-lg px-2.5 py-1 font-bold transition-colors ${
        wizardStep === 1
          ? 'bg-[var(--brand-soft)] text-[var(--brand)]'
          : 'muted hover:text-[var(--ink)]'
      }`}
      onclick={() => { wizardStep = 1; }}
    >
      <span>1. Pilih Sumber</span>
      {#if selectedSourceItems.length > 0}
        <span class="rounded-full bg-[var(--brand)]/15 px-1.5 py-0.5 text-[10px] font-extrabold text-[var(--brand)]">
          {selectedSourceItems.length}
        </span>
      {/if}
    </button>
    <ArrowRight size={13} class="muted shrink-0" />
    <button
      type="button"
      aria-current={wizardStep === 2 ? 'step' : undefined}
      disabled={selectedSourceItems.length === 0 && wizardStep === 1}
      class={`inline-flex items-center gap-1.5 rounded-lg px-2.5 py-1 font-bold transition-colors disabled:cursor-not-allowed disabled:opacity-50 ${
        wizardStep === 2
          ? 'bg-[var(--brand-soft)] text-[var(--brand)]'
          : 'muted hover:text-[var(--ink)]'
      }`}
      onclick={() => {
        if (selectedSourceItems.length > 0) wizardStep = 2;
      }}
    >
      <span>2. Tujuan & Mode Transfer</span>
    </button>
  </div>

  {#if wizardStep === 1}
    <!-- Step 1: Pilih Sumber -->
    <div class={`card flex flex-col gap-2 p-3 ${embedded ? 'lg:min-h-0 lg:flex-1 lg:overflow-hidden' : 'min-h-0 flex-1 overflow-hidden'}`}>
      <!-- Compact top bar -->
      <div class="flex shrink-0 flex-wrap items-center gap-1.5">
        <h2 class="mr-1 text-sm font-extrabold">Sumber</h2>
        <div class="inline-flex rounded-lg border border-[var(--line)] bg-[var(--surface-soft)] p-0.5 text-xs">
          <button type="button" class={`rounded-md px-2 py-1 font-bold ${srcKind === 'rclone' ? 'bg-[var(--brand-soft)] text-[var(--brand)]' : 'muted'}`} onclick={() => switchSrcKind('rclone')}>Rclone</button>
          <button type="button" class={`rounded-md px-2 py-1 font-bold ${srcKind === 'workspace' ? 'bg-[var(--brand-soft)] text-[var(--brand)]' : 'muted'}`} onclick={() => switchSrcKind('workspace')}>Workspace</button>
          <button type="button" class={`rounded-md px-2 py-1 font-bold ${srcKind === 'telegram' ? 'bg-[var(--brand-soft)] text-[var(--brand)]' : 'muted'}`} onclick={() => switchSrcKind('telegram')}>Telegram</button>
        </div>
        {#if srcKind === 'rclone'}
          <select aria-label="Remote sumber" class="field !min-h-0 min-w-[140px] flex-1 !py-1 text-xs" bind:value={srcRemote} onchange={() => { srcPath = ''; void loadSourcePane({ clearQuery: true }); }}>
            {#each remotes as r (r.name)}
              <option value={r.name}>{r.name} ({rcloneTypeLabel(r.type)})</option>
            {/each}
          </select>
        {:else if srcKind === 'workspace'}
          <select aria-label="Worker sumber Workspace" class="field !min-h-0 min-w-[140px] flex-1 !py-1 text-xs" bind:value={srcWorker} onchange={() => { srcPath = '/workspace'; void loadSourcePane({ clearQuery: true }); }}>
            {#each workers as w (w)}
              <option value={w}>{w}</option>
            {/each}
          </select>
        {:else}
          <span class="muted min-w-[140px] flex-1 truncate text-xs">Telegram Storage {telegramConfigured ? '(siap)' : '(belum diatur)'}</span>
        {/if}
        <button type="button" class="button secondary !min-h-0 !px-2 !py-1 text-xs" onclick={() => navigateUp('src')} title="Naik satu folder" aria-label="Naik satu folder sumber"><ArrowUp size={13}/></button>
        <button type="button" class="button secondary !min-h-0 !px-2 !py-1 text-xs" onclick={() => void loadSourcePane()} disabled={srcLoading} title="Muat ulang sumber" aria-label="Muat ulang sumber"><RefreshCw size={13} class={srcLoading ? 'animate-spin' : ''}/></button>
      </div>

      <!-- Breadcrumbs + compact search / size filter / sort bar -->
      <div class="flex shrink-0 flex-wrap items-center gap-1.5">
        <span
          class="muted max-w-full truncate rounded-md border border-[var(--line)] bg-[var(--surface-soft)] px-2 py-1 font-mono text-[11px] sm:max-w-[220px]"
          title={currentSourceEndpoint()?.label || '-'}
        >
          {currentSourceEndpoint()?.label || '-'}
        </span>
        <input
          class="field !min-h-0 !w-auto min-w-[130px] flex-1 !py-1 text-xs"
          aria-label="Cari nama di sumber"
          placeholder="Cari nama di folder sumber..."
          value={sourceSelection.query}
          oninput={(event) => sourceSelection.setQuery(event.currentTarget.value)}
        />
        <select
          class="field !min-h-0 !w-28 !py-1 text-xs"
          aria-label="Filter ukuran sumber"
          value={sourceSelection.sizeFilter}
          onchange={(event) => sourceSelection.setSizeFilter(event.currentTarget.value as ExplorerSizeFilter)}
        >
          <option value="all">Semua ukuran</option>
          <option value="small">&lt; 100 MiB</option>
          <option value="medium">100 MiB – 1 GiB</option>
          <option value="large">&gt; 1 GiB</option>
        </select>
        <select
          class="field !min-h-0 !w-32 !py-1 text-xs"
          aria-label="Urutkan sumber"
          value={sourceSelection.sortMode}
          onchange={(event) => sourceSelection.setSortMode(event.currentTarget.value as ExplorerSortMode)}
        >
          <option value="name_asc">Nama A–Z</option>
          <option value="name_desc">Nama Z–A</option>
          <option value="size_desc">Ukuran terbesar</option>
          <option value="size_asc">Ukuran terkecil</option>
          <option value="modified_desc">Terbaru</option>
          <option value="modified_asc">Terlama</option>
        </select>
      </div>

      {#if srcError}<p role="alert" class="shrink-0 rounded-lg bg-rose-50 px-2.5 py-1.5 text-xs text-rose-700 dark:bg-rose-950 dark:text-rose-200">{srcError}</p>{/if}

      {#if !srcLoading && sourceSelection.visibleEntries.length > 0}
        <div class="flex shrink-0 flex-wrap items-center justify-between gap-1.5">
          <ExplorerSelectionToolbar
            pageSelectableCount={sourceSelection.pageSelectableEntries.length}
            allMatchingCount={sourceSelection.selectableEntries.length}
            allPageSelected={sourceSelection.allPageSelected}
            allMatchingSelected={sourceSelection.allVisibleSelected}
            disabled={srcLoading}
            showHint={false}
            ontogglepage={sourceSelection.toggleSelectCurrentPage}
            ontoggleall={sourceSelection.toggleSelectAllMatching}
          />
          <ExplorerPagination
            pagination={sourceSelection.pagination}
            showJumpToPage={!embedded}
            showNavWhenSinglePage={false}
            pageSizeOptions={SOURCE_PAGE_SIZE_OPTIONS}
            testId="transfer-source-pagination"
            onpagechange={sourceSelection.setPage}
            onpagesizechange={sourceSelection.setPageSize}
          />
        </div>
      {/if}

      <!-- Scrollable item list -->
      <div class={`flex-1 overflow-y-auto rounded-xl border border-[var(--line)] ${embedded ? 'min-h-[200px] max-h-[50vh] lg:min-h-0 lg:max-h-none' : 'min-h-0 max-h-60 md:max-h-none'}`}>
        {#if srcLoading}
          <p class="muted p-3 text-xs">Memuat sumber…</p>
        {:else if !srcItems.length}
          <p class="muted p-3 text-xs">Folder kosong.</p>
        {:else if !sourceSelection.visibleEntries.length}
          <p class="muted p-3 text-xs">Tidak ada item sumber yang cocok dengan pencarian/filter.</p>
        {:else}
          <ul
            data-testid="transfer-source-list"
            class={`divide-y divide-[var(--line)] ${sourceSelection.dragging ? 'select-none' : ''}`}
          >
            {#each sourcePageItems as item (item.key)}
              <li
                data-testid="transfer-source-row"
                data-selected={sourceSelection.isSelected(item.key) ? 'true' : 'false'}
                class={`flex items-center gap-2 px-3 py-1.5 text-xs transition-colors ${
                  sourceSelection.isSelected(item.key)
                    ? 'bg-sky-50/75 dark:bg-sky-950/35'
                    : 'hover:bg-[var(--surface-soft)]'
                }`}
                onpointerdown={(event) => sourceSelection.handleRowPointerDown(item.key, event)}
                onpointerenter={() => sourceSelection.handleRowPointerEnter(item.key)}
              >
                <input
                  type="checkbox"
                  class="shrink-0 cursor-pointer"
                  aria-label={`Pilih sumber ${item.name}`}
                  disabled={!isSourceItemSelectable(item)}
                  checked={sourceSelection.isSelected(item.key)}
                  onclick={(event) => sourceSelection.handleCheckboxClick(item.key, event)}
                />
                {#if item.is_dir}
                  <Folder size={14} class="shrink-0 text-amber-500"/>
                  <button type="button" class="min-w-0 flex-1 truncate text-left font-semibold hover:underline" onclick={() => openFolder('src', item)}>{item.name}</button>
                {:else}
                  <File size={14} class="shrink-0 text-sky-500"/>
                  <span class="min-w-0 flex-1 truncate">{item.name}</span>
                {/if}
                <span class="muted shrink-0">{formatTransferEntrySize(item)}</span>
              </li>
            {/each}
          </ul>
        {/if}
      </div>

      {#if srcKind === 'telegram'}
        <p class="muted shrink-0 text-[11px]">Pilih file saja; folder Telegram belum dapat dipindahkan sebagai satu sumber karena cakupan inventori tidak dapat dibuktikan lengkap.</p>
      {/if}

      <!-- Pinned wizard footer -->
      <div class="flex shrink-0 flex-wrap items-center justify-between gap-2 border-t border-[var(--line)] pt-2">
        <div class="min-w-0 flex-1">
          <ExplorerSelectionBar
            summary={sourceSelection.selectionSummary}
            itemLabel="item sumber"
            sticky={false}
            testId="transfer-source-selection-bar"
            onclear={sourceSelection.clearSelection}
          />
          {#if sourceSelection.selectedCount === 0}
            <p class="muted text-xs">0 item sumber dipilih</p>
          {/if}
        </div>
        <button
          type="button"
          class="button primary !min-h-0 shrink-0 !px-3.5 !py-1.5 text-xs"
          disabled={selectedSourceItems.length === 0}
          onclick={() => { wizardStep = 2; }}
        >
          <span>Lanjut</span><ArrowRight size={14}/>
        </button>
      </div>
    </div>
  {:else}
    <!-- Step 2: Tujuan & Mode Transfer -->
    <div class={`flex flex-col gap-2.5 ${embedded ? 'lg:min-h-0 lg:flex-1 lg:overflow-hidden' : 'min-h-0 flex-1 overflow-hidden'}`}>
      <!-- Compact source selection summary strip -->
      <div
        data-testid="transfer-step2-summary"
        class="flex shrink-0 flex-wrap items-center justify-between gap-2 rounded-xl border border-[var(--line)] bg-[var(--surface-soft)] px-3 py-1.5 text-xs"
      >
        <div class="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-0.5">
          <span class="font-bold">
            {sourceSelection.selectionSummary.count} item sumber{#if sourceSelection.selectionSummary.sizeLabel}{' · '}{sourceSelection.selectionSummary.sizeLabel}{/if}
          </span>
          <span class="muted">dari</span>
          <span class="truncate font-mono text-[11px] font-semibold">{currentSourceEndpoint()?.label || '-'}</span>
        </div>
        <span class="muted shrink-0 text-[11px] font-bold uppercase">{srcKind}</span>
      </div>

      <!-- Compact 2-column grid -->
      <div class={`grid gap-3 md:grid-cols-[1.05fr_.95fr] ${embedded ? 'lg:min-h-0 lg:flex-1 lg:grid-rows-[minmax(0,1fr)]' : 'md:min-h-0 md:flex-1 md:grid-rows-[minmax(0,1fr)]'}`}>
        <!-- Left: Pilih Tujuan -->
        <div class={`card flex flex-col gap-2 p-3 ${embedded ? 'lg:min-h-0 lg:overflow-hidden' : 'min-h-0 overflow-hidden'}`}>
          <div class="flex shrink-0 flex-wrap items-center justify-between gap-1.5">
            <h2 class="text-sm font-extrabold">Pilih Tujuan</h2>
            <div class="inline-flex rounded-lg border border-[var(--line)] bg-[var(--surface-soft)] p-0.5 text-xs">
              <button type="button" class={`rounded-md px-2 py-1 font-bold ${dstKind === 'rclone' ? 'bg-[var(--brand-soft)] text-[var(--brand)]' : 'muted'}`} onclick={() => switchDstKind('rclone')}>Rclone</button>
              <button type="button" class={`rounded-md px-2 py-1 font-bold ${dstKind === 'workspace' ? 'bg-[var(--brand-soft)] text-[var(--brand)]' : 'muted'}`} onclick={() => switchDstKind('workspace')}>Workspace</button>
              <button type="button" class={`rounded-md px-2 py-1 font-bold ${dstKind === 'telegram' ? 'bg-[var(--brand-soft)] text-[var(--brand)]' : 'muted'}`} onclick={() => switchDstKind('telegram')}>Telegram</button>
            </div>
          </div>

          <div class="flex shrink-0 flex-wrap items-center gap-1.5">
            {#if dstKind === 'rclone'}
              <select aria-label="Remote tujuan" class="field !min-h-0 flex-1 !py-1 text-xs" bind:value={dstRemote} onchange={() => { dstPath = ''; void loadDestPane(); }}>
                {#each remotes as r (r.name)}
                  <option value={r.name}>{r.name} ({rcloneTypeLabel(r.type)})</option>
                {/each}
              </select>
            {:else if dstKind === 'workspace'}
              <select aria-label="Worker tujuan Workspace" class="field !min-h-0 flex-1 !py-1 text-xs" bind:value={dstWorker} onchange={() => { dstPath = '/workspace'; void loadDestPane(); }}>
                {#each workers as w (w)}
                  <option value={w}>{w}</option>
                {/each}
              </select>
            {:else}
              <span class="muted flex-1 text-xs">Telegram Storage {telegramConfigured ? '(siap)' : '(belum diatur)'}</span>
            {/if}
            <button type="button" class="button secondary !min-h-0 !px-2 !py-1 text-xs" onclick={() => navigateUp('dst')} title="Naik satu folder" aria-label="Naik satu folder tujuan"><ArrowUp size={13}/></button>
            <button type="button" class="button secondary !min-h-0 !px-2 !py-1 text-xs" onclick={() => void loadDestPane()} disabled={dstLoading} title="Muat ulang tujuan" aria-label="Muat ulang tujuan"><RefreshCw size={13} class={dstLoading ? 'animate-spin' : ''}/></button>
          </div>

          <div class="flex shrink-0 flex-wrap items-center justify-between gap-2">
            <p class="muted min-w-0 flex-1 truncate font-mono text-[11px]">{currentDestinationEndpoint()?.label || '-'}</p>
            <button type="button" class="button !min-h-0 shrink-0 !px-2.5 !py-1 text-xs" onclick={addCurrentDestination} disabled={!currentDestinationEndpoint()}>
              <Plus size={13}/>Tambah tujuan ini
            </button>
          </div>

          {#if dstError}<p role="alert" class="shrink-0 rounded-lg bg-rose-50 px-2.5 py-1.5 text-xs text-rose-700 dark:bg-rose-950 dark:text-rose-200">{dstError}</p>{/if}

          <div class={`flex-1 divide-y divide-[var(--line)] overflow-y-auto rounded-xl border border-[var(--line)] ${embedded ? 'min-h-[160px] max-h-[45vh] lg:min-h-0 lg:max-h-none' : 'min-h-0 max-h-48 md:max-h-none'}`}>
            {#if dstLoading}
              <p class="muted p-3 text-xs">Memuat folder tujuan…</p>
            {:else if !dstItems.filter((i) => i.is_dir).length}
              <p class="muted p-3 text-xs">Tidak ada subfolder.</p>
            {:else}
              {#each dstItems.filter((i) => i.is_dir) as item (item.key)}
                <button type="button" class="flex w-full items-center gap-2 px-3 py-1.5 text-left text-xs hover:bg-[var(--surface-soft)]" onclick={() => openFolder('dst', item)}>
                  <Folder size={14} class="shrink-0 text-amber-500"/>
                  <span class="min-w-0 flex-1 truncate font-semibold">{item.name}</span>
                </button>
              {/each}
            {/if}
          </div>
        </div>

        <!-- Right: Daftar Tujuan, Mode & Pratinjau -->
        <div class="card flex min-h-0 flex-col gap-2 overflow-y-auto p-3">
          <div class="shrink-0 space-y-1">
            <p class="text-xs font-extrabold">Daftar tujuan ({destinations.length})</p>
            {#if !destinations.length}
              <p class="muted rounded-lg border border-dashed border-[var(--line)] px-2.5 py-2 text-xs">Belum ada tujuan ditambahkan.</p>
            {:else}
              <ul class="max-h-24 space-y-1 overflow-y-auto">
                {#each destinations as dest, idx (`${dest.kind}:${dest.label}`)}
                  <li class="flex items-center justify-between gap-2 rounded-lg border border-[var(--line)] bg-[var(--surface-soft)] px-2.5 py-1 text-xs">
                    <span class="min-w-0 flex-1 truncate font-mono">{dest.label}</span>
                    <button type="button" class="button secondary !min-h-0 !px-1.5 !py-0.5 text-xs text-rose-600" aria-label={`Hapus tujuan ${dest.label}`} onclick={() => removeDestination(idx)}>
                      <Trash2 size={12}/>
                    </button>
                  </li>
                {/each}
              </ul>
            {/if}
          </div>

          <div class="grid shrink-0 items-end gap-2 sm:grid-cols-2">
            <div class="space-y-1">
              <span class="block text-xs font-bold">Mode transfer</span>
              <div class="inline-flex w-full rounded-lg border border-[var(--line)] bg-[var(--surface-soft)] p-0.5 text-xs">
                <button type="button" class={`flex-1 rounded-md px-2 py-1 font-bold ${mode === 'copy' ? 'bg-[var(--brand-soft)] text-[var(--brand)]' : 'muted'}`} onclick={() => { mode = 'copy'; syncConfirmed = false; preview = null; }}>Copy</button>
                <button type="button" class={`flex-1 rounded-md px-2 py-1 font-bold ${mode === 'move' ? 'bg-amber-100 text-amber-900 dark:bg-amber-950 dark:text-amber-200' : 'muted'}`} disabled={srcKind === 'telegram'} title={srcKind === 'telegram' ? 'Telegram sebagai sumber hanya mendukung Copy.' : undefined} onclick={() => { mode = 'move'; syncConfirmed = false; preview = null; }}>Move</button>
                <button type="button" class={`flex-1 rounded-md px-2 py-1 font-bold ${mode === 'sync' ? 'bg-rose-100 text-rose-900 dark:bg-rose-950 dark:text-rose-200' : 'muted'}`} disabled={srcKind === 'telegram'} title={srcKind === 'telegram' ? 'Telegram sebagai sumber hanya mendukung Copy.' : undefined} onclick={() => { mode = 'sync'; syncConfirmed = false; preview = null; }}>Sync</button>
              </div>
            </div>

            <label class="space-y-1 text-xs font-bold">
              <span class="block truncate">Worker relay {pinnedWorkspaceWorker ? '(terkunci ke pemilik Workspace)' : ''}</span>
              <select
                aria-label="Worker relay transfer"
                class="field !min-h-0 !py-1 text-xs"
                value={pinnedWorkspaceWorker || relayWorker}
                disabled={Boolean(pinnedWorkspaceWorker) || endpointsLoading}
                onchange={(e) => { relayWorker = (e.currentTarget as HTMLSelectElement).value; preview = null; }}
              >
                {#each workers as w (w)}
                  <option value={w}>{w}{w === defaultWorker ? ' (utama)' : ''}</option>
                {/each}
              </select>
            </label>
          </div>

          <div class="flex shrink-0 flex-wrap items-center justify-between gap-2">
            <button
              type="button"
              class="button secondary !min-h-0 !px-2.5 !py-1 text-xs"
              disabled={previewLoading || !selectedSourceItems.length || !destinations.length}
              onclick={() => void runPreview()}
            >
              <ArrowRight size={13}/>{previewLoading ? 'Memeriksa rute…' : 'Pratinjau rute'}
            </button>
            {#if preview?.routes?.length}
              <span class="muted truncate text-[11px]">Worker eksekusi: <b>{preview.worker}</b>{preview.worker_pinned ? ' (pinned)' : ''}</span>
            {/if}
          </div>

          {#if srcKind === 'telegram'}
            <p class="shrink-0 rounded-lg border border-sky-300 bg-sky-50 px-2.5 py-1.5 text-[11px] text-sky-900 dark:border-sky-900 dark:bg-sky-950/50 dark:text-sky-200">
              Telegram sebagai sumber hanya mendukung Copy file satu per satu. Folder tidak dapat dipilih karena TDL belum membuktikan inventori lengkap; Move dan Sync juga tidak tersedia.
            </p>
          {:else if mode === 'move'}
            <p class="shrink-0 rounded-lg border border-amber-300 bg-amber-50 px-2.5 py-1.5 text-[11px] text-amber-900 dark:border-amber-900 dark:bg-amber-950/50 dark:text-amber-200">
              Mode Move menyalin ke semua tujuan terlebih dahulu, lalu menghapus sumber per file hanya setelah semua tujuan selesai (atau cocok duplikat ukuran sama).
            </p>
          {:else if mode === 'sync'}
            <div class="shrink-0 space-y-1.5 rounded-lg border border-rose-300 bg-rose-50 px-2.5 py-2 text-[11px] text-rose-900 dark:border-rose-900 dark:bg-rose-950/50 dark:text-rose-200">
              <p>
                Mode Sync menyalin file baru, menimpa file yang ukurannya berbeda, dan <b>menghapus file ekstra</b> di dalam folder tujuan rclone/Workspace yang tidak ada di sumber hanya setelah seluruh salinan ke tujuan tersebut sukses. Untuk tujuan Telegram, hanya menyalin file yang belum ada tanpa menghapus pesan Telegram.
              </p>
              <label class="flex cursor-pointer items-center gap-2 font-semibold">
                <input type="checkbox" bind:checked={syncConfirmed} />
                <span>Saya paham Sync dapat menimpa file beda ukuran dan menghapus file ekstra di folder tujuan.</span>
              </label>
            </div>
          {/if}

          {#if previewError}<p role="alert" class="shrink-0 rounded-lg bg-rose-50 px-2.5 py-1.5 text-xs text-rose-700 dark:bg-rose-950 dark:text-rose-200">{previewError}</p>{/if}
          {#if submitError}<p role="alert" class="shrink-0 rounded-lg bg-rose-50 px-2.5 py-1.5 text-xs text-rose-700 dark:bg-rose-950 dark:text-rose-200">{submitError}</p>{/if}
          {#if submitNotice}<p role="status" class="shrink-0 rounded-lg bg-emerald-50 px-2.5 py-1.5 text-xs text-emerald-800 dark:bg-emerald-950 dark:text-emerald-200">{submitNotice}</p>{/if}

          {#if preview?.routes?.length}
            <div class="max-h-28 space-y-1.5 overflow-y-auto rounded-xl border border-[var(--line)] bg-[var(--surface-soft)] p-2" data-testid="transfer-route-preview">
              <div class="flex flex-wrap items-center justify-between gap-1 text-[11px]">
                <b>Pratinjau Rute ({preview.mode.toUpperCase()})</b>
              </div>
              <div class="space-y-1">
                {#each preview.routes as route (route.destination_id)}
                  <div class="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[var(--line)] bg-[var(--panel-strong)] px-2.5 py-1.5 text-xs">
                    <div class="min-w-0 flex-1">
                      <p class="truncate font-mono text-[11px] font-semibold">{route.destination.label}</p>
                      <p class="muted text-[11px]">{route.note}</p>
                    </div>
                    <span class={`badge shrink-0 ${route.method === 'provider_side' ? 'succeeded' : 'running'}`}>
                      {route.method === 'provider_side' ? 'Langsung di provider' : `Relay: ${route.relay_worker}`}
                    </span>
                  </div>
                {/each}
              </div>
            </div>
          {/if}
        </div>
      </div>

      <!-- Pinned wizard footer -->
      <div class="flex shrink-0 flex-wrap items-center justify-between gap-2 border-t border-[var(--line)] pt-2">
        <button
          type="button"
          class="button secondary !min-h-0 !px-3 !py-1.5 text-xs"
          onclick={() => { wizardStep = 1; }}
        >
          <ArrowLeft size={14}/><span>Kembali</span>
        </button>
        <button
          type="button"
          class="button primary !min-h-0 !px-3.5 !py-1.5 text-xs"
          disabled={submitting || !selectedSourceItems.length || !destinations.length || (mode === 'sync' && !syncConfirmed)}
          onclick={() => void submitTransfer()}
        >
          <Send size={14}/>{submitting ? 'Mengirim…' : mode === 'move' ? 'Mulai Move' : mode === 'sync' ? 'Mulai Sync' : 'Mulai Copy'}
        </button>
      </div>
    </div>
  {/if}
</section>
