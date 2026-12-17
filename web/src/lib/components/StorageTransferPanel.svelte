<script lang="ts">
  import { onMount } from 'svelte';
  import { api, post } from '$lib/api';
  import { formatBytes } from '$lib/presentation';
  import { rcloneTypeLabel } from '$lib/rclone-utils';
  import { ArrowRight, ArrowUp, File, Folder, Plus, RefreshCw, Send, Trash2 } from '@lucide/svelte';

  type EndpointKind = 'rclone' | 'workspace' | 'telegram';
  type RcloneRemote = { name: string; type: string };
  type BrowserItem = {
    key: string;
    name: string;
    path: string;
    is_dir: boolean;
    size: number;
    item_id?: number | null;
    folder_id?: number | null;
    folder_path?: string;
    keywords?: string;
  };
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
  let selectedSourceKeys = $state<string[]>([]);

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

  const selectedSourceItems = $derived(
    srcItems.filter((item) => selectedSourceKeys.includes(item.key))
  );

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
      const params = new URLSearchParams({ remote, path, limit: '100', offset: '0' });
      if (workerName || defaultWorker) params.set('worker', workerName || defaultWorker);
      const res = await api<{ items?: Record<string, any>[] }>(`/storage/rclone/browser?${params.toString()}`);
      return (res.items || []).map((entry, idx) => ({
        key: `rc:${entry.path}:${entry.id || ''}:${idx}`,
        name: String(entry.name || entry.path || ''),
        path: String(entry.path || ''),
        is_dir: Boolean(entry.is_dir),
        size: Number(entry.size || 0),
      }));
    }
    if (kind === 'workspace') {
      if (!workerName) return [];
      const targetPath = path || '/workspace';
      const params = new URLSearchParams({ worker: workerName, path: targetPath });
      const res = await api<{ items?: Record<string, any>[] }>(`/utility/tree?${params.toString()}`);
      return (res.items || []).map((entry, idx) => ({
        key: `ws:${entry.path}:${idx}`,
        name: String(entry.name || ''),
        path: String(entry.path || ''),
        is_dir: entry.kind === 'directory' || Boolean(entry.is_dir),
        size: Number(entry.size || 0),
      }));
    }
    // Telegram Storage
    const params = new URLSearchParams({ scope: 'current' });
    if (tgFolderId !== null) params.set('folder_id', String(tgFolderId));
    const res = await api<{ folders?: Record<string, any>[]; items?: Record<string, any>[] }>(`/storage/browser?${params.toString()}`);
    const folderItems: BrowserItem[] = (res.folders || []).map((f, idx) => ({
      key: `tg:dir:${f.id}:${idx}`,
      name: String(f.name || ''),
      path: String(f.path || f.name || ''),
      is_dir: true,
      size: Number(f.size_bytes || 0),
      folder_id: Number(f.id),
      folder_path: String(f.path || f.name || ''),
    }));
    const fileItems: BrowserItem[] = (res.items || []).map((it, idx) => ({
      key: `tg:file:${it.id}:${idx}`,
      name: String(it.display_name || it.original_name || `item-${it.id}`),
      path: tgFolderPath ? `${tgFolderPath}/${it.display_name || it.original_name}` : String(it.display_name || it.original_name || ''),
      is_dir: false,
      size: Number(it.file_size || 0),
      item_id: Number(it.id),
      folder_id: it.folder_id ?? tgFolderId,
      folder_path: String(it.folder || tgFolderPath || ''),
      keywords: String(it.keywords || ''),
    }));
    return [...folderItems, ...fileItems];
  }

  let srcLoadGeneration = 0;
  let dstLoadGeneration = 0;

  async function loadSourcePane() {
    const reqId = ++srcLoadGeneration;
    srcLoading = true;
    srcError = '';
    selectedSourceKeys = [];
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
    srcPath = next === 'workspace' ? '/workspace' : '';
    srcTelegramFolderId = null;
    srcTelegramFolderPath = '';
    selectedSourceKeys = [];
    preview = null;
    void loadSourcePane();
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
      void loadSourcePane();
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
      void loadSourcePane();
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

  function toggleSourceItem(key: string) {
    if (selectedSourceKeys.includes(key)) {
      selectedSourceKeys = selectedSourceKeys.filter((k) => k !== key);
    } else {
      selectedSourceKeys = [...selectedSourceKeys, key];
    }
    preview = null;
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
        size: it.size,
        ...(it.item_id != null ? { item_id: it.item_id } : {}),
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
      selectedSourceKeys = [];
      syncConfirmed = false;
      preview = null;
      if (typeof window !== 'undefined') {
        window.dispatchEvent(new CustomEvent('tme3:jobs-changed'));
      }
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

<section class="space-y-4">
  <div class="grid gap-4 lg:grid-cols-2">
    <!-- Source Explorer -->
    <div class="card flex min-w-0 flex-col gap-3 p-4">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <h2 class="text-base font-extrabold">Sumber</h2>
        <div class="inline-flex rounded-lg border border-[var(--line)] bg-[var(--surface-soft)] p-0.5 text-xs">
          <button type="button" class={`rounded-md px-2.5 py-1 font-bold ${srcKind === 'rclone' ? 'bg-[var(--brand-soft)] text-[var(--brand)]' : 'muted'}`} onclick={() => switchSrcKind('rclone')}>Cloud</button>
          <button type="button" class={`rounded-md px-2.5 py-1 font-bold ${srcKind === 'workspace' ? 'bg-[var(--brand-soft)] text-[var(--brand)]' : 'muted'}`} onclick={() => switchSrcKind('workspace')}>Workspace</button>
          <button type="button" class={`rounded-md px-2.5 py-1 font-bold ${srcKind === 'telegram' ? 'bg-[var(--brand-soft)] text-[var(--brand)]' : 'muted'}`} onclick={() => switchSrcKind('telegram')}>Telegram</button>
        </div>
      </div>

      <div class="flex flex-wrap items-center gap-2">
        {#if srcKind === 'rclone'}
          <select aria-label="Remote sumber" class="field flex-1 text-xs" bind:value={srcRemote} onchange={() => { srcPath = ''; void loadSourcePane(); }}>
            {#each remotes as r (r.name)}
              <option value={r.name}>{r.name} ({rcloneTypeLabel(r.type)})</option>
            {/each}
          </select>
        {:else if srcKind === 'workspace'}
          <select aria-label="Worker sumber Workspace" class="field flex-1 text-xs" bind:value={srcWorker} onchange={() => { srcPath = '/workspace'; void loadSourcePane(); }}>
            {#each workers as w (w)}
              <option value={w}>{w}</option>
            {/each}
          </select>
        {:else}
          <span class="muted flex-1 text-xs">Telegram Storage {telegramConfigured ? '(siap)' : '(belum diatur)'}</span>
        {/if}
        <button type="button" class="button secondary !px-2.5 !py-1.5 text-xs" onclick={() => navigateUp('src')} title="Naik satu folder"><ArrowUp size={13}/></button>
        <button type="button" class="button secondary !px-2.5 !py-1.5 text-xs" onclick={() => void loadSourcePane()} disabled={srcLoading} title="Muat ulang sumber"><RefreshCw size={13} class={srcLoading ? 'animate-spin' : ''}/></button>
      </div>

      <p class="muted truncate font-mono text-xs">{currentSourceEndpoint()?.label || '-'}</p>
      {#if srcError}<p role="alert" class="rounded-lg bg-rose-50 px-2.5 py-1.5 text-xs text-rose-700 dark:bg-rose-950 dark:text-rose-200">{srcError}</p>{/if}

      <div class="max-h-64 divide-y divide-[var(--line)] overflow-y-auto rounded-xl border border-[var(--line)]">
        {#if srcLoading}
          <p class="muted p-3 text-xs">Memuat sumber…</p>
        {:else if !srcItems.length}
          <p class="muted p-3 text-xs">Folder kosong.</p>
        {:else}
          {#each srcItems as item (item.key)}
            <div class="flex items-center gap-2 px-3 py-2 text-xs">
              <input
                type="checkbox"
                aria-label={`Pilih sumber ${item.name}`}
                checked={selectedSourceKeys.includes(item.key)}
                onchange={() => toggleSourceItem(item.key)}
              />
              {#if item.is_dir}
                <Folder size={14} class="shrink-0 text-amber-500"/>
                <button type="button" class="min-w-0 flex-1 truncate text-left font-semibold hover:underline" onclick={() => openFolder('src', item)}>{item.name}</button>
              {:else}
                <File size={14} class="shrink-0 text-sky-500"/>
                <span class="min-w-0 flex-1 truncate">{item.name}</span>
                <span class="muted shrink-0">{formatBytes(item.size)}</span>
              {/if}
            </div>
          {/each}
        {/if}
      </div>
      <p class="muted text-xs">{selectedSourceItems.length} item sumber dipilih</p>
    </div>

    <!-- Destination Explorer -->
    <div class="card flex min-w-0 flex-col gap-3 p-4">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <h2 class="text-base font-extrabold">Tujuan</h2>
        <div class="inline-flex rounded-lg border border-[var(--line)] bg-[var(--surface-soft)] p-0.5 text-xs">
          <button type="button" class={`rounded-md px-2.5 py-1 font-bold ${dstKind === 'rclone' ? 'bg-[var(--brand-soft)] text-[var(--brand)]' : 'muted'}`} onclick={() => switchDstKind('rclone')}>Cloud</button>
          <button type="button" class={`rounded-md px-2.5 py-1 font-bold ${dstKind === 'workspace' ? 'bg-[var(--brand-soft)] text-[var(--brand)]' : 'muted'}`} onclick={() => switchDstKind('workspace')}>Workspace</button>
          <button type="button" class={`rounded-md px-2.5 py-1 font-bold ${dstKind === 'telegram' ? 'bg-[var(--brand-soft)] text-[var(--brand)]' : 'muted'}`} onclick={() => switchDstKind('telegram')}>Telegram</button>
        </div>
      </div>

      <div class="flex flex-wrap items-center gap-2">
        {#if dstKind === 'rclone'}
          <select aria-label="Remote tujuan" class="field flex-1 text-xs" bind:value={dstRemote} onchange={() => { dstPath = ''; void loadDestPane(); }}>
            {#each remotes as r (r.name)}
              <option value={r.name}>{r.name} ({rcloneTypeLabel(r.type)})</option>
            {/each}
          </select>
        {:else if dstKind === 'workspace'}
          <select aria-label="Worker tujuan Workspace" class="field flex-1 text-xs" bind:value={dstWorker} onchange={() => { dstPath = '/workspace'; void loadDestPane(); }}>
            {#each workers as w (w)}
              <option value={w}>{w}</option>
            {/each}
          </select>
        {:else}
          <span class="muted flex-1 text-xs">Telegram Storage {telegramConfigured ? '(siap)' : '(belum diatur)'}</span>
        {/if}
        <button type="button" class="button secondary !px-2.5 !py-1.5 text-xs" onclick={() => navigateUp('dst')} title="Naik satu folder"><ArrowUp size={13}/></button>
        <button type="button" class="button secondary !px-2.5 !py-1.5 text-xs" onclick={() => void loadDestPane()} disabled={dstLoading} title="Muat ulang tujuan"><RefreshCw size={13} class={dstLoading ? 'animate-spin' : ''}/></button>
      </div>

      <div class="flex flex-wrap items-center justify-between gap-2">
        <p class="muted min-w-0 flex-1 truncate font-mono text-xs">{currentDestinationEndpoint()?.label || '-'}</p>
        <button type="button" class="button !px-2.5 !py-1 text-xs" onclick={addCurrentDestination} disabled={!currentDestinationEndpoint()}>
          <Plus size={13}/>Tambah tujuan ini
        </button>
      </div>

      {#if dstError}<p role="alert" class="rounded-lg bg-rose-50 px-2.5 py-1.5 text-xs text-rose-700 dark:bg-rose-950 dark:text-rose-200">{dstError}</p>{/if}

      <div class="max-h-40 divide-y divide-[var(--line)] overflow-y-auto rounded-xl border border-[var(--line)]">
        {#if dstLoading}
          <p class="muted p-3 text-xs">Memuat folder tujuan…</p>
        {:else if !dstItems.filter((i) => i.is_dir).length}
          <p class="muted p-3 text-xs">Tidak ada subfolder.</p>
        {:else}
          {#each dstItems.filter((i) => i.is_dir) as item (item.key)}
            <button type="button" class="flex w-full items-center gap-2 px-3 py-2 text-left text-xs hover:bg-[var(--surface-soft)]" onclick={() => openFolder('dst', item)}>
              <Folder size={14} class="shrink-0 text-amber-500"/>
              <span class="min-w-0 flex-1 truncate font-semibold">{item.name}</span>
            </button>
          {/each}
        {/if}
      </div>

      <div class="space-y-1.5">
        <p class="text-xs font-bold">Daftar tujuan ({destinations.length})</p>
        {#if !destinations.length}
          <p class="muted text-xs">Belum ada tujuan ditambahkan.</p>
        {:else}
          <ul class="space-y-1">
            {#each destinations as dest, idx (`${dest.kind}:${dest.label}`)}
              <li class="flex items-center justify-between gap-2 rounded-lg border border-[var(--line)] bg-[var(--surface-soft)] px-2.5 py-1.5 text-xs">
                <span class="min-w-0 flex-1 truncate font-mono">{dest.label}</span>
                <button type="button" class="button secondary !px-2 !py-0.5 text-xs text-rose-600" aria-label={`Hapus tujuan ${dest.label}`} onclick={() => removeDestination(idx)}>
                  <Trash2 size={12}/>
                </button>
              </li>
            {/each}
          </ul>
        {/if}
      </div>
    </div>
  </div>

  <!-- Transfer Options & Route Preview -->
  <div class="card space-y-3 p-4">
    <div class="flex flex-wrap items-end gap-3">
      <div class="space-y-1">
        <span class="block text-xs font-bold">Mode transfer</span>
        <div class="inline-flex rounded-lg border border-[var(--line)] bg-[var(--surface-soft)] p-0.5 text-xs">
          <button type="button" class={`rounded-md px-3 py-1.5 font-bold ${mode === 'copy' ? 'bg-[var(--brand-soft)] text-[var(--brand)]' : 'muted'}`} onclick={() => { mode = 'copy'; syncConfirmed = false; preview = null; }}>Copy</button>
          <button type="button" class={`rounded-md px-3 py-1.5 font-bold ${mode === 'move' ? 'bg-amber-100 text-amber-900 dark:bg-amber-950 dark:text-amber-200' : 'muted'}`} onclick={() => { mode = 'move'; syncConfirmed = false; preview = null; }}>Move</button>
          <button type="button" class={`rounded-md px-3 py-1.5 font-bold ${mode === 'sync' ? 'bg-rose-100 text-rose-900 dark:bg-rose-950 dark:text-rose-200' : 'muted'}`} onclick={() => { mode = 'sync'; syncConfirmed = false; preview = null; }}>Sync</button>
        </div>
      </div>

      <label class="min-w-[14rem] flex-1 space-y-1 text-xs font-bold">
        <span>Worker relay {pinnedWorkspaceWorker ? '(terkunci ke pemilik Workspace)' : ''}</span>
        <select
          aria-label="Worker relay transfer"
          class="field text-xs"
          value={pinnedWorkspaceWorker || relayWorker}
          disabled={Boolean(pinnedWorkspaceWorker) || endpointsLoading}
          onchange={(e) => { relayWorker = (e.currentTarget as HTMLSelectElement).value; preview = null; }}
        >
          {#each workers as w (w)}
            <option value={w}>{w}{w === defaultWorker ? ' (utama)' : ''}</option>
          {/each}
        </select>
      </label>

      <div class="flex flex-wrap items-center gap-2">
        <button
          type="button"
          class="button secondary text-xs"
          disabled={previewLoading || !selectedSourceItems.length || !destinations.length}
          onclick={() => void runPreview()}
        >
          <ArrowRight size={14}/>{previewLoading ? 'Memeriksa rute…' : 'Pratinjau rute'}
        </button>
        <button
          type="button"
          class="button primary text-xs"
          disabled={submitting || !selectedSourceItems.length || !destinations.length || (mode === 'sync' && !syncConfirmed)}
          onclick={() => void submitTransfer()}
        >
          <Send size={14}/>{submitting ? 'Mengirim…' : mode === 'move' ? 'Mulai Move' : mode === 'sync' ? 'Mulai Sync' : 'Mulai Copy'}
        </button>
      </div>
    </div>

    {#if mode === 'move'}
      <p class="rounded-lg border border-amber-300 bg-amber-50 px-3 py-2 text-xs text-amber-900 dark:border-amber-900 dark:bg-amber-950/50 dark:text-amber-200">
        Mode Move menyalin ke semua tujuan terlebih dahulu, lalu menghapus sumber per file hanya setelah semua tujuan selesai (atau cocok duplikat ukuran sama).
      </p>
    {:else if mode === 'sync'}
      <div class="space-y-2 rounded-lg border border-rose-300 bg-rose-50 px-3 py-2.5 text-xs text-rose-900 dark:border-rose-900 dark:bg-rose-950/50 dark:text-rose-200">
        <p>
          Mode Sync menyalin file baru, menimpa file yang ukurannya berbeda, dan <b>menghapus file ekstra</b> di dalam folder tujuan rclone/Workspace yang tidak ada di sumber hanya setelah seluruh salinan ke tujuan tersebut sukses. Untuk tujuan Telegram, hanya menyalin file yang belum ada tanpa menghapus pesan Telegram.
        </p>
        <label class="flex cursor-pointer items-center gap-2 font-semibold">
          <input type="checkbox" bind:checked={syncConfirmed} />
          <span>Saya paham Sync dapat menimpa file beda ukuran dan menghapus file ekstra di folder tujuan.</span>
        </label>
      </div>
    {/if}

    {#if previewError}<p role="alert" class="rounded-lg bg-rose-50 px-3 py-2 text-xs text-rose-700 dark:bg-rose-950 dark:text-rose-200">{previewError}</p>{/if}
    {#if submitError}<p role="alert" class="rounded-lg bg-rose-50 px-3 py-2 text-xs text-rose-700 dark:bg-rose-950 dark:text-rose-200">{submitError}</p>{/if}
    {#if submitNotice}<p role="status" class="rounded-lg bg-emerald-50 px-3 py-2 text-xs text-emerald-800 dark:bg-emerald-950 dark:text-emerald-200">{submitNotice}</p>{/if}

    {#if preview?.routes?.length}
      <div class="space-y-2 rounded-xl border border-[var(--line)] bg-[var(--surface-soft)] p-3" data-testid="transfer-route-preview">
        <div class="flex flex-wrap items-center justify-between gap-2 text-xs">
          <b>Pratinjau Rute ({preview.mode.toUpperCase()})</b>
          <span class="muted">Worker eksekusi: <b>{preview.worker}</b>{preview.worker_pinned ? ' (pinned)' : ''}</span>
        </div>
        <div class="space-y-1.5">
          {#each preview.routes as route (route.destination_id)}
            <div class="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[var(--line)] bg-[var(--panel-strong)] px-3 py-2 text-xs">
              <div class="min-w-0 flex-1">
                <p class="truncate font-mono font-semibold">{route.destination.label}</p>
                <p class="muted mt-0.5">{route.note}</p>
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
</section>
