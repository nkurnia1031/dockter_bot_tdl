<script lang="ts">
  import { untrack } from 'svelte';
  import { AlertTriangle, Download, Folder, X } from '@lucide/svelte';
  import WorkspaceExplorer from '$lib/components/WorkspaceExplorer.svelte';
  import { resolvePikpakWorkspaceTarget } from '$lib/pikpak-explorer-utils';

  type WorkerOption = {
    name: string;
    enabled?: boolean;
  };

  const WORKER_STORAGE_KEY = 'tme3-pikpak-worker';
  const FOLDER_STORAGE_PREFIX = 'tme3-pikpak-folder:';

  let {
    open = false,
    title = 'Unduh ke Worker',
    confirmLabel = 'Mulai unduhan',
    summaryText = '',
    provider = 'pikpak',
    workers = [],
    defaultWorker = '',
    defaultDirectory = '',
    submitting = false,
    error = '',
    onclose,
    onconfirm,
  }: {
    open: boolean;
    title?: string;
    confirmLabel?: string;
    summaryText?: string;
    provider?: 'pikpak' | 'terabox' | 'yandex' | 'bunkr' | 'vidoy' | 'ucdrive';
    workers: WorkerOption[];
    defaultWorker?: string;
    defaultDirectory?: string;
    submitting?: boolean;
    error?: string;
    onclose: () => void;
    onconfirm: (target: { worker: string; directory: string; includeShareRoot?: boolean }) => void | Promise<void>;
  } = $props();

  let selectedWorker = $state('');
  let selectedFolders = $state<string[]>([]);
  let browsedFolder = $state('/workspace');
  let initialFolder = $state('/workspace');
  let explorerLoading = $state(false);
  let subfolder = $state('');
  let includeShareRoot = $state(false);
  let localError = $state('');

  function readStorage(key: string): string {
    try {
      if (typeof localStorage === 'undefined') return '';
      return String(localStorage.getItem(key) || '').trim();
    } catch {
      return '';
    }
  }

  function writeStorage(key: string, value: string): void {
    try {
      if (typeof localStorage === 'undefined') return;
      localStorage.setItem(key, value);
    } catch {
      // Ignore storage quota or private browsing errors
    }
  }

  function pickInitialWorker(list: WorkerOption[]): string {
    const preferred = defaultWorker.trim();
    if (preferred && list.some((w) => w.name === preferred && w.enabled !== false)) {
      return preferred;
    }
    const saved = readStorage(WORKER_STORAGE_KEY);
    if (saved && list.some((w) => w.name === saved && w.enabled !== false)) {
      return saved;
    }
    const firstEnabled = list.find((w) => w.enabled !== false);
    return firstEnabled?.name || list[0]?.name || '';
  }

  function readSavedFolder(workerName: string): string {
    if (!workerName) return '/workspace';
    const raw = readStorage(`${FOLDER_STORAGE_PREFIX}${workerName}`);
    if (!raw) return '/workspace';
    const checked = resolvePikpakWorkspaceTarget(raw, '');
    return checked.error ? '/workspace' : checked.path;
  }

  let lastBrowsedFolder = '/workspace';

  function initModalState() {
    const chosenWorker = pickInitialWorker(workers);
    const preferredDir = defaultDirectory.trim();
    const checkedPref = preferredDir ? resolvePikpakWorkspaceTarget(preferredDir, '') : null;
    const savedDir =
      checkedPref && !checkedPref.error && (!defaultWorker.trim() || chosenWorker === defaultWorker.trim())
        ? checkedPref.path
        : readSavedFolder(chosenWorker);
    selectedWorker = chosenWorker;
    selectedFolders = [];
    lastBrowsedFolder = savedDir;
    browsedFolder = savedDir;
    initialFolder = savedDir;
    subfolder = '';
    includeShareRoot = false;
    localError = '';
  }

  let wasOpen = false;
  $effect(() => {
    const isOpen = open;
    const listLen = workers.length;
    if (isOpen && !wasOpen) {
      wasOpen = true;
      untrack(() => initModalState());
    } else if (!isOpen && wasOpen) {
      wasOpen = false;
    } else if (isOpen && listLen > 0) {
      untrack(() => {
        if (!selectedWorker) {
          initModalState();
        }
      });
    }
  });

  $effect(() => {
    const currentDir = browsedFolder;
    if (currentDir !== lastBrowsedFolder) {
      lastBrowsedFolder = currentDir;
      untrack(() => {
        selectedFolders = [];
      });
    }
  });

  let selectedWorkerEnabled = $derived(
    Boolean(selectedWorker && workers.some((w) => w.name === selectedWorker && w.enabled !== false))
  );
  let baseFolder = $derived(selectedFolders[0] || browsedFolder);
  let resolvedTarget = $derived(resolvePikpakWorkspaceTarget(baseFolder, subfolder));
  let displayError = $derived(localError || error || resolvedTarget.error);

  function handleWorkerChange() {
    const nextDir = readSavedFolder(selectedWorker);
    selectedFolders = [];
    lastBrowsedFolder = nextDir;
    browsedFolder = nextDir;
    initialFolder = nextDir;
    localError = '';
  }

  async function handleConfirm(event?: SubmitEvent) {
    event?.preventDefault();
    if (submitting) return;
    if (!selectedWorker || !selectedWorkerEnabled) {
      localError = 'Pilih worker yang aktif terlebih dahulu.';
      return;
    }
    const target = resolvePikpakWorkspaceTarget(baseFolder, subfolder);
    if (target.error || !target.path) {
      localError = target.error || 'Folder tujuan workspace tidak valid.';
      return;
    }
    localError = '';
    writeStorage(WORKER_STORAGE_KEY, selectedWorker);
    writeStorage(`${FOLDER_STORAGE_PREFIX}${selectedWorker}`, target.path);
    await onconfirm({
      worker: selectedWorker,
      directory: target.path,
      includeShareRoot: provider === 'terabox' || provider === 'yandex' ? includeShareRoot : undefined,
    });
  }

  function handleWindowKeydown(event: KeyboardEvent) {
    if (open && event.key === 'Escape' && !submitting) {
      event.preventDefault();
      onclose();
    }
  }
</script>

<svelte:window onkeydown={handleWindowKeydown} />

{#if open}
  <div
    class="fixed inset-0 z-[110] flex items-center justify-center overflow-y-auto bg-black/55 p-3 sm:p-5"
    role="dialog"
    aria-modal="true"
    aria-labelledby="pikpak-worker-download-title"
  >
    <form
      class="max-h-[92vh] w-full max-w-2xl space-y-4 overflow-y-auto rounded-2xl border border-[var(--line)] bg-[var(--panel)] p-4 shadow-2xl sm:p-5"
      onsubmit={handleConfirm}
    >
      <header class="flex items-start justify-between gap-3">
        <div>
          <h2 id="pikpak-worker-download-title" class="text-lg font-extrabold">{title}</h2>
          {#if summaryText}
            <p class="muted mt-1 text-xs">{summaryText}</p>
          {/if}
        </div>
        <button
          type="button"
          class="button secondary !p-2"
          aria-label="Tutup dialog unduhan PikPak"
          disabled={submitting}
          onclick={onclose}
        >
          <X size={16} />
        </button>
      </header>

      {#if provider === 'terabox'}
        <div class="rounded-xl border border-sky-300 bg-sky-50/90 p-3 text-xs text-sky-950 dark:border-sky-800 dark:bg-sky-950/60 dark:text-sky-100">
          File dari share TeraBox diunduh langsung ke Workspace worker. Konten sumber di TeraBox tidak diubah.
        </div>
      {:else if provider === 'yandex'}
        <div class="rounded-xl border border-sky-300 bg-sky-50/90 p-3 text-xs text-sky-950 dark:border-sky-800 dark:bg-sky-950/60 dark:text-sky-100">
          File Yandex Disk diunduh langsung ke Workspace worker tanpa login. Jika unduhan langsung video gagal (limit publik), worker otomatis fallback ke stream HLS (remux <code>.mp4</code> cepat, serial 1/worker).
        </div>
      {:else if provider === 'pikpak'}
        <div class="rounded-xl border border-amber-300 bg-amber-50/90 p-3 text-xs text-amber-950 dark:border-amber-800 dark:bg-amber-950/60 dark:text-amber-100">
          <div class="flex items-start gap-2">
            <AlertTriangle size={16} class="mt-0.5 shrink-0 text-amber-600 dark:text-amber-400" />
            <p>
              Setiap file yang berhasil diunduh ke worker (termasuk item impor link share dari folder
              staging PikPak) akan <b>otomatis dipindahkan ke Trash PikPak</b>. Folder sumber/staging
              yang sudah kosong ikut dibersihkan. Memerlukan izin token PikPak <code>files:manage</code>.
            </p>
          </div>
        </div>
      {:else}
        <div class="rounded-xl border border-sky-300 bg-sky-50/90 p-3 text-xs text-sky-950 dark:border-sky-800 dark:bg-sky-950/60 dark:text-sky-100">
          File dari folder ini diunduh langsung ke Workspace worker via Aria2 Links.
        </div>
      {/if}

      <label class="block space-y-1">
        <span class="text-xs font-bold">Worker tujuan</span>
        <select
          class="field w-full text-sm"
          aria-label="Worker tujuan"
          bind:value={selectedWorker}
          disabled={submitting || !workers.length}
          onchange={handleWorkerChange}
        >
          {#if !workers.length}
            <option value="">Tidak ada worker terdaftar</option>
          {:else}
            {#each workers as w (w.name)}
              <option value={w.name} disabled={w.enabled === false}>
                {w.name}{w.enabled === false ? ' (nonaktif)' : ''}
              </option>
            {/each}
          {/if}
        </select>
      </label>

      {#if selectedWorker && !selectedWorkerEnabled}
        <p class="text-xs text-rose-700 dark:text-rose-300">
          Worker {selectedWorker} sedang nonaktif. Pilih worker yang aktif.
        </p>
      {/if}

      <div class="space-y-1.5">
        <span class="block text-xs font-bold">Folder tujuan di /workspace worker</span>
        <WorkspaceExplorer
          bind:selected={selectedFolders}
          bind:current={browsedFolder}
          bind:loading={explorerLoading}
          initialPath={initialFolder}
          single
          worker={selectedWorker}
        />
      </div>

      <label class="block space-y-1">
        <span class="text-xs font-bold">Subfolder baru (opsional)</span>
        <input
          class="field w-full text-sm"
          aria-label="Subfolder baru (opsional)"
          placeholder="mis. Anime/Season 1 (dibuat otomatis oleh worker)"
          bind:value={subfolder}
          disabled={submitting}
          oninput={() => {
            if (localError) localError = '';
          }}
        />
      </label>

      {#if provider === 'terabox' || provider === 'yandex'}
        <label class="flex items-start gap-2 rounded-xl border border-[var(--line)] bg-[var(--panel-strong)] p-3 text-xs">
          <input
            type="checkbox"
            class="mt-0.5"
            bind:checked={includeShareRoot}
            disabled={submitting}
          />
          <span>
            <span class="block font-bold">
              Sertakan folder root share {provider === 'yandex' ? 'Yandex Disk' : 'TeraBox'}
            </span>
            <span class="muted block text-[11px]">
              Default: nama folder paling atas share dihilangkan dan subfolder di bawahnya tetap dipertahankan.
            </span>
          </span>
        </label>
      {/if}

      <div class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[var(--line)] bg-[var(--panel-strong)] px-3 py-2 text-xs">
        <span class="muted flex items-center gap-1.5 font-semibold">
          <Folder size={14} class="text-sky-500" />
          Target <code>aria2c dir</code>:
        </span>
        <code
          data-testid="pikpak-aria2-target-dir"
          class="break-all font-mono font-bold text-[var(--ink)]"
        >
          {resolvedTarget.path || '-'}
        </code>
      </div>

      {#if displayError}
        <p
          role="alert"
          class="rounded-xl bg-rose-50 p-3 text-xs text-rose-800 dark:bg-rose-950 dark:text-rose-200"
        >
          {displayError}
        </p>
      {/if}

      <footer class="flex flex-wrap justify-end gap-2 pt-1">
        <button
          type="button"
          class="button text-xs"
          disabled={submitting}
          onclick={onclose}
        >
          Batal
        </button>
        <button
          type="submit"
          class="button primary text-xs"
          disabled={submitting || explorerLoading || !selectedWorkerEnabled || Boolean(resolvedTarget.error)}
        >
          <Download size={14} />
          {submitting ? 'Memproses…' : confirmLabel}
        </button>
      </footer>
    </form>
  </div>
{/if}
