import type { TranslationKey } from './i18n';
import { isDesktop, saveDownload, saveRemote } from './desktop';

export type ServerStatus = {
  ok: boolean;
  mode: string;
  version: string;
  outputDir: string;
  telethonInstalled: boolean;
  configuredApi: {
    source: 'env' | 'dotenv' | 'preset' | 'override' | 'error';
    apiId: number | null;
    hasApiHash: boolean;
    hasDefaultPassword: boolean;
  };
  apiConfigError?: string | null;
};

type SavedSession = {
  name: string;
  size: number;
  modifiedAt: string;
};

type BatchRow = {
  index: number;
  phone: string;
  filename: string;
  state: 'queued' | 'working' | 'saved' | 'exists' | 'failed' | 'cancelled';
  stage?: string;
  detail: string;
  size?: number;
};

type LoginEvent =
  | {
      type: 'start';
      total: number;
      apiId: number;
      apiSource: string;
      outputDir: string;
      items: { index: number; phone: string; filename: string }[];
    }
  | {
      type: 'progress';
      index: number;
      phone: string;
      filename: string;
      stage: string;
      message: string;
    }
  | {
      type: 'item';
      index: number;
      phone: string;
      filename: string;
      status: 'saved' | 'exists' | 'failed';
      size?: number;
      savedPath?: string;
      message?: string;
      error?: string;
    }
  | {
      type: 'cancelled';
      index: number;
      phone: string;
    }
  | {
      type: 'summary';
      total: number;
      succeeded: number;
      failed: number;
      skipped: number;
      cancelled: boolean;
      files: string[];
      existingFiles: string[];
      error?: string;
    };

export type LoginPanelOptions = {
  t: (key: TranslationKey) => string;
  icon: (name: string, size?: number) => string;
  onSendToConverter: (file: File) => void;
  onStateChange: () => void;
  /** Base URL for the local login API (desktop sidecar); empty means same-origin `./api`. */
  apiBase?: () => Promise<string | null>;
};

export type LoginPanelController = {
  isBusy: () => boolean;
  hasInput: () => boolean;
  refreshLanguage: () => void;
  activate: () => void;
  checkBackend: () => Promise<void>;
};

const $ = <T extends HTMLElement = HTMLElement>(id: string) => document.getElementById(id) as T;
const val = (id: string) => $<HTMLInputElement>(id).value.trim();

function formatBytes(size: number): string {
  if (size < 1024) return `${size} B`;
  return `${(size / 1024).toFixed(1)} KB`;
}

function formatTime(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return '';
  return date.toLocaleString(undefined, {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
  });
}

function countAccountLines(text: string): number {
  let count = 0;
  for (const raw of text.split(/\r?\n/)) {
    const line = raw.trim();
    if (line && !line.startsWith('#')) count++;
  }
  return count;
}

export function renderLoginSection(
  translate: (key: TranslationKey) => string,
  icon: (name: string, size?: number) => string,
  t: (key: TranslationKey) => string,
): string {
  return `
  <section id="login-view" hidden>
    <section class="hero">
      <div>
        <div class="eyebrow"><span id="login-eyebrow-dot" class="status-dot" aria-hidden="true"></span>${translate('loginEyebrow')}</div>
        <h1>${translate('loginHeading')}</h1>
        <p>${translate('loginSubheading')}</p>
      </div>
      <div class="login-hero-actions">
        <button id="login-check-backend" class="secondary-button" type="button">${icon('refresh', 16)}${translate('loginRefreshSessions')}</button>
      </div>
    </section>

    <div class="status-row">
      <span id="login-backend-status" role="status" aria-live="polite"><span class="spinner"></span><span id="login-backend-text">${t('loginBackendChecking')}</span></span>
      <span class="privacy-inline">${icon('lock', 14)}${translate('privacy')}</span>
    </div>

    <div id="login-offline-card" class="info-banner" hidden>
      <div class="info-banner-head">
        <span class="info-banner-icon">${icon('terminal', 18)}</span>
        <div>
          <strong>${translate('loginOfflineTitle')}</strong>
          <p>${translate('loginOfflineBody')}</p>
        </div>
      </div>
      <div class="command-box">
        <code>tgconvertor web</code>
        <button id="login-copy-cmd" class="secondary-button compact-button" type="button">${icon('copy', 14)}<span>${t('loginCopyCmd')}</span></button>
      </div>
    </div>

    <div id="login-error" class="error-banner" role="alert" hidden></div>

    <section class="login-grid" aria-label="Phone login">
      <article class="panel">
        <div class="panel-heading">
          <div class="heading-icon">${icon('phone')}</div>
          <div>
            <h2>${translate('loginStep1Title')}</h2>
            <p>${translate('loginStep1Sub')}</p>
          </div>
          <span class="step-number">01</span>
        </div>
        <div class="field-label">
          <label for="login-accounts">${translate('loginAccountsLabel')}</label>
          <span class="inline-tools">
            <span id="login-line-count" class="line-count-pill">${t('loginLineCountZero')}</span>
            <button id="login-import-btn" class="text-button" type="button">${icon('upload', 13)}${translate('loginImportFile')}</button>
            <input id="login-import-file" type="file" accept=".txt,text/plain" class="visually-hidden" aria-label="Import accounts file" />
          </span>
        </div>
        <textarea
          id="login-accounts"
          rows="10"
          spellcheck="false"
          autocomplete="off"
          autocapitalize="off"
          placeholder="+15550000001----https://sms.example.com/api?token=one&#10;+15550000002 | 123123 | https://mytgapi.top/#token&#10;+15550000003 | https://tgapi.susubot.com/index.html?type=107&amp;apikey=key"
        ></textarea>
        <p class="field-hint">${icon('info', 13)} <span>${translate('loginFormatHint')}</span></p>
      </article>

      <article class="panel">
        <div class="panel-heading">
          <div class="heading-icon target">${icon('key')}</div>
          <div>
            <h2>${translate('loginStep2Title')}</h2>
            <p>${translate('loginStep2Sub')}</p>
          </div>
          <span class="step-number">02</span>
        </div>

        <div id="login-defaults-card" class="defaults-card">
          <div class="defaults-title">${translate('loginDefaultSummaryTitle')}</div>
          <div class="defaults-grid">
            <div><span>${translate('loginOutputDirLabel')}</span><strong id="login-default-dir">—</strong></div>
            <div><span>${translate('loginDefaultApiLabel')}</span><strong id="login-default-api">—</strong></div>
            <div><span>${translate('loginDefault2faLabel')}</span><strong id="login-default-2fa">—</strong></div>
          </div>
        </div>

        <label class="field-label" for="login-password">
          ${translate('loginBatchPassword')}
          <span class="optional-tag">${translate('loginBatchPasswordOptional')}</span>
        </label>
        <input id="login-password" type="password" autocomplete="off" placeholder="${t('loginBatchPasswordPlaceholder')}" />

        <div class="two-col-fields">
          <div>
            <label class="field-label" for="login-api-id">${translate('loginApiIdLabel')}</label>
            <input id="login-api-id" type="text" inputmode="numeric" autocomplete="off" placeholder="2040" />
          </div>
          <div>
            <label class="field-label" for="login-api-hash">${translate('loginApiHashLabel')}</label>
            <input id="login-api-hash" type="password" autocomplete="off" placeholder="••••••••••••••••" />
          </div>
        </div>
        <p class="field-hint">${translate('loginApiOverrideHint')}</p>

        <div class="three-col-fields">
          <div>
            <label class="field-label" for="login-api-preset">${translate('loginApiPresetLabel')}</label>
            <select id="login-api-preset">
              <option value="desktop">Desktop (2040)</option>
              <option value="android">Android (6)</option>
              <option value="ios">iOS (8)</option>
              <option value="macos">macOS (2834)</option>
            </select>
          </div>
          <div>
            <label class="field-label" for="login-timeout">${translate('loginTimeoutLabel')}</label>
            <input id="login-timeout" type="number" min="1" max="600" value="180" />
          </div>
          <div>
            <label class="field-label" for="login-interval">${translate('loginIntervalLabel')}</label>
            <input id="login-interval" type="number" min="0.5" max="30" step="0.5" value="3" />
          </div>
        </div>
        <p class="field-hint">${translate('loginApiPresetHint')}</p>
      </article>
    </section>

    <div class="action-bar">
      <button id="login-clear" class="text-button" type="button">${icon('trash', 16)}${translate('loginClearInput')}</button>
      <div class="primary-actions">
        <button id="login-stop" class="secondary-button danger-button" type="button" hidden>${translate('loginStop')}</button>
        <button id="login-start" class="primary-button" type="button" disabled>${translate('loginStart')}${icon('arrow', 18)}</button>
      </div>
    </div>

    <section id="login-progress-panel" class="panel batch-panel" aria-live="polite" hidden>
      <div class="batch-header">
        <div>
          <h2>${translate('loginProgressTitle')}</h2>
          <p id="login-batch-meta"></p>
        </div>
        <button id="login-download-batch-zip" class="primary-button compact-button" type="button" hidden>${icon('download', 15)}${translate('loginDownloadBatchZip')}</button>
      </div>
      <div class="progress-track" aria-hidden="true"><div id="login-progress-bar" class="progress-fill"></div></div>
      <div class="stats-row">
        <div><span>${translate('loginStatTotal')}</span><strong id="stat-total">0</strong></div>
        <div class="stat-saved"><span>${translate('loginStatSaved')}</span><strong id="stat-saved">0</strong></div>
        <div class="stat-exists"><span>${translate('loginStatExists')}</span><strong id="stat-exists">0</strong></div>
        <div class="stat-failed"><span>${translate('loginStatFailed')}</span><strong id="stat-failed">0</strong></div>
      </div>
      <div id="login-rows" class="batch-rows"></div>
    </section>

    <section id="saved-sessions-panel" class="panel saved-panel" hidden>
      <div class="batch-header">
        <div>
          <h2>${translate('loginSavedTitle')} <span id="saved-sessions-count" class="count-badge">0</span></h2>
          <p>${translate('loginSavedSub')}</p>
        </div>
        <div class="saved-actions">
          <button id="saved-refresh" class="secondary-button compact-button" type="button">${icon('refresh', 15)}${translate('loginRefreshSessions')}</button>
          <button id="saved-download-all" class="primary-button compact-button" type="button" disabled>${icon('download', 15)}${translate('loginDownloadAllZip')}</button>
        </div>
      </div>
      <p id="saved-empty" class="empty-state" hidden>${translate('loginNoSavedSessions')}</p>
      <div id="saved-sessions-list" class="saved-list"></div>
    </section>
  </section>`;
}

export function initLoginPanel(options: LoginPanelOptions): LoginPanelController {
  const { t, icon, onSendToConverter, onStateChange } = options;
  let serverStatus: ServerStatus | null = null;
  let backendState: 'checking' | 'ready' | 'offline' = 'checking';
  let running = false;
  let stopping = false;
  let controller: AbortController | null = null;
  let batchRows: BatchRow[] = [];
  let batchSavedFiles: string[] = [];
  let batchMeta: { apiId: number; apiSource: string; outputDir: string } | null = null;
  let savedSessions: SavedSession[] = [];
  let apiBase: string | null = null;
  const api = (path: string) => `${apiBase ?? '.'}${path}`;
  async function resolveApiBase(force = false): Promise<string | null> {
    if (!force && apiBase) return apiBase;
    const resolved = (await options.apiBase?.()) ?? null;
    apiBase = resolved ? resolved.replace(/\/$/, '') : null;
    return apiBase;
  }

  function sourceLabel(source: string): string {
    const map: Record<string, TranslationKey> = {
      env: 'loginSourceEnv',
      dotenv: 'loginSourceDotenv',
      preset: 'loginSourcePreset',
      override: 'loginSourceOverride',
      error: 'loginSourceError',
    };
    return t(map[source] || 'loginSourcePreset');
  }

  function stageLabel(stage?: string): string {
    const map: Record<string, TranslationKey> = {
      connecting: 'loginStatusConnecting',
      sending_code: 'loginStatusSendingCode',
      waiting_code: 'loginStatusWaitingCode',
      signing_in: 'loginStatusSigningIn',
      code_retry: 'loginStatusCodeRetry',
      verifying_2fa: 'loginStatusVerifying2fa',
      saving: 'loginStatusSaving',
    };
    return stage && map[stage] ? t(map[stage]) : t('loginRunning');
  }

  function showError(message: string) {
    $('login-error').textContent = message;
    $('login-error').hidden = !message;
  }

  function updateLineCount() {
    const count = countAccountLines($<HTMLTextAreaElement>('login-accounts').value);
    $('login-line-count').textContent =
      count === 0 ? t('loginLineCountZero') : t('loginLineCount').replace('{count}', String(count));
  }

  function renderBackendStatus() {
    const statusEl = $('login-backend-status');
    const textEl = $('login-backend-text');
    statusEl.classList.remove('is-ready', 'is-error');
    $('login-eyebrow-dot').classList.toggle('is-offline', backendState === 'offline');

    if (backendState === 'checking') {
      textEl.textContent = t('loginBackendChecking');
    } else if (backendState === 'ready' && serverStatus) {
      statusEl.classList.add('is-ready');
      textEl.textContent = t('loginBackendReady');
    } else {
      statusEl.classList.add('is-error');
      textEl.textContent = t('loginBackendOffline');
    }

    $('login-offline-card').hidden = backendState !== 'offline';
    $('saved-sessions-panel').hidden = backendState !== 'ready';

    if (serverStatus) {
      $('login-default-dir').textContent = serverStatus.outputDir;
      const api = serverStatus.configuredApi;
      $('login-default-api').textContent = api.apiId
        ? `${api.apiId} (${sourceLabel(api.source)})`
        : sourceLabel('error');
      $('login-default-2fa').textContent = api.hasDefaultPassword
        ? t('loginConfigured')
        : t('loginNotConfigured');
      $<HTMLInputElement>('login-api-id').placeholder = api.apiId ? String(api.apiId) : '2040';
      if (!serverStatus.telethonInstalled) {
        showError(t('loginTelethonMissing'));
      } else if (serverStatus.apiConfigError) {
        showError(serverStatus.apiConfigError);
      }
    } else {
      $('login-default-dir').textContent = '—';
      $('login-default-api').textContent = '—';
      $('login-default-2fa').textContent = '—';
    }
    updateControls();
  }

  function updateControls() {
    const canStart =
      backendState === 'ready' && !running && Boolean(serverStatus?.telethonInstalled);
    const startBtn = $<HTMLButtonElement>('login-start');
    const stopBtn = $<HTMLButtonElement>('login-stop');
    startBtn.disabled = !canStart;
    startBtn.innerHTML = running
      ? `<span class="spinner"></span>${t('loginRunning')}`
      : `${t('loginStart')}${icon('arrow', 18)}`;
    stopBtn.hidden = !running;
    stopBtn.disabled = stopping;
    stopBtn.textContent = stopping ? t('loginStopping') : t('loginStop');

    $<HTMLInputElement>('login-password').placeholder = t('loginBatchPasswordPlaceholder');

    for (const id of [
      'login-accounts',
      'login-password',
      'login-api-id',
      'login-api-hash',
      'login-api-preset',
      'login-timeout',
      'login-interval',
      'login-import-btn',
      'login-clear',
    ]) {
      const el = $(id) as HTMLInputElement | HTMLButtonElement | HTMLSelectElement;
      if (el) el.disabled = running;
    }
    onStateChange();
  }

  function renderBatch() {
    const panel = $('login-progress-panel');
    if (batchRows.length === 0) {
      panel.hidden = true;
      return;
    }
    panel.hidden = false;
    const total = batchRows.length;
    const saved = batchRows.filter((row) => row.state === 'saved').length;
    const exists = batchRows.filter((row) => row.state === 'exists').length;
    const failed = batchRows.filter((row) => row.state === 'failed').length;
    const completed = batchRows.filter(
      (row) => row.state !== 'queued' && row.state !== 'working',
    ).length;

    $('stat-total').textContent = String(total);
    $('stat-saved').textContent = String(saved);
    $('stat-exists').textContent = String(exists);
    $('stat-failed').textContent = String(failed);
    $('login-progress-bar').style.width = `${Math.round((completed / Math.max(1, total)) * 100)}%`;
    $('login-batch-meta').textContent = batchMeta
      ? `API ID ${batchMeta.apiId} (${sourceLabel(batchMeta.apiSource)}) · ${batchMeta.outputDir}`
      : '';
    $('login-download-batch-zip').hidden = batchSavedFiles.length === 0;

    const nodes = batchRows.map((row) => {
      const card = document.createElement('div');
      card.className = `batch-row state-${row.state}`;

      const left = document.createElement('div');
      left.className = 'batch-row-main';

      const titleLine = document.createElement('div');
      titleLine.className = 'batch-row-title';
      const idx = document.createElement('span');
      idx.className = 'row-index';
      idx.textContent = `#${row.index + 1}`;
      const phone = document.createElement('strong');
      phone.textContent = row.phone;
      const fname = document.createElement('span');
      fname.className = 'row-filename';
      fname.textContent = row.filename;
      titleLine.append(idx, phone, fname);

      const detail = document.createElement('p');
      detail.className = 'batch-row-detail';
      if (row.state === 'queued') {
        detail.textContent = t('loginStatusQueued');
      } else if (row.state === 'working') {
        detail.textContent = row.detail || stageLabel(row.stage);
      } else if (row.state === 'saved') {
        detail.textContent = `${t('loginStatusSaved')}${row.size ? ` · ${formatBytes(row.size)}` : ''}`;
      } else if (row.state === 'exists') {
        detail.textContent = `${t('loginStatusExists')}${row.size ? ` · ${formatBytes(row.size)}` : ''}`;
      } else if (row.state === 'cancelled') {
        detail.textContent = t('loginStatusCancelled');
      } else {
        detail.textContent = `${t('loginStatusFailed')}: ${row.detail}`;
      }
      left.append(titleLine, detail);

      const right = document.createElement('div');
      right.className = 'batch-row-actions';

      const badge = document.createElement('span');
      badge.className = `row-badge badge-${row.state}`;
      if (row.state === 'working') {
        const spin = document.createElement('span');
        spin.className = 'spinner';
        badge.append(spin, document.createTextNode(stageLabel(row.stage)));
      } else {
        const badgeText: Record<BatchRow['state'], TranslationKey> = {
          queued: 'loginStatusQueued',
          working: 'loginRunning',
          saved: 'loginStatusSaved',
          exists: 'loginStatusExists',
          failed: 'loginStatusFailed',
          cancelled: 'loginStatusCancelled',
        };
        badge.textContent = t(badgeText[row.state]);
      }
      right.append(badge);

      if (row.state === 'saved' || row.state === 'exists') {
        const dl = document.createElement('a');
        dl.className = 'secondary-button mini-button';
        dl.href = api(`/api/sessions/${encodeURIComponent(row.filename)}`);
        dl.download = row.filename;
        dl.textContent = t('loginDownloadOne');
        dl.addEventListener('click', (event) => {
          if (!isDesktop()) return;
          event.preventDefault();
          void saveRemote(row.filename, dl.href).catch((error) =>
            showError(error instanceof Error ? error.message : 'Download failed'),
          );
        });

        const convertBtn = document.createElement('button');
        convertBtn.className = 'secondary-button mini-button';
        convertBtn.type = 'button';
        convertBtn.textContent = t('loginSendToConverter');
        convertBtn.addEventListener('click', () => void loadIntoConverter(row.filename));

        right.append(dl, convertBtn);
      }

      card.append(left, right);
      return card;
    });
    $('login-rows').replaceChildren(...nodes);
  }

  function renderSavedSessions() {
    $('saved-sessions-count').textContent = String(savedSessions.length);
    $<HTMLButtonElement>('saved-download-all').disabled = savedSessions.length === 0;
    $('saved-empty').hidden = savedSessions.length > 0;
    const nodes = savedSessions.map((file) => {
      const row = document.createElement('div');
      row.className = 'saved-item';

      const meta = document.createElement('div');
      meta.className = 'saved-item-meta';
      const name = document.createElement('strong');
      name.textContent = file.name;
      const info = document.createElement('span');
      const time = formatTime(file.modifiedAt);
      info.textContent = `${formatBytes(file.size)}${time ? ` · ${time}` : ''}`;
      meta.append(name, info);

      const actions = document.createElement('div');
      actions.className = 'saved-item-actions';

      const dl = document.createElement('a');
      dl.className = 'secondary-button mini-button';
      dl.href = api(`/api/sessions/${encodeURIComponent(file.name)}`);
      dl.download = file.name;
      dl.textContent = t('loginDownloadOne');
      dl.addEventListener('click', (event) => {
        if (!isDesktop()) return;
        event.preventDefault();
        void saveRemote(file.name, dl.href).catch((error) =>
          showError(error instanceof Error ? error.message : 'Download failed'),
        );
      });

      const convertBtn = document.createElement('button');
      convertBtn.className = 'secondary-button mini-button';
      convertBtn.type = 'button';
      convertBtn.textContent = t('loginSendToConverter');
      convertBtn.addEventListener('click', () => void loadIntoConverter(file.name));

      actions.append(dl, convertBtn);
      row.append(meta, actions);
      return row;
    });
    $('saved-sessions-list').replaceChildren(...nodes);
  }

  async function loadIntoConverter(filename: string) {
    try {
      const response = await fetch(api(`/api/sessions/${encodeURIComponent(filename)}`), {
        cache: 'no-store',
      });
      if (!response.ok) throw Error(`HTTP ${response.status}`);
      const bytes = await response.arrayBuffer();
      const file = new File([bytes], filename, { type: 'application/octet-stream' });
      onSendToConverter(file);
    } catch (error) {
      showError(error instanceof Error ? error.message : 'Failed to load session file');
    }
  }

  async function downloadZip(files?: string[]) {
    showError('');
    try {
      const response = await fetch(api('/api/sessions/zip'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(files && files.length ? { files } : {}),
      });
      if (!response.ok) {
        const data = await response.json().catch(() => ({}));
        throw Error(data.error || `HTTP ${response.status}`);
      }
      const name = files && files.length ? 'tg-sessions-batch.zip' : 'tg-sessions-all.zip';
      if (isDesktop()) {
        await saveDownload(name, new Uint8Array(await response.arrayBuffer()));
        return;
      }
      const blob = await response.blob();
      const url = URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = url;
      link.download = name;
      document.body.append(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 10000);
    } catch (error) {
      showError(error instanceof Error ? error.message : 'ZIP download failed');
    }
  }

  async function fetchSavedSessions() {
    if (backendState !== 'ready') return;
    try {
      const response = await fetch(api('/api/sessions'), { cache: 'no-store' });
      if (!response.ok) return;
      const data = await response.json();
      savedSessions = Array.isArray(data.files) ? data.files : [];
      renderSavedSessions();
    } catch {
      /* ignore transient local refresh errors */
    }
  }

  async function checkBackend() {
    backendState = 'checking';
    renderBackendStatus();
    try {
      await resolveApiBase(true);
      const response = await fetch(api('/api/status'), { cache: 'no-store' });
      const contentType = response.headers.get('content-type') || '';
      if (!response.ok || !contentType.includes('application/json')) {
        throw Error('unavailable');
      }
      const data = (await response.json()) as ServerStatus;
      if (!data.ok || data.mode !== 'local-server') throw Error('unavailable');
      serverStatus = data;
      backendState = 'ready';
      showError('');
      renderBackendStatus();
      await fetchSavedSessions();
    } catch {
      serverStatus = null;
      backendState = 'offline';
      renderBackendStatus();
    }
  }

  function handleEvent(event: LoginEvent) {
    if (event.type === 'start') {
      batchMeta = {
        apiId: event.apiId,
        apiSource: event.apiSource,
        outputDir: event.outputDir,
      };
      batchSavedFiles = [];
      batchRows = event.items.map((item) => ({
        index: item.index,
        phone: item.phone,
        filename: item.filename,
        state: 'queued',
        detail: '',
      }));
      renderBatch();
      return;
    }
    if (event.type === 'progress') {
      const row = batchRows[event.index];
      if (row) {
        row.state = 'working';
        row.stage = event.stage;
        row.detail =
          event.stage === 'waiting_code' && event.message.includes('(')
            ? `${stageLabel(event.stage)} ${event.message.slice(event.message.indexOf('('))}`
            : stageLabel(event.stage);
        renderBatch();
      }
      return;
    }
    if (event.type === 'item') {
      const row = batchRows[event.index];
      if (row) {
        row.state = event.status;
        row.size = event.size;
        row.detail = event.error || event.message || '';
        if (event.status === 'saved' && !batchSavedFiles.includes(event.filename)) {
          batchSavedFiles.push(event.filename);
        }
        renderBatch();
      }
      return;
    }
    if (event.type === 'cancelled') {
      for (const row of batchRows) {
        if (row.index >= event.index && (row.state === 'queued' || row.state === 'working')) {
          row.state = 'cancelled';
          row.detail = '';
        }
      }
      renderBatch();
      return;
    }
    if (event.type === 'summary') {
      batchSavedFiles = event.files || batchSavedFiles;
      if (event.error) showError(event.error);
      renderBatch();
    }
  }

  async function startBatch() {
    if (running || backendState !== 'ready') return;
    showError('');
    const accountsText = $<HTMLTextAreaElement>('login-accounts').value.trim();
    if (!accountsText) {
      showError(t('loginNoAccountsError'));
      $<HTMLTextAreaElement>('login-accounts').focus();
      return;
    }
    const apiId = val('login-api-id');
    const apiHash = val('login-api-hash');
    if (Boolean(apiId) !== Boolean(apiHash)) {
      showError(t('loginIncompleteApiError'));
      return;
    }

    running = true;
    stopping = false;
    batchRows = [];
    batchSavedFiles = [];
    batchMeta = null;
    renderBatch();
    controller = new AbortController();
    updateControls();

    try {
      await resolveApiBase();
      const response = await fetch(api('/api/login'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        signal: controller.signal,
        body: JSON.stringify({
          accountsText,
          password: $<HTMLInputElement>('login-password').value,
          apiId,
          apiHash,
          apiPreset: val('login-api-preset'),
          timeout: val('login-timeout'),
          interval: val('login-interval'),
        }),
      });
      if (!response.ok) {
        const data = await response.json().catch(() => ({}));
        throw Error(data.error || `HTTP ${response.status}`);
      }
      if (!response.body) throw Error('Streaming response is not supported in this browser');
      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = '';
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        let newline = buffer.indexOf('\n');
        while (newline !== -1) {
          const line = buffer.slice(0, newline).trim();
          buffer = buffer.slice(newline + 1);
          if (line) {
            try {
              handleEvent(JSON.parse(line) as LoginEvent);
            } catch {
              /* ignore malformed line */
            }
          }
          newline = buffer.indexOf('\n');
        }
      }
      const tail = (buffer + decoder.decode()).trim();
      if (tail) {
        try {
          handleEvent(JSON.parse(tail) as LoginEvent);
        } catch {
          /* ignore trailing partial line */
        }
      }
    } catch (error) {
      if (error instanceof DOMException && error.name === 'AbortError') {
        for (const row of batchRows) {
          if (row.state === 'queued' || row.state === 'working') {
            row.state = 'cancelled';
            row.detail = '';
          }
        }
        renderBatch();
      } else {
        showError(error instanceof Error ? error.message : 'Login request failed');
      }
    } finally {
      running = false;
      stopping = false;
      controller = null;
      updateControls();
      await fetchSavedSessions();
    }
  }

  $('login-accounts').addEventListener('input', () => {
    updateLineCount();
    onStateChange();
  });
  $('login-import-btn').addEventListener('click', () => {
    if (!running) $<HTMLInputElement>('login-import-file').click();
  });
  $('login-import-file').addEventListener('change', async () => {
    const file = $<HTMLInputElement>('login-import-file').files?.[0];
    if (!file) return;
    try {
      $<HTMLTextAreaElement>('login-accounts').value = await file.text();
      $<HTMLInputElement>('login-import-file').value = '';
      updateLineCount();
      onStateChange();
    } catch {
      showError('Could not read the selected file');
    }
  });
  $('login-clear').addEventListener('click', () => {
    if (running) return;
    $<HTMLTextAreaElement>('login-accounts').value = '';
    $<HTMLInputElement>('login-password').value = '';
    $<HTMLInputElement>('login-api-id').value = '';
    $<HTMLInputElement>('login-api-hash').value = '';
    batchRows = [];
    batchSavedFiles = [];
    batchMeta = null;
    showError('');
    updateLineCount();
    renderBatch();
    onStateChange();
  });
  $('login-start').addEventListener('click', () => void startBatch());
  $('login-stop').addEventListener('click', () => {
    if (!running || !controller) return;
    stopping = true;
    updateControls();
    controller.abort();
  });
  $('login-check-backend').addEventListener('click', () => void checkBackend());
  $('saved-refresh').addEventListener('click', () => void fetchSavedSessions());
  $('saved-download-all').addEventListener('click', () => void downloadZip());
  $('login-download-batch-zip').addEventListener('click', () => void downloadZip(batchSavedFiles));
  $('login-copy-cmd').addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText('tgconvertor web');
      const span = $('login-copy-cmd').querySelector('span');
      if (span) {
        span.textContent = t('loginCopiedCmd');
        setTimeout(() => {
          span.textContent = t('loginCopyCmd');
        }, 1800);
      }
    } catch {
      showError(t('clipboardError'));
    }
  });

  updateLineCount();
  renderBackendStatus();

  return {
    isBusy: () => running,
    hasInput: () =>
      Boolean(
        val('login-accounts') ||
        val('login-password') ||
        val('login-api-id') ||
        val('login-api-hash') ||
        batchRows.length > 0,
      ),
    refreshLanguage: () => {
      updateLineCount();
      renderBackendStatus();
      renderBatch();
      renderSavedSessions();
      const copySpan = $('login-copy-cmd').querySelector('span');
      if (copySpan) copySpan.textContent = t('loginCopyCmd');
    },
    activate: () => {
      void checkBackend();
    },
    checkBackend,
  };
}
