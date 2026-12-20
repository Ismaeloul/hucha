/** Configuración de Tailwind (v3) para compilar app/static/tailwind.css.

    npm install          (una vez; node_modules no se sube a git)
    npm run css          -> app/static/tailwind.css (minificado; ESE fichero sí se sube)
    python scripts/check_css.py   comprueba que no falta ninguna clase usada al pintar las páginas

    Los colores NO se escriben aquí: cada nombre de TOKENS es una variable --rgb-<nombre>
    de app/static/theme.css (una paleta clara y otra oscura con los mismos nombres), y la
    clase la lee con rgb(var(--rgb-primary) / <alpha-value>), así que bg-primary/20 funciona.
    Para un color nuevo: añádelo a las dos paletas de theme.css y a TOKENS (docs/GUIA_HUCHA.md §12).
    Las clases se buscan en las plantillas, en app.js y en el Python (nombres de clase en
    cadenas y argumentos de macros). Una clase montada a trozos ("bg-" ~ tono) NO se
    encuentra: escribe siempre el nombre completo (un diccionario tono -> clases) o añádela a `safelist`.
*/
const TOKENS = [
  'primary', 'on-primary', 'primary-container', 'on-primary-container', 'primary-dim',
  'secondary', 'on-secondary', 'secondary-container', 'on-secondary-container',
  'warning', 'on-warning', 'warning-container', 'on-warning-container',
  'error', 'on-error', 'error-container', 'on-error-container',
  'background', 'on-background', 'surface', 'surface-dim', 'surface-bright',
  'surface-container-lowest', 'surface-container-low', 'surface-container',
  'surface-container-high', 'surface-container-highest',
  'on-surface', 'on-surface-strong', 'on-surface-variant', 'outline', 'outline-variant',
  'inverse-surface', 'inverse-on-surface', 'inverse-primary',
];
const COLORS = Object.fromEntries(TOKENS.map((name) => [name, `rgb(var(--rgb-${name}) / <alpha-value>)`]));

module.exports = {
  content: [
    './app/templates/**/*.html',
    './app/static/app.js',
    './app/**/*.py',
  ],
  safelist: [],
  darkMode: ['selector', '[data-tema="oscuro"]'],
  theme: {
    extend: {
      colors: COLORS,
      borderRadius: {
        'sm': '8px',
        'DEFAULT': '12px',
        'md': '12px',
        'lg': '16px',
        'xl': '24px',
        'full': '9999px',
      },
      spacing: {
        'gutter-xs': '4px',
        'gutter-sm': '8px',
        'gutter-md': '12px',
        'gutter-lg': '16px',
        'gutter-xl': '20px',
        'section': '24px',
        'page-margin': '16px',
      },
      fontFamily: {
        'display': ['"Red Hat Display"', 'sans-serif'],
        'headline': ['"Red Hat Display"', 'sans-serif'],
        'title': ['"Instrument Sans"', 'sans-serif'],
        'body': ['"Instrument Sans"', 'sans-serif'],
        'label': ['"Instrument Sans"', 'sans-serif'],
      },
      fontSize: {
        'display-lg': ['40px', { lineHeight: '44px', letterSpacing: '-0.75px', fontWeight: '700' }],
        'display-lg-mobile': ['32px', { lineHeight: '36px', letterSpacing: '-0.5px', fontWeight: '700' }],
        'headline-lg': ['28px', { lineHeight: '34px', letterSpacing: '-0.25px', fontWeight: '700' }],
        'headline-md': ['22px', { lineHeight: '28px', letterSpacing: '-0.15px', fontWeight: '600' }],
        'title-md': ['16px', { lineHeight: '22px', letterSpacing: '0px', fontWeight: '600' }],
        'body-md': ['14px', { lineHeight: '20px', letterSpacing: '0px', fontWeight: '400' }],
        'label-lg': ['14px', { lineHeight: '18px', letterSpacing: '0.1px', fontWeight: '600' }],
        'label-sm': ['12px', { lineHeight: '16px', letterSpacing: '0.2px', fontWeight: '500' }],
      },
      transitionDuration: {
        'state-change': '150ms',
        'surface-enter': '250ms',
      },
      transitionDelay: {
        'state-change': '0ms',
        'surface-enter': '0ms',
      },
      transitionTimingFunction: {
        'state-change': 'ease-out',
        'surface-enter': 'cubic-bezier(0.2, 0, 0, 1)',
      },
    },
  },
  plugins: [
    require('@tailwindcss/forms'),
    require('@tailwindcss/container-queries'),
  ],
};
