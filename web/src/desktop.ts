// Desktop shell detection: a Tauri webview is fully offline, so the PWA service-worker
// path is skipped and results are written through the native Save dialog instead.
interface DesktopBridge {
  invoke(cmd: string, args?: Uint8Array | Record<string, unknown>, options?: { headers: Record<string, string> }): Promise<unknown>;
}

const bridge = (): DesktopBridge | undefined =>
  (globalThis as { __TAURI_INTERNALS__?: DesktopBridge }).__TAURI_INTERNALS__;

export const isDesktop = () => !!bridge();

export async function saveDownload(name: string, bytes: Uint8Array): Promise<boolean> {
  const invoke = bridge()?.invoke;
  if (!invoke) throw Error('Desktop bridge unavailable');
  const path = await invoke('save_download', bytes, { headers: { 'x-file-name': name } });
  return typeof path === 'string';
}

/** Fetch a local server URL and write it through the native Save dialog. */
export async function saveRemote(name: string, url: string): Promise<boolean> {
  const response = await fetch(url, { cache: 'no-store' });
  if (!response.ok) throw Error(`HTTP ${response.status}`);
  return saveDownload(name, new Uint8Array(await response.arrayBuffer()));
}

/** Loopback base URL of the bundled login sidecar, or null when it is not available. */
export async function loginServerBase(): Promise<string | null> {
  const invoke = bridge()?.invoke;
  if (!invoke) return null;
  try {
    const result = await invoke('login_server');
    return typeof result === 'string' && result ? result : null;
  } catch {
    return null;
  }
}
