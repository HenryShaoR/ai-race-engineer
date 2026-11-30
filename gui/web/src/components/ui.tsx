import type { ReactNode } from "react";

export function Card({ title, extra, children, className = "" }: {
  title: string; extra?: ReactNode; children: ReactNode; className?: string;
}) {
  return (
    <section className={`card ${className}`}>
      <header className="card-head">
        <h2>{title}</h2>
        {extra}
      </header>
      {children}
    </section>
  );
}

/** A page's title, a line about it, and its actions on the right. */
export function PageHeader({ title, subtitle, actions }: { title: ReactNode; subtitle?: ReactNode; actions?: ReactNode }) {
  return (
    <header className="page-head">
      <div className="page-head-text">
        <h1>{title}</h1>
        {subtitle ? <p>{subtitle}</p> : null}
      </div>
      {actions ? <div className="page-head-actions">{actions}</div> : null}
    </header>
  );
}

export function Stat({ label, value, tone, big }: {
  label: string; value: ReactNode; tone?: "warn" | "bad" | "good"; big?: boolean;
}) {
  return (
    <div className={`stat ${tone ?? ""}${big ? " big" : ""}`}>
      <span className="stat-label">{label}</span>
      <span className="stat-value">{value}</span>
    </div>
  );
}

export function Badge({ tone, live, children }: {
  tone: "good" | "warn" | "bad" | "idle" | "info"; live?: boolean; children: ReactNode;
}) {
  return <span className={`badge ${tone}${live ? " live" : ""}`}>{children}</span>;
}

export function Empty({ children }: { children: ReactNode }) {
  return <p className="empty">{children}</p>;
}
