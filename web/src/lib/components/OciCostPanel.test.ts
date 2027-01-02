import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';

const mockApi = vi.hoisted(() => vi.fn());
vi.mock('$lib/api', () => ({ api: mockApi }));

import OciCostPanel from './OciCostPanel.svelte';

const SAMPLE_REPORT = {
  available: true,
  currency: 'SGD',
  display_currency: 'IDR',
  exchange_rate: { from: 'SGD', to: 'IDR', rate: 14170, source: 'open.er-api.com' },
  region: 'ap-osaka-1',
  updated_at: '2027-01-02T13:05:00Z',
  latest_usage_date: '2027-01-02',
  available_months: ['2027-01', '2026-12'],
  months: {
    '2027-01': {
      month: '2027-01',
      days_in_month: 31,
      days_reported: 2,
      latest_date: '2027-01-02',
      total_cost: 0.0135,
      daily: [
        { date: '2027-01-01', total_cost: 0.0135, by_service: { 'Block Storage': 0.0135 } },
        { date: '2027-01-02', total_cost: 0, by_service: {} },
      ],
      services: [
        {
          service: 'Block Storage',
          total_cost: 0.0135,
          total_quantity: 2.53,
          active_days: 1,
          latest_date: '2027-01-01',
          skus: [
            { sku_part_number: 'B91961', sku_name: 'Block Volume - Storage', total_cost: 0.0081, total_quantity: 0.23, latest_date: '2027-01-01' },
            { sku_part_number: 'B91962', sku_name: 'Block Volume - Performance Units', total_cost: 0.0054, total_quantity: 2.3, latest_date: '2027-01-01' },
          ],
        },
        {
          service: 'Compute',
          total_cost: 0,
          total_quantity: 492.13,
          active_days: 1,
          latest_date: '2027-01-01',
          skus: [
            { sku_part_number: 'B93298', sku_name: 'Standard - A1 - Memory', total_cost: 0, total_quantity: 423.88, latest_date: '2027-01-01' },
          ],
        },
      ],
    },
    '2026-12': {
      month: '2026-12',
      days_in_month: 31,
      days_reported: 31,
      latest_date: '2026-12-31',
      total_cost: 0.0857,
      daily: [
        { date: '2026-12-30', total_cost: 0.0461, by_service: { 'Block Storage': 0.0461 } },
        { date: '2026-12-31', total_cost: 0.0396, by_service: { 'Block Storage': 0.0396 } },
      ],
      services: [
        {
          service: 'Block Storage',
          total_cost: 0.0857,
          total_quantity: 16.05,
          active_days: 31,
          latest_date: '2026-12-31',
          skus: [
            { sku_part_number: 'B91961', sku_name: 'Block Volume - Storage', total_cost: 0.0514, total_quantity: 1.46, latest_date: '2026-12-31' },
          ],
        },
      ],
    },
  },
};

describe('OciCostPanel', () => {
  beforeEach(() => {
    mockApi.mockReset();
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it('shows unavailable state when cost report is missing', async () => {
    mockApi.mockResolvedValue({ available: false });
    render(OciCostPanel);

    expect(await screen.findByText(/Laporan biaya OCI belum tersedia/i)).toBeTruthy();
    expect(mockApi).toHaveBeenCalledWith('/runtime/oci-cost');
  });

  it('renders monthly daily chart, switches months, and toggles free services', async () => {
    mockApi.mockResolvedValue(SAMPLE_REPORT);
    render(OciCostPanel);

    expect(await screen.findByText('Block Volume - Storage')).toBeTruthy();
    expect(screen.getByText(/1 SGD = Rp 14\.170/)).toBeTruthy();
    expect(screen.getByText('1 / 2')).toBeTruthy();
    expect(screen.queryByText('Standard - A1 - Memory')).toBeNull();

    // Toggle free services on
    const toggle = screen.getByLabelText(/Tampilkan 1 layanan gratis/i);
    await fireEvent.click(toggle);
    expect(await screen.findByText('Standard - A1 - Memory')).toBeTruthy();

    // Hover a day bar shows tooltip breakdown
    const dayBar = screen.getByLabelText(/2027-01-01/i);
    await fireEvent.mouseEnter(dayBar);
    await waitFor(() => {
      expect(screen.getByText(/Total:/)).toBeTruthy();
    });

    // Switch to 2026-12
    const select = screen.getByLabelText('Pilih bulan biaya OCI');
    await fireEvent.change(select, { target: { value: '2026-12' } });
    expect(await screen.findByText(/Tanggal 2026-12-30/)).toBeTruthy();
  });

  it('renders error alert and reloads when refreshTick increments', async () => {
    mockApi.mockRejectedValueOnce(new Error('boom'));
    const { rerender } = render(OciCostPanel, { props: { refreshTick: 0 } });
    expect(await screen.findByText(/Gagal memuat data biaya harian OCI/)).toBeTruthy();

    mockApi.mockResolvedValueOnce(SAMPLE_REPORT);
    await rerender({ refreshTick: 1 });
    expect(await screen.findByText('Block Volume - Storage')).toBeTruthy();
    expect(mockApi).toHaveBeenCalledTimes(2);
  });
});
