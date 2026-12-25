// oral-coach v4 · icon set (original, 24×24 grid, 1.8px round strokes, currentColor).
// Usage: icon("mic") -> "<svg ...>". No emoji anywhere in the UI.

const P = {
  // navigation
  home: '<path d="M4 10.5 12 4l8 6.5V19a1 1 0 0 1-1 1h-4.5v-5.5h-5V20H5a1 1 0 0 1-1-1z"/>',
  practice: '<rect x="3.5" y="6" width="13" height="14" rx="2.5"/><path d="M7.5 6V5a1.5 1.5 0 0 1 1.5-1.5h9A2.5 2.5 0 0 1 20.5 6v10.5a1.5 1.5 0 0 1-1.5 1.5h-2.5"/><path d="m7 13 2 2 4-4.5"/>',
  chart: '<path d="M4 20h16"/><path d="M7 16.5V11"/><path d="M12 16.5V6.5"/><path d="M17 16.5v-4"/>',
  history: '<path d="M3.5 12a8.5 8.5 0 1 0 2.6-6.1"/><path d="M3.5 4.5v3.6h3.6"/><path d="M12 8v4.2l2.8 1.8"/>',
  settings: '<path d="M4 7h9"/><path d="M17 7h3"/><circle cx="15" cy="7" r="2"/><path d="M4 17h3"/><path d="M11 17h9"/><circle cx="9" cy="17" r="2"/>',
  back: '<path d="M14.5 5 7.5 12l7 7"/>',
  close: '<path d="m6 6 12 12M18 6 6 18"/>',
  chevronRight: '<path d="m9.5 5.5 6.5 6.5-6.5 6.5"/>',
  chevronDown: '<path d="m6 9.5 6 6 6-6"/>',
  more: '<circle cx="5.5" cy="12" r="1.3" fill="currentColor" stroke="none"/><circle cx="12" cy="12" r="1.3" fill="currentColor" stroke="none"/><circle cx="18.5" cy="12" r="1.3" fill="currentColor" stroke="none"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  check: '<path d="m5 12.5 4.5 4.5L19 7.5"/>',
  arrowRight: '<path d="M5 12h14M13 6l6 6-6 6"/>',
  arrowUp: '<path d="M12 19V5M6 11l6-6 6 6"/>',
  arrowDown: '<path d="M12 5v14M6 13l6 6 6-6"/>',
  external: '<path d="M14 4h6v6"/><path d="M20 4 11 13"/><path d="M18 14v4.5A1.5 1.5 0 0 1 16.5 20h-11A1.5 1.5 0 0 1 4 18.5v-11A1.5 1.5 0 0 1 5.5 6H10"/>',

  // call controls
  mic: '<rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5.5 11a6.5 6.5 0 0 0 13 0"/><path d="M12 17.5V21"/>',
  micOff: '<path d="M15 9.5V6a3 3 0 0 0-5.6-1.5"/><path d="M9 9v2a3 3 0 0 0 4.9 2.3"/><path d="M18.5 11a6.5 6.5 0 0 1-1.1 3.6M5.5 11a6.5 6.5 0 0 0 10.2 5.3"/><path d="M12 17.5V21"/><path d="m4 4 16 16"/>',
  hangup: '<path d="M3.2 13.6c4.9-4.4 12.7-4.4 17.6 0 .5.5.6 1.3.1 1.9l-1.4 1.6c-.4.5-1.1.6-1.7.3l-2.4-1.3a1.3 1.3 0 0 1-.6-1.4l.3-1.4a12 12 0 0 0-6.2 0l.3 1.4c.1.5-.1 1.1-.6 1.4l-2.4 1.3c-.6.3-1.3.2-1.7-.3l-1.4-1.6a1.4 1.4 0 0 1 .1-1.9z"/>',
  hand: '<path d="M8 12.5V6.2a1.6 1.6 0 0 1 3.2 0V11"/><path d="M11.2 10.5V4.6a1.6 1.6 0 0 1 3.2 0v6"/><path d="M14.4 10.8V6.2a1.6 1.6 0 0 1 3.2 0v7.3c0 4-2.6 7-6.3 7-2.7 0-4.2-1.3-5.6-3.6l-2-3.4a1.5 1.5 0 0 1 2.4-1.8L8 13.7"/>',
  captions: '<rect x="3" y="5.5" width="18" height="13" rx="3"/><path d="M10.5 10.2a2 2 0 1 0 0 3.6M16.5 10.2a2 2 0 1 0 0 3.6"/>',
  bubbles: '<path d="M4 6.5A2.5 2.5 0 0 1 6.5 4h7A2.5 2.5 0 0 1 16 6.5v4a2.5 2.5 0 0 1-2.5 2.5H9l-3.5 3v-3A2.5 2.5 0 0 1 4 10.5z"/><path d="M19 9.5a2 2 0 0 1 1 1.7v3.6a2 2 0 0 1-2 2h-.5V19l-3-2.2h-2.8"/>',
  lifebuoy: '<circle cx="12" cy="12" r="8.5"/><circle cx="12" cy="12" r="3.5"/><path d="m6 6 3.5 3.5M14.5 14.5 18 18M18 6l-3.5 3.5M9.5 14.5 6 18"/>',
  speaker: '<path d="M4.5 9.5h3l4.5-4v13l-4.5-4h-3a1 1 0 0 1-1-1v-3a1 1 0 0 1 1-1z"/><path d="M15.5 9a4 4 0 0 1 0 6M18 6.5a7.5 7.5 0 0 1 0 11"/>',
  play: '<path d="M8 5.5v13a.8.8 0 0 0 1.2.7l10.3-6.5a.8.8 0 0 0 0-1.4L9.2 4.8A.8.8 0 0 0 8 5.5z" fill="currentColor" stroke-linejoin="round"/>',
  pause: '<rect x="6.5" y="5" width="3.6" height="14" rx="1" fill="currentColor"/><rect x="13.9" y="5" width="3.6" height="14" rx="1" fill="currentColor"/>',
  slow: '<path d="M3.5 16.5h12.2a3.3 3.3 0 0 0 3.3-3.3 6.7 6.7 0 0 0-13.4 0"/><path d="M19 13.2h1.5"/><path d="M7 16.5 5.8 19M13.5 16.5l1.2 2.5"/><path d="M9 9.5a3 3 0 0 1 3.5 0"/>',
  translate: '<path d="M3.5 5.5h9M8 3.5v2c0 4-2 7-4.5 8.5"/><path d="M5.5 9c1 2 3 3.8 5.5 4.8"/><path d="m12.5 20 4-9.5 4 9.5M14 16.8h5"/>',
  repeat: '<path d="M4 11V9.5A3.5 3.5 0 0 1 7.5 6H19"/><path d="m16 3 3 3-3 3"/><path d="M20 13v1.5a3.5 3.5 0 0 1-3.5 3.5H5"/><path d="m8 21-3-3 3-3"/>',
  record: '<circle cx="12" cy="12" r="8.5"/><circle cx="12" cy="12" r="4" fill="currentColor"/>',
  stop: '<rect x="6" y="6" width="12" height="12" rx="2.5" fill="currentColor"/>',
  wave: '<path d="M3 12h1.5M6.5 8.5v7M10 5v14M13.5 8v8M17 10v4M20.5 12H21"/>',
  ear: '<path d="M7 9.5a5 5 0 0 1 10 0c0 2.8-1.7 3.8-2.6 5-.7.9-.6 2.2-1.2 3.3A2.8 2.8 0 0 1 8.5 18"/><path d="M10 10a2 2 0 0 1 4 0c0 1-.6 1.5-1.2 2"/>',
  sparkle: '<path d="M12 3.5c.6 3.9 2.6 5.9 6.5 6.5-3.9.6-5.9 2.6-6.5 6.5-.6-3.9-2.6-5.9-6.5-6.5 3.9-.6 5.9-2.6 6.5-6.5z"/><path d="M18.5 15.5c.3 1.6 1 2.3 2.5 2.5-1.5.3-2.2 1-2.5 2.5-.3-1.5-1-2.2-2.5-2.5 1.5-.2 2.2-.9 2.5-2.5z"/>',
  bolt: '<path d="M13 3 5.5 13.5h6L10.5 21 18.5 10h-6z"/>',
  timer: '<circle cx="12" cy="13.5" r="7.5"/><path d="M12 9.5v4l2.5 1.5M9.5 3h5"/>',
  target: '<circle cx="12" cy="12" r="8.5"/><circle cx="12" cy="12" r="5"/><circle cx="12" cy="12" r="1.5" fill="currentColor"/>',
  quote: '<path d="M10 7H6.5A1.5 1.5 0 0 0 5 8.5V12h4v1.5c0 1.5-.8 2.6-2.5 3.5M19 7h-3.5A1.5 1.5 0 0 0 14 8.5V12h4v1.5c0 1.5-.8 2.6-2.5 3.5"/>',
  keyboard: '<rect x="3" y="6" width="18" height="12" rx="2.5"/><path d="M7 10h.01M10.5 10h.01M14 10h.01M17.5 10h.01M7.5 14h9"/>',

  // learning
  book: '<path d="M12 6.5C10.2 5 7.6 4.5 4 4.8v13.4c3.6-.3 6.2.2 8 1.8 1.8-1.6 4.4-2.1 8-1.8V4.8c-3.6-.3-6.2.2-8 1.7z"/><path d="M12 6.5V20"/>',
  cards: '<rect x="4" y="7" width="13" height="13" rx="2.5"/><path d="M8 4h9.5A2.5 2.5 0 0 1 20 6.5V16"/>',
  bookmark: '<path d="M7 4h10a1 1 0 0 1 1 1v15l-6-4-6 4V5a1 1 0 0 1 1-1z"/>',
  bookmarkFill: '<path d="M7 4h10a1 1 0 0 1 1 1v15l-6-4-6 4V5a1 1 0 0 1 1-1z" fill="currentColor"/>',
  flame: '<path d="M12 21c3.9 0 6.5-2.6 6.5-6.2 0-3.3-2.2-5.5-3.6-7.6-.4 1.6-1.2 2.7-2.4 3.2.3-2.9-.7-5.5-3-7.4.1 3.4-1.6 5.3-3 7.1-1 1.3-1.9 2.8-1.9 4.7 0 3.6 3.1 6.2 7.4 6.2z"/><path d="M12 21c-1.7 0-2.9-1.1-2.9-2.7 0-1.8 1.6-2.7 2.3-4.3.9 1 3.5 2.4 3.5 4.3 0 1.6-1.2 2.7-2.9 2.7z"/>',
  trophy: '<path d="M8 4h8v5a4 4 0 0 1-8 0z"/><path d="M8 6H5v1.5A3 3 0 0 0 8 10.5M16 6h3v1.5a3 3 0 0 1-3 3"/><path d="M12 13v3.5M8.5 20h7l-.8-3.5H9.3z"/>',
  calendar: '<rect x="3.5" y="5" width="17" height="15" rx="2.5"/><path d="M3.5 10h17M8 3v4M16 3v4"/>',
  clock: '<circle cx="12" cy="12" r="8.5"/><path d="M12 7.5V12l3 2"/>',
  scenario: '<path d="M4 18.5V7a2 2 0 0 1 2-2h12a2 2 0 0 1 2 2v7.5a2 2 0 0 1-2 2H8.5z"/><path d="M8.5 10h7M8.5 13h4"/>',
  coffee: '<path d="M5 9h11v5.5A4.5 4.5 0 0 1 11.5 19h-2A4.5 4.5 0 0 1 5 14.5z"/><path d="M16 10.5h1.5a2.5 2.5 0 0 1 0 5H16"/><path d="M8.5 3.5c-.6.8-.6 1.7 0 2.5M12 3.5c-.6.8-.6 1.7 0 2.5"/>',
  plane: '<path d="M10.5 13.5 4 11.5l1.5-1.5 6.5.5 4.5-4.5a2 2 0 0 1 2.8 2.8l-4.5 4.5.5 6.5-1.5 1.5-2-6.5-3 3v2l-1.2 1.2-1-2.8-2.8-1L6 16.5h2z"/>',
  briefcase: '<rect x="3.5" y="7.5" width="17" height="12" rx="2.5"/><path d="M9 7.5V6a1.5 1.5 0 0 1 1.5-1.5h3A1.5 1.5 0 0 1 15 6v1.5M3.5 12.5h17"/>',
  people: '<circle cx="9" cy="8.5" r="3"/><path d="M3.5 19a5.5 5.5 0 0 1 11 0"/><circle cx="16.5" cy="9.5" r="2.5"/><path d="M15.5 14.2a4.6 4.6 0 0 1 5 4.8"/>',
  standup: '<rect x="4" y="4" width="16" height="11" rx="2"/><path d="M8 20h8M12 15v5M8 11l2.5-2.5 2 2L16 7"/>',
  exam: '<path d="M6 3.5h9l3.5 3.5v13a.5.5 0 0 1-.5.5H6a.5.5 0 0 1-.5-.5V4a.5.5 0 0 1 .5-.5z"/><path d="M14.5 3.5V7.5h4M8.5 12l1.5 1.5 3-3M8.5 17h7"/>',
  podium: '<path d="M7 9h10l-1.5 11h-7z"/><path d="M12 9V5.5M9.5 5.5a2.5 2.5 0 0 1 5 0"/><path d="M5 20h14"/>',
  cap: '<path d="m2.5 9.5 9.5-4.5 9.5 4.5-9.5 4.5z"/><path d="M6.5 11.5v4.3c1.6 1.4 3.4 2.2 5.5 2.2s3.9-.8 5.5-2.2v-4.3M21.5 9.5v5"/>',
  wand: '<path d="m4 20 11-11"/><path d="m13 7 2-2 4 4-2 2"/><path d="M18 3.5v2M21 6.5h-2M8 4v2M9 5H7"/>',

  // engine / system
  engine: '<rect x="6.5" y="6.5" width="11" height="11" rx="2"/><rect x="9.5" y="9.5" width="5" height="5" rx="1"/><path d="M9.5 3.5v3M14.5 3.5v3M9.5 17.5v3M14.5 17.5v3M3.5 9.5h3M3.5 14.5h3M17.5 9.5h3M17.5 14.5h3"/>',
  power: '<path d="M12 3.5V11"/><path d="M7 6.2a7.5 7.5 0 1 0 10 0"/>',
  refresh: '<path d="M19.5 12a7.5 7.5 0 1 1-2.2-5.3"/><path d="M19.5 4.5v4h-4"/>',
  link: '<path d="M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1"/><path d="M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1"/>',
  bell: '<path d="M6 16.5V11a6 6 0 0 1 12 0v5.5l1.5 2h-15z"/><path d="M10 20.5a2.2 2.2 0 0 0 4 0"/>',
  wifiOff: '<path d="M4 4l16 16"/><path d="M8.5 13.5a5.5 5.5 0 0 1 4.4-1.4M5.2 10.2a10 10 0 0 1 3.5-2.1M11 6.6a10 10 0 0 1 7.8 3.6M15.6 13.6c.3.2.6.4.8.6"/><circle cx="12" cy="17.5" r="1.2" fill="currentColor" stroke="none"/>',
  cloud: '<path d="M7 18.5a4 4 0 0 1-.6-8 6 6 0 0 1 11.4 1.5A3.3 3.3 0 0 1 17.5 18.5z"/>',
  cloudOff: '<path d="M4 4l16 16"/><path d="M7 18.5a4 4 0 0 1-.9-7.9M9.3 6.4A6 6 0 0 1 17.8 12a3.3 3.3 0 0 1 2 5M15.5 18.5H9"/>',
  alert: '<path d="M12 4 2.8 19.5h18.4z"/><path d="M12 10v4.5"/><circle cx="12" cy="17" r="1" fill="currentColor" stroke="none"/>',
  info: '<circle cx="12" cy="12" r="8.5"/><path d="M12 11v5.5"/><circle cx="12" cy="7.8" r="1" fill="currentColor" stroke="none"/>',
  lock: '<rect x="5" y="10.5" width="14" height="10" rx="2.5"/><path d="M8 10.5V8a4 4 0 0 1 8 0v2.5"/><path d="M12 14.5v2"/>',
  eye: '<path d="M2.5 12S6 5.5 12 5.5 21.5 12 21.5 12 18 18.5 12 18.5 2.5 12 2.5 12z"/><circle cx="12" cy="12" r="3"/>',
  key: '<circle cx="8" cy="15" r="4"/><path d="m11 12 8.5-8.5M16.5 6.5l2.5 2.5M14 9l2 2"/>',
  user: '<circle cx="12" cy="8.5" r="3.8"/><path d="M4.5 20a7.5 7.5 0 0 1 15 0"/>',
  sun: '<circle cx="12" cy="12" r="4"/><path d="M12 2.5v2M12 19.5v2M2.5 12h2M19.5 12h2M5.3 5.3l1.4 1.4M17.3 17.3l1.4 1.4M5.3 18.7l1.4-1.4M17.3 6.7l1.4-1.4"/>',
  moon: '<path d="M19.5 14.5A8 8 0 0 1 9.5 4.5a8 8 0 1 0 10 10z"/>',
  download: '<path d="M12 4v11M7 10.5l5 5 5-5M5 20h14"/>',
  trash: '<path d="M4.5 7h15M9.5 7V4.5h5V7M6.5 7l1 13h9l1-13"/>',
  phone: '<rect x="7" y="2.5" width="10" height="19" rx="2.5"/><path d="M11 18.5h2"/>',
  gpu: '<rect x="3" y="7" width="18" height="10" rx="2"/><circle cx="9" cy="12" r="2.5"/><circle cx="16" cy="12" r="2.5"/><path d="M6 17v2.5M18 17v2.5"/>',
  shield: '<path d="M12 3.5 5 6v5.5c0 4.3 2.9 7.8 7 9 4.1-1.2 7-4.7 7-9V6z"/><path d="m9 12 2 2 4-4"/>',
  live2d: '<path d="M12 3.5 19.5 8v8L12 20.5 4.5 16V8z"/><path d="M12 12v8.5M12 12l7.5-4M12 12 4.5 8"/>',
  // placeholder portraits of the four partners (original)
  maple: '<path d="m12 3 1.8 3.6 2.7-1-.6 3.7 4.1.4-2.4 2.9 1.4 2.4-4 .3.3 2.2L12 16l-3.3 1.5.3-2.2-4-.3 1.4-2.4L4 9.7l4.1-.4-.6-3.7 2.7 1z"/><path d="M12 11v10"/>',
  sage: '<path d="M12 21V8"/><path d="M12 8c0-3 1.5-4.8 4.5-5 .3 3-1.3 5-4.5 5zM12 13c-3.2 0-5.3-1.7-5.5-4.8C9.7 8 12 9.8 12 13zM12 17.5c0-3 2-4.9 5.5-5 .1 3.2-2 5-5.5 5z"/>',
  iris: '<path d="M12 13c-2.5-2.2-2.9-6.2 0-9.5 2.9 3.3 2.5 7.3 0 9.5z"/><path d="M12 13C9 13.5 5.5 12 4.5 8.5 8 7.7 11.5 9.8 12 13zM12 13c3 .5 6.5-1 7.5-4.5C16 7.7 12.5 9.8 12 13z"/><path d="M12 13v8M12 18.5c-1.5-1.7-3-2.2-4.5-2"/>',
  tide: '<path d="M3 9.5c2 0 2.5-1.8 4.5-1.8S10 9.5 12 9.5s2.5-1.8 4.5-1.8S19 9.5 21 9.5"/><path d="M3 14c2 0 2.5-1.8 4.5-1.8S10 14 12 14s2.5-1.8 4.5-1.8S19 14 21 14"/><path d="M3 18.5c2 0 2.5-1.8 4.5-1.8s2.5 1.8 4.5 1.8 2.5-1.8 4.5-1.8 2.5 1.8 4.5 1.8"/>',
  fish: '<path d="M3 12c2.5-4 6-5.5 9.5-5.5S18.5 9 20 12c-1.5 3-4 5.5-7.5 5.5S5.5 16 3 12z"/><path d="M20 12l1.5-3v6z"/><circle cx="8" cy="11" r="1" fill="currentColor" stroke="none"/>',
  search: '<circle cx="11" cy="11" r="6.5"/><path d="m16 16 4.5 4.5"/>',
  filter: '<path d="M4 6h16M7 12h10M10 18h4"/>',
  table: '<rect x="3.5" y="5" width="17" height="14" rx="2"/><path d="M3.5 10h17M3.5 14.5h17M9.5 10v9"/>',
};

/** Placeholder portrait of a partner (falls back to a person for custom ones). */
export const partnerIcon = (id) => icon(Object.hasOwn(P, id) && ["maple", "sage", "iris", "tide"].includes(id) ? id : "user");

export function icon(name, attrs = "") {
  const body = P[name] || P.info;
  return `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false" ${attrs}>${body}</svg>`;
}

/** Brand mark: two nested speech arcs forming a mouth / sound wave. Original. */
export function brandMark() {
  return `<svg class="brand-mark" viewBox="0 0 32 32" aria-hidden="true">
    <defs><linearGradient id="bm-g" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0" stop-color="var(--char-secondary)"/><stop offset="1" stop-color="var(--accent)"/></linearGradient></defs>
    <path d="M16 3.5C8.8 3.5 3.5 8.6 3.5 15.2c0 3.2 1.3 6 3.4 8.1L5.8 28l5.2-2.4c1.5.5 3.2.8 5 .8 7.2 0 12.5-5.1 12.5-11.2S23.2 3.5 16 3.5z" fill="url(#bm-g)"/>
    <path d="M11 13.2v4M14.3 10.8v8.8M17.6 12.4v5.6M20.9 14v2.4" stroke="#fff" stroke-width="2.2" stroke-linecap="round"/>
  </svg>`;
}

export const ICON_NAMES = Object.keys(P);
