// Small things remembered in this browser (filters per game, folded panels, theme).
import { useCallback, useEffect, useRef, useState } from 'react';

export function storeGet<T = unknown>(key: string): T | null {
  try { const raw = localStorage.getItem(key); return raw == null ? null : (JSON.parse(raw) as T); } catch { return null; }
}
export function storeSet(key: string, value: unknown): void {
  try { localStorage.setItem(key, JSON.stringify(value)); } catch { /* storage unavailable */ }
}
export function storeRemove(key: string): void {
  try { localStorage.removeItem(key); } catch { /* storage unavailable */ }
}

/**
 * For this browser session only: a cookie with no expiry, shared by the browser's tabs and gone when the
 * browser closes. Only small flags; the value never leaves this site's pages (Path=/, SameSite=Strict).
 */
export function storeGetSession(key: string): string | null {
  try {
    const found = document.cookie.split('; ').find((part) => part.startsWith(`${encodeURIComponent(key)}=`));
    return found ? decodeURIComponent(found.slice(found.indexOf('=') + 1)) : null;
  } catch { return null; }
}
export function storeSetSession(key: string, value: string): void {
  try { document.cookie = `${encodeURIComponent(key)}=${encodeURIComponent(value)}; Path=/; SameSite=Strict`; } catch { /* cookies unavailable */ }
}

/** useState backed by localStorage (JSON). */
export function useStored<T>(key: string, initial: T): [T, (value: T | ((previous: T) => T)) => void] {
  const [value, setValue] = useState<T>(() => { const saved = storeGet<T>(key); return saved == null ? initial : saved; });
  const set = useCallback((next: T | ((previous: T) => T)) => {
    setValue((previous) => { const resolved = typeof next === 'function' ? (next as (p: T) => T)(previous) : next; storeSet(key, resolved); return resolved; });
  }, [key]);
  return [value, set];
}

/** Downloads rows as a CSV file. */
export function downloadCSV(name: string, rows: Array<Array<string | number | null | undefined>>): void {
  const csv = rows.map((row) => row.map((cell) => (/[",\n]/.test(String(cell ?? '')) ? `"${String(cell).replace(/"/g, '""')}"` : String(cell ?? ''))).join(',')).join('\n');
  const url = URL.createObjectURL(new Blob([csv], { type: 'text/csv' }));
  const anchor = Object.assign(document.createElement('a'), { href: url, download: name });
  document.body.append(anchor); anchor.click(); anchor.remove();
  setTimeout(() => URL.revokeObjectURL(url), 60000);
}

/** Copies text, telling the caller whether the browser allowed it. */
export async function copyText(text: string): Promise<boolean> {
  try { await navigator.clipboard.writeText(text); return true; } catch { /* HTTP previews need the selection-based fallback. */ }
  const active = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  const field = document.createElement('textarea');
  field.value = text;
  field.readOnly = true;
  field.className = 'clipboard-fallback';
  // Keep the temporary selection inside an open modal's focus trap.
  (active?.closest('[role="dialog"]') ?? document.body).appendChild(field);
  try {
    field.select();
    return document.execCommand('copy');
  } catch { return false; }
  finally {
    field.remove();
    active?.focus({ preventScroll: true });
  }
}

const PUSHED = 'avn-store-pushed';

/** Writes a remembered value on behalf of another part of the app (NutBot) and tells the page that owns it, which may already be open. */
export function storePush(key: string, value: unknown): void {
  storeSet(key, value);
  window.dispatchEvent(new CustomEvent(PUSHED, { detail: key }));
}

/** Runs `reload` when `key` is written with storePush. */
export function useStorePushed(key: string, reload: () => void): void {
  const latest = useRef(reload);
  latest.current = reload;
  useEffect(() => {
    const listener = (event: Event) => { if ((event as CustomEvent<string>).detail === key) latest.current(); };
    window.addEventListener(PUSHED, listener);
    return () => window.removeEventListener(PUSHED, listener);
  }, [key]);
}
