import {
  quickDownload,
  registerQuickDownloadBridge,
  type QuickDownloadOpenOptions,
} from '$lib/quick-download.svelte';

export type QuickAddTabId =
  | 'url'
  | 'web_recorder'
  | 'export'
  | 'downloads'
  | 'quick_mode'
  | 'storage'
  | 'utility'
  | 'chat_send'
  | 'tts'
  | 'decrypt'
  | 'backups';

export type QuickAddTabDef = {
  id: QuickAddTabId;
  label: string;
  shortLabel: string;
  description: string;
  href: string;
  liteSupported: boolean;
};

export const QUICK_ADD_TABS: readonly QuickAddTabDef[] = [
  {
    id: 'url',
    label: 'Unduh URL',
    shortLabel: 'Unduh URL',
    description: 'Direct, Bunkr, Tribunvideo, SliceDrive, UC Drive, TeraBox, Yandex, PikPak, GetLink',
    href: '/aria2/',
    liteSupported: false,
  },
  {
    id: 'web_recorder',
    label: 'Rekam Web',
    shortLabel: 'Rekam Web',
    description: 'Rekam stream <video> via headless Brave ke Workspace',
    href: '/web-recorder/',
    liteSupported: true,
  },
  {
    id: 'export',
    label: 'Export',
    shortLabel: 'Export',
    description: 'Ekspor pesan & media dari source Telegram',
    href: '/export-download/',
    liteSupported: true,
  },
  {
    id: 'downloads',
    label: 'Download TDL',
    shortLabel: 'Download',
    description: 'Unduh artifact JSON pending dari katalog global',
    href: '/export-download/?tab=download',
    liteSupported: true,
  },
  {
    id: 'quick_mode',
    label: 'Quick Mode',
    shortLabel: 'Quick Mode',
    description: 'Export, unduh, arsipkan & kirim ke cloud otomatis',
    href: '/quick-mode/',
    liteSupported: true,
  },
  {
    id: 'storage',
    label: 'Storage',
    shortLabel: 'Storage',
    description: 'Upload, unduh, transfer & sync Workspace ↔ Cloud/Telegram',
    href: '/storage/',
    liteSupported: true,
  },
  {
    id: 'utility',
    label: 'Utility',
    shortLabel: 'Utility',
    description: 'Kompres, ekstrak, flatten, konversi media & organizer',
    href: '/utility/',
    liteSupported: true,
  },
  {
    id: 'chat_send',
    label: 'Kirim ke Chat',
    shortLabel: 'Chat',
    description: 'Kirim file dari Workspace langsung ke chat Telegram',
    href: '/chat-send/',
    liteSupported: true,
  },
  {
    id: 'tts',
    label: 'TTS Audio',
    shortLabel: 'TTS',
    description: 'Ubah teks menjadi audio TTS dan kirim ke chat',
    href: '/tts/',
    liteSupported: true,
  },
  {
    id: 'decrypt',
    label: 'Dekripsi & Getlink',
    shortLabel: 'Dekripsi',
    description: 'Dekripsi Safelink (?o=/hex) & antrekan Getlink',
    href: '/decrypt/',
    liteSupported: true,
  },
  {
    id: 'backups',
    label: 'Backup',
    shortLabel: 'Backup',
    description: 'Backup manual node & verifikasi arsip backup',
    href: '/backups/',
    liteSupported: true,
  },
] as const;

export function getAvailableQuickAddTabs(isLite: boolean): QuickAddTabDef[] {
  return isLite
    ? QUICK_ADD_TABS.filter((tab) => tab.liteSupported)
    : [...QUICK_ADD_TABS];
}

export function defaultQuickAddTab(isLite: boolean): QuickAddTabId {
  return isLite ? 'export' : 'url';
}

export type SafelinkDetectedInput = {
  kind: 'url_param' | 'hex';
  raw: string;
};

/**
 * Detects whether a pasted string in the default Unduh URL tab looks like
 * a Safelink `?o=`/`#o=` URL or a CryptoJS hex ciphertext (>= 32 hex chars).
 */
export function detectSafelinkEncryptedInput(rawInput: string | null | undefined): SafelinkDetectedInput | null {
  const raw = String(rawInput || '').trim();
  if (!raw) return null;

  const links = raw.match(/https?:\/\/[^\s)\]]+/gi) || [];
  for (const link of links) {
    try {
      const parsed = new URL(link);
      const fragment = parsed.hash.replace(/^#/, '');
      const fragmentQuery = fragment.includes('?') ? fragment.slice(fragment.indexOf('?') + 1) : fragment;
      const paramO = parsed.searchParams.get('o') || new URLSearchParams(fragmentQuery).get('o');
      if (paramO && paramO.trim().length >= 16) {
        return { kind: 'url_param', raw };
      }
    } catch {
      // Ignore malformed candidate URL
    }
  }

  const compact = raw.replace(/\s+/g, '');
  if (compact.length >= 32 && compact.length % 2 === 0 && /^[0-9a-f]+$/i.test(compact)) {
    return { kind: 'hex', raw: compact };
  }

  return null;
}

export type QuickAddOpenOptions = {
  tab?: QuickAddTabId;
  isLite?: boolean;
  decryptPrefill?: string;
  decryptPrefillMode?: 'safelink' | 'getlink';
  urlOptions?: QuickDownloadOpenOptions;
};

export type QuickAddToastState = {
  id: number;
  message: string;
};

class QuickAddStore {
  isOpen = $state(false);
  activeTab = $state<QuickAddTabId>('url');
  requestSeq = $state(0);
  decryptPrefill = $state('');
  decryptPrefillMode = $state<'safelink' | 'getlink'>('safelink');
  decryptPrefillSeq = $state(0);
  toast = $state<QuickAddToastState | null>(null);
  private toastSeq = 0;
  private toastTimer: ReturnType<typeof setTimeout> | null = null;

  open(options: QuickAddOpenOptions = {}) {
    const isLite = Boolean(options.isLite);
    const requested = options.tab || defaultQuickAddTab(isLite);
    const available = getAvailableQuickAddTabs(isLite);
    const resolvedTab = available.some((t) => t.id === requested)
      ? requested
      : defaultQuickAddTab(isLite);

    this.activeTab = resolvedTab;
    this.requestSeq += 1;
    this.isOpen = true;

    if (options.decryptPrefill !== undefined) {
      this.decryptPrefill = options.decryptPrefill;
      this.decryptPrefillMode = options.decryptPrefillMode || 'safelink';
      this.decryptPrefillSeq += 1;
    }

    if (resolvedTab === 'url') {
      quickDownload.open(options.urlOptions || {}, true);
    } else if (quickDownload.isOpen) {
      quickDownload.close(true);
    }
  }

  selectTab(
    tab: QuickAddTabId,
    options: { isLite?: boolean; decryptPrefill?: string; decryptPrefillMode?: 'safelink' | 'getlink' } = {}
  ) {
    const isLite = Boolean(options.isLite);
    const available = getAvailableQuickAddTabs(isLite);
    if (!available.some((t) => t.id === tab)) return;
    this.activeTab = tab;
    if (options.decryptPrefill !== undefined) {
      this.decryptPrefill = options.decryptPrefill;
      this.decryptPrefillMode = options.decryptPrefillMode || 'safelink';
      this.decryptPrefillSeq += 1;
    }
    if (tab === 'url') {
      if (!quickDownload.isOpen) {
        quickDownload.open({}, true);
      }
    } else if (quickDownload.isOpen) {
      quickDownload.close(true);
    }
  }

  close() {
    this.isOpen = false;
    if (quickDownload.isOpen) {
      quickDownload.close(true);
    }
  }

  showToast(message: string) {
    const clean = String(message || '').trim() || 'Job berhasil dikirim ke antrean.';
    this.toastSeq += 1;
    const id = this.toastSeq;
    this.toast = { id, message: clean };
    if (this.toastTimer !== null) clearTimeout(this.toastTimer);
    this.toastTimer = setTimeout(() => {
      if (this.toast?.id === id) {
        this.toast = null;
      }
      this.toastTimer = null;
    }, 5500);
  }

  dismissToast() {
    if (this.toastTimer !== null) {
      clearTimeout(this.toastTimer);
      this.toastTimer = null;
    }
    this.toast = null;
  }

  notifySubmitted(message?: string, eventName: 'tme3:jobs-changed' | 'tme3:aria2-tasks-changed' = 'tme3:jobs-changed') {
    this.close();
    this.showToast(message || 'Job berhasil dikirim ke antrean.');
    if (typeof window !== 'undefined') {
      window.dispatchEvent(new CustomEvent(eventName));
    }
  }

  reset() {
    this.close();
    this.dismissToast();
    this.activeTab = 'url';
    this.decryptPrefill = '';
  }
}

export const quickAdd = new QuickAddStore();

registerQuickDownloadBridge({
  onOpen: () => {
    quickAdd.activeTab = 'url';
    quickAdd.requestSeq += 1;
    quickAdd.isOpen = true;
  },
  onClose: () => {
    if (quickAdd.isOpen && quickAdd.activeTab === 'url') {
      quickAdd.isOpen = false;
    }
  },
});
