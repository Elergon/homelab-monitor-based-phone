import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useApp } from '../AppContext';
import { Icon } from '../components/Icon';
import { Badge, Button, Card, EmptyState, ErrorNote, Stat } from '../components/Ui';
import { ApiError, apiGet, apiSend, fetchCameraSnapshot } from '../lib/api';
import { formatBytes, formatDuration, formatShortDateTime, formatShortTime, titleCase } from '../lib/format';
import type {
  CameraAlertsResponse,
  CameraDiagnostics,
  CameraListResponse,
  CameraStatus,
  CameraSummary,
  RecordingSegment,
  RecordingTimeline,
} from '../lib/types';

type TransportMode = 'auto' | 'fmp4' | 'mjpeg' | 'snapshot';

const TRANSPORT_OPTIONS: { value: TransportMode; label: string }[] = [
  { value: 'auto', label: 'Auto (WebRTC)' },
  { value: 'fmp4', label: 'Stream (fMP4)' },
  { value: 'mjpeg', label: 'MJPEG' },
  { value: 'snapshot', label: 'Snapshot' },
];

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

function waitForIceGathering(pc: RTCPeerConnection, timeoutMs: number): Promise<void> {
  if (pc.iceGatheringState === 'complete') return Promise.resolve();
  return new Promise((resolve) => {
    let done = false;
    const finish = () => {
      if (done) return;
      done = true;
      window.clearTimeout(timer);
      pc.removeEventListener('icegatheringstatechange', onChange);
      resolve();
    };
    const onChange = () => {
      if (pc.iceGatheringState === 'complete') finish();
    };
    const timer = window.setTimeout(finish, timeoutMs);
    pc.addEventListener('icegatheringstatechange', onChange);
  });
}

function waitForVideoFrame(
  videoRef: { current: HTMLVideoElement | null },
  pc: RTCPeerConnection,
  timeoutMs: number,
  isCancelled: () => boolean
): Promise<void> {
  return new Promise((resolve, reject) => {
    let done = false;
    const video = videoRef.current;
    const cleanup = () => {
      window.clearInterval(poll);
      window.clearTimeout(timer);
      video?.removeEventListener('loadeddata', check);
      video?.removeEventListener('playing', check);
    };
    const finish = (error?: Error) => {
      if (done) return;
      done = true;
      cleanup();
      if (error) reject(error);
      else resolve();
    };
    const check = () => {
      if (isCancelled()) {
        finish(new Error('cancelled'));
        return;
      }
      const current = videoRef.current;
      if (current && current.videoWidth > 0 && current.readyState >= 2) {
        finish();
        return;
      }
      if (pc.connectionState === 'failed' || pc.connectionState === 'disconnected') {
        finish(new Error('webrtc_connection_failed'));
      }
    };
    const poll = window.setInterval(check, 100);
    const timer = window.setTimeout(() => finish(new Error('webrtc_timeout')), timeoutMs);
    video?.addEventListener('loadeddata', check);
    video?.addEventListener('playing', check);
    check();
  });
}

function diagnosticsAuthHint(diagnostics: CameraDiagnostics | null): string {
  if (!diagnostics) return '';
  let hint = diagnostics.hint;
  if (diagnostics.auth_status === 'wrong_password') {
    hint = `${diagnostics.hint} Open iCSee → Settings → Security / Modify Password to confirm the device password, then update CAMERA_PASSWORD in .env and run: homelab restart`;
  } else if (diagnostics.auth_status === 'user_not_found') {
    hint = `${diagnostics.hint} Check CAMERA_USERNAME in .env (usually admin) and run: homelab restart`;
  } else if (diagnostics.auth_status === 'unreachable') {
    hint = `${diagnostics.hint} Verify the camera is powered on, on the same Wi-Fi/LAN, and CAMERA_HOST matches the camera IP.`;
  } else if (diagnostics.auth_status === 'ok') {
    hint = `${diagnostics.hint} DVRIP login is healthy; use Auto (WebRTC) or Stream (fMP4) for live video.`;
  }
  return hint;
}

export function CctvPage() {
  const { notify } = useApp();
  const [cameras, setCameras] = useState<CameraSummary[]>([]);
  const [cameraId, setCameraId] = useState<string>('');
  const [status, setStatus] = useState<CameraStatus | null>(null);
  const [diagnostics, setDiagnostics] = useState<CameraDiagnostics | null>(null);
  const [diagnosticsLoading, setDiagnosticsLoading] = useState(false);
  const [diagnosticsError, setDiagnosticsError] = useState('');
  const [alerts, setAlerts] = useState<CameraAlertsResponse | null>(null);
  const [profile, setProfile] = useState<'sub' | 'main'>('sub');
  const [transport, setTransport] = useState<TransportMode>('auto');
  const [fallbackNotice, setFallbackNotice] = useState('');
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
  const videoRef = useRef<HTMLVideoElement | null>(null);
  const pcRef = useRef<RTCPeerConnection | null>(null);
  const hasChosenTransportRef = useRef(false);
  const initializedCameraRef = useRef<string | null>(null);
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

  const loadDiagnostics = useCallback(
    async (id: string) => {
      if (!id) return;
      setDiagnosticsLoading(true);
      setDiagnosticsError('');
      try {
        const data = await apiGet<CameraDiagnostics>(`/api/cameras/${encodeURIComponent(id)}/diagnostics`);
        setDiagnostics(data);
      } catch (err) {
        setDiagnosticsError(err instanceof ApiError ? err.message : 'Unable to run camera diagnostics.');
      } finally {
        setDiagnosticsLoading(false);
      }
    },
    []
  );

  useEffect(() => {
    if (!cameraId) return;
    hasChosenTransportRef.current = false;
    initializedCameraRef.current = null;
    setTransport('auto');
    setFallbackNotice('');
    setDiagnostics(null);
    setDiagnosticsError('');
    void loadStatus(cameraId);
    void loadDiagnostics(cameraId);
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
  }, [cameraId, loadStatus, loadDiagnostics]);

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
    const intervalMs = transport === 'snapshot' ? 2000 : 4000;
    const timer = window.setInterval(() => void refresh(), intervalMs);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [cameraId, transport]);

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

  const currentCamera = useMemo(
    () => cameras.find((camera) => camera.id === cameraId) || null,
    [cameras, cameraId]
  );

  // Initialize transport once per camera (after initial go2rtc_running check);
  // periodic status polling must never overwrite an initialized or fallback transport.
  useEffect(() => {
    if (!currentCamera || !cameraId) return;
    if (initializedCameraRef.current === cameraId) return;
    if (hasChosenTransportRef.current) {
      initializedCameraRef.current = cameraId;
      return;
    }
    if (currentCamera.adapter === 'mock') {
      setTransport('snapshot');
      initializedCameraRef.current = cameraId;
      return;
    }
    if (!status) return;
    setTransport(status.go2rtc_running ? 'auto' : 'snapshot');
    initializedCameraRef.current = cameraId;
  }, [currentCamera, status, cameraId]);

  const streamName = cameraId ? `${cameraId}_${profile}` : '';
  const streamEncoded = encodeURIComponent(streamName);
  const streamMp4Url = `/go2rtc/api/stream.mp4?src=${streamEncoded}`;
  const streamMjpegUrl = `/go2rtc/api/stream.mjpeg?src=${streamEncoded}`;

  // Native WebRTC player (zero external libraries; pure LAN/Tailscale ICE).
  useEffect(() => {
    if (!cameraId) return;
    const isMock = currentCamera?.adapter === 'mock';
    const go2rtcReady = Boolean(status?.go2rtc_running);
    if (transport !== 'auto' || isMock || !go2rtcReady) {
      if (pcRef.current) {
        try {
          pcRef.current.close();
        } catch {
          /* ignore */
        }
        pcRef.current = null;
      }
      return;
    }
    let cancelled = false;
    let pc: RTCPeerConnection | null = null;
    const video = videoRef.current;
    if (video) video.srcObject = null;

    const run = async () => {
      pc = new RTCPeerConnection({ iceServers: [] });
      pcRef.current = pc;
      pc.addTransceiver('video', { direction: 'recvonly' });
      pc.addTransceiver('audio', { direction: 'recvonly' });
      const remoteStream = new MediaStream();
      pc.ontrack = (event) => {
        if (cancelled) return;
        const target = videoRef.current;
        if (!target) return;
        if (event.streams && event.streams[0]) {
          target.srcObject = event.streams[0];
        } else {
          remoteStream.addTrack(event.track);
          target.srcObject = remoteStream;
        }
        void target.play().catch(() => undefined);
      };
      const offer = await pc.createOffer();
      await pc.setLocalDescription(offer);
      await waitForIceGathering(pc, 1200);
      if (cancelled) throw new Error('cancelled');
      const localSdp = pc.localDescription?.sdp || offer.sdp || '';
      const response = await fetch(`/go2rtc/api/webrtc?src=${encodeURIComponent(streamName)}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: localSdp,
        cache: 'no-store',
      });
      if (!response.ok) {
        const errText = await response.text().catch(() => '');
        throw new Error(`webrtc_http_${response.status}${errText ? `: ${errText}` : ''}`);
      }
      const answerSdp = await response.text();
      if (cancelled) throw new Error('cancelled');
      await pc.setRemoteDescription({ type: 'answer', sdp: answerSdp });
      await waitForVideoFrame(videoRef, pc, 4500, () => cancelled);
    };

    void run().catch((err: unknown) => {
      if (cancelled) return;
      if (pc) {
        try {
          pc.close();
        } catch {
          /* ignore */
        }
      }
      if (pcRef.current === pc) pcRef.current = null;
      hasChosenTransportRef.current = true;
      const errorText = err instanceof Error ? err.message : String(err);
      if (/codec|h265|hevc|500/i.test(errorText)) {
        setFallbackNotice(
          'Camera stream uses HEVC (H.265) — switched automatically to Stream (fMP4) for hardware-accelerated playback.'
        );
      } else {
        setFallbackNotice('WebRTC unavailable — automatically switched to Stream (fMP4).');
      }
      setTransport('fmp4');
    });

    return () => {
      cancelled = true;
      if (pc) {
        pc.ontrack = null;
        try {
          pc.close();
        } catch {
          /* ignore */
        }
      }
      if (pcRef.current === pc) pcRef.current = null;
      if (videoRef.current) videoRef.current.srcObject = null;
    };
  }, [transport, cameraId, profile, currentCamera?.adapter, status?.go2rtc_running, streamName]);

  useEffect(() => {
    return () => {
      if (pcRef.current) {
        try {
          pcRef.current.close();
        } catch {
          /* ignore */
        }
        pcRef.current = null;
      }
    };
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

  const selectTransport = (mode: TransportMode) => {
    hasChosenTransportRef.current = true;
    setFallbackNotice('');
    setTransport(mode);
  };

  const reconnect = async () => {
    if (!cameraId) return;
    setBusy(true);
    try {
      const updated = await apiSend<CameraStatus>('POST', `/api/cameras/${encodeURIComponent(cameraId)}/reconnect`);
      setStatus(updated);
      notify('Camera reconnect triggered and go2rtc streams refreshed.', 'ok');
      await loadCameras();
      await loadDiagnostics(cameraId);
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

  const effectiveState =
    snapshotState === 'online' ? 'online' : snapshotState === 'reconnecting' ? 'reconnecting' : status?.state || 'offline';
  const stateBadgeTone = effectiveState === 'online' ? 'ok' : effectiveState === 'reconnecting' ? 'warn' : 'muted';
  const reconnectText =
    effectiveState === 'reconnecting'
      ? `Reconnecting… last seen ${snapshotLastSeen}s ago`
      : effectiveState === 'online'
        ? 'Live'
        : 'Offline';

  const isMock = currentCamera?.adapter === 'mock';
  const go2rtcDown = Boolean(status && !status.go2rtc_running);
  const showSnapshotExplanation = transport === 'snapshot' && (isMock || go2rtcDown);
  const activeTransportLabel =
    transport === 'auto' ? 'Auto (WebRTC)' : transport === 'fmp4' ? 'Stream (fMP4)' : transport === 'mjpeg' ? 'MJPEG' : 'Snapshot';
  const snapshotImgSrc = snapshotUrl || `/api/cameras/${encodeURIComponent(cameraId)}/snapshot`;

  const diagnosticsPorts = diagnostics
    ? [
        { label: 'go2rtc (:1984)', ok: diagnostics.go2rtc_running, value: diagnostics.go2rtc_running ? 'Running' : 'Stopped' },
        { label: 'DVRIP (:34567)', ok: diagnostics.ports.dvrip, value: diagnostics.ports.dvrip ? 'Open' : 'Closed' },
        { label: 'RTSP (:554)', ok: diagnostics.ports.rtsp, value: diagnostics.ports.rtsp ? 'Open' : 'Closed' },
        { label: 'ONVIF (:8899)', ok: diagnostics.ports.onvif, value: diagnostics.ports.onvif ? 'Open' : 'Closed' },
        { label: 'HTTP (:80)', ok: diagnostics.ports.http, value: diagnostics.ports.http ? 'Open' : 'Closed' },
      ]
    : [];

  return (
    <div className="min-w-0 space-y-3">
      {error && <ErrorNote message={error} onRetry={() => void loadCameras()} />}
      {cameras.length > 1 && (
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <span className="text-xs text-[var(--ink-on-canvas-muted)]">Camera Feed</span>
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
          <div className="grid min-w-0 grid-cols-1 gap-3 xl:grid-cols-3">
            <Card
              className="burrow-cctv-main-card xl:col-span-2"
              title={currentCamera?.name ? `${currentCamera.name} Camera Feed` : 'Camera Feed'}
              subtitle={profile === 'sub' ? 'Sub-Stream · pre-warmed, zero transcoding' : 'Main Stream · on demand'}
              icon="camera"
              right={<Badge tone={stateBadgeTone}>{reconnectText}</Badge>}
            >
              <div className="mb-1.5 flex min-w-0 flex-wrap items-center justify-between gap-1.5">
                <div className="inline-flex flex-wrap rounded-lg border border-line bg-tile p-0.5 text-[11px]">
                  {TRANSPORT_OPTIONS.map((option) => (
                    <button
                      key={option.value}
                      type="button"
                      onClick={() => selectTransport(option.value)}
                      className={`rounded-md px-2 py-1 font-semibold transition-colors ${
                        transport === option.value ? 'bg-surface2 text-accent' : 'text-muted hover:text-ink'
                      }`}
                    >
                      {option.label}
                    </button>
                  ))}
                </div>
                <div className="flex flex-wrap items-center gap-1.5">
                  <div className="inline-flex rounded-lg border border-line bg-tile p-0.5 text-[11px]">
                    <button
                      type="button"
                      onClick={() => setProfile('sub')}
                      className={`rounded-md px-2 py-1 font-semibold ${
                        profile === 'sub' ? 'bg-surface2 text-accent' : 'text-muted hover:text-ink'
                      }`}
                    >
                      Sub-Stream
                    </button>
                    <button
                      type="button"
                      onClick={() => setProfile('main')}
                      className={`rounded-md px-2 py-1 font-semibold ${
                        profile === 'main' ? 'bg-surface2 text-accent' : 'text-muted hover:text-ink'
                      }`}
                    >
                      Main Stream
                    </button>
                  </div>
                  <Button size="sm" icon="refresh" tone="primary" onClick={() => void reconnect()} disabled={busy}>
                    Reconnect
                  </Button>
                  <Button size="sm" icon="external" onClick={() => void toggleFullscreen()}>
                    {isFullscreen ? 'Exit Fullscreen' : 'Fullscreen'}
                  </Button>
                </div>
              </div>

              {(showSnapshotExplanation || fallbackNotice) && (
                <div className="mb-1.5 flex items-center justify-between gap-2 rounded-lg border border-amber/30 bg-amber/10 px-2.5 py-1 text-[10.5px] text-amber">
                  <span className="min-w-0 flex-1">
                    {fallbackNotice ||
                      (isMock
                        ? 'Mock Camera Adapter is active — live go2rtc video is unavailable, showing Snapshot preview. Set CAMERA_ADAPTER=xiongmai_dvrip in .env to enable live video.'
                        : 'go2rtc is not running on :1984 — showing Snapshot preview. Start go2rtc or run scripts/watchdog.sh.')}
                  </span>
                  {fallbackNotice && (
                    <button
                      type="button"
                      onClick={() => setFallbackNotice('')}
                      aria-label="Dismiss notice"
                      className="shrink-0 text-sm leading-none text-amber/80 hover:text-amber"
                    >
                      ×
                    </button>
                  )}
                </div>
              )}

              <div
                ref={panelRef}
                className="burrow-cctv-player-frame relative aspect-video w-full overflow-hidden rounded-xl border border-line bg-black"
              >
                {transport === 'snapshot' ? (
                  <img
                    key={`${cameraId}-${profile}-snapshot`}
                    src={snapshotImgSrc}
                    alt={`${currentCamera?.name || 'Camera'} ${profile === 'sub' ? 'Sub-Stream' : 'Main Stream'} snapshot`}
                    className="h-full w-full object-contain"
                  />
                ) : transport === 'mjpeg' ? (
                  <img
                    key={`${cameraId}-${profile}-mjpeg`}
                    src={streamMjpegUrl}
                    alt={`${currentCamera?.name || 'Camera'} ${profile} MJPEG stream`}
                    className="h-full w-full object-contain"
                    onError={() => {
                      hasChosenTransportRef.current = true;
                      setFallbackNotice('MJPEG stream failed — automatically switched to Snapshot last-good-frame.');
                      setTransport('snapshot');
                    }}
                  />
                ) : (
                  <video
                    ref={videoRef}
                    key={`${cameraId}-${profile}-${transport === 'fmp4' ? 'fmp4' : 'webrtc'}`}
                    autoPlay
                    playsInline
                    muted
                    poster={snapshotImgSrc || undefined}
                    controls={transport === 'fmp4'}
                    src={transport === 'fmp4' ? streamMp4Url : undefined}
                    className="h-full w-full object-contain"
                    onError={() => {
                      hasChosenTransportRef.current = true;
                      if (transport === 'fmp4') {
                        setFallbackNotice(
                          'This browser cannot decode HEVC (H.265) in <video> — switched to Live Snapshot mode (2s refresh). Chrome on Galaxy A51 decodes fMP4 in hardware.'
                        );
                        setTransport('snapshot');
                      } else if (transport === 'auto') {
                        setFallbackNotice('WebRTC playback failed — automatically switched to Stream (fMP4).');
                        setTransport('fmp4');
                      }
                    }}
                  >
                    Your browser cannot play this live stream.
                  </video>
                )}

                <div className="pointer-events-none absolute left-2 top-2 flex items-center gap-2 rounded-full bg-black/70 px-2.5 py-1 text-[10px] font-semibold text-[var(--ink-on-canvas)]">
                  <span
                    className="h-1.5 w-1.5 rounded-full"
                    style={{
                      background:
                        effectiveState === 'online'
                          ? 'var(--status-ok)'
                          : effectiveState === 'reconnecting'
                            ? 'var(--status-warn)'
                            : 'var(--status-danger)',
                    }}
                  />
                  <span className="max-w-[160px] truncate">{currentCamera?.name || 'Camera'}</span>
                  <span className="text-[var(--ink-on-canvas-muted)]">
                    {profile === 'sub' ? 'Sub-Stream' : 'Main Stream'} · {activeTransportLabel}
                  </span>
                </div>
                {transport === 'snapshot' && snapshotState !== 'online' && (
                  <div className="pointer-events-none absolute bottom-2 left-2 max-w-[calc(100%-1rem)] rounded-xl border border-[var(--gold-soft)] bg-black/75 px-2.5 py-1 text-[11px] text-[var(--gold)]">
                    {snapshotState === 'reconnecting'
                      ? `Reconnecting… showing last-good Snapshot frame (${snapshotLastSeen}s ago)`
                      : 'Camera offline — showing last-good or placeholder frame'}
                  </div>
                )}
              </div>

              <div className="mt-2 grid min-w-0 grid-cols-2 gap-2 sm:grid-cols-4">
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
                  <span className="whitespace-nowrap">go2rtc: {status.go2rtc_running ? 'running' : 'not running'}</span>
                </div>
              )}
            </Card>

            <div className="min-w-0 space-y-3">
              <Card
                title="Live CCTV Diagnostics"
                subtitle="Port reachability · go2rtc · DVRIP Sofia Auth"
                icon="activity"
                right={
                  <Button
                    size="sm"
                    icon="refresh"
                    tone="primary"
                    disabled={diagnosticsLoading}
                    onClick={() => void loadDiagnostics(cameraId)}
                  >
                    {diagnosticsLoading ? 'Running…' : 'Run Diagnostics'}
                  </Button>
                }
              >
                {diagnosticsError && <ErrorNote message={diagnosticsError} onRetry={() => void loadDiagnostics(cameraId)} />}
                {diagnostics ? (
                  <div className="space-y-2">
                    <div className="grid min-w-0 grid-cols-2 gap-1.5">
                      {diagnosticsPorts.map((item) => (
                        <div
                          key={item.label}
                          className="flex min-w-0 items-center justify-between gap-2 rounded-lg border border-line bg-tile px-2 py-1 text-[10px]"
                        >
                          <span className="truncate text-muted">{item.label}</span>
                          <span className="inline-flex shrink-0 items-center gap-1 font-mono font-semibold tabular-nums">
                            <span
                              className="h-1.5 w-1.5 rounded-full"
                              style={{ background: item.ok ? 'var(--status-ok)' : 'var(--status-danger)' }}
                            />
                            <span className={item.ok ? 'text-emerald' : 'text-rose'}>{item.value}</span>
                          </span>
                        </div>
                      ))}
                      <div className="col-span-2 flex min-w-0 items-center justify-between gap-2 rounded-lg border border-line bg-tile px-2 py-1 text-[10px]">
                        <span className="truncate text-muted">Auth Status</span>
                        <span className="inline-flex shrink-0 items-center gap-1 font-mono font-semibold">
                          <span
                            className="h-1.5 w-1.5 rounded-full"
                            style={{
                              background:
                                diagnostics.auth_status === 'ok'
                                  ? 'var(--status-ok)'
                                  : diagnostics.auth_status === 'not_applicable'
                                    ? 'var(--ink-muted)'
                                    : 'var(--status-danger)',
                            }}
                          />
                          <span className={diagnostics.auth_status === 'ok' ? 'text-emerald' : 'text-amber'}>
                            {diagnostics.auth_status}
                            {diagnostics.auth_ret !== null ? ` (${diagnostics.auth_ret})` : ''}
                          </span>
                        </span>
                      </div>
                    </div>
                    <p className="rounded-lg border border-line bg-tile px-2.5 py-2 text-[11px] leading-relaxed text-muted">
                      {diagnosticsAuthHint(diagnostics)}
                    </p>
                    <div className="flex min-w-0 flex-wrap items-center justify-between gap-2 text-[10px] text-faint">
                      <span className="truncate">Streams: {diagnostics.go2rtc_streams.join(', ') || 'none'}</span>
                      <span className="whitespace-nowrap font-mono tabular-nums">
                        {formatShortDateTime(diagnostics.checked_at_utc)}
                      </span>
                    </div>
                  </div>
                ) : diagnosticsLoading ? (
                  <EmptyState icon="activity" title="Running camera diagnostics…" />
                ) : (
                  <EmptyState
                    icon="activity"
                    title="Diagnostics not loaded"
                    detail="Tap Run Diagnostics to probe go2rtc, DVRIP, RTSP, ONVIF, HTTP, and Auth Status."
                  />
                )}
              </Card>

              <Card title="Camera Alerts" subtitle="Phase 2 · Camera Alert & Alert Verdict" icon="shield">
                {alerts ? (
                  <div className="space-y-2.5">
                    <Badge tone={alerts.enabled ? 'ok' : 'muted'}>
                      {alerts.enabled ? 'Phase 2 Enabled' : 'Disabled until Phase 1 soak test passes'}
                    </Badge>
                    <p className="text-xs leading-relaxed text-muted">{alerts.message}</p>
                    <div className="rounded-xl border border-line bg-tile p-2.5 text-[11px] text-faint">
                      Ready for <span className="text-muted">n8n</span> webhook + VLM{' '}
                      <span className="text-muted">Alert Verdict</span> classification once Phase 1 soak testing completes.
                    </div>
                    {alerts.enabled && alerts.alerts.length === 0 && (
                      <p className="text-xs text-faint">No Camera Alerts recorded yet.</p>
                    )}
                    {alerts.enabled && alerts.alerts.length > 0 && (
                      <ul className="space-y-1.5">
                        {alerts.alerts.map((alert) => (
                          <li key={alert.id} className="rounded-xl border border-line bg-tile p-2 text-xs">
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
              <div className="space-y-3">
                <div className="min-w-0">
                  <div className="flex items-center justify-between font-mono text-[10px] text-faint">
                    <span>00:00</span>
                    <span>06:00</span>
                    <span>12:00</span>
                    <span>18:00</span>
                    <span>24:00</span>
                  </div>
                  <div className="relative mt-1 h-8 w-full overflow-hidden rounded-xl border border-line bg-tile">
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

                <div className="grid min-w-0 grid-cols-1 gap-3 lg:grid-cols-2">
                  <div className="min-w-0 space-y-1.5">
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
                                : 'border-line bg-tile hover:border-accent/30'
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
