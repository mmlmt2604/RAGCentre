import { Activity, Building2, ChevronDown, Database, Monitor, Moon, Plug, RotateCw, Settings2, Sun, UserRound, Users, WifiOff, X } from "lucide-react";
import { useQueryClient } from "@tanstack/react-query";
import { lazy, Suspense, useEffect, useRef, useState, type ReactNode } from "react";
import { Link, NavLink, Outlet, useMatch, useParams } from "react-router";
import { useCorpus, useHealth } from "../api/hooks";
import { StatusIndicator } from "../components/Status";
import type { Capability } from "../features/auth/capabilities";
import { ROLE_LABEL } from "../features/auth/capabilities";
import { ArchivedTeam } from "../features/auth/screens";
import { useResourceTeam } from "../features/auth/useResourceTeam";
import { useSignOut } from "../features/auth/useSignOut";
import { ScopeBoundary } from "../features/auth/Workspace";
import { useWorkspace } from "../features/auth/workspaceContext";
import { OcrBarStatus } from "../features/ocr/OcrBarStatus";
import { OcrWatcher } from "../features/ocr/OcrWatcher";
import { WelcomeSetup } from "../features/welcome/WelcomeSetup";
import { count } from "../lib/format";
import { useTheme, type ThemePref } from "../lib/theme";

const DevMenu = import.meta.env.DEV && import.meta.env.VITE_MOCK !== "0" ? lazy(() => import("./DevMenu")) : null;

interface RailItem {
  to: string;
  label: string;
  icon: typeof Database;
  end?: boolean;
  /** Left out of the rail for roles without it, so no link leads to a refusal. */
  needs?: Capability;
}

const RAIL: RailItem[] = [
  { to: "/", label: "Corpora", icon: Database, end: true },
  { to: "/providers", label: "Providers", icon: Plug },
  { to: "/activity", label: "Activity", icon: Activity },
  { to: "/members", label: "Members", icon: Users, needs: "members:manage" },
  { to: "/admin", label: "Admin", icon: Settings2, needs: "system:admin" },
];

function RailLink({ to, label, icon: Icon, end }: RailItem) {
  const inCorpus = useMatch("/corpora/*");
  return (
    <NavLink
      to={to}
      end={end}
      className={({ isActive }) => `shell-rail__link${isActive || (to === "/" && inCorpus) ? " is-on" : ""}`}
      aria-label={label}
      title={label}
    >
      <Icon size={18} strokeWidth={1.75} aria-hidden />
    </NavLink>
  );
}

function ThemeSwitch() {
  const [pref, setPref] = useTheme();
  const order: ThemePref[] = ["dark", "light", "system"];
  const Icon = pref === "dark" ? Moon : pref === "light" ? Sun : Monitor;
  const next = order[(order.indexOf(pref) + 1) % order.length]!;
  return (
    <button type="button" className="rc-iconbtn" onClick={() => setPref(next)} aria-label={`Theme: ${pref}. Switch to ${next}.`} title={`Theme: ${pref}`}>
      <Icon size={16} strokeWidth={1.75} aria-hidden />
    </button>
  );
}

/** Closes a menu when a click lands outside it. */
function useDismiss(open: boolean, close: () => void) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return;
    const onDoc = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) close();
    };
    document.addEventListener("mousedown", onDoc);
    return () => document.removeEventListener("mousedown", onDoc);
  }, [open, close]);
  return ref;
}

/** The team this tab acts in, and the way to act in another. The choice belongs to this tab alone. */
function TeamSwitcher() {
  const { teams, active, selectTeam } = useWorkspace();
  const [open, setOpen] = useState(false);
  const ref = useDismiss(open, () => setOpen(false));
  if (teams.length < 2) {
    return (
      <span className="shell-team__label" title="Your team">
        <Building2 size={15} strokeWidth={1.75} aria-hidden />
        <span className="shell-account__name">{active.name}</span>
      </span>
    );
  }
  return (
    <div className="shell-account shell-team" ref={ref}>
      <button type="button" className="shell-account__btn" onClick={() => setOpen((o) => !o)} aria-expanded={open} aria-haspopup="menu" aria-label={`Team: ${active.name}. Switch team.`}>
        <Building2 size={15} strokeWidth={1.75} aria-hidden />
        <span className="shell-account__name">{active.name}</span>
        <ChevronDown size={12} strokeWidth={1.75} aria-hidden />
      </button>
      {open ? (
        <div className="shell-account__menu" role="menu" aria-label="Teams">
          {teams.map((t) => (
            <button
              key={t.id}
              type="button"
              role="menuitemradio"
              aria-checked={t.id === active.id}
              onClick={() => {
                setOpen(false);
                if (t.id !== active.id) selectTeam(t.id);
              }}
            >
              <span className="shell-team__name">{t.name}</span>
              {t.archived ? <span className="shell-team__tag">Archived</span> : null}
            </button>
          ))}
        </div>
      ) : null}
    </div>
  );
}

/** The signed-in account's affordance in the header: name, account page, sign out. */
function AccountMenu() {
  const { me } = useWorkspace();
  const { signOut } = useSignOut();
  const [open, setOpen] = useState(false);
  const ref = useDismiss(open, () => setOpen(false));

  return (
    <div className="shell-account" ref={ref}>
      <button
        type="button"
        className="shell-account__btn"
        onClick={() => setOpen((o) => !o)}
        aria-expanded={open}
        aria-haspopup="menu"
        title={`Signed in as ${me.username}`}
      >
        <UserRound size={15} strokeWidth={1.75} aria-hidden />
        <span className="shell-account__name">{me.username}</span>
        <ChevronDown size={12} strokeWidth={1.75} aria-hidden />
      </button>
      {open ? (
        <div className="shell-account__menu" role="menu">
          <Link to="/account" role="menuitem" onClick={() => setOpen(false)}>
            Account
          </Link>
          <button
            type="button"
            role="menuitem"
            onClick={() => {
              setOpen(false);
              signOut();
            }}
          >
            Sign out
          </button>
        </div>
      ) : null}
    </div>
  );
}

function Crumbs() {
  const { corpusId } = useParams();
  const corpus = useCorpus(corpusId);
  const section = useMatch("/corpora/:corpusId/:section/*")?.params.section;
  const top = useMatch("/:top/*")?.params.top;
  const parts: ReactNode[] = [<Link key="home" to="/">RAGCentre</Link>];
  if (corpusId) {
    parts.push(<Link key="c" to={`/corpora/${corpusId}/pipelines`}>{corpus.data?.name ?? "…"}</Link>);
    if (section) parts.push(<span key="s">{section[0]!.toUpperCase() + section.slice(1)}</span>);
  } else if (top && top !== "corpora") {
    parts.push(<span key="t">{top[0]!.toUpperCase() + top.slice(1)}</span>);
  }
  return (
    <nav className="shell-crumbs" aria-label="Breadcrumb">
      {parts.map((p, i) => (
        <span key={i} className="shell-crumbs__part">
          {i > 0 ? <span className="shell-crumbs__sep" aria-hidden>/</span> : null}
          {p}
        </span>
      ))}
    </nav>
  );
}

function StatusBar() {
  const health = useHealth();
  const { me, active, role } = useWorkspace();
  const connected = health.isSuccess;
  return (
    <footer className="shell-status">
      <span className={`shell-status__conn ${connected ? "is-ok" : health.isError ? "is-down" : ""}`}>
        <span className="shell-status__dot" aria-hidden />
        {connected ? "Connected" : health.isError ? "Disconnected" : "Connecting…"}
      </span>
      <OcrBarStatus />
      {health.data ? (
        <>
          <span className="shell-status__fact">{count(health.data.workers)} workers</span>
          <span className="shell-status__fact">v{health.data.version}</span>
        </>
      ) : null}
      <span className="shell-status__fact" aria-label="Signed in as">
        {me.username} · {active.name} · {ROLE_LABEL[role]}
      </span>
      <span className="shell-status__spacer" />
      {DevMenu ? (
        <Suspense fallback={null}>
          <DevMenu />
        </Suspense>
      ) : null}
    </footer>
  );
}

/** When the server stops answering, say so and keep showing the last data received. */
function OfflineBanner() {
  const health = useHealth();
  const qc = useQueryClient();
  if (!health.isError) return null;
  return (
    <div className="shell-offline" role="alert">
      <WifiOff size={14} aria-hidden />
      <span>
        <strong>Can't reach RAGCentre.</strong> Showing the last data received; changes will fail until the server answers.
      </span>
      <button
        type="button"
        className="rc-btn rc-btn--sm"
        onClick={() => {
          void health.refetch();
          void qc.invalidateQueries();
        }}
      >
        <RotateCw size={12} aria-hidden /> Retry
      </button>
    </div>
  );
}

/** Says why the app, not the person, changed the team, until it is read. */
function TeamNotice() {
  const { notice, dismissNotice } = useWorkspace();
  if (!notice) return null;
  return (
    <div className="shell-notice" role="status">
      <span>{notice}</span>
      <button type="button" className="rc-iconbtn" onClick={dismissNotice} aria-label="Dismiss">
        <X size={14} aria-hidden />
      </button>
    </div>
  );
}

/** What the page area shows: the team's pages, or why there are none. */
function Content() {
  const { teams, active, selectTeam, recheck } = useWorkspace();
  if (active.archived) {
    return <ArchivedTeam team={active} others={teams.filter((t) => !t.archived && t.id !== active.id)} onChoose={(id) => selectTeam(id)} onCheck={recheck} />;
  }
  return <Outlet />;
}

function Frame() {
  const { can } = useWorkspace();
  return (
    <div className="shell">
      <a href="#main" className="shell-skip">Skip to content</a>
      <nav className="shell-rail" aria-label="Primary">
        <Link to="/" className="shell-rail__mark" aria-label="RAGCentre home">
          <svg viewBox="0 0 32 32" width="22" height="22" aria-hidden>
            <rect x="7" y="8" width="4" height="16" fill="var(--accent)" />
            <rect x="14" y="8" width="11" height="4" fill="var(--ok)" />
            <rect x="14" y="14" width="8" height="4" fill="var(--num)" />
            <rect x="14" y="20" width="11" height="4" fill="var(--warn)" />
          </svg>
        </Link>
        {RAIL.filter((r) => !r.needs || can(r.needs)).map((r) => (
          <RailLink key={r.to} {...r} />
        ))}
      </nav>
      <header className="shell-top">
        <Crumbs />
        <span className="shell-top__spacer" />
        <TeamSwitcher />
        <AccountMenu />
        <ThemeSwitch />
      </header>
      <div className="shell-body">
        <OfflineBanner />
        <TeamNotice />
        <Content />
      </div>
      <StatusBar />
      {can("system:admin") ? <OcrWatcher /> : null}
      <WelcomeSetup />
    </div>
  );
}

/** The signed-in frame. Everything inside restarts when the user or the team changes. */
export function Shell() {
  return (
    <ScopeBoundary>
      <Frame />
    </ScopeBoundary>
  );
}

/** Shown for the moment between opening something of another team and acting in that team. */
export function TeamSwitching() {
  return (
    <p className="auth-loading page-pad" role="status">
      <span className="rc-spinner" aria-hidden /> Switching team…
    </p>
  );
}

/** Layout for every page inside a corpus: corpus column + content. */
export function CorpusLayout() {
  const { corpusId } = useParams();
  const corpus = useCorpus(corpusId);
  const c = corpus.data;
  // A corpus of another team switches the team first; its pages wait, so they never show with the wrong controls.
  const inTeam = useResourceTeam(c?.team_id, c ? `${c.name}` : "This corpus");
  const active = c?.pipelines.find((p) => p.id === c.active_pipeline_id);
  const degraded = c?.pipelines.filter((p) => p.status === "degraded").length ?? 0;
  const base = `/corpora/${corpusId}`;
  const items = [
    { to: `${base}/documents`, label: "Documents", count: c?.document_count },
    { to: `${base}/pipelines`, label: "Pipelines", count: c?.pipelines.length, alert: degraded },
    { to: `${base}/query`, label: "Query" },
    { to: `${base}/eval`, label: "Evaluation" },
    { to: `${base}/settings`, label: "Settings" },
  ];
  return (
    <div className="corpus-layout">
      <aside className="corpus-col" aria-label="Corpus">
        <div className="corpus-col__head">
          <h2 className="corpus-col__name">{c?.name ?? <span className="rc-skel" style={{ width: 120, height: 14 }} />}</h2>
          {c ? (
            <dl className="corpus-col__facts">
              <div>
                <dt>Documents</dt>
                <dd className="num">{count(c.document_count)}</dd>
              </div>
              <div>
                <dt>Active</dt>
                <dd>
                  {active ? (
                    <Link to={`${base}/pipelines?selected=${active.id}`} className="corpus-col__active">
                      <span className="mono">{active.name}</span>
                      <StatusIndicator state={active.status} compact />
                    </Link>
                  ) : (
                    <span className="corpus-col__none">None yet</span>
                  )}
                </dd>
              </div>
            </dl>
          ) : null}
        </div>
        <nav className="corpus-col__nav" aria-label="Corpus sections">
          {items.map((i) => (
            <NavLink key={i.to} to={i.to} className="corpus-col__link">
              <span>{i.label}</span>
              {i.alert ? (
                <span className="corpus-col__alert num" title={`${i.alert} degraded`}>
                  {i.alert} degraded
                </span>
              ) : i.count !== undefined ? (
                <span className="corpus-col__count num">{count(i.count)}</span>
              ) : null}
            </NavLink>
          ))}
        </nav>
      </aside>
      <main id="main" className="corpus-main" tabIndex={-1}>
        {inTeam ? <Outlet /> : <TeamSwitching />}
      </main>
    </div>
  );
}

/** Layout for top-level pages (no corpus column). */
export function PageLayout() {
  return (
    <main id="main" className="page-main" tabIndex={-1}>
      <Outlet />
    </main>
  );
}
