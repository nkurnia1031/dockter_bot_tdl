<script lang="ts">
  import { onMount } from 'svelte';
  import { post } from '$lib/api';
  import { session } from '$lib/session.svelte';
  import { runtimeReadinessFor, runtimeReadinessForWorker } from '$lib/profile-catalog';
  import { CheckCircle2, RefreshCw, ShieldCheck, TriangleAlert } from '@lucide/svelte';

  type Verification = {
    verified: boolean;
    purpose: string;
    profile?: string | null;
    worker: string;
    worker_health?: string;
    storage_profile?: string | null;
    quick_mode?: boolean;
    checked_at?: string;
  };

  let {
    purpose = 'export',
    requireProfile = true,
    profile = $bindable(''),
    worker = $bindable(''),
    verified = $bindable<Verification | null>(null),
    disabled = false,
    quickMode = false,
    requiresVerification = true,
    readinessRuntime = 'export',
    showReadiness = true,
    allowDisabledWorkerSelection = false,
    onWorkerChange
  }: {
    purpose?: 'export'|'utility'|'storage';
    requireProfile?: boolean;
    profile?: string;
    worker?: string;
    verified?: Verification | null;
    disabled?: boolean;
    quickMode?: boolean;
    requiresVerification?: boolean;
    readinessRuntime?: 'export'|'utility'|'quick_mode'|'storage'|'rclone_storage';
    showReadiness?: boolean;
    allowDisabledWorkerSelection?: boolean;
    onWorkerChange?: (worker: string) => void;
  } = $props();

  let checking = $state(false);
  let error = $state('');
  const storedReadiness = $derived(readinessRuntime === 'storage'
    ? runtimeReadinessForWorker(session.runtimeReadiness, worker, readinessRuntime)
    : runtimeReadinessFor(
      session.runtimeReadiness,
      requireProfile ? profile : null,
      worker,
      readinessRuntime
    ));
  const readiness = $derived(session.workers.find((item) => item.name === worker)?.enabled === false
    ? { status: 'disabled' as const, checked_at: '', reason_code: 'WORKER_DISABLED' }
    : storedReadiness);
  const readinessRuntimeLabel = $derived(
    readinessRuntime === 'utility' ? 'Utility' : readinessRuntime === 'quick_mode' ? 'Quick Mode' : readinessRuntime === 'rclone_storage' ? 'Storage rclone' : readinessRuntime === 'storage' ? 'Storage' : 'Export'
  );
  const readinessLabels = $derived({
    ready: `Scan terakhir: ${readinessRuntimeLabel} siap`,
    not_ready: `Scan terakhir: ${readinessRuntimeLabel} belum siap`,
    offline: 'Scan terakhir: worker offline',
    disabled: 'Worker nonaktif untuk job baru',
    unscanned: 'Belum pernah di-scan'
  });
  const readinessStyle = $derived(
    readiness.status === 'ready'
      ? 'border-emerald-200 bg-emerald-50 text-emerald-800 dark:border-emerald-900 dark:bg-emerald-950 dark:text-emerald-200'
      : readiness.status === 'offline' || readiness.status === 'not_ready'
        ? 'border-rose-200 bg-rose-50 text-rose-700 dark:border-rose-900 dark:bg-rose-950 dark:text-rose-200'
        : 'border-amber-200 bg-amber-50 text-amber-900 dark:border-amber-900 dark:bg-amber-950 dark:text-amber-100'
  );
  const workerOptions = $derived(session.workers);

  onMount(() => {
    const tracksRuntimeReadiness = showReadiness && (requireProfile || readinessRuntime === 'storage' || readinessRuntime === 'rclone_storage');
    if (tracksRuntimeReadiness) void session.refreshProfileCatalog();
    const onJobFinished = () => { void session.refreshProfileCatalog(); };
    if (tracksRuntimeReadiness) window.addEventListener('tme3:job-finished', onJobFinished);
    const onTargetProfileChanged = (event: Event) => {
      const selected = (event as CustomEvent<{ profile?: string }>).detail?.profile;
      if (selected && selected !== profile) {
        profile = selected;
        invalidate();
      }
    };
    if (requireProfile) window.addEventListener('tme3:target-profile-changed', onTargetProfileChanged);
    return () => {
      if (tracksRuntimeReadiness) window.removeEventListener('tme3:job-finished', onJobFinished);
      if (requireProfile) window.removeEventListener('tme3:target-profile-changed', onTargetProfileChanged);
    };
  });

  $effect(() => {
    if (requireProfile && !profile) {
      profile = session.selectedTargetProfile || session.current.actor?.profile || session.current.profiles[0] || '';
    }
    if (session.workers.length && !session.workers.some((item) => item.name === worker)) {
      worker = session.workers.find((item) => item.name === session.current.actor?.worker_route && item.enabled !== false)?.name
        || session.workers.find((item) => item.enabled !== false)?.name
        || session.workers[0]?.name
        || '';
    }
  });

  function invalidate() {
    verified = null;
    error = '';
  }

  async function check() {
    checking = true;
    error = '';
    try {
      verified = await post<Verification>('/context/verify', {
        purpose,
        ...(requireProfile ? { profile } : {}),
        worker,
        ...(quickMode ? { quick_mode: true } : {})
      });
    } catch (cause) {
      verified = null;
      error = cause instanceof Error ? cause.message : 'Target tidak dapat diverifikasi.';
    } finally {
      checking = false;
    }
  }
</script>

<section class="rounded-xl border border-[var(--line)] bg-[var(--surface-soft)] px-3 py-2" data-testid="target-picker">
  <div class="flex flex-wrap items-center gap-x-2.5 gap-y-1.5">
    {#if requireProfile}
      <label class="flex min-w-[9.5rem] flex-1 items-center gap-1.5 text-xs font-bold">
        <span class="shrink-0 text-[var(--muted)]">Profile target</span>
        <select class="field !min-h-0 !py-1 !text-xs font-semibold" bind:value={profile} onchange={invalidate} disabled={disabled || checking}>
          <option value="" disabled>Pilih profile</option>
          {#each session.current.profiles as item}<option value={item}>{item}</option>{/each}
        </select>
      </label>
    {/if}
    <label class="flex min-w-[10.5rem] flex-1 items-center gap-1.5 text-xs font-bold">
      <span class="shrink-0 text-[var(--muted)]">Worker target</span>
      <select class="field !min-h-0 !py-1 !text-xs font-semibold" bind:value={worker} onchange={() => { invalidate(); onWorkerChange?.(worker); }} disabled={disabled || checking}>
        <option value="" disabled>Pilih worker</option>
        {#each workerOptions as item}<option value={item.name} disabled={!allowDisabledWorkerSelection && item.enabled === false}>{item.name}{item.enabled === false ? ' (nonaktif)' : ''}</option>{/each}
      </select>
    </label>
    {#if requiresVerification}
      <button type="button" class="button secondary !min-h-0 shrink-0 !px-2.5 !py-1 text-xs" onclick={check} disabled={disabled || checking || !worker || (requireProfile && !profile)}>
        <RefreshCw size={13} class={checking ? 'animate-spin' : ''}/>{checking ? 'Memeriksa...' : 'Verifikasi target'}
      </button>
    {/if}
    {#if requiresVerification && verified}
      <div class="inline-flex max-w-full items-center gap-1.5 rounded-lg border border-emerald-200 bg-emerald-50 px-2 py-1 text-[11px] text-emerald-800 dark:border-emerald-900 dark:bg-emerald-950 dark:text-emerald-200" role="status">
        <CheckCircle2 size={13} class="shrink-0"/>
        <b class="shrink-0">Target backend terverifikasi</b>
        <span class="truncate">{verified.profile ? `${verified.profile} · ` : ''}{verified.worker}</span>
      </div>
    {:else if requiresVerification}
      <div class="inline-flex items-center gap-1 text-[11px] text-[var(--muted)]"><ShieldCheck size={13} class="shrink-0"/><span>Verifikasi sebelum kirim</span></div>
    {:else if showReadiness}
      <div
        class={`inline-flex max-w-full items-center gap-1.5 rounded-lg border px-2 py-1 text-[11px] ${readinessStyle}`}
        aria-label={`Kesiapan ${readinessRuntimeLabel}`}
        role="status"
        title="Status scan hanya informasi; command aktual menentukan hasil job."
      >
        {#if readiness.status === 'ready'}<CheckCircle2 size={13} class="shrink-0"/>{:else}<ShieldCheck size={13} class="shrink-0"/>{/if}
        <b class="shrink-0">{readinessLabels[readiness.status]}</b>
        <span class="truncate opacity-85">{requireProfile && profile ? `${profile} · ` : ''}{worker || 'worker belum dipilih'}</span>
        {#if readiness.status === 'ready' && readiness.checked_at}
          <span class="hidden text-[10px] opacity-70 xl:inline">{new Date(readiness.checked_at).toLocaleTimeString('id-ID', { hour: '2-digit', minute: '2-digit' })}</span>
        {:else if readiness.reason_code && readiness.status !== 'unscanned'}
          <span class="text-[10px] opacity-75">{readiness.reason_code}</span>
        {/if}
      </div>
    {/if}
  </div>
  {#if error}<div class="mt-1.5 flex items-center gap-1.5 rounded-lg border border-rose-200 bg-rose-50 px-2.5 py-1 text-xs text-rose-700 dark:border-rose-900 dark:bg-rose-950 dark:text-rose-200"><TriangleAlert size={14} class="shrink-0"/><span>{error}</span></div>{/if}
</section>
