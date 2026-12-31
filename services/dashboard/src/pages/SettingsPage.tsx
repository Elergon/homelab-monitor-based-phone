import { useCallback, useEffect, useMemo, useRef, useState, type CSSProperties } from 'react';
import { useApp } from '../AppContext';
import { Icon } from '../components/Icon';
import {
  Badge,
  Button,
  Card,
  EmptyState,
  ErrorNote,
  Field,
  Modal,
  ProgressBar,
  Stat,
  Toggle,
} from '../components/Ui';
import { ApiError, apiGet, apiSend } from '../lib/api';
import { copyText } from '../lib/clipboard';
import {
  formatBytes,
  formatDuration,
  formatShortDateTime,
  formatShortTime,
  shortSha,
  titleCase,
} from '../lib/format';
import type {
  AgentSyncState,
  BackupRun,
  BackupSchedule,
  BackupScheduleListResponse,
  BackupSnapshotsResponse,
  BackupStatus,
  BatteryGuardChannelUpdate,
  BatteryGuardConfigUpdate,
  BatteryGuardSimulateResponse,
  BatteryGuardStatus,
  BatteryGuardTestNotifyResponse,
  CacheReport,
  DashboardPrefs,
  DisplayStatus,
  PurgeCachesResponse,
  RegisteredService,
  ScheduleUpdatePayload,
  ServiceListResponse,
  ServicePayload,
  Telemetry,
  ThermalEventsResponse,
} from '../lib/types';

const TIMEOUT_PRESETS = [
  { label: '1m', ms: 60_000 },
  { label: '2m', ms: 120_000 },
  { label: '5m', ms: 300_000 },
  { label: '10m', ms: 600_000 },
];

const CACHE_LABELS: Record<string, string> = {
  logs: 'Logs',
  cctv_cache: 'CCTV Cache',
  temp: 'Temp',
  snapshots: 'Snapshots',
};

const THEME_OPTIONS: {
  value: DashboardPrefs['theme'];
  name: string;
  note: string;
  colors: [string, string, string, string];
}[] = [
  {
    value: 'burrow',
    name: 'The Burrow · OLED Night',
    note: 'Warm obsidian-mahogany + antique gold + smoked parchment (Recommended for 24/7 Galaxy A51 AMOLED)',
    colors: ['#0b0607', '#161113', '#1e171a', '#d4ae6a'],
  },
  {
    value: 'oled-void',
    name: 'Pure OLED Void',
    note: 'True #000000 pixel-off canvas for maximum burn-in longevity',
    colors: ['#000000', '#090809', '#110f11', '#ba9658'],
  },
  {
    value: 'burrow-parchment',
    name: 'The Burrow · Parchment',
    note: 'Classic NetworkChuck burgundy backdrop + warm cream parchment cards (Best for PC/tablet or daytime viewing)',
    colors: ['#2b0b0f', '#f7f3ea', '#eee7d8', '#d9b36c'],
  },
];

function resolveThemeName(theme: DashboardPrefs['theme']): string {
  if (theme === 'obsidian' || theme === 'skylight-dusk') return 'burrow';
  if (theme === 'black') return 'oled-void';
  return theme;
}

const ENCRYPTED_SECRET_PLACEHOLDER = 'Configured (leave blank to keep)';

interface ServiceFormState {
  id: string;
  name: string;
  host: 'primary' | 'intermittent' | 'worker';
  cluster: 'services' | 'apps' | 'info';
  probe_type: 'http' | 'tcp' | 'icmp';
  probe_target: string;
  open_url: string;
  display_mode: 'link_and_qr' | 'tap_to_open' | 'status_only';
  kind: 'service' | 'big_service' | 'external_service';
  enabled: boolean;
  read_only: boolean;
  isEdit: boolean;
}

const EMPTY_SERVICE_FORM: ServiceFormState = {
  id: '',
  name: '',
  host: 'primary',
  cluster: 'apps',
  probe_type: 'http',
  probe_target: 'http://192.0.2.10:8080',
  open_url: '',
  display_mode: 'status_only',
  kind: 'external_service',
  enabled: true,
  read_only: false,
  isEdit: false,
};

interface ScheduleDraft {
  times: string;
  interval_minutes: string;
  retention_count: string;
  transport: 'local_copy' | 'rsync_ssh' | 'smb';
  target_host: string;
  target_path: string;
  include_encrypted_env: boolean;
  enabled: boolean;
}

function draftFromSchedule(schedule: BackupSchedule): ScheduleDraft {
  return {
    times: schedule.times.join(', '),
    interval_minutes: schedule.interval_minutes === null ? '' : String(schedule.interval_minutes),
    retention_count: String(schedule.retention_count),
    transport: schedule.transport,
    target_host: schedule.target_host || '',
    target_path: schedule.target_path || '',
    include_encrypted_env: schedule.include_encrypted_env,
    enabled: schedule.enabled,
  };
}

export function SettingsPage() {
  const { prefs, savePrefs, notify } = useApp();
  const [telemetry, setTelemetry] = useState<Telemetry | null>(null);
  const [thermalEvents, setThermalEvents] = useState<ThermalEventsResponse | null>(null);
  const [caches, setCaches] = useState<CacheReport | null>(null);
  const [display, setDisplay] = useState<DisplayStatus | null>(null);
  const [displayFetchedAt, setDisplayFetchedAt] = useState(Date.now());
  const [services, setServices] = useState<RegisteredService[]>([]);
  const [schedulesData, setSchedulesData] = useState<BackupScheduleListResponse | null>(null);
  const [backupStatus, setBackupStatus] = useState<BackupStatus | null>(null);
  const [snapshotsData, setSnapshotsData] = useState<BackupSnapshotsResponse | null>(null);
  const [agentSync, setAgentSync] = useState<AgentSyncState | null>(null);
  const [errors, setErrors] = useState<string[]>([]);
  const [busyAction, setBusyAction] = useState('');
  const [tick, setTick] = useState(0);
  const [autoDimDraft, setAutoDimDraft] = useState(prefs.auto_dim_level);
  const [serviceModalOpen, setServiceModalOpen] = useState(false);
  const [serviceForm, setServiceForm] = useState<ServiceFormState>(EMPTY_SERVICE_FORM);
  const [scheduleDrafts, setScheduleDrafts] = useState<Record<string, ScheduleDraft>>({});
  const [themePreview, setThemePreview] = useState<DashboardPrefs['theme']>(prefs.theme);
  const [batteryGuard, setBatteryGuard] = useState<BatteryGuardStatus | null>(null);
  const [bgEnabled, setBgEnabled] = useState(true);
  const [bgOnlyDischarging, setBgOnlyDischarging] = useState(true);
  const [bgTier1, setBgTier1] = useState('65');
  const [bgTier2, setBgTier2] = useState('50');
  const [bgTier3, setBgTier3] = useState('40');
  const [bgNonEssential, setBgNonEssential] = useState('cctv-bridge, go2rtc, net-monitor, backup-sync');
  const [bgAttemptPoweroff, setBgAttemptPoweroff] = useState(true);
  const [channelEnabled, setChannelEnabled] = useState<Record<string, boolean>>({
    telegram: false,
    discord: false,
    ntfy: false,
    webhook: false,
    termux_local: true,
  });
  const [telegramBotToken, setTelegramBotToken] = useState('');
  const [telegramChatId, setTelegramChatId] = useState('');
  const [discordWebhookUrl, setDiscordWebhookUrl] = useState('');
  const [ntfyServerUrl, setNtfyServerUrl] = useState('https://ntfy.sh');
  const [ntfyTopic, setNtfyTopic] = useState('');
  const [ntfyToken, setNtfyToken] = useState('');
  const [webhookUrl, setWebhookUrl] = useState('');
  const [webhookAuthHeader, setWebhookAuthHeader] = useState('');
  const [bgSimulation, setBgSimulation] = useState<BatteryGuardSimulateResponse | null>(null);
  const [bgTestResult, setBgTestResult] = useState<BatteryGuardTestNotifyResponse | null>(null);
  const bgHydratedRef = useRef(false);

  const hydrateBatteryGuardDrafts = useCallback((status: BatteryGuardStatus, clearSecrets = true) => {
    setBgEnabled(status.enabled);
    setBgOnlyDischarging(status.only_when_discharging);
    setBgTier1(String(status.tier1_shed_percent));
    setBgTier2(String(status.tier2_stop_all_percent));
    setBgTier3(String(status.tier3_shutdown_percent));
    setBgNonEssential((status.non_essential_services || []).join(', '));
    setBgAttemptPoweroff(status.attempt_device_poweroff);
    setChannelEnabled({
      telegram: status.channels.telegram?.enabled ?? false,
      discord: status.channels.discord?.enabled ?? false,
      ntfy: status.channels.ntfy?.enabled ?? false,
      webhook: status.channels.webhook?.enabled ?? false,
      termux_local: status.channels.termux_local?.enabled ?? true,
    });
    if (clearSecrets) {
      setTelegramBotToken('');
      setTelegramChatId('');
      setDiscordWebhookUrl('');
      setNtfyTopic('');
      setNtfyToken('');
      setWebhookUrl('');
      setWebhookAuthHeader('');
    }
  }, []);

  const load = useCallback(async () => {
    const calls = [
      ['telemetry', apiGet<Telemetry>('/api/system/telemetry')],
      ['thermal-events', apiGet<ThermalEventsResponse>('/api/system/thermal-events?limit=10')],
      ['caches', apiGet<CacheReport>('/api/system/caches')],
      ['display', apiGet<DisplayStatus>('/api/display/timeout')],
      ['registry', apiGet<ServiceListResponse>('/api/registry/services?include_disabled=true')],
      ['schedules', apiGet<BackupScheduleListResponse>('/api/backups/schedules')],
      ['backup-status', apiGet<BackupStatus>('/api/backups/status')],
      ['snapshots', apiGet<BackupSnapshotsResponse>('/api/backups/snapshots')],
      ['agent-sync', apiGet<AgentSyncState>('/api/backups/agent-sync')],
      ['battery-guard', apiGet<BatteryGuardStatus>('/api/system/battery-guard')],
    ] as const;
    const results = await Promise.allSettled(calls.map(([, promise]) => promise));
    const failed: string[] = [];
    results.forEach((result, index) => {
      const key = calls[index][0];
      if (result.status === 'fulfilled') {
        if (key === 'telemetry') setTelemetry(result.value as Telemetry);
        else if (key === 'thermal-events') setThermalEvents(result.value as ThermalEventsResponse);
        else if (key === 'caches') setCaches(result.value as CacheReport);
        else if (key === 'display') {
          setDisplay(result.value as DisplayStatus);
          setDisplayFetchedAt(Date.now());
        } else if (key === 'registry') setServices((result.value as ServiceListResponse).services);
        else if (key === 'schedules') {
          const data = result.value as BackupScheduleListResponse;
          setSchedulesData(data);
          setScheduleDrafts((current) => {
            const next: Record<string, ScheduleDraft> = {};
            data.schedules.forEach((schedule) => {
              next[schedule.id] = current[schedule.id] ? { ...current[schedule.id] } : draftFromSchedule(schedule);
            });
            return next;
          });
        } else if (key === 'backup-status') setBackupStatus(result.value as BackupStatus);
        else if (key === 'snapshots') setSnapshotsData(result.value as BackupSnapshotsResponse);
        else if (key === 'agent-sync') setAgentSync(result.value as AgentSyncState);
        else if (key === 'battery-guard') {
          const status = result.value as BatteryGuardStatus;
          setBatteryGuard(status);
          if (!bgHydratedRef.current) {
            hydrateBatteryGuardDrafts(status);
            bgHydratedRef.current = true;
          }
        }
      } else {
        failed.push(key);
      }
    });
    setErrors(failed.length ? [`Some Gateway data is unavailable (${failed.join(', ')}).`] : []);
  }, [hydrateBatteryGuardDrafts]);

  useEffect(() => {
    void load();
    const poll = window.setInterval(() => void load(), 15000);
    const ticker = window.setInterval(() => setTick((value) => value + 1), 1000);
    return () => {
      window.clearInterval(poll);
      window.clearInterval(ticker);
    };
  }, [load]);

  useEffect(() => {
    setAutoDimDraft(prefs.auto_dim_level);
  }, [prefs.auto_dim_level]);

  useEffect(() => {
    setThemePreview(prefs.theme);
  }, [prefs.theme]);

  useEffect(() => {
    document.documentElement.dataset.theme = resolveThemeName(themePreview);
  }, [themePreview]);

  void tick;
  const keepAwakeRemaining = display?.keep_awake_active
    ? Math.max(0, display.keep_awake_remaining_seconds - (Date.now() - displayFetchedAt) / 1000)
    : 0;

  const purgeCaches = async () => {
    setBusyAction('purge');
    try {
      const result = await apiSend<PurgeCachesResponse>('POST', '/api/system/caches/purge', { scope: 'all' });
      setCaches(result.summary);
      notify(`Purged caches: freed ${formatBytes(result.freed_bytes)} across ${result.freed_files} files.`, 'ok');
      await load();
    } catch (error) {
      if (error instanceof ApiError && error.code !== 'unauthorized' && error.code !== 'auth_not_configured') {
        notify(error.message, 'danger');
      }
    } finally {
      setBusyAction('');
    }
  };

  const setTimeoutValue = async (timeoutMs: number) => {
    setBusyAction('timeout');
    try {
      const updated = await apiSend<DisplayStatus>('POST', '/api/display/timeout', { timeout_ms: timeoutMs });
      setDisplay(updated);
      setDisplayFetchedAt(Date.now());
      notify(`Screen Timeout baseline set to ${Math.round(timeoutMs / 60000)} min.`, 'ok');
    } catch (error) {
      if (error instanceof ApiError && error.code !== 'unauthorized' && error.code !== 'auth_not_configured') {
        notify(error.message, 'danger');
      }
    } finally {
      setBusyAction('');
    }
  };

  const extendKeepAwake = async () => {
    setBusyAction('keep-awake');
    try {
      const updated = await apiSend<DisplayStatus>('POST', '/api/display/keep-awake', { minutes: 10 });
      setDisplay(updated);
      setDisplayFetchedAt(Date.now());
      notify('Keep Awake Window extended by +10 min.', 'ok');
    } catch (error) {
      if (error instanceof ApiError && error.code !== 'unauthorized' && error.code !== 'auth_not_configured') {
        notify(error.message, 'danger');
      }
    } finally {
      setBusyAction('');
    }
  };

  const cancelKeepAwake = async () => {
    setBusyAction('keep-awake');
    try {
      const updated = await apiSend<DisplayStatus>('POST', '/api/display/keep-awake/cancel');
      setDisplay(updated);
      setDisplayFetchedAt(Date.now());
      notify('Keep Awake Window cancelled.', 'ok');
    } catch (error) {
      if (error instanceof ApiError && error.code !== 'unauthorized' && error.code !== 'auth_not_configured') {
        notify(error.message, 'danger');
      }
    } finally {
      setBusyAction('');
    }
  };

  /* Service registry editor */
  const sortedServices = useMemo(
    () => [...services].sort((a, b) => a.position - b.position || a.id.localeCompare(b.id)),
    [services]
  );

  const openCreateService = () => {
    setServiceForm({ ...EMPTY_SERVICE_FORM });
    setServiceModalOpen(true);
  };

  const openEditService = (service: RegisteredService) => {
    setServiceForm({
      id: service.id,
      name: service.name,
      host: service.host,
      cluster: service.cluster,
      probe_type: service.probe_type,
      probe_target: service.probe_target,
      open_url: service.open_url || '',
      display_mode: service.display_mode,
      kind: service.kind,
      enabled: service.enabled,
      read_only: service.read_only,
      isEdit: true,
    });
    setServiceModalOpen(true);
  };

  const submitService = async () => {
    if (!serviceForm.name.trim() || !serviceForm.probe_target.trim()) {
      notify('Name and probe target are required.', 'warn');
      return;
    }
    const payload: ServicePayload = {
      name: serviceForm.name.trim(),
      host: serviceForm.host,
      cluster: serviceForm.cluster,
      probe_type: serviceForm.probe_type,
      probe_target: serviceForm.probe_target.trim(),
      open_url: serviceForm.open_url.trim() || null,
      display_mode: serviceForm.display_mode,
      kind: serviceForm.kind,
      enabled: serviceForm.enabled,
      read_only: serviceForm.read_only,
    };
    if (serviceForm.id.trim()) payload.id = serviceForm.id.trim();
    setBusyAction('service-save');
    try {
      if (serviceForm.isEdit) {
        const patch: Record<string, unknown> = {
          name: payload.name,
          host: payload.host,
          cluster: payload.cluster,
          probe_type: payload.probe_type,
          probe_target: payload.probe_target,
          open_url: payload.open_url,
          display_mode: payload.display_mode,
          kind: payload.kind,
          enabled: payload.enabled,
        };
        if (!serviceForm.read_only) patch.read_only = serviceForm.read_only;
        await apiSend<RegisteredService>('PATCH', `/api/registry/services/${encodeURIComponent(serviceForm.id)}`, patch);
        notify('Service Registry entry updated.', 'ok');
      } else {
        await apiSend<RegisteredService>('POST', '/api/registry/services', payload);
        notify('Service Registry entry created.', 'ok');
      }
      setServiceModalOpen(false);
      await load();
    } catch (error) {
      if (error instanceof ApiError && error.code !== 'unauthorized' && error.code !== 'auth_not_configured') {
        notify(error.message, 'danger');
      }
    } finally {
      setBusyAction('');
    }
  };

  const deleteService = async (service: RegisteredService) => {
    if (service.read_only) {
      notify(`${service.name} is read-only metadata and cannot be deleted.`, 'warn');
      return;
    }
    if (!window.confirm(`Delete ${service.name} from Service Registry?`)) return;
    setBusyAction('service-delete');
    try {
      await apiSend<{ deleted: boolean; id: string }>('DELETE', `/api/registry/services/${encodeURIComponent(service.id)}`);
      notify('Service Registry entry deleted.', 'ok');
      await load();
    } catch (error) {
      if (error instanceof ApiError && error.code !== 'unauthorized' && error.code !== 'auth_not_configured') {
        notify(error.message, 'danger');
      }
    } finally {
      setBusyAction('');
    }
  };

  const moveService = async (service: RegisteredService, direction: -1 | 1) => {
    const index = sortedServices.findIndex((item) => item.id === service.id);
    const targetIndex = index + direction;
    if (index < 0 || targetIndex < 0 || targetIndex >= sortedServices.length) return;
    const reordered = [...sortedServices];
    const [item] = reordered.splice(index, 1);
    reordered.splice(targetIndex, 0, item);
    setBusyAction('service-reorder');
    try {
      await apiSend<ServiceListResponse>('POST', '/api/registry/services/reorder', {
        ordered_ids: reordered.map((entry) => entry.id),
      });
      notify('Service Registry order updated.', 'ok');
      await load();
    } catch (error) {
      if (error instanceof ApiError && error.code !== 'unauthorized' && error.code !== 'auth_not_configured') {
        notify(error.message, 'danger');
      }
    } finally {
      setBusyAction('');
    }
  };

  /* Backup schedule editor */
  const updateDraft = (scheduleId: string, patch: Partial<ScheduleDraft>) => {
    setScheduleDrafts((current) => ({
      ...current,
      [scheduleId]: { ...(current[scheduleId] || ({} as ScheduleDraft)), ...patch },
    }));
  };

  const saveScheduleDraft = async (schedule: BackupSchedule) => {
    const draft = scheduleDrafts[schedule.id];
    if (!draft) return;
    const times = draft.times
      .split(',')
      .map((item) => item.trim())
      .filter(Boolean);
    const interval = draft.interval_minutes.trim();
    const retention = Number(draft.retention_count);
    if (!Number.isInteger(retention) || retention < 1 || retention > 365) {
      notify('Retention count must be an integer between 1 and 365.', 'warn');
      return;
    }
    const payload: ScheduleUpdatePayload = {
      enabled: draft.enabled,
      times,
      interval_minutes: interval ? Number(interval) : null,
      retention_count: retention,
      transport: draft.transport,
      target_host: draft.target_host.trim() || null,
      target_path: draft.target_path.trim() || null,
      include_encrypted_env: draft.include_encrypted_env,
    };
    setBusyAction(`schedule-${schedule.id}`);
    try {
      await apiSend('PUT', `/api/backups/schedules/${encodeURIComponent(schedule.id)}`, payload);
      notify(`${schedule.name} updated.`, 'ok');
      await load();
    } catch (error) {
      if (error instanceof ApiError && error.code !== 'unauthorized' && error.code !== 'auth_not_configured') {
        notify(error.message, 'danger');
      }
    } finally {
      setBusyAction('');
    }
  };

  const toggleScheduleEnabled = async (schedule: BackupSchedule, next: boolean) => {
    if (scheduleDrafts[schedule.id]) updateDraft(schedule.id, { enabled: next });
    setBusyAction(`schedule-toggle-${schedule.id}`);
    try {
      await apiSend('PUT', `/api/backups/schedules/${encodeURIComponent(schedule.id)}`, { enabled: next });
      notify(`${schedule.name} ${next ? 'enabled' : 'disabled'}.`, 'ok');
      await load();
    } catch (error) {
      if (error instanceof ApiError && error.code !== 'unauthorized' && error.code !== 'auth_not_configured') {
        notify(error.message, 'danger');
      }
    } finally {
      setBusyAction('');
    }
  };

  const runBackupNow = async (schedule: BackupSchedule, dryRun: boolean) => {
    setBusyAction(`run-${schedule.id}`);
    try {
      const run = await apiSend<BackupRun>('POST', '/api/backups/run', {
        schedule_id: schedule.id,
        dry_run: dryRun,
      });
      const label =
        run.status === 'skipped_host_offline'
          ? 'Target Host offline — sync skipped cleanly; local Portable Snapshot preserved.'
          : run.status === 'dry_run'
            ? 'Dry run complete (no snapshot created).'
            : run.status === 'success'
              ? `Portable Snapshot created and synced (${run.snapshot_filename || ''}).`
              : `Backup run finished with status: ${run.status}. ${run.message || ''}`;
      notify(label, run.status === 'success' || run.status === 'dry_run' ? 'ok' : run.status === 'skipped_host_offline' ? 'warn' : 'danger');
      await load();
    } catch (error) {
      if (error instanceof ApiError && error.code !== 'unauthorized' && error.code !== 'auth_not_configured') {
        notify(error.message, 'danger');
      }
    } finally {
      setBusyAction('');
    }
  };

  const copyValue = async (value: string, label: string) => {
    const ok = await copyText(value);
    notify(ok ? `${label} copied.` : `Copy unavailable for ${label}.`, ok ? 'ok' : 'warn');
  };

  const selectTheme = async (theme: DashboardPrefs['theme']) => {
    setThemePreview(theme);
    document.documentElement.dataset.theme = resolveThemeName(theme);
    const saved = await savePrefs({ theme });
    if (!saved) {
      notify('Theme preview applied locally. Unlock a Bearer token to persist it.', 'warn');
    } else {
      notify('OLED theme saved.', 'ok');
    }
  };

  const saveBatteryGuard = async () => {
    const num = (value: string, fallback: number) => {
      const parsed = Number(value);
      return Number.isFinite(parsed) ? parsed : fallback;
    };
    const channels: BatteryGuardConfigUpdate['channels'] = {
      telegram: {
        enabled: Boolean(channelEnabled.telegram),
      },
      discord: {
        enabled: Boolean(channelEnabled.discord),
      },
      ntfy: {
        enabled: Boolean(channelEnabled.ntfy),
        server_url: ntfyServerUrl.trim() || 'https://ntfy.sh',
      },
      webhook: {
        enabled: Boolean(channelEnabled.webhook),
      },
      termux_local: {
        enabled: Boolean(channelEnabled.termux_local),
      },
    };
    const putSecret = (
      target: BatteryGuardChannelUpdate,
      key: 'bot_token' | 'chat_id' | 'webhook_url' | 'topic' | 'token' | 'url' | 'auth_header',
      value: string
    ) => {
      const trimmed = value.trim();
      if (trimmed) target[key] = trimmed;
    };
    if (channels.telegram) {
      putSecret(channels.telegram, 'bot_token', telegramBotToken);
      putSecret(channels.telegram, 'chat_id', telegramChatId);
    }
    if (channels.discord) putSecret(channels.discord, 'webhook_url', discordWebhookUrl);
    if (channels.ntfy) {
      putSecret(channels.ntfy, 'topic', ntfyTopic);
      putSecret(channels.ntfy, 'token', ntfyToken);
    }
    if (channels.webhook) {
      putSecret(channels.webhook, 'url', webhookUrl);
      putSecret(channels.webhook, 'auth_header', webhookAuthHeader);
    }
    const payload: BatteryGuardConfigUpdate = {
      enabled: bgEnabled,
      only_when_discharging: bgOnlyDischarging,
      tier1_shed_percent: num(bgTier1, 65),
      tier2_stop_all_percent: num(bgTier2, 50),
      tier3_shutdown_percent: num(bgTier3, 40),
      non_essential_services: bgNonEssential
        .split(',')
        .map((item) => item.trim())
        .filter(Boolean),
      attempt_device_poweroff: bgAttemptPoweroff,
      channels,
    };
    setBusyAction('bg-save');
    try {
      const updated = await apiSend<BatteryGuardStatus>('PUT', '/api/system/battery-guard/config', payload);
      setBatteryGuard(updated);
      hydrateBatteryGuardDrafts(updated, true);
      notify('Battery Guard policy and notification channels saved.', 'ok');
    } catch (error) {
      if (error instanceof ApiError && error.code !== 'unauthorized' && error.code !== 'auth_not_configured') {
        notify(error.message, 'danger');
      }
    } finally {
      setBusyAction('');
    }
  };

  const testBatteryGuardNotification = async () => {
    setBusyAction('bg-test');
    try {
      const result = await apiSend<BatteryGuardTestNotifyResponse>(
        'POST',
        '/api/system/battery-guard/test-notify',
        { message: 'Test notification from Pocket Homelab Battery Guard.' }
      );
      setBgTestResult(result);
      const sent = Object.values(result.results || {}).filter((item) => item.sent).length;
      const total = Object.keys(result.results || {}).length;
      notify(`Test notification dispatched (${sent}/${total} channels sent).`, sent > 0 ? 'ok' : 'warn');
    } catch (error) {
      if (error instanceof ApiError && error.code !== 'unauthorized' && error.code !== 'auth_not_configured') {
        notify(error.message, 'danger');
      }
    } finally {
      setBusyAction('');
    }
  };

  const simulateBatteryGuard = async (percentage: number) => {
    setBusyAction(`bg-sim-${percentage}`);
    try {
      const result = await apiSend<BatteryGuardSimulateResponse>(
        'POST',
        '/api/system/battery-guard/simulate',
        { percentage, plugged: 'UNPLUGGED', status: 'DISCHARGING', dry_run: true }
      );
      setBgSimulation(result);
      notify(`Simulated ${percentage}% (Dry Run): ${result.tier} → ${result.action}`, 'info');
    } catch (error) {
      if (error instanceof ApiError && error.code !== 'unauthorized' && error.code !== 'auth_not_configured') {
        notify(error.message, 'danger');
      }
    } finally {
      setBusyAction('');
    }
  };

  const resumeBatteryGuard = async () => {
    setBusyAction('bg-resume');
    try {
      const updated = await apiSend<BatteryGuardStatus>('POST', '/api/system/battery-guard/resume');
      setBatteryGuard(updated);
      hydrateBatteryGuardDrafts(updated, false);
      notify('Battery Guard lock cleared. Services may start again.', 'ok');
      await load();
    } catch (error) {
      if (error instanceof ApiError && error.code !== 'unauthorized' && error.code !== 'auth_not_configured') {
        notify(error.message, 'danger');
      }
    } finally {
      setBusyAction('');
    }
  };

  const guard = telemetry?.thermal_guard;
  const guardTone = guard?.state === 'critical' ? 'danger' : guard?.state === 'warning' ? 'warn' : 'ok';
  const events = thermalEvents?.events || [];
  const bgTierLabel =
    batteryGuard?.current_tier === 'tier3_shutdown'
      ? 'Tier 3 · Shutdown'
      : batteryGuard?.current_tier === 'tier2_stop_all'
        ? 'Tier 2 · Stop All'
        : batteryGuard?.current_tier === 'tier1_shed'
          ? 'Tier 1 · Shed Load'
          : 'Normal';
  const bgTierTone =
    batteryGuard?.current_tier === 'tier3_shutdown' || batteryGuard?.current_tier === 'tier2_stop_all'
      ? 'danger'
      : batteryGuard?.current_tier === 'tier1_shed'
        ? 'warn'
        : 'ok';
  const telegramConfigured = Boolean(batteryGuard?.channels.telegram?.configured);
  const discordConfigured = Boolean(batteryGuard?.channels.discord?.configured);
  const ntfyConfigured = Boolean(batteryGuard?.channels.ntfy?.configured);
  const webhookConfigured = Boolean(batteryGuard?.channels.webhook?.configured);

  return (
    <div className="min-w-0 space-y-4">
      {errors.length > 0 && <ErrorNote message={errors[0]} onRetry={() => void load()} />}

      <div className="grid min-w-0 grid-cols-1 gap-4 xl:grid-cols-2">
        <Card
          title="Primary Host Telemetry"
          subtitle={telemetry?.host_model || 'Samsung Galaxy A51 (SM-A515F)'}
          icon="thermometer"
          right={guard ? <Badge tone={guardTone}>Thermal Guard · {guard.state}</Badge> : undefined}
        >
          {telemetry ? (
            <div className="space-y-4">
              <div className="grid min-w-0 grid-cols-2 gap-2 sm:grid-cols-4">
                <Stat label="Battery" value={`${telemetry.battery.percentage.toFixed(0)}%`} tone="ok" />
                <Stat label="Temperature" value={`${telemetry.battery.temperature_c.toFixed(1)}°C`} tone={guardTone === 'ok' ? 'ink' : guardTone} />
                <Stat label="Charging" value={titleCase(telemetry.battery.status)} />
                <Stat label="Uptime" value={formatDuration(telemetry.uptime_seconds)} />
              </div>
              <div className="grid min-w-0 grid-cols-1 gap-3 sm:grid-cols-2">
                <div className="min-w-0 rounded-xl border border-line bg-panel/70 p-3">
                  <div className="flex items-center justify-between gap-2 text-xs">
                    <span className="text-muted">RAM Usage</span>
                    <span className="whitespace-nowrap font-mono tabular-nums text-ink">
                      {telemetry.memory.used_mb.toFixed(0)} / {telemetry.memory.total_mb.toFixed(0)} MB ·{' '}
                      {telemetry.memory.percent.toFixed(1)}%
                    </span>
                  </div>
                  <ProgressBar className="mt-2" percent={telemetry.memory.percent} tone={telemetry.memory.percent > 85 ? 'warn' : 'teal'} />
                  <div className="mt-1 text-[11px] text-faint">
                    Available {telemetry.memory.available_mb.toFixed(0)} MB
                  </div>
                </div>
                <div className="min-w-0 rounded-xl border border-line bg-panel/70 p-3">
                  <div className="flex items-center justify-between gap-2 text-xs">
                    <span className="text-muted">ROM Usage</span>
                    <span className="whitespace-nowrap font-mono tabular-nums text-ink">
                      {telemetry.storage.used_gb.toFixed(1)} / {telemetry.storage.total_gb.toFixed(1)} GB ·{' '}
                      {telemetry.storage.percent.toFixed(1)}%
                    </span>
                  </div>
                  <ProgressBar className="mt-2" percent={telemetry.storage.percent} tone={telemetry.storage.percent > 85 ? 'warn' : 'teal'} />
                  <div className="mt-1 text-[11px] text-faint">
                    Free {telemetry.storage.free_gb.toFixed(1)} GB
                  </div>
                </div>
              </div>
              <div className="min-w-0">
                <div className="mb-2 flex items-center justify-between gap-2">
                  <span className="text-xs font-semibold uppercase tracking-wider text-faint">Thermal Guard History</span>
                  <span className="whitespace-nowrap font-mono text-[11px] tabular-nums text-faint">{thermalEvents?.count ?? 0} events</span>
                </div>
                {events.length === 0 ? (
                  <p className="rounded-xl border border-dashed border-line2 px-3 py-3 text-xs text-faint">
                    No Thermal Guard warning or critical events recorded.
                  </p>
                ) : (
                  <ul className="space-y-1.5">
                    {events.slice(0, 6).map((event) => (
                      <li
                        key={event.id}
                        className="flex min-w-0 items-center justify-between gap-2 rounded-xl border border-line bg-panel/70 px-3 py-2 text-xs"
                      >
                        <div className="min-w-0">
                          <div className="truncate text-ink">{event.message}</div>
                          <div className="font-mono text-[10px] tabular-nums text-faint">
                            {formatShortDateTime(event.timestamp_utc)} · {event.temperature_c.toFixed(1)}°C
                          </div>
                        </div>
                        <Badge tone={event.state === 'critical' ? 'danger' : 'warn'}>{event.state}</Badge>
                      </li>
                    ))}
                  </ul>
                )}
              </div>
            </div>
          ) : (
            <EmptyState icon="thermometer" title="Loading Primary Host telemetry…" />
          )}
        </Card>

        <Card
          title="Cache Quota"
          subtitle="Disk usage versus configured Cache Quota budgets"
          icon="harddrive"
          right={
            <Button
              size="sm"
              tone="danger"
              icon="trash"
              onClick={() => void purgeCaches()}
              disabled={busyAction === 'purge'}
            >
              {busyAction === 'purge' ? 'Purging…' : 'Purge Caches'}
            </Button>
          }
        >
          {caches ? (
            <div className="space-y-3">
              <div className="flex min-w-0 flex-wrap items-center justify-between gap-2 text-xs text-muted">
                <span className="whitespace-nowrap font-mono tabular-nums">
                  Total {formatBytes(caches.total_used_bytes)} / {formatBytes(caches.total_quota_bytes)}
                </span>
                <Badge tone={caches.over_quota ? 'warn' : 'ok'}>{caches.over_quota ? 'Over Quota' : 'Within Quota'}</Badge>
              </div>
              {caches.categories.map((category) => (
                <div key={category.name} className="min-w-0">
                  <div className="flex min-w-0 items-center justify-between gap-2 text-xs">
                    <span className="truncate text-muted">{CACHE_LABELS[category.name] || category.name}</span>
                    <span className="whitespace-nowrap font-mono tabular-nums text-ink">
                      {category.used_mb.toFixed(1)} / {category.quota_mb.toFixed(1)} MB · {category.percent.toFixed(1)}%
                    </span>
                  </div>
                  <ProgressBar
                    className="mt-1"
                    percent={Math.min(100, category.percent)}
                    tone={category.over_quota ? 'danger' : category.percent > 80 ? 'warn' : 'teal'}
                  />
                  <div className="mt-0.5 flex justify-between text-[10px] text-faint">
                    <span>{category.file_count} files</span>
                    {category.over_quota && <span className="text-rose">over_quota</span>}
                  </div>
                </div>
              ))}
            </div>
          ) : (
            <EmptyState icon="harddrive" title="Loading Cache Quota report…" />
          )}
        </Card>
      </div>

      <Card
        title="Theme & OLED Burn-In Protection"
        subtitle="3 OLED-conscious themes · OLED Pixel Shift · Auto-Dim · Screen Timeout · Keep Awake Window"
        icon="moon"
      >
        <div className="mb-3">
          <div className="mb-1.5 text-xs font-semibold uppercase tracking-wider text-faint">OLED Theme</div>
          <div className="grid min-w-0 grid-cols-1 gap-2 sm:grid-cols-3">
            {THEME_OPTIONS.map((option) => {
              const selected = resolveThemeName(themePreview) === option.value;
              return (
                <button
                  key={option.value}
                  type="button"
                  onClick={() => void selectTheme(option.value)}
                  className={`min-w-0 rounded-xl border p-2.5 text-left transition-colors ${
                    selected
                      ? 'border-accent bg-surface2'
                      : 'border-line bg-tile hover:border-line2'
                  }`}
                >
                  <div className="mb-2 flex h-7 min-w-0 overflow-hidden rounded-md border border-line">
                    {option.colors.map((color, index) => (
                      <span
                        key={`${option.value}-${index}`}
                        className="h-full flex-1"
                        style={{ background: color }}
                      />
                    ))}
                  </div>
                  <div className="flex min-w-0 items-center justify-between gap-2">
                    <span className="truncate text-xs font-semibold text-ink">{option.name}</span>
                    {selected && <Icon name="check" size={13} className="shrink-0 text-accent" />}
                  </div>
                  <div className="mt-0.5 flex min-w-0 items-center justify-between gap-2 text-[10px] text-muted">
                    <span className="truncate">{option.note}</span>
                    <span className="shrink-0 font-mono text-faint">[{option.value}]</span>
                  </div>
                </button>
              );
            })}
          </div>
          {resolveThemeName(themePreview) !== resolveThemeName(prefs.theme) && (
            <p className="mt-1.5 text-[11px] text-amber">
              Local preview active — Unlock a Bearer token to persist this theme.
            </p>
          )}
        </div>
        <div className="grid min-w-0 grid-cols-1 gap-4 lg:grid-cols-3">
          <div className="min-w-0 lg:col-span-2">
            <div className="mb-2 text-xs font-medium text-muted">Screen Timeout selector</div>
            <div className="flex flex-wrap gap-2">
              {TIMEOUT_PRESETS.map((preset) => {
                const active = display?.baseline_timeout_ms === preset.ms;
                return (
                  <button
                    key={preset.label}
                    type="button"
                    disabled={busyAction === 'timeout'}
                    onClick={() => void setTimeoutValue(preset.ms)}
                    className={`min-w-[64px] rounded-xl border px-3 py-2 text-sm font-semibold transition-colors ${
                      active
                        ? 'border-accent/50 bg-accent/15 text-accent'
                        : 'border-line2 bg-surface2 text-muted hover:text-ink'
                    }`}
                  >
                    {preset.label}
                  </button>
                );
              })}
            </div>
            <div className="mt-3 flex flex-wrap items-center gap-2">
              <Button tone="primary" icon="zap" onClick={() => void extendKeepAwake()} disabled={busyAction === 'keep-awake'}>
                +10 min Keep Awake Window
              </Button>
              {display?.keep_awake_active && (
                <>
                  <Badge tone="teal">
                    <Icon name="timer" size={12} /> {formatDuration(keepAwakeRemaining)}
                  </Badge>
                  <Button tone="ghost" onClick={() => void cancelKeepAwake()} disabled={busyAction === 'keep-awake'}>
                    Cancel Keep Awake
                  </Button>
                </>
              )}
              <span className="text-[11px] text-faint">
                {display ? `Current Screen Timeout ${Math.round(display.timeout_ms / 1000)}s` : 'Loading…'}
                {display?.adb_permission_ready ? ' · ADB permission ready' : ' · ADB fallback mode'}
              </span>
            </div>
          </div>

          <div className="min-w-0 space-y-3 rounded-xl border border-line bg-panel/70 p-3">
            <div className="flex items-center justify-between gap-2">
              <div className="min-w-0">
                <div className="text-sm font-medium text-ink">OLED Pixel Shift</div>
                <div className="text-[11px] text-faint">Subtle drift after 5 min awake</div>
              </div>
              <Toggle
                checked={prefs.oled_pixel_shift}
                onChange={(next) => void savePrefs({ oled_pixel_shift: next })}
                label="OLED Pixel Shift"
              />
            </div>
            <div className="flex items-center justify-between gap-2">
              <div className="min-w-0">
                <div className="text-sm font-medium text-ink">Auto-Dim</div>
                <div className="text-[11px] text-faint">Low-glare overlay for dark rooms</div>
              </div>
              <Toggle
                checked={prefs.auto_dim_enabled}
                onChange={(next) => void savePrefs({ auto_dim_enabled: next })}
                label="Auto-Dim"
              />
            </div>
            <div className="min-w-0">
              <div className="flex items-center justify-between gap-2 text-[11px] text-muted">
                <span>Dim Level</span>
                <span className="font-mono tabular-nums text-ink">{Math.round(autoDimDraft * 100)}%</span>
              </div>
              <input
                type="range"
                min={0.35}
                max={0.95}
                step={0.01}
                value={autoDimDraft}
                onChange={(event) => setAutoDimDraft(Number(event.target.value))}
                onPointerUp={() => void savePrefs({ auto_dim_level: autoDimDraft })}
                onTouchEnd={() => void savePrefs({ auto_dim_level: autoDimDraft })}
                onKeyUp={() => void savePrefs({ auto_dim_level: autoDimDraft })}
                className="mt-2 w-full"
                style={{ accentColor: 'var(--accent-primary)' }}
                aria-label="Auto-Dim level"
              />
            </div>
          </div>
        </div>
      </Card>

      <Card
        title="3-Tier Phone Battery Guard & Notification Channels"
        subtitle="Phone-only protection (never touches PC or Media Laptop) · Alert channels optional and disabled by default"
        icon="shield"
        right={
          <Badge tone={bgTierTone}>
            <Icon name="battery" size={12} /> {bgTierLabel}
          </Badge>
        }
      >
        <div className="space-y-3">
          {batteryGuard?.manual_start_required && (
            <div className="flex min-w-0 flex-wrap items-center justify-between gap-2 rounded-xl border border-amber/40 bg-amber/10 px-3 py-2 text-xs text-amber">
              <div className="min-w-0">
                <div className="font-semibold">Battery Guard manual lockout is active</div>
                <div className="text-[11px] opacity-90">
                  All Services are held off until you explicitly resume (even if the charger is plugged in).
                </div>
              </div>
              <Button
                size="sm"
                tone="warn"
                icon="power"
                disabled={busyAction === 'bg-resume'}
                onClick={() => void resumeBatteryGuard()}
              >
                {busyAction === 'bg-resume' ? 'Resuming…' : 'Manual Resume Services'}
              </Button>
            </div>
          )}

          <div className="grid min-w-0 grid-cols-1 gap-2 sm:grid-cols-3">
            <div
              className="skylight-tile min-w-0 px-2.5 py-2"
              style={{ '--tile-accent': 'var(--status-warn)' } as CSSProperties}
            >
              <div className="text-[11px] font-semibold text-ink">
                Tier 1 · &lt; {Math.round(Number(bgTier1) || 65)}%
              </div>
              <div className="mt-0.5 text-[10.5px] leading-snug text-muted">
                Alert + shut down non-essential Services:{' '}
                <span className="font-mono text-[10px] text-ink">cctv-bridge, go2rtc, net-monitor, backup-sync</span>
              </div>
            </div>
            <div
              className="skylight-tile min-w-0 px-2.5 py-2"
              style={{ '--tile-accent': 'var(--status-danger)' } as CSSProperties}
            >
              <div className="text-[11px] font-semibold text-ink">
                Tier 2 · &lt;= {Math.round(Number(bgTier2) || 50)}%
              </div>
              <div className="mt-0.5 text-[10.5px] leading-snug text-muted">
                Alert + shut down ALL Services and require manual restart.
              </div>
            </div>
            <div
              className="skylight-tile min-w-0 px-2.5 py-2"
              style={{ '--tile-accent': 'var(--status-danger)' } as CSSProperties}
            >
              <div className="text-[11px] font-semibold text-ink">
                Tier 3 · &lt;= {Math.round(Number(bgTier3) || 40)}%
              </div>
              <div className="mt-0.5 text-[10.5px] leading-snug text-muted">
                Urgent SOS + lock all Services off + attempt phone power-off (gracefully stays idle if Android blocks it).
              </div>
            </div>
          </div>

          <div className="grid min-w-0 grid-cols-1 gap-3 rounded-xl border border-line bg-tile p-3 sm:grid-cols-2 lg:grid-cols-4">
            <div className="flex items-center justify-between gap-2">
              <div>
                <div className="text-xs font-medium text-ink">Battery Guard Enabled</div>
                <div className="text-[10px] text-faint">Phone-only policy</div>
              </div>
              <Toggle checked={bgEnabled} onChange={setBgEnabled} label="Battery Guard Enabled" />
            </div>
            <div className="flex items-center justify-between gap-2">
              <div>
                <div className="text-xs font-medium text-ink">Only When Discharging</div>
                <div className="text-[10px] text-faint">Ignore while charging</div>
              </div>
              <Toggle checked={bgOnlyDischarging} onChange={setBgOnlyDischarging} label="Only when discharging" />
            </div>
            <div className="flex items-center justify-between gap-2">
              <div>
                <div className="text-xs font-medium text-ink">Attempt Device Poweroff</div>
                <div className="text-[10px] text-faint">Tier 3 – non-fatal</div>
              </div>
              <Toggle checked={bgAttemptPoweroff} onChange={setBgAttemptPoweroff} label="Attempt device poweroff" />
            </div>
            <div className="grid grid-cols-3 gap-1.5">
              <Field label="Tier 1 %">
                <input
                  type="number"
                  min={1}
                  max={100}
                  value={bgTier1}
                  onChange={(event) => setBgTier1(event.target.value)}
                  className="w-full px-1.5 py-1 font-mono text-xs"
                />
              </Field>
              <Field label="Tier 2 %">
                <input
                  type="number"
                  min={1}
                  max={100}
                  value={bgTier2}
                  onChange={(event) => setBgTier2(event.target.value)}
                  className="w-full px-1.5 py-1 font-mono text-xs"
                />
              </Field>
              <Field label="Tier 3 %">
                <input
                  type="number"
                  min={1}
                  max={100}
                  value={bgTier3}
                  onChange={(event) => setBgTier3(event.target.value)}
                  className="w-full px-1.5 py-1 font-mono text-xs"
                />
              </Field>
            </div>
            <div className="sm:col-span-2 lg:col-span-4">
              <Field label="Non-Essential Services (comma separated)">
                <input
                  value={bgNonEssential}
                  onChange={(event) => setBgNonEssential(event.target.value)}
                  className="w-full font-mono text-xs"
                />
              </Field>
            </div>
          </div>

          <div className="rounded-xl border border-line bg-tile p-3">
            <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
              <div>
                <div className="text-xs font-semibold uppercase tracking-wider text-ink">Multi-Channel Alerts</div>
                <div className="text-[10.5px] text-muted">
                  Optional · disabled by default · raw secrets are never displayed after saving
                </div>
              </div>
              <div className="flex flex-wrap items-center gap-1.5">
                {(['telegram', 'discord', 'ntfy', 'webhook', 'termux_local'] as const).map((channel) => (
                  <Badge key={channel} tone={channelEnabled[channel] ? 'teal' : 'muted'}>
                    {channel === 'termux_local' ? 'Local Android' : channel}
                  </Badge>
                ))}
              </div>
            </div>

            <div className="grid min-w-0 grid-cols-1 gap-3 lg:grid-cols-2">
              <div className="min-w-0 rounded-lg border border-line bg-panel p-2.5">
                <div className="mb-2 flex items-center justify-between gap-2">
                  <span className="text-xs font-semibold text-ink">Telegram</span>
                  <Toggle
                    checked={Boolean(channelEnabled.telegram)}
                    onChange={(next) => setChannelEnabled((current) => ({ ...current, telegram: next }))}
                    label="Telegram alerts"
                  />
                </div>
                <div className="grid grid-cols-1 gap-1.5 sm:grid-cols-2">
                  <Field label="Bot Token">
                    <input
                      type="password"
                      autoComplete="off"
                      value={telegramBotToken}
                      onChange={(event) => setTelegramBotToken(event.target.value)}
                      placeholder={telegramConfigured ? ENCRYPTED_SECRET_PLACEHOLDER : 'Bot Token (optional)'}
                      className="w-full font-mono text-xs"
                    />
                  </Field>
                  <Field label="Chat ID">
                    <input
                      type="password"
                      autoComplete="off"
                      value={telegramChatId}
                      onChange={(event) => setTelegramChatId(event.target.value)}
                      placeholder={telegramConfigured ? ENCRYPTED_SECRET_PLACEHOLDER : 'Chat ID (optional)'}
                      className="w-full font-mono text-xs"
                    />
                  </Field>
                </div>
              </div>

              <div className="min-w-0 rounded-lg border border-line bg-panel p-2.5">
                <div className="mb-2 flex items-center justify-between gap-2">
                  <span className="text-xs font-semibold text-ink">Discord</span>
                  <Toggle
                    checked={Boolean(channelEnabled.discord)}
                    onChange={(next) => setChannelEnabled((current) => ({ ...current, discord: next }))}
                    label="Discord alerts"
                  />
                </div>
                <Field label="Webhook URL">
                  <input
                    type="password"
                    autoComplete="off"
                    value={discordWebhookUrl}
                    onChange={(event) => setDiscordWebhookUrl(event.target.value)}
                    placeholder={discordConfigured ? ENCRYPTED_SECRET_PLACEHOLDER : 'Discord Webhook URL (optional)'}
                    className="w-full font-mono text-xs"
                  />
                </Field>
              </div>

              <div className="min-w-0 rounded-lg border border-line bg-panel p-2.5">
                <div className="mb-2 flex items-center justify-between gap-2">
                  <span className="text-xs font-semibold text-ink">ntfy</span>
                  <Toggle
                    checked={Boolean(channelEnabled.ntfy)}
                    onChange={(next) => setChannelEnabled((current) => ({ ...current, ntfy: next }))}
                    label="ntfy alerts"
                  />
                </div>
                <div className="grid grid-cols-1 gap-1.5 sm:grid-cols-3">
                  <Field label="Server URL">
                    <input
                      value={ntfyServerUrl}
                      onChange={(event) => setNtfyServerUrl(event.target.value)}
                      placeholder="https://ntfy.sh"
                      className="w-full font-mono text-xs"
                    />
                  </Field>
                  <Field label="Topic">
                    <input
                      type="password"
                      autoComplete="off"
                      value={ntfyTopic}
                      onChange={(event) => setNtfyTopic(event.target.value)}
                      placeholder={ntfyConfigured ? ENCRYPTED_SECRET_PLACEHOLDER : 'Topic'}
                      className="w-full font-mono text-xs"
                    />
                  </Field>
                  <Field label="Token (optional)">
                    <input
                      type="password"
                      autoComplete="off"
                      value={ntfyToken}
                      onChange={(event) => setNtfyToken(event.target.value)}
                      placeholder={ntfyConfigured ? ENCRYPTED_SECRET_PLACEHOLDER : 'Token (optional)'}
                      className="w-full font-mono text-xs"
                    />
                  </Field>
                </div>
              </div>

              <div className="min-w-0 rounded-lg border border-line bg-panel p-2.5">
                <div className="mb-2 flex items-center justify-between gap-2">
                  <span className="text-xs font-semibold text-ink">Generic Webhook</span>
                  <Toggle
                    checked={Boolean(channelEnabled.webhook)}
                    onChange={(next) => setChannelEnabled((current) => ({ ...current, webhook: next }))}
                    label="Generic webhook alerts"
                  />
                </div>
                <div className="grid grid-cols-1 gap-1.5 sm:grid-cols-2">
                  <Field label="URL">
                    <input
                      type="password"
                      autoComplete="off"
                      value={webhookUrl}
                      onChange={(event) => setWebhookUrl(event.target.value)}
                      placeholder={webhookConfigured ? ENCRYPTED_SECRET_PLACEHOLDER : 'Webhook URL (optional)'}
                      className="w-full font-mono text-xs"
                    />
                  </Field>
                  <Field label="Auth Header (optional)">
                    <input
                      type="password"
                      autoComplete="off"
                      value={webhookAuthHeader}
                      onChange={(event) => setWebhookAuthHeader(event.target.value)}
                      placeholder={webhookConfigured ? ENCRYPTED_SECRET_PLACEHOLDER : 'e.g. Bearer token'}
                      className="w-full font-mono text-xs"
                    />
                  </Field>
                </div>
                <p className="mt-1 text-[10px] text-faint">Works with WhatsApp bridges, n8n, and Gotify.</p>
              </div>
            </div>

            <div className="mt-2 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-line bg-panel px-2.5 py-2">
              <div>
                <div className="text-xs font-medium text-ink">Local Android Notification</div>
                <div className="text-[10px] text-faint">
                  Uses <code className="font-mono text-ink">termux-notification</code> on the Primary Host
                </div>
              </div>
              <Toggle
                checked={Boolean(channelEnabled.termux_local)}
                onChange={(next) => setChannelEnabled((current) => ({ ...current, termux_local: next }))}
                label="Local Android notification"
              />
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <Button
              tone="primary"
              icon="check"
              onClick={() => void saveBatteryGuard()}
              disabled={busyAction === 'bg-save'}
            >
              {busyAction === 'bg-save' ? 'Saving…' : 'Save Battery Guard'}
            </Button>
            <Button
              icon="bell"
              onClick={() => void testBatteryGuardNotification()}
              disabled={busyAction === 'bg-test'}
            >
              {busyAction === 'bg-test' ? 'Testing…' : 'Test Notification'}
            </Button>
            {(
              [
                { pct: 62, label: 'Simulate 62%' },
                { pct: 48, label: 'Simulate 48%' },
                { pct: 38, label: 'Simulate 38%' },
              ] as const
            ).map((item) => (
              <Button
                key={item.pct}
                size="sm"
                tone="ghost"
                icon="gauge"
                onClick={() => void simulateBatteryGuard(item.pct)}
                disabled={busyAction === `bg-sim-${item.pct}`}
              >
                {item.label} (Dry Run)
              </Button>
            ))}
          </div>

          {bgSimulation && (
            <div className="rounded-lg border border-line bg-tile px-3 py-2 text-[11px] text-muted">
              <span className="font-semibold text-ink">Dry Run result:</span> tier{' '}
              <span className="font-mono text-accent">{bgSimulation.tier}</span> · action{' '}
              <span className="font-mono text-ink">{bgSimulation.action}</span> · manual lock{' '}
              <span className="font-mono text-ink">{String(bgSimulation.manual_start_required)}</span> · would notify{' '}
              <span className="font-mono text-ink">{String(bgSimulation.would_notify)}</span> · would poweroff{' '}
              <span className="font-mono text-ink">{String(bgSimulation.would_poweroff)}</span>
              {bgSimulation.poweroff_result ? (
                <>
                  {' '}
                  · poweroff result <span className="font-mono text-amber">{bgSimulation.poweroff_result}</span>
                </>
              ) : null}
            </div>
          )}

          {bgTestResult && (
            <div className="rounded-lg border border-line bg-tile px-3 py-2 text-[11px] text-muted">
              <span className="font-semibold text-ink">Test Notification:</span> {bgTestResult.message}{' '}
              <div className="mt-1 flex flex-wrap gap-1.5">
                {Object.entries(bgTestResult.results || {}).map(([channel, result]) => (
                  <span
                    key={channel}
                    className={`rounded-full border px-2 py-0.5 text-[10px] font-semibold ${
                      result.sent
                        ? 'border-emerald/30 bg-emerald/10 text-emerald'
                        : 'border-line2 bg-panel text-muted'
                    }`}
                  >
                    {channel}: {result.detail}
                  </span>
                ))}
              </div>
            </div>
          )}
        </div>
      </Card>

      <Card
        title="Service Registry Editor"
        subtitle="Add, edit, reorder, or remove Service Registry entries"
        icon="server"
        right={
          <Button size="sm" tone="primary" icon="plus" onClick={openCreateService}>
            Add Service
          </Button>
        }
      >
        {sortedServices.length === 0 ? (
          <EmptyState icon="server" title="No Service Registry entries" />
        ) : (
          <div className="space-y-2">
            {sortedServices.map((service, index) => (
              <div key={service.id} className="min-w-0 rounded-2xl border border-line bg-panel/70 p-3">
                <div className="flex min-w-0 flex-wrap items-center justify-between gap-2">
                  <div className="min-w-0">
                    <div className="flex min-w-0 flex-wrap items-center gap-1.5">
                      <span className="truncate text-sm font-semibold text-ink">{service.name}</span>
                      <Badge tone="muted">{service.id}</Badge>
                      {service.read_only && <Badge tone="muted">Read-only</Badge>}
                      <Badge tone={service.enabled ? 'teal' : 'muted'}>{service.enabled ? 'Enabled' : 'Disabled'}</Badge>
                    </div>
                    <div className="mt-1 truncate text-[11px] text-faint">
                      {service.host} · {service.cluster} · {service.probe_type.toUpperCase()} {service.probe_target}
                      {service.open_url ? ` · ${service.open_url}` : ''}
                    </div>
                  </div>
                  <div className="flex shrink-0 flex-wrap items-center gap-1.5">
                    <Button
                      size="sm"
                      tone="ghost"
                      icon="chevronUp"
                      title="Move up"
                      disabled={index === 0 || busyAction === 'service-reorder'}
                      onClick={() => void moveService(service, -1)}
                    />
                    <Button
                      size="sm"
                      tone="ghost"
                      icon="chevronDown"
                      title="Move down"
                      disabled={index === sortedServices.length - 1 || busyAction === 'service-reorder'}
                      onClick={() => void moveService(service, 1)}
                    />
                    <Button size="sm" icon="edit" onClick={() => openEditService(service)}>
                      Edit
                    </Button>
                    <Button
                      size="sm"
                      tone="danger"
                      icon="trash"
                      disabled={service.read_only}
                      onClick={() => void deleteService(service)}
                      title={service.read_only ? 'Read-only metadata cannot be deleted' : 'Delete'}
                    />
                  </div>
                </div>
              </div>
            ))}
          </div>
        )}
      </Card>

      <Card
        title="Backup Schedules & Portable Snapshots"
        subtitle="Phone & Settings → Backups · 2-way synced with Home Agent"
        icon="harddrive"
        right={
          <div className="flex flex-wrap items-center gap-2">
            {backupStatus && (
              <Badge tone={backupStatus.stale ? 'warn' : 'ok'}>
                {backupStatus.stale ? 'Stale > 24h' : 'Fresh'}
              </Badge>
            )}
            {agentSync && (
              <Badge tone="teal">
                Agent Sync rev {agentSync.revision} · {agentSync.updated_by}
              </Badge>
            )}
          </div>
        }
      >
        <div className="space-y-4">
          <div className="flex min-w-0 flex-wrap items-center justify-between gap-2 rounded-xl border border-line bg-panel/70 p-3 text-xs text-muted">
            <div className="flex min-w-0 flex-wrap items-center gap-x-4 gap-y-1">
              <span>
                Enabled: <span className="font-mono tabular-nums text-ink">{backupStatus?.enabled_count ?? 0}</span>
              </span>
              <span>
                Last success:{' '}
                <span className="font-mono tabular-nums text-ink">{formatShortDateTime(backupStatus?.last_success_utc)}</span>
              </span>
              <span>
                Snapshots: <span className="font-mono tabular-nums text-ink">{backupStatus?.snapshot_count ?? 0}</span> ·{' '}
                {formatBytes(backupStatus?.storage_bytes ?? 0)}
              </span>
            </div>
            <div className="flex min-w-0 flex-wrap items-center gap-2">
              <a
                href="/api/agent/openapi.json"
                target="_blank"
                rel="noreferrer"
                className="inline-flex items-center gap-1 text-accent underline underline-offset-2"
              >
                <Icon name="external" size={12} /> Hermes-ready OpenAPI
              </a>
              <Button
                size="sm"
                icon="copy"
                onClick={() => void copyValue(`${window.location.origin}/api/agent/openapi.json`, 'OpenAPI URL')}
              >
                Copy URL
              </Button>
            </div>
          </div>

          {agentSync && (
            <div className="flex min-w-0 flex-wrap items-center gap-x-4 gap-y-1 text-[11px] text-faint">
              <span>
                Canonical revision <span className="font-mono tabular-nums text-muted">{agentSync.revision}</span>
              </span>
              <span>
                Updated by <span className="text-muted">{agentSync.updated_by}</span>
              </span>
              <span className="font-mono tabular-nums">Updated {formatShortDateTime(agentSync.updated_at_utc)}</span>
              <span>
                Active schedules <span className="font-mono tabular-nums text-muted">{agentSync.enabled_count}</span>
              </span>
            </div>
          )}

          <div className="grid min-w-0 grid-cols-1 gap-3">
            {(schedulesData?.schedules || []).map((schedule) => {
              const draft = scheduleDrafts[schedule.id] || draftFromSchedule(schedule);
              return (
                <div key={schedule.id} className="min-w-0 rounded-2xl border border-line bg-panel/70 p-3">
                  <div className="flex min-w-0 flex-wrap items-center justify-between gap-2">
                    <div className="min-w-0">
                      <div className="flex min-w-0 flex-wrap items-center gap-2">
                        <span className="truncate text-sm font-semibold text-ink">{schedule.name}</span>
                        <Badge tone="muted">{schedule.id}</Badge>
                        <Badge tone={schedule.host_role === 'worker' ? 'teal' : 'muted'}>
                          {schedule.host_role === 'worker' ? 'Worker Host' : 'Intermittent Host'}
                        </Badge>
                        <Badge tone="muted">{schedule.scope === 'portable_snapshot' ? 'Portable Snapshot' : 'Dashboard State'}</Badge>
                      </div>
                      <div className="mt-1 text-[11px] text-faint">
                        Next trigger {formatShortDateTime(schedule.next_trigger_utc)}
                      </div>
                    </div>
                    <div className="flex shrink-0 flex-wrap items-center gap-2">
                      <Toggle
                        checked={draft.enabled}
                        onChange={(next) => void toggleScheduleEnabled(schedule, next)}
                        label={`Enable ${schedule.name}`}
                      />
                      <Button
                        size="sm"
                        tone="primary"
                        icon="play"
                        onClick={() => void runBackupNow(schedule, false)}
                        disabled={busyAction === `run-${schedule.id}`}
                      >
                        {busyAction === `run-${schedule.id}` ? 'Running…' : 'Run Backup Now'}
                      </Button>
                      <Button
                        size="sm"
                        tone="ghost"
                        onClick={() => void runBackupNow(schedule, true)}
                        disabled={busyAction === `run-${schedule.id}`}
                      >
                        Dry Run
                      </Button>
                    </div>
                  </div>

                  <div className="mt-3 grid min-w-0 grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
                    <Field label="Times (HH:MM, comma separated)">
                      <input
                        value={draft.times}
                        onChange={(event) => updateDraft(schedule.id, { times: event.target.value })}
                        placeholder="11:00, 19:00, 23:00"
                        className="w-full font-mono text-xs"
                      />
                    </Field>
                    <Field label="Interval (minutes)">
                      <input
                        type="number"
                        min={1}
                        max={10080}
                        value={draft.interval_minutes}
                        onChange={(event) => updateDraft(schedule.id, { interval_minutes: event.target.value })}
                        placeholder="Blank for fixed times"
                        className="w-full font-mono text-xs"
                      />
                    </Field>
                    <Field label="Retention Count">
                      <input
                        type="number"
                        min={1}
                        max={365}
                        value={draft.retention_count}
                        onChange={(event) => updateDraft(schedule.id, { retention_count: event.target.value })}
                        className="w-full font-mono text-xs"
                      />
                    </Field>
                    <Field label="Transport">
                      <select
                        value={draft.transport}
                        onChange={(event) =>
                          updateDraft(schedule.id, { transport: event.target.value as ScheduleDraft['transport'] })
                        }
                        className="w-full text-xs"
                      >
                        <option value="local_copy">local_copy</option>
                        <option value="rsync_ssh">rsync_ssh</option>
                        <option value="smb">smb</option>
                      </select>
                    </Field>
                    <Field label="Target Host">
                      <input
                        value={draft.target_host}
                        onChange={(event) => updateDraft(schedule.id, { target_host: event.target.value })}
                        placeholder="192.0.2.50"
                        className="w-full font-mono text-xs"
                      />
                    </Field>
                    <Field label="Target Path">
                      <input
                        value={draft.target_path}
                        onChange={(event) => updateDraft(schedule.id, { target_path: event.target.value })}
                        placeholder="/mnt/backups"
                        className="w-full font-mono text-xs"
                      />
                    </Field>
                    <div className="flex items-end gap-4 pb-1 sm:col-span-2">
                      <label className="flex items-center gap-2 text-xs text-muted">
                        <Toggle
                          checked={draft.include_encrypted_env}
                          onChange={(next) => updateDraft(schedule.id, { include_encrypted_env: next })}
                          label="Include encrypted env"
                        />
                        Include encrypted env (plaintext .env always excluded)
                      </label>
                      <Button
                        size="sm"
                        tone="primary"
                        icon="check"
                        onClick={() => void saveScheduleDraft(schedule)}
                        disabled={busyAction === `schedule-${schedule.id}`}
                      >
                        Save Schedule
                      </Button>
                    </div>
                  </div>
                </div>
              );
            })}
          </div>

          <div className="min-w-0">
            <div className="mb-2 flex items-center justify-between gap-2">
              <h3 className="text-xs font-semibold uppercase tracking-widest text-accent">Portable Snapshots</h3>
              <span className="font-mono text-[11px] tabular-nums text-faint">{snapshotsData?.count ?? 0} staged</span>
            </div>
            {snapshotsData && snapshotsData.snapshots.length > 0 ? (
              <div className="space-y-2">
                {snapshotsData.snapshots.map((snapshot) => (
                  <div
                    key={snapshot.filename}
                    className="flex min-w-0 flex-wrap items-center justify-between gap-2 rounded-xl border border-line bg-panel/70 px-3 py-2 text-xs"
                  >
                    <div className="min-w-0">
                      <div className="truncate font-mono text-ink">{snapshot.filename}</div>
                      <div className="truncate text-[11px] text-faint">
                        {formatShortDateTime(snapshot.created_at_utc)} · {formatBytes(snapshot.size_bytes)} ·{' '}
                        {snapshot.schedule_id || snapshot.scope || 'snapshot'}
                      </div>
                      <div className="mt-1 flex flex-wrap gap-1">
                        {snapshot.manifest_sections.map((section) => (
                          <span key={section} className="chip text-[10px]">
                            {section}
                          </span>
                        ))}
                      </div>
                    </div>
                    <div className="flex shrink-0 items-center gap-2">
                      <span className="font-mono text-[11px] tabular-nums text-muted" title={snapshot.sha256}>
                        {shortSha(snapshot.sha256)}
                      </span>
                      <Button size="sm" icon="copy" onClick={() => void copyValue(snapshot.sha256, 'SHA-256')}>
                        SHA-256
                      </Button>
                    </div>
                  </div>
                ))}
              </div>
            ) : (
              <EmptyState
                icon="harddrive"
                title="No Portable Snapshots staged yet"
                detail="Schedules start inactive by default; enable a schedule and run a backup."
              />
            )}
          </div>

          {backupStatus && backupStatus.recent_runs.length > 0 && (
            <div className="min-w-0">
              <h3 className="mb-2 text-xs font-semibold uppercase tracking-widest text-accent">Recent Backup Runs</h3>
              <ul className="space-y-1.5">
                {backupStatus.recent_runs.slice(0, 5).map((run) => (
                  <li
                    key={run.id}
                    className="flex min-w-0 flex-wrap items-center justify-between gap-2 rounded-xl border border-line bg-panel/70 px-3 py-2 text-xs"
                  >
                    <div className="min-w-0">
                      <span className="text-ink">{run.schedule_id}</span>
                      <span className="ml-2 font-mono text-[11px] tabular-nums text-faint">
                        {formatShortTime(run.started_at_utc)}
                      </span>
                      {run.message && <div className="truncate text-[11px] text-faint">{run.message}</div>}
                    </div>
                    <Badge
                      tone={
                        run.status === 'success'
                          ? 'ok'
                          : run.status === 'skipped_host_offline'
                            ? 'warn'
                            : run.status === 'dry_run'
                              ? 'teal'
                              : 'danger'
                      }
                    >
                      {run.status}
                    </Badge>
                  </li>
                ))}
              </ul>
            </div>
          )}
        </div>
      </Card>

      <Modal
        open={serviceModalOpen}
        onClose={() => setServiceModalOpen(false)}
        title={serviceForm.isEdit ? `Edit Service · ${serviceForm.id}` : 'Add Service Registry Entry'}
        footer={
          <>
            <Button tone="ghost" onClick={() => setServiceModalOpen(false)}>
              Cancel
            </Button>
            <Button tone="primary" icon="check" onClick={() => void submitService()} disabled={busyAction === 'service-save'}>
              {serviceForm.isEdit ? 'Save Changes' : 'Create Entry'}
            </Button>
          </>
        }
      >
        <div className="grid min-w-0 grid-cols-1 gap-3 sm:grid-cols-2">
          {!serviceForm.isEdit && (
            <Field label="ID (optional slug)">
              <input
                value={serviceForm.id}
                onChange={(event) => setServiceForm((form) => ({ ...form, id: event.target.value }))}
                placeholder="my-app"
                className="w-full font-mono text-xs"
              />
            </Field>
          )}
          <Field label="Name">
            <input
              value={serviceForm.name}
              onChange={(event) => setServiceForm((form) => ({ ...form, name: event.target.value }))}
              placeholder="PhoneShare Hub"
            />
          </Field>
          <Field label="Host">
            <select
              value={serviceForm.host}
              onChange={(event) => setServiceForm((form) => ({ ...form, host: event.target.value as ServiceFormState['host'] }))}
            >
              <option value="primary">primary (Primary Host)</option>
              <option value="intermittent">intermittent (Intermittent Host)</option>
              <option value="worker">worker (Worker Host)</option>
            </select>
          </Field>
          <Field label="Service Cluster">
            <select
              value={serviceForm.cluster}
              onChange={(event) =>
                setServiceForm((form) => ({ ...form, cluster: event.target.value as ServiceFormState['cluster'] }))
              }
            >
              <option value="services">services</option>
              <option value="apps">apps</option>
              <option value="info">info</option>
            </select>
          </Field>
          <Field label="Probe Type">
            <select
              value={serviceForm.probe_type}
              onChange={(event) =>
                setServiceForm((form) => ({ ...form, probe_type: event.target.value as ServiceFormState['probe_type'] }))
              }
            >
              <option value="http">http</option>
              <option value="tcp">tcp</option>
              <option value="icmp">icmp</option>
            </select>
          </Field>
          <Field label="Probe Target">
            <input
              value={serviceForm.probe_target}
              onChange={(event) => setServiceForm((form) => ({ ...form, probe_target: event.target.value }))}
              placeholder="http://192.0.2.10:8080"
              className="w-full font-mono text-xs"
            />
          </Field>
          <Field label="Open URL (optional)">
            <input
              value={serviceForm.open_url}
              onChange={(event) => setServiceForm((form) => ({ ...form, open_url: event.target.value }))}
              placeholder="http://192.0.2.10:8080"
              className="w-full font-mono text-xs"
            />
          </Field>
          <Field label="Display Mode">
            <select
              value={serviceForm.display_mode}
              onChange={(event) =>
                setServiceForm((form) => ({
                  ...form,
                  display_mode: event.target.value as ServiceFormState['display_mode'],
                }))
              }
            >
              <option value="status_only">status_only</option>
              <option value="link_and_qr">link_and_qr</option>
              <option value="tap_to_open">tap_to_open</option>
            </select>
          </Field>
          <Field label="Kind">
            <select
              value={serviceForm.kind}
              onChange={(event) =>
                setServiceForm((form) => ({ ...form, kind: event.target.value as ServiceFormState['kind'] }))
              }
            >
              <option value="service">service</option>
              <option value="big_service">big_service</option>
              <option value="external_service">external_service</option>
            </select>
          </Field>
          <div className="flex flex-wrap items-center gap-4 pt-2 text-xs text-muted">
            <label className="flex items-center gap-2">
              <Toggle
                checked={serviceForm.enabled}
                onChange={(next) => setServiceForm((form) => ({ ...form, enabled: next }))}
                label="Enabled"
              />
              Enabled
            </label>
            <label className="flex items-center gap-2">
              <Toggle
                checked={serviceForm.read_only}
                disabled={serviceForm.isEdit && serviceForm.read_only}
                onChange={(next) => setServiceForm((form) => ({ ...form, read_only: next }))}
                label="Read-only"
              />
              Read-only
            </label>
          </div>
        </div>
      </Modal>
    </div>
  );
}
