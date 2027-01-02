<script lang="ts">
  import { onMount } from 'svelte';
  import { api } from '$lib/api';
  import {
    formatOciTime,
    ociAttemptTarget,
    ociStatusMeta,
    type OciAutoteraReport,
    type OciAutoteraTargetState
  } from '$lib/oci-autotera';
  import OciCostPanel from './OciCostPanel.svelte';
  import {
    Check, Clock3, Copy, Cpu, HardDrive, RefreshCw, Server, TriangleAlert
  } from '@lucide/svelte';

  let loading = $state(false);
  let loaded = $state(false);
  let error = $state('');
  let report = $state<OciAutoteraReport | null>(null);
  let autoRefresh = $state(true);
  let pageVisible = $state(true);
  let targetFilter = $state<string>('ALL');
  let copiedField = $state<string>('');
  let lastFetched = $state<Date | null>(null);
  let costRefreshTick = $state(0);

  const targets = $derived(
    report?.targets?.length ? report.targets : ['worker-4-24']
  );

  const targetCards = $derived.by<OciAutoteraTargetState[]>(() => {
    const map = report?.target_states;
    if (!map) return [];
    return targets
      .map((name) => map[name])
      .filter((item): item is OciAutoteraTargetState => Boolean(item));
  });

  const attempts = $derived(report?.recent_attempts || []);
  const isRunnerActive = $derived(Boolean(report?.available && report?.active));

  const filteredAttempts = $derived.by(() => {
    if (targetFilter === 'ALL') return attempts;
    return attempts.filter((item) => ociAttemptTarget(item) === targetFilter);
  });

  const targetSummaryText = $derived.by(() => {
    const counts = report?.attempts_by_target;
    if (!counts) return 'Bergantian tiap percobaan';
    return targets.map((label) => `${label}: ${counts[label] ?? 0}x`).join(' · ');
  });

  async function refresh(includeCost = false) {
    loading = true;
    error = '';
    if (includeCost) costRefreshTick += 1;
    try {
      report = await api<OciAutoteraReport>('/runtime/oci-autotera');
      loaded = true;
      lastFetched = new Date();
    } catch {
      error = 'Gagal memuat laporan OCI Auto-Provision dari backend.';
    } finally {
      loading = false;
    }
  }

  async function copyValue(field: string, value?: string) {
    if (!value) return;
    try {
      await navigator.clipboard.writeText(value);
      copiedField = field;
      window.setTimeout(() => {
        if (copiedField === field) copiedField = '';
      }, 1800);
    } catch {
      // Clipboard unavailable in restricted contexts
    }
  }

  $effect(() => {
    const shouldPoll = autoRefresh && pageVisible && isRunnerActive;
    if (!shouldPoll) return;
    const timer = window.setInterval(() => {
      if (!loading) void refresh(false);
    }, 15_000);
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

<main class="oci-page">
  <header class="page-heading">
    <div>
      <p class="eyebrow">MONITOR · AUTO-PROVISION</p>
      <h1>OCI Monitor</h1>
      <p class="muted">Pantau percobaan auto-provision OCI A1.Flex langsung dari bot.utama tanpa notifikasi Telegram. Target yang berhasil dibuat otomatis berhenti.</p>
    </div>
    <div class="heading-actions">
      <label class="auto-toggle">
        <input type="checkbox" bind:checked={autoRefresh} />
        <span>Auto-refresh 15d</span>
      </label>
      {#if lastFetched}
        <span class="muted last-updated">Diperbarui {lastFetched.toLocaleTimeString('id-ID', { hour: '2-digit', minute: '2-digit', second: '2-digit' })}</span>
      {/if}
      <button class="button secondary" type="button" aria-label="Muat ulang laporan OCI" disabled={loading} onclick={() => refresh(true)}>
        <RefreshCw size={15} />{loading ? 'Memuat…' : 'Muat ulang'}
      </button>
    </div>
  </header>

  {#if error}
    <div class="notice notice-error" role="alert">{error}</div>
  {/if}

  <OciCostPanel refreshTick={costRefreshTick} />

  {#if !loaded}
    {#if !error}<div class="notice" role="status">Memuat laporan OCI Auto-Provision…</div>{/if}
  {:else if !report?.available}
    <section class="panel empty-panel" aria-label="Status OCI belum tersedia">
      <div class="empty-hero">
        <Server size={28} />
        <h2>Laporan OCI Auto-Provision belum tersedia</h2>
        <p class="muted">File laporan belum ditemukan di gateway (<code>/data/oci_autotera_report.json</code>). Pastikan <code>oci-autotera.service</code> aktif di <code>bot.utama</code>.</p>
      </div>
    </section>
  {:else}
    <section class="summary-grid" aria-label="Ringkasan OCI Auto-Provision">
      <article class="metric-card metric-accent">
        <span class="metric-label">Status runner</span>
        <div class="metric-status-row">
          <span class="status-pill {ociStatusMeta(report.status).cls}">{ociStatusMeta(report.status).label}</span>
        </div>
        <span class="metric-foot">{report.last_note || '—'}</span>
      </article>

      <article class="metric-card">
        <span class="metric-label">Target bergantian</span>
        <strong class="metric-value metric-name">{targets.join(' ↔ ')}</strong>
        <span class="metric-foot">
          Terakhir: <strong>{report.current_target || '—'}</strong>
          {#if report.active && report.next_target}
            · Berikutnya: <strong>{report.next_target}</strong>
          {/if}
        </span>
      </article>

      <article class="metric-card">
        <span class="metric-label">Total percobaan</span>
        <strong class="metric-value">{report.total_attempts ?? 0}x</strong>
        <span class="metric-foot">{targetSummaryText}</span>
      </article>

      <article class="metric-card {(report.error_count ?? 0) > 0 ? 'metric-danger' : ''}">
        <span class="metric-label">Hasil &amp; jadwal</span>
        <strong class="metric-value metric-name">{report.capacity_full_count ?? 0} penuh · {report.rate_limited_count ?? 0} limit</strong>
        <span class="metric-foot">
          {#if report.active && report.next_attempt_at}
            Berikutnya: {formatOciTime(report.next_attempt_at)}
          {:else if report.status === 'SUCCEEDED' || report.status === 'ALREADY_EXISTS'}
            Semua target aktif (auto-stop)
          {:else}
            Runner tidak aktif · {report.error_count ?? 0} error
          {/if}
        </span>
      </article>
    </section>

    {#if targetCards.length}
      <section class="targets-grid" aria-label="Status masing-masing target OCI">
        {#each targetCards as item (item.name)}
          <article class="panel target-card {item.instance ? 'target-succeeded' : ''}">
            <header class="panel-heading">
              <div>
                <p class="eyebrow">{item.label || `${item.ocpus ?? '—'}C/${item.memory_in_gbs ?? '—'}G`} · {item.active ? 'AKTIF BERJALAN' : 'BERHENTI'}</p>
                <h2>{item.name}</h2>
              </div>
              <span class="status-pill {ociStatusMeta(item.status).cls}">{ociStatusMeta(item.status).label}</span>
            </header>

            <div class="target-body">
              <div class="target-specs">
                <span><Cpu size={13} /> {item.ocpus ?? '—'} OCPU / {item.memory_in_gbs ?? '—'} GB</span>
                <span><HardDrive size={13} /> {item.boot_volume_size_in_gbs ?? 50} GB · {item.image || report.image || 'Canonical Ubuntu 24.04 aarch64'}</span>
              </div>
              <div class="target-counters">
                <span>Percobaan: <strong>{item.attempts ?? 0}x</strong></span>
                <span>Penuh: <strong>{item.capacity_full_count ?? 0}</strong></span>
                <span>Limit: <strong>{item.rate_limited_count ?? 0}</strong></span>
                <span>Error: <strong>{item.error_count ?? 0}</strong></span>
              </div>
              <p class="muted target-note">{item.last_note || '—'}</p>

              {#if item.instance}
                <div class="instance-grid">
                  <div class="instance-field">
                    <span class="metric-label">Public IP</span>
                    <div class="copy-row">
                      <strong>{item.instance.public_ip || '(cek OCI Console)'}</strong>
                      {#if item.instance.public_ip}
                        <button class="icon-copy" type="button" aria-label="Salin Public IP {item.name}" onclick={() => copyValue(`${item.name}-ip`, item.instance?.public_ip)}>
                          {#if copiedField === `${item.name}-ip`}<Check size={13} />{:else}<Copy size={13} />{/if}
                        </button>
                      {/if}
                    </div>
                  </div>
                  <div class="instance-field">
                    <span class="metric-label">State &amp; Dibuat</span>
                    <strong>{item.instance.state || 'RUNNING'} · {formatOciTime(item.instance.time_created)}</strong>
                  </div>
                  <div class="instance-field instance-ocid">
                    <span class="metric-label">Instance OCID</span>
                    <div class="copy-row">
                      <code>{item.instance.id || '—'}</code>
                      {#if item.instance.id}
                        <button class="icon-copy" type="button" aria-label="Salin Instance OCID {item.name}" onclick={() => copyValue(`${item.name}-ocid`, item.instance?.id)}>
                          {#if copiedField === `${item.name}-ocid`}<Check size={13} />{:else}<Copy size={13} />{/if}
                        </button>
                      {/if}
                    </div>
                  </div>
                </div>
              {/if}

              {#if item.last_error && !item.instance}
                <details class="error-details">
                  <summary><TriangleAlert size={13} /> Lihat detail error {item.name}</summary>
                  <div class="error-box">{item.last_error}</div>
                </details>
              {/if}
            </div>
          </article>
        {/each}
      </section>
    {:else if report.instance}
      <section class="panel instance-panel" aria-label="Detail instance OCI aktif">
        <header class="panel-heading">
          <div>
            <p class="eyebrow">INSTANCE BERHASIL DIBUAT</p>
            <h2>{report.instance.display_name || report.display_name || 'OCI Instance'}</h2>
          </div>
          <span class="status-pill status-ready">{report.instance.state || 'RUNNING'}</span>
        </header>
        <div class="instance-grid">
          <div class="instance-field">
            <span class="metric-label">Public IP</span>
            <div class="copy-row">
              <strong>{report.instance.public_ip || '(cek OCI Console)'}</strong>
              {#if report.instance.public_ip}
                <button class="icon-copy" type="button" aria-label="Salin Public IP" onclick={() => copyValue('ip', report?.instance?.public_ip)}>
                  {#if copiedField === 'ip'}<Check size={13} />{:else}<Copy size={13} />{/if}
                </button>
              {/if}
            </div>
          </div>
          <div class="instance-field">
            <span class="metric-label">Spesifikasi</span>
            <strong>{report.instance.shape || report.shape || 'VM.Standard.A1.Flex'} ({report.instance.ocpus ?? report.ocpus ?? '—'} OCPU / {report.instance.memory_in_gbs ?? report.memory_in_gbs ?? '—'} GB)</strong>
          </div>
          <div class="instance-field">
            <span class="metric-label">Dibuat pada</span>
            <strong>{formatOciTime(report.instance.time_created)}</strong>
          </div>
          <div class="instance-field instance-ocid">
            <span class="metric-label">Instance OCID</span>
            <div class="copy-row">
              <code>{report.instance.id || '—'}</code>
              {#if report.instance.id}
                <button class="icon-copy" type="button" aria-label="Salin Instance OCID" onclick={() => copyValue('ocid', report?.instance?.id)}>
                  {#if copiedField === 'ocid'}<Check size={13} />{:else}<Copy size={13} />{/if}
                </button>
              {/if}
            </div>
          </div>
        </div>
      </section>
    {/if}

    <section class="panel config-panel" aria-label="Informasi konfigurasi OCI">
      <div class="config-strip">
        <span><Cpu size={14} /> {report.shape || 'VM.Standard.A1.Flex'} · {report.image || 'Canonical Ubuntu 24.04 aarch64'} · {report.boot_volume_size_in_gbs ?? 50} GB</span>
        <span>Region: <strong>{report.availability_domain || report.region || 'ap-osaka-1'}</strong></span>
        <span>Jeda: <strong>{report.sleep_seconds ?? 90} detik</strong></span>
        <span>Mulai: <strong>{formatOciTime(report.started_at)}</strong></span>
        <span>Update terakhir: <strong>{formatOciTime(report.updated_at)}</strong></span>
      </div>
      {#if report.last_error && !targetCards.length && !report.instance}
        <details class="error-details">
          <summary><TriangleAlert size={13} /> Lihat detail error terakhir</summary>
          <div class="error-box">{report.last_error}</div>
        </details>
      {/if}
    </section>

    <section class="panel history-panel" aria-label="Riwayat percobaan OCI">
      <header class="panel-heading history-heading">
        <div>
          <p class="eyebrow">RIWAYAT TERBARU</p>
          <h2>Log percobaan ({filteredAttempts.length})</h2>
        </div>
        <div class="filter-pills" role="group" aria-label="Filter target spesifikasi">
          <button type="button" class="filter-pill {targetFilter === 'ALL' ? 'active' : ''}" onclick={() => { targetFilter = 'ALL'; }}>
            Semua ({attempts.length})
          </button>
          {#each targets as label (label)}
            <button type="button" class="filter-pill {targetFilter === label ? 'active' : ''}" onclick={() => { targetFilter = label; }}>
              {label}
            </button>
          {/each}
        </div>
      </header>

      {#if filteredAttempts.length}
        <div class="attempts-table" role="table" aria-label="Daftar percobaan OCI">
          {#each filteredAttempts as item (item.attempt)}
            {@const targetLabel = ociAttemptTarget(item)}
            <div class="attempt-row" role="row">
              <span class="attempt-num" role="cell">#{item.attempt}</span>
              <time class="muted attempt-time" role="cell">{formatOciTime(item.time)}</time>
              <span class="target-chip" role="cell">{targetLabel}</span>
              <span class="status-pill {ociStatusMeta(item.status).cls}" role="cell">{item.status}</span>
              <span class="attempt-note" role="cell">{item.note || '—'}{#if item.duration_s !== undefined} <span class="muted">({item.duration_s}s)</span>{/if}</span>
            </div>
          {/each}
        </div>
      {:else}
        <div class="empty-state">Belum ada percobaan untuk filter ini.</div>
      {/if}
    </section>

    <footer class="page-foot">
      <span><Clock3 size={13} /> {autoRefresh && report.active ? 'Auto-refresh aktif setiap 15 detik saat tab terlihat.' : 'Auto-refresh dijeda; klik Muat ulang kapan saja.'}</span>
      <span>Hanya tampilan frontend · Tanpa notifikasi Telegram</span>
    </footer>
  {/if}
</main>

<style>
  .oci-page { display: grid; gap: 1rem; }
  .page-heading { display: flex; min-height: 52px; align-items: flex-start; justify-content: space-between; gap: 1rem; flex-wrap: wrap; }
  .page-heading h1 { margin: .22rem 0 0; }
  .page-heading p:not(.eyebrow) { margin: .35rem 0 0; font-size: .72rem; max-width: 68ch; }
  .heading-actions { display: flex; align-items: center; gap: .7rem; flex-wrap: wrap; }
  .auto-toggle { display: inline-flex; align-items: center; gap: .38rem; font-size: .64rem; color: var(--muted); cursor: pointer; user-select: none; }
  .last-updated { font-family: "SFMono-Regular", Consolas, monospace; font-size: .62rem; white-space: nowrap; }
  .notice { padding: .7rem .85rem; border: 1px solid var(--line); border-radius: 9px; background: var(--panel); color: var(--muted); font-size: .7rem; }
  .notice-error { border-color: color-mix(in srgb, var(--danger) 30%, var(--line)); color: var(--danger); }
  .summary-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: .7rem; }
  .targets-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: .7rem; }
  .metric-card { position: relative; display: grid; min-height: 112px; align-content: start; gap: .38rem; overflow: hidden; padding: .85rem .9rem; border: 1px solid var(--line); border-radius: 12px; background: linear-gradient(145deg, var(--panel), color-mix(in srgb, var(--panel-soft) 70%, var(--panel))); }
  .metric-card::before { position: absolute; top: 0; bottom: 0; left: 0; width: 2px; background: var(--line-bright); content: ""; }
  .metric-accent::before { background: var(--brand); }
  .metric-danger::before { background: var(--danger); }
  .metric-label { color: var(--muted); font-family: "SFMono-Regular", Consolas, monospace; font-size: .6rem; letter-spacing: .06em; text-transform: uppercase; }
  .metric-value { color: var(--ink); font-size: 1.55rem; font-weight: 760; letter-spacing: -.04em; line-height: 1.15; }
  .metric-value.metric-name { overflow: hidden; font-size: .95rem; text-overflow: ellipsis; white-space: nowrap; }
  .metric-status-row { display: flex; align-items: center; min-height: 1.8rem; }
  .metric-foot { color: var(--muted-dim); font-size: .61rem; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .panel { min-width: 0; overflow: hidden; border: 1px solid var(--line); border-radius: 12px; background: var(--panel); }
  .panel-heading { display: flex; min-height: 54px; align-items: center; justify-content: space-between; gap: .8rem; padding: .7rem .9rem; border-bottom: 1px solid var(--line); flex-wrap: wrap; }
  .panel-heading .eyebrow { margin: 0 0 .14rem; font-size: .53rem; }
  .panel-heading h2 { margin: 0; font-size: .88rem; font-weight: 720; }
  .target-succeeded { border-color: color-mix(in srgb, var(--success) 40%, var(--line)); }
  .target-body { display: grid; gap: .55rem; padding: .75rem .9rem; }
  .target-specs, .target-counters { display: flex; flex-wrap: wrap; gap: .45rem .9rem; font-size: .63rem; color: var(--muted); }
  .target-specs span { display: inline-flex; align-items: center; gap: .3rem; color: var(--ink); font-weight: 600; }
  .target-counters strong { color: var(--ink); }
  .target-note { margin: 0; font-size: .62rem; }
  .empty-panel { padding: 2rem 1.2rem; }
  .empty-hero { display: grid; justify-items: center; text-align: center; gap: .5rem; max-width: 48ch; margin: 0 auto; color: var(--muted); }
  .empty-hero h2 { margin: .2rem 0 0; color: var(--ink); font-size: .95rem; }
  .empty-hero p { margin: 0; font-size: .72rem; }
  .instance-panel { border-color: color-mix(in srgb, var(--success) 35%, var(--line)); }
  .instance-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: .7rem; padding: .75rem .8rem; border: 1px solid color-mix(in srgb, var(--success) 28%, var(--line)); border-radius: 10px; background: color-mix(in srgb, var(--success) 6%, var(--panel)); }
  .instance-field { display: grid; gap: .18rem; min-width: 0; }
  .instance-field strong { color: var(--ink); font-size: .74rem; }
  .instance-ocid { grid-column: 1 / -1; }
  .copy-row { display: flex; align-items: center; gap: .45rem; min-width: 0; }
  .copy-row code { overflow: hidden; color: var(--ink); font-family: "SFMono-Regular", Consolas, monospace; font-size: .64rem; text-overflow: ellipsis; white-space: nowrap; }
  .icon-copy { display: inline-grid; place-items: center; width: 24px; height: 24px; flex: 0 0 auto; border: 1px solid var(--line); border-radius: 6px; background: var(--panel); color: var(--muted); cursor: pointer; }
  .icon-copy:hover { color: var(--ink); border-color: var(--brand); }
  .config-strip { display: flex; flex-wrap: wrap; align-items: center; gap: .55rem 1.1rem; padding: .68rem .9rem; font-size: .64rem; color: var(--muted); }
  .config-strip span { display: inline-flex; align-items: center; gap: .32rem; }
  .config-strip strong { color: var(--ink); }
  .error-details { padding: .45rem 0 .2rem; }
  .config-panel .error-details { padding: .45rem .9rem .75rem; border-top: 1px solid var(--line); }
  .error-details summary { display: inline-flex; align-items: center; gap: .35rem; cursor: pointer; color: var(--danger); font-size: .64rem; font-weight: 700; user-select: none; }
  .error-box { margin-top: .5rem; padding: .55rem .7rem; border: 1px solid color-mix(in srgb, var(--danger) 30%, var(--line)); border-radius: 8px; background: color-mix(in srgb, var(--danger) 6%, var(--panel)); color: var(--danger); font-family: "SFMono-Regular", Consolas, monospace; font-size: .6rem; white-space: pre-wrap; word-break: break-word; }
  .filter-pills { display: flex; flex-wrap: wrap; gap: .35rem; }
  .filter-pill { padding: .28rem .6rem; border: 1px solid var(--line); border-radius: 99px; background: var(--panel-soft); color: var(--muted); font-size: .6rem; font-weight: 650; cursor: pointer; }
  .filter-pill.active { border-color: var(--brand); background: color-mix(in srgb, var(--brand) 14%, var(--panel)); color: var(--ink); }
  .attempts-table { display: grid; max-height: 460px; overflow-y: auto; }
  .attempt-row { display: grid; grid-template-columns: 48px 140px 104px 128px minmax(0, 1fr); align-items: center; gap: .6rem; padding: .52rem .9rem; border-bottom: 1px solid color-mix(in srgb, var(--line) 75%, transparent); font-size: .62rem; }
  .attempt-row:last-child { border-bottom: 0; }
  .attempt-num { color: var(--muted); font-family: "SFMono-Regular", Consolas, monospace; font-weight: 700; }
  .attempt-time { font-family: "SFMono-Regular", Consolas, monospace; font-size: .58rem; white-space: nowrap; }
  .target-chip { display: inline-flex; justify-content: center; padding: .18rem .42rem; border: 1px solid var(--line-bright); border-radius: 6px; background: var(--panel-soft); color: var(--ink); font-family: "SFMono-Regular", Consolas, monospace; font-size: .58rem; font-weight: 700; }
  .attempt-note { overflow: hidden; color: var(--ink); text-overflow: ellipsis; white-space: nowrap; }
  .empty-state { padding: 1.2rem .9rem; color: var(--muted); font-size: .68rem; }
  .page-foot { display: flex; justify-content: space-between; gap: .6rem; color: var(--muted-dim); font-family: "SFMono-Regular", Consolas, monospace; font-size: .56rem; flex-wrap: wrap; }
  .page-foot span { display: inline-flex; align-items: center; gap: .3rem; }
  @media (max-width: 1050px) { .summary-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } .targets-grid, .instance-grid { grid-template-columns: 1fr; } }
  @media (max-width: 760px) {
    .attempt-row { grid-template-columns: 42px 96px auto 1fr; gap: .3rem .45rem; padding: .55rem .7rem; }
    .attempt-time { grid-column: 1 / 3; font-size: .55rem; }
    .attempt-note { grid-column: 1 / -1; white-space: normal; }
  }
</style>
