<script lang="ts">
  import { api } from '$lib/api';
  import { session } from '$lib/session.svelte';
  import WorkspaceExplorer from './WorkspaceExplorer.svelte';
  import JobTable from './JobTable.svelte';
  import { ArrowLeft, ArrowRight, ChevronRight, MessageCircle, Send } from '@lucide/svelte';

  let {
    embedded = false,
    onJobSubmitted,
  }: {
    embedded?: boolean;
    onJobSubmitted?: (info?: { message?: string }) => void;
  } = $props();

  type LocalProfile = { name: string; ready?: boolean; reason_codes?: string[] };
  type Job = Record<string, any>;

  let wizardStep = $state<1 | 2>(1);
  let worker = $state('');
  let chatRef = $state('');
  let profiles = $state<LocalProfile[]>([]);
  let selectedProfiles = $state<string[]>([]);
  let folders = $state<string[]>([]);
  let explorerCurrentPath = $state('/workspace');
  let explorerInitialPath = $state('');
  let transferMode = $state<'copy'|'move'>('copy');
  let profilesLoading = $state(false);
  let submitting = $state(false);
  let loadingError = $state('');
  let error = $state('');
  let notice = $state('');
  let profileLoadGeneration = 0;

  const availableWorkers = $derived(session.workers.filter((item) => item.enabled !== false));
  const canAdvanceToStep2 = $derived(folders.length > 0 && Boolean(worker));

  $effect(() => {
    const workers = availableWorkers;
    if (worker || !workers.length) return;
    const initialWorker = workers.find((item) => item.name === session.current.actor?.worker_route)?.name
      || workers[0]?.name || '';
    if (!initialWorker) return;
    worker = initialWorker;
    void loadProfiles(initialWorker);
  });

  function goToStep1() {
    wizardStep = 1;
  }

  function goToStep2() {
    if (!canAdvanceToStep2) return;
    explorerInitialPath = explorerCurrentPath;
    wizardStep = 2;
  }

  async function loadProfiles(target: string) {
    const generation = ++profileLoadGeneration;
    profilesLoading = true;
    loadingError = '';
    profiles = [];
    selectedProfiles = [];
    try {
      const response = await api<{items?: LocalProfile[]}>(`/workers/${encodeURIComponent(target)}/profiles/local`);
      if (generation !== profileLoadGeneration) return;
      profiles = (response.items || []).filter((item) => typeof item.name === 'string' && item.name.trim());
      const preferred = session.current.actor?.profile;
      selectedProfiles = profiles.some((item) => item.name === preferred)
        ? [preferred as string]
        : profiles.slice(0, 1).map((item) => item.name);
    } catch (cause) {
      if (generation !== profileLoadGeneration) return;
      loadingError = cause instanceof Error ? cause.message : 'Daftar profil worker tidak dapat dimuat.';
    } finally {
      if (generation === profileLoadGeneration) profilesLoading = false;
    }
  }

  function changeWorker(target: string) {
    if (target === worker) return;
    worker = target;
    folders = [];
    explorerCurrentPath = '/workspace';
    explorerInitialPath = '';
    if (target) void loadProfiles(target);
  }

  function toggleProfile(name: string) {
    selectedProfiles = selectedProfiles.includes(name)
      ? selectedProfiles.filter((item) => item !== name)
      : [...selectedProfiles, name];
  }

  function selectionOrder(name: string): number | undefined {
    const index = selectedProfiles.indexOf(name);
    return index < 0 ? undefined : index + 1;
  }

  function idempotencyKey() {
    return globalThis.crypto?.randomUUID?.()
      || `chat-send-${Date.now()}-${Math.random().toString(16).slice(2)}`;
  }

  async function submit() {
    error = '';
    notice = '';
    if (!worker || !selectedProfiles.length || !folders.length || !chatRef.trim()) {
      error = 'Pilih worker, satu atau beberapa profil, folder Workspace, dan chat tujuan.';
      return;
    }
    if (transferMode === 'move' && !window.confirm('Move akan menghapus setiap file sumber setelah TDL mengonfirmasi file terkirim. Lanjutkan?')) return;

    submitting = true;
    try {
      const result = await api<Job>('/chat-send/jobs', {
        method: 'POST',
        headers: { 'Idempotency-Key': idempotencyKey() },
        body: JSON.stringify({
          worker,
          chat_ref: chatRef.trim(),
          folders,
          profiles: selectedProfiles,
          transfer_mode: transferMode,
          move_confirmed: transferMode === 'move'
        })
      });
      window.dispatchEvent(new CustomEvent('tme3:data-mutated', { detail: { path: '/chat-send/jobs' } }));
      notice = `Job Kirim ke Chat diterima${result.id ? ` (#${String(result.id).slice(0, 8)})` : ''}.`;
      folders = [];
      onJobSubmitted?.({ message: notice });
    } catch (cause) {
      error = cause instanceof Error ? cause.message : 'Job Kirim ke Chat gagal dibuat.';
    } finally {
      submitting = false;
    }
  }
</script>

<svelte:head>
  {#if !embedded}
    <title>Kirim ke Chat · tme3bot</title>
  {/if}
</svelte:head>

<div class={embedded ? 'flex flex-col lg:min-h-0 lg:flex-1 lg:overflow-hidden' : 'space-y-5'}>
  {#if !embedded}
    <header class="flex flex-wrap items-start gap-3">
      <div class="grid size-11 shrink-0 place-items-center rounded-2xl bg-violet-100 text-violet-700 dark:bg-violet-950 dark:text-violet-200"><MessageCircle size={22}/></div>
      <div>
        <h1 class="text-2xl font-black tracking-tight">Kirim ke Chat</h1>
        <p class="muted mt-0.5 text-sm">Kirim file Workspace sebagai dokumen Telegram, satu file dalam satu waktu.</p>
      </div>
    </header>
  {/if}

  <section
    class={embedded
      ? 'flex flex-col lg:min-h-0 lg:flex-1 lg:overflow-hidden'
      : 'flex max-h-[calc(100dvh-11.5rem)] min-h-[26rem] flex-col overflow-hidden rounded-2xl border border-[var(--line)] bg-[var(--panel-strong)] p-3.5 sm:p-4'}
  >
    <nav
      class="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-[var(--line)] pb-2 text-xs"
      aria-label="Langkah wizard Kirim ke Chat"
      data-testid="chat-send-wizard-steps"
    >
      <div class="flex flex-wrap items-center gap-1.5">
        <button
          type="button"
          class={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1 font-bold transition-colors ${
            wizardStep === 1
              ? 'border-violet-500/40 bg-violet-500/15 text-violet-700 dark:text-violet-300'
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
              ? 'border-violet-500/40 bg-violet-500/15 text-violet-700 dark:text-violet-300'
              : 'border-transparent text-[var(--muted)] hover:bg-[var(--surface-soft)] hover:text-[var(--ink)]'
          }`}
          aria-current={wizardStep === 2 ? 'step' : undefined}
          disabled={!canAdvanceToStep2}
          onclick={goToStep2}
        >
          <span>2. Profil, Chat &amp; Kirim</span>
        </button>
      </div>
      {#if embedded && wizardStep === 1}
        <label class="flex items-center gap-1.5 text-xs font-bold">
          <span class="shrink-0 text-[var(--muted)]">Worker</span>
          <select
            class="field !min-h-0 !w-auto max-w-[200px] !py-1 text-xs font-semibold"
            value={worker}
            onchange={(event) => changeWorker(event.currentTarget.value)}
            disabled={submitting}
          >
            <option value="" disabled>Pilih worker</option>
            {#each availableWorkers as item}<option value={item.name}>{item.name}</option>{/each}
          </select>
        </label>
      {/if}
    </nav>

    {#if wizardStep === 1}
      <div class={`flex flex-col gap-2 pt-2 ${embedded ? 'lg:min-h-0 lg:flex-1 lg:overflow-hidden' : 'min-h-0 flex-1 overflow-hidden'}`}>
        {#if !embedded}
          <div class="shrink-0 rounded-xl border border-[var(--line)] bg-[var(--surface-soft)] px-3 py-2">
            <label class="flex items-center gap-2 text-xs font-bold">
              <span class="shrink-0 text-[var(--muted)]">Worker</span>
              <select
                class="field !min-h-0 !py-1 text-xs font-semibold"
                value={worker}
                onchange={(event) => changeWorker(event.currentTarget.value)}
                disabled={submitting}
              >
                <option value="" disabled>Pilih worker</option>
                {#each availableWorkers as item}<option value={item.name}>{item.name}</option>{/each}
              </select>
            </label>
          </div>
        {/if}

        <div class={`flex flex-col ${embedded ? 'lg:min-h-0 lg:flex-1' : 'min-h-0 flex-1'}`}>
          <WorkspaceExplorer
            single={false}
            compact={true}
            bind:selected={folders}
            bind:current={explorerCurrentPath}
            initialPath={explorerInitialPath}
            worker={worker}
          />
        </div>
      </div>

      <footer class="mt-2 flex shrink-0 flex-wrap items-center justify-between gap-2 border-t border-[var(--line)] pt-2">
        <span class="muted text-xs font-semibold">{folders.length} folder dipilih</span>
        <button
          type="button"
          class="button primary !min-h-0 !px-3 !py-1.5 text-xs"
          onclick={goToStep2}
          disabled={folders.length === 0 || !worker}
        >
          Lanjut <ArrowRight size={14} />
        </button>
      </footer>
    {:else}
      <div class="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto pt-2.5">
        <div class="flex shrink-0 flex-wrap items-center justify-between gap-2 rounded-xl border border-[var(--line)] bg-[var(--surface-soft)]/60 px-3 py-2 text-xs">
          <div class="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
            <span class="rounded-md bg-violet-500/15 px-2 py-0.5 font-bold text-violet-700 dark:text-violet-300">
              Worker: {worker}
            </span>
            <span class="font-bold">{folders.length} folder dipilih</span>
            <div class="flex min-w-0 flex-wrap items-center gap-1">
              {#each folders.slice(0, 3) as path (path)}
                <span class="max-w-44 truncate rounded-full border border-violet-200 bg-violet-50 px-2 py-0.5 font-mono text-[11px] font-semibold text-violet-700 dark:border-violet-900 dark:bg-violet-950 dark:text-violet-200">
                  {path}
                </span>
              {/each}
              {#if folders.length > 3}
                <span class="muted text-[11px] font-semibold">+{folders.length - 3} lainnya</span>
              {/if}
            </div>
          </div>
          <button
            type="button"
            class="button ghost !min-h-0 shrink-0 !px-2 !py-1 text-xs font-bold text-violet-700 dark:text-violet-300"
            onclick={goToStep1}
            disabled={submitting}
          >
            Ubah folder
          </button>
        </div>

        <fieldset class="space-y-1.5">
          <legend class="text-xs font-bold">Profil TDL bergiliran</legend>
          {#if profilesLoading}
            <p class="muted text-xs">Memuat profil worker…</p>
          {:else if loadingError}
            <p class="text-xs text-rose-700 dark:text-rose-300">{loadingError}</p>
          {:else if !profiles.length}
            <p class="muted text-xs">Worker belum melaporkan profil lokal.</p>
          {:else}
            <div class="grid max-h-56 gap-1.5 overflow-y-auto pr-1 sm:grid-cols-3">
              {#each profiles as profile (profile.name)}
                <label
                  class={`flex items-center gap-2 rounded-xl border px-2.5 py-2 text-xs transition-colors ${
                    selectionOrder(profile.name)
                      ? 'border-violet-400/60 bg-violet-50/70 dark:border-violet-800 dark:bg-violet-950/40'
                      : 'border-[var(--line)]'
                  }`}
                >
                  <input
                    type="checkbox"
                    checked={selectedProfiles.includes(profile.name)}
                    onchange={() => toggleProfile(profile.name)}
                    disabled={submitting}
                  />
                  <span class="truncate font-semibold">{profile.name}</span>
                  {#if selectionOrder(profile.name)}
                    <span class="ms-auto shrink-0 rounded bg-violet-100 px-1.5 py-0.5 text-[11px] font-bold text-violet-800 dark:bg-violet-950 dark:text-violet-200">
                      Urutan {selectionOrder(profile.name)}
                    </span>
                  {/if}
                  {#if profile.ready === false}
                    <span class="muted shrink-0 text-[10px]">status informatif</span>
                  {/if}
                </label>
              {/each}
            </div>
            <p class="muted text-[11px]">Status scan hanya informasi; TDL menentukan akses saat file dikirim.</p>
          {/if}
        </fieldset>

        <div class="grid gap-3 sm:grid-cols-2">
          <label class="block text-xs font-bold">
            Chat tujuan
            <input
              class="field mt-1 !min-h-0 !py-1.5 text-xs"
              bind:value={chatRef}
              maxlength="2048"
              placeholder="ID, @username, atau tautan t.me"
              disabled={submitting}
            />
          </label>

          <fieldset class="space-y-1">
            <legend class="text-xs font-bold">Perilaku file</legend>
            <div class="grid grid-cols-2 gap-1.5">
              <label
                class={`flex cursor-pointer items-center gap-2 rounded-xl border px-2.5 py-1.5 text-xs transition-colors ${
                  transferMode === 'copy'
                    ? 'border-violet-500/60 bg-violet-500/15 text-violet-900 dark:text-violet-100'
                    : 'border-[var(--line)] bg-[var(--surface-soft)]/50'
                }`}
              >
                <input type="radio" name="chat-send-mode" value="copy" bind:group={transferMode} disabled={submitting}/>
                <span class="min-w-0">
                  <b class="block leading-tight">Copy</b>
                  <small class="muted block truncate text-[10px]">Tetap di Workspace</small>
                </span>
              </label>
              <label
                class={`flex cursor-pointer items-center gap-2 rounded-xl border px-2.5 py-1.5 text-xs transition-colors ${
                  transferMode === 'move'
                    ? 'border-rose-500/60 bg-rose-500/15 text-rose-900 dark:text-rose-100'
                    : 'border-[var(--line)] bg-[var(--surface-soft)]/50'
                }`}
              >
                <input type="radio" name="chat-send-mode" value="move" bind:group={transferMode} disabled={submitting}/>
                <span class="min-w-0">
                  <b class="block leading-tight">Move</b>
                  <small class="muted block truncate text-[10px]">Hapus setelah terkirim</small>
                </span>
              </label>
            </div>
          </fieldset>
        </div>

        {#if error}<p role="alert" class="rounded-xl bg-rose-50 px-3 py-2 text-xs text-rose-800 dark:bg-rose-950 dark:text-rose-200">{error}</p>{/if}
        {#if notice}<p role="status" class="rounded-xl bg-emerald-50 px-3 py-2 text-xs text-emerald-800 dark:bg-emerald-950 dark:text-emerald-200">{notice}</p>{/if}
      </div>

      <footer class="mt-2 flex shrink-0 flex-wrap items-center justify-between gap-2 border-t border-[var(--line)] pt-2">
        <button
          type="button"
          class="button secondary !min-h-0 !px-3 !py-1.5 text-xs"
          onclick={goToStep1}
          disabled={submitting}
        >
          <ArrowLeft size={14} />Kembali
        </button>
        <button
          type="button"
          class="button primary !min-h-0 !px-3.5 !py-1.5 text-xs"
          onclick={submit}
          disabled={submitting || profilesLoading}
        >
          <Send size={14} class={submitting ? 'animate-pulse' : ''}/>{submitting ? 'Mengirim job…' : 'Kirim ke Chat'}
        </button>
      </footer>
    {/if}
  </section>

  {#if !embedded}
    <JobTable kind="chat_send" title="Riwayat Kirim ke Chat" retryable={true}/>
  {/if}
</div>
