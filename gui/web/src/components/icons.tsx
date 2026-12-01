// Small stroke icons for the navigation and buttons (inline SVG: no icon font to load offline).

import type { ReactNode } from "react";

function Icon({ children, size = 18 }: { children: ReactNode; size?: number }) {
  return (
    <svg className="icon" width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor"
         strokeWidth={1.8} strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      {children}
    </svg>
  );
}

export const LiveIcon = () => (
  <Icon><path d="M12 14a2 2 0 1 0 0-4 2 2 0 0 0 0 4Z" /><path d="M7.8 16.2a6 6 0 0 1 0-8.4M16.2 7.8a6 6 0 0 1 0 8.4" /><path d="M5 19a10 10 0 0 1 0-14M19 5a10 10 0 0 1 0 14" /></Icon>
);
export const ProcessesIcon = () => (
  <Icon><rect x="3" y="4" width="18" height="7" rx="2" /><rect x="3" y="13" width="18" height="7" rx="2" /><path d="M7 7.5h.01M7 16.5h.01" /></Icon>
);
export const EngineerIcon = () => (
  <Icon><path d="M4 14v-2a8 8 0 0 1 16 0v2" /><rect x="2.5" y="13" width="4" height="7" rx="1.5" /><rect x="17.5" y="13" width="4" height="7" rx="1.5" /><path d="M19.5 20a4 4 0 0 1-4 3h-2" /></Icon>
);
export const SessionsIcon = () => (
  <Icon><path d="M4 21V4" /><path d="M4 4h13l-2 4 2 4H4" /></Icon>
);
export const ConfigIcon = () => (
  <Icon><path d="M4 6h10M18 6h2M4 12h4M12 12h8M4 18h12M20 18h0" /><circle cx="16" cy="6" r="2" /><circle cx="10" cy="12" r="2" /><circle cx="18" cy="18" r="2" /></Icon>
);
export const DebugIcon = () => (
  <Icon><path d="M8 8a4 4 0 0 1 8 0v6a4 4 0 0 1-8 0V8Z" /><path d="M12 12v6M4 13h4M16 13h4M5 7l3 2M19 7l-3 2M5 19l3-2M19 19l-3-2M10 4.5 9 3M14 4.5 15 3" /></Icon>
);
export const ExpandIcon = () => <Icon size={14}><path d="M6 9l6 6 6-6" /></Icon>;
export const PlayIcon = () => <Icon size={16}><path d="M7 4.5v15l12-7.5-12-7.5Z" fill="currentColor" /></Icon>;
export const PauseIcon = () => <Icon size={16}><path d="M8 5v14M16 5v14" strokeWidth={3} /></Icon>;
export const BackIcon = () => <Icon size={16}><path d="M15 18l-6-6 6-6" /></Icon>;
export const ChevronIcon = () => <Icon size={16}><path d="M9 18l6-6-6-6" /></Icon>;
