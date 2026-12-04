// The pieces of the AI agents page: a row per agent, the sign-in line, the choosers and the add/edit form.
import { useState, type ReactElement } from 'react';
import { Segmented, Tag } from '@avn/ui';
import { errorMessage } from '@/api';
import { CopyButton } from '@/components/CopyButton';
import { DialogShell } from '@/components/feedback';
import { Field, FormError, useSubmit } from '@/components/forms';
import { Pick } from '@/components/Pick';
import { ADDABLE, DRIVER_LABELS, STATE_KINDS, STATE_WORDS, agentError, agentState, choiceLabel, createBody, formProblem, loginCommand, modelLine, patchBody, readyAgents } from './model';
import type { Agent, AgentView } from './types';

/** The command to run once on the server, with a copy button, and the one sentence that says what to do next. */
export function LoginLine({ agent }: { agent: Agent }): ReactElement | null {
  const command = loginCommand(agent);
  if (agentState(agent) !== 'signin') return null;
  if (!command) return <p className="ax-login-note small muted">{agent.reason}</p>;
  return (
    <div className="ax-login">
      <div className="copy-field-value"><code>{command}</code><CopyButton text={command} label={`Copy the sign-in command for ${agent.label}`} done="Sign-in command copied" /></div>
      <p className="small muted">Run this once on the server, then press Check.</p>
    </div>
  );
}

export function AgentItem({ agent, busy, onEdit, onToggle, onRemove, onCheck }: { agent: Agent; busy: boolean; onEdit: (agent: Agent) => void; onToggle: (agent: Agent) => void; onRemove: (agent: Agent) => void; onCheck: (agent: Agent) => void }): ReactElement {
  const state = agentState(agent);
  return (
    <li className="ax-agent" data-agent={agent.label} data-state={state}>
      <div className="ax-agent-head">
        <b>{agent.label}</b>
        <Tag kind="plain">{DRIVER_LABELS[agent.driver]}</Tag>
        {agent.builtin ? <span title="Its sign-in and command come from the server’s environment, so it can’t be edited or removed."><Tag kind="info">Built in</Tag></span> : null}
        <Tag kind={STATE_KINDS[state]} dot>{STATE_WORDS[state]}</Tag>
        {agent.probe_error && state === 'ready' ? <span title={`Couldn’t list its models: ${agent.probe_error}`}><Tag kind="warn">Models not listed</Tag></span> : null}
      </div>
      <dl className="ax-meta">
        <div><dt>Default model</dt><dd>{modelLine(agent)}</dd></div>
        <div><dt>Config folder</dt><dd><code>{agent.home || 'A folder of its own'}</code></dd></div>
      </dl>
      <LoginLine agent={agent} />
      {state === 'missing' ? <p className="ax-login-note small muted">{agent.reason}</p> : null}
      <div className="ax-agent-actions">
        {state === 'off' ? null : <button type="button" className="button" disabled={busy} aria-busy={busy || undefined} onClick={() => onCheck(agent)}>{busy ? 'Checking…' : 'Check'}</button>}
        {agent.builtin ? null : (
          <>
            <button type="button" className="button" onClick={() => onEdit(agent)}>Edit</button>
            <button type="button" className="button" onClick={() => onToggle(agent)}>{agent.enabled ? 'Turn off' : 'Turn on'}</button>
            <button type="button" className="button ax-remove" onClick={() => onRemove(agent)}>Remove</button>
          </>
        )}
      </div>
    </li>
  );
}

/** "NutBot chats start on" and "Test planner uses": one select each, of the agents that are ready. */
export function Choosers({ view, onChoose }: { view: AgentView; onChoose: (key: 'chat' | 'planner', id: string) => void }): ReactElement {
  const ready = readyAgents(view.agents);
  const options = ready.length ? ready.map((agent) => ({ value: agent.id, label: choiceLabel(agent, ready) })) : [{ value: '', label: 'No agent is ready' }];
  // A default that isn't ready any more is shown as it is (the server falls back until it is again).
  const shown = (id: string) => (options.some((item) => item.value === id) ? options : [{ value: id, label: view.agents.find((agent) => agent.id === id)?.label ?? id }, ...options]);
  return (
    <div className="ax-choosers">
      {([['chat', 'NutBot chats start on'], ['planner', 'Test planner uses']] as const).map(([key, label]) => (
        <div key={key} className="ax-chooser"><span className="ax-chooser-label">{label}</span>
          <Pick plain label={label} field={key} value={view[key]} options={shown(view[key])} disabled={!ready.length} onChange={(id) => { if (id !== view[key]) onChoose(key, id); }} />
        </div>
      ))}
    </div>
  );
}

/** Add an agent, or edit one. After an add that still needs a sign-in the dialog shows the command to run. */
export function AgentDialog({ existing, created, onClose, onSave, onCheck }: { existing: Agent | null; created: Agent | null; onClose: () => void; onSave: (body: Record<string, string>, existing: Agent | null) => Promise<void>; onCheck: (agent: Agent) => Promise<void> }): ReactElement {
  const row = existing?.row ?? null;
  const [driver, setDriver] = useState<'claude' | 'codex'>(row?.driver === 'codex' ? 'codex' : 'claude');
  const { onSubmit, busy, error } = useSubmit(async (values) => {
    const form = { name: values.name ?? '', home: values.home ?? '', bin: values.bin ?? '', model: values.model ?? '' };
    const problem = formProblem(form);
    if (problem) throw new Error(problem);
    const body = existing && row ? patchBody(row, form) : createBody(driver, form);
    try { await onSave(body, existing); } catch (caught) { throw new Error(agentError(errorMessage(caught))); }
  });
  if (created) return <CreatedResult agent={created} onClose={onClose} onCheck={onCheck} />;
  return (
    <DialogShell open onOpenChange={(next) => { if (!next && !busy) onClose(); }} title={existing ? `Edit “${existing.label}”` : 'Add an AI agent'} className="agent-dialog">
      <form id="agent-form" noValidate onSubmit={onSubmit}>
        <Field label="CLI">
          {existing ? <div><Tag kind="plain">{DRIVER_LABELS[existing.driver]}</Tag></div> : <Segmented<'claude' | 'codex'> label="CLI" value={driver} onChange={setDriver} options={ADDABLE} />}
        </Field>
        <Field label="Name" htmlFor="agent-name"><input id="agent-name" name="name" maxLength={40} defaultValue={existing?.label ?? ''} placeholder={driver === 'codex' ? 'e.g. Codex work' : 'e.g. Claude work'} autoFocus autoComplete="off" /></Field>
        <Field label="Config folder (optional)" htmlFor="agent-home" help="Where this CLI keeps its sign-in. Leave empty for a folder of its own."><input id="agent-home" name="home" maxLength={300} defaultValue={row?.home ?? ''} placeholder="/home/…/.claude-work" autoComplete="off" spellCheck={false} /></Field>
        <Field label="Command (optional)" htmlFor="agent-bin" help="The full path of the CLI program, if the server’s own copy isn’t the one to use."><input id="agent-bin" name="bin" maxLength={300} defaultValue={row?.bin ?? ''} placeholder="/usr/local/bin/claude" autoComplete="off" spellCheck={false} /></Field>
        <Field label="Default model (optional)" htmlFor="agent-model"><input id="agent-model" name="model" maxLength={80} defaultValue={row?.model ?? ''} placeholder="Leave empty for the default" autoComplete="off" spellCheck={false} /></Field>
        <FormError error={error} />
        <div className="modal-actions"><button type="button" className="button" onClick={onClose} disabled={busy}>Cancel</button><button type="submit" className="button primary" disabled={busy} aria-busy={busy || undefined}>{busy ? 'Working…' : existing ? 'Save' : 'Add agent'}</button></div>
      </form>
    </DialogShell>
  );
}

function CreatedResult({ agent, onClose, onCheck }: { agent: Agent; onClose: () => void; onCheck: (agent: Agent) => Promise<void> }): ReactElement {
  const [checking, setChecking] = useState(false);
  const state = agentState(agent);
  return (
    <DialogShell open onOpenChange={(next) => { if (!next) onClose(); }} title={state === 'ready' ? `${agent.label} is ready` : `${agent.label} is added`} className="agent-dialog">
      {state === 'ready' ? <p>It is signed in and can be chosen for chats and the test planner.</p> : <LoginLine agent={agent} />}
      {state === 'missing' ? <p className="small muted">{agent.reason}</p> : null}
      <div className="modal-actions">
        {state === 'ready' ? null : <button type="button" className="button" disabled={checking} aria-busy={checking || undefined} onClick={() => { setChecking(true); void onCheck(agent).finally(() => setChecking(false)); }}>{checking ? 'Checking…' : 'Check'}</button>}
        <button type="button" className="button primary" onClick={onClose}>Done</button>
      </div>
    </DialogShell>
  );
}
