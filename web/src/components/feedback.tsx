// Loading, errors, empty states, confirmations and toasts, the way avn-ux describes them
// (feedback.md): a skeleton that says what is happening after two seconds, every error with a next step,
// reversible actions undo from the toast and permanent ones ask for the name.
import { Component, useCallback, useEffect, useRef, useState, type ReactElement, type ReactNode } from 'react';
import type { UseQueryResult } from '@tanstack/react-query';
import { createPortal } from 'react-dom';
import { motion } from 'motion/react';
import { Button, ConfirmDelete, Definition, DialogShell, Icon, NotificationList, TOAST_MS, useToast, type ToastKind } from '@avn/ui';
import { archiveReadState, errorMessage, errorStatus, isAbort, read, readsDays, slowLoadMessage, usualWait } from '@/api';
import { Ico } from './icons';
import { useSheet } from './pageFrame';
import { IsoBlocks } from './flavour';

/* ─── Skeletons ─── */
export function Skeleton({ kind = 'table', rows = 5, columns = 5 }: { kind?: 'table' | 'stats' | 'chart'; rows?: number; columns?: number }): ReactElement {
  const line = (key: number) => <span key={key} className="skeleton-line" />;
  const content = kind === 'stats'
    ? <div className="skeleton-stats">{Array.from({ length: 3 }, (_, i) => <div key={i}>{[0, 1, 2].map(line)}</div>)}</div>
    : kind === 'chart'
      ? <div className="skeleton-chart">{Array.from({ length: 12 }, (_, i) => line(i))}</div>
      : <div className="skeleton-rows">{Array.from({ length: rows }, (_, r) => <div key={r} className="skeleton-row">{Array.from({ length: columns }, (_, c) => line(c))}</div>)}</div>;
  return <div className="loading-placeholder" role="status" aria-label="Loading data" aria-busy="true"><div aria-hidden="true">{content}</div></div>;
}

export function Spinner({ label = 'Loading…' }: { label?: string }): ReactElement {
  return <span className="inline-loading" role="status"><span className="loading-spinner" aria-hidden="true" />{label}</span>;
}

/**
 * Past a couple of seconds the placeholder says what is happening and counts up, so a long first load
 * doesn't look stuck. `path` names the request so the usual wait can be quoted and paused processing noticed.
 */
export function LoadingNote({ path, began }: { path?: string | null; began: number }): ReactElement | null {
  const [seconds, setSeconds] = useState(() => Math.floor((Date.now() - began) / 1000));
  const [processing, setProcessing] = useState('');
  const asked = useRef(false);
  useEffect(() => { const timer = setInterval(() => setSeconds(Math.floor((Date.now() - began) / 1000)), 1000); return () => clearInterval(timer); }, [began]);
  useEffect(() => {
    if (seconds < 2 || !path || asked.current) return;
    asked.current = true;
    const gamePath = path.match(/^(\/v1\/games\/[^/]+)\/insights\//)?.[1];
    if (gamePath) read<{ paused?: boolean }>(`${gamePath}/insights/processing`).then((state) => { if (state.paused) setProcessing('Background processing is paused. Calculating from collected events…'); }).catch(() => {});
  }, [seconds, path]);
  const message = processing || slowLoadMessage(seconds, path ? usualWait(path) : null, path ? readsDays(path) : false);
  if (!message) return null;
  return <p className="loading-note"><Spinner label="" /><span role="status">{message}</span><span className="loading-elapsed" aria-hidden="true">{seconds} s</span></p>;
}

/* ─── Errors ─── */
export function LoadError({ error, onRetry }: { error: unknown; onRetry?: () => void }): ReactElement | null {
  if (isAbort(error)) return null;
  const status = errorStatus(error);
  const message = errorMessage(error, 'Couldn’t load this data. Please try again.');
  if (archiveReadState(error) === 'catching_up') {
    return <div className="refresh-status"><Spinner label={message} />
      {onRetry ? <button type="button" className="button" onClick={onRetry}>Check again</button> : null}
    </div>;
  }
  if (archiveReadState(error) === 'unavailable') return <p role="status" className="help">{message}</p>;
  const reload = status === 401;
  return (
    <div className="load-error" role="alert">
      <div><Ico name="pulse" size={18} /><p>{message}</p></div>
      {status === 403 ? null : <button type="button" className="button" onClick={() => (reload ? location.reload() : onRetry?.())}><Ico name="refresh" size={14} /> {reload ? 'Reload page' : 'Try again'}</button>}
    </div>
  );
}

/**
 * One region of a page that waits for a query: the skeleton (with the slow-load note) on first load, the
 * error with Retry, otherwise the content, with a quiet "Updating…" line while a newer answer loads.
 */
export function QueryRegion<T>({ query, path, skeleton, children, note = true }: { query: UseQueryResult<T>; path?: string | null; skeleton?: ReactNode; children: (data: T) => ReactNode; note?: boolean }): ReactElement {
  const began = useRef(Date.now());
  const [slow, setSlow] = useState(false);
  useEffect(() => {
    if (query.data !== undefined || query.isError) { setSlow(false); return; }
    began.current = Date.now();
    const timer = setTimeout(() => setSlow(true), 150);
    return () => clearTimeout(timer);
  }, [query.data, query.isError, query.fetchStatus]);
  if (query.data === undefined) {
    if (query.isError) return <LoadError error={query.error} onRetry={() => query.refetch()} />;
    if (!slow) return <div className="query-region" aria-busy="true" />;
    return <div className="query-region" aria-busy="true">{note ? <LoadingNote path={path} began={began.current} /> : null}{skeleton ?? <Skeleton />}</div>;
  }
  const history = query.data as { history_note?: string } | null;
  return (
    <div className="query-region" aria-busy={query.isFetching || undefined}>
      {query.isFetching ? <div className="refresh-status"><Spinner label="Updating… Showing previous results." /></div> : null}
      {query.isError ? <LoadError error={query.error} onRetry={() => query.refetch()} /> : null}
      {history?.history_note ? <p role="status" className="help">{history.history_note}</p> : null}
      {children(query.data)}
    </div>
  );
}

/* ─── Empty states ─── */
export function Empty({ title, children, action }: { title: string; children?: ReactNode; action?: ReactNode }): ReactElement {
  return <div className="empty"><IsoBlocks /><h3>{title}</h3>{children ? <p>{children}</p> : null}{action}</div>;
}

export function Heading({ title, subtitle, actions }: { title: ReactNode; subtitle?: ReactNode; actions?: ReactNode }): ReactElement | null {
  // In the workspace sheet the sheet's header is the title, and the actions sit in it, beside the title.
  const sheet = useSheet();
  if (sheet) return actions && sheet.actions ? createPortal(<div className="page-heading in-sheet">{actions}</div>, sheet.actions) : null;
  return <div className="page-heading"><div><h1 title={typeof subtitle === 'string' ? subtitle : undefined}>{title}</h1></div>{actions}</div>;
}

/** A page that failed to draw: said in words, with Try again, while the shell and the page around it keep working. */
export function PageError({ reset }: { error?: unknown; reset?: () => void }): ReactElement {
  return <LoadError error={new Error('This page couldn’t be shown. Try again, or reload the page.')} onRetry={reset} />;
}

/** Catches a page that fails to draw (PageError in its place); a new `resetKey`, or Try again, draws it again. */
export class PageBoundary extends Component<{ resetKey: string; children: ReactNode }, { failed: boolean; key: string }> {
  state = { failed: false, key: this.props.resetKey };
  static getDerivedStateFromProps(props: { resetKey: string }, state: { key: string }) {
    return props.resetKey === state.key ? null : { failed: false, key: props.resetKey };
  }
  static getDerivedStateFromError() { return { failed: true }; }
  render(): ReactNode {
    return this.state.failed ? <PageError reset={() => this.setState({ failed: false })} /> : this.props.children;
  }
}

/* ─── Toasts: the old call shape on top of @avn/ui's ToastProvider ─── */
const SUCCESS_WORDS = /\b(copied|saved|added|removed|deleted|created|updated|done|ready|started|hid|restored|renamed|moved|downloaded|imported|applied|cleared|revoked|turned)\b/i;
export type ToastAction = { label: string; run: () => void };
export type NotifyKind = 'status' | 'error' | 'info' | 'warn';
export function useNotify() {
  const api = useToast();
  const notify = useCallback((message: string, action: ToastAction | null = null, kind: NotifyKind = 'status', detail = ''): number => {
    const tone: ToastKind = kind === 'error' ? 'bad' : kind === 'warn' ? 'warn' : kind === 'info' ? 'info' : SUCCESS_WORDS.test(message) ? 'ok' : 'info';
    return api.toast({ kind: tone, title: message, message: detail || undefined, action: action ? { label: action.label, onClick: action.run } : undefined });
  }, [api]);
  const toastError = useCallback((error: unknown) => { if (!isAbort(error)) notify(errorMessage(error, 'The action failed. Please try again.'), null, 'error'); }, [notify]);
  return { toast: notify, toastError, dismiss: api.dismiss };
}

/**
 * Short-lived feedback such as copying a link or offering to continue where you left off.
 * Uses the shared toast stack. The timer pauses while the toast is hovered or focused.
 */
export function TransientToast({ title, detail, action, onClose, kind = 'info' }: { title: string; detail?: string; action?: ToastAction; onClose: () => void; kind?: 'info' | 'ok' }): ReactElement | null {
  const [host, setHost] = useState<Element | null>(null);
  const [held, setHeld] = useState(false);
  const close = useRef(onClose);
  close.current = onClose;
  useEffect(() => { setHost(document.querySelector('.toasts')); }, []);
  useEffect(() => {
    if (held) return undefined;
    const timer = setTimeout(() => close.current(), TOAST_MS[kind]);
    return () => clearTimeout(timer);
  }, [held, kind]);
  if (!host) return null;
  return createPortal(
    <motion.div className={`toast ${kind} transient-toast`} role="status" initial={{ opacity: 0, y: 14 }} animate={{ opacity: 1, y: 0 }}
      onMouseEnter={() => setHeld(true)} onMouseLeave={() => setHeld(false)} onFocus={() => setHeld(true)} onBlur={() => setHeld(false)}>
      <span className="t-i"><Icon name={kind === 'ok' ? 'check' : 'info'} /></span>
      <div className="t-b"><b>{title}</b>{detail ? <span className="m">{detail}</span> : null}{action ? <button type="button" className="t-a" onClick={() => { action.run(); close.current(); }}>{action.label}</button> : null}</div>
      <button type="button" className="t-x" aria-label="Dismiss" onClick={() => close.current()}><Icon name="x" /></button>
    </motion.div>,
    host,
  );
}

export function NotificationHistory({ onClose }: { onClose: () => void }): ReactElement {
  const { notifications } = useToast();
  if (notifications.length) return <NotificationList onClose={onClose} />;
  return (
    <>
      <div className="pop-head"><b>Notifications</b><Button size="sm" variant="ghost" onClick={onClose}>Close</Button></div>
      <div className="cmdk-empty">No notifications</div>
    </>
  );
}

/* ─── Confirmations: reversible actions undo from a toast; these ask first ─── */
export function ConfirmDialog({ open, onClose, title, message, label, danger, onConfirm }: { open: boolean; onClose: () => void; title: string; message: ReactNode; label: string; danger?: boolean; onConfirm: () => Promise<void> | void }): ReactElement {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  useEffect(() => { if (!open) { setBusy(false); setError(''); } }, [open]);
  const confirm = async () => {
    setBusy(true); setError('');
    try { await onConfirm(); onClose(); }
    catch (caught) { setError(errorMessage(caught)); setBusy(false); }
  };
  return (
    <DialogShell open={open} onOpenChange={(next) => { if (!next && !busy) onClose(); }} title={title}>
      <p>{message}</p>
      {error ? <div className="error" role="alert">{error}</div> : null}
      <div className="modal-actions"><Button onClick={onClose} disabled={busy}>Cancel</Button><Button variant={danger ? 'danger' : 'primary'} loading={busy} loadingLabel="Working…" onClick={confirm}>{label}</Button></div>
    </DialogShell>
  );
}
export { ConfirmDelete, DialogShell };

/* ─── Definitions: dotted labels that explain how a number is counted ─── */
export const DEFINITIONS: Record<string, [string, string]> = {
  'Came back day 1': ['Of the players whose first session start fell on a day in the range, the share who started a session again exactly one day later. With a build filtered it is their first day on that build.', 'From session starts'],
  'Came back day 3': ['Of the players whose first session start fell on a day in the range, the share who started a session again exactly 3 days later. With a build filtered it is their first day on that build.', 'From session starts'],
  'Came back day 7': ['Of the players whose first session start fell on a day in the range, the share who started a session again exactly 7 days later. With a build filtered it is their first day on that build.', 'From session starts'],
  'Daily players': ['Distinct players per day, averaged from the first day with data to the end of the range.', ''],
  'New players': ['Players seen for the first time in the range.', ''],
  'Playtime per player': ['Time in the game from finished sessions, divided by the players who had one.', 'Open sessions are left out'],
  Players: ['Distinct players in the range. A player is their user_id, or their device_id when there is none.', 'Editor and development data left out unless you include it'],
  Sessions: ['A session starts when the game opens, or when it comes back after 30 or more minutes away. It counts once, on the day it started.', 'From the SDK'],
  'Sessions per player': ['Sessions in the range divided by the players who had one.', 'From the SDK'],
  'Median length': ['The middle length of the finished sessions: time in the game, without time away.', 'Open sessions are left out'],
  'Average closed session length': ['The average length of the finished sessions. A few very long ones move it a lot, so read it beside the median.', 'Open sessions are left out'],
  'Time away in ads': ['Of all the time players spent away inside a session, the share that was for an ad.', ''],
  Events: ['Every event the server stored for these days and filters.', ''],
  'Daily active': ['Players with at least one event on the last day of the range.', ''],
  Stickiness: ['Average daily players divided by monthly players. Higher means people come back more often.', ''],
  'Levels seen': ['Distinct levels with at least one start event in the range.', ''],
  'Largest total drop': ['The level the most players stop at before starting the next one.', 'A level with a small sample is not ranked'],
  'Hardest level': ['The level with the lowest share of starters who finish it.', ''],
  'Slowest level': ['The level with the longest median time from start to finish.', ''],
  Started: ['Players who did the first step.', ''],
  Completed: ['Players who reached the last step, in order.', ''],
  Conversion: ['Completed divided by started.', ''],
  'Time to complete': ['The middle time from the first step to the last: half the players were faster.', ''],
  'Events today': ['Events received since midnight, local time.', ''],
  'Events collected': ['Every event stored for this workspace. Nothing is counted twice.', ''],
  'Average session length': ['Total playtime divided by sessions that started in the selected range, including open sessions.', ''],
  'Average playtime per player': ['Total playtime divided by distinct players with a session that started in the selected range.', ''],
  'Players today': ['Distinct player IDs with an event today, local time, editor data left out.', ''],
};
/** A label with a definition becomes a focusable dotted term; one without stays plain text. */
export function DefinedLabel({ label }: { label: string }): ReactElement {
  const definition = DEFINITIONS[label];
  if (!definition) return <>{label}</>;
  return <Definition term={label} source={definition[1] || undefined}>{definition[0]}</Definition>;
}

/** A key number card: the label is defined when there is a definition for it. */
export function Metric({ label, value, note }: { label: string; value: ReactNode; note?: ReactNode }): ReactElement {
  return <div className="kpi"><div className="eyebrow"><DefinedLabel label={label} /></div><div className="k-v">{value}</div>{note ? <div className="k-c">{note}</div> : null}</div>;
}
