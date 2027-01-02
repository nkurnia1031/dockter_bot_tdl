import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';

const mockApi = vi.hoisted(() => vi.fn());
vi.mock('$lib/api', () => ({ api: mockApi }));

import OciMonitorPage from './OciMonitorPage.svelte';

describe('OciMonitorPage', () => {
  beforeEach(() => {
    mockApi.mockReset();
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  it('shows unavailable empty state when report is not present', async () => {
    mockApi.mockResolvedValue({ available: false });
    render(OciMonitorPage);

    expect(await screen.findByText('Laporan OCI Auto-Provision belum tersedia')).toBeTruthy();
    expect(mockApi).toHaveBeenCalledWith('/runtime/oci-autotera');
  });

  it('renders independent worker-2-12 and worker-4-24 cards, one succeeded while the other keeps running, and filters attempts', async () => {
    mockApi.mockResolvedValue({
      available: true,
      status: 'CAPACITY_FULL',
      active: true,
      display_name: 'worker-2-12 & worker-4-24',
      shape: 'VM.Standard.A1.Flex',
      image: 'Canonical Ubuntu 24.04 aarch64',
      boot_volume_size_in_gbs: 50,
      targets: ['worker-2-12', 'worker-4-24'],
      current_target: 'worker-4-24',
      next_target: 'worker-4-24',
      attempts_by_target: { 'worker-2-12': 3, 'worker-4-24': 4 },
      target_states: {
        'worker-2-12': {
          name: 'worker-2-12',
          label: '2C/12G',
          ocpus: 2,
          memory_in_gbs: 12,
          boot_volume_size_in_gbs: 50,
          image: 'Canonical Ubuntu 24.04 aarch64',
          status: 'SUCCEEDED',
          active: false,
          attempts: 3,
          capacity_full_count: 2,
          rate_limited_count: 0,
          error_count: 0,
          last_note: 'Instance worker-2-12 berhasil dibuat! Target ini berhenti otomatis.',
          instance: {
            id: 'ocid1.instance.oc1.ap-osaka-1.worker212',
            display_name: 'worker-2-12',
            state: 'RUNNING',
            ocpus: 2,
            memory_in_gbs: 12,
            public_ip: '129.225.21.12',
            time_created: '2026-12-31T17:10:00+00:00',
          },
        },
        'worker-4-24': {
          name: 'worker-4-24',
          label: '4C/24G',
          ocpus: 4,
          memory_in_gbs: 24,
          boot_volume_size_in_gbs: 50,
          image: 'Canonical Ubuntu 24.04 aarch64',
          status: 'CAPACITY_FULL',
          active: true,
          attempts: 4,
          capacity_full_count: 4,
          rate_limited_count: 0,
          error_count: 0,
          last_note: 'OutOfHostCapacity di AP-OSAKA-1-AD-1',
          instance: null,
        },
      },
      region: 'ap-osaka-1',
      availability_domain: 'AP-OSAKA-1-AD-1',
      sleep_seconds: 90,
      started_at: '2026-12-31T15:56:03+00:00',
      updated_at: '2026-12-31T17:12:00+00:00',
      next_attempt_at: '2026-12-31T17:13:30+00:00',
      total_attempts: 7,
      capacity_full_count: 6,
      rate_limited_count: 0,
      error_count: 0,
      last_note: '[worker-4-24] OutOfHostCapacity di AP-OSAKA-1-AD-1',
      last_error: '',
      recent_attempts: [
        { attempt: 7, time: '2026-12-31T17:12:00+00:00', duration_s: 4, target: 'worker-4-24', spec_label: '4C/24G', ocpus: 4, memory_in_gbs: 24, status: 'CAPACITY_FULL', note: 'OutOfHostCapacity' },
        { attempt: 6, time: '2026-12-31T17:10:00+00:00', duration_s: 28, target: 'worker-2-12', spec_label: '2C/12G', ocpus: 2, memory_in_gbs: 12, status: 'SUCCEEDED', note: 'Instance worker-2-12 berhasil dibuat!' },
      ],
    });

    render(OciMonitorPage);

    expect(await screen.findByText('worker-2-12 ↔ worker-4-24')).toBeTruthy();
    expect(screen.getByText('2C/12G · BERHENTI')).toBeTruthy();
    expect(screen.getByText('4C/24G · AKTIF BERJALAN')).toBeTruthy();
    expect(screen.getByText('129.225.21.12')).toBeTruthy();
    expect(screen.getByText('ocid1.instance.oc1.ap-osaka-1.worker212')).toBeTruthy();
    expect(screen.getByText('worker-2-12: 3x · worker-4-24: 4x')).toBeTruthy();
    expect(screen.getByText('#7')).toBeTruthy();
    expect(screen.getByText('#6')).toBeTruthy();

    await fireEvent.click(screen.getByRole('button', { name: 'worker-4-24' }));
    expect(screen.getByText('#7')).toBeTruthy();
    expect(screen.queryByText('#6')).toBeNull();

    await fireEvent.click(screen.getByRole('button', { name: 'worker-2-12' }));
    expect(screen.getByText('#6')).toBeTruthy();
    expect(screen.queryByText('#7')).toBeNull();
  });

  it('stops polling once all targets are inactive', async () => {
    vi.useFakeTimers();
    mockApi.mockResolvedValue({
      available: true,
      status: 'SUCCEEDED',
      active: false,
      display_name: 'worker-2-12 & worker-4-24',
      targets: ['worker-2-12', 'worker-4-24'],
      total_attempts: 9,
      capacity_full_count: 7,
      rate_limited_count: 0,
      error_count: 0,
      updated_at: '2026-12-31T17:20:00+00:00',
      instance: {
        id: 'ocid1.instance.oc1.ap-osaka-1.created',
        display_name: 'worker-2-12',
        state: 'RUNNING',
        public_ip: '129.225.99.88',
      },
      recent_attempts: [],
    });

    render(OciMonitorPage);

    const autoteraCalls = () => mockApi.mock.calls.filter(([path]) => path === '/runtime/oci-autotera').length;
    const costCalls = () => mockApi.mock.calls.filter(([path]) => path === '/runtime/oci-cost').length;
    expect(await screen.findByText('129.225.99.88')).toBeTruthy();
    expect(autoteraCalls()).toBe(1);
    expect(costCalls()).toBe(1);

    await vi.advanceTimersByTimeAsync(45_000);
    expect(autoteraCalls()).toBe(1);
    expect(costCalls()).toBe(1);
  });

  it('polls every 15s while active and visible, pauses when hidden, and keeps last report on transient error', async () => {
    vi.useFakeTimers();
    let hidden = false;
    vi.spyOn(document, 'hidden', 'get').mockImplementation(() => hidden);
    const activeReport = {
      available: true,
      status: 'TRANSIENT_ERROR',
      active: true,
      display_name: 'worker-2-12 & worker-4-24',
      targets: ['worker-2-12', 'worker-4-24'],
      current_target: 'worker-2-12',
      next_target: 'worker-4-24',
      total_attempts: 2,
      capacity_full_count: 1,
      rate_limited_count: 0,
      error_count: 1,
      last_error: 'ServiceUnavailable 503',
      recent_attempts: [],
    };
    mockApi.mockImplementation(async (path: string) =>
      path === '/runtime/oci-cost' ? { available: false } : activeReport
    );
    const autoteraCalls = () => mockApi.mock.calls.filter(([path]) => path === '/runtime/oci-autotera').length;
    const costCalls = () => mockApi.mock.calls.filter(([path]) => path === '/runtime/oci-cost').length;

    render(OciMonitorPage);
    await vi.waitFor(() => expect(screen.getByText('Lihat detail error terakhir')).toBeTruthy());
    expect(autoteraCalls()).toBe(1);
    expect(costCalls()).toBe(1);
    expect(screen.getByText('ServiceUnavailable 503')).toBeTruthy();

    await vi.advanceTimersByTimeAsync(15_000);
    await vi.waitFor(() => expect(autoteraCalls()).toBe(2));
    // Auto-refresh must not unnecessarily re-poll /runtime/oci-cost every 15s.
    expect(costCalls()).toBe(1);

    hidden = true;
    document.dispatchEvent(new Event('visibilitychange'));
    await vi.advanceTimersByTimeAsync(30_000);
    expect(autoteraCalls()).toBe(2);

    hidden = false;
    document.dispatchEvent(new Event('visibilitychange'));
    mockApi.mockImplementationOnce(async () => { throw new Error('temporary glitch'); });
    await vi.advanceTimersByTimeAsync(15_000);
    await vi.waitFor(() => expect(screen.getByText(/Gagal memuat laporan OCI Auto-Provision/)).toBeTruthy());
    expect(autoteraCalls()).toBe(3);
    expect(screen.getByText('worker-2-12 ↔ worker-4-24')).toBeTruthy();
  });

  it('shows error alert when backend request fails', async () => {
    mockApi.mockRejectedValue(new Error('backend down'));
    render(OciMonitorPage);

    expect(await screen.findByText(/Gagal memuat laporan OCI Auto-Provision/)).toBeTruthy();
    expect(await screen.findByText(/Gagal memuat data biaya harian OCI/)).toBeTruthy();

    mockApi.mockImplementation(async () => ({ available: false }));
    await fireEvent.click(screen.getByRole('button', { name: 'Muat ulang laporan OCI' }));
    await waitFor(() => expect(screen.getByText('Laporan OCI Auto-Provision belum tersedia')).toBeTruthy());
    await waitFor(() => expect(screen.getByText(/Laporan biaya OCI belum tersedia/)).toBeTruthy());
  });
});
