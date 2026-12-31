/** @type {import('tailwindcss').Config} */
export default {
  content: ['./index.html', './src/**/*.{ts,tsx}'],
  theme: {
    extend: {
      colors: {
        obsidian: '#07090D',
        panel: '#0B0E14',
        surface1: '#121722',
        surface2: '#1A2232',
        line: '#222B3D',
        line2: '#2B3750',
        accent: '#2DD4BF',
        accentHover: '#14B8A6',
        emerald: '#34D399',
        amber: '#F59E0B',
        rose: '#FB7185',
        ink: '#F1F5F9',
        muted: '#94A3B8',
        faint: '#64748B',
      },
      fontFamily: {
        sans: ['ui-sans-serif', 'system-ui', '-apple-system', 'Segoe UI', 'sans-serif'],
        mono: ['ui-monospace', 'SFMono-Regular', 'Consolas', 'monospace'],
      },
      boxShadow: {
        teal: '0 0 24px rgba(45, 212, 191, 0.14)',
        card: '0 12px 30px rgba(0, 0, 0, 0.28)',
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
