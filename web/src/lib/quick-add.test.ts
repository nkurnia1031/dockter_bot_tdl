import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  defaultQuickAddTab,
  detectSafelinkEncryptedInput,
  getAvailableQuickAddTabs,
  quickAdd,
} from './quick-add.svelte';
import { quickDownload } from './quick-download.svelte';

describe('quick-add store & Safelink detector (#252, #253)', () => {
  beforeEach(() => {
    quickAdd.reset();
    quickDownload.close();
  });

  afterEach(() => {
    quickAdd.reset();
    quickDownload.close();
  });

  it('detects Safelink ?o= URLs, fragment ?o= URLs, and hex ciphertexts while ignoring plain URLs', () => {
    const hex = 'a77894319ebfd94509a5db3c280d9aee30d8f20e48773993e3a07eda5632fcf4';
    expect(detectSafelinkEncryptedInput(`https://safelink.example/?o=${hex}`)).toEqual({
      kind: 'url_param',
      raw: `https://safelink.example/?o=${hex}`,
    });
    expect(detectSafelinkEncryptedInput(`https://safelink.example/#/go?o=${hex}`)).toEqual({
      kind: 'url_param',
      raw: `https://safelink.example/#/go?o=${hex}`,
    });
    expect(detectSafelinkEncryptedInput(hex)).toEqual({
      kind: 'hex',
      raw: hex,
    });
    expect(detectSafelinkEncryptedInput('https://1024terabox.com/s/1demoShare')).toBeNull();
    expect(detectSafelinkEncryptedInput('abcd1234')).toBeNull(); // too short
    expect(detectSafelinkEncryptedInput(`${hex}a`)).toBeNull(); // odd hex length
  });

  it('filters tabs for Gateway Full vs Gateway Lite (ADR 0005)', () => {
    const fullTabs = getAvailableQuickAddTabs(false);
    const liteTabs = getAvailableQuickAddTabs(true);

    expect(fullTabs).toHaveLength(11);
    expect(fullTabs.some((t) => t.id === 'web_recorder')).toBe(true);
    expect(defaultQuickAddTab(false)).toBe('url');

    expect(liteTabs.some((t) => t.id === 'url')).toBe(false);
    expect(liteTabs.some((t) => t.id === 'web_recorder')).toBe(true);
    expect(liteTabs.some((t) => t.id === 'export')).toBe(true);
    expect(liteTabs.some((t) => t.id === 'storage')).toBe(true);
    expect(defaultQuickAddTab(true)).toBe('export');
  });

  it('keeps quickDownload.open backward-compatible by opening quickAdd on the url tab', () => {
    quickDownload.open({
      url: 'https://1024terabox.com/s/1demoShare',
      provider: 'terabox',
      autoInspect: true,
    });

    expect(quickDownload.isOpen).toBe(true);
    expect(quickDownload.initialUrl).toBe('https://1024terabox.com/s/1demoShare');
    expect(quickAdd.isOpen).toBe(true);
    expect(quickAdd.activeTab).toBe('url');

    quickAdd.close();
    expect(quickAdd.isOpen).toBe(false);
    expect(quickDownload.isOpen).toBe(false);
  });

  it('closes modal, sets global toast, and dispatches refresh event on notifySubmitted', () => {
    const listener = vi.fn();
    window.addEventListener('tme3:jobs-changed', listener);
    try {
      quickAdd.open({ tab: 'tts' });
      expect(quickAdd.isOpen).toBe(true);
      quickAdd.notifySubmitted('Job TTS masuk antrean.');
      expect(quickAdd.isOpen).toBe(false);
      expect(quickAdd.toast?.message).toBe('Job TTS masuk antrean.');
      expect(listener).toHaveBeenCalledTimes(1);
    } finally {
      window.removeEventListener('tme3:jobs-changed', listener);
    }
  });
});
