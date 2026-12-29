// Desktop shell detection: a Tauri webview is fully offline, so the PWA service-worker
// path is skipped and results are written through the native Save dialog instead.
interface DesktopBridge {
  invoke(cmd: string, args?: Uint8Array, options?: { headers: Record<string, string> }): Promise<unknown>;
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
