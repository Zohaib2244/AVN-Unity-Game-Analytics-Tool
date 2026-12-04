// AI agents (admin): the agents NutBot and the test planner run on: the server's CLIs (Claude, Codex, OpenCode)
// and API keys (Anthropic, OpenAI or compatible). An admin may add more than one sign-in of the same CLI, say a
// personal and a work Claude, or an API key, and chooses which one chats and the planner start on. Reversible changes undo from the toast; Remove asks for the name.
import { useState, type ReactElement } from 'react';
import { Link } from '@tanstack/react-router';
import { ConfirmDelete } from '@avn/ui';
import { useRead, write } from '@/api';
import { useSession } from '@/app/session';
import { Heading, QueryRegion, Skeleton, useNotify } from '@/components/feedback';
import { Ico } from '@/components/icons';
import { plural } from '@/lib/format';
import { AgentDialog, AgentItem, Choosers } from './agents/parts';
import { addedAgent, agentState, choiceLabel, readyAgents, summaryText } from './agents/model';
import type { Agent, AgentView } from './agents/types';

const PATH = '/v1/nutbot/agents';
const send = (method: string, body?: unknown) => ({ method, ...(body === undefined ? {} : { body: JSON.stringify(body) }) });

type Dialog = { kind: 'add' } | { kind: 'edit'; id: string } | null;

export function AgentsPage(): ReactElement {
  const { me } = useSession();
  const { toast, toastError } = useNotify();
  const admin = !!me.can_manage_team;
  const query = useRead<AgentView>(admin ? PATH : null);
  const [dialog, setDialog] = useState<Dialog>(null);
  const [createdId, setCreatedId] = useState<string | null>(null);
  const [removing, setRemoving] = useState<Agent | null>(null);
  const [checking, setChecking] = useState<string[]>([]);
  const [busyRemove, setBusyRemove] = useState(false);
  const view = query.data;

  if (!admin) return <><Heading title="AI agents" subtitle="Only the admin can manage the AI agents." /><Link className="button" to="/">Back to games</Link></>;

  const closeDialog = () => { setDialog(null); setCreatedId(null); };

  const toggle = async (agent: Agent, on = !agent.enabled): Promise<void> => {
    try {
      await write<AgentView>(`${PATH}/${encodeURIComponent(agent.id)}`, send('PATCH', { enabled: on }));
      toast(`${agent.label} turned ${on ? 'on' : 'off'}`, { label: 'Undo', run: () => void toggle(agent, !on) });
    } catch (error) { toastError(error); }
  };

  const check = async (agent: Agent): Promise<void> => {
    setChecking((ids) => [...ids, agent.id]);
    try {
      const fresh = (await write<AgentView>(`${PATH}/${encodeURIComponent(agent.id)}/check`, send('POST'))).agents.find((item) => item.id === agent.id);
      const state = fresh ? agentState(fresh) : 'missing';
      if (state === 'ready' && fresh?.api && fresh.probe_error) toast(`${agent.label} can’t reach its API`, null, 'warn', fresh.probe_error);
      else if (state === 'ready') toast(fresh?.models.length ? `${agent.label} is ready, with ${plural(fresh.models.length, 'model')}` : `${agent.label} is ready, but it listed no models`);
      else if (state === 'signin') toast(fresh?.api ? `${agent.label} still needs an API key` : `${agent.label} still needs a sign-in`, null, 'warn', fresh?.api ? 'Edit the agent and paste a key.' : 'Run the command on the server, then press Check.');
      else toast(`${agent.label} can’t be used yet`, null, 'warn', fresh?.reason);
    } catch (error) { toastError(error); }
    finally { setChecking((ids) => ids.filter((id) => id !== agent.id)); }
  };

  const save = async (body: Record<string, string>, existing: Agent | null): Promise<void> => {
    if (existing) {
      if (Object.keys(body).length) await write<AgentView>(`${PATH}/${encodeURIComponent(existing.id)}`, send('PATCH', body));
      toast(`${body.label ?? existing.label} saved`);
      closeDialog();
      return;
    }
    const before = view;
    const after = await write<AgentView>(PATH, send('POST', body));
    const added = addedAgent(before, after);
    toast(`${body.label} added`);
    if (added) setCreatedId(added.id); else closeDialog();
  };

  const choose = async (key: 'chat' | 'planner', id: string): Promise<void> => {
    if (!view) return;
    const previous = view[key];
    const ready = readyAgents(view.agents);
    const named = (value: string) => { const found = view.agents.find((agent) => agent.id === value); return found ? choiceLabel(found, ready) : value; };
    try {
      await write<AgentView>('/v1/nutbot/agent-defaults', send('PUT', { [key]: id }));
      toast(key === 'chat' ? `Saved. NutBot chats start on ${named(id)}` : `Saved. The test planner uses ${named(id)}`, { label: 'Undo', run: () => void choose(key, previous) });
    } catch (error) { toastError(error); }
  };

  const remove = async (agent: Agent): Promise<void> => {
    setBusyRemove(true);
    try {
      await write<AgentView>(`${PATH}/${encodeURIComponent(agent.id)}`, send('DELETE'));
      setRemoving(null);
      toast(`${agent.label} removed`);
    } catch (error) { toastError(error); }
    finally { setBusyRemove(false); }
  };

  const editing = dialog?.kind === 'edit' ? view?.agents.find((agent) => agent.id === dialog.id) ?? null : null;
  const created = createdId ? view?.agents.find((agent) => agent.id === createdId) ?? null : null;

  return (
    <>
      <Heading title="AI agents" actions={<button type="button" className="button primary" id="add-agent" onClick={() => setDialog({ kind: 'add' })}><Ico name="plus" size={15} /> Add agent</button>} />
      <QueryRegion query={query} path={PATH} skeleton={<Skeleton rows={3} columns={4} />}>{(data) => (
        <>
          <p className="ax-summary" role="status">{summaryText(data.agents)}</p>
          <Choosers view={data} onChoose={(key, id) => void choose(key, id)} />
          <section className="panel ax-agents-panel">
            <ul className="ax-agents">{data.agents.map((agent) => (
              <AgentItem key={agent.id} agent={agent} busy={checking.includes(agent.id)}
                onEdit={(item) => setDialog({ kind: 'edit', id: item.id })} onToggle={(item) => void toggle(item)} onRemove={setRemoving} onCheck={(item) => void check(item)} />
            ))}</ul>
          </section>
        </>
      )}</QueryRegion>

      {dialog?.kind === 'add' ? <AgentDialog existing={null} created={created} onClose={closeDialog} onSave={save} onCheck={check} /> : null}
      {dialog?.kind === 'edit' && editing ? <AgentDialog key={editing.id} existing={editing} created={null} onClose={closeDialog} onSave={save} onCheck={check} /> : null}
      <ConfirmDelete open={!!removing} onClose={() => { if (!busyRemove) setRemoving(null); }} onConfirm={() => { if (removing) void remove(removing); }} name={removing?.label ?? ''} busy={busyRemove}
        title={`Remove ${removing?.label ?? 'this agent'}?`} confirmLabel="Remove agent"
        consequences={['NutBot chats and the test planner can no longer use it. Where it was the one chosen, they go back to another agent.', removing?.api ? 'Its saved API key is deleted from the server.' : 'Its sign-in files stay in its config folder; only the entry here is removed.']} />
    </>
  );
}
