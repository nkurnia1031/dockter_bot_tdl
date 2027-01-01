export type QuickDownloadProvider =
  | 'auto'
  | 'direct'
  | 'vidoy'
  | 'slicedrive'
  | 'ucdrive'
  | 'virtuavixen'
  | 'bunkr'
  | 'pikpak'
  | 'terabox'
  | 'yandex'
  | 'getlink';
export type ResolvedProvider = Exclude<QuickDownloadProvider, 'auto'>;

export type QuickDownloadResult = {
  provider: ResolvedProvider | 'batch';
  job_id?: string;
  batch_id?: string;
  worker: string;
  directory: string;
  count: number;
};

export type QuickDownloadOpenOptions = {
  url?: string;
  provider?: QuickDownloadProvider;
  autoInspect?: boolean;
  onQueued?: (result: QuickDownloadResult) => void;
};

const GETLINK_INTERMEDIATE_ROOTS = ['droplink.co', 'vuotlink.im', 'ez4short.com'] as const;

const TERABOX_HOSTS = new Set([
  'terabox.com',
  'www.terabox.com',
  'terabox.app',
  'www.terabox.app',
  '1024terabox.com',
  'www.1024terabox.com',
  '1024tera.com',
  'www.1024tera.com',
  'freeterabox.com',
  'www.freeterabox.com',
  'teraboxapp.com',
  'www.teraboxapp.com',
  'dm.terabox.com',
  'teraboxlink.com',
  'www.teraboxlink.com',
  'terasharelink.com',
  'www.terasharelink.com',
]);

const PIKPAK_HOSTS = new Set(['mypikpak.com', 'www.mypikpak.com']);
const UCDRIVE_HOSTS = new Set([
  'uc-share.com',
  'www.uc-share.com',
  'drive.ucweb.com',
  'www.drive.ucweb.com',
  'drive.uc.cn',
  'fast.uc.cn',
]);
const VIRTUAVIXEN_HOSTS = new Set(['virtuavixen.com', 'www.virtuavixen.com']);
const VIRTUAVIXEN_EXCLUDED_SEGMENTS = new Set([
  'wp-admin',
  'wp-json',
  'wp-content',
  'wp-includes',
  'wp-login.php',
  'feed',
  'ai-porn-studio',
  'submit-video',
  'page',
  'tag',
  'category',
  'author',
  'search',
]);
const YANDEX_HOST_RE =
  /^(?:yadi\.sk|disk\.(?:360\.)?yandex\.(?:az|by|co(?:m(?:\.(?:am|ge|tr))?|\.il)|ee|fr|k[gz]|l[tv]|md|t[jm]|u[az]|ru))$/i;
const BUNKR_HOST_RE = /(?:^|\.)(?:bunkr|bunkrr|bunkr-albums)\.[a-z0-9-]+$/i;
const VIDOY_EMBED_HOST_RE = /^(?:www\.)?(?:tribunvideo\.com|twgd\.online|xapd\.online)$/i;
const SLICEDRIVE_HOST_RE = /^(?:[a-z0-9-]+\.)*slicedrive\.my\.id$/i;

export function isYandexShareHost(host: string): boolean {
  return YANDEX_HOST_RE.test(host.trim().toLowerCase());
}

export function isGetlinkIntermediateHost(host: string): boolean {
  const clean = host.trim().toLowerCase();
  return GETLINK_INTERMEDIATE_ROOTS.some(
    (root) => clean === root || clean.endsWith(`.${root}`)
  );
}

export function detectQuickDownloadProvider(rawUrl: string): ResolvedProvider | null {
  const clean = String(rawUrl || '').trim();
  if (!clean) return null;
  let parsed: URL;
  try {
    parsed = new URL(clean);
  } catch {
    return null;
  }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
    return null;
  }
  const host = (parsed.hostname || '').toLowerCase();
  if (!host) return null;
  if (isGetlinkIntermediateHost(host)) return 'getlink';
  if (PIKPAK_HOSTS.has(host)) return 'pikpak';
  if (TERABOX_HOSTS.has(host)) return 'terabox';
  if (isYandexShareHost(host)) return 'yandex';
  if (BUNKR_HOST_RE.test(host)) return 'bunkr';
  if (VIDOY_EMBED_HOST_RE.test(host)) {
    const segments = parsed.pathname.split('/').filter(Boolean);
    if (
      segments.length >= 2 &&
      ['e', 'd', 'f'].includes(segments[segments.length - 2].toLowerCase()) &&
      segments[segments.length - 1]
    ) {
      return 'vidoy';
    }
  }
  if (SLICEDRIVE_HOST_RE.test(host) && parsed.hash.replace(/^#\/?/, '').trim()) {
    return 'slicedrive';
  }
  if (UCDRIVE_HOSTS.has(host)) {
    const segments = parsed.pathname.split('/').filter(Boolean);
    if (
      segments.length === 2 &&
      segments[0].toLowerCase() === 's' &&
      /^[0-9a-z]{4,64}$/i.test(segments[1])
    ) {
      return 'ucdrive';
    }
  }
  if (VIRTUAVIXEN_HOSTS.has(host)) {
    const segments = parsed.pathname.split('/').filter(Boolean);
    if (segments.length > 0) {
      const first = segments[0].toLowerCase();
      if (!VIRTUAVIXEN_EXCLUDED_SEGMENTS.has(first)) {
        if (first === 'model') {
          const isModelRoot = segments.length === 2 && Boolean(segments[1]);
          const isModelPage =
            segments.length === 4 &&
            Boolean(segments[1]) &&
            segments[2].toLowerCase() === 'page' &&
            /^[1-9]\d*$/.test(segments[3]);
          if (isModelRoot || isModelPage) {
            return 'virtuavixen';
          }
        } else if (segments.length === 1) {
          return 'virtuavixen';
        }
      }
    }
  }
  return 'direct';
}

export function providerDisplayLabel(provider: ResolvedProvider): string {
  switch (provider) {
    case 'getlink':
      return 'GetLink (tautan perantara)';
    case 'vidoy':
      return 'Vidoy / Embed Video (Resolver)';
    case 'slicedrive':
      return 'SliceDrive (Resolver)';
    case 'ucdrive':
      return 'UC Drive (Resolver)';
    case 'virtuavixen':
      return 'VirtuaVixen';
    case 'bunkr':
      return 'Bunkr (Aria2 Links)';
    case 'pikpak':
      return 'PikPak Share';
    case 'terabox':
      return 'TeraBox Share';
    case 'yandex':
      return 'Yandex Disk Share';
    case 'direct':
      return 'Direct URL (Aria2 Links)';
  }
}

type QuickDownloadBridge = {
  onOpen?: () => void;
  onClose?: () => void;
};

let bridge: QuickDownloadBridge = {};

export function registerQuickDownloadBridge(next: QuickDownloadBridge) {
  bridge = next;
}

class QuickDownloadStore {
  isOpen = $state(false);
  initialUrl = $state('');
  initialProvider = $state<QuickDownloadProvider>('auto');
  autoInspect = $state(false);
  requestSeq = $state(0);
  onQueued: ((result: QuickDownloadResult) => void) | undefined = undefined;

  open(options: QuickDownloadOpenOptions = {}, internal = false) {
    this.initialUrl = String(options.url || '').trim();
    this.initialProvider = options.provider || 'auto';
    this.autoInspect = Boolean(options.autoInspect);
    this.onQueued = options.onQueued;
    this.requestSeq += 1;
    this.isOpen = true;
    if (!internal) {
      bridge.onOpen?.();
    }
  }

  close(internal = false) {
    const wasOpen = this.isOpen;
    this.isOpen = false;
    this.autoInspect = false;
    this.onQueued = undefined;
    if (!internal && wasOpen) {
      bridge.onClose?.();
    }
  }
}

export const quickDownload = new QuickDownloadStore();
