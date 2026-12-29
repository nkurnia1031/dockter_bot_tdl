<script lang="ts">
  import { onMount } from 'svelte';
  import { Modal } from 'flowbite-svelte';
  import { modalMotion } from '$lib/motion';
  import { api, post, remove } from '$lib/api';
  import { normalizeTdlChatRef } from '$lib/chatRef';
  import ExplorerPagination from '$lib/components/ExplorerPagination.svelte';
  import ExplorerSelectionBar from '$lib/components/ExplorerSelectionBar.svelte';
  import type { ExplorerEntry, ExplorerSizeFilter, ExplorerSortMode } from '$lib/explorer-selection';
  import { createExplorerSelection } from '$lib/explorer-selection.svelte';
  import { formatBytes, formatDate } from '$lib/presentation';
  import { session } from '$lib/session.svelte';
  import { profileOptionLabel, runtimeReadinessFor } from '$lib/profile-catalog';
  import JobTable from './JobTable.svelte';
  import {
    Activity,
    Archive,
    Boxes,
    CheckSquare,
    Download,
    FastForward,
    History,
    Play,
    RefreshCw,
    RotateCcw,
    Search,
    SlidersHorizontal,
    Trash2
  } from '@lucide/svelte';

  type Artifact = {
    id: string;
    filename: string;
    profile?: string;
    worker?: string;
    status: string;
    chat_ref?: string;
    label?: string;
    message_count?: number;
    media_count?: number;
    photo_count?: number;
    video_count?: number;
    json_bytes?: number;
    expected_media_bytes?: number;
    actual_downloaded_bytes?: number;
    error?: string;
    created_at?: string;
    completed_at?: string;
    archived_at?: string;
    available?: boolean | number;
    missing_at?: string;
  };
  type WorkspaceTab = 'artifacts' | 'jobs';
  type Tab = 'pending' | 'failed' | 'processing' | 'history' | 'archived';
  type ArtifactListQuery = { archived: boolean; status?: string; available?: boolean };

  const tabs: Array<{ key: Tab; label: string }> = [
    { key: 'pending', label: 'Pending' },
    { key: 'failed', label: 'Failed' },
    { key: 'processing', label: 'Sedang diproses' },
    { key: 'history', label: 'History' },
    { key: 'archived', label: 'Archived' }
  ];
  const terminal = ['downloaded', 'failed', 'deleted'];
  const wait = (milliseconds: number) => new Promise((resolve) => setTimeout(resolve, milliseconds));

  let {
    embedded = false,
    hideJobTable = false,
    exportJobId = '',
    onClearExportJobId,
    onJobSubmitted,
  }: {
    embedded?: boolean;
    hideJobTable?: boolean;
    exportJobId?: string;
    onClearExportJobId?: () => void;
    onJobSubmitted?: (info?: { message?: string }) => void;
  } = $props();

  let workspaceTab = $state<WorkspaceTab>('artifacts');
  let activeTab = $state<Tab>('pending');
  let artifacts = $state<Artifact[]>([]);
  let activeDownloadJobs = $state<Record<string, any>[]>([]);
  let pending = $state(false);
  let syncing = $state(false);
  let catalogRefreshing = $state(false);
  let advancedFiltersOpen = $state(false);
  let message = $state('');
  let profileFilter = $state('');
  let workerFilter = $state('');
  let labelFilter = $state('');
  let chatRefFilter = $state('');
  let localExportJobId = $state('');
  let confirm = $state<'delete' | 'purge' | null>(null);
  let generation = 0;
  let mounted = $state(false);
  let lastLoadedExportJobId = '';

  let activeExportJobId = $derived((exportJobId || localExportJobId).trim());

  let profileOptions = $derived(session.profileCatalog);
  let workerOptions = $derived(
    [...new Set([...session.workers.map((item) => item.name), ...artifacts.map((item) => item.worker || 'local')])].sort()
  );

  function isArtifactSelectable(item: Artifact): boolean {
    return Boolean(item.available ?? true) && ['pending', 'failed'].includes(item.status);
  }

  function artifactToExplorerEntry(item: Artifact): ExplorerEntry<Artifact> {
    const mediaBytes = item.actual_downloaded_bytes ?? item.expected_media_bytes;
    const hasKnownMediaBytes = typeof mediaBytes === 'number' && Number.isFinite(mediaBytes) && mediaBytes > 0;
    const normalizedChatRef = normalizeTdlChatRef(item.chat_ref || '');
    const chatRefText = normalizedChatRef || (item.chat_ref || '').replace(/^@+/, '');
    return {
      id: item.id,
      name: item.filename,
      kind: 'file',
      size: hasKnownMediaBytes ? mediaBytes : null,
      sizeKnown: hasKnownMediaBytes,
      modifiedAt: item.completed_at || item.created_at || null,
      selectable: isArtifactSelectable(item),
      searchText: [item.label || '', chatRefText].filter(Boolean).join(' '),
      raw: item
    };
  }

  function matchesArtifactFilters(entry: ExplorerEntry<Artifact>): boolean {
    const item = entry.raw!;
    const label = (item.label || '').toLocaleLowerCase();
    const normalizedChatRef = normalizeTdlChatRef(item.chat_ref || '');
    const chatRef = (normalizedChatRef || (item.chat_ref || '').replace(/^@+/, '')).toLocaleLowerCase();
    const normalizedFilter =
      normalizeTdlChatRef(chatRefFilter) || chatRefFilter.trim().replace(/^@+/, '').toLocaleLowerCase();
    const matchesMetadata =
      (!profileFilter || item.profile === profileFilter) &&
      (!workerFilter || (item.worker || 'local') === workerFilter) &&
      (!labelFilter.trim() || label.includes(labelFilter.trim().toLocaleLowerCase())) &&
      (!chatRefFilter.trim() || chatRef.includes(normalizedFilter));
    if (!matchesMetadata) return false;
    return activeTab === 'pending'
      ? Boolean(item.available ?? true) && ['pending', 'failed'].includes(item.status)
      : activeTab === 'failed'
        ? Boolean(item.available ?? true) && item.status === 'failed'
        : activeTab === 'processing'
          ? Boolean(item.available ?? true) && item.status === 'processing'
          : activeTab === 'history'
            ? !item.archived_at && (terminal.includes(item.status) || item.available === false || item.available === 0)
            : Boolean(item.archived_at) || item.status === 'archived';
  }

  let explorerEntries = $derived(artifacts.map(artifactToExplorerEntry));
  const selection = createExplorerSelection<Artifact>(() => explorerEntries, {
    initialPageSize: 20,
    initialSortMode: 'modified_desc',
    foldersFirst: false,
    predicate: matchesArtifactFilters,
    formatBytes,
    canInteract: () => !pending && !syncing
  });

  function downloadReadiness(item: Artifact) {
    return runtimeReadinessFor(session.runtimeReadiness, item.profile || null, item.worker || 'local', 'download');
  }
  let visible = $derived(selection.visibleEntries.map((entry) => entry.raw!));
  let selectable = $derived(selection.selectableEntries.map((entry) => entry.raw!));
  let selectedItems = $derived(selection.selectedEntries.map((entry) => entry.raw!));
  let paginated = $derived(selection.pageEntries.map((entry) => entry.raw!));
  let hasAdvancedFilterValues = $derived(Boolean(labelFilter.trim() || chatRefFilter.trim()));
  let leadActiveJob = $derived(activeDownloadJobs[0] || null);

  function queriesForTab(tab: Tab): ArtifactListQuery[] {
    if (tab === 'pending')
      return [
        { archived: false, status: 'pending' },
        { archived: false, status: 'failed' }
      ];
    if (tab === 'failed') return [{ archived: false, status: 'failed' }];
    if (tab === 'processing') return [{ archived: false, status: 'processing' }];
    if (tab === 'history')
      return [
        { archived: false, status: 'downloaded' },
        { archived: false, status: 'failed' },
        { archived: false, status: 'deleted' },
        { archived: false, available: false }
      ];
    return [{ archived: true }];
  }

  async function loadArtifacts(query: ArtifactListQuery, request: number): Promise<Artifact[]> {
    const params = new URLSearchParams({ scope: 'global', limit: '200', offset: '0', archived: String(query.archived) });
    if (query.status) params.set('status', query.status);
    if (query.available !== undefined) params.set('available', String(query.available));
    if (profileFilter) params.set('profile', profileFilter);
    if (workerFilter) params.set('worker', workerFilter);
    if (labelFilter.trim()) params.set('label', labelFilter.trim());
    if (chatRefFilter.trim()) params.set('chat_ref', chatRefFilter.trim());
    if (activeExportJobId) params.set('export_job_id', activeExportJobId);
    const page = await api<{ items: Artifact[]; total?: number }>(`/downloads/artifacts?${params}`);
    if (request !== generation) return [];
    return page.items || [];
  }

  async function load(request = generation) {
    const pages = await Promise.all(queriesForTab(activeTab).map((query) => loadArtifacts(query, request)));
    if (request !== generation) return;
    const byId = new Map<string, Artifact>();
    for (const item of pages.flat()) byId.set(item.id, item);
    artifacts = [...byId.values()].sort((left, right) => {
      const leftCreated = Date.parse(left.created_at || '') || 0;
      const rightCreated = Date.parse(right.created_at || '') || 0;
      return rightCreated - leftCreated || right.id.localeCompare(left.id);
    });
    selection.pruneSelection();
  }

  async function refreshCatalog() {
    if (catalogRefreshing) return;
    catalogRefreshing = true;
    message = '';
    const request = ++generation;
    try {
      await Promise.all([load(request), session.refreshProfileCatalog()]);
      if (request === generation) message = 'Katalog unduhan dan status profil diperbarui.';
    } catch (cause) {
      if (request === generation)
        message = cause instanceof Error ? cause.message : 'Katalog unduhan gagal diperbarui.';
    } finally {
      catalogRefreshing = false;
    }
  }

  async function start(ids: string[], priority: 'normal' | 'next' = 'normal') {
    if (!ids.length) return;
    pending = true;
    try {
      const result = await post<{ groups?: Array<{ profile: string; worker: string; job_id: string }> }>(
        '/downloads/batch',
        { artifact_ids: ids, priority }
      );
      selection.clearSelection();
      message = `${ids.length} artifact dikelompokkan otomatis berdasarkan profile-worker dan masuk antrean.${result.groups?.length ? ` ${result.groups.length} job dibuat.` : ''}`;
      if (hideJobTable) {
        onJobSubmitted?.({ message });
      } else {
        workspaceTab = 'jobs';
      }
      await load();
    } catch (cause) {
      message = cause instanceof Error ? cause.message : 'Download gagal dibuat.';
    } finally {
      pending = false;
    }
  }

  async function startAll() {
    await start(selectable.map((item) => item.id));
  }

  async function deleteSelected() {
    const ids = selection.selectedIds;
    if (!ids.length) return;
    pending = true;
    try {
      await post('/downloads/artifacts/actions/delete', { artifact_ids: ids });
      message = `Permintaan hapus dikirim untuk ${ids.length} artifact.`;
      selection.clearSelection();
      await load();
    } catch (cause) {
      message = cause instanceof Error ? cause.message : 'Artifact gagal dihapus.';
    } finally {
      pending = false;
    }
  }

  async function clearFailed() {
    pending = true;
    try {
      const result = await post<{ jobs?: unknown[] }>('/downloads/clear-failed?scope=global');
      message = `Artifact failed dibersihkan pada ${result.jobs?.length || 0} origin.`;
      await load();
    } catch (cause) {
      message = cause instanceof Error ? cause.message : 'Clear failed gagal.';
    } finally {
      pending = false;
    }
  }

  async function reconcile() {
    const request = ++generation;
    syncing = true;
    pending = true;
    selection.clearSelection();
    message = 'Menyinkronkan inventory seluruh profile-worker...';
    try {
      const params = new URLSearchParams({ scope: 'global' });
      if (profileFilter) params.set('profile', profileFilter);
      if (workerFilter) params.set('worker', workerFilter);
      const result = await post<{ jobs?: Array<{ id: string }>; id?: string }>(
        `/downloads/artifacts/reconcile?${params}`
      );
      const jobs = result.jobs || (result.id ? [{ id: result.id }] : []);
      while (jobs.length && request === generation) {
        const states = await Promise.all(
          jobs.map((item) => api<{ status: string; error?: { message?: string } }>(`/jobs/${item.id}`))
        );
        const finished = states.filter((item) => ['succeeded', 'failed', 'cancelled'].includes(item.status));
        if (finished.length === states.length) {
          const failed = finished.find((item) => item.status !== 'succeeded');
          if (failed) throw new Error(failed.error?.message || 'Inventory worker gagal.');
          break;
        }
        await wait(800);
      }
      await load(request);
      if (request === generation) message = '';
    } catch (cause) {
      if (request === generation)
        message = cause instanceof Error ? cause.message : 'Inventory gagal disinkronkan.';
    } finally {
      if (request === generation) {
        syncing = false;
        pending = false;
      }
    }
  }

  async function archive(item: Artifact) {
    await post(`/downloads/artifacts/${item.id}/archive`);
    await load();
  }

  async function restore(item: Artifact) {
    await post(`/downloads/artifacts/${item.id}/restore`);
    await load();
  }

  async function destructive() {
    if (confirm === 'delete') await deleteSelected();
    if (confirm === 'purge') for (const item of selectedItems) await remove(`/downloads/artifacts/${item.id}`);
    confirm = null;
    selection.clearSelection();
    await load();
  }

  async function changeFilter() {
    const request = ++generation;
    artifacts = [];
    confirm = null;
    message = '';
    selection.resetForFolderChange();
    syncing = false;
    pending = true;
    try {
      await load(request);
    } catch (cause) {
      if (request === generation) message = cause instanceof Error ? cause.message : 'Artifact gagal dimuat.';
    } finally {
      if (request === generation) pending = false;
    }
  }

  function clearExportJobFilter() {
    localExportJobId = '';
    if (onClearExportJobId) {
      onClearExportJobId();
      return;
    }
    if (typeof window !== 'undefined') {
      const url = new URL(window.location.href);
      url.searchParams.delete('export_job_id');
      window.history.replaceState(window.history.state, '', `${url.pathname}${url.search}${url.hash}`);
    }
    if (lastLoadedExportJobId !== '') {
      lastLoadedExportJobId = '';
      void changeFilter();
    }
  }

  $effect(() => {
    if (!mounted) return;
    if (activeExportJobId !== lastLoadedExportJobId) {
      lastLoadedExportJobId = activeExportJobId;
      void changeFilter();
    }
  });

  onMount(() => {
    let disposed = false;
    mounted = true;
    if (!exportJobId && typeof window !== 'undefined') {
      localExportJobId = new URLSearchParams(window.location.search).get('export_job_id')?.trim() || '';
    }
    lastLoadedExportJobId = activeExportJobId;
    void session.refreshProfileCatalog();
    const onJobFinished = () => {
      void session.refreshProfileCatalog();
    };
    window.addEventListener('tme3:job-finished', onJobFinished);
    void (async () => {
      try {
        await load();
      } catch (cause) {
        if (!disposed) message = cause instanceof Error ? cause.message : 'Artifact gagal dimuat.';
      }
    })();
    return () => {
      disposed = true;
      mounted = false;
      generation += 1;
      window.removeEventListener('tme3:job-finished', onJobFinished);
    };
  });
</script>

<svelte:window
  onpointerup={selection.stopDragSelect}
  onpointercancel={selection.stopDragSelect}
  onblur={selection.stopDragSelect}
/>

<div class={hideJobTable ? 'flex h-full min-h-0 flex-1 flex-col gap-2 overflow-hidden' : embedded ? 'flex flex-col gap-2 md:h-[calc(100vh-11rem)] md:overflow-hidden' : 'flex flex-col gap-2 md:h-[calc(100vh-5.5rem)] md:overflow-hidden'}>
  <!-- Compact 1-Row Header & Top-Level Workspace Tabs (PikPak / Rclone Principle) -->
  {#if !hideJobTable}
  <header class="flex shrink-0 flex-wrap items-center justify-between gap-2">
    {#if !embedded}
      <div class="flex items-center gap-2.5">
        <div class="page-icon !h-9 !w-9"><Boxes size={18} /></div>
        <div>
          <p class="eyebrow text-[10px]">DOWNLOAD</p>
          <h1 class="text-xl font-black tracking-tight sm:text-2xl">Download manager</h1>
        </div>
      </div>
    {/if}

    <div
      role="tablist"
      aria-label="Navigasi Download"
      class="inline-flex items-center gap-1 rounded-xl border border-[var(--line)] bg-[var(--panel)] p-0.5"
    >
      <button
        type="button"
        role="tab"
        aria-selected={workspaceTab === 'artifacts'}
        class={`inline-flex items-center gap-1.5 rounded-lg px-2.5 py-1 text-xs font-bold transition-colors ${
          workspaceTab === 'artifacts'
            ? 'bg-[var(--brand-soft)] text-[var(--brand)] shadow-sm'
            : 'muted hover:text-[var(--ink)]'
        }`}
        onclick={() => {
          workspaceTab = 'artifacts';
        }}
      >
        <Boxes size={13} />
        <span>Antrean &amp; Artifact</span>
        <span class="rounded-full bg-[var(--panel-strong)] px-1.5 py-0.2 text-[11px] font-mono">
          {visible.length}
        </span>
      </button>
      <button
        type="button"
        role="tab"
        aria-selected={workspaceTab === 'jobs'}
        class={`inline-flex items-center gap-1.5 rounded-lg px-2.5 py-1 text-xs font-bold transition-colors ${
          workspaceTab === 'jobs'
            ? 'bg-[var(--brand-soft)] text-[var(--brand)] shadow-sm'
            : 'muted hover:text-[var(--ink)]'
        }`}
        onclick={() => {
          workspaceTab = 'jobs';
        }}
      >
        <Activity size={13} />
        <span>Monitor Job</span>
        {#if activeDownloadJobs.length > 0}
          <span class="rounded-full bg-sky-600 px-1.5 py-0.2 text-[11px] font-bold text-white">
            {activeDownloadJobs.length}
          </span>
        {/if}
      </button>
    </div>
  </header>
  {/if}

  {#if activeExportJobId}
    <div
      class="flex shrink-0 flex-wrap items-center justify-between gap-2 rounded-xl border border-violet-500/30 bg-violet-500/10 px-2.5 py-1.5 text-xs"
      role="status"
      aria-label="Filter hasil Export aktif"
    >
      <span>
        <b>Hasil Export</b> <span class="font-mono">#{activeExportJobId.slice(0, 8)}</span>
      </span>
      <button
        type="button"
        class="button secondary !min-h-0 !px-2 !py-0.5 text-[11px]"
        onclick={clearExportJobFilter}
      >
        Hapus filter
      </button>
    </div>
  {/if}

  <!-- Compact 1-Line Active Job Bar when viewing Artifacts -->
  {#if workspaceTab === 'artifacts' && activeDownloadJobs.length > 0}
    <div
      class="flex shrink-0 flex-wrap items-center justify-between gap-2 rounded-xl border border-sky-500/30 bg-sky-500/10 px-2.5 py-1.5 text-xs"
      role="status"
      aria-label="Ringkasan job download aktif"
    >
      <div class="flex min-w-0 items-center gap-2">
        <span class="inline-block h-2 w-2 shrink-0 animate-pulse rounded-full bg-sky-400"></span>
        <b class="text-sky-200">{activeDownloadJobs.length} job download berjalan</b>
        {#if leadActiveJob}
          <span class="muted truncate font-mono">
            · {leadActiveJob.profile || '-'} @ {leadActiveJob.worker || 'local'}
            {#if leadActiveJob.progress?.batch?.name}
              · {leadActiveJob.progress.batch.name}
            {/if}
          </span>
        {/if}
      </div>
      <button
        type="button"
        class="button secondary !min-h-0 !px-2 !py-0.5 text-[11px]"
        onclick={() => {
          workspaceTab = 'jobs';
        }}
      >
        <Activity size={12} /> Buka Monitor Job
      </button>
    </div>
  {/if}

  {#if message}
    <p class="shrink-0 rounded-xl bg-[var(--brand-soft)] px-2.5 py-1.5 text-xs">{message}</p>
  {/if}

  <!-- TAB 1: Antrean & Artifact (Viewport-Locked Internal Scroll) -->
  {#if workspaceTab === 'artifacts'}
    <section class="card flex min-h-0 flex-1 flex-col overflow-hidden" aria-label="Antrean dan katalog artifact">
      <!-- Compact Toolbar + 1-Row Filter -->
      <div class="shrink-0 border-b border-[var(--line)] px-2.5 py-2 sm:px-3">
        <div class="flex flex-wrap items-center justify-between gap-1.5">
          <div class="flex max-w-full gap-0.5 overflow-x-auto rounded-lg bg-[var(--brand-soft)] p-0.5">
            {#each tabs as tab}
              <button
                type="button"
                class={`rounded-md px-2 py-1 text-xs font-bold ${
                  activeTab === tab.key ? 'bg-[var(--panel-strong)] shadow-sm' : 'muted'
                }`}
                onclick={() => {
                  if (activeTab !== tab.key) {
                    activeTab = tab.key;
                    selection.clearSelection();
                    void changeFilter();
                  }
                }}
              >
                {tab.label}
              </button>
            {/each}
          </div>

          <div class="flex flex-wrap gap-1">
            <button
              type="button"
              class="button secondary !min-h-0 !px-2 !py-1 text-[11px]"
              onclick={refreshCatalog}
              disabled={catalogRefreshing || pending || syncing}
              aria-label="Refresh katalog unduhan"
            >
              <RefreshCw class={catalogRefreshing ? 'animate-spin' : ''} size={13} /> Refresh katalog
            </button>
            <button
              type="button"
              class="button secondary !min-h-0 !px-2 !py-1 text-[11px]"
              onclick={reconcile}
              disabled={pending}
            >
              <RefreshCw class={syncing ? 'animate-spin' : ''} size={13} /> Reconcile global
            </button>
            {#if activeTab === 'pending' || activeTab === 'failed'}
              <button
                type="button"
                class="button secondary !min-h-0 !px-2 !py-1 text-[11px]"
                onclick={clearFailed}
                disabled={pending || syncing}
              >
                <Trash2 size={13} /> Clear failed
              </button>
              <button
                type="button"
                class="button secondary !min-h-0 !px-2 !py-1 text-[11px]"
                onclick={startAll}
                disabled={pending || syncing || !selectable.length}
              >
                <Play size={13} /> Mulai semua
              </button>
            {/if}
          </div>
        </div>

        <!-- Compact Responsive Filter Bar + Quick Search + Size + Sort -->
        <div class="mt-2 grid gap-1.5 sm:grid-cols-2 md:grid-cols-4 xl:grid-cols-[minmax(0,1.25fr)_minmax(0,.95fr)_minmax(0,.95fr)_auto_auto_auto_auto_auto]">
          <label class="text-[10px] font-bold uppercase text-[var(--muted)]">
            Cari cepat
            <div class="relative mt-0.5">
              <Search size={12} class="pointer-events-none absolute left-2 top-1/2 -translate-y-1/2 text-[var(--muted)]" />
              <input
                class="field !py-1 !pl-6 text-xs"
                aria-label="Cari cepat artifact"
                value={selection.query}
                oninput={(event) => selection.setQuery(event.currentTarget.value)}
                placeholder="Nama file, label, chat..."
              />
            </div>
          </label>
          <label class="text-[10px] font-bold uppercase text-[var(--muted)]">
            Profile
            <select class="field mt-0.5 !py-1 text-xs" bind:value={profileFilter} onchange={changeFilter}>
              <option value="">Semua profile</option>
              {#each profileOptions as item}
                <option value={item.name}>{profileOptionLabel(item)}</option>
              {/each}
            </select>
          </label>
          <label class="text-[10px] font-bold uppercase text-[var(--muted)]">
            Worker / VPS
            <select class="field mt-0.5 !py-1 text-xs" bind:value={workerFilter} onchange={changeFilter}>
              <option value="">Semua worker</option>
              {#each workerOptions as value}
                <option value={value}>{value}</option>
              {/each}
            </select>
          </label>
          <label class="text-[10px] font-bold uppercase text-[var(--muted)]">
            Ukuran
            <select
              class="field mt-0.5 !py-1 text-xs"
              aria-label="Filter ukuran artifact"
              value={selection.sizeFilter}
              onchange={(event) => selection.setSizeFilter(event.currentTarget.value as ExplorerSizeFilter)}
            >
              <option value="all">Semua</option>
              <option value="small">&lt; 100 MB</option>
              <option value="medium">100 MB – 1 GB</option>
              <option value="large">&gt; 1 GB</option>
            </select>
          </label>
          <label class="text-[10px] font-bold uppercase text-[var(--muted)]">
            Urutkan
            <select
              class="field mt-0.5 !py-1 text-xs"
              aria-label="Urutkan artifact"
              value={selection.sortMode}
              onchange={(event) => selection.setSortMode(event.currentTarget.value as ExplorerSortMode)}
            >
              <option value="modified_desc">Terbaru</option>
              <option value="modified_asc">Terlama</option>
              <option value="name_asc">Nama A→Z</option>
              <option value="name_desc">Nama Z→A</option>
              <option value="size_desc">Ukuran Terbesar</option>
              <option value="size_asc">Ukuran Terkecil</option>
            </select>
          </label>
          <button
            type="button"
            class={`button secondary !min-h-0 self-end !px-2 !py-1 text-[11px] ${
              advancedFiltersOpen || hasAdvancedFilterValues ? 'border-[var(--brand)] text-[var(--brand)]' : ''
            }`}
            onclick={() => {
              advancedFiltersOpen = !advancedFiltersOpen;
            }}
            aria-expanded={advancedFiltersOpen}
          >
            <SlidersHorizontal size={13} />
            <span>Filter lanjutan{hasAdvancedFilterValues ? ' ●' : ''}</span>
          </button>
          <button
            type="button"
            class={`button secondary !min-h-0 self-end !px-2 !py-1 text-[11px] ${
              selection.allPageSelected ? 'border-[var(--brand)] text-[var(--brand)]' : ''
            }`}
            onclick={selection.toggleSelectCurrentPage}
            disabled={pending || syncing || !selection.pageSelectableEntries.length}
          >
            <CheckSquare size={13} /> {selection.allPageSelected ? 'Batal halaman ini' : `Pilih halaman ini (${selection.pageSelectableEntries.length})`}
          </button>
          <button
            type="button"
            class="button secondary !min-h-0 self-end !px-2 !py-1 text-[11px]"
            onclick={selection.toggleSelectAllMatching}
            disabled={pending || syncing || !selectable.length}
          >
            <CheckSquare size={13} /> {selection.allVisibleSelected ? 'Clear selection' : 'Select all'}
          </button>
        </div>

        {#if advancedFiltersOpen}
          <div class="mt-1.5 grid gap-1.5 border-t border-[var(--line)] pt-1.5 sm:grid-cols-2">
            <label class="text-[10px] font-bold uppercase text-[var(--muted)]">
              Label
              <input
                class="field mt-0.5 !py-1 text-xs"
                bind:value={labelFilter}
                onchange={changeFilter}
                placeholder="Cari label"
              />
            </label>
            <label class="text-[10px] font-bold uppercase text-[var(--muted)]">
              Referensi chat
              <input
                class="field mt-0.5 !py-1 text-xs"
                bind:value={chatRefFilter}
                onchange={changeFilter}
                placeholder="@username, link, ID, atau telepon"
              />
            </label>
          </div>
        {/if}
      </div>

      <!-- Sticky Selection Action Bar -->
      <ExplorerSelectionBar
        summary={selection.selectionSummary}
        itemLabel="artifact"
        sizePrefix="Est. "
        sticky={false}
        variant="violet"
        testId="downloads-selection-bar"
        disabled={pending || syncing}
        onclear={selection.clearSelection}
      >
        {#snippet actions()}
          <button type="button" class="button !min-h-0 !px-2.5 !py-1 text-xs" onclick={() => start(selection.selectedIds)} disabled={pending || syncing}>
            <Download size={13} /> Mulai terpilih
          </button>
          <button
            type="button"
            class="button secondary !min-h-0 !px-2.5 !py-1 text-xs"
            onclick={() => start(selection.selectedIds, 'next')}
            disabled={pending || syncing}
          >
            <FastForward size={13} /> Berikutnya
          </button>
          <button
            type="button"
            class="button danger !min-h-0 !px-2.5 !py-1 text-xs"
            onclick={() => (confirm = 'delete')}
            disabled={pending || syncing}
          >
            <Trash2 size={13} /> Hapus terpilih
          </button>
        {/snippet}
      </ExplorerSelectionBar>

      <!-- Internal Viewport-Locked Unified Responsive List (1-Row Grid >= md, Compact 2-Line < md) -->
      <div class={`min-h-0 flex-1 overflow-y-auto ${selection.dragging ? 'select-none' : ''}`}>
        <div class="sticky top-0 z-10 hidden border-b border-[var(--line)] bg-[var(--panel-strong)] px-2.5 py-1.5 text-[10px] font-bold uppercase text-[var(--muted)] md:grid md:grid-cols-[1.75rem_minmax(0,2fr)_minmax(0,1.1fr)_minmax(0,1.1fr)_6.5rem_5.5rem] md:items-center md:gap-2">
          <button
            type="button"
            class={`inline-flex h-4 w-4 items-center justify-center rounded border text-[10px] font-bold transition-colors ${
              selection.allPageSelected
                ? 'border-[var(--brand)] bg-[var(--brand)] text-white'
                : 'border-[var(--line)] bg-[var(--panel)] text-transparent hover:border-[var(--brand)]'
            }`}
            aria-label="Pilih semua di halaman ini"
            title="Pilih semua di halaman ini (tips: Shift+Klik atau klik & seret untuk pilih banyak)"
            disabled={pending || syncing || !selection.pageSelectableEntries.length}
            onclick={selection.toggleSelectCurrentPage}
          >
            ✓
          </button>
          <span>Artifact</span>
          <span>Origin</span>
          <span>Media &amp; Ukuran</span>
          <span>Status</span>
          <span class="text-right">Aksi</span>
        </div>

        <ul class="divide-y divide-[var(--line)]">
          {#each paginated as item (item.id)}
            {@const isSelected = selection.isSelected(item.id)}
            <li
              class={`px-2.5 py-1.5 text-xs transition-colors md:grid md:grid-cols-[1.75rem_minmax(0,2fr)_minmax(0,1.1fr)_minmax(0,1.1fr)_6.5rem_5.5rem] md:items-center md:gap-2 ${
                isSelected ? 'bg-violet-500/12' : 'hover:bg-[var(--brand-soft)]/35'
              } ${isArtifactSelectable(item) ? 'cursor-pointer' : ''}`}
              data-testid="downloads-artifact-row"
              data-selected={isSelected ? 'true' : 'false'}
              onpointerdown={(event) => selection.handleRowPointerDown(item.id, event)}
              onpointerenter={() => selection.handleRowPointerEnter(item.id)}
            >
              <!-- Checkbox + Filename (row 1 on narrow, col 1-2 on desktop) -->
              <div class="flex items-center gap-2 md:contents">
                <input
                  type="checkbox"
                  class="shrink-0"
                  checked={isSelected}
                  disabled={pending || syncing || !isArtifactSelectable(item)}
                  onclick={(event) => selection.handleCheckboxClick(item.id, event)}
                />
                <div class="min-w-0 flex-1">
                  <b class="block truncate text-xs font-semibold text-[var(--ink)]" title={item.filename}>{item.filename}</b>
                  <p class="muted truncate text-[11px]">
                    {item.label || item.chat_ref || '-'} · {formatDate(item.completed_at || item.created_at)}
                  </p>
                  {#if item.error}
                    <p class="mt-0.5 truncate text-[11px] text-rose-500" title={item.error}>{item.error}</p>
                  {/if}
                </div>
              </div>

              <!-- Origin + Media + Status + Action (compact row 2 on narrow, cols 3-6 on desktop) -->
              <div class="mt-1 flex flex-wrap items-center justify-between gap-2 pl-6 md:contents">
                <div class="flex min-w-0 items-center gap-1.5 md:block">
                  <span class="badge !text-[10px]">{item.profile || '-'}</span>
                  <div class="muted truncate text-[10px] md:mt-0.5" title={item.worker || 'local'}>
                    {item.worker || 'local'}
                  </div>
                </div>

                <div class="flex items-center gap-1.5 md:block">
                  <b class="font-mono text-xs">{formatBytes(item.actual_downloaded_bytes ?? item.expected_media_bytes ?? item.json_bytes)}</b>
                  <div class="muted text-[10px]">
                    {item.message_count ?? '?'} pesan · {item.media_count ?? '?'} media
                    {#if item.photo_count !== undefined || item.video_count !== undefined}
                      ({item.photo_count ?? 0}F/{item.video_count ?? 0}V)
                    {/if}
                  </div>
                </div>

                <div class="flex flex-wrap items-center gap-1">
                  <span class={`badge !text-[10px] ${item.status}`}>{item.status}</span>
                  {#if !(item.available ?? true)}
                    <span class="badge failed !text-[10px]">File tidak tersedia</span>
                  {/if}
                  {#if ['pending', 'failed'].includes(item.status) && downloadReadiness(item).status !== 'ready'}
                    <span class="badge !text-[10px]" title={downloadReadiness(item).reason_code}>Scan terakhir: belum siap</span>
                  {/if}
                </div>

                <div class="flex justify-end gap-1">
                  {#if activeTab === 'archived'}
                    <button type="button" class="button secondary !min-h-0 !px-2 !py-0.5 text-[11px]" onclick={() => restore(item)}>
                      <RotateCcw size={12} /> Restore
                    </button>
                    <button
                      type="button"
                      class="button danger !min-h-0 !px-2 !py-0.5 text-[11px]"
                      onclick={() => {
                        selection.setSelectedIds([item.id]);
                        confirm = 'purge';
                      }}
                    >
                      <Trash2 size={12} /> Purge
                    </button>
                  {:else if activeTab === 'history' && item.status === 'downloaded'}
                    <button type="button" class="button secondary !min-h-0 !px-2 !py-0.5 text-[11px]" onclick={() => archive(item)}>
                      <Archive size={12} /> Archive
                    </button>
                  {:else if ['pending', 'failed'].includes(item.status) && Boolean(item.available ?? true)}
                    <button
                      type="button"
                      class="button secondary !min-h-0 !px-2 !py-0.5 text-[11px]"
                      onclick={() => start([item.id])}
                      disabled={pending || syncing}
                    >
                      <Play size={12} /> Mulai
                    </button>
                  {:else}
                    <span class="muted text-[11px]">-</span>
                  {/if}
                </div>
              </div>
            </li>
          {:else}
            <li class="py-10 text-center">
              <History class="mx-auto mb-2 text-violet-400" />
              <b class="text-xs">
                {activeExportJobId
                  ? `Tidak ada artifact yang cocok untuk Export #${activeExportJobId.slice(0, 8)} pada status ini.`
                  : 'Tidak ada artifact pada tab ini.'}
              </b>
            </li>
          {/each}
        </ul>
      </div>

      <!-- Pinned Pagination Footer (Always visible without page scroll) -->
      {#if visible.length > 0}
        <footer
          class="shrink-0 border-t border-[var(--line)] bg-[var(--panel-strong)] px-2.5 py-1.5"
          aria-label="Navigasi halaman artifact"
        >
          <ExplorerPagination
            pagination={selection.pagination}
            pageSizeOptions={[10, 20, 50, 100, 0]}
            prevLabel="← Sebelumnya"
            nextLabel="Berikutnya →"
            pageLabelPrefix="Hal"
            showNavWhenSinglePage={false}
            onpagechange={selection.setPage}
            onpagesizechange={selection.setPageSize}
          />
        </footer>
      {/if}
    </section>
  {/if}

  <!-- TAB 2: Monitor Job (Always Mounted for Live Badge + Zero-Lag Switch, Viewport-Locked Scroll) -->
  {#if !hideJobTable}
    <div class={workspaceTab === 'jobs' ? 'min-h-0 flex-1 overflow-y-auto pr-0.5' : 'hidden'}>
      <JobTable
        kind="download"
        title="Progress & riwayat download"
        scope="global"
        onActiveJobsChange={(items) => {
          activeDownloadJobs = items;
        }}
      />
    </div>
  {/if}
</div>

<Modal
  class="themed-modal"
  transition={modalMotion}
  transitionParams={{ y: 10, duration: 220 }}
  open={Boolean(confirm)}
  onclose={() => (confirm = null)}
  title={confirm === 'purge' ? 'Purge metadata?' : 'Hapus file artifact terpilih?'}
  size="sm"
>
  <p>
    {confirm === 'purge'
      ? 'Metadata akan dihapus permanen.'
      : 'File JSON pending/failed pada worker asal akan dihapus, metadata history tetap dipertahankan.'}
  </p>
  <div class="mt-5 flex justify-end gap-2">
    <button class="button secondary" onclick={() => (confirm = null)}>Batal</button>
    <button class="button danger" onclick={destructive}>Lanjutkan</button>
  </div>
</Modal>
