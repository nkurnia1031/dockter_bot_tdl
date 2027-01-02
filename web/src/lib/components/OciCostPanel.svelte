<script lang="ts">
  import { untrack } from 'svelte';
  import { api } from '$lib/api';
  import { formatOciTime } from '$lib/oci-autotera';
  import {
    convertToIdr,
    formatMonthLabel,
    formatOciCurrency,
    formatOciIdr,
    formatShortDay,
    serviceColorMap,
    type OciCostMonth,
    type OciCostReport,
  } from '$lib/oci-cost';
  import { BarChart3, ChevronDown, Coins } from '@lucide/svelte';

  let { refreshTick = 0 }: { refreshTick?: number } = $props();

  let loaded = $state(false);
  let error = $state('');
  let report = $state<OciCostReport | null>(null);
  let selectedMonth = $state('');
  let showFreeServices = $state(false);
  let hoveredDate = $state<string | null>(null);
  let requestSeq = 0;

  const sourceCurrency = $derived(report?.currency || 'SGD');
  const fxRate = $derived(
    report?.exchange_rate?.to === 'IDR' && (report.exchange_rate.rate ?? 0) > 0
      ? report.exchange_rate.rate
      : sourceCurrency === 'IDR'
        ? 1
        : 14000
  );
  const availableMonths = $derived(report?.available_months || []);

  const activeMonth = $derived.by<OciCostMonth | null>(() => {
    const map = report?.months;
    if (!map) return null;
    if (selectedMonth && map[selectedMonth]) return map[selectedMonth];
    const fallback = availableMonths[0];
    return fallback && map[fallback] ? map[fallback] : null;
  });

  const colorMap = $derived(serviceColorMap(activeMonth?.services || []));

  const paidServicesCount = $derived(
    (activeMonth?.services || []).filter((s) => s.total_cost > 0).length
  );

  const visibleServices = $derived.by(() => {
    const all = activeMonth?.services || [];
    if (showFreeServices || paidServicesCount === 0) return all;
    return all.filter((s) => s.total_cost > 0);
  });

  const hiddenFreeCount = $derived(
    Math.max(0, (activeMonth?.services.length || 0) - visibleServices.length)
  );

  const fullDays = $derived.by(() => {
    const m = activeMonth;
    if (!m) return [];
    const byDate = new Map(m.daily.map((d) => [d.date, d]));
    const rows: Array<{ date: string; day: string; reported: boolean; total_cost: number; by_service: Record<string, number> }> = [];
    for (let day = 1; day <= m.days_in_month; day += 1) {
      const dd = String(day).padStart(2, '0');
      const dateStr = `${m.month}-${dd}`;
      const existing = byDate.get(dateStr);
      rows.push({
        date: dateStr,
        day: dd,
        reported: Boolean(existing),
        total_cost: existing?.total_cost ?? 0,
        by_service: existing?.by_service ?? {},
      });
    }
    return rows;
  });

  const maxDailyCost = $derived.by(() => {
    let maxVal = 0;
    for (const d of fullDays) {
      if (d.total_cost > maxVal) maxVal = d.total_cost;
    }
    return maxVal > 0 ? maxVal : 1;
  });

  const avgDailyCost = $derived.by(() => {
    const m = activeMonth;
    if (!m || m.days_reported <= 0) return 0;
    return m.total_cost / m.days_reported;
  });

  const peakDay = $derived.by(() => {
    let best: { date: string; total_cost: number } | null = null;
    for (const d of fullDays) {
      if (d.total_cost > 0 && (!best || d.total_cost > best.total_cost)) {
        best = { date: d.date, total_cost: d.total_cost };
      }
    }
    return best;
  });

  const legendServices = $derived(
    (activeMonth?.services || []).filter((s) => s.total_cost > 0)
  );

  const hoveredEntry = $derived(
    hoveredDate ? fullDays.find((d) => d.date === hoveredDate) || null : null
  );

  // SVG chart dimensions
  const chartW = 760;
  const chartH = 190;
  const padL = 56;
  const padR = 14;
  const padT = 16;
  const padB = 28;
  const plotW = chartW - padL - padR;
  const plotH = chartH - padT - padB;

  const yTicks = $derived(
    (activeMonth?.total_cost ?? 0) > 0
      ? [
          { value: 0, y: padT + plotH },
          { value: maxDailyCost * 0.5, y: padT + plotH * 0.5 },
          { value: maxDailyCost, y: padT },
        ]
      : [{ value: 0, y: padT + plotH }]
  );

  const stackedBars = $derived.by(() => {
    const count = Math.max(1, fullDays.length);
    const slotW = plotW / count;
    const barW = Math.max(4, slotW * 0.68);
    const offset = (slotW - barW) / 2;

    return fullDays.map((entry, idx) => {
      const x = padL + idx * slotW + offset;
      const segments: Array<{ service: string; cost: number; y: number; h: number; color: string }> = [];
      let cursorY = padT + plotH;
      if (entry.total_cost > 0) {
        const ordered = Object.entries(entry.by_service).sort((a, b) => b[1] - a[1]);
        for (const [service, cost] of ordered) {
          if (cost <= 0 || cursorY <= padT) continue;
          const rawH = Math.max(2, (cost / maxDailyCost) * plotH);
          const nextY = Math.max(padT, cursorY - rawH);
          const h = cursorY - nextY;
          cursorY = nextY;
          segments.push({
            service,
            cost,
            y: nextY,
            h,
            color: colorMap[service] || '#3b82f6',
          });
        }
      }
      return {
        date: entry.date,
        day: entry.day,
        reported: entry.reported,
        total_cost: entry.total_cost,
        x,
        barW,
        hitX: padL + idx * slotW,
        hitW: slotW,
        segments,
        showLabel: idx === 0 || idx === count - 1 || (idx + 1) % 5 === 0,
      };
    });
  });

  function serviceShare(cost: number): number {
    const total = activeMonth?.total_cost ?? 0;
    return total > 0 ? (cost / total) * 100 : 0;
  }

  async function loadCost() {
    const seq = ++requestSeq;
    error = '';
    try {
      const res = await api<OciCostReport>('/runtime/oci-cost');
      if (seq !== requestSeq) return;
      report = res;
      loaded = true;
      const months = res?.available_months || [];
      if (!untrack(() => selectedMonth) || !months.includes(untrack(() => selectedMonth))) {
        selectedMonth = months[0] || '';
      }
    } catch {
      if (seq !== requestSeq) return;
      error = 'Gagal memuat data biaya harian OCI.';
      loaded = true;
    }
  }

  $effect(() => {
    void refreshTick;
    void loadCost();
  });
</script>

<section class="panel cost-panel" aria-label="Biaya harian OCI per bulan">
  <header class="panel-heading cost-heading">
    <div>
      <p class="eyebrow">
        BIAYA &amp; PENGGUNAAN · IDR
        {#if report?.available && sourceCurrency !== 'IDR'}
          (1 {sourceCurrency} = {formatOciIdr(1, fxRate)})
        {/if}
      </p>
      <h2><Coins size={15} /> Grafik &amp; Rincian Cost Harian OCI</h2>
    </div>
    <div class="cost-controls">
      {#if availableMonths.length > 0}
        <label class="month-picker">
          <span class="sr-only">Pilih bulan</span>
          <select aria-label="Pilih bulan biaya OCI" bind:value={selectedMonth}>
            {#each availableMonths as m (m)}
              <option value={m}>{formatMonthLabel(m)}</option>
            {/each}
          </select>
          <ChevronDown size={13} class="select-chevron" />
        </label>
      {/if}
      {#if report?.available && report.updated_at}
        <span class="muted cost-updated">
          Sync: {formatOciTime(report.updated_at)}
        </span>
      {/if}
    </div>
  </header>

  {#if error}
    <div class="cost-empty error-text" role="alert">{error}</div>
  {:else if !loaded}
    <div class="cost-empty" role="status">Memuat laporan biaya harian OCI…</div>
  {:else if !report?.available || !activeMonth}
    <div class="cost-empty">
      <BarChart3 size={22} />
      <p>Laporan biaya OCI belum tersedia di gateway (<code>/data/oci_cost_report.json</code>). Pastikan <code>oci-cost-report.timer</code> aktif di <code>bot.utama</code>.</p>
    </div>
  {:else}
    <div class="cost-body">
      <div class="cost-summary-grid">
        <div class="cost-kpi">
          <span class="kpi-label">Total {formatMonthLabel(activeMonth.month)}</span>
          <strong class="kpi-value">{formatOciIdr(activeMonth.total_cost, fxRate)}</strong>
          <span class="kpi-foot">
            {sourceCurrency !== 'IDR' ? `${formatOciCurrency(activeMonth.total_cost, sourceCurrency)} · ` : ''}{activeMonth.days_reported}/{activeMonth.days_in_month} hari
          </span>
        </div>
        <div class="cost-kpi">
          <span class="kpi-label">Rata-rata / hari</span>
          <strong class="kpi-value">{formatOciIdr(avgDailyCost, fxRate)}</strong>
          <span class="kpi-foot">Data terbaru: {activeMonth.latest_date || report.latest_usage_date || '—'}</span>
        </div>
        <div class="cost-kpi">
          <span class="kpi-label">Puncak harian</span>
          <strong class="kpi-value">{peakDay ? formatOciIdr(peakDay.total_cost, fxRate) : 'Rp 0'}</strong>
          <span class="kpi-foot">{peakDay ? `Tanggal ${peakDay.date}` : 'Semua hari gratis'}</span>
        </div>
        <div class="cost-kpi">
          <span class="kpi-label">Service berbayar</span>
          <strong class="kpi-value">{paidServicesCount} / {activeMonth.services.length}</strong>
          <span class="kpi-foot">{paidServicesCount === 0 ? '100% Always Free' : 'Lihat tabel rincian di bawah'}</span>
        </div>
      </div>

      <div class="chart-card">
        <div class="chart-top">
          <span class="chart-title">Pengeluaran harian — {formatMonthLabel(activeMonth.month)}</span>
          {#if legendServices.length > 0}
            <div class="chart-legend" aria-label="Legenda service">
              {#each legendServices as s (s.service)}
                <span class="legend-item">
                  <span class="legend-swatch" style="background: {colorMap[s.service]}"></span>
                  {s.service}
                </span>
              {/each}
            </div>
          {:else}
            <span class="muted chart-note">Tidak ada biaya berbayar bulan ini</span>
          {/if}
        </div>

        <div class="svg-wrap">
          <svg
            viewBox="0 0 {chartW} {chartH}"
            class="cost-svg"
            role="img"
            aria-label="Grafik batang biaya harian OCI bulan {formatMonthLabel(activeMonth.month)}"
            onmouseleave={() => { hoveredDate = null; }}
          >
            {#each yTicks as tick (tick.value)}
              <line x1={padL} x2={chartW - padR} y1={tick.y} y2={tick.y} class="grid-line" />
              <text x={padL - 8} y={tick.y + 3} text-anchor="end" class="axis-label">
                {tick.value > 0 ? Math.round(convertToIdr(tick.value, fxRate)).toLocaleString('id-ID') : '0'}
              </text>
            {/each}

            {#each stackedBars as bar (bar.date)}
              <g
                role="graphics-symbol"
                aria-label="{bar.date}: {bar.reported ? formatOciIdr(bar.total_cost, fxRate) : 'Belum ada data'}"
                onmouseenter={() => { hoveredDate = bar.date; }}
                class="bar-group {hoveredDate === bar.date ? 'is-hovered' : ''}"
              >
                <rect x={bar.hitX} y={padT} width={bar.hitW} height={plotH} class="hit-area" />
                {#if bar.segments.length === 0}
                  <rect x={bar.x} y={padT + plotH - 2} width={bar.barW} height={2} rx="1" class="zero-bar" />
                {:else}
                  {#each bar.segments as seg (seg.service)}
                    <rect
                      x={bar.x}
                      y={seg.y}
                      width={bar.barW}
                      height={seg.h}
                      rx="2"
                      fill={seg.color}
                    />
                  {/each}
                {/if}
                {#if bar.showLabel}
                  <text x={bar.x + bar.barW / 2} y={chartH - 8} text-anchor="middle" class="axis-label">
                    {formatShortDay(bar.date)}
                  </text>
                {/if}
              </g>
            {/each}
          </svg>
        </div>

        <div class="tooltip-strip" aria-live="polite">
          {#if hoveredEntry}
            <strong>{hoveredEntry.date}</strong>
            <span>Total: <strong>{formatOciIdr(hoveredEntry.total_cost, fxRate)}</strong></span>
            {#each Object.entries(hoveredEntry.by_service) as [svc, amt] (svc)}
              <span class="tooltip-chip">
                <span class="legend-swatch" style="background: {colorMap[svc] || '#3b82f6'}"></span>
                {svc}: {formatOciIdr(amt, fxRate)}
              </span>
            {/each}
            {#if !hoveredEntry.reported}
              <span class="muted">Belum ada data penggunaan</span>
            {:else if hoveredEntry.total_cost === 0}
              <span class="muted">Rp 0 / Always Free</span>
            {/if}
          {:else}
            <span class="muted">Arahkan kursor ke batang tanggal untuk melihat rincian biaya per service (dalam Rupiah).</span>
          {/if}
        </div>
      </div>

      <div class="table-section">
        <div class="table-header-row">
          <h3>Rincian Cost per Service &amp; SKU</h3>
          {#if paidServicesCount > 0 && hiddenFreeCount > 0}
            <label class="free-toggle">
              <input type="checkbox" bind:checked={showFreeServices} />
              <span>Tampilkan {hiddenFreeCount} layanan gratis</span>
            </label>
          {/if}
        </div>

        <div class="cost-table" aria-label="Tabel rincian biaya OCI per service">
          <div class="cost-row cost-row-head">
            <span>Service</span>
            <span>Update</span>
            <span class="num-col">Porsi</span>
            <span class="num-col">Total Cost</span>
          </div>
          {#each visibleServices as svc (svc.service)}
            <div class="cost-service-block">
              <details class="svc-details" open={svc.total_cost > 0}>
                <summary class="cost-row cost-row-svc">
                  <span class="svc-name">
                    <span class="legend-swatch" style="background: {colorMap[svc.service] || '#64748b'}"></span>
                    <strong>{svc.service}</strong>
                    <span class="sku-count">{svc.skus.length} SKU</span>
                  </span>
                  <span class="muted mono">{svc.latest_date || '—'}</span>
                  <span class="num-col">
                    {#if svc.total_cost > 0}
                      <span class="share-text">{serviceShare(svc.total_cost).toFixed(1)}%</span>
                    {:else}
                      <span class="free-pill">Free</span>
                    {/if}
                  </span>
                  <span class="num-col mono cost-amount">{formatOciIdr(svc.total_cost, fxRate)}</span>
                </summary>

                <div class="sku-list">
                  {#each svc.skus as sku (`${sku.sku_part_number}-${sku.sku_name}`)}
                    <div class="sku-row">
                      <span class="sku-title">
                        <code>{sku.sku_part_number || 'SKU'}</code>
                        <span>{sku.sku_name}</span>
                      </span>
                      <span class="muted mono sku-qty">
                        {sku.total_quantity.toLocaleString('id-ID', { maximumFractionDigits: 2 })}{sku.unit ? ` ${sku.unit}` : ''}
                      </span>
                      <span class="mono num-col {sku.total_cost > 0 ? 'sku-cost-paid' : 'muted'}">
                        {formatOciIdr(sku.total_cost, fxRate)}
                      </span>
                    </div>
                  {/each}
                </div>
              </details>
            </div>
          {/each}
        </div>
      </div>
    </div>
  {/if}
</section>

<style>
  .cost-panel { overflow: hidden; }
  .cost-heading h2 { display: inline-flex; align-items: center; gap: .4rem; }
  .cost-controls { display: flex; align-items: center; gap: .6rem; flex-wrap: wrap; }
  .month-picker { position: relative; display: inline-flex; align-items: center; }
  .month-picker select {
    appearance: none;
    padding: .32rem 1.8rem .32rem .65rem;
    border: 1px solid var(--line-bright);
    border-radius: 8px;
    background: var(--panel-soft);
    color: var(--ink);
    font-size: .64rem;
    font-weight: 650;
    cursor: pointer;
  }
  .month-picker :global(.select-chevron) { position: absolute; right: .5rem; pointer-events: none; color: var(--muted); }
  .cost-updated { font-family: "SFMono-Regular", Consolas, monospace; font-size: .58rem; }
  .cost-empty { display: grid; justify-items: center; gap: .45rem; padding: 1.5rem 1rem; color: var(--muted); font-size: .68rem; text-align: center; }
  .cost-empty p { margin: 0; max-width: 56ch; }
  .error-text { color: var(--danger); }
  .cost-body { display: grid; gap: .85rem; padding: .85rem .9rem; }
  .cost-summary-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: .6rem; }
  .cost-kpi { display: grid; gap: .2rem; padding: .65rem .75rem; border: 1px solid var(--line); border-radius: 10px; background: color-mix(in srgb, var(--panel-soft) 65%, var(--panel)); }
  .kpi-label { color: var(--muted); font-family: "SFMono-Regular", Consolas, monospace; font-size: .55rem; letter-spacing: .05em; text-transform: uppercase; }
  .kpi-value { color: var(--ink); font-size: 1rem; font-weight: 760; }
  .kpi-foot { color: var(--muted-dim); font-size: .58rem; }
  .chart-card { display: grid; gap: .5rem; padding: .75rem .8rem; border: 1px solid var(--line); border-radius: 10px; background: color-mix(in srgb, var(--panel-soft) 45%, var(--panel)); }
  .chart-top { display: flex; justify-content: space-between; align-items: center; gap: .6rem; flex-wrap: wrap; }
  .chart-title { color: var(--ink); font-size: .7rem; font-weight: 700; }
  .chart-note { font-size: .6rem; }
  .chart-legend { display: flex; flex-wrap: wrap; gap: .45rem .8rem; }
  .legend-item, .tooltip-chip { display: inline-flex; align-items: center; gap: .3rem; font-size: .6rem; color: var(--muted); }
  .legend-swatch { display: inline-block; width: 8px; height: 8px; border-radius: 2px; flex: 0 0 auto; }
  .svg-wrap { width: 100%; overflow-x: auto; }
  .cost-svg { display: block; width: 100%; min-width: 480px; height: auto; }
  .grid-line { stroke: color-mix(in srgb, var(--line) 80%, transparent); stroke-width: 1; }
  .axis-label { fill: var(--muted); font-family: "SFMono-Regular", Consolas, monospace; font-size: 10px; }
  .hit-area { fill: transparent; cursor: pointer; }
  .zero-bar { fill: color-mix(in srgb, var(--line-bright) 55%, transparent); }
  .bar-group:hover .hit-area, .bar-group.is-hovered .hit-area { fill: color-mix(in srgb, var(--brand) 10%, transparent); }
  .tooltip-strip { display: flex; flex-wrap: wrap; align-items: center; gap: .4rem .8rem; min-height: 22px; padding-top: .35rem; border-top: 1px solid color-mix(in srgb, var(--line) 65%, transparent); font-size: .62rem; color: var(--ink); }
  .table-section { display: grid; gap: .45rem; }
  .table-header-row { display: flex; justify-content: space-between; align-items: center; gap: .6rem; flex-wrap: wrap; }
  .table-header-row h3 { margin: 0; font-size: .74rem; font-weight: 720; color: var(--ink); }
  .free-toggle { display: inline-flex; align-items: center; gap: .35rem; font-size: .6rem; color: var(--muted); cursor: pointer; user-select: none; }
  .cost-table { border: 1px solid var(--line); border-radius: 10px; overflow: hidden; }
  .cost-row { display: grid; grid-template-columns: minmax(0, 1.8fr) 92px 72px 128px; align-items: center; gap: .6rem; padding: .5rem .75rem; font-size: .64rem; }
  .cost-row-head { background: var(--panel-soft); color: var(--muted); font-family: "SFMono-Regular", Consolas, monospace; font-size: .56rem; text-transform: uppercase; letter-spacing: .04em; border-bottom: 1px solid var(--line); }
  .cost-service-block { border-bottom: 1px solid color-mix(in srgb, var(--line) 75%, transparent); }
  .cost-service-block:last-child { border-bottom: 0; }
  .svc-details > summary { list-style: none; cursor: pointer; }
  .svc-details > summary::-webkit-details-marker { display: none; }
  .cost-row-svc:hover { background: color-mix(in srgb, var(--panel-soft) 55%, var(--panel)); }
  .svc-name { display: inline-flex; align-items: center; gap: .4rem; min-width: 0; }
  .sku-count { padding: .08rem .35rem; border-radius: 99px; background: var(--panel-soft); color: var(--muted); font-size: .54rem; font-weight: 600; }
  .free-pill { padding: .1rem .4rem; border-radius: 99px; background: color-mix(in srgb, var(--success) 15%, var(--panel)); color: var(--success); font-size: .55rem; font-weight: 700; }
  .share-text { color: var(--muted); font-family: "SFMono-Regular", Consolas, monospace; font-size: .6rem; }
  .cost-amount { color: var(--ink); font-weight: 720; }
  .num-col { text-align: right; }
  .mono { font-family: "SFMono-Regular", Consolas, monospace; font-size: .6rem; }
  .sku-list { display: grid; gap: .25rem; padding: .35rem .75rem .55rem 1.8rem; background: color-mix(in srgb, var(--panel-soft) 35%, var(--panel)); border-top: 1px dashed color-mix(in srgb, var(--line) 75%, transparent); }
  .sku-row { display: grid; grid-template-columns: minmax(0, 1.8fr) 110px 120px; gap: .5rem; align-items: center; font-size: .6rem; }
  .sku-title { display: inline-flex; align-items: center; gap: .4rem; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .sku-title code { padding: .05rem .3rem; border-radius: 4px; background: var(--panel-soft); color: var(--muted); font-size: .55rem; }
  .sku-qty { text-align: right; }
  .sku-cost-paid { color: var(--ink); font-weight: 650; }
  .sr-only { position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px; overflow: hidden; clip: rect(0, 0, 0, 0); white-space: nowrap; border: 0; }
  @media (max-width: 900px) { .cost-summary-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
  @media (max-width: 640px) {
    .cost-row { grid-template-columns: minmax(0, 1fr) 64px 104px; }
    .cost-row > span:nth-child(2) { display: none; }
    .sku-row { grid-template-columns: minmax(0, 1fr) 90px; }
    .sku-qty { display: none; }
  }
</style>
