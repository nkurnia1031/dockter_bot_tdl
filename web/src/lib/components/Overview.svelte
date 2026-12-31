<script lang="ts">
  import { onMount } from 'svelte';
  import { api } from '$lib/api';
  import { gatewayMode } from '$lib/gateway-mode.svelte';
  import {
    ArrowUpRight, Clock3, Database, RefreshCw, Server, TriangleAlert
  } from '@lucide/svelte';

  type Job = {
    id: string;
    kind: string;
    worker: string;
    status: string;
    progress?: Record<string, unknown>;
    error?: Record<string, unknown>;
    created_at?: string;
    updated_at?: string;
    finished_at?: string;
  };
  type WorkerMetric = { worker: string; status: string; active_jobs?: number; enabled?: boolean };
  type WorkerReadiness = { name: string; status: 'success' | 'failed' | 'disabled' | 'unknown'; checked_at?: string; health_status?: string };
  type ReadinessCell = { worker: string; runtime: string; status: string; profile?: string | null };
  type OciAutoteraAttempt = { attempt: number; time: string; duration_s?: number; status: string; note?: string };
  type OciAutoteraInstance = {
    id?: string;
    display_name?: string;
    state?: string;
    shape?: string;
    ocpus?: number;
    memory_in_gbs?: number;
    public_ip?: string;
    time_created?: string;
  };
  type OciAutoteraReport = {
    available: boolean;
    status?: string;
    active?: boolean;
    display_name?: string;
    shape?: string;
    ocpus?: number;
    memory_in_gbs?: number;
    region?: string;
    availability_domain?: string;
    sleep_seconds?: number;
    started_at?: string;
    updated_at?: string;
    next_attempt_at?: string | null;
    total_attempts?: number;
    capacity_full_count?: number;
    rate_limited_count?: number;
    error_count?: number;
    last_note?: string;
    last_error?: string;
    instance?: OciAutoteraInstance | null;
    recent_attempts?: OciAutoteraAttempt[];
  };

  let loading = $state(false);
  let loaded = $state(false);
  let error = $state('');
  let partialWarning = $state('');
  let summary = $state<Record<string, unknown>>({});
  let activeJobs = $state<Job[]>([]);
  let failedJobs = $state<Job[]>([]);
  let workers = $state<WorkerMetric[]>([]);
  let workerReadiness = $state<WorkerReadiness[]>([]);
  let readiness = $state<ReadinessCell[]>([]);
  let ociReport = $state<OciAutoteraReport | null>(null);
  let lastUpdated = $state<Date | null>(null);
  let pageVisible = $state(true);
  const isLite = $derived($gatewayMode === 'lite');

  const serviceLabels: Record<string, string> = {
    resolver: 'Resolver', tts_helper: 'TTS runtime', quick_mode_runtime: 'Quick Mode', rclone_storage: 'Rclone'
  };
  const jobCounts = $derived((summary.jobs as Record<string, unknown> | undefined) || {});
  const summaryProfile = $derived(typeof summary.profile === 'string' ? summary.profile : '—');
  const summaryWorker = $derived(typeof summary.worker === 'string' ? summary.worker : '—');
  const displayedWorkers = $derived.by(() => {
    const byName = new Map(workers.map((worker) => [worker.worker, worker]));
    for (const worker of workerReadiness) {
      if (!byName.has(worker.name)) byName.set(worker.name, { worker: worker.name, status: 'unknown' });
    }
    return [...byName.values()].filter((worker) =>
      !isLite || !['local', 'worker-local'].includes(worker.worker)
    );
  });

  function jobTitle(job: Job): string {
    if (isLite) return job.kind.replaceAll('_', ' ');
    const name = typeof job.progress?.active_file === 'string' ? job.progress.active_file : '';
    return name.split(/[\\/]/).filter(Boolean).at(-1) || job.kind.replaceAll('_', ' ');
  }

  function failureLabel(job: Job): string {
    const code = job.error?.code || job.error?.reason_code;
    return typeof code === 'string' && /^[A-Z0-9_]{2,64}$/.test(code) ? code : 'Periksa detail job';
  }

  function workerReadinessLabel(worker: WorkerMetric): string {
    if (worker.enabled === false) return 'Nonaktif';
    if (worker.status === 'unresponsive') return 'Tidak merespons';
    const snapshot = workerReadiness.find((item) => item.name === worker.worker);
    if (!snapshot) return 'Belum discan';
    if (isLite) {
      return ({ ready: 'Siap', offline: 'Offline', stale: 'Status usang', unresponsive: 'Tidak merespons', unknown: 'Status belum diketahui', disabled: 'Nonaktif' } as Record<string, string>)[snapshot.health_status || 'unknown'] || 'Status belum diketahui';
    }
    if (snapshot.status === 'disabled') return 'Nonaktif';
    return snapshot.status === 'success' ? 'Siap' : 'Belum siap';
  }

  function workerReadinessClass(worker: WorkerMetric): string {
    const label = workerReadinessLabel(worker);
    return label === 'Siap' ? 'status-ready' : ['Belum siap', 'Offline', 'Tidak merespons'].includes(label) ? 'status-failed' : label === 'Status usang' ? 'status-warning' : 'status-neutral';
  }

  function workerActivityLabel(worker: WorkerMetric): string {
    return ({
      busy: 'Job berjalan', stale: 'Heartbeat terlambat', unresponsive: 'Worker tidak merespons', paused: 'Job dijeda',
      queued: 'Job mengantre', idle: 'Antrean kosong', disabled: 'Admission nonaktif'
    } as Record<string, string>)[worker.status] || 'Aktivitas belum diketahui';
  }

  function displayTime(value?: string): string {
    if (!value) return 'Waktu tidak tersedia';
    const date = new Date(value);
    return Number.isNaN(date.valueOf()) ? value : date.toLocaleString('id-ID', { dateStyle: 'short', timeStyle: 'short' });
  }

  function runtimeStatusLabel(status: string): string {
    return ({ ready: 'siap', failed: 'gagal', not_ready: 'belum siap', missing: 'belum ada', disabled: 'nonaktif', unknown: 'belum discan' } as Record<string, string>)[status]
      || status.replaceAll('_', ' ');
  }

  function runtimeCellClass(status: string): string {
    if (status === 'ready') return 'status-ready';
    if (['failed', 'not_ready'].includes(status)) return 'status-failed';
    if (status === 'disabled') return 'status-neutral';
    return 'status-warning';
  }

  const ociStatusMap: Record<string, { label: string; cls: string }> = {
    SUCCEEDED: { label: 'Instance dibuat', cls: 'status-ready' },
    ALREADY_EXISTS: { label: 'Instance aktif', cls: 'status-ready' },
    RUNNING: { label: 'Mencoba request', cls: 'status-running' },
    CAPACITY_FULL: { label: 'Menunggu kapasitas', cls: 'status-warning' },
    RATE_LIMITED: { label: 'Jeda rate limit', cls: 'status-warning' },
    TRANSIENT_ERROR: { label: 'Error sementara', cls: 'status-warning' },
    TIMEOUT: { label: 'Timeout, retry', cls: 'status-warning' },
    ERROR: { label: 'Perlu perhatian', cls: 'status-failed' },
    STOPPED: { label: 'Dihentikan', cls: 'status-neutral' },
  };

  function ociStatusMeta(status?: string): { label: string; cls: string } {
    return ociStatusMap[status || ''] || { label: status || 'Tidak diketahui', cls: 'status-warning' };
  }

  async function refresh() {
    loading = true;
    error = '';
    partialWarning = '';
    const readinessRequest = isLite
      ? api<{ items?: Array<{ name: string; enabled?: boolean; health_status?: string; health_checked_at?: string }> }>('/workers')
      : api<{ runtime_readiness?: { workers?: WorkerReadiness[]; cells?: ReadinessCell[] } }>('/profiles/local');
    const [results, ociResult] = await Promise.all([
      Promise.allSettled([
        api<Record<string, unknown>>('/dashboard/summary'),
        api<{ items: Job[] }>(`/jobs?status=queued,dispatched,running,paused&limit=${isLite ? 30 : 6}`),
        api<{ items: Job[] }>(`/jobs?status=failed&limit=${isLite ? 30 : 5}`),
        api<{ workers: WorkerMetric[] }>('/jobs/metrics?scope=global'),
        readinessRequest
      ] as const),
      api<OciAutoteraReport>('/runtime/oci-autotera').catch(() => null),
    ]);
    ociReport = ociResult && ociResult.available ? ociResult : null;
    const problems = results.flatMap((result, index) => result.status === 'rejected' ? [`Bagian ${index + 1} gagal dimuat`] : []);
    if (results[0].status === 'fulfilled') summary = results[0].value;
    if (results[1].status === 'fulfilled') activeJobs = (results[1].value.items || []).filter((job) => !isLite || job.kind !== 'backup_node').slice(0, 6);
    if (results[2].status === 'fulfilled') failedJobs = (results[2].value.items || []).filter((job) => !isLite || job.kind !== 'backup_node').slice(0, 5);
    if (results[3].status === 'fulfilled') workers = results[3].value.workers || [];
    if (results[4].status === 'fulfilled') {
      if (isLite) {
        const items = (results[4].value as { items?: Array<{ name: string; enabled?: boolean; health_status?: string; health_checked_at?: string }> }).items || [];
        workerReadiness = items.map((item) => ({
          name: item.name,
          status: item.enabled === false ? 'disabled' : item.health_status === 'ready' ? 'success' : item.health_status === 'offline' ? 'failed' : 'unknown',
          health_status: item.enabled === false ? 'disabled' : item.health_status || 'unknown',
          checked_at: item.health_checked_at || undefined,
        }));
        readiness = [];
      } else {
        const value = results[4].value as { runtime_readiness?: { workers?: WorkerReadiness[]; cells?: ReadinessCell[] } };
        workerReadiness = value.runtime_readiness?.workers || [];
        readiness = value.runtime_readiness?.cells || [];
      }
    }
    error = problems.length === results.length ? 'Ringkasan belum dapat dimuat. Periksa koneksi backend, lalu muat ulang.' : '';
    if (problems.length > 0 && problems.length < results.length) partialWarning = `${problems.length} bagian ringkasan belum tersedia. Muat ulang untuk mencoba lagi.`;
    loaded = true;
    lastUpdated = new Date();
    loading = false;
  }

  $effect(() => {
    const shouldPoll = isLite && pageVisible && activeJobs.length > 0;
    if (!shouldPoll) return;
    const timer = window.setInterval(() => {
      if (!loading) void refresh();
    }, 10_000);
    return () => window.clearInterval(timer);
  });

  onMount(() => {
    const updateVisibility = () => { pageVisible = !document.hidden; };
    updateVisibility();
    document.addEventListener('visibilitychange', updateVisibility);
    void refresh();
    return () => document.removeEventListener('visibilitychange', updateVisibility);
  });
</script>

<main class="overview-page">
  <header class="page-heading">
    <div>
      <p class="eyebrow">MONITOR · CONTROL CENTER</p>
      <h1>Ringkasan operasional</h1>
    <p class="muted">{isLite ? 'Status job remote dan konektivitas worker.' : 'Status job, worker, layanan, dan kegagalan terbaru.'}</p>
    </div>
    <div class="heading-actions">
      {#if lastUpdated}<span class="muted last-updated">Diperbarui {lastUpdated.toLocaleTimeString('id-ID', { hour: '2-digit', minute: '2-digit' })}</span>{/if}
      <button class="button secondary" type="button" aria-label="Muat ulang ringkasan" disabled={loading} onclick={refresh}>
        <RefreshCw size={15}/>{loading ? 'Memuat…' : 'Muat ulang'}
      </button>
    </div>
  </header>

  {#if error}<div class="notice notice-error" role="alert">{error}</div>
  {:else if partialWarning}<div class="notice notice-warning" role="status">{partialWarning}</div>
  {:else if !loaded}<div class="notice" role="status">Mengambil status operasional…</div>{/if}

  <section class="summary-grid" aria-label="Ringkasan job dan target">
    <article class="metric-card metric-accent"><span class="metric-label">Job aktif</span><strong class="metric-value">{jobCounts.active ?? '—'}</strong><span class="metric-foot">Menunggu atau sedang berjalan</span></article>
    <article class="metric-card metric-danger"><span class="metric-label">Gagal terbaru</span><strong class="metric-value">{jobCounts.failed ?? '—'}</strong><span class="metric-foot">Job gagal belum diarsipkan</span></article>
    <article class="metric-card"><span class="metric-label">Profil aktif</span><strong class="metric-value metric-name">{summaryProfile}</strong><span class="metric-foot">Target default control plane</span></article>
    <article class="metric-card"><span class="metric-label">Worker target</span><strong class="metric-value metric-name">{isLite ? 'Remote per job' : summaryWorker}</strong><span class="metric-foot">{isLite ? 'Pilih worker saat membuat job' : 'Job baru mengikuti route profil'}</span></article>
  </section>

  <section class="overview-columns">
    <article class="panel">
      <header class="panel-heading"><div><p class="eyebrow">ANTREAN</p><h2>Job aktif</h2></div><span class="count-badge">{activeJobs.length}</span></header>
      {#if activeJobs.length}
        <div class="compact-list">
          {#each activeJobs as job (job.id)}
            <a class="compact-row" href="/activity/">
              <span class="state-dot state-{job.status}" aria-hidden="true"></span>
              <span class="row-main"><strong>{jobTitle(job)}</strong><span class="muted">{job.kind.replaceAll('_', ' ')} · {job.worker}</span></span>
              <span class="status-pill status-{job.status}">{job.status}</span>
            </a>
          {/each}
        </div>
      {:else}<div class="empty-state">{loaded ? 'Tidak ada job aktif.' : 'Memuat daftar job…'}</div>{/if}
      <a class="panel-link" href="/activity/">Lihat semua aktivitas <ArrowUpRight size={14}/></a>
    </article>

    <article class="panel">
      <header class="panel-heading"><div><p class="eyebrow">INFRASTRUKTUR</p><h2>{isLite ? 'Worker remote' : 'Worker & layanan'}</h2></div><span class="count-badge">{displayedWorkers.length}</span></header>
      {#if displayedWorkers.length}
        <div class="compact-list">
          {#each displayedWorkers as worker (worker.worker)}
            <div class="worker-row">
              <span class="worker-glyph"><Server size={15}/></span>
              <span class="row-main"><strong>{worker.worker}</strong><span class="muted">{workerActivityLabel(worker)} · {worker.active_jobs || 0} job aktif</span></span>
              <span class="status-pill {workerReadinessClass(worker)}">{workerReadinessLabel(worker)}</span>
            </div>
          {/each}
          {#if !isLite}<div class="service-list" aria-label="Status runtime">
            {#each readiness as cell (`${cell.worker}-${cell.runtime}-${cell.profile || ''}`)}
              <span class="service-chip {runtimeCellClass(cell.status)}"><i aria-hidden="true"></i>{cell.worker} · {cell.profile ? `${cell.profile} · ` : ''}{serviceLabels[cell.runtime] || cell.runtime} {runtimeStatusLabel(cell.status)}</span>
            {/each}
            {#if readiness.length === 0 && loaded}<span class="muted service-empty">Belum ada runtime dari scan terakhir.</span>{/if}
          </div>{:else}<p class="muted px-3 pb-3 text-xs">Status koneksi menggunakan snapshot gateway.</p>{/if}
        </div>
      {:else}<div class="empty-state">{loaded ? 'Worker belum tersedia.' : 'Memuat status worker…'}</div>{/if}
    </article>
  </section>

  {#if ociReport?.available}
    <section class="panel oci-panel" aria-label="Laporan OCI Auto-Provision">
      <header class="panel-heading">
        <div>
          <p class="eyebrow">AUTO-PROVISION · BOT.UTAMA</p>
          <h2>OCI {ociReport.display_name || 'A1.Flex'}</h2>
        </div>
        <span class="status-pill {ociStatusMeta(ociReport.status).cls}">{ociStatusMeta(ociReport.status).label}</span>
      </header>

      <div class="oci-meta-grid">
        <div class="oci-stat">
          <span class="metric-label">Spesifikasi</span>
          <strong>{ociReport.shape || 'VM.Standard.A1.Flex'}</strong>
          <span class="muted">{ociReport.ocpus ?? 4} OCPU · {ociReport.memory_in_gbs ?? 24} GB · {ociReport.availability_domain || ociReport.region || 'ap-osaka-1'}</span>
        </div>
        <div class="oci-stat">
          <span class="metric-label">Percobaan</span>
          <strong>{ociReport.total_attempts ?? 0}x</strong>
          <span class="muted">{ociReport.capacity_full_count ?? 0} penuh · {ociReport.rate_limited_count ?? 0} rate-limit · {ociReport.error_count ?? 0} error</span>
        </div>
        <div class="oci-stat">
          <span class="metric-label">Update terakhir</span>
          <strong>{displayTime(ociReport.updated_at)}</strong>
          <span class="muted">{ociReport.last_note || '—'}</span>
        </div>
        <div class="oci-stat">
          <span class="metric-label">Jadwal berikutnya</span>
          <strong>{ociReport.active && ociReport.next_attempt_at ? displayTime(ociReport.next_attempt_at) : (ociReport.instance ? 'Selesai (auto-stop)' : 'Tidak aktif')}</strong>
          <span class="muted">Jeda {ociReport.sleep_seconds ?? 90} detik · tanpa notif Telegram</span>
        </div>
      </div>

      {#if ociReport.instance}
        <div class="oci-instance-box">
          <div><span class="metric-label">Public IP</span><strong>{ociReport.instance.public_ip || '(cek OCI Console)'}</strong></div>
          <div><span class="metric-label">State</span><strong>{ociReport.instance.state || 'RUNNING'}</strong></div>
          <div class="oci-ocid"><span class="metric-label">Instance OCID</span><code>{ociReport.instance.id || '—'}</code></div>
        </div>
      {/if}

      {#if ociReport.last_error && !ociReport.instance}
        <details class="oci-history oci-error-details">
          <summary>Lihat detail error terakhir</summary>
          <div class="oci-error-box">{ociReport.last_error}</div>
        </details>
      {/if}

      {#if ociReport.recent_attempts?.length}
        <details class="oci-history">
          <summary>Riwayat {ociReport.recent_attempts.length} percobaan terbaru</summary>
          <div class="oci-attempts-list">
            {#each ociReport.recent_attempts as item (item.attempt)}
              <div class="oci-attempt-row">
                <span class="oci-attempt-num">#{item.attempt}</span>
                <time class="muted">{displayTime(item.time)}</time>
                <span class="status-pill {ociStatusMeta(item.status).cls}">{item.status}</span>
                <span class="oci-attempt-note">{item.note || '—'}{#if item.duration_s !== undefined} ({item.duration_s}s){/if}</span>
              </div>
            {/each}
          </div>
        </details>
      {/if}
    </section>
  {/if}

  <section class="panel failure-panel">
    <header class="panel-heading"><div><p class="eyebrow">PERLU DILIHAT</p><h2>Kegagalan terbaru</h2></div><span class="count-badge count-danger"><TriangleAlert size={13}/>{failedJobs.length}</span></header>
    {#if failedJobs.length}
      <div class="failure-table" role="table" aria-label="Kegagalan terbaru">
        {#each failedJobs as job (job.id)}
          <a class="failure-row" href="/activity/" role="row">
            <span class="row-main"><strong>{jobTitle(job)}</strong><span class="muted">{job.kind.replaceAll('_', ' ')} · {job.worker}</span></span>
            <span class="failure-message">{failureLabel(job)}</span>
            <time class="muted">{displayTime(job.finished_at || job.updated_at || job.created_at)}</time>
          </a>
        {/each}
      </div>
    {:else}<div class="empty-state">{loaded ? 'Tidak ada kegagalan terbaru.' : 'Memuat riwayat…'}</div>{/if}
  </section>

  <footer class="overview-foot"><span><Clock3 size={13}/> {isLite ? 'Status diperbarui tiap 10 detik hanya saat job aktif dan tab terlihat.' : 'Ringkasan diperbarui manual; tidak ada polling saat idle.'}</span><span><Database size={13}/> {loaded ? 'Status backend tersedia' : 'Memuat status backend'}</span></footer>
</main>

<style>
  .overview-page { display: grid; gap: 1rem; }
  .page-heading { display: flex; min-height: 52px; align-items: center; justify-content: space-between; gap: 1rem; }
  .page-heading h1 { margin: .25rem 0 0; }
  .page-heading p:not(.eyebrow) { margin: .4rem 0 0; font-size: .72rem; }
  .heading-actions { display: flex; align-items: center; gap: .7rem; }
  .last-updated { font-family: "SFMono-Regular", Consolas, monospace; font-size: .62rem; white-space: nowrap; }
  .notice { padding: .7rem .85rem; border: 1px solid var(--line); border-radius: 9px; background: var(--panel); color: var(--muted); font-size: .7rem; }
  .notice-error { border-color: color-mix(in srgb, var(--danger) 30%, var(--line)); color: var(--danger); }
  .notice-warning { border-color: color-mix(in srgb, var(--warning) 30%, var(--line)); color: var(--warning); }
  .summary-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: .7rem; }
  .metric-card { position: relative; display: grid; min-height: 116px; align-content: start; gap: .38rem; overflow: hidden; padding: .85rem .9rem; border: 1px solid var(--line); border-radius: 12px; background: linear-gradient(145deg, var(--panel), color-mix(in srgb, var(--panel-soft) 70%, var(--panel))); }
  .metric-card::before { position: absolute; top: 0; bottom: 0; left: 0; width: 2px; background: var(--line-bright); content: ""; }
  .metric-accent::before { background: var(--brand); }
  .metric-danger::before { background: var(--danger); }
  .metric-label { color: var(--muted); font-family: "SFMono-Regular", Consolas, monospace; font-size: .61rem; letter-spacing: .06em; text-transform: uppercase; }
  .metric-value { color: var(--ink); font-size: 1.75rem; font-weight: 760; letter-spacing: -.055em; line-height: 1.1; }
  .metric-value.metric-name { overflow: hidden; font-size: 1.05rem; text-overflow: ellipsis; white-space: nowrap; }
  .metric-foot { color: var(--muted-dim); font-size: .61rem; }
  .overview-columns { display: grid; grid-template-columns: minmax(0, 1.05fr) minmax(0, .95fr); gap: .7rem; }
  .panel { min-width: 0; overflow: hidden; border: 1px solid var(--line); border-radius: 12px; background: var(--panel); }
  .panel-heading { display: flex; min-height: 55px; align-items: center; justify-content: space-between; gap: .8rem; padding: .7rem .9rem; border-bottom: 1px solid var(--line); }
  .panel-heading .eyebrow { margin: 0 0 .16rem; font-size: .53rem; }
  .panel-heading h2 { margin: 0; font-size: .87rem; font-weight: 720; }
  .count-badge { display: inline-flex; min-width: 25px; height: 25px; align-items: center; justify-content: center; gap: .27rem; padding: 0 .42rem; border: 1px solid var(--line); border-radius: 99px; background: var(--panel-soft); color: var(--muted); font-family: "SFMono-Regular", Consolas, monospace; font-size: .6rem; }
  .count-danger { border-color: color-mix(in srgb, var(--danger) 30%, var(--line)); color: var(--danger); }
  .compact-list { display: grid; }
  .compact-row, .worker-row { display: flex; min-width: 0; min-height: 56px; align-items: center; gap: .65rem; padding: .55rem .85rem; border-bottom: 1px solid color-mix(in srgb, var(--line) 75%, transparent); text-decoration: none; }
  .compact-row:hover { background: var(--panel-soft); }
  .row-main { display: grid; min-width: 0; flex: 1; gap: .16rem; }
  .row-main strong { overflow: hidden; color: var(--ink); font-size: .69rem; text-overflow: ellipsis; white-space: nowrap; }
  .row-main .muted { overflow: hidden; font-size: .59rem; text-overflow: ellipsis; white-space: nowrap; }
  .state-dot { width: 7px; height: 7px; flex: 0 0 auto; border-radius: 50%; background: var(--warning); }
  .state-running, .state-dispatched { background: var(--brand); }
  .state-succeeded { background: var(--success); }
  .state-failed { background: var(--danger); }
  .state-paused { background: var(--warning); }
  .worker-glyph { display: grid; width: 28px; height: 28px; flex: 0 0 auto; place-items: center; border: 1px solid var(--line-bright); border-radius: 8px; background: var(--panel-soft); color: var(--brand); }
  .service-list { display: flex; flex-wrap: wrap; gap: .35rem; padding: .65rem .85rem .75rem; }
  .service-chip { display: inline-flex; align-items: center; gap: .32rem; padding: .25rem .4rem; border: 1px solid color-mix(in srgb, var(--success) 25%, var(--line)); border-radius: 99px; background: color-mix(in srgb, var(--success) 6%, var(--panel)); color: var(--success); font-size: .55rem; }
  .service-chip i { width: 5px; height: 5px; border-radius: 50%; background: currentColor; }
  .service-chip.status-failed { border-color: color-mix(in srgb, var(--danger) 30%, var(--line)); background: color-mix(in srgb, var(--danger) 7%, var(--panel)); color: var(--danger); }
  .service-chip.status-warning { border-color: color-mix(in srgb, var(--warning) 30%, var(--line)); background: color-mix(in srgb, var(--warning) 7%, var(--panel)); color: var(--warning); }
  .service-chip.status-neutral { border-color: var(--line); background: var(--panel-soft); color: var(--muted); }
  .service-empty { font-size: .62rem; }
  .panel-link { display: flex; align-items: center; justify-content: flex-end; gap: .3rem; padding: .5rem .85rem; color: var(--brand); font-size: .62rem; font-weight: 700; text-decoration: none; }
  .panel-link:hover { color: var(--ink); }
  .failure-panel { margin-top: 0; }
  .failure-row { display: grid; min-height: 52px; grid-template-columns: minmax(130px, .8fr) minmax(120px, 1fr) auto; align-items: center; gap: .75rem; padding: .48rem .85rem; border-bottom: 1px solid color-mix(in srgb, var(--line) 75%, transparent); text-decoration: none; }
  .failure-row:last-child { border-bottom: 0; }
  .failure-row:hover { background: var(--panel-soft); }
  .failure-message { overflow: hidden; color: var(--danger); font-family: "SFMono-Regular", Consolas, monospace; font-size: .58rem; text-overflow: ellipsis; white-space: nowrap; }
  .failure-row time { font-family: "SFMono-Regular", Consolas, monospace; font-size: .55rem; white-space: nowrap; }
  .oci-meta-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: .65rem; padding: .75rem .9rem; border-bottom: 1px solid color-mix(in srgb, var(--line) 75%, transparent); }
  .oci-stat { display: grid; min-width: 0; align-content: start; gap: .2rem; }
  .oci-stat strong { overflow: hidden; color: var(--ink); font-size: .74rem; text-overflow: ellipsis; white-space: nowrap; }
  .oci-stat .muted { overflow: hidden; font-size: .57rem; text-overflow: ellipsis; white-space: nowrap; }
  .oci-instance-box { display: grid; grid-template-columns: auto auto minmax(0, 1fr); gap: .8rem; padding: .68rem .9rem; border-bottom: 1px solid color-mix(in srgb, var(--success) 25%, var(--line)); background: color-mix(in srgb, var(--success) 7%, var(--panel)); }
  .oci-instance-box > div { display: grid; gap: .16rem; min-width: 0; }
  .oci-instance-box strong { color: var(--success); font-size: .76rem; }
  .oci-ocid code { overflow: hidden; color: var(--ink); font-family: "SFMono-Regular", Consolas, monospace; font-size: .6rem; text-overflow: ellipsis; white-space: nowrap; }
  .oci-error-details summary { color: var(--danger); }
  .oci-error-box { margin-top: .45rem; padding: .55rem .7rem; border: 1px solid color-mix(in srgb, var(--danger) 30%, var(--line)); border-radius: 8px; background: color-mix(in srgb, var(--danger) 6%, var(--panel)); color: var(--danger); font-family: "SFMono-Regular", Consolas, monospace; font-size: .58rem; white-space: pre-wrap; word-break: break-word; }
  .oci-history { padding: .5rem .9rem .65rem; }
  .oci-history summary { cursor: pointer; color: var(--brand); font-size: .62rem; font-weight: 700; user-select: none; }
  .oci-attempts-list { display: grid; gap: .35rem; margin-top: .55rem; max-height: 220px; overflow-y: auto; }
  .oci-attempt-row { display: grid; grid-template-columns: 38px 110px auto minmax(0, 1fr); align-items: center; gap: .5rem; padding: .35rem .45rem; border: 1px solid color-mix(in srgb, var(--line) 70%, transparent); border-radius: 8px; background: var(--panel-soft); font-size: .58rem; }
  .oci-attempt-num { color: var(--muted); font-family: "SFMono-Regular", Consolas, monospace; font-weight: 700; }
  .oci-attempt-note { overflow: hidden; color: var(--ink); text-overflow: ellipsis; white-space: nowrap; }
  .overview-foot { display: flex; justify-content: space-between; gap: .6rem; color: var(--muted-dim); font-family: "SFMono-Regular", Consolas, monospace; font-size: .55rem; }
  .overview-foot span { display: inline-flex; align-items: center; gap: .3rem; }
  @media (max-width: 1050px) { .summary-grid, .oci-meta-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
  @media (max-width: 760px) {
    .oci-instance-box { grid-template-columns: 1fr; gap: .45rem; }
    .oci-attempt-row { grid-template-columns: 34px auto 1fr; }
    .oci-attempt-note { grid-column: 1 / -1; }
    .overview-page { gap: .7rem; }
    .page-heading { align-items: flex-start; }
    .page-heading h1 { font-size: 1.42rem; }
    .heading-actions { flex-direction: column-reverse; align-items: flex-end; gap: .3rem; }
    .last-updated { display: none; }
    .summary-grid { gap: .45rem; }
    .metric-card { min-height: 92px; gap: .26rem; padding: .64rem; }
    .metric-value { font-size: 1.4rem; }
    .metric-value.metric-name { font-size: .86rem; }
    .metric-label, .metric-foot { font-size: .51rem; }
    .overview-columns { grid-template-columns: 1fr; gap: .65rem; }
    .failure-row { grid-template-columns: minmax(0, 1fr) auto; gap: .24rem .55rem; padding: .55rem .68rem; }
    .failure-row .row-main { grid-column: 1; }
    .failure-message { grid-column: 1; }
    .failure-row time { grid-column: 2; grid-row: 1 / span 2; }
    .overview-foot { flex-direction: column; }
  }
</style>
