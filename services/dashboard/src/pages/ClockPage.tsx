import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useApp } from '../AppContext';
import { Icon } from '../components/Icon';
import { Badge, Button, Card, EmptyState, ErrorNote, Field, ProgressBar, Toggle } from '../components/Ui';
import { ApiError, apiGet, apiSend } from '../lib/api';
import {
  formatDuration,
  formatShortDateTime,
  formatStopwatch,
  formatTimeOfDay,
  repeatDaysLabel,
  titleCase,
} from '../lib/format';
import type {
  AlarmListResponse,
  AlarmPayload,
  ClockAlarm,
  ClockNow,
  TimerItem,
  TimerListResponse,
} from '../lib/types';

type ClockTab = 'alarms' | 'timers' | 'stopwatch';

const DAY_LABELS = ['M', 'T', 'W', 'T', 'F', 'S', 'S'];
const TIMER_PRESETS = [
  { label: '1m', seconds: 60 },
  { label: '5m', seconds: 300 },
  { label: '10m', seconds: 600 },
  { label: '15m', seconds: 900 },
  { label: '30m', seconds: 1800 },
];

interface AlarmFormState {
  id: number | null;
  label: string;
  time: string;
  repeatDays: number[];
  enabled: boolean;
  mirrorSamsung: boolean;
  soundUri: string;
}

const EMPTY_ALARM_FORM: AlarmFormState = {
  id: null,
  label: 'Wake Up',
  time: '06:30',
  repeatDays: [0, 1, 2, 3, 4],
  enabled: true,
  mirrorSamsung: false,
  soundUri: '',
};

export function ClockPage() {
  const { notify } = useApp();
  const [tab, setTab] = useState<ClockTab>('alarms');
  const [alarms, setAlarms] = useState<ClockAlarm[]>([]);
  const [timers, setTimers] = useState<TimerItem[]>([]);
  const [clockNow, setClockNow] = useState<ClockNow | null>(null);
  const [clockOffset, setClockOffset] = useState(0);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [formOpen, setFormOpen] = useState(false);
  const [alarmForm, setAlarmForm] = useState<AlarmFormState>(EMPTY_ALARM_FORM);
  const [timerLabel, setTimerLabel] = useState('Tea');
  const [customMinutes, setCustomMinutes] = useState('5');
  const [customSeconds, setCustomSeconds] = useState('0');
  const [tick, setTick] = useState(0);

  /* Stopwatch state */
  const [swRunning, setSwRunning] = useState(false);
  const [swElapsed, setSwElapsed] = useState(0);
  const [swLaps, setSwLaps] = useState<number[]>([]);
  const swStartRef = useRef(0);
  const swRafRef = useRef<number | null>(null);

  const loadAlarms = useCallback(async () => {
    try {
      const data = await apiGet<AlarmListResponse>('/api/alarms');
      setAlarms(data.alarms);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : 'Unable to load Clock Alarms.');
    }
  }, []);

  const loadTimers = useCallback(async () => {
    try {
      const data = await apiGet<TimerListResponse>('/api/timers');
      setTimers(data.timers);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : 'Unable to load Timers.');
    }
  }, []);

  const loadClock = useCallback(async () => {
    try {
      const data = await apiGet<ClockNow>('/api/clock/now');
      setClockNow(data);
      setClockOffset(data.now_utc_epoch - Date.now() / 1000);
      setError('');
    } catch {
      /* optional status chip */
    }
  }, []);

  const loadAll = useCallback(async () => {
    await Promise.all([loadAlarms(), loadTimers(), loadClock()]);
  }, [loadAlarms, loadTimers, loadClock]);

  useEffect(() => {
    void loadAll();
    const poll = window.setInterval(() => void loadAll(), 8000);
    const ticker = window.setInterval(() => setTick((value) => value + 1), 500);
    return () => {
      window.clearInterval(poll);
      window.clearInterval(ticker);
    };
  }, [loadAll]);

  const serverNow = Date.now() / 1000 + clockOffset;
  void tick;

  const timerRemaining = useCallback(
    (timer: TimerItem): number => {
      if (timer.status === 'running') return Math.max(0, timer.expires_at_utc - serverNow);
      if (timer.status === 'paused') return Math.max(0, timer.paused_remaining_seconds ?? 0);
      return 0;
    },
    [serverNow]
  );

  const activeTimerCount = useMemo(
    () => timers.filter((timer) => timer.status === 'running' || timer.status === 'paused' || timer.status === 'ringing').length,
    [timers]
  );

  /* Alarm actions */
  const openCreateAlarm = () => {
    setAlarmForm(EMPTY_ALARM_FORM);
    setFormOpen(true);
  };

  const openEditAlarm = (alarm: ClockAlarm) => {
    setAlarmForm({
      id: alarm.id,
      label: alarm.label,
      time: formatTimeOfDay(alarm.hour, alarm.minute),
      repeatDays: [...alarm.repeat_days],
      enabled: alarm.enabled,
      mirrorSamsung: alarm.mirror_samsung_clock,
      soundUri: alarm.sound_uri || '',
    });
    setFormOpen(true);
  };

  const submitAlarm = async () => {
    const [hourText, minuteText] = alarmForm.time.split(':');
    const hour = Number(hourText);
    const minute = Number(minuteText);
    if (!Number.isInteger(hour) || !Number.isInteger(minute)) {
      notify('Choose a valid alarm time.', 'warn');
      return;
    }
    const payload: AlarmPayload = {
      label: alarmForm.label.trim() || 'Alarm',
      hour,
      minute,
      repeat_days: [...alarmForm.repeatDays].sort((a, b) => a - b),
      enabled: alarmForm.enabled,
      mirror_samsung_clock: alarmForm.mirrorSamsung,
      sound_uri: alarmForm.soundUri.trim() || null,
    };
    setBusy(true);
    try {
      if (alarmForm.id === null) {
        await apiSend<ClockAlarm>('POST', '/api/alarms', payload);
        notify('Clock Alarm created.', 'ok');
      } else {
        await apiSend<ClockAlarm>('PATCH', `/api/alarms/${alarmForm.id}`, payload);
        notify('Clock Alarm updated.', 'ok');
      }
      setFormOpen(false);
      await loadAll();
    } catch (err) {
      if (err instanceof ApiError && err.code !== 'unauthorized' && err.code !== 'auth_not_configured') {
        notify(err.message, 'danger');
      }
    } finally {
      setBusy(false);
    }
  };

  const toggleAlarm = async (alarm: ClockAlarm) => {
    try {
      await apiSend<ClockAlarm>('PATCH', `/api/alarms/${alarm.id}`, { enabled: !alarm.enabled });
      await loadAll();
    } catch (err) {
      if (err instanceof ApiError && err.code !== 'unauthorized' && err.code !== 'auth_not_configured') {
        notify(err.message, 'danger');
      }
    }
  };

  const deleteAlarm = async (alarm: ClockAlarm) => {
    try {
      await apiSend<{ deleted: boolean; id: number }>('DELETE', `/api/alarms/${alarm.id}`);
      notify('Clock Alarm deleted.', 'ok');
      await loadAll();
    } catch (err) {
      if (err instanceof ApiError && err.code !== 'unauthorized' && err.code !== 'auth_not_configured') {
        notify(err.message, 'danger');
      }
    }
  };

  const dismissAlarm = async (alarmId: number) => {
    try {
      await apiSend<ClockAlarm>('POST', `/api/alarms/${alarmId}/dismiss`);
      notify('Clock Alarm dismissed.', 'ok');
      await loadAll();
    } catch (err) {
      if (err instanceof ApiError && err.code !== 'unauthorized' && err.code !== 'auth_not_configured') {
        notify(err.message, 'danger');
      }
    }
  };

  const snoozeAlarm = async (alarmId: number) => {
    try {
      await apiSend<ClockAlarm>('POST', `/api/alarms/${alarmId}/snooze`, { minutes: 5 });
      notify('Clock Alarm snoozed for 5 minutes.', 'ok');
      await loadAll();
    } catch (err) {
      if (err instanceof ApiError && err.code !== 'unauthorized' && err.code !== 'auth_not_configured') {
        notify(err.message, 'danger');
      }
    }
  };

  /* Timer actions */
  const createTimer = async (durationSeconds: number, label?: string) => {
    if (!Number.isFinite(durationSeconds) || durationSeconds <= 0) {
      notify('Timer duration must be at least 1 second.', 'warn');
      return;
    }
    setBusy(true);
    try {
      await apiSend<TimerItem>('POST', '/api/timers', {
        label: (label || timerLabel).trim() || 'Timer',
        duration_seconds: Math.round(durationSeconds),
      });
      notify('Timer started.', 'ok');
      await loadAll();
    } catch (err) {
      if (err instanceof ApiError && err.code !== 'unauthorized' && err.code !== 'auth_not_configured') {
        notify(err.message, 'danger');
      }
    } finally {
      setBusy(false);
    }
  };

  const timerAction = async (timer: TimerItem, action: 'pause' | 'resume' | 'dismiss') => {
    try {
      await apiSend<TimerItem>('POST', `/api/timers/${timer.id}/${action}`);
      notify(`Timer ${action}${action === 'dismiss' ? 'ed' : 'd'}.`, 'ok');
      await loadAll();
    } catch (err) {
      if (err instanceof ApiError && err.code !== 'unauthorized' && err.code !== 'auth_not_configured') {
        notify(err.message, 'danger');
      }
    }
  };

  const deleteTimer = async (timer: TimerItem) => {
    try {
      await apiSend<{ deleted: boolean; id: number }>('DELETE', `/api/timers/${timer.id}`);
      notify('Timer deleted.', 'ok');
      await loadAll();
    } catch (err) {
      if (err instanceof ApiError && err.code !== 'unauthorized' && err.code !== 'auth_not_configured') {
        notify(err.message, 'danger');
      }
    }
  };

  /* Stopwatch loop */
  useEffect(() => {
    if (!swRunning) return;
    let active = true;
    const step = () => {
      if (!active) return;
      setSwElapsed(performance.now() - swStartRef.current);
      swRafRef.current = window.requestAnimationFrame(step);
    };
    swRafRef.current = window.requestAnimationFrame(step);
    return () => {
      active = false;
      if (swRafRef.current !== null) window.cancelAnimationFrame(swRafRef.current);
    };
  }, [swRunning]);

  const stopwatchCurrent = swRunning ? performance.now() - swStartRef.current : swElapsed;

  const toggleStopwatch = () => {
    if (swRunning) {
      setSwElapsed(performance.now() - swStartRef.current);
      setSwRunning(false);
    } else {
      swStartRef.current = performance.now() - swElapsed;
      setSwRunning(true);
    }
  };

  const lapStopwatch = () => {
    if (!swRunning && swElapsed === 0) return;
    setSwLaps((laps) => [swRunning ? performance.now() - swStartRef.current : swElapsed, ...laps]);
  };

  const resetStopwatch = () => {
    setSwRunning(false);
    setSwElapsed(0);
    setSwLaps([]);
  };

  const ringingAlarms = alarms.filter((alarm) => alarm.ringing);
  const ringingTimers = timers.filter((timer) => timer.status === 'ringing');

  return (
    <div className="min-w-0 space-y-4">
      {error && <ErrorNote message={error} onRetry={() => void loadAll()} />}

      <div className="flex min-w-0 flex-wrap items-center justify-between gap-3">
        <div className="inline-flex rounded-xl border border-line2 bg-surface2 p-1 text-sm">
          {(['alarms', 'timers', 'stopwatch'] as const).map((item) => (
            <button
              key={item}
              type="button"
              onClick={() => setTab(item)}
              className={`rounded-lg px-4 py-2 font-medium capitalize transition-colors ${
                tab === item ? 'bg-accent/15 text-accent' : 'text-muted hover:text-ink'
              }`}
            >
              {item === 'alarms' ? 'Alarms' : item === 'timers' ? 'Timers' : 'Stopwatch'}
            </button>
          ))}
        </div>
        <div className="flex min-w-0 flex-wrap items-center gap-2 text-xs text-muted">
          {clockNow && (
            <span className="rounded-full border border-line bg-panel px-3 py-1 font-mono tabular-nums">
              Server {formatShortDateTime(clockNow.now_utc_epoch)} · {clockNow.timezone}
            </span>
          )}
          <Badge tone="teal">
            <Icon name="bell" size={12} /> {alarms.filter((alarm) => alarm.enabled).length} active alarms
          </Badge>
          <Badge tone="muted">
            <Icon name="timer" size={12} /> {activeTimerCount} active timers
          </Badge>
        </div>
      </div>

      {(ringingAlarms.length > 0 || ringingTimers.length > 0) && (
        <div className="space-y-2 rounded-2xl border border-amber/40 bg-amber/10 p-3">
          {ringingAlarms.map((alarm) => (
            <div key={`ring-a-${alarm.id}`} className="flex min-w-0 flex-wrap items-center justify-between gap-2">
              <div className="flex min-w-0 items-center gap-2 text-sm font-medium text-amber">
                <Icon name="bell" size={16} className="animate-soft-pulse" />
                <span className="truncate">Ringing Clock Alarm · {alarm.label}</span>
              </div>
              <div className="flex shrink-0 gap-2">
                <Button size="sm" tone="primary" icon="stop" onClick={() => void dismissAlarm(alarm.id)}>
                  Stop
                </Button>
                <Button size="sm" tone="warn" icon="timer" onClick={() => void snoozeAlarm(alarm.id)}>
                  Snooze 5m
                </Button>
              </div>
            </div>
          ))}
          {ringingTimers.map((timer) => (
            <div key={`ring-t-${timer.id}`} className="flex min-w-0 flex-wrap items-center justify-between gap-2">
              <div className="flex min-w-0 items-center gap-2 text-sm font-medium text-amber">
                <Icon name="timer" size={16} className="animate-soft-pulse" />
                <span className="truncate">Ringing Timer · {timer.label}</span>
              </div>
              <Button size="sm" tone="primary" icon="stop" onClick={() => void timerAction(timer, 'dismiss')}>
                Stop
              </Button>
            </div>
          ))}
        </div>
      )}

      {tab === 'alarms' && (
        <div className="grid min-w-0 grid-cols-1 gap-4 xl:grid-cols-3">
          <Card
            className="xl:col-span-2"
            title="Clock Alarms"
            subtitle="Canonical source of truth with optional Samsung Clock mirror"
            icon="bell"
            right={
              <Button size="sm" tone="primary" icon="plus" onClick={openCreateAlarm}>
                Add Clock Alarm
              </Button>
            }
          >
            {alarms.length === 0 ? (
              <EmptyState icon="bell" title="No Clock Alarms yet" detail="Add a Clock Alarm to schedule a wake-up or reminder." />
            ) : (
              <div className="space-y-3">
                {alarms.map((alarm) => (
                  <div key={alarm.id} className="min-w-0 rounded-2xl border border-line bg-panel/70 p-3">
                    <div className="flex min-w-0 flex-wrap items-center justify-between gap-3">
                      <div className="min-w-0">
                        <div className="flex min-w-0 items-center gap-2">
                          <span
                            className={`whitespace-nowrap font-mono text-3xl font-semibold tabular-nums ${
                              alarm.enabled ? 'text-ink' : 'text-faint'
                            }`}
                          >
                            {formatTimeOfDay(alarm.hour, alarm.minute)}
                          </span>
                          {alarm.ringing && <Badge tone="warn">Ringing</Badge>}
                          {alarm.mirror_samsung_clock && <Badge tone="teal">Mirror {titleCase(alarm.samsung_mirror_status || 'enabled')}</Badge>}
                        </div>
                        <div className="mt-1 truncate text-sm text-muted">{alarm.label}</div>
                        <div className="mt-1.5 flex flex-wrap items-center gap-1.5">
                          <div className="flex gap-1">
                            {DAY_LABELS.map((label, index) => {
                              const active = alarm.repeat_days.includes(index);
                              return (
                                <span
                                  key={`${alarm.id}-${index}`}
                                  className={`flex h-5 w-5 items-center justify-center rounded-full border text-[10px] font-semibold ${
                                    active
                                      ? 'border-accent/40 bg-accent/15 text-accent'
                                      : 'border-line bg-surface2 text-faint'
                                  }`}
                                >
                                  {label}
                                </span>
                              );
                            })}
                          </div>
                          <span className="text-[11px] text-faint">{repeatDaysLabel(alarm.repeat_days)}</span>
                        </div>
                        <div className="mt-1 text-[11px] text-faint">
                          {alarm.next_trigger_at_utc
                            ? `Next trigger ${formatShortDateTime(alarm.next_trigger_at_utc)}`
                            : alarm.enabled
                              ? 'Next trigger pending'
                              : 'Disabled'}
                        </div>
                      </div>
                      <div className="flex shrink-0 items-center gap-2">
                        <Toggle checked={alarm.enabled} onChange={() => void toggleAlarm(alarm)} label={`Enable ${alarm.label}`} />
                        <Button size="sm" tone="ghost" icon="edit" onClick={() => openEditAlarm(alarm)} title="Edit Clock Alarm" />
                        <Button
                          size="sm"
                          tone="ghost"
                          icon="trash"
                          onClick={() => void deleteAlarm(alarm)}
                          title="Delete Clock Alarm"
                        />
                      </div>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </Card>

          <Card title="Alarm Tips" icon="shield">
            <ul className="space-y-2 text-xs leading-relaxed text-muted">
              <li>Clock Alarms are stored atomically in SQLite WAL on the Primary Host.</li>
              <li>Repeat days use Monday-first mapping (0 = Mon … 6 = Sun); empty repeat days creates a one-shot Clock Alarm.</li>
              <li>&quot;Mirror to Samsung Clock&quot; is an optional one-way failsafe; the Home Agent and Dashboard remain canonical.</li>
              <li>During weak Wi-Fi or screen-off periods, Termux audio + high-priority notifications ring via the clock-service scheduler.</li>
            </ul>
          </Card>
        </div>
      )}

      {tab === 'alarms' && formOpen && (
        <Card title={alarmForm.id === null ? 'New Clock Alarm' : 'Edit Clock Alarm'} icon="edit">
          <div className="grid min-w-0 grid-cols-1 gap-3 sm:grid-cols-2">
            <Field label="Label">
              <input
                value={alarmForm.label}
                onChange={(event) => setAlarmForm((form) => ({ ...form, label: event.target.value }))}
                placeholder="Wake Up"
              />
            </Field>
            <Field label="Time (24h)">
              <input
                type="time"
                value={alarmForm.time}
                onChange={(event) => setAlarmForm((form) => ({ ...form, time: event.target.value || '06:30' }))}
                className="font-mono"
              />
            </Field>
            <div className="sm:col-span-2">
              <div className="mb-2 text-xs font-medium text-muted">Repeat Days</div>
              <div className="flex flex-wrap gap-2">
                {DAY_LABELS.map((label, index) => {
                  const active = alarmForm.repeatDays.includes(index);
                  return (
                    <button
                      key={`form-day-${index}`}
                      type="button"
                      onClick={() =>
                        setAlarmForm((form) => ({
                          ...form,
                          repeatDays: active
                            ? form.repeatDays.filter((day) => day !== index)
                            : [...form.repeatDays, index].sort((a, b) => a - b),
                        }))
                      }
                      className={`h-9 w-9 rounded-full border text-sm font-semibold ${
                        active
                          ? 'border-accent/50 bg-accent/15 text-accent'
                          : 'border-line2 bg-surface2 text-muted'
                      }`}
                    >
                      {label}
                    </button>
                  );
                })}
              </div>
            </div>
            <Field label="Sound URI (optional)">
              <input
                value={alarmForm.soundUri}
                onChange={(event) => setAlarmForm((form) => ({ ...form, soundUri: event.target.value }))}
                placeholder="alarm"
              />
            </Field>
            <div className="flex flex-wrap items-center gap-5 pt-4 text-xs text-muted">
              <label className="flex items-center gap-2">
                <Toggle
                  checked={alarmForm.enabled}
                  onChange={(next) => setAlarmForm((form) => ({ ...form, enabled: next }))}
                  label="Enabled"
                />
                Enabled
              </label>
              <label className="flex items-center gap-2">
                <Toggle
                  checked={alarmForm.mirrorSamsung}
                  onChange={(next) => setAlarmForm((form) => ({ ...form, mirrorSamsung: next }))}
                  label="Mirror to Samsung Clock"
                />
                Mirror to Samsung Clock
              </label>
            </div>
          </div>
          <div className="mt-4 flex flex-wrap justify-end gap-2">
            <Button tone="ghost" onClick={() => setFormOpen(false)}>
              Cancel
            </Button>
            <Button tone="primary" icon="check" onClick={() => void submitAlarm()} disabled={busy}>
              {alarmForm.id === null ? 'Create Clock Alarm' : 'Save Changes'}
            </Button>
          </div>
        </Card>
      )}

      {tab === 'timers' && (
        <div className="grid min-w-0 grid-cols-1 gap-4 xl:grid-cols-3">
          <Card className="xl:col-span-2" title="Timers" subtitle="Absolute UTC countdowns surviving restarts" icon="timer">
            <div className="mb-4 flex flex-wrap gap-2">
              {TIMER_PRESETS.map((preset) => (
                <button
                  key={preset.label}
                  type="button"
                  disabled={busy}
                  onClick={() => void createTimer(preset.seconds, `${preset.label} Timer`)}
                  className="rounded-xl border border-line2 bg-surface2 px-3 py-2 text-sm font-semibold text-ink hover:border-accent/40 hover:text-accent"
                >
                  {preset.label}
                </button>
              ))}
            </div>
            {timers.length === 0 ? (
              <EmptyState icon="timer" title="No Timers yet" detail="Use a quick preset chip or create a custom Timer." />
            ) : (
              <div className="space-y-3">
                {timers.map((timer) => {
                  const remaining = timerRemaining(timer);
                  const percent = timer.duration_seconds > 0 ? (remaining / timer.duration_seconds) * 100 : 0;
                  const ringing = timer.status === 'ringing';
                  return (
                    <div
                      key={timer.id}
                      className={`min-w-0 rounded-2xl border p-3 ${
                        ringing ? 'border-amber/50 bg-amber/10' : 'border-line bg-panel/70'
                      }`}
                    >
                      <div className="flex min-w-0 flex-wrap items-center justify-between gap-2">
                        <div className="min-w-0">
                          <div className="truncate text-sm font-medium text-ink">{timer.label}</div>
                          <div className="whitespace-nowrap font-mono text-3xl font-semibold tabular-nums text-ink">
                            {formatDuration(remaining)}
                          </div>
                        </div>
                        <div className="flex shrink-0 flex-wrap items-center gap-2">
                          <Badge
                            tone={
                              ringing
                                ? 'warn'
                                : timer.status === 'paused'
                                  ? 'muted'
                                  : timer.status === 'running'
                                    ? 'teal'
                                    : 'muted'
                            }
                          >
                            {titleCase(timer.status)}
                          </Badge>
                          {timer.status === 'running' && (
                            <Button size="sm" icon="pause" onClick={() => void timerAction(timer, 'pause')}>
                              Pause
                            </Button>
                          )}
                          {timer.status === 'paused' && (
                            <Button size="sm" icon="play" onClick={() => void timerAction(timer, 'resume')}>
                              Resume
                            </Button>
                          )}
                          {ringing && (
                            <Button size="sm" tone="primary" icon="stop" onClick={() => void timerAction(timer, 'dismiss')}>
                              Dismiss
                            </Button>
                          )}
                          <Button size="sm" tone="ghost" icon="trash" onClick={() => void deleteTimer(timer)} title="Delete Timer" />
                        </div>
                      </div>
                      <ProgressBar
                        className="mt-2"
                        percent={percent}
                        tone={ringing ? 'warn' : timer.status === 'paused' ? 'muted' : 'teal'}
                      />
                      <div className="mt-1 flex justify-between text-[11px] text-faint">
                        <span className="font-mono tabular-nums">Duration {formatDuration(timer.duration_seconds)}</span>
                        <span className="font-mono tabular-nums">
                          Expires {formatShortDateTime(timer.expires_at_utc)}
                        </span>
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </Card>

          <Card title="Custom Timer" icon="plus">
            <div className="space-y-3">
              <Field label="Label">
                <input value={timerLabel} onChange={(event) => setTimerLabel(event.target.value)} placeholder="Tea" />
              </Field>
              <div className="grid grid-cols-2 gap-2">
                <Field label="Minutes">
                  <input
                    type="number"
                    min={0}
                    max={1440}
                    value={customMinutes}
                    onChange={(event) => setCustomMinutes(event.target.value)}
                    className="w-full font-mono"
                  />
                </Field>
                <Field label="Seconds">
                  <input
                    type="number"
                    min={0}
                    max={59}
                    value={customSeconds}
                    onChange={(event) => setCustomSeconds(event.target.value)}
                    className="w-full font-mono"
                  />
                </Field>
              </div>
              <Button
                tone="primary"
                icon="play"
                className="w-full"
                disabled={busy}
                onClick={() =>
                  void createTimer(Number(customMinutes) * 60 + Number(customSeconds), timerLabel)
                }
              >
                Start Timer
              </Button>
              <p className="text-[11px] leading-relaxed text-faint">
                Timers persist their absolute UTC expiration timestamp in SQLite WAL, so process restarts or reboots
                never lose deadlines.
              </p>
            </div>
          </Card>
        </div>
      )}

      {tab === 'stopwatch' && (
        <div className="grid min-w-0 grid-cols-1 gap-4 xl:grid-cols-3">
          <Card className="xl:col-span-2" title="Stopwatch" subtitle="Precision client-side stopwatch" icon="timer">
            <div className="flex min-w-0 flex-col items-center gap-5 py-6">
              <div className="whitespace-nowrap font-mono text-6xl font-semibold tabular-nums tracking-tight text-ink sm:text-7xl">
                {formatStopwatch(stopwatchCurrent)}
              </div>
              <div className="flex flex-wrap justify-center gap-2">
                <Button tone="primary" icon={swRunning ? 'pause' : 'play'} onClick={toggleStopwatch}>
                  {swRunning ? 'Pause' : swElapsed > 0 ? 'Resume' : 'Start'}
                </Button>
                <Button icon="plus" onClick={lapStopwatch} disabled={!swRunning && swElapsed === 0}>
                  Lap
                </Button>
                <Button tone="ghost" icon="refresh" onClick={resetStopwatch}>
                  Reset
                </Button>
              </div>
            </div>
          </Card>
          <Card title="Laps" icon="activity">
            {swLaps.length === 0 ? (
              <EmptyState icon="activity" title="No laps recorded" detail="Press Lap while the stopwatch is running." />
            ) : (
              <ul className="space-y-2">
                {swLaps.map((lap, index) => (
                  <li
                    key={`${swLaps.length}-${index}`}
                    className="flex items-center justify-between gap-2 rounded-xl border border-line bg-panel/70 px-3 py-2 text-sm"
                  >
                    <span className="text-xs text-muted">Lap {swLaps.length - index}</span>
                    <span className="whitespace-nowrap font-mono tabular-nums text-ink">{formatStopwatch(lap)}</span>
                  </li>
                ))}
              </ul>
            )}
          </Card>
        </div>
      )}
    </div>
  );
}
