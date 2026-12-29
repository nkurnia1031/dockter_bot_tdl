<script lang="ts">
  import { onDestroy } from 'svelte';
  import { api, post, remove } from '$lib/api';
  import type { VideoCpuMode } from '$lib/job-progress';
  import WorkspaceExplorer from './WorkspaceExplorer.svelte';
  import TargetPicker from './TargetPicker.svelte';
  import JobTable from './JobTable.svelte';
  import { ArrowLeft, ArrowRight, ChevronRight, FolderCog, Play, Plus, Trash2 } from '@lucide/svelte';

  let {
    embedded = false,
    onJobSubmitted,
  }: {
    embedded?: boolean;
    onJobSubmitted?: (info?: { message?: string }) => void;
  } = $props();

  type Job = Record<string, any>;
  type FlattenAction = {
    type: 'delete_empty' | 'move' | 'merge' | 'replace' | 'skip_multiple';
    folder: string;
    source?: string;
    destination?: string;
    collision?: boolean;
    collision_reason?: 'different_size' | 'different_type';
    merge_summary?: { added: number; replaced: number; suffixed: number; merged_folders: number };
    item_count?: number;
  };
  type FlattenDetail = {
    folder: string;
    flatten_preview: {
      fingerprint: string;
      passes: { index: number; actions: FlattenAction[] }[];
      action_count: number;
      moves: number;
      deleted: number;
      skipped: number;
    };
  };
  type FlattenPreviewState = {
    selectionKey: string;
    details: FlattenDetail[];
    fingerprints: Record<string, string>;
    summary: Record<string, number>;
  };

  let wizardStep = $state<1 | 2>(1);
  let selected = $state<string[]>([]);
  let saved = $state<string[]>([]);
  let explorerCurrentPath = $state('/workspace');
  let explorerInitialPath = $state('');
  let utility = $state('pindah');
  let password = $state('');
  let moveSize = $state('');
  let compressSize = $state('');
  let compressPassword = $state('');
  let defaultMoveSize = $state('');
  let defaultCompressSize = $state('');
  let defaultCompressPasswordConfigured = $state(false);
  let pending = $state(false);
  let message = $state('');
  let worker = $state('');
  let videoCodec = $state<'h265' | 'h264'>('h265');
  let videoResolution = $state<'720p' | '1080p' | 'original'>('720p');
  let videoQuality = $state(21);
  let videoSpeed = $state('veryfast');
  let videoCpuMode = $state<VideoCpuMode>('safe');
  let flattenPreview = $state<FlattenPreviewState | null>(null);
  let pageDisposed = false;

  const SIZE_PATTERN = /^[1-9][0-9]{0,5}(?:\.[0-9]{1,2})?(?:[kmgt]i?b?|b)$/i;

  const canAdvanceToStep2 = $derived(selected.length > 0 && Boolean(worker));
  const selectionKey = () => JSON.stringify({ worker, folders: [...selected].sort() });
  const currentFlattenPreview = $derived(
    utility === 'flatten' && flattenPreview?.selectionKey === selectionKey()
      ? flattenPreview
      : null
  );
  const terminalStates = new Set(['succeeded', 'failed', 'cancelled']);

  function goToStep1() {
    wizardStep = 1;
  }

  function goToStep2() {
    if (!canAdvanceToStep2) return;
    explorerInitialPath = explorerCurrentPath;
    wizardStep = 2;
  }

  function handleWorkerChange() {
    explorerCurrentPath = '/workspace';
    explorerInitialPath = '';
  }

  function toggleSavedFolder(path: string) {
    selected = selected.includes(path)
      ? selected.filter((item) => item !== path)
      : [...selected, path];
  }

  async function removeSavedFolder(path: string) {
    try {
      await remove(`/utility/folders?path=${encodeURIComponent(path)}`);
      await loadSaved();
    } catch (cause) {
      message = cause instanceof Error ? cause.message : 'Folder tersimpan gagal dihapus.';
    }
  }

  async function loadSaved() {
    try { saved = (await api<{items:string[]}>('/utility/folders')).items || []; }
    catch (cause) { message = cause instanceof Error ? cause.message : 'Daftar folder gagal dimuat.'; }
  }

  async function loadSettings() {
    try {
      const data = await api<{
        move_size?: string;
        compress_size?: string;
        compress_password_configured?: boolean;
      }>('/utility/settings');
      defaultMoveSize = typeof data?.move_size === 'string' ? data.move_size : '';
      defaultCompressSize = typeof data?.compress_size === 'string' ? data.compress_size : '';
      defaultCompressPasswordConfigured = Boolean(data?.compress_password_configured);
    } catch {
      // Keep generic placeholders when defaults cannot be loaded.
    }
  }

  async function saveFolders() {
    for (const path of selected.filter((item) => !saved.includes(item))) await post('/utility/folders', { path });
    await loadSaved();
  }

  async function waitForJob(jobId: string): Promise<Job | null> {
    while (!pageDisposed) {
      const job = await api<Job>(`/jobs/${encodeURIComponent(jobId)}`);
      if (terminalStates.has(String(job.status))) return job;
      await new Promise((resolve) => window.setTimeout(resolve, 1500));
    }
    return null;
  }

  function jobResult(job: Job): Record<string, any> {
    const result = job.result?.value || job.result || {};
    return result && typeof result === 'object' ? result : {};
  }

  async function previewFlatten() {
    if (!selected.length) return;
    const previewKey = selectionKey();
    pending = true;
    flattenPreview = null;
    try {
      const submitted = await post<Job>('/utility/jobs', {
        utility: 'flatten', folders: selected, worker, flatten_action: 'preview'
      });
      if (!submitted.id) throw new Error('Job preview tidak mengembalikan ID.');
      message = 'Menyusun preview Flatten...';
      const job = await waitForJob(String(submitted.id));
      if (!job) return;
      if (job.status !== 'succeeded') {
        message = String(job.error?.message || 'Preview Flatten gagal.');
        return;
      }
      const result = jobResult(job);
      const details = Array.isArray(result.details)
        ? result.details.filter((item: any) => item?.flatten_preview?.fingerprint)
        : [];
      if (details.length !== selected.length) {
        throw new Error('Hasil preview tidak mencakup semua folder pilihan.');
      }
      if (selectionKey() !== previewKey) {
        message = 'Pilihan worker atau folder berubah. Buat preview baru.';
        return;
      }
      const fingerprints = Object.fromEntries(
        details.map((item: FlattenDetail) => [item.folder, item.flatten_preview.fingerprint])
      );
      flattenPreview = {
        selectionKey: previewKey,
        details,
        fingerprints,
        summary: result.summary || {}
      };
      const actionCount = Number(result.summary?.action_count || 0);
      message = actionCount
        ? `Preview siap: ${actionCount} tindakan pada ${details.length} folder.`
        : 'Preview selesai. Tidak ada perubahan yang perlu diterapkan.';
    } catch (cause) {
      message = cause instanceof Error ? cause.message : 'Preview Flatten gagal dibuat.';
    } finally {
      pending = false;
    }
  }

  async function applyFlatten() {
    const preview = currentFlattenPreview;
    if (!preview || !preview.summary.action_count || pending) return;
    const confirmed = window.confirm(
      `Terapkan ${preview.summary.action_count} tindakan Flatten pada ${preview.details.length} folder?`
    );
    if (!confirmed) return;

    pending = true;
    try {
      const submitted = await post<Job>('/utility/jobs', {
        utility: 'flatten',
        folders: preview.details.map((item) => item.folder),
        worker,
        flatten_action: 'apply',
        flatten_fingerprints: preview.fingerprints
      });
      if (!submitted.id) throw new Error('Job apply tidak mengembalikan ID.');
      flattenPreview = null;
      if (embedded && onJobSubmitted) {
        onJobSubmitted({ message: 'Apply Flatten masuk antrean.' });
        return;
      }
      message = 'Apply Flatten berjalan pada worker terpilih...';
      const job = await waitForJob(String(submitted.id));
      if (!job) return;
      message = job.status === 'succeeded'
        ? 'Flatten selesai.'
        : String(job.error?.message || 'Apply Flatten gagal. Buat preview baru sebelum mencoba lagi.');
    } catch (cause) {
      message = cause instanceof Error ? cause.message : 'Apply Flatten gagal dibuat.';
    } finally {
      pending = false;
    }
  }

  async function run() {
    if (utility === 'flatten') {
      await previewFlatten();
      return;
    }
    const trimmedMoveSize = moveSize.trim();
    const trimmedCompressSize = compressSize.trim();
    const trimmedCompressPassword = compressPassword.trim();
    if (utility === 'pindah' && trimmedMoveSize && !SIZE_PATTERN.test(trimmedMoveSize)) {
      message = 'Ukuran harus berupa angka positif dengan satuan, misalnya 500m, 4g, atau 1.5g.';
      return;
    }
    if (utility === 'compress' && trimmedCompressSize && !SIZE_PATTERN.test(trimmedCompressSize)) {
      message = 'Ukuran harus berupa angka positif dengan satuan, misalnya 500m, 4g, atau 1.5g.';
      return;
    }
    if (
      utility === 'compress' &&
      trimmedCompressPassword &&
      (trimmedCompressPassword.length < 8 || trimmedCompressPassword.length > 128)
    ) {
      message = 'Password compress harus terdiri dari 8 sampai 128 karakter.';
      return;
    }
    pending = true;
    try {
      const includesVideo = utility === 'video_convert' || utility === 'media_pipeline';
      await post('/utility/jobs', {
        utility,
        folders: selected,
        worker,
        ...(utility === 'extract' && password ? { password } : {}),
        ...(utility === 'pindah' && trimmedMoveSize ? { move_size: trimmedMoveSize } : {}),
        ...(utility === 'compress' && trimmedCompressSize ? { compress_size: trimmedCompressSize } : {}),
        ...(utility === 'compress' && trimmedCompressPassword ? { compress_password: trimmedCompressPassword } : {}),
        ...(includesVideo ? {
          video_options: {
            codec: videoCodec,
            resolution: videoResolution,
            crf: 51 - videoQuality,
            speed: videoSpeed,
            cpu_mode: videoCpuMode
          }
        } : {})
      });
      if (utility === 'compress' && trimmedCompressPassword) compressPassword = '';
      message = `${selected.length} folder masuk antrean utility.`;
      onJobSubmitted?.({ message });
    } catch (cause) { message = cause instanceof Error ? cause.message : 'Utility gagal dibuat.'; }
    finally { pending = false; }
  }

  function changeUtility(event: Event) {
    utility = (event.currentTarget as HTMLSelectElement).value;
    flattenPreview = null;
    if (utility !== 'extract') password = '';
    if (utility !== 'pindah') moveSize = '';
    if (utility !== 'compress') {
      compressSize = '';
      compressPassword = '';
    }
    message = '';
  }

  function changeVideoCodec(event: Event) {
    videoCodec = (event.currentTarget as HTMLSelectElement).value as 'h265' | 'h264';
    if (videoCodec === 'h265') {
      videoResolution = '720p';
      videoQuality = 21; // CRF 30 from convert.py
    } else {
      videoResolution = '1080p';
      videoQuality = 33; // CRF 18 from convert3.py
    }
    videoSpeed = 'veryfast';
  }

  onDestroy(() => { pageDisposed = true; });
  void loadSaved();
  void loadSettings();
</script>

{#if !embedded}
<header class="flex flex-wrap items-end justify-between gap-3">
  <div>
    <p class="eyebrow">UTILITY</p>
    <h1 class="mt-1 text-2xl font-black tracking-tight sm:text-3xl">Utility workspace</h1>
    <p class="muted mt-1 text-sm">Jelajahi folder pada worker aktif dan proses beberapa folder sekaligus.</p>
  </div>
  <div class="page-icon"><FolderCog size={23}/></div>
</header>
{/if}

<section
  class={embedded
    ? 'flex flex-col lg:min-h-0 lg:flex-1 lg:overflow-hidden'
    : 'card mt-4 flex max-h-[calc(100dvh-11.5rem)] min-h-[26rem] flex-col overflow-hidden p-3.5 sm:p-4'}
>
  <nav
    class="flex shrink-0 flex-wrap items-center gap-1.5 border-b border-[var(--line)] pb-2 text-xs"
    aria-label="Langkah wizard utility"
    data-testid="utility-wizard-steps"
  >
    <button
      type="button"
      class={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1 font-bold transition-colors ${
        wizardStep === 1
          ? 'border-sky-500/40 bg-sky-500/15 text-sky-700 dark:text-sky-300'
          : 'border-transparent text-[var(--muted)] hover:bg-[var(--surface-soft)] hover:text-[var(--ink)]'
      }`}
      aria-current={wizardStep === 1 ? 'step' : undefined}
      onclick={goToStep1}
    >
      <span>1. Pilih Worker &amp; Folder</span>
    </button>
    <ChevronRight size={14} class="muted shrink-0" />
    <button
      type="button"
      class={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1 font-bold transition-colors disabled:opacity-50 ${
        wizardStep === 2
          ? 'border-sky-500/40 bg-sky-500/15 text-sky-700 dark:text-sky-300'
          : 'border-transparent text-[var(--muted)] hover:bg-[var(--surface-soft)] hover:text-[var(--ink)]'
      }`}
      aria-current={wizardStep === 2 ? 'step' : undefined}
      disabled={!canAdvanceToStep2}
      onclick={goToStep2}
    >
      <span>2. Operasi &amp; Opsi</span>
    </button>
  </nav>

  {#if wizardStep === 1}
    <div class={`flex flex-col gap-2 pt-2 ${embedded ? 'lg:min-h-0 lg:flex-1 lg:overflow-hidden' : 'min-h-0 flex-1 overflow-hidden'}`}>
      <div class="shrink-0">
        <TargetPicker
          purpose="utility"
          requireProfile={false}
          bind:worker
          requiresVerification={false}
          showReadiness={false}
          onWorkerChange={handleWorkerChange}
        />
      </div>

      <div class={`flex flex-col ${embedded ? 'lg:min-h-0 lg:flex-1' : 'min-h-0 flex-1'}`}>
        <WorkspaceExplorer
          single={false}
          compact={true}
          bind:selected
          bind:current={explorerCurrentPath}
          initialPath={explorerInitialPath}
          {worker}
        />
      </div>

      <div class="shrink-0 rounded-xl border border-[var(--line)] bg-[var(--surface-soft)]/50 px-2.5 py-1.5">
        <div class="flex items-center gap-2">
          <span class="muted shrink-0 text-[11px] font-bold">Folder tersimpan</span>
          {#if saved.length}
            <div class="flex min-w-0 flex-1 flex-nowrap items-center gap-1 overflow-x-auto pb-0.5">
              {#each saved as path (path)}
                <span
                  class={`inline-flex shrink-0 items-center gap-0.5 rounded-full border py-0.5 pl-2 pr-1 font-mono text-[11px] ${
                    selected.includes(path)
                      ? 'border-violet-400/60 bg-violet-100/80 text-violet-800 dark:border-violet-700 dark:bg-violet-950/70 dark:text-violet-200'
                      : 'border-[var(--line)] bg-[var(--panel-strong)]'
                  }`}
                >
                  <button
                    type="button"
                    class="max-w-48 truncate text-left font-semibold"
                    onclick={() => toggleSavedFolder(path)}
                    title={selected.includes(path) ? `Batalkan pilihan ${path}` : `Pilih ${path}`}
                  >
                    {path}
                  </button>
                  <button
                    type="button"
                    class="grid size-4 shrink-0 place-items-center rounded-full text-rose-600 hover:bg-rose-500/15"
                    aria-label={`Hapus ${path}`}
                    onclick={() => void removeSavedFolder(path)}
                  >
                    <Trash2 size={11} />
                  </button>
                </span>
              {/each}
            </div>
          {:else}
            <span class="muted text-[11px]">Belum ada folder tersimpan.</span>
          {/if}
        </div>
      </div>
    </div>

    <footer class="mt-2 flex shrink-0 flex-wrap items-center justify-between gap-2 border-t border-[var(--line)] pt-2">
      <span class="muted text-xs font-semibold">{selected.length} folder dipilih</span>
      <div class="flex items-center gap-2">
        <button
          type="button"
          class="button secondary !min-h-0 !px-2.5 !py-1.5 text-xs"
          onclick={saveFolders}
          disabled={!selected.length || pending}
        >
          <Plus size={14} />Simpan pilihan
        </button>
        <button
          type="button"
          class="button primary !min-h-0 !px-3 !py-1.5 text-xs"
          onclick={goToStep2}
          disabled={selected.length === 0 || !worker}
        >
          Lanjut <ArrowRight size={14} />
        </button>
      </div>
    </footer>
  {:else}
    <div class="flex min-h-0 flex-1 flex-col gap-2.5 overflow-y-auto pt-2.5">
      <div class="flex shrink-0 flex-wrap items-center justify-between gap-2 rounded-xl border border-[var(--line)] bg-[var(--surface-soft)]/60 px-3 py-2 text-xs">
        <div class="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
          <span class="rounded-md bg-sky-500/15 px-2 py-0.5 font-bold text-sky-700 dark:text-sky-300">
            Worker: {worker}
          </span>
          <span class="font-bold">{selected.length} folder dipilih</span>
          <div class="flex min-w-0 flex-wrap items-center gap-1">
            {#each selected.slice(0, 3) as path (path)}
              <span class="max-w-44 truncate rounded-full border border-violet-200 bg-violet-50 px-2 py-0.5 font-mono text-[11px] font-semibold text-violet-700 dark:border-violet-900 dark:bg-violet-950 dark:text-violet-200">
                {path}
              </span>
            {/each}
            {#if selected.length > 3}
              <span class="muted text-[11px] font-semibold">+{selected.length - 3} lainnya</span>
            {/if}
          </div>
        </div>
        <button
          type="button"
          class="button ghost !min-h-0 shrink-0 !px-2 !py-1 text-xs font-bold text-sky-700 dark:text-sky-300"
          onclick={goToStep1}
        >
          Ubah folder
        </button>
      </div>

      <label class="block text-xs font-bold">
        Jenis operasi
        <select class="field mt-1 !min-h-0 !py-1.5 text-xs" value={utility} onchange={changeUtility}>
          <option value="pindah">Pindah / group</option>
          <option value="compress">Compress 7z</option>
          <option value="extract">Extract</option>
          <option value="export">Organizer export</option>
          <option value="flatten">Flatten folder</option>
          <option value="video_convert">Konversi video</option>
          <option value="image_compress">Kompres gambar</option>
          <option value="media_pipeline">Video + gambar</option>
        </select>
      </label>

      {#if utility === 'pindah'}
        <label class="block text-xs font-bold">
          Batas ukuran grup pindah
          <input
            class="field mt-1 !min-h-0 !py-1.5 text-xs"
            type="text"
            bind:value={moveSize}
            placeholder={defaultMoveSize ? `Kosongkan untuk default (${defaultMoveSize})` : 'Kosongkan untuk default'}
          />
          <span class="muted mt-1 block text-[11px] font-normal">Opsional untuk job ini. Contoh: 500m, 4g, 1.5g.</span>
        </label>
      {/if}

      {#if utility === 'compress'}
        <div class="grid gap-2.5 sm:grid-cols-2">
          <label class="block text-xs font-bold">
            Ukuran volume arsip 7z
            <input
              class="field mt-1 !min-h-0 !py-1.5 text-xs"
              type="text"
              bind:value={compressSize}
              placeholder={defaultCompressSize ? `Kosongkan untuk default (${defaultCompressSize})` : 'Kosongkan untuk default'}
            />
            <span class="muted mt-1 block text-[11px] font-normal">Opsional untuk job ini. Contoh: 500m, 4g, 1.5g.</span>
          </label>
          <label class="block text-xs font-bold">
            Password arsip 7z
            <input
              class="field mt-1 !min-h-0 !py-1.5 text-xs"
              type="password"
              bind:value={compressPassword}
              autocomplete="new-password"
              placeholder={defaultCompressPasswordConfigured ? 'Kosongkan untuk password default tersimpan' : 'Kosongkan untuk default'}
            />
            <span class="muted mt-1 block text-[11px] font-normal">Opsional (8–128 karakter). Kosongkan untuk memakai password default tersimpan.</span>
          </label>
        </div>
      {/if}

      {#if utility === 'extract'}
        <label class="block text-xs font-bold">
          Password arsip
          <input
            class="field mt-1 !min-h-0 !py-1.5 text-xs"
            type="password"
            bind:value={password}
            autocomplete="new-password"
            placeholder="Kosongkan untuk default"
          />
        </label>
      {/if}

      {#if utility === 'video_convert' || utility === 'media_pipeline'}
        <section class="rounded-xl border border-[var(--line)] bg-[var(--surface-soft)] p-3" aria-label="Pengaturan konversi video">
          <h3 class="text-xs font-bold">Pengaturan video untuk job ini</h3>
          <div class="mt-2 grid gap-2.5 sm:grid-cols-2 lg:grid-cols-4">
            <label class="block text-xs font-semibold">
              Codec
              <select class="field mt-1 !min-h-0 !py-1 text-xs" aria-label="Codec video" value={videoCodec} onchange={changeVideoCodec}>
                <option value="h265">H.265 (HEVC)</option>
                <option value="h264">H.264 (AVC)</option>
              </select>
            </label>
            <label class="block text-xs font-semibold">
              Resolusi maksimum
              <select class="field mt-1 !min-h-0 !py-1 text-xs" aria-label="Resolusi video" bind:value={videoResolution}>
                <option value="720p">720p</option>
                <option value="1080p">1080p</option>
                <option value="original">Asli</option>
              </select>
            </label>
            <label class="block text-xs font-semibold">
              Kecepatan encode
              <select class="field mt-1 !min-h-0 !py-1 text-xs" aria-label="Kecepatan encode" bind:value={videoSpeed}>
                <option value="ultrafast">ultrafast</option>
                <option value="superfast">superfast</option>
                <option value="veryfast">veryfast</option>
                <option value="faster">faster</option>
                <option value="fast">fast</option>
                <option value="medium">medium</option>
                <option value="slow">slow</option>
                <option value="slower">slower</option>
                <option value="veryslow">veryslow</option>
              </select>
            </label>
            <label class="block text-xs font-semibold">
              Mode CPU
              <select class="field mt-1 !min-h-0 !py-1 text-xs" aria-label="Mode CPU" bind:value={videoCpuMode}>
                <option value="safe">Hemat</option>
                <option value="aggressive">Agresif</option>
              </select>
            </label>
            <label class="block text-xs font-semibold sm:col-span-2 lg:col-span-4">
              <span class="flex items-center justify-between gap-2">
                <span>Kualitas · Terburuk → Terbaik</span>
                <span class="muted font-mono text-[11px]">CRF {51 - videoQuality}</span>
              </span>
              <input class="mt-1.5 w-full accent-[var(--accent)]" aria-label="Kualitas video" type="range" min="0" max="51" step="1" bind:value={videoQuality} />
            </label>
          </div>
          {#if videoCpuMode === 'aggressive'}
            <p role="note" aria-label="Peringatan Mode Agresif" class="mt-2 rounded-lg border border-amber-500/40 bg-amber-500/10 px-2.5 py-1.5 text-[11px] text-amber-900 dark:text-amber-200">
              Mode Agresif memakai seluruh CPU worker dan dapat memperlambat job lain (maks. 1 job Agresif aktif per worker).
            </p>
          {/if}
          <p class="muted mt-2 text-[11px]">Default H.265 mengikuti convert.py dan H.264 mengikuti convert3.py. Resolusi mempertahankan rasio aspek tanpa memperbesar sumber.</p>
        </section>
      {/if}

      {#if currentFlattenPreview}
        <section class="rounded-xl border border-[var(--line)] p-3" aria-label="Preview Flatten">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div>
              <h3 class="text-xs font-bold">Preview Flatten</h3>
              <p class="muted mt-0.5 text-[11px]">
                {currentFlattenPreview.summary.moves || 0} operasi · {currentFlattenPreview.summary.replaced || 0} file diganti · {currentFlattenPreview.summary.suffixed || 0} file diberi suffix · {currentFlattenPreview.summary.deleted || 0} folder kosong dihapus · {currentFlattenPreview.summary.skipped || 0} dilewati
              </p>
            </div>
          </div>
          <div class="mt-2 max-h-48 space-y-2.5 overflow-y-auto pr-1">
            {#each currentFlattenPreview.details as detail}
              <article class="rounded-lg bg-[var(--surface-soft)] p-2.5">
                <h4 class="break-all font-mono text-[11px] font-bold">{detail.folder}</h4>
                {#each detail.flatten_preview.passes as pass}
                  <div class="mt-2">
                    <p class="muted text-[11px] font-semibold">Putaran {pass.index}</p>
                    <ul class="mt-1 space-y-1 text-xs">
                      {#each pass.actions as action, index (`${pass.index}:${index}`)}
                        <li>
                          {#if action.type === 'delete_empty'}Hapus folder kosong: <code>{action.folder}</code>
                          {:else if action.type === 'move'}Pindah <code>{action.source}</code> → <code>{action.destination}</code> (hapus <code>{action.folder}</code>){#if action.collision_reason === 'different_size'} · ukuran berbeda, file disimpan dengan suffix{:else if action.collision} · nama bentrok, path diberi suffix{/if}
                          {:else if action.type === 'replace'}Ganti <code>{action.destination}</code> dengan <code>{action.source}</code> (ukuran sama)
                          {:else if action.type === 'merge'}Gabungkan <code>{action.source}</code> ke <code>{action.destination}</code>{#if action.merge_summary} · {action.merge_summary.added} ditambahkan, {action.merge_summary.replaced} diganti, {action.merge_summary.suffixed} diberi suffix{/if}
                          {:else}Lewati <code>{action.folder}</code> ({action.item_count} item){/if}
                        </li>
                      {/each}
                    </ul>
                  </div>
                {/each}
              </article>
            {/each}
          </div>
        </section>
      {/if}

      {#if message}
        <p class="rounded-xl bg-[var(--brand-soft)] px-3 py-2 text-xs" role="status">{message}</p>
      {/if}
    </div>

    <footer class="mt-2 flex shrink-0 flex-wrap items-center justify-between gap-2 border-t border-[var(--line)] pt-2">
      <button
        type="button"
        class="button secondary !min-h-0 !px-3 !py-1.5 text-xs"
        onclick={goToStep1}
        disabled={pending}
      >
        <ArrowLeft size={14} />Kembali
      </button>
      <div class="flex items-center gap-2">
        {#if utility === 'flatten' && currentFlattenPreview?.summary.action_count}
          <button
            type="button"
            class="button secondary !min-h-0 !px-2.5 !py-1.5 text-xs"
            onclick={run}
            disabled={!selected.length || pending}
          >
            {pending ? 'Memproses...' : 'Preview Flatten'}
          </button>
          <button
            type="button"
            class="button danger !min-h-0 !px-3 !py-1.5 text-xs"
            onclick={applyFlatten}
            disabled={pending}
          >
            Terapkan Flatten
          </button>
        {:else}
          <button
            type="button"
            class="button primary !min-h-0 !px-3 !py-1.5 text-xs"
            onclick={run}
            disabled={!selected.length || pending}
          >
            <Play size={14} />{pending ? 'Memproses...' : utility === 'flatten' ? 'Preview Flatten' : 'Jalankan utility'}
          </button>
        {/if}
      </div>
    </footer>
  {/if}
</section>

{#if !embedded}
  <div class="mt-6">
    <JobTable kind="utility" title="Riwayat utility"/>
  </div>
{/if}
