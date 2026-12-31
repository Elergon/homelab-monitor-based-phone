import { useCallback, useEffect, useMemo, useState } from 'react';
import QRCode from 'qrcode';
import { useApp } from '../AppContext';
import { Icon } from '../components/Icon';
import { Badge, Button, Card, EmptyState, ErrorNote, Field, Modal, Stat } from '../components/Ui';
import { ApiError, apiGet, apiSend } from '../lib/api';
import { copyText } from '../lib/clipboard';
import { formatBytes, formatShortDateTime, formatShortTime, titleCase } from '../lib/format';
import type {
  BackupScheduleListResponse,
  BackupStatus,
  BlackboxResponse,
  LanSweep,
  NetworkSummary,
  ProbeStatus,
  RegisteredService,
  ServiceListResponse,
  WakeOnLanResponse,
  WifiQr,
} from '../lib/types';

const CLUSTER_ORDER = [
  { key: 'services' as const, label: 'Services' },
  { key: 'apps' as const, label: 'Apps' },
  { key: 'info' as const, label: 'Info' },
];

function serviceTone(service: RegisteredService): 'ok' | 'warn' | 'danger' | 'muted' | 'teal' {
  if (service.online || service.state === 'online') return 'ok';
  if (service.intermittent_expected_offline || service.state === 'offline_expected') return 'muted';
  if (service.state === 'offline') return 'danger';
  if (service.read_only) return 'muted';
  return 'muted';
}

function serviceStateLabel(service: RegisteredService): string {
  if (service.online || service.state === 'online') return 'Online';
  if (service.intermittent_expected_offline || service.state === 'offline_expected') return 'Offline (Normal)';
  if (service.state === 'offline') return 'Offline';
  return 'Unknown';
}

function hostCardTone(state: string | undefined): 'ok' | 'warn' | 'danger' | 'muted' {
  if (state === 'online') return 'ok';
  if (state === 'offline_expected' || state === 'offline') return 'muted';
  return 'muted';
}

export function ServicesNetworkPage() {
  const { notify } = useApp();
  const [services, setServices] = useState<RegisteredService[]>([]);
  const [probeStatus, setProbeStatus] = useState<ProbeStatus | null>(null);
  const [summary, setSummary] = useState<NetworkSummary | null>(null);
  const [blackbox, setBlackbox] = useState<BlackboxResponse | null>(null);
  const [lanSweep, setLanSweep] = useState<LanSweep | null>(null);
  const [wifiQr, setWifiQr] = useState<WifiQr | null>(null);
  const [backupStatus, setBackupStatus] = useState<BackupStatus | null>(null);
  const [backupSchedules, setBackupSchedules] = useState<BackupScheduleListResponse | null>(null);
  const [errors, setErrors] = useState<string[]>([]);
  const [busyAction, setBusyAction] = useState('');
  const [qrModal, setQrModal] = useState<{ title: string; subtitle: string; dataUrl: string } | null>(null);
  const [wolOpen, setWolOpen] = useState(false);
  const [speedtestCooldown, setSpeedtestCooldown] = useState(0);
  const [tick, setTick] = useState(0);

  const load = useCallback(async () => {
    const calls = [
      ['registry', apiGet<ServiceListResponse>('/api/registry/services?include_disabled=true')],
      ['probes', apiGet<ProbeStatus>('/api/probes/status')],
      ['summary', apiGet<NetworkSummary>('/api/network/summary')],
      ['blackbox', apiGet<BlackboxResponse>('/api/network/blackbox?hours=24')],
      ['lan-sweep', apiGet<LanSweep>('/api/network/lan-sweep')],
      ['wifi-qr', apiGet<WifiQr>('/api/wifi/qr')],
      ['backup-status', apiGet<BackupStatus>('/api/backups/status')],
      ['backup-schedules', apiGet<BackupScheduleListResponse>('/api/backups/schedules')],
    ] as const;
    const results = await Promise.allSettled(calls.map(([, promise]) => promise));
    const failed: string[] = [];
    results.forEach((result, index) => {
      const key = calls[index][0];
      if (result.status === 'fulfilled') {
        if (key === 'registry') setServices((result.value as ServiceListResponse).services);
        else if (key === 'probes') setProbeStatus(result.value as ProbeStatus);
        else if (key === 'summary') setSummary(result.value as NetworkSummary);
        else if (key === 'blackbox') setBlackbox(result.value as BlackboxResponse);
        else if (key === 'lan-sweep') setLanSweep(result.value as LanSweep);
        else if (key === 'wifi-qr') setWifiQr(result.value as WifiQr);
        else if (key === 'backup-status') setBackupStatus(result.value as BackupStatus);
        else if (key === 'backup-schedules') setBackupSchedules(result.value as BackupScheduleListResponse);
      } else {
        failed.push(key);
      }
    });
    setErrors(failed.length ? [`Some Gateway data is unavailable (${failed.join(', ')}).`] : []);
  }, []);

  useEffect(() => {
    void load();
    const timer = window.setInterval(() => void load(), 15000);
    return () => window.clearInterval(timer);
  }, [load]);

  useEffect(() => {
    if (speedtestCooldown <= 0) return;
    const timer = window.setInterval(() => {
      setSpeedtestCooldown((value) => Math.max(0, value - 1));
      setTick((value) => value + 1);
    }, 1000);
    return () => window.clearInterval(timer);
  }, [speedtestCooldown]);
  void tick;

  const grouped = useMemo(() => {
    const result: Record<'services' | 'apps' | 'info', RegisteredService[]> = {
      services: [],
      apps: [],
      info: [],
    };
    services.forEach((service) => {
      result[service.cluster].push(service);
    });
    Object.values(result).forEach((list) => list.sort((a, b) => a.position - b.position || a.id.localeCompare(b.id)));
    return result;
  }, [services]);

  const copyValue = async (value: string, label: string) => {
    const ok = await copyText(value);
    notify(ok ? `${label} copied to clipboard.` : `Copy unavailable; select ${label} manually.`, ok ? 'ok' : 'warn');
  };

  const openServiceQr = async (service: RegisteredService) => {
    if (!service.open_url) return;
    try {
      const dataUrl = await QRCode.toDataURL(service.open_url, {
        width: 260,
        margin: 1,
        color: { dark: '#08090b', light: '#ffffff' },
      });
      setQrModal({ title: `${service.name} QR`, subtitle: service.open_url, dataUrl });
    } catch {
      notify('Unable to generate QR code for this link.', 'warn');
    }
  };

  const runSpeedtest = async () => {
    setBusyAction('speedtest');
    try {
      const result = await apiSend<{ download_mbps: number | null; latency_ms: number | null; tested_at_utc: string }>(
        'POST',
        '/api/network/speedtest'
      );
      notify(
        `Speedtest complete: ${result.download_mbps !== null ? `${result.download_mbps.toFixed(1)} Mbps` : '—'} · ${
          result.latency_ms !== null ? `${result.latency_ms.toFixed(1)} ms` : '—'
        }`,
        'ok'
      );
      await load();
    } catch (error) {
      if (error instanceof ApiError) {
        if (error.code === 'speedtest_cooldown') {
          const retry = error.retryAfterSeconds ?? 0;
          setSpeedtestCooldown(Math.max(0, Math.round(retry)));
          notify(`Speedtest is cooling down. Retry in ${Math.round(retry)}s.`, 'warn');
        } else if (error.code !== 'unauthorized' && error.code !== 'auth_not_configured') {
          notify(error.message, 'danger');
        }
      }
    } finally {
      setBusyAction('');
    }
  };

  const runLanSweep = async () => {
    setBusyAction('lan-sweep');
    try {
      const result = await apiSend<LanSweep>('POST', '/api/network/lan-sweep/run');
      setLanSweep(result);
      notify(`LAN Sweep complete: ${result.device_count} device${result.device_count === 1 ? '' : 's'} found.`, 'ok');
      await load();
    } catch (error) {
      if (error instanceof ApiError) {
        if (error.code === 'lan_sweep_rate_limited') {
          notify(`LAN Sweep is rate-limited. Retry in ${Math.round(error.retryAfterSeconds ?? 0)}s.`, 'warn');
        } else if (error.code === 'thermal_guard_shedding') {
          notify('Thermal Guard is shedding load; LAN Sweep paused.', 'warn');
        } else if (error.code !== 'unauthorized' && error.code !== 'auth_not_configured') {
          notify(error.message, 'danger');
        }
      }
    } finally {
      setBusyAction('');
    }
  };

  const wakeMainPc = async () => {
    setBusyAction('wol');
    try {
      const result = await apiSend<WakeOnLanResponse>('POST', '/api/wol/main-pc');
      notify(result.message || 'Wake-on-LAN magic packet sent to Main PC.', 'ok');
      setWolOpen(false);
    } catch (error) {
      if (error instanceof ApiError && error.code !== 'unauthorized' && error.code !== 'auth_not_configured') {
        notify(error.message, 'danger');
      }
    } finally {
      setBusyAction('');
    }
  };

  const intermittentTargets = backupStatus?.targets.filter((target) => target.host_role === 'intermittent') || [];
  const workerTargets = backupStatus?.targets.filter((target) => target.host_role === 'worker') || [];
  const intermittentSchedules = backupSchedules?.schedules.filter((schedule) => schedule.host_role === 'intermittent') || [];
  const workerSchedules = backupSchedules?.schedules.filter((schedule) => schedule.host_role === 'worker') || [];

  const hostSummary = (targets: BackupStatus['targets'], schedules: BackupScheduleListResponse['schedules'] | undefined) => {
    const enabledCount = schedules?.filter((schedule) => schedule.enabled).length ?? 0;
    const lastSuccess = targets.map((target) => target.last_success_utc).filter(Boolean).sort().pop() || null;
    const lastRunStatus = targets.find((target) => target.last_run_status)?.last_run_status || null;
    return { enabledCount, lastSuccess, lastRunStatus };
  };

  const stats = blackbox?.stats;
  const latestSpeed = summary?.latest_speedtest || null;

  return (
    <div className="min-w-0 space-y-4">
      {errors.length > 0 && <ErrorNote message={errors[0]} onRetry={() => void load()} />}

      <Card
        title="Service Registry"
        subtitle="Grouped Service Clusters · Big Services and External Services"
        icon="server"
        right={
          <Badge tone="teal">
            {probeStatus?.hosts.primary?.label || 'Primary Host'}: {probeStatus?.hosts.primary?.state || 'unknown'}
          </Badge>
        }
      >
        <div className="space-y-5">
          {CLUSTER_ORDER.map(({ key, label }) => {
            const list = grouped[key];
            return (
              <div key={key} className="min-w-0">
                <div className="mb-2 flex items-center justify-between gap-2">
                  <h3 className="text-xs font-semibold uppercase tracking-widest text-accent">{label}</h3>
                  <span className="font-mono text-[11px] tabular-nums text-faint">
                    {list.filter((item) => item.state === 'online').length}/{list.length} online
                  </span>
                </div>
                {list.length === 0 ? (
                  <p className="rounded-xl border border-dashed border-line2 px-3 py-3 text-xs text-faint">
                    No entries in this Service Cluster.
                  </p>
                ) : (
                  <div className="grid min-w-0 grid-cols-1 gap-2 md:grid-cols-2">
                    {list.map((service) => (
                      <div
                        key={service.id}
                        className="min-w-0 rounded-2xl border border-line bg-panel/70 p-3"
                      >
                        <div className="flex min-w-0 items-start justify-between gap-2">
                          <div className="min-w-0">
                            <div className="flex min-w-0 flex-wrap items-center gap-1.5">
                              <span className="truncate text-sm font-semibold text-ink">{service.name}</span>
                              <Badge tone="muted">{service.kind === 'external_service' ? 'External Service' : service.kind === 'big_service' ? 'Big Service' : 'Service'}</Badge>
                              {service.read_only && <Badge tone="muted">Read-only</Badge>}
                            </div>
                            <div className="mt-0.5 truncate text-[11px] text-faint">
                              {service.host} · {service.probe_type.toUpperCase()} · {service.probe_target}
                            </div>
                          </div>
                          <Badge tone={serviceTone(service)}>{serviceStateLabel(service)}</Badge>
                        </div>
                        <div className="mt-2 flex min-w-0 flex-wrap items-center justify-between gap-2">
                          <div className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-faint">
                            <span className="whitespace-nowrap font-mono tabular-nums">
                              {service.latency_ms !== null ? `${service.latency_ms.toFixed(1)} ms` : '— ms'}
                            </span>
                            <span className="truncate">{service.status_note || 'not probed'}</span>
                          </div>
                          {service.open_url && (
                            <div className="flex shrink-0 flex-wrap items-center gap-1.5">
                              <a
                                href={service.open_url}
                                target="_blank"
                                rel="noreferrer"
                                className="inline-flex items-center gap-1 rounded-lg border border-line2 bg-surface2 px-2 py-1 text-[11px] font-medium text-ink hover:border-accent/40 hover:text-accent"
                              >
                                <Icon name="external" size={12} /> Open Link
                              </a>
                              <button
                                type="button"
                                onClick={() => void copyValue(service.open_url || '', `${service.name} URL`)}
                                className="inline-flex items-center gap-1 rounded-lg border border-line2 bg-surface2 px-2 py-1 text-[11px] font-medium text-muted hover:text-ink"
                              >
                                <Icon name="copy" size={12} /> Copy URL
                              </button>
                              <button
                                type="button"
                                onClick={() => void openServiceQr(service)}
                                className="inline-flex items-center gap-1 rounded-lg border border-line2 bg-surface2 px-2 py-1 text-[11px] font-medium text-muted hover:text-ink"
                              >
                                <Icon name="qr" size={12} /> QR
                              </button>
                            </div>
                          )}
                        </div>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      </Card>

      <div className="grid min-w-0 grid-cols-1 gap-4 xl:grid-cols-3">
        <Card title="Home Wi-Fi QR" subtitle="Scan on trusted Clients to join" icon="wifi">
          {wifiQr?.configured && wifiQr.svg ? (
            <div className="space-y-3">
              <div className="qr-card mx-auto max-w-[250px] rounded-2xl bg-white p-4 shadow-card">
                <div dangerouslySetInnerHTML={{ __html: wifiQr.svg }} />
              </div>
              <div className="flex min-w-0 items-center justify-between gap-2 rounded-xl border border-line bg-panel px-3 py-2">
                <div className="min-w-0">
                  <div className="truncate text-sm font-semibold text-ink">{wifiQr.ssid}</div>
                  <div className="truncate font-mono text-[11px] text-muted">
                    {wifiQr.security} · {wifiQr.wifi_uri_redacted}
                  </div>
                </div>
                <Button
                  size="sm"
                  icon="copy"
                  onClick={() => void copyValue(wifiQr.ssid || '', 'Wi-Fi SSID')}
                >
                  Copy SSID
                </Button>
              </div>
              <p className="text-[11px] leading-relaxed text-muted">{wifiQr.message}</p>
            </div>
          ) : (
            <div className="space-y-2">
              <EmptyState
                icon="qr"
                title="Home Wi-Fi QR not configured"
                detail={wifiQr?.message || 'Set HOME_WIFI_SSID and HOME_WIFI_PASSWORD in net-monitor .env.'}
              />
              <p className="text-[11px] text-faint">
                The QR payload is generated on demand and the plaintext password is never returned in JSON.
              </p>
            </div>
          )}
        </Card>

        <Card
          className="xl:col-span-2"
          title="Connectivity Blackbox"
          subtitle="Rolling 24h ISP reliability and on-demand speedtest"
          icon="activity"
          right={
            <Button
              size="sm"
              tone="primary"
              icon="gauge"
              onClick={() => void runSpeedtest()}
              disabled={busyAction === 'speedtest' || speedtestCooldown > 0}
            >
              {speedtestCooldown > 0
                ? `Cooldown ${speedtestCooldown}s`
                : busyAction === 'speedtest'
                  ? 'Running…'
                  : 'Run Speedtest'}
            </Button>
          }
        >
          <div className="space-y-4">
            <div className="grid min-w-0 grid-cols-2 gap-2 sm:grid-cols-4">
              <Stat label="WAN Status" value={summary?.wan_status || 'unknown'} tone={summary?.wan_status === 'online' ? 'ok' : summary?.wan_status === 'degraded' ? 'warn' : 'danger'} />
              <Stat label="24h Uptime" value={`${(stats?.uptime_percent ?? summary?.uptime_24h_percent ?? 0).toFixed(1)}%`} tone="teal" />
              <Stat
                label="Avg Latency"
                value={stats?.average_latency_ms !== null && stats?.average_latency_ms !== undefined ? stats.average_latency_ms.toFixed(1) : summary?.avg_latency_ms !== null && summary?.avg_latency_ms !== undefined ? summary.avg_latency_ms.toFixed(1) : '—'}
                unit="ms"
              />
              <Stat label="Packet Loss" value={`${(stats?.packet_loss_percent ?? summary?.packet_loss_percent ?? 0).toFixed(1)}%`} />
            </div>

            <div className="rounded-xl border border-line bg-panel/70 p-3">
              <div className="flex min-w-0 flex-wrap items-center justify-between gap-2 text-xs">
                <span className="text-muted">Latest Speedtest</span>
                {latestSpeed && (
                  <span className="font-mono tabular-nums text-faint">{formatShortDateTime(latestSpeed.tested_at_utc)}</span>
                )}
              </div>
              {latestSpeed ? (
                <div className="mt-2 flex min-w-0 flex-wrap items-end gap-4">
                  <div>
                    <div className="text-[10px] uppercase tracking-wider text-faint">Download</div>
                    <div className="whitespace-nowrap font-mono text-2xl font-semibold tabular-nums text-accent">
                      {latestSpeed.download_mbps !== null ? latestSpeed.download_mbps.toFixed(1) : '—'}
                      <span className="ml-1 text-xs font-normal text-muted">Mbps</span>
                    </div>
                  </div>
                  <div>
                    <div className="text-[10px] uppercase tracking-wider text-faint">Latency</div>
                    <div className="whitespace-nowrap font-mono text-lg font-semibold tabular-nums text-ink">
                      {latestSpeed.latency_ms !== null ? latestSpeed.latency_ms.toFixed(1) : '—'}
                      <span className="ml-1 text-xs font-normal text-muted">ms</span>
                    </div>
                  </div>
                  <div className="min-w-0">
                    <div className="text-[10px] uppercase tracking-wider text-faint">Source</div>
                    <div className="truncate text-xs text-muted">{latestSpeed.source || 'speedtest'}</div>
                  </div>
                </div>
              ) : (
                <p className="mt-1 text-xs text-faint">No speedtest recorded yet. Run an on-demand speedtest above.</p>
              )}
            </div>

            <div className="min-w-0 overflow-x-auto">
              <table className="w-full min-w-[420px] border-collapse text-left text-xs">
                <thead>
                  <tr className="border-b border-line text-[10px] uppercase tracking-wider text-faint">
                    <th className="py-2 pr-3 font-semibold">Target</th>
                    <th className="py-2 pr-3 font-semibold">Outage Start</th>
                    <th className="py-2 pr-3 font-semibold">End</th>
                    <th className="py-2 pr-3 font-semibold">Duration</th>
                    <th className="py-2 font-semibold">State</th>
                  </tr>
                </thead>
                <tbody>
                  {(blackbox?.outages || []).slice(-8).reverse().map((outage, index) => (
                    <tr key={`${outage.target}-${outage.started_at_utc}-${index}`} className="border-b border-line/60">
                      <td className="whitespace-nowrap py-2 pr-3 font-mono text-muted">{outage.target}</td>
                      <td className="whitespace-nowrap py-2 pr-3 font-mono tabular-nums text-ink">
                        {formatShortDateTime(outage.started_at_utc)}
                      </td>
                      <td className="whitespace-nowrap py-2 pr-3 font-mono tabular-nums text-muted">
                        {outage.ended_at_utc ? formatShortDateTime(outage.ended_at_utc) : '—'}
                      </td>
                      <td className="whitespace-nowrap py-2 pr-3 font-mono tabular-nums text-ink">
                        {outage.duration_seconds.toFixed(0)}s
                      </td>
                      <td className="whitespace-nowrap py-2">
                        <Badge tone={outage.ongoing ? 'warn' : 'muted'}>
                          {outage.ongoing ? 'Ongoing' : 'Resolved'}
                        </Badge>
                      </td>
                    </tr>
                  ))}
                  {(blackbox?.outages || []).length === 0 && (
                    <tr>
                      <td colSpan={5} className="py-4 text-center text-faint">
                        No ISP outages recorded in the last 24 hours.
                      </td>
                    </tr>
                  )}
                </tbody>
              </table>
            </div>
          </div>
        </Card>
      </div>

      <div className="grid min-w-0 grid-cols-1 gap-4 xl:grid-cols-3">
        <Card
          title="LAN Sweep"
          subtitle="Active subnet discovery without kernel neighbor tables"
          icon="radio"
          right={
            <Button
              size="sm"
              tone="primary"
              icon="refresh"
              onClick={() => void runLanSweep()}
              disabled={busyAction === 'lan-sweep'}
            >
              {busyAction === 'lan-sweep' ? 'Sweeping…' : 'Run LAN Sweep'}
            </Button>
          }
        >
          <div className="space-y-3">
            <div className="grid min-w-0 grid-cols-2 gap-2">
              <Stat label="Connected Devices" value={lanSweep?.device_count ?? 0} tone="teal" />
              <Stat label="Method" value={lanSweep?.method || '—'} />
              <Stat label="Subnet" value={lanSweep?.subnet || '—'} />
              <Stat
                label="Last Sweep"
                value={lanSweep?.timestamp_utc ? formatShortTime(lanSweep.timestamp_utc) : '—'}
              />
            </div>
            {lanSweep?.active_ips && lanSweep.active_ips.length > 0 ? (
              <div className="flex flex-wrap gap-1.5">
                {lanSweep.active_ips.map((ip) => (
                  <span key={ip} className="chip font-mono tabular-nums">
                    {ip}
                  </span>
                ))}
              </div>
            ) : (
              <p className="text-xs text-faint">
                {lanSweep?.available ? 'No active IPs discovered.' : 'No LAN Sweep stored yet.'}
              </p>
            )}
            {summary?.lan_ip && (
              <p className="text-[11px] text-faint">
                Primary Host LAN IP <span className="font-mono text-muted">{summary.lan_ip}</span>
              </p>
            )}
          </div>
        </Card>

        <Card className="xl:col-span-2" title="Host Power & Backup Status" icon="server">
          <div className="grid min-w-0 grid-cols-1 gap-3 md:grid-cols-2">
            <div className="min-w-0 rounded-2xl border border-line bg-panel/70 p-3">
              <div className="flex min-w-0 items-start justify-between gap-2">
                <div className="min-w-0">
                  <div className="truncate text-sm font-semibold text-ink">Linux Mint Media Laptop</div>
                  <div className="text-[11px] text-muted">Intermittent Host</div>
                </div>
                <Badge tone={hostCardTone(probeStatus?.hosts.intermittent?.state)}>
                  {probeStatus?.hosts.intermittent?.state === 'online'
                    ? 'Online'
                    : probeStatus?.hosts.intermittent?.state === 'offline_expected'
                      ? 'Offline (Normal)'
                      : 'Offline (Normal)'}
                </Badge>
              </div>
              <div className="mt-3 space-y-1 text-[11px] text-muted">
                <div className="flex justify-between gap-2">
                  <span>Backup Schedules enabled</span>
                  <span className="font-mono tabular-nums text-ink">
                    {hostSummary(intermittentTargets, intermittentSchedules).enabledCount}
                  </span>
                </div>
                <div className="flex justify-between gap-2">
                  <span>Last success</span>
                  <span className="truncate font-mono tabular-nums text-ink">
                    {formatShortDateTime(hostSummary(intermittentTargets, intermittentSchedules).lastSuccess)}
                  </span>
                </div>
                <div className="truncate text-[11px] text-faint">
                  {probeStatus?.hosts.intermittent?.note || 'Offline outside its active window is expected.'}
                </div>
              </div>
            </div>

            <div className="min-w-0 rounded-2xl border border-line bg-panel/70 p-3">
              <div className="flex min-w-0 items-start justify-between gap-2">
                <div className="min-w-0">
                  <div className="truncate text-sm font-semibold text-ink">Main PC</div>
                  <div className="text-[11px] text-muted">Worker Host</div>
                </div>
                <Badge tone={hostCardTone(probeStatus?.hosts.worker?.state)}>
                  {probeStatus?.hosts.worker?.state === 'online' ? 'Online' : 'Offline (Normal)'}
                </Badge>
              </div>
              <div className="mt-3 space-y-1 text-[11px] text-muted">
                <div className="flex justify-between gap-2">
                  <span>Backup Schedules enabled</span>
                  <span className="font-mono tabular-nums text-ink">
                    {hostSummary(workerTargets, workerSchedules).enabledCount}
                  </span>
                </div>
                <div className="flex justify-between gap-2">
                  <span>Last success</span>
                  <span className="truncate font-mono tabular-nums text-ink">
                    {formatShortDateTime(hostSummary(workerTargets, workerSchedules).lastSuccess)}
                  </span>
                </div>
              </div>
              <div className="mt-3 flex items-center justify-between gap-2 border-t border-line pt-2">
                <span className="text-[11px] text-faint">Tucked-away Wake-on-LAN trigger</span>
                <Button size="sm" tone="warn" icon="power" onClick={() => setWolOpen(true)}>
                  Wake Main PC (WoL)
                </Button>
              </div>
            </div>
          </div>
          {backupStatus && (
            <div className="mt-3 flex min-w-0 flex-wrap items-center gap-2 text-[11px] text-faint">
              <Badge tone={backupStatus.stale ? 'warn' : 'ok'}>
                {backupStatus.stale ? 'Backup stale' : 'Backups healthy'}
              </Badge>
              <span className="whitespace-nowrap font-mono tabular-nums">
                {backupStatus.snapshot_count} Portable Snapshots · {formatBytes(backupStatus.storage_bytes)}
              </span>
              <span className="whitespace-nowrap font-mono tabular-nums">
                Agent Sync rev {backupStatus.agent_sync_revision}
              </span>
            </div>
          )}
        </Card>
      </div>

      <Modal
        open={Boolean(qrModal)}
        onClose={() => setQrModal(null)}
        title={qrModal?.title || 'QR Code'}
      >
        {qrModal && (
          <div className="space-y-3">
            <div className="mx-auto max-w-[280px] rounded-2xl bg-white p-4 shadow-card">
              <img src={qrModal.dataUrl} alt={qrModal.title} className="mx-auto block w-full max-w-[240px]" />
            </div>
            <div className="flex min-w-0 items-center justify-between gap-2 rounded-xl border border-line bg-panel px-3 py-2">
              <span className="min-w-0 truncate font-mono text-xs text-muted">{qrModal.subtitle}</span>
              <Button size="sm" icon="copy" onClick={() => void copyValue(qrModal.subtitle, 'Link')}>
                Copy
              </Button>
            </div>
          </div>
        )}
      </Modal>

      <Modal
        open={wolOpen}
        onClose={() => setWolOpen(false)}
        title="Wake Main PC (WoL)"
        footer={
          <>
            <Button tone="ghost" onClick={() => setWolOpen(false)}>
              Cancel
            </Button>
            <Button tone="warn" icon="power" onClick={() => void wakeMainPc()} disabled={busyAction === 'wol'}>
              {busyAction === 'wol' ? 'Sending…' : 'Send Magic Packet'}
            </Button>
          </>
        }
      >
        <div className="space-y-2 text-sm text-muted">
          <p>
            Send a standard 102-byte Wake-on-LAN magic packet over UDP broadcast to the <strong className="text-ink">Main PC</strong>{' '}
            <strong className="text-ink">Worker Host</strong>.
          </p>
          <Field label="Notes">
            <div className="rounded-xl border border-line bg-panel px-3 py-2 text-xs text-faint">
              Uses <span className="font-mono text-muted">MAIN_PC_MAC</span> and{' '}
              <span className="font-mono text-muted">MAIN_PC_WOL_BROADCAST:9</span>. Invalid or unset MAC addresses are rejected
              cleanly by net-monitor.
            </div>
          </Field>
        </div>
      </Modal>
    </div>
  );
}
