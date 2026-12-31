/** @type {import('tailwindcss').Config} */
export default {
  content: ['./index.html', './src/**/*.{ts,tsx}'],
  theme: {
    extend: {
      colors: {
        obsidian: 'rgb(var(--bg-canvas-rgb) / <alpha-value>)',
        canvas: 'rgb(var(--bg-canvas-rgb) / <alpha-value>)',
        header: 'rgb(var(--bg-header-rgb) / <alpha-value>)',
        panel: 'rgb(var(--bg-panel-rgb) / <alpha-value>)',
        rail: 'rgb(var(--bg-dock-rgb) / <alpha-value>)',
        dock: 'rgb(var(--bg-dock-rgb) / <alpha-value>)',
        tile: 'rgb(var(--bg-tile-rgb) / <alpha-value>)',
        surface1: 'rgb(var(--bg-tile-rgb) / <alpha-value>)',
        surface2: 'rgb(var(--bg-tile-hover-rgb) / <alpha-value>)',
        line: 'rgb(var(--border-subtle-rgb) / <alpha-value>)',
        line2: 'rgb(var(--border-strong-rgb) / <alpha-value>)',
        gold: 'rgb(var(--gold-rgb) / <alpha-value>)',
        accent: 'rgb(var(--accent-primary-rgb) / <alpha-value>)',
        accentHover: 'rgb(var(--accent-primary-rgb) / <alpha-value>)',
        emerald: 'rgb(var(--status-ok-rgb) / <alpha-value>)',
        amber: 'rgb(var(--status-warn-rgb) / <alpha-value>)',
        rose: 'rgb(var(--status-danger-rgb) / <alpha-value>)',
        ink: 'rgb(var(--ink-primary-rgb) / <alpha-value>)',
        muted: 'rgb(var(--ink-secondary-rgb) / <alpha-value>)',
        faint: 'rgb(var(--ink-muted-rgb) / <alpha-value>)',
        inkCanvas: 'rgb(var(--ink-on-canvas-rgb) / <alpha-value>)',
        inkCanvasMuted: 'rgb(var(--ink-on-canvas-muted-rgb) / <alpha-value>)',
        catApps: 'rgb(var(--cat-apps-rgb) / <alpha-value>)',
        catServices: 'rgb(var(--cat-services-rgb) / <alpha-value>)',
        catClock: 'rgb(var(--cat-clock-rgb) / <alpha-value>)',
        catCctv: 'rgb(var(--cat-cctv-rgb) / <alpha-value>)',
        catInfo: 'rgb(var(--cat-info-rgb) / <alpha-value>)',
      },
      fontFamily: {
        sans: ['ui-sans-serif', 'system-ui', '-apple-system', 'Segoe UI', 'sans-serif'],
        mono: ['ui-monospace', 'SFMono-Regular', 'Consolas', 'monospace'],
        editorial: ['Georgia', "'Iowan Old Style'", "'Palatino Linotype'", "'Book Antiqua'", 'Palatino', "'Times New Roman'", 'serif'],
      },
      boxShadow: {
        teal: '0 0 18px rgba(33, 110, 103, 0.28)',
        card: '0 4px 14px rgba(0, 0, 0, 0.18)',
      },
      keyframes: {
        'oled-drift': {
          '0%': { transform: 'translate3d(-2px, -1px, 0)' },
          '25%': { transform: 'translate3d(2px, 1px, 0)' },
          '50%': { transform: 'translate3d(1px, -2px, 0)' },
          '75%': { transform: 'translate3d(-1px, 2px, 0)' },
          '100%': { transform: 'translate3d(2px, -1px, 0)' },
        },
        'soft-pulse': {
          '0%, 100%': { opacity: '1' },
          '50%': { opacity: '0.45' },
        },
      },
      animation: {
        'oled-drift': 'oled-drift 180s ease-in-out infinite alternate',
        'soft-pulse': 'soft-pulse 2.4s ease-in-out infinite',
      },
    },
  },
  plugins: [],
};
