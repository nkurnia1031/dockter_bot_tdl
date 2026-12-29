<script lang="ts">
  import { onMount } from 'svelte';
  import { api, post, put } from '$lib/api';
  import { gatewayMode } from '$lib/gateway-mode.svelte';
  import { formatDate } from '$lib/presentation';
  import JobTable from './JobTable.svelte';
  import { tdlLaneLabel } from '$lib/tdl-lanes';
  import { normalizeLocalProfileCatalog, profileOptionLabel, profileOptionsForWorker, type LocalProfileOption } from '$lib/profile-catalog';
  import { Archive, Clipboard, Download, Play, RefreshCw } from '@lucide/svelte';

  let {
    embedded = false,
    onJobSubmitted,
  }: {
    embedded?: boolean;
    onJobSubmitted?: (info?: { message?: string }) => void;
  } = $props();
  type Worker = { name: string; enabled?: boolean };
  type TdlSession = { name: string; ready: boolean; code: string; identity_matches_metadata: boolean };
  type TdlDiagnostics = { worker: string; profile: string; checked_at: string; ready: boolean; identity_match: boolean; reason_codes: string[]; sessions: TdlSession[] };
  type BackupRun = { run_id: string; node_name: string; started_at?: string; status: string };
  let data = $state<any>({items:[]});
  let workers = $state<Worker[]>([]);
  let profiles = $state<LocalProfileOption[]>([]);
  let diagnosticWorker = $state('');
  let diagnosticProfile = $state('');
  let diagnostics = $state<TdlDiagnostics | null>(null);
  let diagnosticFailure = $state('');
  let diagnosticMessage = $state('');
  let diagnosticChoicesFailure = $state('');
  let diagnosing = $state(false);
  let verifyRunId = $state('');
  let verificationJob = $state<any | null>(null);
  let verificationSubmitting = $state(false);
  let verificationRefreshing = $state(false);
  let verificationFailure = $state('');
  let verificationMessage = $state('');
  let verificationTimer: ReturnType<typeof setInterval> | undefined;
  const runsForSelectedWorker = $derived<BackupRun[]>(
    (data.items || []).filter((item: BackupRun) => item.node_name === diagnosticWorker && item.status === 'complete')
  );
  const diagnosticWorkers = $derived(
    workers.filter((worker) => profiles.some((profile) => profile.workers.includes(worker.name)))
  );
  const diagnosticProfiles = $derived(profileOptionsForWorker(profiles, diagnosticWorker));
  const verificationReport = $derived<any | null>(
    verificationJob?.result?.value?.report || verificationJob?.result?.report || null
  );
  let draft = $state<any>({ enabled: true, schedule: '03:00', timezone: 'Asia/Jakarta', retention: 7, volume_size: '45m', channel: '', storage_trash_retention_days: 30, job_stall_timeout_seconds: 600, job_cancel_grace_seconds: 30 });
  let message = $state('');
  let pending = $state(false);
  let saving = $state(false);
  const isLite = $derived($gatewayMode === 'lite');
  async function load() {
    try {
      data = await api('/backups/status');
      draft = {
        enabled: data.enabled,
        schedule: data.schedule,
        timezone: data.timezone,
        retention: data.retention,
        volume_size: data.volume_size,
        channel: data.channel || '',
        storage_trash_retention_days: data.storage_trash_retention_days ?? 30,
        job_stall_timeout_seconds: data.job_stall_timeout_seconds ?? 600,
        job_cancel_grace_seconds: data.job_cancel_grace_seconds ?? 30,
      };
    } catch (cause) {
      message = cause instanceof Error ? cause.message : 'Status backup gagal dimuat.';
    }
  }
  async function run() {
    pending = true;
    try {
      await post('/backups');
      message = 'Backup gateway mulai dijalankan.';
      await load();
      onJobSubmitted?.({ message: 'Backup gateway mulai dijalankan.' });
    }
    finally { pending = false; }
  }
  async function saveSettings() {
    saving = true;
    try {
      await put('/backups/settings', {
        ...draft,
        retention: Number(draft.retention),
        storage_trash_retention_days: Number(draft.storage_trash_retention_days),
        job_stall_timeout_seconds: Number(draft.job_stall_timeout_seconds),
        job_cancel_grace_seconds: Number(draft.job_cancel_grace_seconds),
      });
      message = 'Pengaturan disimpan dan langsung berlaku.';
      await load();
    } catch (cause) {
      message = cause instanceof Error ? cause.message : 'Pengaturan backup gagal disimpan.';
    } finally { saving = false; }
  }
  async function loadDiagnosticChoices() {
    diagnosticChoicesFailure = '';
    try {
      const [workerResult, profileResult] = await Promise.all([
        api<{ items: Worker[] }>('/workers'),
        api<unknown>('/profiles/local'),
      ]);
      workers = workerResult.items || [];
      profiles = normalizeLocalProfileCatalog(profileResult);
      const choices = workers.filter((worker) => profiles.some((profile) => profile.workers.includes(worker.name)));
      diagnosticWorker = choices.some((worker) => worker.name === diagnosticWorker)
        ? diagnosticWorker
        : choices[0]?.name || '';
      const profileChoices = profileOptionsForWorker(profiles, diagnosticWorker);
      diagnosticProfile = profileChoices.some((profile) => profile.name === diagnosticProfile)
        ? diagnosticProfile
        : profileChoices[0]?.name || '';
    } catch (cause) {
      diagnosticChoicesFailure = cause instanceof Error ? cause.message : 'Daftar worker dan profil gagal dimuat.';
    }
  }
  function changeDiagnosticWorker(value: string) {
    diagnosticWorker = value;
    if (!profileOptionsForWorker(profiles, value).some((profile) => profile.name === diagnosticProfile)) {
      diagnosticProfile = profileOptionsForWorker(profiles, value)[0]?.name || '';
    }
  }
  function changeDiagnosticProfile(value: string) {
    diagnosticProfile = value;
    const selected = profiles.find((profile) => profile.name === value);
    if (!selected) return;
    if (selected.exclusive_worker) {
      diagnosticWorker = selected.exclusive_worker;
    } else if (!selected.workers.includes(diagnosticWorker)) {
      diagnosticWorker = selected.workers[0] || '';
    }
  }
  async function createDiagnostics() {
    if (!diagnosticWorker || !diagnosticProfile) return;
    diagnosing = true;
    diagnostics = null;
    diagnosticFailure = '';
    diagnosticMessage = '';
    try {
      diagnostics = await post<TdlDiagnostics>('/backups/tdl-diagnostics', {
        worker: diagnosticWorker,
        profile: diagnosticProfile,
      });
      diagnosticMessage = 'JSON diagnosis dibuat dari worker dan profil yang dipilih.';
    } catch (cause) {
      diagnosticFailure = cause instanceof Error ? cause.message : 'Diagnosis TDL gagal dijalankan.';
    } finally {
      diagnosing = false;
    }
  }
  function diagnosticsJson() {
    return diagnostics ? `${JSON.stringify(diagnostics, null, 2)}\n` : '';
  }
  function downloadDiagnostics() {
    if (!diagnostics) return;
    const blob = new Blob([diagnosticsJson()], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = 'tdl-diagnostics.json';
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
  async function copyDiagnostics() {
    if (!diagnostics) return;
    try {
      await navigator.clipboard.writeText(diagnosticsJson());
      diagnosticMessage = 'JSON diagnosis disalin.';
    } catch {
      diagnosticFailure = 'Clipboard tidak tersedia. Gunakan tombol Unduh JSON.';
    }
  }
  function stopVerificationPolling() {
    if (verificationTimer) clearInterval(verificationTimer);
    verificationTimer = undefined;
  }
  async function refreshVerificationJob() {
    const id = String(verificationJob?.id || '');
    if (!id || verificationRefreshing) return;
    verificationRefreshing = true;
    try {
      verificationJob = await api(`/jobs/${encodeURIComponent(id)}`);
      if (['succeeded', 'failed', 'cancelled'].includes(String(verificationJob?.status || ''))) {
        stopVerificationPolling();
      }
    } catch (cause) {
      verificationFailure = cause instanceof Error ? cause.message : 'Status verifikasi backup gagal dimuat.';
    } finally {
      verificationRefreshing = false;
    }
  }
  async function verifyBackupFromChannel() {
    if (!diagnosticWorker || !diagnosticProfile || !verifyRunId) return;
    stopVerificationPolling();
    verificationSubmitting = true;
    verificationJob = null;
    verificationFailure = '';
    verificationMessage = '';
    try {
      verificationJob = await api('/backups/verify', {
        method: 'POST',
        headers: { 'Idempotency-Key': crypto.randomUUID() },
        body: JSON.stringify({ worker: diagnosticWorker, profile: diagnosticProfile, run_id: verifyRunId }),
      });
      verificationMessage = 'Job diterima. Worker akan mengambil part dari channel backup lalu memeriksa arsip dan sesi.';
      onJobSubmitted?.({ message: 'Job verifikasi backup masuk antrean.' });
      if (!embedded && !['succeeded', 'failed', 'cancelled'].includes(String(verificationJob?.status || ''))) {
        verificationTimer = setInterval(() => { void refreshVerificationJob(); }, 2500);
      }
    } catch (cause) {
      verificationFailure = cause instanceof Error ? cause.message : 'Job verifikasi backup gagal dibuat.';
    } finally {
      verificationSubmitting = false;
    }
  }
  function verificationJson() {
    return verificationReport ? `${JSON.stringify(verificationReport, null, 2)}\n` : '';
  }
  function downloadVerificationJson() {
    if (!verificationReport) return;
    const url = URL.createObjectURL(new Blob([verificationJson()], { type: 'application/json' }));
    const link = document.createElement('a');
    link.href = url;
    link.download = `backup-verification-${verificationReport.worker}-${verificationReport.profile}-${verificationReport.run_id}.json`;
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
  async function copyVerificationJson() {
    if (!verificationReport) return;
    try {
      await navigator.clipboard.writeText(verificationJson());
      verificationMessage = 'JSON hasil verifikasi disalin.';
    } catch {
      verificationFailure = 'Clipboard tidak tersedia. Gunakan tombol Unduh JSON.';
    }
  }
  $effect(() => {
    if (!runsForSelectedWorker.some((item) => item.run_id === verifyRunId)) {
      verifyRunId = runsForSelectedWorker[0]?.run_id || '';
    }
  });
  onMount(() => {
    load();
    loadDiagnosticChoices();
    return () => stopVerificationPolling();
  });
</script>

{#if !embedded}
  <header class="flex flex-wrap items-end justify-between gap-4">
    <div>
      <p class="eyebrow">BACKUP</p>
      <h1 class="mt-2 text-3xl font-black tracking-tight sm:text-4xl">Backup terenkripsi</h1>
      <p class="muted mt-2">Backup gateway, riwayat arsip worker lama, jadwal, dan hasil upload channel.</p>
    </div>
    <div class="page-icon"><Archive size={23}/></div>
  </header>
{/if}

<div class={`${embedded ? '' : 'mt-5'} flex min-h-0 flex-1 flex-col gap-2.5 overflow-y-auto`}>
  <section class="card shrink-0 p-3">
    <div class="flex flex-wrap items-center justify-between gap-2">
      <div class="flex flex-wrap items-center gap-1.5">
        <h2 class="mr-1 text-sm font-extrabold">Konfigurasi aktif</h2>
        <span class="rounded-full border border-[var(--line)] bg-[var(--surface-soft)] px-2 py-0.5 text-[11px] font-medium">{data.schedule || '-'} · {data.timezone || '-'}</span>
        <span class="rounded-full border border-[var(--line)] bg-[var(--surface-soft)] px-2 py-0.5 text-[11px] font-medium">Retensi {data.retention ?? '-'}</span>
        <span class="rounded-full border border-[var(--line)] bg-[var(--surface-soft)] px-2 py-0.5 text-[11px] font-medium">Volume {data.volume_size || '-'}</span>
      </div>
      <div class="flex shrink-0 items-center gap-1.5">
        <button class="button secondary !min-h-0 !px-2.5 !py-1.5 text-xs" onclick={load}><RefreshCw size={13}/>Refresh</button>
        <button class="button !min-h-0 !px-3 !py-1.5 text-xs" onclick={run} disabled={pending || (!isLite && data.enabled === false)}><Play size={13}/>{pending ? 'Memulai...' : 'Backup sekarang'}</button>
      </div>
    </div>

    {#if isLite}
      <p class="mt-2 rounded-lg border border-amber-500/30 bg-amber-500/10 px-2.5 py-1.5 text-xs text-amber-800 dark:text-amber-200">Jadwal backup otomatis dimatikan pada mode Lite. Backup manual, verifikasi arsip, dan diagnosis worker tetap tersedia.</p>
    {/if}
    {#if message}
      <p class="mt-2 rounded-lg bg-[var(--brand-soft)] px-2.5 py-1.5 text-xs">{message}</p>
    {/if}

    <details class="mt-2 rounded-xl border border-[var(--line)] px-3 py-2">
      <summary class="cursor-pointer text-xs font-bold select-none">Ubah pengaturan backup dan operasi</summary>
      <div class="mt-2.5 grid gap-2 border-t border-[var(--line)] pt-2.5 sm:grid-cols-2 lg:grid-cols-3">
        <label class="flex items-center gap-2 text-xs font-bold"><input type="checkbox" bind:checked={draft.enabled}/>{isLite ? 'Jadwal aktif saat mode Full' : 'Jadwal backup aktif'}</label>
        <label class="text-xs font-bold">Jadwal harian<input class="field mt-1 !px-2.5 !py-1.5 text-xs" type="time" bind:value={draft.schedule}/></label>
        <label class="text-xs font-bold">Zona waktu<input class="field mt-1 !px-2.5 !py-1.5 text-xs" bind:value={draft.timezone} placeholder="Asia/Jakarta"/></label>
        <label class="text-xs font-bold">Jumlah backup disimpan<input class="field mt-1 !px-2.5 !py-1.5 text-xs" type="number" min="1" max="3650" bind:value={draft.retention}/></label>
        <label class="text-xs font-bold">Ukuran setiap arsip<input class="field mt-1 !px-2.5 !py-1.5 text-xs" bind:value={draft.volume_size} placeholder="45m"/></label>
        <label class="text-xs font-bold">Tujuan channel backup Telegram<input class="field mt-1 !px-2.5 !py-1.5 text-xs" bind:value={draft.channel} placeholder="-100123456789 · @channel · https://t.me/channel"/><span class="muted mt-0.5 block text-[10px] font-normal">Channel yang dapat diakses bot; nomor telepon tidak didukung.</span></label>
        <label class="text-xs font-bold">Retensi Trash Storage (hari)<input class="field mt-1 !px-2.5 !py-1.5 text-xs" type="number" min="1" max="3650" bind:value={draft.storage_trash_retention_days}/></label>
        <label class="text-xs font-bold">Timeout job macet (detik)<input class="field mt-1 !px-2.5 !py-1.5 text-xs" type="number" min="0" max="86400" bind:value={draft.job_stall_timeout_seconds}/></label>
        <label class="text-xs font-bold">Masa tunggu cancel (detik)<input class="field mt-1 !px-2.5 !py-1.5 text-xs" type="number" min="0" max="3600" bind:value={draft.job_cancel_grace_seconds}/></label>
      </div>
      <div class="mt-2.5 flex flex-wrap items-center justify-between gap-2 border-t border-[var(--line)] pt-2">
        <p class="muted text-[11px]">Tersimpan di volume backend dan langsung berlaku. Password arsip dikelola di Pengaturan Utility.</p>
        <button class="button !min-h-0 !px-3 !py-1.5 text-xs" onclick={saveSettings} disabled={saving}>{saving ? 'Menyimpan...' : 'Simpan pengaturan'}</button>
      </div>
    </details>
  </section>

  <div class="grid min-h-0 flex-1 gap-3 md:grid-cols-2">
    <section class="card flex min-h-0 flex-col gap-2 p-3" aria-labelledby="backup-diagnostics-title">
      <div>
        <h2 id="backup-diagnostics-title" class="text-sm font-extrabold">Diagnosis TDL worker</h2>
        <p class="muted mt-0.5 text-[11px]">Pemeriksaan identitas pada lane Download dan Export tanpa mengubah sesi.</p>
      </div>

      <div class="grid grid-cols-2 gap-2">
        <label class="text-xs font-bold">Worker
          <select class="field mt-1 !px-2.5 !py-1.5 text-xs" value={diagnosticWorker} onchange={(event) => changeDiagnosticWorker(event.currentTarget.value)} disabled={diagnosing}>
            <option value="">Pilih worker</option>
            {#each diagnosticWorkers as worker}<option value={worker.name}>{worker.name}{worker.enabled === false ? ' (nonaktif)' : ''}</option>{/each}
          </select>
        </label>
        <label class="text-xs font-bold">Profil
          <select class="field mt-1 !px-2.5 !py-1.5 text-xs" value={diagnosticProfile} onchange={(event) => changeDiagnosticProfile(event.currentTarget.value)} disabled={diagnosing}>
            <option value="">Pilih profil</option>
            {#each diagnosticProfiles as profile}<option value={profile.name}>{profileOptionLabel(profile)}</option>{/each}
          </select>
        </label>
      </div>

      <div>
        <button class="button !min-h-0 !px-3 !py-1.5 text-xs" onclick={createDiagnostics} disabled={diagnosing || !diagnosticWorker || !diagnosticProfile}>
          <RefreshCw size={13} class={diagnosing ? 'animate-spin' : ''}/>{diagnosing ? 'Memeriksa sesi...' : 'Buat JSON diagnosis'}
        </button>
      </div>

      {#if diagnosticChoicesFailure}<p class="rounded-lg bg-rose-950/50 px-2.5 py-1.5 text-xs text-rose-200" role="alert">{diagnosticChoicesFailure}<button class="ml-2 underline" onclick={loadDiagnosticChoices}>Muat ulang pilihan</button></p>{/if}
      {#if diagnosticFailure}<p class="rounded-lg bg-rose-950/50 px-2.5 py-1.5 text-xs text-rose-200" role="alert">{diagnosticFailure}</p>{/if}
      {#if diagnosticMessage}<p class="rounded-lg bg-[var(--brand-soft)] px-2.5 py-1.5 text-xs" role="status">{diagnosticMessage}</p>{/if}

      {#if diagnostics}
        <div class="min-h-0 max-h-48 flex-1 overflow-y-auto rounded-xl border border-[var(--line)] p-2.5">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div>
              <p class="text-xs font-bold">{diagnostics.worker} / {diagnostics.profile} · {diagnostics.ready ? 'Kedua sesi lolos' : 'Ada sesi yang gagal'}</p>
              <p class="muted mt-0.5 text-[11px]">Diperiksa {diagnostics.checked_at} · identitas {diagnostics.identity_match ? 'cocok' : 'tidak cocok'}</p>
            </div>
            <div class="flex gap-1.5">
              <button class="button secondary !min-h-0 !px-2 !py-1 text-[11px]" onclick={copyDiagnostics}><Clipboard size={12}/>Salin JSON</button>
              <button class="button secondary !min-h-0 !px-2 !py-1 text-[11px]" onclick={downloadDiagnostics}><Download size={12}/>Unduh JSON</button>
            </div>
          </div>
          {#if diagnostics.reason_codes.length}<p class="mt-2 text-xs text-rose-400">Alasan: {diagnostics.reason_codes.join(', ')}</p>{/if}
          <div class="mt-2 grid gap-1.5 sm:grid-cols-2">
            {#each diagnostics.sessions as item}
              <div class="rounded-lg bg-[var(--panel)] p-2 text-xs">
                <p class="font-bold">{tdlLaneLabel(item.name)} · {item.ready ? 'Siap' : 'Gagal'}</p>
                <p class="muted mt-0.5 text-[11px]">{item.code} · identitas {item.identity_matches_metadata ? 'cocok' : 'tidak cocok'}</p>
              </div>
            {/each}
          </div>
          <details class="mt-2">
            <summary class="cursor-pointer text-xs font-bold">Lihat JSON</summary>
            <pre class="mt-1.5 max-h-40 overflow-auto rounded-lg bg-[var(--panel)] p-2 text-[11px]">{diagnosticsJson()}</pre>
          </details>
        </div>
      {/if}
    </section>

    <section class="card flex min-h-0 flex-col gap-2 p-3" aria-labelledby="backup-verify-title">
      <div>
        <h2 id="backup-verify-title" class="text-sm font-extrabold">Verifikasi sesi dari channel</h2>
        <p class="muted mt-0.5 text-[11px]">Cocokkan caption worker, run, dan part dari channel, ekstrak dua sesi TDL profil terpilih, lalu uji tanpa mengubah file di channel.</p>
      </div>

      <label class="text-xs font-bold">Run backup lengkap untuk {diagnosticWorker || 'worker'}
        <select class="field mt-1 !px-2.5 !py-1.5 text-xs" bind:value={verifyRunId} disabled={verificationSubmitting || !runsForSelectedWorker.length}>
          <option value="">Pilih run backup</option>
          {#each runsForSelectedWorker as item (item.run_id)}<option value={item.run_id}>{item.run_id} · {formatDate(item.started_at)}</option>{/each}
        </select>
      </label>

      <div>
        <button class="button !min-h-0 !px-3 !py-1.5 text-xs" onclick={verifyBackupFromChannel} disabled={verificationSubmitting || !diagnosticWorker || !diagnosticProfile || !verifyRunId || workers.find((item) => item.name === diagnosticWorker)?.enabled === false}>
          <Download size={13}/>{verificationSubmitting ? 'Mengirim job...' : 'Unduh dari channel & uji sesi'}
        </button>
      </div>

      {#if !runsForSelectedWorker.length}<p class="muted text-[11px]">Belum ada run berstatus complete untuk worker ini.</p>{/if}
      {#if workers.find((item) => item.name === diagnosticWorker)?.enabled === false}<p class="rounded-lg bg-amber-950/40 px-2.5 py-1.5 text-xs text-amber-200" role="status">Worker nonaktif. Aktifkan worker sebelum menjalankan verifikasi.</p>{/if}
      {#if verificationFailure}<p class="rounded-lg bg-rose-950/50 px-2.5 py-1.5 text-xs text-rose-200" role="alert">{verificationFailure}</p>{/if}
      {#if verificationMessage}<p class="rounded-lg bg-[var(--brand-soft)] px-2.5 py-1.5 text-xs" role="status">{verificationMessage}</p>{/if}

      {#if verificationJob}
        <div class="min-h-0 max-h-48 flex-1 overflow-y-auto rounded-xl border border-[var(--line)] p-2.5">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div>
              <p class="text-xs font-bold">Job verifikasi · {verificationJob.worker} / {verificationJob.profile}</p>
              <p class="muted mt-0.5 font-mono text-[11px]">{verificationJob.id}</p>
            </div>
            <div class="flex items-center gap-1.5">
              <span class={`badge ${verificationJob.status}`}>{verificationJob.status}</span>
              <button class="button secondary !min-h-0 !px-2 !py-1 text-[11px]" onclick={refreshVerificationJob} disabled={verificationRefreshing || !verificationJob.id}>
                <RefreshCw size={12} class={verificationRefreshing ? 'animate-spin' : ''}/>Muat status
              </button>
            </div>
          </div>
          {#if verificationJob.progress?.message}<p class="muted mt-2 text-xs">{verificationJob.progress.message}</p>{/if}
          {#if verificationJob.error?.message}<p class="mt-2 text-xs text-rose-400">{verificationJob.error.message}</p>{/if}
          {#if verificationJob.status === 'succeeded' && verificationReport?.status === 'failed'}<p class="mt-2 rounded-lg bg-rose-950/40 p-2 text-xs text-rose-200">Job selesai dijalankan, tetapi ekstraksi atau pengujian isi gagal. Status job hanya menandai prosesnya selesai; lihat kode alasan pada laporan JSON.</p>{/if}
          {#if verificationReport}
            <div class="mt-2 rounded-lg bg-[var(--panel)] p-2.5">
              {#if verificationReport.status === 'verified' && verificationReport.canary_evidence_status === 'ready_for_operator_review'}
                <p class="mb-2 rounded-lg bg-emerald-950/40 p-2 text-xs text-emerald-200">Sesi TDL lolos; bukti siap ditinjau untuk canary.</p>
              {:else if verificationReport.status === 'verified' && verificationReport.canary_evidence_status === 'tdl_failed'}
                <p class="mb-2 rounded-lg bg-rose-950/40 p-2 text-xs text-rose-200">Arsip valid, tetapi sesi TDL pada worker/profil ini gagal. Belum aman untuk canary.</p>
              {:else if verificationReport.status === 'verified' && verificationReport.canary_evidence_status !== 'backup_failed'}
                <p class="mb-2 rounded-lg bg-amber-950/40 p-2 text-xs text-amber-200">Arsip lolos pemeriksaan file, tetapi profil belum dinyatakan siap untuk canary. Periksa diagnosis TDL dan status bukti pada JSON.</p>
              {/if}
              <div class="flex flex-wrap items-center justify-between gap-2">
                <div>
                  <p class="text-xs font-bold">Arsip {verificationReport.status === 'verified' ? 'terverifikasi' : 'gagal diverifikasi'}</p>
                  <p class="muted mt-0.5 text-[11px]">{verificationReport.worker} / {verificationReport.profile} · run {verificationReport.run_id} · {verificationReport.part_count} part</p>
                </div>
                <div class="flex gap-1.5">
                  <button class="button secondary !min-h-0 !px-2 !py-1 text-[11px]" onclick={copyVerificationJson}><Clipboard size={12}/>Salin JSON</button>
                  <button class="button secondary !min-h-0 !px-2 !py-1 text-[11px]" onclick={downloadVerificationJson}><Download size={12}/>Unduh JSON</button>
                </div>
              </div>
              {#if verificationReport.reason_codes?.length}<p class="mt-2 text-xs text-rose-400">Alasan: {verificationReport.reason_codes.join(', ')}</p>{/if}
              {#if verificationReport.sessions?.length}
                <div class="mt-2 grid gap-1.5 sm:grid-cols-2">
                  {#each verificationReport.sessions as session}
                    <div class="rounded-lg bg-[var(--panel-strong)] p-2 text-xs">
                      <p class="font-bold">Sesi {tdlLaneLabel(session.name)} · {session.content_test === 'not_run' ? 'belum diuji' : session.content_test === 'failed' ? 'isi tidak lengkap' : session.tdl_test === 'passed' ? 'TDL lolos' : session.tdl_test === 'failed' ? 'TDL gagal' : 'belum diuji'}</p>
                      <p class="muted mt-0.5 text-[11px]">{session.content_test === 'not_run' ? 'Belum diekstrak' : session.content_test === 'failed' ? 'File sesi hasil ekstraksi tidak lengkap' : session.identity_match ? 'Identitas cocok' : session.tdl_test === 'passed' ? 'Identitas tidak cocok' : 'Isi sesi hasil ekstraksi'}</p>
                    </div>
                  {/each}
                </div>
              {/if}
              {#if verificationReport.tdl_diagnostics}<p class="muted mt-1.5 text-[11px]">Diagnosis TDL: {verificationReport.tdl_diagnostics.ready ? 'siap' : 'gagal'} · identitas {verificationReport.tdl_diagnostics.identity_match ? 'cocok' : 'tidak cocok'}</p>{/if}
              {#if verificationReport.checksum_validation && verificationReport.checksum_validation !== 'verified'}<p class="mt-2 rounded-lg bg-amber-950/40 p-2 text-xs text-amber-200">Checksum katalog {verificationReport.checksum_validation === 'partial' ? 'hanya tersedia untuk sebagian part' : 'tidak tersedia'}. Isi sesi tetap diekstrak dan diuji langsung dengan TDL.</p>{/if}
              {#if verificationReport.download?.matched_parts?.length}
                <details class="mt-2">
                  <summary class="cursor-pointer text-xs font-bold">Lihat part dan message ID yang diunduh</summary>
                  <ul class="mt-1.5 space-y-1 text-[11px]">{#each verificationReport.download.matched_parts as item}<li><code>{item.name}</code> · message ID <code>{item.message_id}</code></li>{/each}</ul>
                </details>
              {/if}
              <details class="mt-2">
                <summary class="cursor-pointer text-xs font-bold">Lihat JSON canary lengkap</summary>
                <pre class="mt-1.5 max-h-40 overflow-auto rounded-lg bg-[var(--panel-strong)] p-2 text-[11px]">{verificationJson()}</pre>
              </details>
            </div>
          {/if}
        </div>
      {/if}
    </section>
  </div>

  <details class="card shrink-0 px-3 py-2">
    <summary class="flex cursor-pointer items-center justify-between gap-2 text-xs font-bold select-none">
      <span>Riwayat run backup <span class="muted font-normal">({(data.items || []).length})</span></span>
    </summary>
    <div class="responsive-card-table mt-2 max-h-60 overflow-auto border-t border-[var(--line)] pt-2">
      <table class="mobile-card-table w-full min-w-[760px] text-left text-xs">
        <thead class="border-b border-[var(--line)] text-[11px] uppercase text-[var(--muted)]">
          <tr><th class="py-2">Node</th><th>Run ID lengkap</th><th>Status</th><th>Mulai</th><th>Selesai</th><th>Error</th></tr>
        </thead>
        <tbody class="divide-y border-[var(--line)]">
          {#each data.items || [] as item}
            <tr>
              <td class="py-2 font-bold" data-label="Node">{item.node_name}</td>
              <td data-label="Run ID"><code class="select-all break-all text-[11px]">{item.run_id || '-'}</code></td>
              <td data-label="Status"><span class={`badge ${item.status}`}>{item.status}</span></td>
              <td data-label="Mulai">{formatDate(item.started_at)}</td>
              <td data-label="Selesai">{formatDate(item.completed_at)}</td>
              <td class="max-w-72 truncate text-rose-600" data-label="Error">{item.error || '-'}</td>
            </tr>
          {:else}
            <tr><td colspan="6" class="py-6 text-center muted empty-table-cell">Belum ada riwayat backup.</td></tr>
          {/each}
        </tbody>
      </table>
    </div>
  </details>
</div>

{#if !embedded}
  {#if !isLite}
    <JobTable kind="backup_node" title="Job backup"/>
  {/if}
  <JobTable kind="backup_verify" title="Job verifikasi arsip backup" view="history"/>
{/if}
