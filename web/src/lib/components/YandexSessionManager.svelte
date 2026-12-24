<script lang="ts">
  import { onMount } from 'svelte';
  import { ExternalLink, KeyRound, RotateCcw, Save, ShieldCheck, Trash2, Upload, X, ZoomIn, ZoomOut } from '@lucide/svelte';
  import { api, post, put, remove } from '$lib/api';
  import { isYandexShareHost } from '$lib/quick-download.svelte';

  type SessionStatus = {
    configured: boolean;
    needs_replacement: boolean;
  };

  type CaptchaSession = {
    session_id: string;
    target_url: string;
    frame_url: string;
  };

  let {
    activeShareUrl = '',
  }: {
    activeShareUrl?: string;
  } = $props();

  let session = $state<SessionStatus>({ configured: false, needs_replacement: false });
  let cookieInput = $state('');
  let captchaUrlInput = $state('');
  let captchaUrlEdited = $state(false);
  let captchaSession = $state<CaptchaSession | null>(null);
  let captchaZoom = $state(0.75);
  const MIN_CAPTCHA_ZOOM = 0.4;
  const MAX_CAPTCHA_ZOOM = 1.2;

  function adjustCaptchaZoom(delta: number) {
    const next = Math.round((captchaZoom + delta) * 100) / 100;
    captchaZoom = Math.min(MAX_CAPTCHA_ZOOM, Math.max(MIN_CAPTCHA_ZOOM, next));
  }
  let loading = $state(true);
  let saving = $state(false);
  let removing = $state(false);
  let openingCaptcha = $state(false);
  let savingCaptcha = $state(false);
  let error = $state('');
  let notice = $state('');

  function safeYandexHttpsUrl(raw: string): string {
    const clean = String(raw || '').trim();
    if (!clean) return '';
    try {
      const parsed = new URL(clean);
      if (parsed.protocol !== 'https:' || !isYandexShareHost(parsed.hostname)) return '';
      return parsed.toString();
    } catch {
      return '';
    }
  }

  let safeExternalUrl = $derived(safeYandexHttpsUrl(captchaUrlInput || activeShareUrl));

  $effect(() => {
    const validActive = safeYandexHttpsUrl(activeShareUrl);
    if (validActive && !captchaUrlEdited) {
      captchaUrlInput = validActive;
    }
  });

  onMount(() => {
    const onCaptchaRequired = (event: Event) => {
      const detail = (event as CustomEvent<{ url?: string }>).detail;
      const safeUrl = safeYandexHttpsUrl(detail?.url || '');
      if (safeUrl) {
        captchaUrlInput = safeUrl;
        captchaUrlEdited = false;
      }
      notice = 'Yandex meminta SmartCaptcha untuk HLS. Selesaikan di iframe di bawah lalu klik Simpan Cookie.';
    };
    window.addEventListener('tme3:yandex-captcha-required', onCaptchaRequired);
    void loadStatus();
    return () => window.removeEventListener('tme3:yandex-captcha-required', onCaptchaRequired);
  });

  async function loadStatus() {
    loading = true;
    error = '';
    try {
      session = await api<SessionStatus>('/pikpak/yandex/session');
    } catch (cause) {
      error = cause instanceof Error ? cause.message : 'Status cookie Yandex Disk tidak dapat dimuat.';
    } finally {
      loading = false;
    }
  }

  async function saveSession(event: SubmitEvent) {
    event.preventDefault();
    if (!cookieInput.trim() || saving) return;
    saving = true;
    error = '';
    notice = '';
    try {
      session = await put<SessionStatus>('/pikpak/yandex/session', {
        cookie: cookieInput.trim(),
      });
      cookieInput = '';
      notice = 'Cookie Yandex opsional tersimpan terenkripsi di Gateway.';
    } catch (cause) {
      error = cause instanceof Error ? cause.message : 'Cookie Yandex tidak dapat disimpan.';
    } finally {
      saving = false;
    }
  }

  async function handleNetscapeFile(event: Event) {
    const input = event.currentTarget as HTMLInputElement;
    const file = input.files?.[0];
    if (!file) return;
    try {
      cookieInput = await file.text();
    } finally {
      input.value = '';
    }
  }

  async function removeSession() {
    if (!session.configured || removing) return;
    removing = true;
    error = '';
    notice = '';
    try {
      session = await remove<SessionStatus>('/pikpak/yandex/session');
      cookieInput = '';
      notice = 'Cookie Yandex opsional dihapus. Sistem kembali ke mode tanpa login + Tor.';
    } catch (cause) {
      error = cause instanceof Error ? cause.message : 'Cookie Yandex tidak dapat dihapus.';
    } finally {
      removing = false;
    }
  }

  async function startCaptchaFrame() {
    const url = safeExternalUrl;
    if (!url || openingCaptcha) return;
    openingCaptcha = true;
    error = '';
    notice = '';
    try {
      captchaSession = await post<CaptchaSession>('/pikpak/yandex/captcha/sessions', { url });
    } catch (cause) {
      error = cause instanceof Error ? cause.message : 'Gagal membuka sesi iframe captcha Yandex.';
    } finally {
      openingCaptcha = false;
    }
  }

  async function saveCaptchaCookies() {
    if (!captchaSession || savingCaptcha) return;
    savingCaptcha = true;
    error = '';
    notice = '';
    try {
      session = await post<SessionStatus>(
        `/pikpak/yandex/captcha/sessions/${encodeURIComponent(captchaSession.session_id)}/save`,
        {}
      );
      captchaSession = null;
      notice = 'Cookie berhasil diambil dari sesi captcha dan disimpan di Gateway.';
    } catch (cause) {
      error = cause instanceof Error ? cause.message : 'Belum ada cookie yang tertangkap dari sesi captcha.';
    } finally {
      savingCaptcha = false;
    }
  }
</script>

<section
  aria-labelledby="yandex-session-heading"
  class="space-y-2.5 rounded-xl border border-[var(--line)] bg-[var(--panel)]/60 p-3"
>
  <div class="flex flex-wrap items-center justify-between gap-2">
    <div>
      <h3 id="yandex-session-heading" class="flex items-center gap-1.5 text-sm font-bold">
        <KeyRound size={14} /> Yandex Disk (Tanpa Login · Cookie Opsional)
      </h3>
      <p class="muted mt-0.5 text-xs">
        Default berjalan <b>tanpa login</b> (Direct API → HLS langsung → Tor). Cookie opsional hanya dipakai bila HLS tetap terkena SmartCaptcha.
      </p>
    </div>
    {#if loading}
      <span class="muted text-xs">Memeriksa…</span>
    {:else if session.needs_replacement}
      <span role="status" class="rounded-full bg-amber-100 px-2 py-1 text-xs font-semibold text-amber-900 dark:bg-amber-950 dark:text-amber-200">
        Perlu diganti
      </span>
    {:else if session.configured}
      <span role="status" class="rounded-full bg-emerald-100 px-2 py-1 text-xs font-semibold text-emerald-900 dark:bg-emerald-950 dark:text-emerald-200">
        Cookie opsional aktif
      </span>
    {:else}
      <span role="status" class="rounded-full bg-sky-100 px-2 py-1 text-xs font-semibold text-sky-900 dark:bg-sky-950 dark:text-sky-200">
        Tanpa login (Default)
      </span>
    {/if}
  </div>

  <form class="flex flex-col gap-2 sm:flex-row" onsubmit={saveSession}>
    <label class="sr-only" for="yandex-session-cookie">Cookie Yandex Opsional</label>
    <input
      id="yandex-session-cookie"
      class="field min-w-0 flex-1 text-sm"
      type="password"
      autocomplete="new-password"
      placeholder="Opsional: tempel header Cookie atau pilih file Netscape cookie.txt"
      bind:value={cookieInput}
      disabled={saving || loading}
    />
    <label class="button shrink-0 cursor-pointer">
      <Upload size={14} /> .txt
      <input type="file" accept=".txt,text/plain" class="hidden" onchange={handleNetscapeFile} />
    </label>
    <button
      type="submit"
      class="button primary shrink-0"
      disabled={saving || loading || !cookieInput.trim()}
    >
      <Save size={14} /> {saving ? 'Menyimpan…' : session.configured ? 'Ganti' : 'Simpan'}
    </button>
    {#if session.configured}
      <button
        type="button"
        class="button shrink-0"
        disabled={removing || loading}
        onclick={() => void removeSession()}
      >
        <Trash2 size={14} /> {removing ? 'Menghapus…' : 'Hapus'}
      </button>
    {/if}
  </form>

  <div class="flex flex-wrap items-center gap-2 border-t border-[var(--line)] pt-2">
    <input
      class="field min-w-0 flex-1 text-xs"
      type="url"
      placeholder="URL share Yandex untuk solve SmartCaptcha di iframe (opsional)"
      bind:value={captchaUrlInput}
      oninput={() => {
        captchaUrlEdited = Boolean(captchaUrlInput.trim());
      }}
      disabled={openingCaptcha}
    />
    <button
      type="button"
      class="button shrink-0 text-xs"
      disabled={openingCaptcha || !safeExternalUrl}
      onclick={() => void startCaptchaFrame()}
    >
      <ShieldCheck size={14} /> {openingCaptcha ? 'Membuka…' : 'Buka Captcha (Iframe)'}
    </button>
    {#if safeExternalUrl}
      <a
        href={safeExternalUrl}
        target="_blank"
        rel="noopener noreferrer"
        class="button shrink-0 text-xs"
      >
        <ExternalLink size={14} /> Tab baru
      </a>
    {/if}
  </div>

  {#if captchaSession}
    <div class="space-y-2 rounded-xl border border-amber-300 bg-amber-50/60 p-2.5 dark:border-amber-800 dark:bg-amber-950/30">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <p class="text-xs font-semibold">
          Selesaikan SmartCaptcha di bawah, lalu klik <b>Simpan Cookie dari Sesi Captcha</b>.
        </p>
        <div class="flex flex-wrap items-center gap-1.5">
          <div class="flex items-center gap-1 rounded-lg border border-[var(--line)] bg-[var(--panel)] px-1 py-0.5">
            <button
              type="button"
              class="button !px-1.5 !py-0.5 text-xs"
              onclick={() => adjustCaptchaZoom(-0.1)}
              disabled={captchaZoom <= MIN_CAPTCHA_ZOOM}
              aria-label="Zoom out iframe captcha"
              title="Zoom out"
            >
              <ZoomOut size={13} />
            </button>
            <span class="min-w-[3rem] text-center font-mono text-[11px] font-semibold">
              {Math.round(captchaZoom * 100)}%
            </span>
            <button
              type="button"
              class="button !px-1.5 !py-0.5 text-xs"
              onclick={() => adjustCaptchaZoom(0.1)}
              disabled={captchaZoom >= MAX_CAPTCHA_ZOOM}
              aria-label="Zoom in iframe captcha"
              title="Zoom in"
            >
              <ZoomIn size={13} />
            </button>
            <button
              type="button"
              class="button !px-1.5 !py-0.5 text-xs"
              onclick={() => (captchaZoom = 1)}
              disabled={captchaZoom === 1}
              aria-label="Reset zoom iframe captcha"
              title="Reset 100%"
            >
              <RotateCcw size={12} />
            </button>
          </div>
          <button
            type="button"
            class="button primary text-xs"
            disabled={savingCaptcha}
            onclick={() => void saveCaptchaCookies()}
          >
            <Save size={13} /> {savingCaptcha ? 'Menyimpan…' : 'Simpan Cookie dari Sesi Captcha'}
          </button>
          <button
            type="button"
            class="button text-xs"
            onclick={() => (captchaSession = null)}
            aria-label="Tutup iframe captcha"
          >
            <X size={13} />
          </button>
        </div>
      </div>
      <div class="h-96 w-full overflow-auto rounded-lg border border-[var(--line)] bg-white">
        <iframe
          title="Yandex SmartCaptcha"
          src={captchaSession.frame_url}
          class="block border-0 bg-white"
          style={`width: ${(100 / captchaZoom).toFixed(2)}%; height: ${(100 / captchaZoom).toFixed(2)}%; transform: scale(${captchaZoom}); transform-origin: top left;`}
          sandbox="allow-forms allow-scripts"
        ></iframe>
      </div>
    </div>
  {/if}

  {#if error}
    <p role="alert" class="rounded-lg bg-rose-50 p-2 text-xs text-rose-800 dark:bg-rose-950 dark:text-rose-200">
      {error}
    </p>
  {/if}
  {#if notice}
    <p role="status" class="text-xs text-emerald-800 dark:text-emerald-200">{notice}</p>
  {/if}
</section>
