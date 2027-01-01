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

import VirtuaVixenSessionManager from './VirtuaVixenSessionManager.svelte';

describe('VirtuaVixenSessionManager', () => {
  afterEach(cleanup);

  beforeEach(() => {
    vi.clearAllMocks();
    apiMock.mockResolvedValue({ configured: false, needs_replacement: false });
    putMock.mockResolvedValue({ configured: true, needs_replacement: false });
    removeMock.mockResolvedValue({ configured: false, needs_replacement: false });
  });

  it('fetches initial status (Belum diset), saves cookie via PUT, clears input, and updates to Tersimpan', async () => {
    const onchange = vi.fn();
    render(VirtuaVixenSessionManager, { compact: true, onchange });

    await screen.findByText('Belum diset');
    expect(apiMock).toHaveBeenCalledWith('/aria2/links/virtuavixen/session', { quiet: true });

    const secret = 'wordpress_logged_in_abc=secret-token-value';
    const input = screen.getByLabelText('Cookie VirtuaVixen') as HTMLInputElement;
    expect(input.type).toBe('password');
    expect(input.getAttribute('autocomplete')).toBe('off');

    await fireEvent.input(input, { target: { value: `  ${secret}  ` } });
    await fireEvent.click(screen.getByRole('button', { name: 'Simpan' }));

    await waitFor(() =>
      expect(putMock).toHaveBeenCalledWith('/aria2/links/virtuavixen/session', { cookie: secret })
    );
    await screen.findByText('Tersimpan');
    expect(
      screen.getByText('Otomatis dipakai saat preview, unduh, dan retry di semua worker.')
    ).toBeTruthy();
    expect(screen.queryByText(secret)).toBeNull();
    expect(onchange).toHaveBeenLastCalledWith({ configured: true, needs_replacement: false });
  });

  it('renders Tersimpan status with Ganti toggle to replace cookie', async () => {
    apiMock.mockResolvedValue({ configured: true, needs_replacement: false });
    render(VirtuaVixenSessionManager);

    await screen.findByText('Tersimpan');
    expect(screen.queryByLabelText('Cookie VirtuaVixen')).toBeNull();

    await fireEvent.click(screen.getByRole('button', { name: /Ganti/ }));
    const input = (await screen.findByLabelText('Cookie VirtuaVixen')) as HTMLInputElement;
    expect(input.value).toBe('');

    const replacement = 'wordpress_logged_in_new=rotated-cookie';
    await fireEvent.input(input, { target: { value: replacement } });
    await fireEvent.click(screen.getByRole('button', { name: 'Simpan' }));

    await waitFor(() =>
      expect(putMock).toHaveBeenCalledWith('/aria2/links/virtuavixen/session', {
        cookie: replacement,
      })
    );
    await screen.findByText('Tersimpan');
    expect(screen.queryByLabelText('Cookie VirtuaVixen')).toBeNull();
    expect(screen.queryByText(replacement)).toBeNull();
  });

  it('renders Perlu diperbarui with immediate input and allows deleting via DELETE', async () => {
    apiMock.mockResolvedValue({ configured: true, needs_replacement: true });
    render(VirtuaVixenSessionManager);

    await screen.findByText('Perlu diperbarui');
    expect(screen.getByLabelText('Cookie VirtuaVixen')).toBeTruthy();

    await fireEvent.click(screen.getByRole('button', { name: /Hapus/ }));
    await waitFor(() =>
      expect(removeMock).toHaveBeenCalledWith('/aria2/links/virtuavixen/session')
    );
    await screen.findByText('Belum diset');
  });

  it('handles initial GET failure gracefully without breaking the form', async () => {
    apiMock.mockRejectedValue(new Error('Endpoint unavailable'));
    render(VirtuaVixenSessionManager, { compact: true });

    await screen.findByText('Belum diset');
    const input = screen.getByLabelText('Cookie VirtuaVixen') as HTMLInputElement;
    expect(input.disabled).toBe(false);
    // Unconfigured session must not flip to Perlu diperbarui on invalid event
    window.dispatchEvent(new Event('tme3:virtuavixen-session-invalid'));
    expect(screen.queryByText('Perlu diperbarui')).toBeNull();
  });

  it('flips configured session to Perlu diperbarui on invalid event and shows PUT errors', async () => {
    apiMock.mockResolvedValue({ configured: true, needs_replacement: false });
    putMock.mockRejectedValue(new Error('Cookie tidak valid'));
    render(VirtuaVixenSessionManager);

    await screen.findByText('Tersimpan');
    window.dispatchEvent(new Event('tme3:virtuavixen-session-invalid'));
    await screen.findByText('Perlu diperbarui');

    const input = screen.getByLabelText('Cookie VirtuaVixen') as HTMLInputElement;
    await fireEvent.input(input, { target: { value: 'bad-cookie' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Simpan' }));

    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toContain('Cookie tidak valid');
  });
});
