import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const apiMock = vi.fn();
const putMock = vi.fn();
const removeMock = vi.fn();

vi.mock('$lib/api', () => ({
  api: (...args: unknown[]) => apiMock(...args),
  put: (...args: unknown[]) => putMock(...args),
  remove: (...args: unknown[]) => removeMock(...args),
}));

import TeraBoxSessionManager from './TeraBoxSessionManager.svelte';

describe('TeraBoxSessionManager', () => {
  afterEach(cleanup);

  beforeEach(() => {
    vi.clearAllMocks();
    apiMock.mockResolvedValue({ configured: false, needs_replacement: false });
    putMock.mockResolvedValue({ configured: true, needs_replacement: false });
    removeMock.mockResolvedValue({ configured: false, needs_replacement: false });
  });

  it('saves a cookie, clears the input, and shows only non-secret status', async () => {
    render(TeraBoxSessionManager);
    await screen.findByText('Belum diatur');
    const secret = 'ndus=private-session-value-123456789';
    const input = screen.getByLabelText('Cookie NDUS TeraBox');
    expect((input as HTMLInputElement).type).toBe('password');
    await fireEvent.input(input, { target: { value: secret } });
    await fireEvent.click(screen.getByRole('button', { name: 'Simpan sesi' }));

    await waitFor(() => expect(putMock).toHaveBeenCalledWith('/pikpak/terabox/session', { cookie: secret }));
    await screen.findByText('Tersimpan');
    expect((input as HTMLInputElement).value).toBe('');
    expect(screen.queryByText(secret)).toBeNull();
  });

  it('replaces an expired session and lets the operator remove it', async () => {
    apiMock.mockResolvedValue({ configured: true, needs_replacement: true });
    render(TeraBoxSessionManager);
    await screen.findByText('Perlu diganti');
    expect(screen.getByRole('button', { name: 'Ganti sesi' })).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', { name: /Hapus/ }));
    await waitFor(() => expect(removeMock).toHaveBeenCalledWith('/pikpak/terabox/session'));
    await screen.findByText('Belum diatur');
  });

  it('marks a saved session for replacement when a share request rejects it', async () => {
    apiMock.mockResolvedValue({ configured: true, needs_replacement: false });
    render(TeraBoxSessionManager);
    await screen.findByText('Tersimpan');
    window.dispatchEvent(new Event('tme3:terabox-session-invalid'));
    await screen.findByText('Perlu diganti');
  });
});
