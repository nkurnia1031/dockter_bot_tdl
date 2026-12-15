<script lang="ts">
  import { onMount } from 'svelte';
  import { api, post, put, remove } from '$lib/api';
  import { isRcloneSecretKey, rcloneTypeLabel } from '$lib/rclone-utils';
  import { Modal } from 'flowbite-svelte';
  import { modalMotion } from '$lib/motion';
  import {
    AlertTriangle,
    CheckCircle2,
    Cloud,
    FileCode2,
    KeyRound,
    Pencil,
    Plus,
    RefreshCw,
    Save,
    Server,
    ShieldAlert,
    Trash2,
    Upload,
  } from '@lucide/svelte';

  type RcloneRemoteEntry = {
    name: string;
    type: string;
    options: Record<string, string>;
    secret_keys: string[];
    managed: boolean;
  };

  type TeraBoxSessionStatus = {
    configured: boolean;
    needs_replacement: boolean;
  };

  type RcloneConfigState = {
    remotes: RcloneRemoteEntry[];
    masked_ini: string;
    sha256: string;
    managed_terabox_remote: string;
    secret_sentinel: string;
    terabox_session?: TeraBoxSessionStatus;
  };

  type WorkerSyncOutcome = {
    worker: string;
    reachable?: boolean;
    rclone_action?: string;
    errors?: string[];
  };

  type MutationResponse = {
    config: RcloneConfigState;
    sync?: { results?: WorkerSyncOutcome[]; sync_error?: string };
  };

  type ProbeResult = {
    ok: boolean;
    worker: string;
    remote: string;
    backend_type?: string;
    items_count?: number;
    error_code?: string;
    message?: string;
  };

  type OptionRow = {
    id: number;
    key: string;
    value: string;
  };

  const PRESET_FIELDS: Record<string, Array<{ key: string; defaultValue?: string }>> = {
    drive: [
      { key: 'client_id' },
      { key: 'client_secret' },
      { key: 'scope', defaultValue: 'drive' },
      { key: 'token' },
      { key: 'root_folder_id' },
    ],
    terabox: [
      { key: 'cookie' },
      { key: 'upload_threads', defaultValue: '5' },
    ],
    pikpak: [
      { key: 'user' },
      { key: 'pass' },
    ],
    webdav: [
      { key: 'url' },
      { key: 'vendor', defaultValue: 'other' },
      { key: 'user' },
      { key: 'pass' },
    ],
    s3: [
      { key: 'provider', defaultValue: 'Other' },
      { key: 'access_key_id' },
      { key: 'secret_access_key' },
      { key: 'region' },
      { key: 'endpoint' },
    ],
    sftp: [
      { key: 'host' },
      { key: 'user' },
      { key: 'port', defaultValue: '22' },
      { key: 'pass' },
    ],
    ftp: [
      { key: 'host' },
      { key: 'user' },
      { key: 'port', defaultValue: '21' },
      { key: 'pass' },
    ],
  };

  const BACKEND_TYPES = ['drive', 'terabox', 'pikpak', 'webdav', 's3', 'sftp', 'ftp', 'onedrive', 'mega', 'dropbox', 'local'];

  let { worker = '' }: { worker?: string } = $props();

  let configState = $state<RcloneConfigState | null>(null);
  let loading = $state(false);
  let error = $state('');
  let notice = $state('');
  let syncResults = $state<WorkerSyncOutcome[]>([]);

  let workers = $state<Array<{ name: string; enabled?: boolean }>>([]);
  let probeWorker = $state('');
  let probingRemote = $state('');
  let probeResults = $state<Record<string, ProbeResult>>({});

  let iniDraft = $state('');
  let savingIni = $state(false);
  let importOpen = $state(false);
  let importDraft = $state('');
  let importingIni = $state(false);
  let syncingFleet = $state(false);

  // Managed Sesi TeraBox controls
  let teraboxCookieDraft = $state('');
  let savingTeraboxSession = $state(false);
  let deletingTeraboxSession = $state(false);

  // Add / Edit Remote Modal
  let modalOpen = $state(false);
  let modalError = $state('');
  let editingExisting = $state(false);
  let remoteNameInput = $state('');
  let remoteTypeInput = $state('drive');
  let optionRows = $state<OptionRow[]>([]);
  let savingRemote = $state(false);
  let deletingRemote = $state('');
  let rowSeq = 1;

  function syncActionLabel(item: WorkerSyncOutcome): string {
    if (item.reachable === false || item.rclone_action === 'unreachable') return 'tidak terjangkau';
    if (item.rclone_action === 'synced') return 'tersinkron';
    if (item.rclone_action === 'failed') return `gagal (${(item.errors || []).join('; ') || 'error'})`;
    if (item.rclone_action === 'skipped') return 'sudah sama';
    return item.rclone_action || 'selesai';
  }

  function applyConfigState(next: RcloneConfigState) {
    configState = next;
    iniDraft = next.masked_ini || '';
  }

  async function loadAll() {
    loading = true;
    error = '';
    try {
      const [cfg, workerRes] = await Promise.all([
        api<RcloneConfigState>('/storage/rclone/config'),
        api<{ items?: Array<{ name: string; enabled?: boolean }> }>('/workers').catch(() => ({ items: [] })),
      ]);
      applyConfigState(cfg);
      const list = Array.isArray(workerRes.items) ? workerRes.items : [];
      workers = list;
      if (worker && list.some((w) => w.name === worker && w.enabled !== false)) {
        probeWorker = worker;
      } else if (!probeWorker || !list.some((w) => w.name === probeWorker && w.enabled !== false)) {
        probeWorker = list.find((w) => w.enabled !== false)?.name || list[0]?.name || '';
      }
    } catch (cause) {
      error = cause instanceof Error ? cause.message : 'Konfigurasi rclone gagal dimuat.';
    } finally {
      loading = false;
    }
  }

  $effect(() => {
    if (worker && workers.some((w) => w.name === worker && w.enabled !== false)) {
      probeWorker = worker;
    }
  });

  function buildPresetRows(backendType: string): OptionRow[] {
    const preset = PRESET_FIELDS[backendType] || [];
    if (!preset.length) {
      return [{ id: rowSeq++, key: '', value: '' }];
    }
    return preset.map((field) => ({
      id: rowSeq++,
      key: field.key,
      value: field.defaultValue || '',
    }));
  }

  function openAddModal() {
    editingExisting = false;
    modalError = '';
    remoteNameInput = '';
    remoteTypeInput = 'drive';
    optionRows = buildPresetRows('drive');
    modalOpen = true;
  }

  function openEditModal(remote: RcloneRemoteEntry) {
    if (remote.managed) return;
    editingExisting = true;
    modalError = '';
    remoteNameInput = remote.name;
    remoteTypeInput = remote.type || 'drive';
    const sentinel = configState?.secret_sentinel || '***TERSUSUN***';
    const entries = Object.entries(remote.options || {});
    optionRows = entries.length
      ? entries.map(([k, v]) => ({
          id: rowSeq++,
          key: k,
          value: v === sentinel || isRcloneSecretKey(k) ? '' : v,
        }))
      : [{ id: rowSeq++, key: '', value: '' }];
    modalOpen = true;
  }

  function handleBackendTypeChange() {
    if (editingExisting) return;
    optionRows = buildPresetRows(remoteTypeInput);
  }

  function addOptionRow() {
    optionRows = [...optionRows, { id: rowSeq++, key: '', value: '' }];
  }

  function removeOptionRow(id: number) {
    optionRows = optionRows.filter((row) => row.id !== id);
  }

  async function saveRemote(event: SubmitEvent) {
    event.preventDefault();
    const cleanName = remoteNameInput.trim();
    if (!cleanName || savingRemote) return;
    savingRemote = true;
    modalError = '';
    error = '';
    notice = '';
    const options: Record<string, string> = {};
    for (const row of optionRows) {
      const k = row.key.trim();
      if (!k) continue;
      options[k] = row.value.trim();
    }
    try {
      const res = await put<MutationResponse>(
        `/storage/rclone/config/remotes/${encodeURIComponent(cleanName)}`,
        { type: remoteTypeInput.trim().toLowerCase(), options }
      );
      applyConfigState(res.config);
      syncResults = res.sync?.results || [];
      modalOpen = false;
      notice = `Remote '${cleanName}' disimpan ke Gateway dan disinkronkan.`;
    } catch (cause) {
      modalError = cause instanceof Error ? cause.message : 'Gagal menyimpan remote rclone.';
    } finally {
      savingRemote = false;
    }
  }

  async function deleteRemote(name: string) {
    if (deletingRemote) return;
    deletingRemote = name;
    error = '';
    notice = '';
    try {
      const res = await remove<MutationResponse>(
        `/storage/rclone/config/remotes/${encodeURIComponent(name)}`
      );
      applyConfigState(res.config);
      syncResults = res.sync?.results || [];
      notice = `Remote '${name}' dihapus dari rclone.conf.`;
    } catch (cause) {
      error = cause instanceof Error ? cause.message : 'Gagal menghapus remote rclone.';
    } finally {
      deletingRemote = '';
    }
  }

  async function saveIniConfig() {
    if (savingIni) return;
    savingIni = true;
    error = '';
    notice = '';
    try {
      const res = await put<MutationResponse>('/storage/rclone/config/ini', { ini: iniDraft });
      applyConfigState(res.config);
      syncResults = res.sync?.results || [];
      notice = 'File INI rclone.conf disimpan dan disinkronkan ke worker.';
    } catch (cause) {
      error = cause instanceof Error ? cause.message : 'Gagal menyimpan INI rclone.conf.';
    } finally {
      savingIni = false;
    }
  }

  async function importIniSnippet() {
    if (!importDraft.trim() || importingIni) return;
    importingIni = true;
    error = '';
    notice = '';
    try {
      const res = await post<MutationResponse>('/storage/rclone/config/import', { ini: importDraft });
      applyConfigState(res.config);
      syncResults = res.sync?.results || [];
      importDraft = '';
      importOpen = false;
      notice = 'Blok remote INI berhasil diimpor dan disinkronkan.';
    } catch (cause) {
      error = cause instanceof Error ? cause.message : 'Gagal mengimpor blok INI.';
    } finally {
      importingIni = false;
    }
  }

  async function syncFleetNow() {
    if (syncingFleet) return;
    syncingFleet = true;
    error = '';
    notice = '';
    try {
      const res = await post<MutationResponse>('/storage/rclone/config/sync', {});
      applyConfigState(res.config);
      syncResults = res.sync?.results || [];
      notice = 'Sinkronisasi rclone.conf ke semua worker selesai.';
    } catch (cause) {
      error = cause instanceof Error ? cause.message : 'Gagal menyinkronkan rclone.conf ke worker.';
    } finally {
      syncingFleet = false;
    }
  }

  async function probeRemote(remoteName: string) {
    if (!probeWorker || probingRemote) return;
    probingRemote = remoteName;
    error = '';
    try {
      const result = await post<ProbeResult>('/storage/rclone/config/probe', {
        remote: remoteName,
        worker: probeWorker,
      });
      probeResults = { ...probeResults, [remoteName]: result };
    } catch (cause) {
      probeResults = {
        ...probeResults,
        [remoteName]: {
          ok: false,
          worker: probeWorker,
          remote: remoteName,
          message: cause instanceof Error ? cause.message : 'Tes koneksi gagal.',
        },
      };
    } finally {
      probingRemote = '';
    }
  }

  async function saveManagedTeraboxSession(event: SubmitEvent) {
    event.preventDefault();
    if (!teraboxCookieDraft.trim() || savingTeraboxSession) return;
    savingTeraboxSession = true;
    error = '';
    notice = '';
    try {
      const res = await put<TeraBoxSessionStatus & { rclone_sync?: { results?: WorkerSyncOutcome[] } }>(
        '/pikpak/terabox/session',
        { cookie: teraboxCookieDraft.trim() }
      );
      teraboxCookieDraft = '';
      syncResults = res.rclone_sync?.results || [];
      notice = 'Sesi TeraBox tersimpan dan remote [terabox] otomatis disinkronkan ke worker.';
      await loadAll();
    } catch (cause) {
      error = cause instanceof Error ? cause.message : 'Gagal menyimpan cookie Sesi TeraBox.';
    } finally {
      savingTeraboxSession = false;
    }
  }

  async function removeManagedTeraboxSession() {
    if (deletingTeraboxSession) return;
    deletingTeraboxSession = true;
    error = '';
    notice = '';
    try {
      const res = await remove<TeraBoxSessionStatus & { rclone_sync?: { results?: WorkerSyncOutcome[] } }>(
        '/pikpak/terabox/session'
      );
      syncResults = res.rclone_sync?.results || [];
      notice = 'Sesi TeraBox dihapus dan section [terabox] dibersihkan dari rclone.conf.';
      await loadAll();
    } catch (cause) {
      error = cause instanceof Error ? cause.message : 'Gagal menghapus Sesi TeraBox.';
    } finally {
      deletingTeraboxSession = false;
    }
  }

  onMount(() => {
    void loadAll();
  });
</script>

<section class="card mt-4 space-y-5 p-4 sm:p-6" aria-label="Manajer Konfigurasi Rclone">
  <div class="flex flex-wrap items-start justify-between gap-3">
    <div>
      <h2 class="text-lg font-black sm:text-xl">Manajer Konfigurasi Rclone</h2>
      <p class="muted mt-1 text-xs sm:text-sm">
        Kelola remote <code class="font-mono">rclone.conf</code> terpusat di Gateway dengan nilai rahasia disamarkan (<code class="font-mono">***TERSUSUN***</code>) dan sinkronisasi otomatis ke worker aktif (<code class="font-mono">0600</code>).
      </p>
    </div>
    <div class="flex flex-wrap gap-2">
      <button type="button" class="button secondary !px-3 !py-1.5 text-xs sm:text-sm" disabled={loading} onclick={loadAll}>
        <RefreshCw size={14} class={loading ? 'animate-spin' : ''} />Muat ulang
      </button>
      <button type="button" class="button secondary !px-3 !py-1.5 text-xs sm:text-sm" disabled={syncingFleet} onclick={syncFleetNow}>
        <Server size={14} />{syncingFleet ? 'Menyinkronkan…' : 'Sinkronkan ke Worker'}
      </button>
      <button type="button" class="button !px-3 !py-1.5 text-xs sm:text-sm" onclick={openAddModal}>
        <Plus size={15} />Tambah Remote
      </button>
    </div>
  </div>

  {#if error}
    <p role="alert" class="rounded-xl border border-rose-300 bg-rose-50 p-3 text-xs text-rose-800 sm:text-sm dark:border-rose-900 dark:bg-rose-950/50 dark:text-rose-200">{error}</p>
  {/if}
  {#if notice}
    <p role="status" class="rounded-xl border border-emerald-300 bg-emerald-50 p-3 text-xs text-emerald-800 sm:text-sm dark:border-emerald-900 dark:bg-emerald-950/50 dark:text-emerald-200">{notice}</p>
  {/if}
  {#if syncResults.length}
    <div class="rounded-xl border border-[var(--line)] bg-[var(--surface-soft)] p-3 text-xs" role="status">
      <p class="font-bold">Hasil sinkronisasi worker:</p>
      <ul class="mt-1.5 flex flex-wrap gap-2">
        {#each syncResults as item (item.worker)}
          <li class="rounded-lg border border-[var(--line)] bg-[var(--panel-strong)] px-2.5 py-1 font-mono">
            {item.worker}: {syncActionLabel(item)}
          </li>
        {/each}
      </ul>
    </div>
  {/if}

  <!-- Managed [terabox] / Sesi TeraBox Card -->
  <div class="rounded-2xl border border-[var(--line)] bg-[var(--surface-soft)] p-4">
    <div class="flex flex-wrap items-center justify-between gap-2">
      <div class="flex items-center gap-2">
        <KeyRound size={17} class="text-[var(--brand)]" />
        <div>
          <h3 class="text-sm font-extrabold">Sesi TeraBox &amp; Remote <code class="font-mono">[terabox]</code></h3>
          <p class="muted text-xs">Menyimpan atau menghapus Sesi TeraBox otomatis memperbarui section <code class="font-mono">[terabox]</code> di <code class="font-mono">rclone.conf</code>.</p>
        </div>
      </div>
      <div class="flex items-center gap-2">
        {#if configState?.terabox_session?.needs_replacement}
          <span class="badge failed">Perlu diganti</span>
        {:else if configState?.terabox_session?.configured}
          <span class="badge succeeded">Aktif tersinkron</span>
        {:else}
          <span class="badge">Belum diatur</span>
        {/if}
      </div>
    </div>

    <form class="mt-3 flex flex-wrap items-end gap-2" onsubmit={saveManagedTeraboxSession}>
      <label class="min-w-[220px] flex-1 text-xs font-bold">
        Cookie NDUS TeraBox (Sinkron [terabox])
        <input
          class="field mt-1 text-xs"
          type="password"
          autocomplete="off"
          bind:value={teraboxCookieDraft}
          placeholder="Tempel nilai cookie ndus…"
          disabled={savingTeraboxSession || deletingTeraboxSession}
        />
      </label>
      <button
        type="submit"
        class="button !px-3 !py-2 text-xs"
        disabled={savingTeraboxSession || !teraboxCookieDraft.trim()}
      >
        <Save size={14} />{savingTeraboxSession ? 'Menyimpan…' : 'Simpan & Sinkron [terabox]'}
      </button>
      {#if configState?.terabox_session?.configured}
        <button
          type="button"
          class="button danger !px-3 !py-2 text-xs"
          disabled={deletingTeraboxSession || savingTeraboxSession}
          onclick={removeManagedTeraboxSession}
        >
          <Trash2 size={14} />Hapus Sesi
        </button>
      {/if}
    </form>
  </div>

  <!-- Configured Remotes List -->
  <div class="space-y-3">
    <div class="flex flex-wrap items-center justify-between gap-2">
      <h3 class="text-sm font-extrabold">Daftar Remote ({configState?.remotes?.length || 0})</h3>
      <label class="flex items-center gap-2 text-xs font-bold">
        <span class="muted">Worker uji koneksi:</span>
        <select class="field !py-1 text-xs" bind:value={probeWorker}>
          <option value="" disabled>Pilih worker</option>
          {#each workers as w (w.name)}
            <option value={w.name} disabled={w.enabled === false}>{w.name}{w.enabled === false ? ' (nonaktif)' : ''}</option>
          {/each}
        </select>
      </label>
    </div>

    {#if loading && !configState}
      <p class="muted py-4 text-center text-sm">Memuat konfigurasi rclone…</p>
    {:else if !(configState?.remotes?.length)}
      <div class="rounded-xl border border-dashed border-[var(--line)] p-6 text-center text-sm">
        <p class="font-bold">Belum ada remote Rclone terkonfigurasi</p>
        <p class="muted mt-1 text-xs">Tambahkan remote lewat tombol <b>Tambah Remote</b> atau simpan Sesi TeraBox di atas.</p>
      </div>
    {:else}
      <div class="space-y-2.5">
        {#each configState.remotes as remote (remote.name)}
          {@const probe = probeResults[remote.name]}
          <article class="rounded-xl border border-[var(--line)] bg-[var(--panel-strong)] p-3.5">
            <div class="flex flex-wrap items-start justify-between gap-2">
              <div class="min-w-0">
                <div class="flex flex-wrap items-center gap-2">
                  <Cloud size={15} class="text-[var(--brand)] shrink-0" />
                  <span class="font-mono text-sm font-black">{remote.name}</span>
                  <span class="badge">{rcloneTypeLabel(remote.type)}</span>
                  {#if remote.managed}
                    <span class="badge succeeded">Dikelola otomatis dari Sesi TeraBox</span>
                  {/if}
                </div>
                <div class="mt-2 flex flex-wrap gap-1.5 text-[11px]">
                  {#each Object.entries(remote.options || {}) as [k, v] (k)}
                    <span class="rounded-md border border-[var(--line)] bg-[var(--surface-soft)] px-2 py-0.5 font-mono">
                      {k} = {v}
                    </span>
                  {/each}
                </div>
                {#if probe}
                  <p class={`mt-2 flex items-center gap-1.5 text-xs font-semibold ${probe.ok ? 'text-emerald-700 dark:text-emerald-300' : 'text-rose-700 dark:text-rose-300'}`}>
                    {#if probe.ok}
                      <CheckCircle2 size={14} />Terhubung · {probe.items_count ?? 0} item di root ({probe.worker})
                    {:else}
                      <ShieldAlert size={14} />Gagal ({probe.error_code || 'ERROR'}): {probe.message}
                    {/if}
                  </p>
                {/if}
              </div>

              <div class="flex flex-wrap gap-1.5">
                <button
                  type="button"
                  class="button secondary !px-2.5 !py-1 text-xs"
                  aria-label={`Tes Koneksi ${remote.name}`}
                  disabled={!probeWorker || Boolean(probingRemote)}
                  onclick={() => void probeRemote(remote.name)}
                >
                  {probingRemote === remote.name ? 'Menguji…' : 'Tes Koneksi'}
                </button>
                {#if !remote.managed}
                  <button
                    type="button"
                    class="button secondary !px-2.5 !py-1 text-xs"
                    aria-label={`Edit remote ${remote.name}`}
                    onclick={() => openEditModal(remote)}
                  >
                    <Pencil size={13} />Edit
                  </button>
                  <button
                    type="button"
                    class="button danger !px-2.5 !py-1 text-xs"
                    aria-label={`Hapus remote ${remote.name}`}
                    disabled={deletingRemote === remote.name}
                    onclick={() => void deleteRemote(remote.name)}
                  >
                    <Trash2 size={13} />Hapus
                  </button>
                {/if}
              </div>
            </div>
          </article>
        {/each}
      </div>
    {/if}
  </div>

  <!-- Masked INI Editor + Quick Import -->
  <div class="space-y-3 rounded-2xl border border-[var(--line)] bg-[var(--surface-soft)] p-4">
    <div class="flex flex-wrap items-center justify-between gap-2">
      <div class="flex items-center gap-2">
        <FileCode2 size={16} class="text-[var(--brand)]" />
        <h3 class="text-sm font-extrabold">Editor INI <code class="font-mono">rclone.conf</code> (Rahasia Disamarkan)</h3>
      </div>
      <button type="button" class="button secondary !px-2.5 !py-1 text-xs" onclick={() => { importOpen = !importOpen; }}>
        <Upload size={13} />{importOpen ? 'Tutup Impor' : 'Tempel / Impor Blok INI'}
      </button>
    </div>

    {#if importOpen}
      <div class="space-y-2 rounded-xl border border-[var(--line)] bg-[var(--panel-strong)] p-3">
        <label class="block text-xs font-bold">
          Tempel blok remote dari <code class="font-mono">rclone config</code>
          <textarea
            class="field mt-1.5 min-h-[110px] font-mono text-xs"
            bind:value={importDraft}
            placeholder="[drive-baru]&#10;type = drive&#10;token = ..."
          ></textarea>
        </label>
        <div class="flex justify-end">
          <button
            type="button"
            class="button !px-3 !py-1.5 text-xs"
            disabled={importingIni || !importDraft.trim()}
            onclick={importIniSnippet}
          >
            <Upload size={13} />{importingIni ? 'Mengimpor…' : 'Impor & Sinkronkan'}
          </button>
        </div>
      </div>
    {/if}

    <p class="muted text-xs">
      Placeholder <code class="font-mono">***TERSUSUN***</code> mempertahankan nilai rahasia lama di disk saat disimpan. Tempel nilai baru di baris terkait bila ingin menggantinya.
    </p>
    <textarea
      aria-label="Editor INI rclone.conf"
      class="field min-h-[180px] font-mono text-xs"
      bind:value={iniDraft}
      spellcheck="false"
    ></textarea>
    <div class="flex justify-end">
      <button type="button" class="button !px-3.5 !py-2 text-xs sm:text-sm" disabled={savingIni} onclick={saveIniConfig}>
        <Save size={14} />{savingIni ? 'Menyimpan…' : 'Simpan INI & Sinkronkan'}
      </button>
    </div>
  </div>
</section>

<Modal
  class="themed-modal"
  transition={modalMotion}
  transitionParams={{ y: 10, duration: 220 }}
  open={modalOpen}
  onclose={() => !savingRemote && (modalOpen = false)}
  title={editingExisting ? `Edit remote ${remoteNameInput}` : 'Tambah Remote Rclone'}
  size="lg"
>
  <form class="space-y-4" onsubmit={saveRemote}>
    <div class="grid gap-3 sm:grid-cols-2">
      <label class="block text-xs font-bold">
        Nama remote
        <input
          class="field mt-1.5 font-mono text-xs"
          aria-label="Nama remote"
          bind:value={remoteNameInput}
          disabled={editingExisting || savingRemote}
          placeholder="mis. googledrive atau terabox-cadangan"
          required
        />
      </label>
      <label class="block text-xs font-bold">
        Tipe backend
        <select
          class="field mt-1.5 text-xs"
          aria-label="Tipe backend"
          bind:value={remoteTypeInput}
          onchange={handleBackendTypeChange}
          disabled={savingRemote}
        >
          {#each BACKEND_TYPES as backend (backend)}
            <option value={backend}>{rcloneTypeLabel(backend)} ({backend})</option>
          {/each}
        </select>
      </label>
    </div>

    <div class="space-y-2 rounded-xl border border-[var(--line)] bg-[var(--surface-soft)] p-3">
      <div class="flex items-center justify-between gap-2">
        <span class="text-xs font-extrabold">Opsi Konfigurasi</span>
        <button type="button" class="button secondary !px-2 !py-1 text-xs" onclick={addOptionRow}>
          <Plus size={12} />Tambah opsi
        </button>
      </div>
      {#each optionRows as row (row.id)}
        <div class="grid grid-cols-[minmax(0,0.9fr)_minmax(0,1.4fr)_auto] items-center gap-2">
          <input
            class="field font-mono text-xs"
            aria-label="Nama opsi"
            bind:value={row.key}
            placeholder="key (mis. client_id)"
            disabled={savingRemote}
          />
          <input
            class="field font-mono text-xs"
            aria-label={`Opsi ${row.key || 'nilai'}`}
            type={isRcloneSecretKey(row.key) ? 'password' : 'text'}
            autocomplete="off"
            bind:value={row.value}
            placeholder={
              editingExisting && isRcloneSecretKey(row.key)
                ? 'Biarkan kosong untuk mempertahankan rahasia lama'
                : 'nilai opsi'
            }
            disabled={savingRemote}
          />
          <button
            type="button"
            class="button secondary !px-2 !py-1.5 text-xs"
            aria-label="Hapus opsi"
            onclick={() => removeOptionRow(row.id)}
          >
            <Trash2 size={13} />
          </button>
        </div>
      {/each}
    </div>

    {#if modalError}
      <p role="alert" class="rounded-xl border border-rose-300 bg-rose-50 p-2.5 text-xs text-rose-800 dark:border-rose-900 dark:bg-rose-950/60 dark:text-rose-200">
        {modalError}
      </p>
    {/if}

    {#if remoteTypeInput === 'terabox'}
      <p class="flex items-start gap-2 rounded-xl border border-amber-300 bg-amber-50 p-2.5 text-xs text-amber-900 dark:border-amber-800 dark:bg-amber-950/60 dark:text-amber-200">
        <AlertTriangle size={14} class="mt-0.5 shrink-0" />
        <span>Nama <code class="font-mono">terabox</code> dicadangkan untuk sinkronisasi otomatis Sesi TeraBox. Gunakan nama lain seperti <code class="font-mono">terabox-cadangan</code> bila menambah akun ekstra.</span>
      </p>
    {/if}

    <div class="flex justify-end gap-2">
      <button type="button" class="button secondary" disabled={savingRemote} onclick={() => (modalOpen = false)}>Batal</button>
      <button type="submit" class="button" disabled={savingRemote || !remoteNameInput.trim()}>
        <Save size={14} />{savingRemote ? 'Menyimpan…' : 'Simpan & Sinkronkan'}
      </button>
    </div>
  </form>
</Modal>
