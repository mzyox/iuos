function linearIcon(name: string, paths: string, size = 16): string {
  return `<svg class="svg-icon icon-${name}" width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">${paths}</svg>`;
}

export const icons = {
  network: linearIcon('network', '<rect x="8" y="2" width="8" height="6" rx="1"/><rect x="2" y="16" width="7" height="6" rx="1"/><rect x="15" y="16" width="7" height="6" rx="1"/><path d="M12 8v4M5.5 16v-4h13v4"/>'),
  lock: linearIcon('lock', '<rect x="5" y="10" width="14" height="11" rx="2"/><path d="M8 10V7a4 4 0 0 1 8 0v3m-4 5v2"/>', 14),
  folder: linearIcon('folder', '<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>'),
  panelLeftClose: linearIcon('panel-left-close', '<rect x="3" y="3" width="18" height="18" rx="2"/><path d="M9 3v18m7-12-3 3 3 3"/>'),
  panelLeftOpen: linearIcon('panel-left-open', '<rect x="3" y="3" width="18" height="18" rx="2"/><path d="M9 3v18m4-12 3 3-3 3"/>'),
  panelRightClose: linearIcon('panel-right-close', '<rect x="3" y="3" width="18" height="18" rx="2"/><path d="M15 3v18M8 9l3 3-3 3"/>'),
  panelRightOpen: linearIcon('panel-right-open', '<rect x="3" y="3" width="18" height="18" rx="2"/><path d="M15 3v18m-4-12-3 3 3 3"/>'),
  plus: linearIcon('plus', '<path d="M12 5v14M5 12h14"/>'),
  messageSquare: linearIcon('message-square', '<path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/>'),
  cable: linearIcon('cable', '<path d="M6 6V3m12 18v-3M4 6h4v3a2 2 0 0 1-4 0zm12 12h4v-3a2 2 0 0 0-4 0zM6 11v3a3 3 0 0 0 6 0v-4a3 3 0 0 1 6 0v3"/>'),
  puzzle: linearIcon('puzzle', '<path d="M19 21h-3a2 2 0 1 0-4 0H5a2 2 0 0 1-2-2v-3a2 2 0 1 0 0-4V5a2 2 0 0 1 2-2h3a2 2 0 1 0 4 0h7a2 2 0 0 1 2 2v3a2 2 0 1 0 0 4v7a2 2 0 0 1-2 2z"/>'),
  trash: linearIcon('trash', '<path d="M3 6h18m-2 0-1 14H6L5 6m4 0V3h6v3m-5 4v6m4-6v6"/>', 14),
  settings: linearIcon('settings', '<path d="M4 7h3m4 0h9M4 17h9m4 0h3"/><rect x="7" y="4" width="4" height="6" rx="1"/><rect x="13" y="14" width="4" height="6" rx="1"/>'),
  rotateCcw: linearIcon('rotate-ccw', '<path d="M3 12a9 9 0 1 1 2.6 6.4M3 4v8h8"/>', 14),
  sun: linearIcon('sun', '<circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M4.93 4.93l1.42 1.42m11.3 11.3 1.42 1.42M2 12h2m16 0h2M4.93 19.07l1.42-1.42m11.3-11.3 1.42-1.42"/>', 14),
  moon: linearIcon('moon', '<path d="M20.9 13.35A9 9 0 1 1 10.65 3.1a7 7 0 0 0 10.25 10.25z"/>', 14),
  command: linearIcon('command', '<path d="M9 7V6a2 2 0 1 0-2 2h10a2 2 0 1 0-2-2v12a2 2 0 1 0 2-2H7a2 2 0 1 0 2 2V7z"/>', 14),
  arrowUp: linearIcon('arrow-up', '<path d="m6 11 6-6 6 6m-6-6v14"/>'),
  square: linearIcon('square', '<rect x="5" y="5" width="14" height="14" rx="2" fill="currentColor"/>'),
  x: linearIcon('x', '<path d="m6 6 12 12M18 6 6 18"/>'),
  refresh: linearIcon('refresh', '<path d="M20 7a9 9 0 0 0-15-1L2 9m0-5v5h5m-3 8a9 9 0 0 0 15 1l3-3m0 5v-5h-5"/>'),
  checkCircle: linearIcon('check-circle', '<circle cx="12" cy="12" r="9"/><path d="m8 12 3 3 5-6"/>'),
  loader: linearIcon('loader', '<path d="M21 12a9 9 0 1 1-9-9"/>'),
  shieldAlert: linearIcon('shield-alert', '<path d="M12 22s7-3 7-9V6l-7-3-7 3v7c0 6 7 9 7 9zm0-13v4m0 3h.01"/>'),
  chevronRight: linearIcon('chevron-right', '<path d="m9 6 6 6-6 6"/>', 14),
};
