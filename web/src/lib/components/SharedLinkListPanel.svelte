<script lang="ts">
  import { onDestroy, onMount, untrack } from 'svelte';
  import {
    ChevronDown,
    ChevronUp,
    FolderOpen,
    RefreshCw,
    RotateCcw,
    Trash2,
  } from '@lucide/svelte';
  import { api, post, remove } from '$lib/api';
  import { formatPikpakBytes } from '$lib/pikpak-explorer-utils';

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

  type SharedLinkFile = {
    file_key: string;
    file_name: string;
    relative_path: string;
    kind: string;
    size_bytes: number | null;
    status: string;
    worker: string;
    batch_id: string;
    task_ref: string;
    error_message: string;
    updated_at: string;
  };

  type SharedLinkDetail = SharedLinkSummary & {
    files: SharedLinkFile[];
  };

  type StatusFilter = 'all' | 'failed' | 'active' | 'pending' | 'complete';

  const ACTIVE_STATUSES = new Set(['queued', 'running']);
  const FAILED_STATUSES = new Set(['failed', 'cancelled']);
  const POLL_INTERVAL_MS = 10_000;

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
  let syncingDetail = $state(false);
  let detailError = $state('');
  let statusFilter = $state<StatusFilter>('all');
  let selectedFileKeys = $state<string[]>([]);

  let retryWorker = $state('');
  let retryDirectory = $state('');
  let retryRoute = $state<'non' | 'tor'>('non');
  let retrying = $state(false);
  let deletingId = $state('');

  let listSeq = 0;
  let detailSeq = 0;
  let pollTimer: ReturnType<typeof setInterval> | null = null;

  let enabledWorkers = $derived(workers.filter((w) => w.enabled !== false));

  let filteredFiles = $derived.by(() => {
    const items = detail?.files ?? [];
    if (statusFilter === 'all') return items;
    if (statusFilter === 'failed') return items.filter((f) => FAILED_STATUSES.has(f.status));
    if (statusFilter === 'active') return items.filter((f) => ACTIVE_STATUSES.has(f.status));
    if (statusFilter === 'pending') return items.filter((f) => f.status === 'pending');
    return items.filter((f) => f.status === 'complete');
  });

  let failedCount = $derived(
    (detail?.files ?? []).filter((f) => FAILED_STATUSES.has(f.status)).length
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

  function statusBadge(status: string): { label: string; cls: string } {
    switch (status) {
      case 'complete':
        return { label: 'Selesai', cls: 'bg-emerald-100 text-emerald-800 dark:bg-emerald-950 dark:text-emerald-200' };
      case 'failed':
        return { label: 'Gagal', cls: 'bg-rose-100 text-rose-800 dark:bg-rose-950 dark:text-rose-200' };
      case 'cancelled':
        return { label: 'Batal', cls: 'bg-amber-100 text-amber-800 dark:bg-amber-950 dark:text-amber-200' };
      case 'running':
        return { label: 'Berjalan', cls: 'bg-sky-100 text-sky-800 dark:bg-sky-950 dark:text-sky-200' };
      case 'queued':
        return { label: 'Antre', cls: 'bg-indigo-100 text-indigo-800 dark:bg-indigo-950 dark:text-indigo-200' };
      default:
        return { label: 'Belum', cls: 'bg-slate-200 text-slate-800 dark:bg-slate-800 dark:text-slate-200' };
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
      const query = sync ? '?sync=true' : '';
      const res = await api<{ item: SharedLinkDetail }>(
        `/shared-links/${encodeURIComponent(linkId)}${query}`
      );
      if (seq !== detailSeq || selectedLinkId !== linkId) return;
      detail = res.item;
      if (!retryWorker) {
        retryWorker = res.item.last_worker || enabledWorkers[0]?.name || '';
      }
      if (!retryDirectory) {
        retryDirectory = res.item.last_directory || '';
      }
      retryRoute = res.item.last_route === 'tor' ? 'tor' : 'non';
      links = links.map((l) => (l.link_id === res.item.link_id ? { ...l, ...res.item } : l));
      syncPollingState();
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
    if (selectedLinkId === link.link_id) {
      selectedLinkId = '';
      detail = null;
      selectedFileKeys = [];
      statusFilter = 'all';
      stopPolling();
      return;
    }
    selectedLinkId = link.link_id;
    detail = null;
    selectedFileKeys = [];
    statusFilter = link.failed_files > 0 ? 'failed' : 'all';
    retryWorker = link.last_worker || enabledWorkers[0]?.name || '';
    retryDirectory = link.last_directory || '';
    retryRoute = link.last_route === 'tor' ? 'tor' : 'non';
  }

  $effect(() => {
    const id = selectedLinkId;
    if (!id) return;
    untrack(() => {
      void loadDetail(id, true, false);
    });
  });

  function toggleFileSelection(fileKey: string) {
    if (selectedFileKeys.includes(fileKey)) {
      selectedFileKeys = selectedFileKeys.filter((k) => k !== fileKey);
    } else {
      selectedFileKeys = [...selectedFileKeys, fileKey];
    }
  }

  let retryableVisibleFiles = $derived(
    filteredFiles.filter((f) => FAILED_STATUSES.has(f.status))
  );

  function toggleSelectAllVisible() {
    const keys = retryableVisibleFiles.map((f) => f.file_key);
    const allSelected = keys.length > 0 && keys.every((k) => selectedFileKeys.includes(k));
    if (allSelected) {
      selectedFileKeys = selectedFileKeys.filter((k) => !keys.includes(k));
    } else {
      selectedFileKeys = Array.from(new Set([...selectedFileKeys, ...keys]));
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
        selectedFileKeys = [];
        stopPolling();
      }
      actionNotice = `Entry "${link.title}" dihapus dari daftar (file di workspace tidak disentuh).`;
    } catch (cause) {
      actionError = cause instanceof Error ? cause.message : 'Gagal menghapus entry shared link.';
    } finally {
      deletingId = '';
    }
  }

  async function triggerRetry(opts: { fileKeys?: string[]; includePending?: boolean }) {
    if (!detail || retrying) return;
    const worker = retryWorker.trim() || detail.last_worker;
    const directory = retryDirectory.trim() || detail.last_directory;
    if (!worker) {
      actionError = 'Pilih worker tujuan terlebih dahulu.';
      return;
    }
    if (!directory) {
      actionError = 'Isi folder tujuan terlebih dahulu.';
      return;
    }
    retrying = true;
    actionError = '';
    actionNotice = '';
    try {
      const payload: Record<string, unknown> = {
        worker,
        directory,
        route: retryRoute,
        include_pending: Boolean(opts.includePending),
      };
      if (detail.provider === 'pikpak' && (detail.account_id || activeAccount?.id)) {
        payload.account_id = detail.account_id || activeAccount?.id;
      }
      if (opts.fileKeys && opts.fileKeys.length > 0) {
        payload.file_keys = opts.fileKeys;
      }
      const res = await post<{ count: number; worker: string }>(
        `/shared-links/${encodeURIComponent(detail.link_id)}/retry`,
        payload
      );
      selectedFileKeys = [];
      actionNotice = `${res.count} file dikirim ulang ke worker ${res.worker}.`;
      onqueued?.({ worker: res.worker, provider: detail.provider, count: res.count });
      await loadDetail(detail.link_id, false, true);
    } catch (cause) {
      actionError = cause instanceof Error ? cause.message : 'Gagal mengirim ulang file.';
    } finally {
      retrying = false;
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

<section
  aria-label="Daftar Shared Link Tersimpan"
  class="space-y-3 rounded-2xl border border-[var(--line)] bg-[var(--panel-strong)] p-3.5 sm:p-4"
>
  <div class="flex flex-wrap items-center justify-between gap-2">
    <div>
      <h2 class="text-base font-extrabold">Shared Link Map (&gt; 6 GB &amp; Manual)</h2>
      <p class="muted text-xs">
        Folder berestimasi &gt; 6 GiB disimpan otomatis agar status file dan unduh ulang gagal selalu tersedia.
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
                <p class="muted text-xs">Memuat isi manifest…</p>
              {:else if detail}
                <div class="grid gap-2 rounded-lg border border-[var(--line)] bg-[var(--panel-strong)] p-2.5 sm:grid-cols-[11rem_1fr_7rem_auto]">
                  <label class="block text-[11px] font-bold">
                    Worker retry
                    <select
                      class="field mt-1 text-xs"
                      aria-label="Worker tujuan download ulang"
                      bind:value={retryWorker}
                    >
                      {#if detail.last_worker && !enabledWorkers.some((w) => w.name === detail?.last_worker)}
                        <option value={detail.last_worker} disabled>
                          {detail.last_worker} (nonaktif)
                        </option>
                      {/if}
                      {#each enabledWorkers as w (w.name)}
                        <option value={w.name}>{w.name}</option>
                      {/each}
                    </select>
                  </label>
                  <label class="block text-[11px] font-bold">
                    Folder tujuan
                    <input
                      class="field mt-1 text-xs"
                      type="text"
                      aria-label="Folder tujuan download ulang"
                      placeholder="/workspace/..."
                      bind:value={retryDirectory}
                    />
                  </label>
                  {#if detail.provider === 'bunkr' || detail.provider === 'vidoy' || detail.provider === 'ucdrive'}
                    <label class="block text-[11px] font-bold">
                      Rute
                      <select class="field mt-1 text-xs" aria-label="Rute jaringan" bind:value={retryRoute}>
                        <option value="non">Direct</option>
                        <option value="tor">Tor</option>
                      </select>
                    </label>
                  {:else}
                    <div class="flex items-end text-[11px] muted pb-2">
                      Default: <code>{detail.last_worker || '—'}</code>
                    </div>
                  {/if}
                  <div class="flex items-end gap-1.5">
                    <button
                      type="button"
                      class="button secondary px-2 py-1.5 text-xs"
                      disabled={syncingDetail}
                      onclick={() => detail && void loadDetail(detail.link_id, true, false)}
                    >
                      <RefreshCw size={12} />
                      {syncingDetail ? 'Sync…' : 'Sync'}
                    </button>
                  </div>
                </div>

                <div class="flex flex-wrap items-center justify-between gap-2">
                  <div class="flex flex-wrap items-center gap-1" role="group" aria-label="Filter status file">
                    <button
                      type="button"
                      class="button px-2 py-1 text-[11px] {statusFilter === 'all' ? 'primary' : 'secondary'}"
                      onclick={() => { statusFilter = 'all'; }}
                    >
                      Semua ({detail.files.length})
                    </button>
                    <button
                      type="button"
                      class="button px-2 py-1 text-[11px] {statusFilter === 'failed' ? 'primary' : 'secondary'}"
                      onclick={() => { statusFilter = 'failed'; }}
                    >
                      Gagal ({failedCount})
                    </button>
                    <button
                      type="button"
                      class="button px-2 py-1 text-[11px] {statusFilter === 'active' ? 'primary' : 'secondary'}"
                      onclick={() => { statusFilter = 'active'; }}
                    >
                      Aktif ({detail.active_files})
                    </button>
                    <button
                      type="button"
                      class="button px-2 py-1 text-[11px] {statusFilter === 'pending' ? 'primary' : 'secondary'}"
                      onclick={() => { statusFilter = 'pending'; }}
                    >
                      Belum ({detail.pending_files})
                    </button>
                    <button
                      type="button"
                      class="button px-2 py-1 text-[11px] {statusFilter === 'complete' ? 'primary' : 'secondary'}"
                      onclick={() => { statusFilter = 'complete'; }}
                    >
                      Selesai ({detail.completed_files})
                    </button>
                  </div>

                  <div class="flex flex-wrap items-center gap-1.5">
                    {#if selectedFileKeys.length > 0}
                      <button
                        type="button"
                        class="button secondary px-2.5 py-1 text-xs"
                        disabled={retrying}
                        onclick={() => void triggerRetry({ fileKeys: selectedFileKeys })}
                      >
                        <RotateCcw size={12} />
                        Download ulang terpilih ({selectedFileKeys.length})
                      </button>
                    {/if}
                    <button
                      type="button"
                      class="button primary px-2.5 py-1 text-xs"
                      disabled={retrying || failedCount === 0}
                      onclick={() => void triggerRetry({})}
                    >
                      <RotateCcw size={12} />
                      Download ulang gagal ({failedCount})
                    </button>
                  </div>
                </div>

                {#if filteredFiles.length === 0}
                  <p class="muted rounded-lg border border-dashed border-[var(--line)] p-3 text-center text-xs">
                    Tidak ada file pada filter ini.
                  </p>
                {:else}
                  <div class="overflow-x-auto rounded-lg border border-[var(--line)]">
                    <table class="w-full text-left text-xs">
                      <thead class="bg-[var(--panel-strong)] text-[11px] uppercase tracking-wide muted">
                        <tr>
                          <th class="w-8 px-2 py-1.5">
                            <input
                              type="checkbox"
                              aria-label="Pilih semua file gagal terlihat"
                              disabled={retryableVisibleFiles.length === 0}
                              checked={retryableVisibleFiles.length > 0 && retryableVisibleFiles.every((f) => selectedFileKeys.includes(f.file_key))}
                              onchange={toggleSelectAllVisible}
                            />
                          </th>
                          <th class="px-2 py-1.5">File</th>
                          <th class="px-2 py-1.5">Ukuran</th>
                          <th class="px-2 py-1.5">Status</th>
                          <th class="px-2 py-1.5">Worker</th>
                          <th class="px-2 py-1.5 text-right">Aksi</th>
                        </tr>
                      </thead>
                      <tbody class="divide-y divide-[var(--line)]">
                        {#each filteredFiles as file (file.file_key)}
                          <tr class="hover:bg-[var(--panel-strong)]/60">
                            <td class="px-2 py-1.5 align-top">
                              {#if FAILED_STATUSES.has(file.status)}
                                <input
                                  type="checkbox"
                                  aria-label={`Pilih ${file.file_name}`}
                                  checked={selectedFileKeys.includes(file.file_key)}
                                  onchange={() => toggleFileSelection(file.file_key)}
                                />
                              {/if}
                            </td>
                            <td class="px-2 py-1.5 align-top">
                              <div class="font-medium break-all">{file.relative_path || file.file_name}</div>
                              {#if file.error_message}
                                <details class="mt-1 text-[11px] text-rose-700 dark:text-rose-300">
                                  <summary class="cursor-pointer font-semibold">Lihat error</summary>
                                  <p class="mt-0.5 break-words font-mono">{file.error_message}</p>
                                </details>
                              {/if}
                            </td>
                            <td class="px-2 py-1.5 align-top whitespace-nowrap font-mono text-[11px]">
                              {formatBytes(file.size_bytes)}
                            </td>
                            <td class="px-2 py-1.5 align-top whitespace-nowrap">
                              <span class="rounded px-1.5 py-0.5 text-[10px] font-bold {statusBadge(file.status).cls}">
                                {statusBadge(file.status).label}
                              </span>
                            </td>
                            <td class="px-2 py-1.5 align-top whitespace-nowrap font-mono text-[11px]">
                              {file.worker || '—'}
                            </td>
                            <td class="px-2 py-1.5 align-top text-right whitespace-nowrap">
                              {#if FAILED_STATUSES.has(file.status)}
                                <button
                                  type="button"
                                  class="button secondary px-2 py-0.5 text-[11px]"
                                  disabled={retrying}
                                  onclick={() => void triggerRetry({ fileKeys: [file.file_key] })}
                                >
                                  Retry
                                </button>
                              {/if}
                            </td>
                          </tr>
                        {/each}
                      </tbody>
                    </table>
                  </div>
                {/if}
              {/if}
            </div>
          {/if}
        </article>
      {/each}
    </div>
  {/if}
</section>
