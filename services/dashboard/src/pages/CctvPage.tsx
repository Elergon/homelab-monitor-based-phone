import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useApp } from '../AppContext';
import { Icon } from '../components/Icon';
import { Badge, Button, Card, EmptyState, ErrorNote, Stat } from '../components/Ui';
import { ApiError, apiGet, apiSend, fetchCameraSnapshot } from '../lib/api';
import { formatBytes, formatDuration, formatShortDateTime, formatShortTime, titleCase } from '../lib/format';
import type {
  CameraAlertsResponse,
  CameraListResponse,
  CameraStatus,
  CameraSummary,
  RecordingSegment,
  RecordingTimeline,
} from '../lib/types';

function todayIsoDate(): string {
  const now = new Date();
  const year = now.getFullYear();
  const month = String(now.getMonth() + 1).padStart(2, '0');
  const day = String(now.getDate()).padStart(2, '0');
  return `${year}-${month}-${day}`;
}

function segmentPosition(segment: RecordingSegment, date: string): { left: number; width: number } | null {
  const dayStart = new Date(`${date}T00:00:00Z`).getTime();
  if (Number.isNaN(dayStart)) return null;
  const start = new Date(segment.start_utc).getTime();
  const end = new Date(segment.end_utc).getTime();
  if (Number.isNaN(start) || Number.isNaN(end)) return null;
  const left = Math.max(0, Math.min(100, ((start - dayStart) / 86400000) * 100));
  const right = Math.max(0, Math.min(100, ((end - dayStart) / 86400000) * 100));
  const width = Math.max(1.2, right - left);
  return { left, width: Math.min(width, 100 - left) };
}

export function CctvPage() {
  const { notify } = useApp();
  const [cameras, setCameras] = useState<CameraSummary[]>([]);
  const [cameraId, setCameraId] = useState<string>('');
  const [status, setStatus] = useState<CameraStatus | null>(null);
  const [alerts, setAlerts] = useState<CameraAlertsResponse | null>(null);
  const [profile, setProfile] = useState<'sub' | 'main'>('sub');
  const [date, setDate] = useState<string>(todayIsoDate());
  const [timeline, setTimeline] = useState<RecordingTimeline | null>(null);
  const [selectedClipId, setSelectedClipId] = useState<string>('');
  const [timelineLoading, setTimelineLoading] = useState(false);
  const [timelineError, setTimelineError] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [snapshotUrl, setSnapshotUrl] = useState('');
  const [snapshotState, setSnapshotState] = useState('offline');
  const [snapshotLastSeen, setSnapshotLastSeen] = useState('-1');
  const [snapshotSource, setSnapshotSource] = useState('unknown');
  const snapshotUrlRef = useRef('');
  const panelRef = useRef<HTMLDivElement | null>(null);
  const [isFullscreen, setIsFullscreen] = useState(false);

  const loadCameras = useCallback(async () => {
    try {
      const data = await apiGet<CameraListResponse>('/api/cameras');
      setCameras(data.cameras);
      setError('');
      setCameraId((current) => current || data.cameras[0]?.id || '');
    } catch (err) {
      setError(err instanceof ApiError ? err.message : 'Unable to load cameras.');
    }
  }, []);

  useEffect(() => {
    void loadCameras();
  }, [loadCameras]);

  const loadStatus = useCallback(async (id: string) => {
    if (!id) return;
    try {
      const data = await apiGet<CameraStatus>(`/api/cameras/${encodeURIComponent(id)}/status`);
      setStatus(data);
    } catch {
      /* status panel can remain on last known values */
    }
  }, []);

  useEffect(() => {
    if (!cameraId) return;
    void loadStatus(cameraId);
    const statusTimer = window.setInterval(() => void loadStatus(cameraId), 8000);
    let cancelled = false;
    apiGet<CameraAlertsResponse>(`/api/cameras/${encodeURIComponent(cameraId)}/alerts`)
      .then((data) => {
        if (!cancelled) setAlerts(data);
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
      window.clearInterval(statusTimer);
    };
  }, [cameraId, loadStatus]);

  useEffect(() => {
    if (!cameraId) return;
    let cancelled = false;
    const refresh = async () => {
      try {
        const snap = await fetchCameraSnapshot(cameraId);
        if (cancelled) {
          URL.revokeObjectURL(snap.url);
          return;
        }
        if (snapshotUrlRef.current) URL.revokeObjectURL(snapshotUrlRef.current);
        snapshotUrlRef.current = snap.url;
        setSnapshotUrl(snap.url);
        setSnapshotState(snap.state);
        setSnapshotLastSeen(snap.lastSeenSeconds);
        setSnapshotSource(snap.source);
      } catch {
        if (!cancelled) setSnapshotState('offline');
      }
    };
    void refresh();
    const timer = window.setInterval(() => void refresh(), 4000);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [cameraId]);

  useEffect(() => {
    return () => {
      if (snapshotUrlRef.current) URL.revokeObjectURL(snapshotUrlRef.current);
    };
  }, []);

  useEffect(() => {
    const onFullscreen = () => setIsFullscreen(Boolean(document.fullscreenElement));
    document.addEventListener('fullscreenchange', onFullscreen);
    return () => document.removeEventListener('fullscreenchange', onFullscreen);
  }, []);

  const loadTimeline = useCallback(async () => {
    if (!cameraId || !date) return;
    setTimelineLoading(true);
    setTimelineError('');
    try {
      const data = await apiGet<RecordingTimeline>(
        `/api/cameras/${encodeURIComponent(cameraId)}/recordings?date=${encodeURIComponent(date)}`
      );
      setTimeline(data);
      setSelectedClipId((current) => {
        if (data.segments.some((segment) => segment.clip_id === current)) return current;
        return data.segments[0]?.clip_id || '';
      });
    } catch (err) {
      setTimeline(null);
      setTimelineError(err instanceof ApiError ? err.message : 'Unable to load Recording Timeline.');
    } finally {
      setTimelineLoading(false);
    }
  }, [cameraId, date]);

  useEffect(() => {
    void loadTimeline();
  }, [loadTimeline]);

  const currentCamera = useMemo(
    () => cameras.find((camera) => camera.id === cameraId) || null,
    [cameras, cameraId]
  );

  const reconnect = async () => {
    if (!cameraId) return;
    setBusy(true);
    try {
      const updated = await apiSend<CameraStatus>('POST', `/api/cameras/${encodeURIComponent(cameraId)}/reconnect`);
      setStatus(updated);
      notify('Camera reconnect triggered and go2rtc streams refreshed.', 'ok');
      await loadCameras();
    } catch (err) {
      if (err instanceof ApiError && err.code !== 'unauthorized' && err.code !== 'auth_not_configured') {
        notify(err.message, 'danger');
      }
    } finally {
      setBusy(false);
    }
  };

  const toggleFullscreen = async () => {
    const node = panelRef.current;
    if (!node) return;
    try {
      if (document.fullscreenElement) await document.exitFullscreen();
      else await node.requestFullscreen();
    } catch {
      notify('Fullscreen is not available in this browser.', 'warn');
    }
  };

  const effectiveState = snapshotState === 'online' ? 'online' : snapshotState === 'reconnecting' ? 'reconnecting' : status?.state || 'offline';
  const stateBadgeTone = effectiveState === 'online' ? 'ok' : effectiveState === 'reconnecting' ? 'warn' : 'muted';
  const reconnectText =
    effectiveState === 'reconnecting'
      ? `Reconnecting… last seen ${snapshotLastSeen}s ago`
      : effectiveState === 'online'
        ? 'Live'
        : 'Offline';

  return (
    <div className="min-w-0 space-y-4">
      {error && <ErrorNote message={error} onRetry={() => void loadCameras()} />}
      {cameras.length > 1 && (
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <span className="text-xs text-muted">Camera Feed</span>
          {cameras.map((camera) => (
            <button
              key={camera.id}
              type="button"
              onClick={() => setCameraId(camera.id)}
              className={`chip ${camera.id === cameraId ? 'border-accent/50 bg-accent/10 text-accent' : ''}`}
            >
              {camera.name}
            </button>
          ))}
        </div>
      )}

      {!cameraId ? (
        <EmptyState icon="camera" title="No Camera Feed configured" detail="Configure CAMERA_* for cctv-bridge to see live preview." />
      ) : (
        <>
          <div className="grid min-w-0 grid-cols-1 gap-4 xl:grid-cols-3">
            <Card
              className="xl:col-span-2"
              title={currentCamera?.name ? `${currentCamera.name} Camera Feed` : 'Camera Feed'}
              subtitle={profile === 'sub' ? 'Sub-Stream · pre-warmed, zero transcoding' : 'Main Stream · on demand'}
              icon="camera"
              right={
                <div className="flex items-center gap-2">
                  <Badge tone={stateBadgeTone}>{reconnectText}</Badge>
                </div>
              }
            >
              <div className="mb-3 flex min-w-0 flex-wrap items-center justify-between gap-2">
                <div className="inline-flex rounded-xl border border-line2 bg-surface2 p-1 text-xs">
                  <button
                    type="button"
                    onClick={() => setProfile('sub')}
                    className={`rounded-lg px-3 py-1.5 font-medium ${
                      profile === 'sub' ? 'bg-accent/15 text-accent' : 'text-muted hover:text-ink'
                    }`}
                  >
                    Sub-Stream
                  </button>
                  <button
                    type="button"
                    onClick={() => setProfile('main')}
                    className={`rounded-lg px-3 py-1.5 font-medium ${
                      profile === 'main' ? 'bg-accent/15 text-accent' : 'text-muted hover:text-ink'
                    }`}
                  >
                    Main Stream
                  </button>
                </div>
                <div className="flex gap-2">
                  <Button size="sm" icon="refresh" tone="primary" onClick={() => void reconnect()} disabled={busy}>
                    Reconnect
                  </Button>
                  <Button size="sm" icon="external" onClick={() => void toggleFullscreen()}>
                    {isFullscreen ? 'Exit Fullscreen' : 'Fullscreen'}
                  </Button>
                </div>
              </div>
              <div
                ref={panelRef}
                className="relative aspect-video w-full overflow-hidden rounded-2xl border border-line bg-black"
              >
                {snapshotUrl ? (
                  <img
                    src={snapshotUrl}
                    alt={`${currentCamera?.name || 'Camera'} ${profile === 'sub' ? 'Sub-Stream' : 'Main Stream'} snapshot`}
                    className="h-full w-full object-contain"
                  />
                ) : (
                  <div className="flex h-full w-full items-center justify-center text-xs text-faint">
                    Waiting for last-good frame…
                  </div>
                )}
                <div className="absolute left-3 top-3 flex items-center gap-2 rounded-full bg-black/70 px-2.5 py-1 text-[11px] font-medium text-ink">
                  <span
                    className={`h-1.5 w-1.5 rounded-full ${
                      effectiveState === 'online' ? 'bg-emerald' : effectiveState === 'reconnecting' ? 'bg-amber' : 'bg-faint'
                    }`}
                  />
                  {profile === 'sub' ? 'Sub-Stream' : 'Main Stream'}
                </div>
                {effectiveState !== 'online' && (
                  <div className="absolute bottom-3 left-3 max-w-[calc(100%-1.5rem)] rounded-xl border border-amber/30 bg-black/75 px-3 py-1.5 text-xs text-amber">
                    {effectiveState === 'reconnecting'
                      ? `Reconnecting… last seen ${snapshotLastSeen}s ago`
                      : 'Camera offline — showing last-good or placeholder frame'}
                  </div>
                )}
              </div>
              <div className="mt-3 grid min-w-0 grid-cols-2 gap-2 sm:grid-cols-4">
                <Stat label="Adapter" value={status?.adapter || currentCamera?.adapter || '—'} />
                <Stat
                  label="Reconnects"
                  value={status?.reconnect_attempts ?? 0}
                  tone={status && status.reconnect_attempts > 0 ? 'warn' : 'ink'}
                />
                <Stat label="Signal Drops" value={status?.signal_drop_count ?? 0} />
                <Stat
                  label="Sub-Stream Warm"
                  value={status?.sub_stream_warm ? 'Warm' : 'Cold'}
                  tone={status?.sub_stream_warm ? 'ok' : 'muted'}
                />
              </div>
              {status && (
                <div className="mt-2 flex min-w-0 flex-wrap items-center gap-x-4 gap-y-1 text-[11px] text-faint">
                  <span className="whitespace-nowrap font-mono tabular-nums">
                    Backoff {status.backoff_seconds}s · steps {status.backoff_steps_seconds.join('/')}s
                  </span>
                  <span className="whitespace-nowrap font-mono tabular-nums">
                    Last good {formatShortDateTime(status.last_good_snapshot_utc)}
                  </span>
                  <span className="whitespace-nowrap">Snapshot source: {snapshotSource}</span>
                </div>
              )}
              {currentCamera && (
                <div className="mt-2 grid min-w-0 grid-cols-1 gap-1 text-[11px] text-faint sm:grid-cols-2">
                  <span className="truncate font-mono">{currentCamera.streams.sub_mse_url}</span>
                  <span className="truncate font-mono">{currentCamera.streams.main_mse_url}</span>
                </div>
              )}
            </Card>

            <Card title="Camera Alerts" subtitle="Phase 2 · Camera Alert & Alert Verdict" icon="shield">
              {alerts ? (
                <div className="space-y-3">
                  <Badge tone={alerts.enabled ? 'ok' : 'muted'}>
                    {alerts.enabled ? 'Phase 2 Enabled' : 'Disabled until Phase 1 soak test passes'}
                  </Badge>
                  <p className="text-xs leading-relaxed text-muted">{alerts.message}</p>
                  <div className="rounded-xl border border-line bg-panel/70 p-3 text-xs text-faint">
                    Ready for <span className="text-muted">n8n</span> webhook + VLM{' '}
                    <span className="text-muted">Alert Verdict</span> classification once Phase 1 soak testing completes.
                  </div>
                  {alerts.enabled && alerts.alerts.length === 0 && (
                    <p className="text-xs text-faint">No Camera Alerts recorded yet.</p>
                  )}
                  {alerts.enabled && alerts.alerts.length > 0 && (
                    <ul className="space-y-2">
                      {alerts.alerts.map((alert) => (
                        <li key={alert.id} className="rounded-xl border border-line bg-panel/70 p-2 text-xs">
                          <div className="flex items-center justify-between gap-2">
                            <span className="font-medium text-ink">{titleCase(alert.alert_type)}</span>
                            <Badge tone={alert.verdict === 'suspicious_or_harmful' ? 'danger' : 'ok'}>
                              {alert.verdict ? titleCase(alert.verdict) : 'Pending'}
                            </Badge>
                          </div>
                          <div className="mt-1 font-mono text-[11px] text-faint">
                            {formatShortDateTime(alert.created_at_utc)}
                          </div>
                        </li>
                      ))}
                    </ul>
                  )}
                </div>
              ) : (
                <EmptyState icon="shield" title="Loading Camera Alert status…" />
              )}
            </Card>
          </div>

          <Card
            title="Recording Timeline"
            subtitle="SD-card clips fetched on demand — no continuous recording on the Primary Host"
            icon="film"
            right={
              <div className="flex items-center gap-2">
                <input
                  type="date"
                  value={date}
                  onChange={(event) => setDate(event.target.value)}
                  className="font-mono text-xs"
                  aria-label="Recording Timeline date"
                />
                <Button size="sm" icon="refresh" onClick={() => void loadTimeline()} disabled={timelineLoading}>
                  Load
                </Button>
              </div>
            }
          >
            {timelineError && <ErrorNote message={timelineError} onRetry={() => void loadTimeline()} />}
            {timeline && (
              <div className="space-y-4">
                <div className="min-w-0">
                  <div className="flex items-center justify-between text-[10px] font-mono text-faint">
                    <span>00:00</span>
                    <span>06:00</span>
                    <span>12:00</span>
                    <span>18:00</span>
                    <span>24:00</span>
                  </div>
                  <div className="relative mt-1 h-8 w-full overflow-hidden rounded-xl border border-line bg-panel">
                    {timeline.segments.map((segment) => {
                      const pos = segmentPosition(segment, timeline.date);
                      if (!pos) return null;
                      const selected = segment.clip_id === selectedClipId;
                      return (
                        <button
                          key={segment.clip_id}
                          type="button"
                          title={`${formatShortTime(segment.start_utc)} · ${formatDuration(segment.duration_seconds)}`}
                          onClick={() => setSelectedClipId(segment.clip_id)}
                          className={`absolute top-1 bottom-1 rounded-md border transition-colors ${
                            selected
                              ? 'border-accent bg-accent/70'
                              : 'border-accent/30 bg-accent/30 hover:bg-accent/50'
                          }`}
                          style={{ left: `${pos.left}%`, width: `${pos.width}%` }}
                        />
                      );
                    })}
                    {timeline.segments.length === 0 && (
                      <div className="flex h-full items-center justify-center text-[11px] text-faint">
                        No recording segments for {timeline.date}
                      </div>
                    )}
                  </div>
                  <div className="mt-1 flex flex-wrap items-center justify-between gap-2 text-[11px] text-faint">
                    <span>
                      {timeline.count} segment{timeline.count === 1 ? '' : 's'}
                      {timeline.status_detail ? ` · ${timeline.status_detail}` : ''}
                    </span>
                    {timelineLoading && <span>Loading Recording Timeline…</span>}
                  </div>
                </div>

                <div className="grid min-w-0 grid-cols-1 gap-4 lg:grid-cols-2">
                  <div className="min-w-0 space-y-2">
                    {timeline.segments.length === 0 ? (
                      <EmptyState icon="film" title="No clips on this date" detail="Try another date or check SD card connectivity." />
                    ) : (
                      timeline.segments.map((segment) => {
                        const selected = segment.clip_id === selectedClipId;
                        return (
                          <button
                            key={segment.clip_id}
                            type="button"
                            onClick={() => setSelectedClipId(segment.clip_id)}
                            className={`flex w-full min-w-0 items-center justify-between gap-3 rounded-xl border px-3 py-2 text-left transition-colors ${
                              selected
                                ? 'border-accent/50 bg-accent/10'
                                : 'border-line bg-panel/70 hover:border-accent/30'
                            }`}
                          >
                            <div className="min-w-0">
                              <div className="whitespace-nowrap font-mono text-sm tabular-nums text-ink">
                                {formatShortTime(segment.start_utc)} – {formatShortTime(segment.end_utc)}
                              </div>
                              <div className="truncate text-[11px] text-faint">
                                {formatDuration(segment.duration_seconds)} · {formatBytes(segment.size_bytes)}
                              </div>
                            </div>
                            <Badge tone={segment.event_type === 'motion' ? 'warn' : 'teal'}>
                              {titleCase(segment.event_type)}
                            </Badge>
                          </button>
                        );
                      })
                    )}
                  </div>
                  <div className="min-w-0">
                    {selectedClipId ? (
                      <div className="space-y-2">
                        <video
                          key={selectedClipId}
                          controls
                          playsInline
                          preload="metadata"
                          className="aspect-video w-full rounded-xl border border-line bg-black"
                          src={`/api/cameras/${encodeURIComponent(cameraId)}/recordings/stream?clip_id=${encodeURIComponent(selectedClipId)}`}
                        >
                          Your browser cannot play this clip.
                        </video>
                        <div className="flex min-w-0 items-center justify-between gap-2 text-[11px] text-faint">
                          <span className="truncate font-mono">{selectedClipId}</span>
                          <a
                            href={`/api/cameras/${encodeURIComponent(cameraId)}/recordings/stream?clip_id=${encodeURIComponent(selectedClipId)}`}
                            target="_blank"
                            rel="noreferrer"
                            className="shrink-0 text-accent underline underline-offset-2"
                          >
                            Open clip
                          </a>
                        </div>
                      </div>
                    ) : (
                      <EmptyState icon="film" title="Select a clip" detail="Pick a Recording Timeline segment to stream on demand." />
                    )}
                  </div>
                </div>
              </div>
            )}
            {!timeline && !timelineError && (
              <EmptyState icon="film" title="Loading Recording Timeline…" />
            )}
          </Card>
        </>
      )}
    </div>
  );
}
