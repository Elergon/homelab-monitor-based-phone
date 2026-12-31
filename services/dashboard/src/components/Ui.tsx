import { useEffect, type ReactNode } from 'react';
import { Icon, type IconName } from './Icon';

export type Tone = 'ok' | 'warn' | 'danger' | 'muted' | 'teal';

const TONE_CLASSES: Record<Tone, string> = {
  ok: 'border-emerald/30 bg-emerald/10 text-emerald',
  warn: 'border-amber/30 bg-amber/10 text-amber',
  danger: 'border-rose/30 bg-rose/10 text-rose',
  muted: 'border-line2 bg-surface2 text-muted',
  teal: 'border-accent/30 bg-accent/10 text-accent',
};

export function Card({
  children,
  className = '',
  title,
  subtitle,
  icon,
  right,
}: {
  children: ReactNode;
  className?: string;
  title?: string;
  subtitle?: string;
  icon?: IconName;
  right?: ReactNode;
}) {
  return (
    <section className={`card min-w-0 p-4 ${className}`}>
      {(title || right) && (
        <header className="mb-3 flex min-w-0 items-start justify-between gap-3">
          <div className="min-w-0">
            <h2 className="flex min-w-0 items-center gap-2 text-sm font-semibold tracking-wide text-ink">
              {icon && <Icon name={icon} size={16} className="shrink-0 text-accent" />}
              <span className="truncate">{title}</span>
            </h2>
            {subtitle && <p className="mt-0.5 text-xs leading-relaxed text-muted">{subtitle}</p>}
          </div>
          {right && <div className="shrink-0">{right}</div>}
        </header>
      )}
      {children}
    </section>
  );
}

export function Badge({
  children,
  tone = 'muted',
  className = '',
}: {
  children: ReactNode;
  tone?: Tone;
  className?: string;
}) {
  return (
    <span
      className={`inline-flex shrink-0 items-center gap-1 whitespace-nowrap rounded-full border px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wider ${TONE_CLASSES[tone]} ${className}`}
    >
      {children}
    </span>
  );
}

export function Button({
  children,
  onClick,
  tone = 'default',
  size = 'md',
  type = 'button',
  disabled = false,
  className = '',
  icon,
  title,
}: {
  children?: ReactNode;
  onClick?: () => void;
  tone?: 'default' | 'primary' | 'danger' | 'ghost' | 'warn';
  size?: 'sm' | 'md';
  type?: 'button' | 'submit';
  disabled?: boolean;
  className?: string;
  icon?: IconName;
  title?: string;
}) {
  const toneClass =
    tone === 'primary'
      ? 'border-accent/40 bg-accent/15 text-accent hover:bg-accent/25'
      : tone === 'danger'
        ? 'border-rose/40 bg-rose/10 text-rose hover:bg-rose/20'
        : tone === 'warn'
          ? 'border-amber/40 bg-amber/10 text-amber hover:bg-amber/20'
          : tone === 'ghost'
            ? 'border-transparent bg-transparent text-muted hover:bg-surface2 hover:text-ink'
            : 'border-line2 bg-surface2 text-ink hover:border-accent/40 hover:text-accent';
  const sizeClass = size === 'sm' ? 'px-2.5 py-1.5 text-xs' : 'px-3.5 py-2 text-sm';
  return (
    <button
      type={type}
      title={title}
      onClick={onClick}
      disabled={disabled}
      className={`inline-flex shrink-0 items-center justify-center gap-1.5 whitespace-nowrap rounded-xl border font-medium transition-colors ${toneClass} ${sizeClass} ${className}`}
    >
      {icon && <Icon name={icon} size={size === 'sm' ? 14 : 16} />}
      {children}
    </button>
  );
}

export function Toggle({
  checked,
  onChange,
  disabled = false,
  label,
}: {
  checked: boolean;
  onChange: (next: boolean) => void;
  disabled?: boolean;
  label?: string;
}) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      aria-label={label}
      disabled={disabled}
      onClick={() => onChange(!checked)}
      className={`relative inline-flex h-6 w-11 shrink-0 items-center rounded-full border transition-colors ${
        checked ? 'border-accent/50 bg-accent/30' : 'border-line2 bg-surface2'
      }`}
    >
      <span
        className={`inline-block h-4 w-4 rounded-full transition-transform ${
          checked ? 'translate-x-6 bg-accent' : 'translate-x-1 bg-muted'
        }`}
      />
    </button>
  );
}

export function ProgressBar({
  percent,
  tone = 'teal',
  className = '',
}: {
  percent: number;
  tone?: Tone;
  className?: string;
}) {
  const safe = Math.max(0, Math.min(100, Number.isFinite(percent) ? percent : 0));
  const bar =
    tone === 'danger'
      ? 'bg-rose'
      : tone === 'warn'
        ? 'bg-amber'
        : tone === 'ok'
          ? 'bg-emerald'
          : 'bg-accent';
  return (
    <div className={`h-2 w-full overflow-hidden rounded-full bg-surface2 ${className}`}>
      <div className={`h-full rounded-full ${bar} transition-all duration-500`} style={{ width: `${safe}%` }} />
    </div>
  );
}

export function Modal({
  open,
  onClose,
  title,
  children,
  footer,
}: {
  open: boolean;
  onClose: () => void;
  title: string;
  children: ReactNode;
  footer?: ReactNode;
}) {
  useEffect(() => {
    if (!open) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open, onClose]);

  if (!open) return null;
  return (
    <div className="fixed inset-0 z-[80] flex items-center justify-center bg-black/70 p-4 backdrop-blur-sm">
      <div className="card max-h-[88vh] w-full max-w-lg overflow-y-auto border-line2 bg-panel p-4 shadow-card">
        <header className="mb-3 flex items-center justify-between gap-3">
          <h3 className="min-w-0 truncate text-base font-semibold text-ink">{title}</h3>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close"
            className="rounded-lg border border-line2 bg-surface2 p-1.5 text-muted hover:text-ink"
          >
            <Icon name="x" size={16} />
          </button>
        </header>
        <div className="min-w-0">{children}</div>
        {footer && <footer className="mt-4 flex flex-wrap justify-end gap-2">{footer}</footer>}
      </div>
    </div>
  );
}

export function EmptyState({
  icon = 'activity',
  title,
  detail,
}: {
  icon?: IconName;
  title: string;
  detail?: string;
}) {
  return (
    <div className="flex min-w-0 flex-col items-center justify-center gap-2 rounded-2xl border border-dashed border-line2 bg-panel/50 px-4 py-8 text-center">
      <Icon name={icon} size={24} className="text-faint" />
      <p className="text-sm font-medium text-muted">{title}</p>
      {detail && <p className="max-w-xs text-xs text-faint">{detail}</p>}
    </div>
  );
}

export function ErrorNote({ message, onRetry }: { message: string; onRetry?: () => void }) {
  return (
    <div className="flex min-w-0 items-center justify-between gap-2 rounded-xl border border-rose/30 bg-rose/10 px-3 py-2 text-xs text-rose">
      <span className="min-w-0 break-words">{message}</span>
      {onRetry && (
        <button type="button" onClick={onRetry} className="shrink-0 underline underline-offset-2">
          Retry
        </button>
      )}
    </div>
  );
}

export function Field({ label, children, hint }: { label: string; children: ReactNode; hint?: string }) {
  return (
    <label className="flex min-w-0 flex-col gap-1 text-xs text-muted">
      <span className="font-medium text-muted">{label}</span>
      {children}
      {hint && <span className="text-[11px] text-faint">{hint}</span>}
    </label>
  );
}

export function Stat({
  label,
  value,
  unit,
  tone = 'ink',
}: {
  label: string;
  value: string | number;
  unit?: string;
  tone?: 'ink' | 'teal' | 'ok' | 'warn' | 'danger' | 'muted';
}) {
  const color =
    tone === 'teal'
      ? 'text-accent'
      : tone === 'ok'
        ? 'text-emerald'
        : tone === 'warn'
          ? 'text-amber'
          : tone === 'danger'
            ? 'text-rose'
            : tone === 'muted'
              ? 'text-muted'
              : 'text-ink';
  return (
    <div className="min-w-0 rounded-xl border border-line bg-panel/70 px-3 py-2">
      <div className="truncate text-[10px] font-semibold uppercase tracking-wider text-faint">{label}</div>
      <div className={`mt-1 flex min-w-0 items-baseline gap-1 whitespace-nowrap font-mono tabular-nums text-lg font-semibold ${color}`}>
        <span className="truncate">{value}</span>
        {unit && <span className="text-xs font-normal text-muted">{unit}</span>}
      </div>
    </div>
  );
}
