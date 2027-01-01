<script lang="ts">
  import { gatewayMode } from '$lib/gateway-mode.svelte';
  import {
    defaultQuickAddTab,
    getAvailableQuickAddTabs,
    quickAdd,
    type QuickAddTabId,
  } from '$lib/quick-add.svelte';
  import QuickDownloadWizard from './QuickDownloadWizard.svelte';
  import WebRecorderPage from './WebRecorderPage.svelte';
  import ExportPage from './ExportPage.svelte';
  import DownloadsPage from './DownloadsPage.svelte';
  import QuickModePage from './QuickModePage.svelte';
  import StoragePage from './StoragePage.svelte';
  import UtilityPage from './UtilityPage.svelte';
  import ChatSendPage from './ChatSendPage.svelte';
  import TtsPage from './TtsPage.svelte';
  import DecryptPage from './DecryptPage.svelte';
  import BackupsPage from './BackupsPage.svelte';
  import {
    Archive,
    Boxes,
    ExternalLink,
    FileDown,
    HardDrive,
    KeyRound,
    Link2,
    MessageCircle,
    Plus,
    Video,
    Volume2,
    Wrench,
    X,
    Zap,
  } from '@lucide/svelte';

  const isLite = $derived($gatewayMode === 'lite');
  const availableTabs = $derived(getAvailableQuickAddTabs(isLite));
  const currentTabId = $derived<QuickAddTabId>(
    availableTabs.some((t) => t.id === quickAdd.activeTab)
      ? quickAdd.activeTab
      : defaultQuickAddTab(isLite)
  );
  const currentTab = $derived(
    availableTabs.find((t) => t.id === currentTabId) || availableTabs[0]
  );

  function iconForTab(id: QuickAddTabId) {
    switch (id) {
      case 'url': return Link2;
      case 'web_recorder': return Video;
      case 'export': return FileDown;
      case 'downloads': return Boxes;
      case 'quick_mode': return Zap;
      case 'storage': return HardDrive;
      case 'utility': return Wrench;
      case 'chat_send': return MessageCircle;
      case 'tts': return Volume2;
      case 'decrypt': return KeyRound;
      case 'backups': return Archive;
    }
  }

  function handleSubmitted(info?: { message?: string }) {
    quickAdd.notifySubmitted(info?.message);
  }

  function handleWindowKeydown(event: KeyboardEvent) {
    if (!quickAdd.isOpen || event.defaultPrevented || event.key !== 'Escape') return;
    event.preventDefault();
    quickAdd.close();
  }
</script>

<svelte:window onkeydown={handleWindowKeydown} />

{#if quickAdd.isOpen}
  <div
    class="fixed inset-0 z-[96] flex items-center justify-center bg-slate-950/65 p-1.5 sm:p-3 backdrop-blur-xs"
    role="presentation"
    onclick={(event) => { if (event.target === event.currentTarget) quickAdd.close(); }}
  >
    <div
      class="flex h-[94vh] max-h-[94dvh] w-full max-w-6xl flex-col overflow-hidden rounded-2xl border border-[var(--line)] bg-[var(--panel-strong)] shadow-2xl"
      role="dialog"
      aria-modal="true"
      aria-label="Tambah Job Cepat"
      data-testid="quick-add-modal"
    >
      <!-- Top Launcher Header -->
      <header class="flex shrink-0 items-center justify-between gap-2 border-b border-[var(--line)] bg-[var(--surface-soft)]/50 px-3 py-2">
        <div class="flex min-w-0 items-center gap-2">
          <span class="grid size-7 shrink-0 place-items-center rounded-lg bg-sky-500/15 text-sky-500">
            <Plus size={15} />
          </span>
          <div class="min-w-0">
            <div class="flex flex-wrap items-center gap-1.5">
              <h2 class="truncate text-sm font-extrabold">Tambah Job Cepat</h2>
              {#if currentTab}
                <span class="rounded bg-sky-500/15 px-1.5 py-0.5 text-[10px] font-bold text-sky-600 dark:text-sky-300">
                  {currentTab.label}
                </span>
                <span class="muted hidden truncate text-[11px] sm:inline">· {currentTab.description}</span>
              {/if}
            </div>
          </div>
        </div>
        <div class="flex shrink-0 items-center gap-1.5">
          {#if currentTab}
            <a
              href={currentTab.href}
              class="button secondary !min-h-0 !px-2 !py-1 text-[11px]"
              onclick={() => quickAdd.close()}
            >
              <ExternalLink size={12} /><span class="hidden sm:inline">Buka halaman penuh</span>
            </a>
          {/if}
          <button
            type="button"
            class="icon-button !h-7 !w-7"
            aria-label="Tutup Tambah Job Cepat"
            onclick={() => quickAdd.close()}
          >
            <X size={14} />
          </button>
        </div>
      </header>

      <!-- Compact Wrapping Category Bar (no horizontal scrollbar on narrow/medium viewports) -->
      <div
        class="flex shrink-0 flex-wrap items-center gap-1 border-b border-[var(--line)] bg-[var(--surface-soft)]/30 px-2 py-1 lg:hidden"
        role="tablist"
        aria-label="Pilih jenis job"
      >
        {#each availableTabs as tab (tab.id)}
          {@const Icon = iconForTab(tab.id)}
          {@const selected = currentTabId === tab.id}
          <button
            type="button"
            role="tab"
            aria-selected={selected}
            class={`flex shrink-0 items-center gap-1 rounded-md border px-1.5 py-0.5 text-[11px] font-bold transition-colors ${
              selected
                ? 'border-sky-500/40 bg-sky-500/15 text-sky-600 dark:text-sky-300'
                : 'border-transparent text-[var(--muted)] hover:bg-[var(--surface-soft)] hover:text-[var(--ink)]'
            }`}
            onclick={() => quickAdd.selectTab(tab.id, { isLite })}
          >
            <Icon size={12} />
            <span>{tab.shortLabel}</span>
          </button>
        {/each}
      </div>

      <!-- Body: Desktop Left Category Rail + 1-Viewport Active Form Content -->
      <div class="flex min-h-0 flex-1 overflow-hidden">
        <div
          class="hidden w-44 shrink-0 flex-col gap-0.5 overflow-y-auto border-r border-[var(--line)] bg-[var(--surface-soft)]/35 p-2 lg:flex"
          role="tablist"
          aria-orientation="vertical"
          aria-label="Jenis job Tambah Job Cepat"
        >
          {#each availableTabs as tab (tab.id)}
            {@const Icon = iconForTab(tab.id)}
            {@const selected = currentTabId === tab.id}
            <button
              type="button"
              role="tab"
              aria-selected={selected}
              class={`flex items-center gap-2 rounded-lg border px-2.5 py-1.5 text-left text-xs font-bold transition-colors ${
                selected
                  ? 'border-sky-500/40 bg-sky-500/15 text-sky-700 dark:text-sky-300'
                  : 'border-transparent text-[var(--muted)] hover:bg-[var(--surface-soft)] hover:text-[var(--ink)]'
              }`}
              onclick={() => quickAdd.selectTab(tab.id, { isLite })}
            >
              <Icon size={14} class="shrink-0" />
              <span class="truncate">{tab.label}</span>
            </button>
          {/each}
        </div>

        <div class="flex min-h-0 flex-1 flex-col overflow-hidden">
          {#if currentTabId === 'url'}
            <QuickDownloadWizard
              embedded={true}
              onSwitchToDecrypt={(raw, mode) => {
                quickAdd.selectTab('decrypt', {
                  isLite,
                  decryptPrefill: raw,
                  decryptPrefillMode: mode,
                });
              }}
              onSubmitted={(res) => {
                const eventName =
                  res.provider === 'batch'
                    ? 'tme3:jobs-changed'
                    : res.provider === 'direct' ||
                        res.provider === 'vidoy' ||
                        res.provider === 'slicedrive' ||
                        res.provider === 'ucdrive' ||
                        res.provider === 'bunkr'
                      ? 'tme3:aria2-tasks-changed'
                      : 'tme3:jobs-changed';
                quickAdd.notifySubmitted(
                  `Unduhan ${res.count} item masuk ke ${res.worker}.`,
                  eventName
                );
              }}
            />
          {:else}
            <div class="flex min-h-0 flex-1 flex-col overflow-y-auto p-2.5 lg:overflow-hidden sm:p-3">
              {#if currentTabId === 'web_recorder'}
                <WebRecorderPage embedded={true} onSubmitted={handleSubmitted} />
              {:else if currentTabId === 'export'}
                <ExportPage embedded={true} hideJobTable={true} onJobSubmitted={handleSubmitted} />
              {:else if currentTabId === 'downloads'}
                <DownloadsPage embedded={true} hideJobTable={true} onJobSubmitted={handleSubmitted} />
              {:else if currentTabId === 'quick_mode'}
                <QuickModePage embedded={true} onJobSubmitted={handleSubmitted} />
              {:else if currentTabId === 'storage'}
                <StoragePage embedded={true} onJobSubmitted={handleSubmitted} />
              {:else if currentTabId === 'utility'}
                <UtilityPage embedded={true} onJobSubmitted={handleSubmitted} />
              {:else if currentTabId === 'chat_send'}
                <ChatSendPage embedded={true} onJobSubmitted={handleSubmitted} />
              {:else if currentTabId === 'tts'}
                <TtsPage embedded={true} onJobSubmitted={handleSubmitted} />
              {:else if currentTabId === 'decrypt'}
                <DecryptPage
                  embedded={true}
                  prefillText={quickAdd.decryptPrefill}
                  prefillMode={quickAdd.decryptPrefillMode}
                  prefillSeq={quickAdd.decryptPrefillSeq}
                  onJobSubmitted={handleSubmitted}
                />
              {:else if currentTabId === 'backups'}
                <BackupsPage embedded={true} onJobSubmitted={handleSubmitted} />
              {/if}
            </div>
          {/if}
        </div>
      </div>
    </div>
  </div>
{/if}
