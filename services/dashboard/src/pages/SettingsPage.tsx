import { useCallback, useEffect, useMemo, useState } from 'react';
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
  CacheReport,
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
      } else {
        failed.push(key);
      }
    });
    setErrors(failed.length ? [`Some Gateway data is unavailable (${failed.join(', ')}).`] : []);
  }, []);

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

  const guard = telemetry?.thermal_guard;
  const guardTone = guard?.state === 'critical' ? 'danger' : guard?.state === 'warning' ? 'warn' : 'ok';
  const events = thermalEvents?.events || [];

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
        title="Display & OLED Controls"
        subtitle="Screen Timeout, Keep Awake Window, OLED burn-in protection, and Auto-Dim"
        icon="moon"
      >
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
                className="mt-2 w-full accent-teal-400"
                aria-label="Auto-Dim level"
              />
            </div>
          </div>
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
