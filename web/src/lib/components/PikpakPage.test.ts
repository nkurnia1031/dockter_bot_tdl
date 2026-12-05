import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const { apiMock, postMock } = vi.hoisted(() => ({ apiMock: vi.fn(), postMock: vi.fn() }));
vi.mock('$lib/api', () => ({ api: apiMock, post: postMock }));

import PikpakPage from './PikpakPage.svelte';

const account = {
  id: 'pp-user-1',
  label: 'Utama',
  status: 'valid',
  scope: ['files:read'],
  expires_at: 1900000000,
  user_type: 3,
  quota: { limit: '1000', usage: '10' },
  link_check: { ok: true, reason: '' },
};

describe('PikpakPage', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    apiMock.mockResolvedValue({ items: [{ ...account, link_check: undefined }] });
  });
  afterEach(() => cleanup());

  it('lists saved accounts without any token field', async () => {
    render(PikpakPage);
    expect(await screen.findByText('Utama')).toBeTruthy();
    expect(screen.getByText('pp-user-1')).toBeTruthy();
    expect(apiMock).toHaveBeenCalledWith('/pikpak/accounts');
  });

  it('submits token and label, shows validation result and clears the token', async () => {
    postMock.mockResolvedValue({ item: { ...account, id: 'pp-user-2', label: 'Kedua' } });
    render(PikpakPage);
    await screen.findByText('Utama');
    const token = screen.getByLabelText('Token pribadi PikPak') as HTMLTextAreaElement;
    await fireEvent.input(token, { target: { value: 'secret.jwt.value' } });
    await fireEvent.input(screen.getByLabelText('Label'), { target: { value: 'Kedua' } });
    await fireEvent.click(screen.getByRole('button', { name: /Simpan & validasi/ }));
    await waitFor(() => expect(postMock).toHaveBeenCalledWith('/pikpak/accounts', { token: 'secret.jwt.value', label: 'Kedua' }));
    expect(await screen.findByText(/Link unduh berhasil dibuat/)).toBeTruthy();
    expect(token.value).toBe('');
    expect(document.body.textContent).not.toContain('secret.jwt.value');
  });

  it('shows the API error message (e.g. captcha block) without keeping the token', async () => {
    postMock.mockRejectedValue(Object.assign(new Error('PikPak meminta verifikasi captcha'), { code: 'PIKPAK_CAPTCHA_REQUIRED' }));
    render(PikpakPage);
    await screen.findByText('Utama');
    await fireEvent.input(screen.getByLabelText('Token pribadi PikPak'), { target: { value: 'a.b.c' } });
    await fireEvent.input(screen.getByLabelText('Label'), { target: { value: 'X' } });
    await fireEvent.click(screen.getByRole('button', { name: /Simpan & validasi/ }));
    expect((await screen.findByRole('alert')).textContent).toContain('captcha');
  });

  it('flags accounts that need a new token', async () => {
    apiMock.mockResolvedValue({ items: [{ ...account, status: 'needs_new_token' }] });
    render(PikpakPage);
    expect(await screen.findByText('Perlu token baru')).toBeTruthy();
  });
});
