import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { AppContext, DEFAULT_PREFS, type ToastTone } from './AppContext';
import { Layout } from './components/Layout';
import { AUTH_REQUIRED_EVENT, ApiError, apiGet, apiSend } from './lib/api';
import type { DashboardPrefs } from './lib/types';
import { HomePage } from './pages/HomePage';
import { CctvPage } from './pages/CctvPage';
import { ClockPage } from './pages/ClockPage';
import { ServicesNetworkPage } from './pages/ServicesNetworkPage';
import { SettingsPage } from './pages/SettingsPage';
import { GuidePage } from './pages/GuidePage';

function normalizePath(path: string): string {
  if (!path || path === '/') return '/';
  return path.replace(/\/+$/, '') || '/';
}

interface ToastState {
  id: number;
  message: string;
  tone: ToastTone;
}

export default function App() {
  const [path, setPath] = useState(() => normalizePath(window.location.pathname));
  const [prefs, setPrefs] = useState<DashboardPrefs>(DEFAULT_PREFS);
  const [authModalOpen, setAuthModalOpen] = useState(false);
  const [toast, setToast] = useState<ToastState | null>(null);
  const toastTimer = useRef<number | null>(null);

  const notify = useCallback((message: string, tone: ToastTone = 'info') => {
    setToast({ id: Date.now(), message, tone });
    if (toastTimer.current) window.clearTimeout(toastTimer.current);
    toastTimer.current = window.setTimeout(() => setToast(null), 4200);
  }, []);

  const navigate = useCallback((nextPath: string) => {
    const target = normalizePath(nextPath);
    if (window.location.pathname !== target) {
      window.history.pushState({}, '', target);
    }
    setPath(target);
    window.scrollTo({ top: 0, behavior: 'smooth' });
  }, []);

  useEffect(() => {
    const onPopState = () => setPath(normalizePath(window.location.pathname));
    window.addEventListener('popstate', onPopState);
    return () => window.removeEventListener('popstate', onPopState);
  }, []);

  useEffect(() => {
    void apiGet<DashboardPrefs>('/api/prefs')
      .then((loaded) => setPrefs(loaded))
      .catch(() => undefined);
  }, []);

  useEffect(() => {
    const theme =
      prefs.theme === 'obsidian' || prefs.theme === 'skylight-dusk'
        ? 'burrow'
        : prefs.theme === 'black'
          ? 'oled-void'
          : prefs.theme;
    document.documentElement.dataset.theme = theme;
  }, [prefs.theme]);

  useEffect(() => {
    const onAuthRequired = () => {
      setAuthModalOpen(true);
      notify('Bearer token required for this action. Open the token dialog to unlock writes.', 'warn');
    };
    window.addEventListener(AUTH_REQUIRED_EVENT, onAuthRequired);
    return () => window.removeEventListener(AUTH_REQUIRED_EVENT, onAuthRequired);
  }, [notify]);

  const savePrefs = useCallback(
    async (patch: Partial<DashboardPrefs>): Promise<boolean> => {
      try {
        const updated = await apiSend<DashboardPrefs>('PUT', '/api/prefs', patch);
        setPrefs(updated);
        return true;
      } catch (error) {
        if (error instanceof ApiError) {
          if (error.code !== 'unauthorized' && error.code !== 'auth_not_configured') {
            notify(error.message, 'danger');
          }
          return false;
        }
        notify('Unable to save preferences.', 'danger');
        return false;
      }
    },
    [notify]
  );

  const openAuthModal = useCallback(() => setAuthModalOpen(true), []);

  const contextValue = useMemo(
    () => ({ prefs, savePrefs, notify, openAuthModal, navigate }),
    [prefs, savePrefs, notify, openAuthModal, navigate]
  );

  let page;
  if (path === '/cctv') page = <CctvPage />;
  else if (path === '/clock') page = <ClockPage />;
  else if (path === '/services') page = <ServicesNetworkPage />;
  else if (path === '/settings') page = <SettingsPage />;
  else if (path === '/guide') page = <GuidePage />;
  else page = <HomePage />;

  const toastTone =
    toast?.tone === 'ok'
      ? 'border-emerald/40 bg-emerald/15 text-emerald'
      : toast?.tone === 'warn'
        ? 'border-amber/40 bg-amber/15 text-amber'
        : toast?.tone === 'danger'
          ? 'border-rose/40 bg-rose/15 text-rose'
          : 'border-accent/40 bg-surface2 text-ink';

  return (
    <AppContext.Provider value={contextValue}>
      <Layout path={path} authModalOpen={authModalOpen} setAuthModalOpen={setAuthModalOpen}>
        {page}
      </Layout>
      {toast && (
        <div
          key={toast.id}
          className={`fixed bottom-24 right-4 z-[90] max-w-[min(360px,calc(100vw-2rem))] rounded-xl border px-3 py-2 text-xs font-medium shadow-card md:bottom-6 ${toastTone}`}
          role="status"
        >
          {toast.message}
        </div>
      )}
    </AppContext.Provider>
  );
}
