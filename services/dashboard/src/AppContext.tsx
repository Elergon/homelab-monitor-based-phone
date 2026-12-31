import { createContext, useContext } from 'react';
import type { DashboardPrefs } from './lib/types';

export type ToastTone = 'ok' | 'warn' | 'danger' | 'info';

export const DEFAULT_PREFS: DashboardPrefs = {
  oled_pixel_shift: true,
  auto_dim_enabled: false,
  auto_dim_level: 0.72,
  sleep_layout_compact: true,
  theme: 'obsidian',
};

export interface AppContextValue {
  prefs: DashboardPrefs;
  savePrefs: (patch: Partial<DashboardPrefs>) => Promise<boolean>;
  notify: (message: string, tone?: ToastTone) => void;
  openAuthModal: () => void;
  navigate: (path: string) => void;
}

export const AppContext = createContext<AppContextValue>({
  prefs: DEFAULT_PREFS,
  savePrefs: async () => false,
  notify: () => undefined,
  openAuthModal: () => undefined,
  navigate: () => undefined,
});

export function useApp(): AppContextValue {
  return useContext(AppContext);
}
