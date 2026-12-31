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
    vi.useRealTimers();
  });

  it('shows unavailable empty state when report is not present', async () => {
    mockApi.mockResolvedValue({ available: false });
    render(OciMonitorPage);

    expect(await screen.findByText('Laporan OCI Auto-Provision belum tersedia')).toBeTruthy();
    expect(mockApi).toHaveBeenCalledWith('/runtime/oci-autotera');
  });

  it('renders alternating 2C/12G and 4C/24G progress and filters attempts by target', async () => {
    mockApi.mockResolvedValue({
      available: true,
      status: 'CAPACITY_FULL',
      active: true,
      display_name: 'instance-20261230-1937',
      shape: 'VM.Standard.A1.Flex',
      ocpus: 2,
      memory_in_gbs: 12,
      targets: ['2C/12G', '4C/24G'],
      current_target: '2C/12G',
      next_target: '4C/24G',
      attempts_by_target: { '2C/12G': 3, '4C/24G': 2 },
      region: 'ap-osaka-1',
      availability_domain: 'AP-OSAKA-1-AD-1',
      sleep_seconds: 90,
      started_at: '2026-12-31T15:56:03+00:00',
      updated_at: '2026-12-31T17:05:00+00:00',
      next_attempt_at: '2026-12-31T17:06:30+00:00',
      total_attempts: 5,
      capacity_full_count: 5,
      rate_limited_count: 0,
      error_count: 0,
      last_note: '[2C/12G] OutOfHostCapacity di AP-OSAKA-1-AD-1',
      last_error: '',
      instance: null,
      recent_attempts: [
        { attempt: 5, time: '2026-12-31T17:05:00+00:00', duration_s: 4, target: '2C/12G', ocpus: 2, memory_in_gbs: 12, status: 'CAPACITY_FULL', note: 'OutOfHostCapacity' },
        { attempt: 4, time: '2026-12-31T17:03:20+00:00', duration_s: 5, target: '4C/24G', ocpus: 4, memory_in_gbs: 24, status: 'CAPACITY_FULL', note: 'OutOfHostCapacity' },
      ],
    });

    render(OciMonitorPage);

    expect(await screen.findByText('2C/12G ↔ 4C/24G')).toBeTruthy();
    expect(screen.getByText('Menunggu kapasitas')).toBeTruthy();
    expect(screen.getByText('5x')).toBeTruthy();
    expect(screen.getByText('2C/12G: 3x · 4C/24G: 2x')).toBeTruthy();
    expect(screen.getByText('#5')).toBeTruthy();
    expect(screen.getByText('#4')).toBeTruthy();

    await fireEvent.click(screen.getByRole('button', { name: '4C/24G' }));
    expect(screen.queryByText('#5')).toBeNull();
    expect(screen.getByText('#4')).toBeTruthy();

    await fireEvent.click(screen.getByRole('button', { name: '2C/12G' }));
    expect(screen.getByText('#5')).toBeTruthy();
    expect(screen.queryByText('#4')).toBeNull();
  });

  it('renders created instance details and stops polling once runner is inactive', async () => {
    vi.useFakeTimers();
    mockApi.mockResolvedValue({
      available: true,
      status: 'SUCCEEDED',
      active: false,
      display_name: 'instance-20261230-1937',
      shape: 'VM.Standard.A1.Flex',
      ocpus: 2,
      memory_in_gbs: 12,
      targets: ['2C/12G', '4C/24G'],
      current_target: '2C/12G',
      next_target: null,
      total_attempts: 9,
      capacity_full_count: 8,
      rate_limited_count: 0,
      error_count: 0,
      updated_at: '2026-12-31T17:10:00+00:00',
      instance: {
        id: 'ocid1.instance.oc1.ap-osaka-1.created',
        display_name: 'instance-20261230-1937',
        state: 'RUNNING',
        shape: 'VM.Standard.A1.Flex',
        ocpus: 2,
        memory_in_gbs: 12,
        public_ip: '129.225.99.88',
        time_created: '2026-12-31T17:10:00+00:00',
      },
      recent_attempts: [],
    });

    render(OciMonitorPage);

    expect(await screen.findByText('129.225.99.88')).toBeTruthy();
    expect(screen.getByText('ocid1.instance.oc1.ap-osaka-1.created')).toBeTruthy();
    expect(mockApi).toHaveBeenCalledTimes(1);

    await vi.advanceTimersByTimeAsync(45_000);
    expect(mockApi).toHaveBeenCalledTimes(1);
  });

  it('polls every 15s while active and visible, pauses when hidden, and keeps last report on transient error', async () => {
    vi.useFakeTimers();
    let hidden = false;
    Object.defineProperty(document, 'hidden', { configurable: true, get: () => hidden });
    mockApi.mockResolvedValue({
      available: true,
      status: 'TRANSIENT_ERROR',
      active: true,
      display_name: 'instance-20261230-1937',
      targets: ['2C/12G', '4C/24G'],
      current_target: '2C/12G',
      next_target: '4C/24G',
      total_attempts: 2,
      capacity_full_count: 1,
      rate_limited_count: 0,
      error_count: 1,
      last_error: 'ServiceUnavailable 503',
      recent_attempts: [],
    });

    render(OciMonitorPage);
    await vi.waitFor(() => expect(mockApi).toHaveBeenCalledTimes(1));
    expect(screen.getByText('Lihat detail error terakhir')).toBeTruthy();
    expect(screen.getByText('ServiceUnavailable 503')).toBeTruthy();

    await vi.advanceTimersByTimeAsync(15_000);
    await vi.waitFor(() => expect(mockApi).toHaveBeenCalledTimes(2));

    hidden = true;
    document.dispatchEvent(new Event('visibilitychange'));
    await vi.advanceTimersByTimeAsync(30_000);
    expect(mockApi).toHaveBeenCalledTimes(2);

    hidden = false;
    document.dispatchEvent(new Event('visibilitychange'));
    mockApi.mockRejectedValueOnce(new Error('temporary glitch'));
    await vi.advanceTimersByTimeAsync(15_000);
    await vi.waitFor(() => expect(mockApi).toHaveBeenCalledTimes(3));
    expect(screen.getByRole('alert')).toBeTruthy();
    expect(screen.getByText('2C/12G ↔ 4C/24G')).toBeTruthy();
  });

  it('shows error alert when backend request fails', async () => {
    mockApi.mockRejectedValue(new Error('backend down'));
    render(OciMonitorPage);

    expect(await screen.findByRole('alert')).toBeTruthy();
    expect(screen.getByText(/Gagal memuat laporan OCI Auto-Provision/)).toBeTruthy();

    mockApi.mockResolvedValueOnce({ available: false });
    await fireEvent.click(screen.getByRole('button', { name: 'Muat ulang laporan OCI' }));
    await waitFor(() => expect(screen.getByText('Laporan OCI Auto-Provision belum tersedia')).toBeTruthy());
  });
});
