export type OciAutoteraAttempt = {
  attempt: number;
  time: string;
  duration_s?: number;
  target?: string;
  spec_label?: string;
  ocpus?: number;
  memory_in_gbs?: number;
  status: string;
  note?: string;
};

export type OciAutoteraInstance = {
  id?: string;
  display_name?: string;
  state?: string;
  shape?: string;
  ocpus?: number;
  memory_in_gbs?: number;
  boot_volume_size_in_gbs?: number;
  image?: string;
  public_ip?: string;
  time_created?: string;
};

export type OciAutoteraTargetState = {
  name: string;
  label?: string;
  ocpus?: number;
  memory_in_gbs?: number;
  boot_volume_size_in_gbs?: number;
  image?: string;
  status?: string;
  active?: boolean;
  attempts?: number;
  capacity_full_count?: number;
  rate_limited_count?: number;
  error_count?: number;
  last_attempt_at?: string | null;
  last_note?: string;
  last_error?: string;
  instance?: OciAutoteraInstance | null;
};

export type OciAutoteraReport = {
  available: boolean;
  status?: string;
  active?: boolean;
  display_name?: string;
  shape?: string;
  image?: string;
  boot_volume_size_in_gbs?: number;
  ocpus?: number;
  memory_in_gbs?: number;
  targets?: string[];
  current_target?: string | null;
  next_target?: string | null;
  attempts_by_target?: Record<string, number>;
  target_states?: Record<string, OciAutoteraTargetState>;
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

export function ociStatusMeta(status?: string): { label: string; cls: string } {
  return ociStatusMap[status || ''] || { label: status || 'Tidak diketahui', cls: 'status-warning' };
}

export function formatOciTime(value?: string | null): string {
  if (!value) return '—';
  const date = new Date(value);
  return Number.isNaN(date.valueOf())
    ? value
    : date.toLocaleString('id-ID', { dateStyle: 'short', timeStyle: 'medium' });
}

export function ociAttemptTarget(item: OciAutoteraAttempt): string {
  if (item.target) return item.target;
  if (item.ocpus && item.memory_in_gbs) return `${item.ocpus}C/${item.memory_in_gbs}G`;
  return '—';
}
