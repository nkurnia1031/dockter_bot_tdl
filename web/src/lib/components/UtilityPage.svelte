<script lang="ts">
  import { onDestroy } from 'svelte';
  import { api, post, remove } from '$lib/api';
  import type { VideoCpuMode } from '$lib/job-progress';
  import WorkspaceExplorer from './WorkspaceExplorer.svelte';
  import TargetPicker from './TargetPicker.svelte';
  import JobTable from './JobTable.svelte';
  import { FolderCog, Play, Plus, Trash2 } from '@lucide/svelte';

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

  let selected = $state<string[]>([]);
  let saved = $state<string[]>([]);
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

  const selectionKey = () => JSON.stringify({ worker, folders: [...selected].sort() });
  const currentFlattenPreview = $derived(
    utility === 'flatten' && flattenPreview?.selectionKey === selectionKey()
      ? flattenPreview
      : null
  );
  const terminalStates = new Set(['succeeded', 'failed', 'cancelled']);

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
<header class="flex flex-wrap items-end justify-between gap-4"><div><p class="eyebrow">UTILITY</p><h1 class="mt-2 text-3xl font-black tracking-tight sm:text-4xl">Utility workspace</h1><p class="muted mt-2">Jelajahi folder pada worker aktif dan proses beberapa folder sekaligus.</p></div><div class="page-icon"><FolderCog size={23}/></div></header>
{/if}

<div class={`${embedded ? '' : 'mt-7'} grid gap-5 xl:grid-cols-[1.15fr_.85fr]`}>
  <section class="card p-5 sm:p-6">
    <h2 class="font-extrabold">Worker dan folder workspace</h2><p class="muted mb-4 mt-1 text-sm">Utility berjalan pada worker yang dipilih, tanpa bergantung profile actor.</p>
    <TargetPicker purpose="utility" requireProfile={false} bind:worker requiresVerification={false} showReadiness={false} />
    <div class="mt-4"><WorkspaceExplorer bind:selected {worker} /></div>
  </section>
  <section class="card p-5 sm:p-6">
    <label class="block text-sm font-bold">Jenis operasi<select class="field mt-2" value={utility} onchange={changeUtility}><option value="pindah">Pindah / group</option><option value="compress">Compress 7z</option><option value="extract">Extract</option><option value="export">Organizer export</option><option value="flatten">Flatten folder</option><option value="video_convert">Konversi video</option><option value="image_compress">Kompres gambar</option><option value="media_pipeline">Video + gambar</option></select></label>
    {#if utility === 'pindah'}
      <label class="mt-4 block text-sm font-bold">
        Batas ukuran grup pindah
        <input class="field mt-2" type="text" bind:value={moveSize} placeholder={defaultMoveSize ? `Kosongkan untuk default (${defaultMoveSize})` : 'Kosongkan untuk default'} />
        <span class="muted mt-1 block text-xs font-normal">Opsional untuk job ini. Contoh: 500m, 4g, 1.5g.</span>
      </label>
    {/if}
    {#if utility === 'compress'}
      <div class="mt-4 space-y-4">
        <label class="block text-sm font-bold">
          Ukuran volume arsip 7z
          <input class="field mt-2" type="text" bind:value={compressSize} placeholder={defaultCompressSize ? `Kosongkan untuk default (${defaultCompressSize})` : 'Kosongkan untuk default'} />
          <span class="muted mt-1 block text-xs font-normal">Opsional untuk job ini. Contoh: 500m, 4g, 1.5g.</span>
        </label>
        <label class="block text-sm font-bold">
          Password arsip 7z
          <input class="field mt-2" type="password" bind:value={compressPassword} autocomplete="new-password" placeholder={defaultCompressPasswordConfigured ? 'Kosongkan untuk password default tersimpan' : 'Kosongkan untuk default'} />
          <span class="muted mt-1 block text-xs font-normal">Opsional untuk job ini (8–128 karakter). Kosongkan untuk memakai password default tersimpan.</span>
        </label>
      </div>
    {/if}
    {#if utility === 'extract'}<label class="mt-4 block text-sm font-bold">Password arsip<input class="field mt-2" type="password" bind:value={password} autocomplete="new-password" placeholder="Kosongkan untuk default"/></label>{/if}
    {#if utility === 'video_convert' || utility === 'media_pipeline'}
      <section class="mt-4 rounded-xl border border-[var(--line)] bg-[var(--surface-soft)] p-4" aria-label="Pengaturan konversi video">
        <h3 class="font-bold">Pengaturan video untuk job ini</h3>
        <div class="mt-3 grid gap-3 sm:grid-cols-2">
          <label class="block text-sm font-semibold">Codec
            <select class="field mt-1" aria-label="Codec video" value={videoCodec} onchange={changeVideoCodec}>
              <option value="h265">H.265 (HEVC)</option><option value="h264">H.264 (AVC)</option>
            </select>
          </label>
          <label class="block text-sm font-semibold">Resolusi maksimum
            <select class="field mt-1" aria-label="Resolusi video" bind:value={videoResolution}>
              <option value="720p">720p</option><option value="1080p">1080p</option><option value="original">Asli</option>
            </select>
          </label>
          <label class="block text-sm font-semibold sm:col-span-2">Kualitas · Terburuk → Terbaik
            <input class="mt-3 w-full accent-[var(--accent)]" aria-label="Kualitas video" type="range" min="0" max="51" step="1" bind:value={videoQuality} />
            <span class="muted mt-1 flex justify-between text-xs"><span>Terburuk</span><span>CRF {51 - videoQuality}</span><span>Terbaik</span></span>
          </label>
          <label class="block text-sm font-semibold">Kecepatan encode
            <select class="field mt-1" aria-label="Kecepatan encode" bind:value={videoSpeed}>
              <option value="ultrafast">ultrafast</option><option value="superfast">superfast</option><option value="veryfast">veryfast</option><option value="faster">faster</option><option value="fast">fast</option><option value="medium">medium</option><option value="slow">slow</option><option value="slower">slower</option><option value="veryslow">veryslow</option>
            </select>
          </label>
          <label class="block text-sm font-semibold">Mode CPU
            <select class="field mt-1" aria-label="Mode CPU" bind:value={videoCpuMode}>
              <option value="safe">Hemat</option>
              <option value="aggressive">Agresif</option>
            </select>
          </label>
        </div>
        {#if videoCpuMode === 'aggressive'}
          <p role="note" aria-label="Peringatan Mode Agresif" class="mt-3 rounded-lg border border-amber-500/40 bg-amber-500/10 p-2.5 text-xs text-amber-900 dark:text-amber-200">
            Mode Agresif memakai seluruh CPU yang dibutuhkan dan dapat memperlambat download, TTS, atau panel di worker yang sama. Maksimal 1 job Agresif aktif per worker.
          </p>
        {/if}
        <p class="muted mt-3 text-xs">Default H.265 mengikuti convert.py dan H.264 mengikuti convert3.py. Resolusi mempertahankan rasio aspek dan tidak memperbesar video sumber.</p>
      </section>
    {/if}
    <div class="mt-5 flex flex-wrap gap-2"><button class="button" onclick={run} disabled={!selected.length || pending}><Play size={16}/>{pending ? 'Memproses...' : utility === 'flatten' ? 'Preview Flatten' : 'Jalankan utility'}</button><button class="button secondary" onclick={saveFolders} disabled={!selected.length || pending}><Plus size={16}/>Simpan pilihan</button></div>
    {#if message}<p class="mt-4 rounded-xl bg-[var(--brand-soft)] p-3 text-sm" role="status">{message}</p>{/if}

    {#if currentFlattenPreview}
      <section class="mt-5 rounded-xl border border-[var(--line)] p-4" aria-label="Preview Flatten">
        <div class="flex flex-wrap items-start justify-between gap-3">
          <div><h3 class="font-bold">Preview Flatten</h3><p class="muted mt-1 text-sm">{currentFlattenPreview.summary.moves || 0} operasi · {currentFlattenPreview.summary.replaced || 0} file diganti · {currentFlattenPreview.summary.suffixed || 0} file diberi suffix · {currentFlattenPreview.summary.deleted || 0} folder kosong dihapus · {currentFlattenPreview.summary.skipped || 0} dilewati</p></div>
          {#if currentFlattenPreview.summary.action_count}<button class="button danger" onclick={applyFlatten} disabled={pending}>Terapkan Flatten</button>{/if}
        </div>
        <div class="mt-4 space-y-4">
          {#each currentFlattenPreview.details as detail}
            <article class="rounded-lg bg-[var(--surface-soft)] p-3">
              <h4 class="break-all font-mono text-xs font-bold">{detail.folder}</h4>
              {#each detail.flatten_preview.passes as pass}
                <div class="mt-3">
                  <p class="muted text-xs font-semibold">Putaran {pass.index}</p>
                  <ul class="mt-1 space-y-1 text-sm">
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

    <div class="mt-7"><h3 class="font-bold">Folder tersimpan</h3><div class="mt-2 space-y-2">{#each saved as path}<div class="flex items-center justify-between gap-2 rounded-xl border border-[var(--line)] px-3 py-2"><button class="min-w-0 truncate text-left font-mono text-xs" onclick={() => selected = selected.includes(path) ? selected : [...selected, path]}>{path}</button><button class="button ghost size-8 !p-0 text-rose-600" aria-label={`Hapus ${path}`} onclick={async () => { await remove(`/utility/folders?path=${encodeURIComponent(path)}`); await loadSaved(); }}><Trash2 size={15}/></button></div>{:else}<p class="muted text-sm">Belum ada folder tersimpan.</p>{/each}</div></div>
  </section>
</div>
{#if !embedded}
<JobTable kind="utility" title="Riwayat utility"/>
{/if}
