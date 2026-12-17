<script lang="ts">
  import { untrack } from 'svelte';
  import { goto } from '$app/navigation';
  import { api, post } from '$lib/api';
  import { formatBytes } from '$lib/presentation';
  import {
    resolvePikpakWorkspaceTarget,
  } from '$lib/pikpak-explorer-utils';
  import {
    detectQuickDownloadProvider,
    providerDisplayLabel,
    quickDownload,
    type QuickDownloadProvider,
    type QuickDownloadResult,
    type ResolvedProvider,
  } from '$lib/quick-download.svelte';
  import WorkspaceExplorer from './WorkspaceExplorer.svelte';
  import {
    ArrowLeft,
    ArrowRight,
    Download,
    ExternalLink,
    FileText,
    Folder,
    Link2,
    Lock,
    RefreshCw,
    Search,
    X,
  } from '@lucide/svelte';

  type WorkerOption = { name: string; enabled?: boolean };
  type PikpakAccountOption = { id: string; email?: string; label?: string; status?: string };
  type AriaPreviewFile = {
    item_id: string;
    source_url?: string;
    file_name: string;
    size_bytes?: number | null;
    size?: number | null;
    thumbnail_url?: string;
  };
  type AriaPreviewItem = {
    source_index: number;
    kind: string;
    title: string;
    files: AriaPreviewFile[];
    error?: string;
  };
  type ShareEntry = {
    id: string;
    kind: 'drive#folder' | 'drive#file';
    name: string;
    path?: string;
    size: number;
  };
  type Crumb = { id: string; name: string };

  const PAGE_SIZE = 10;

  let step = $state<'input' | 'select' | 'destination'>('input');
  let urlInput = $state('');
  let manualProvider = $state<QuickDownloadProvider>('auto');
  let activeProvider = $state<ResolvedProvider | null>(null);

  let workers = $state<WorkerOption[]>([]);
  let loadingWorkers = $state(false);
  let utamaWorker = $state('');
  let destWorker = $state('');
  let selectedFolders = $state<string[]>([]);
  let browsedFolder = $state('/workspace');
  let initialFolder = $state('/workspace');
  let subfolder = $state('');
  let ariaRoute = $state<'non' | 'tor'>('non');

  // PikPak accounts (Step 2 for PikPak)
  let pikpakAccounts = $state<PikpakAccountOption[]>([]);
  let loadingAccounts = $state(false);
  let selectedAccountId = $state('');

  // Inspection / selection state
  let inspecting = $state(false);
  let inspectError = $state('');
  let submitting = $state(false);
  let submitError = $state('');

  // Direct / Bunkr preview state
  let ariaPreviewItems = $state<AriaPreviewItem[]>([]);
  let selectedAriaKeys = $state<string[]>([]);
  let lastAriaAnchorIdx = $state<number | null>(null);
  let rangeStart = $state('');
  let rangeEnd = $state('');

  // PikPak / TeraBox share state
  let shareId = $state('');
  let shareTitle = $state('');
  let passCode = $state('');
  let passCodeToken = $state('');
  let needsPassCode = $state(false);
  let passCodeHint = $state('');
  let breadcrumbs = $state<Crumb[]>([{ id: '', name: 'Root Share' }]);
  let shareEntries = $state<ShareEntry[]>([]);
  let selectedShareIds = $state<string[]>([]);
  let lastShareAnchorIdx = $state<number | null>(null);
  let shareSearch = $state('');
  let shareSort = $state<'name_asc' | 'name_desc' | 'size_desc' | 'size_asc'>('name_asc');
  let sharePage = $state(1);

  let lastOpenedSeq = 0;
  let inspectSeq = 0;

  const detectedProvider = $derived(detectQuickDownloadProvider(urlInput));
  const effectiveProvider = $derived<ResolvedProvider | null>(
    !detectedProvider
      ? null
      : detectedProvider === 'getlink'
        ? 'getlink'
        : manualProvider === 'auto'
          ? detectedProvider
          : manualProvider
  );

  // Flattened Aria2 preview files (for Direct / Bunkr)
  const flatAriaFiles = $derived.by(() => {
    const list: Array<{
      key: string;
      sourceIndex: number;
      kind: string;
      itemId: string;
      fileName: string;
      size: number | null;
    }> = [];
    for (const src of ariaPreviewItems) {
      for (const f of src.files || []) {
        const rawSize = f.size_bytes ?? f.size;
        const sizeNum = rawSize !== undefined && rawSize !== null && Number(rawSize) > 0 ? Number(rawSize) : null;
        list.push({
          key: `${src.source_index}:${f.item_id}`,
          sourceIndex: src.source_index,
          kind: src.kind || 'direct',
          itemId: f.item_id,
          fileName: f.file_name || f.item_id,
          size: sizeNum,
        });
      }
    }
    return list;
  });

  const selectedAriaFiles = $derived(
    flatAriaFiles.filter((f) => selectedAriaKeys.includes(f.key))
  );
  const selectedAriaKnownSize = $derived(
    selectedAriaFiles.reduce((sum, f) => sum + (f.size ?? 0), 0)
  );
  const selectedAriaHasKnownSize = $derived(
    selectedAriaFiles.some((f) => f.size !== null)
  );

  // Filtered, sorted, paginated share entries (PikPak / TeraBox)
  const filteredShareEntries = $derived.by(() => {
    const q = shareSearch.trim().toLowerCase();
    const list = q
      ? shareEntries.filter((e) => e.name.toLowerCase().includes(q))
      : [...shareEntries];
    list.sort((a, b) => {
      if (a.kind !== b.kind) return a.kind === 'drive#folder' ? -1 : 1;
      if (shareSort === 'name_desc') return b.name.localeCompare(a.name);
      if (shareSort === 'size_desc') return (b.size || 0) - (a.size || 0);
      if (shareSort === 'size_asc') return (a.size || 0) - (b.size || 0);
      return a.name.localeCompare(b.name);
    });
    return list;
  });

  const sharePageCount = $derived(Math.max(1, Math.ceil(filteredShareEntries.length / PAGE_SIZE)));
  const visibleShareEntries = $derived(
    filteredShareEntries.slice((sharePage - 1) * PAGE_SIZE, sharePage * PAGE_SIZE)
  );
  const selectedShareEntries = $derived(
    shareEntries.filter((e) => selectedShareIds.includes(e.id))
  );
  const selectedShareTotalSize = $derived(
    selectedShareEntries.reduce((sum, e) => sum + Math.max(0, Number(e.size || 0)), 0)
  );

  const selectedCount = $derived(
    activeProvider === 'direct' || activeProvider === 'bunkr'
      ? selectedAriaFiles.length
      : selectedShareEntries.length
  );

  const workspaceTarget = $derived.by(() => {
    const base = selectedFolders[0] || browsedFolder || '/workspace';
    return resolvePikpakWorkspaceTarget(base, subfolder);
  });

  function pickUtamaWorker(list: WorkerOption[]): string {
    const enabled = list.filter((w) => w.enabled !== false);
    const utama = enabled.find((w) => w.name.includes('utama') || w.name === 'local');
    return utama?.name || enabled[0]?.name || list[0]?.name || '';
  }

  async function ensureWorkersLoaded() {
    if (workers.length > 0) return;
    loadingWorkers = true;
    try {
      const res = await api<{ items?: WorkerOption[] }>('/workers', { quiet: true });
      const list = Array.isArray(res?.items) ? res.items : [];
      workers = list;
      const u = pickUtamaWorker(list);
      utamaWorker = u;
      if (!destWorker) destWorker = u;
    } catch {
      workers = [];
    } finally {
      loadingWorkers = false;
    }
  }

  async function ensurePikpakAccountsLoaded() {
    loadingAccounts = true;
    try {
      const res = await api<{ items?: PikpakAccountOption[] }>('/pikpak/accounts', { quiet: true });
      const list = Array.isArray(res?.items) ? res.items : [];
      pikpakAccounts = list;
      if (!selectedAccountId && list.length) {
        selectedAccountId = list[0].id;
      }
    } catch {
      pikpakAccounts = [];
    } finally {
      loadingAccounts = false;
    }
  }

  function resetWizardState(url: string, provider: QuickDownloadProvider) {
    step = 'input';
    urlInput = url;
    manualProvider = provider;
    activeProvider = null;
    inspectError = '';
    submitError = '';
    ariaPreviewItems = [];
    selectedAriaKeys = [];
    lastAriaAnchorIdx = null;
    rangeStart = '';
    rangeEnd = '';
    shareId = '';
    shareTitle = '';
    passCode = '';
    passCodeToken = '';
    needsPassCode = false;
    passCodeHint = '';
    breadcrumbs = [{ id: '', name: 'Root Share' }];
    shareEntries = [];
    selectedShareIds = [];
    lastShareAnchorIdx = null;
    shareSearch = '';
    shareSort = 'name_asc';
    sharePage = 1;
    selectedFolders = [];
    browsedFolder = '/workspace';
    initialFolder = '/workspace';
    subfolder = '';
    ariaRoute = 'non';
  }

  $effect(() => {
    const open = quickDownload.isOpen;
    const seq = quickDownload.requestSeq;
    if (!open) return;
    if (seq === lastOpenedSeq) return;
    lastOpenedSeq = seq;
    untrack(() => {
      inspectSeq += 1;
      resetWizardState(quickDownload.initialUrl, quickDownload.initialProvider);
      void (async () => {
        await ensureWorkersLoaded();
        if (!quickDownload.isOpen || quickDownload.requestSeq !== seq) return;
        if (quickDownload.autoInspect && quickDownload.initialUrl) {
          await startInspection();
        }
      })();
    });
  });

  async function startInspection() {
    const cleanUrl = urlInput.trim();
    const detected = detectQuickDownloadProvider(cleanUrl);
    const provider = effectiveProvider;
    if (!cleanUrl || !detected || !provider) {
      inspectError = 'Masukkan URL http:// atau https:// yang valid terlebih dahulu.';
      return;
    }
    if (detected === 'getlink' || provider === 'getlink') {
      await handoffToGetlink();
      return;
    }
    const openedSeq = quickDownload.requestSeq;
    activeProvider = provider;
    inspectError = '';
    submitError = '';
    await ensureWorkersLoaded();
    if (!quickDownload.isOpen || quickDownload.requestSeq !== openedSeq) return;

    if (provider === 'direct' || provider === 'bunkr') {
      await inspectAria2Source(cleanUrl, provider);
    } else {
      await inspectCloudShare(cleanUrl, '', { resetBreadcrumbs: true });
    }
  }

  async function handoffToGetlink() {
    const cleanUrl = urlInput.trim();
    if (!detectQuickDownloadProvider(cleanUrl)) {
      inspectError = 'Masukkan URL http:// atau https:// yang valid terlebih dahulu.';
      return;
    }
    quickDownload.close();
    await goto(`/decrypt/?url=${encodeURIComponent(cleanUrl)}`);
  }

  async function inspectAria2Source(cleanUrl: string, provider: 'direct' | 'bunkr') {
    const previewWorker = utamaWorker || pickUtamaWorker(workers);
    if (!previewWorker) {
      inspectError = 'Worker utama tidak tersedia untuk pratinjau.';
      return;
    }
    const openedSeq = quickDownload.requestSeq;
    const seq = ++inspectSeq;
    inspecting = true;
    try {
      const res = await api<{ items?: AriaPreviewItem[] }>(
        `/workers/${encodeURIComponent(previewWorker)}/aria2/links/preview`,
        {
          method: 'POST',
          body: JSON.stringify({ sources: [cleanUrl] }),
        }
      );
      if (!quickDownload.isOpen || quickDownload.requestSeq !== openedSeq || seq !== inspectSeq) return;
      const items = Array.isArray(res?.items) ? res.items : [];
      const firstErr = items.find((i) => i.error)?.error;
      ariaPreviewItems = items;
      const allKeys: string[] = [];
      for (const src of items) {
        for (const f of src.files || []) {
          allKeys.push(`${src.source_index}:${f.item_id}`);
        }
      }
      if (!allKeys.length) {
        inspectError = firstErr || 'Tidak ada file yang ditemukan dari URL tersebut.';
        return;
      }
      selectedAriaKeys = provider === 'direct' ? allKeys : [...allKeys];
      step = 'select';
    } catch (cause) {
      if (!quickDownload.isOpen || quickDownload.requestSeq !== openedSeq || seq !== inspectSeq) return;
      inspectError = cause instanceof Error ? cause.message : 'Gagal memeriksa URL.';
    } finally {
      if (seq === inspectSeq) inspecting = false;
    }
  }

  async function inspectCloudShare(
    cleanUrl: string,
    parentId = '',
    options?: { resetBreadcrumbs?: boolean }
  ) {
    const openedSeq = quickDownload.requestSeq;
    const seq = ++inspectSeq;
    inspecting = true;
    inspectError = '';
    selectedShareIds = [];
    lastShareAnchorIdx = null;
    sharePage = 1;
    try {
      const body: Record<string, string> = {
        url: cleanUrl,
        pass_code: passCode.trim(),
        parent_id: parentId,
      };
      if (parentId && passCodeToken) {
        body.pass_code_token = passCodeToken;
      }
      const res = await post<{
        provider?: 'pikpak' | 'terabox';
        share_id?: string;
        title?: string;
        pass_code_token?: string;
        needs_pass_code?: boolean;
        status_text?: string;
        items?: ShareEntry[];
      }>('/pikpak/shares/inspect', body);
      if (!quickDownload.isOpen || quickDownload.requestSeq !== openedSeq || seq !== inspectSeq) return;
      shareId = String(res.share_id || '');
      shareTitle = String(res.title || (activeProvider === 'terabox' ? 'Share TeraBox' : 'Share PikPak'));
      if (res.pass_code_token) passCodeToken = String(res.pass_code_token);
      if (res.needs_pass_code) {
        needsPassCode = true;
        passCodeHint = res.status_text || 'Share ini membutuhkan kode ekstraksi / passcode.';
        shareEntries = [];
        step = 'select';
        return;
      }
      needsPassCode = false;
      passCodeHint = '';
      if (options?.resetBreadcrumbs) {
        breadcrumbs = [{ id: '', name: shareTitle || 'Root Share' }];
      }
      shareEntries = Array.isArray(res.items) ? res.items : [];
      step = 'select';
    } catch (cause) {
      if (!quickDownload.isOpen || quickDownload.requestSeq !== openedSeq || seq !== inspectSeq) return;
      inspectError = cause instanceof Error ? cause.message : 'Gagal memuat isi link share.';
    } finally {
      if (seq === inspectSeq) inspecting = false;
    }
  }

  function toggleAriaFile(key: string, idx: number, shiftKey: boolean) {
    if (shiftKey && lastAriaAnchorIdx !== null) {
      const start = Math.min(lastAriaAnchorIdx, idx);
      const end = Math.max(lastAriaAnchorIdx, idx);
      const rangeKeys = flatAriaFiles.slice(start, end + 1).map((f) => f.key);
      selectedAriaKeys = [...new Set([...selectedAriaKeys, ...rangeKeys])];
    } else if (selectedAriaKeys.includes(key)) {
      selectedAriaKeys = selectedAriaKeys.filter((k) => k !== key);
    } else {
      selectedAriaKeys = [...selectedAriaKeys, key];
    }
    lastAriaAnchorIdx = idx;
  }

  function applyAriaRangeSelection() {
    const s = Math.max(1, Number(rangeStart) || 1);
    const e = Math.min(flatAriaFiles.length, Number(rangeEnd) || flatAriaFiles.length);
    if (s > e) return;
    const keys = flatAriaFiles.slice(s - 1, e).map((f) => f.key);
    selectedAriaKeys = [...new Set([...selectedAriaKeys, ...keys])];
  }

  function toggleShareEntry(id: string, idx: number, shiftKey: boolean) {
    if (shiftKey && lastShareAnchorIdx !== null) {
      const start = Math.min(lastShareAnchorIdx, idx);
      const end = Math.max(lastShareAnchorIdx, idx);
      const rangeIds = visibleShareEntries.slice(start, end + 1).map((e) => e.id);
      selectedShareIds = [...new Set([...selectedShareIds, ...rangeIds])];
    } else if (selectedShareIds.includes(id)) {
      selectedShareIds = selectedShareIds.filter((x) => x !== id);
    } else {
      selectedShareIds = [...selectedShareIds, id];
    }
    lastShareAnchorIdx = idx;
  }

  function applyShareRangeSelection() {
    const s = Math.max(1, Number(rangeStart) || 1);
    const e = Math.min(filteredShareEntries.length, Number(rangeEnd) || filteredShareEntries.length);
    if (s > e) return;
    const ids = filteredShareEntries.slice(s - 1, e).map((item) => item.id);
    selectedShareIds = [...new Set([...selectedShareIds, ...ids])];
  }

  function openShareFolder(entry: ShareEntry) {
    if (entry.kind !== 'drive#folder') return;
    const nextParentId = activeProvider === 'terabox' ? (entry.path || entry.id) : entry.id;
    breadcrumbs = [...breadcrumbs, { id: nextParentId, name: entry.name }];
    void inspectCloudShare(urlInput.trim(), nextParentId);
  }

  function goToBreadcrumb(index: number) {
    const target = breadcrumbs[index];
    if (!target) return;
    breadcrumbs = breadcrumbs.slice(0, index + 1);
    void inspectCloudShare(urlInput.trim(), target.id);
  }

  async function goToDestinationStep() {
    if (selectedCount === 0) return;
    submitError = '';
    step = 'destination';
    await ensureWorkersLoaded();
    if (activeProvider === 'pikpak') {
      await ensurePikpakAccountsLoaded();
    }
  }

  function goBackToSelect() {
    submitError = '';
    step = 'select';
  }

  async function submitDownload() {
    if (!activeProvider || !destWorker || workspaceTarget.error || selectedCount === 0) return;
    if (activeProvider === 'pikpak' && !selectedAccountId) {
      submitError = 'Pilih akun PikPak yang valid terlebih dahulu.';
      return;
    }
    const openedSeq = quickDownload.requestSeq;
    const onQueuedCb = quickDownload.onQueued;
    submitting = true;
    submitError = '';
    try {
      let result: QuickDownloadResult;
      if (activeProvider === 'direct' || activeProvider === 'bunkr') {
        const selections: Record<string, string[]> = {};
        for (const f of selectedAriaFiles) {
          const key = String(f.sourceIndex);
          selections[key] = [...(selections[key] || []), f.itemId];
        }
        await api(`/workers/${encodeURIComponent(destWorker)}/aria2/links/enqueue`, {
          method: 'POST',
          body: JSON.stringify({
            sources: [urlInput.trim()],
            selections,
            directory: workspaceTarget.path,
            route: ariaRoute,
          }),
        });
        result = {
          provider: activeProvider,
          worker: destWorker,
          directory: workspaceTarget.path,
          count: selectedAriaFiles.length,
        };
        if (typeof window !== 'undefined') {
          window.dispatchEvent(new CustomEvent('tme3:aria2-tasks-changed'));
        }
      } else if (activeProvider === 'pikpak') {
        const res = await post<{ job_id?: string; batch_id?: string; worker?: string; directory?: string; count?: number }>(
          `/pikpak/accounts/${encodeURIComponent(selectedAccountId)}/shares/import`,
          {
            share_id: shareId,
            pass_code_token: passCodeToken,
            file_ids: selectedShareEntries.map((e) => e.id),
            selected_names: selectedShareEntries.map((e) => e.name),
            worker: destWorker,
            directory: workspaceTarget.path,
          }
        );
        result = {
          provider: 'pikpak',
          job_id: res.job_id,
          batch_id: res.batch_id,
          worker: res.worker || destWorker,
          directory: res.directory || workspaceTarget.path,
          count: Number(res.count || selectedShareEntries.length),
        };
        if (typeof window !== 'undefined') {
          window.dispatchEvent(new CustomEvent('tme3:jobs-changed'));
        }
      } else {
        const res = await post<{ job_id?: string; batch_id?: string; worker?: string; directory?: string; count?: number }>(
          '/pikpak/shares/terabox/downloads',
          {
            share_id: shareId,
            share_url: urlInput.trim(),
            pass_code: passCode.trim(),
            selections: selectedShareEntries.map((e) => ({
              id: e.id,
              kind: e.kind,
              name: e.name,
              size: e.size || 0,
              path: e.path || '',
            })),
            worker: destWorker,
            directory: workspaceTarget.path,
          }
        );
        result = {
          provider: 'terabox',
          job_id: res.job_id,
          batch_id: res.batch_id,
          worker: res.worker || destWorker,
          directory: res.directory || workspaceTarget.path,
          count: Number(res.count || selectedShareEntries.length),
        };
        if (typeof window !== 'undefined') {
          window.dispatchEvent(new CustomEvent('tme3:jobs-changed'));
        }
      }
      if (quickDownload.requestSeq === openedSeq) {
        onQueuedCb?.(result);
        quickDownload.close();
      }
    } catch (cause) {
      if (quickDownload.requestSeq === openedSeq) {
        submitError = cause instanceof Error ? cause.message : 'Gagal mengirim unduhan ke antrean.';
      }
    } finally {
      if (quickDownload.requestSeq === openedSeq) submitting = false;
    }
  }

  function handleWindowKeydown(event: KeyboardEvent) {
    if (!quickDownload.isOpen || event.defaultPrevented || event.key !== 'Escape') return;
    event.preventDefault();
    quickDownload.close();
  }
</script>

<svelte:window onkeydown={handleWindowKeydown} />

{#if quickDownload.isOpen}
  <div
    class="fixed inset-0 z-[96] flex items-center justify-center bg-slate-950/60 p-4 backdrop-blur-xs"
    role="presentation"
    onclick={(event) => { if (event.target === event.currentTarget) quickDownload.close(); }}
  >
    <div
      class="flex max-h-[88vh] w-full max-w-2xl flex-col overflow-hidden rounded-2xl border border-[var(--line)] bg-[var(--panel-strong)] shadow-2xl"
      role="dialog"
      aria-modal="true"
      aria-label="Wizard unduhan cepat"
    >
      <header class="flex items-center justify-between gap-2 border-b border-[var(--line)] px-4 py-3">
        <div class="min-w-0">
          <div class="flex items-center gap-2">
            <Link2 size={16} class="text-sky-500" />
            <h2 class="truncate text-sm font-extrabold">
              {#if step === 'input'}
                Tambah unduhan cepat
              {:else if step === 'select'}
                Langkah 1/2 · Pilih file ({activeProvider ? providerDisplayLabel(activeProvider) : ''})
              {:else}
                Langkah 2/2 · Pilih tujuan unduhan
              {/if}
            </h2>
          </div>
          {#if activeProvider && step !== 'input'}
            <p class="muted mt-0.5 truncate font-mono text-[11px]">{urlInput.trim()}</p>
          {/if}
        </div>
        <button
          type="button"
          class="icon-button !h-8 !w-8 shrink-0"
          aria-label="Tutup wizard unduhan cepat"
          onclick={() => quickDownload.close()}
        >
          <X size={15} />
        </button>
      </header>

      <div class="min-h-0 flex-1 space-y-3 overflow-y-auto p-4 text-xs">
        {#if step === 'input'}
          <label class="block space-y-1">
            <span class="font-bold">URL sumber (1 URL per wizard)</span>
            <input
              type="url"
              class="field w-full text-xs"
              placeholder="https://mypikpak.com/s/... · https://1024terabox.com/s/... · https://bunkr... · https://..."
              aria-label="URL sumber unduhan cepat"
              bind:value={urlInput}
            />
          </label>

          <div class="grid gap-3 sm:grid-cols-2">
            <div class="rounded-xl border border-[var(--line)] bg-[var(--surface-soft)]/50 p-2.5">
              <span class="muted block text-[10px] font-bold uppercase">Deteksi otomatis</span>
              <strong>{detectedProvider ? providerDisplayLabel(detectedProvider) : 'Belum terdeteksi'}</strong>
            </div>
            <label class="block space-y-1">
              <span class="font-bold">Provider (manual jika perlu)</span>
              <select class="field w-full text-xs" aria-label="Pilih provider manual" bind:value={manualProvider}>
                <option value="auto">Otomatis</option>
                <option value="direct">Direct URL (Aria2 Links)</option>
                <option value="bunkr">Bunkr (Aria2 Links)</option>
                <option value="pikpak">PikPak Share</option>
                <option value="terabox">TeraBox Share</option>
                <option value="getlink">GetLink (tautan perantara)</option>
              </select>
            </label>
          </div>

          {#if effectiveProvider === 'getlink'}
            <p class="rounded-xl border border-amber-300 bg-amber-50 p-3 text-amber-900 dark:border-amber-900 dark:bg-amber-950/60 dark:text-amber-200">
              Host ini adalah tautan perantara GetLink. Lanjutkan ke halaman GetLink agar URL dipecahkan sesuai aturan retry tanpa dikirim langsung ke Aria2.
            </p>
          {/if}

          {#if inspectError}
            <p class="rounded-xl bg-rose-50 p-2.5 text-rose-800 dark:bg-rose-950 dark:text-rose-200" role="alert">{inspectError}</p>
          {/if}
        {:else if step === 'select'}
          {#if inspecting}
            <p class="muted flex items-center gap-2 py-6 text-xs"><RefreshCw size={14} class="animate-spin" />Memeriksa isi tautan…</p>
          {:else if activeProvider === 'direct' || activeProvider === 'bunkr'}
            <div class="flex flex-wrap items-center justify-between gap-2">
              <div>
                <span class="font-bold">{flatAriaFiles.length} file ditemukan</span>
                <span class="muted ml-2">(pratinjau via {utamaWorker})</span>
              </div>
              {#if activeProvider === 'bunkr' && flatAriaFiles.length > 1}
                <div class="flex flex-wrap items-center gap-1.5">
                  <button
                    type="button"
                    class="button secondary !px-2 !py-1 text-[11px]"
                    onclick={() => {
                      selectedAriaKeys = selectedAriaKeys.length === flatAriaFiles.length ? [] : flatAriaFiles.map((f) => f.key);
                    }}
                  >
                    {selectedAriaKeys.length === flatAriaFiles.length ? 'Batal semua' : 'Pilih semua'}
                  </button>
                  <input type="number" min="1" max={flatAriaFiles.length} placeholder="Dari" aria-label="Rentang mulai" class="field !w-16 !py-1 text-[11px]" bind:value={rangeStart} />
                  <input type="number" min="1" max={flatAriaFiles.length} placeholder="Sampai" aria-label="Rentang akhir" class="field !w-16 !py-1 text-[11px]" bind:value={rangeEnd} />
                  <button type="button" class="button secondary !px-2 !py-1 text-[11px]" onclick={applyAriaRangeSelection}>Pilih rentang</button>
                </div>
              {/if}
            </div>

            <div class="max-h-64 divide-y divide-[var(--line)] overflow-y-auto rounded-xl border border-[var(--line)]">
              {#each flatAriaFiles as f, idx (f.key)}
                <label class="flex cursor-pointer items-center gap-2.5 px-3 py-2 hover:bg-[var(--surface-soft)]/50">
                  <input
                    type="checkbox"
                    aria-label={`Pilih file ${f.fileName}`}
                    checked={selectedAriaKeys.includes(f.key)}
                    onclick={(ev) => toggleAriaFile(f.key, idx, ev.shiftKey)}
                  />
                  <FileText size={14} class="shrink-0 text-sky-500" />
                  <span class="min-w-0 flex-1 truncate font-semibold">{f.fileName}</span>
                  <span class="badge queued shrink-0">{f.kind}</span>
                  <span class="muted shrink-0 font-mono text-[11px]">
                    {f.size !== null ? formatBytes(f.size) : 'Ukuran tidak tersedia'}
                  </span>
                </label>
              {/each}
            </div>

            <p class="muted text-[11px]">
              Dipilih: <b>{selectedAriaFiles.length} file</b>
              {#if selectedAriaHasKnownSize}
                · Total ukuran: <b>{formatBytes(selectedAriaKnownSize)}</b>
              {:else}
                · Ukuran tidak tersedia (tetap dapat dilanjutkan)
              {/if}
            </p>
          {:else}
            <!-- PikPak / TeraBox share selection -->
            {#if needsPassCode}
              <div class="space-y-2 rounded-xl border border-amber-300 bg-amber-50 p-3 text-amber-900 dark:border-amber-900 dark:bg-amber-950/60 dark:text-amber-200">
                <p class="flex items-center gap-1.5 font-semibold"><Lock size={14} />{passCodeHint}</p>
                <div class="flex gap-2">
                  <input type="text" class="field flex-1 text-xs" placeholder="Kode ekstraksi / passcode" aria-label="Passcode share" bind:value={passCode} />
                  <button type="button" class="button primary text-xs" onclick={() => void inspectCloudShare(urlInput.trim(), '', { resetBreadcrumbs: true })}>Buka</button>
                </div>
              </div>
            {:else}
              <div class="flex flex-wrap items-center gap-1.5 text-[11px]">
                {#each breadcrumbs as crumb, idx (crumb.id || idx)}
                  {#if idx > 0}<span class="muted">/</span>{/if}
                  <button type="button" class="font-semibold hover:underline" onclick={() => goToBreadcrumb(idx)}>{crumb.name}</button>
                {/each}
              </div>

              {#if activeProvider === 'pikpak'}
                <div class="flex flex-wrap items-center gap-2">
                  <div class="relative flex-1 min-w-[10rem]">
                    <Search size={13} class="muted pointer-events-none absolute left-2.5 top-2.5" />
                    <input type="search" class="field w-full !pl-8 text-xs" placeholder="Cari file di share…" aria-label="Cari file share" bind:value={shareSearch} oninput={() => { sharePage = 1; }} />
                  </div>
                  <select class="field text-xs" aria-label="Urutkan file share" bind:value={shareSort}>
                    <option value="name_asc">Nama A-Z</option>
                    <option value="name_desc">Nama Z-A</option>
                    <option value="size_desc">Ukuran terbesar</option>
                    <option value="size_asc">Ukuran terkecil</option>
                  </select>
                </div>
              {/if}

              <div class="flex flex-wrap items-center justify-between gap-2">
                <span class="font-bold">{filteredShareEntries.length} item</span>
                <div class="flex flex-wrap items-center gap-1.5">
                  <button
                    type="button"
                    class="button secondary !px-2 !py-1 text-[11px]"
                    onclick={() => {
                      const pageIds = visibleShareEntries.map((e) => e.id);
                      const allSelected = pageIds.every((id) => selectedShareIds.includes(id));
                      selectedShareIds = allSelected
                        ? selectedShareIds.filter((id) => !pageIds.includes(id))
                        : [...new Set([...selectedShareIds, ...pageIds])];
                    }}
                  >
                    Pilih halaman ini
                  </button>
                  <input type="number" min="1" max={filteredShareEntries.length} placeholder="Dari" aria-label="Rentang mulai share" class="field !w-16 !py-1 text-[11px]" bind:value={rangeStart} />
                  <input type="number" min="1" max={filteredShareEntries.length} placeholder="Sampai" aria-label="Rentang akhir share" class="field !w-16 !py-1 text-[11px]" bind:value={rangeEnd} />
                  <button type="button" class="button secondary !px-2 !py-1 text-[11px]" onclick={applyShareRangeSelection}>Pilih rentang</button>
                </div>
              </div>

              <div class="max-h-60 divide-y divide-[var(--line)] overflow-y-auto rounded-xl border border-[var(--line)]">
                {#if !visibleShareEntries.length}
                  <p class="muted p-4 text-center">Tidak ada item yang cocok.</p>
                {:else}
                  {#each visibleShareEntries as entry, idx (entry.id)}
                    <div class="flex items-center gap-2 px-3 py-2 hover:bg-[var(--surface-soft)]/50">
                      <input
                        type="checkbox"
                        aria-label={`Pilih item ${entry.name}`}
                        checked={selectedShareIds.includes(entry.id)}
                        onclick={(ev) => toggleShareEntry(entry.id, idx, ev.shiftKey)}
                      />
                      {#if entry.kind === 'drive#folder'}
                        <Folder size={14} class="shrink-0 text-amber-500" />
                        <button type="button" class="min-w-0 flex-1 truncate text-left font-semibold hover:underline" onclick={() => openShareFolder(entry)}>{entry.name}</button>
                      {:else}
                        <FileText size={14} class="shrink-0 text-sky-500" />
                        <span class="min-w-0 flex-1 truncate font-semibold">{entry.name}</span>
                      {/if}
                      <span class="muted shrink-0 font-mono text-[11px]">
                        {entry.size > 0 ? formatBytes(entry.size) : 'Ukuran tidak tersedia'}
                      </span>
                    </div>
                  {/each}
                {/if}
              </div>

              {#if sharePageCount > 1}
                <div class="flex items-center justify-between text-[11px]">
                  <button type="button" class="button secondary !px-2 !py-1" disabled={sharePage <= 1} onclick={() => { sharePage -= 1; }}>Sebelumnya</button>
                  <span class="muted">Halaman {sharePage} / {sharePageCount}</span>
                  <button type="button" class="button secondary !px-2 !py-1" disabled={sharePage >= sharePageCount} onclick={() => { sharePage += 1; }}>Berikutnya</button>
                </div>
              {/if}

              <p class="muted text-[11px]">
                Dipilih: <b>{selectedShareEntries.length} item</b>
                {#if selectedShareTotalSize > 0}
                  · Total ukuran: <b>{formatBytes(selectedShareTotalSize)}</b>
                {/if}
              </p>
            {/if}
          {/if}

          {#if inspectError}
            <p class="rounded-xl bg-rose-50 p-2.5 text-rose-800 dark:bg-rose-950 dark:text-rose-200" role="alert">{inspectError}</p>
          {/if}
        {:else}
          <!-- Step 2: Destination selection -->
          <div class="rounded-xl border border-[var(--line)] bg-[var(--surface-soft)]/50 p-2.5 text-[11px]">
            <b>{selectedCount} item</b> siap diunduh ({activeProvider ? providerDisplayLabel(activeProvider) : ''})
            {#if (activeProvider === 'direct' || activeProvider === 'bunkr') && selectedAriaHasKnownSize}
              · Total {formatBytes(selectedAriaKnownSize)}
            {:else if (activeProvider === 'pikpak' || activeProvider === 'terabox') && selectedShareTotalSize > 0}
              · Total {formatBytes(selectedShareTotalSize)}
            {/if}
          </div>

          <div class="grid gap-3 sm:grid-cols-2">
            <label class="block space-y-1">
              <span class="font-bold">Worker tujuan</span>
              <select
                class="field w-full text-xs"
                aria-label="Worker tujuan unduhan"
                bind:value={destWorker}
                disabled={loadingWorkers}
                onchange={() => { selectedFolders = []; browsedFolder = '/workspace'; initialFolder = '/workspace'; }}
              >
                {#each workers.filter((w) => w.enabled !== false) as w (w.name)}
                  <option value={w.name}>{w.name}</option>
                {/each}
              </select>
            </label>

            {#if activeProvider === 'pikpak'}
              <label class="block space-y-1">
                <span class="font-bold">Akun PikPak (wajib)</span>
                <select
                  class="field w-full text-xs"
                  aria-label="Akun PikPak tujuan"
                  bind:value={selectedAccountId}
                  disabled={loadingAccounts}
                >
                  {#if !pikpakAccounts.length}
                    <option value="">Tidak ada akun PikPak</option>
                  {/if}
                  {#each pikpakAccounts as acc (acc.id)}
                    <option value={acc.id}>{acc.label || acc.email || acc.id}</option>
                  {/each}
                </select>
              </label>
            {:else if activeProvider === 'direct' || activeProvider === 'bunkr'}
              <label class="block space-y-1">
                <span class="font-bold">Rute jaringan Aria2</span>
                <select class="field w-full text-xs" aria-label="Rute jaringan Aria2" bind:value={ariaRoute}>
                  <option value="non">Direct</option>
                  <option value="tor">Tor</option>
                </select>
              </label>
            {/if}
          </div>

          {#if destWorker}
            <div class="space-y-2">
              <span class="block font-bold">Folder Workspace tujuan</span>
              <WorkspaceExplorer
                worker={destWorker}
                initialPath={initialFolder}
                single={true}
                bind:selected={selectedFolders}
                bind:current={browsedFolder}
              />
              <label class="block space-y-1">
                <span class="muted text-[11px]">Subfolder tambahan (opsional)</span>
                <input type="text" class="field w-full text-xs" placeholder="mis. batch-baru" aria-label="Subfolder tujuan" bind:value={subfolder} />
              </label>
              <p class="muted font-mono text-[11px]">
                Path akhir: <b>{workspaceTarget.error ? workspaceTarget.error : workspaceTarget.path}</b>
              </p>
            </div>
          {/if}

          {#if submitError}
            <p class="rounded-xl bg-rose-50 p-2.5 text-rose-800 dark:bg-rose-950 dark:text-rose-200" role="alert">{submitError}</p>
          {/if}
        {/if}
      </div>

      <footer class="flex items-center justify-between gap-2 border-t border-[var(--line)] px-4 py-3">
        <div>
          {#if step === 'select'}
            <button type="button" class="button secondary text-xs" onclick={() => { step = 'input'; }}>
              <ArrowLeft size={14} />Ganti URL
            </button>
          {:else if step === 'destination'}
            <button type="button" class="button secondary text-xs" onclick={goBackToSelect}>
              <ArrowLeft size={14} />Kembali
            </button>
          {/if}
        </div>
        <div class="flex items-center gap-2">
          <button type="button" class="button secondary text-xs" onclick={() => quickDownload.close()}>Batal</button>
          {#if step === 'input'}
            {#if effectiveProvider === 'getlink'}
              <button type="button" class="button primary text-xs" onclick={() => void handoffToGetlink()}>
                <ExternalLink size={14} />Buka di GetLink
              </button>
            {:else}
              <button
                type="button"
                class="button primary text-xs"
                disabled={inspecting || !urlInput.trim() || !effectiveProvider}
                onclick={() => void startInspection()}
              >
                <ArrowRight size={14} />{inspecting ? 'Memeriksa…' : 'Periksa & Pilih'}
              </button>
            {/if}
          {:else if step === 'select'}
            <button
              type="button"
              class="button primary text-xs"
              disabled={inspecting || needsPassCode || selectedCount === 0}
              onclick={() => void goToDestinationStep()}
            >
              Lanjut <ArrowRight size={14} />
            </button>
          {:else}
            <button
              type="button"
              class="button primary text-xs"
              disabled={submitting || !destWorker || Boolean(workspaceTarget.error) || (activeProvider === 'pikpak' && !selectedAccountId)}
              onclick={() => void submitDownload()}
            >
              <Download size={14} />{submitting ? 'Mengirim…' : 'Mulai Unduh'}
            </button>
          {/if}
        </div>
      </footer>
    </div>
  </div>
{/if}
