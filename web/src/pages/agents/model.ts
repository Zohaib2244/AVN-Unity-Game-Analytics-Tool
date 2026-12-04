// Plain-language helpers for the AI agents page: what state an agent is in, the summary line, how the
// choosers name their options, and what the add and edit forms send.
import { plural } from '@/lib/format';
import type { Agent, AgentRecord, AgentState, AgentView, Driver } from './types';

export const DRIVER_LABELS: Record<Driver, string> = { claude: 'Claude', codex: 'Codex', opencode: 'OpenCode', 'anthropic-api': 'Anthropic API', 'openai-api': 'OpenAI API' };
/** What an admin can add: a second sign-in of a CLI, or an API key. */
export type Addable = 'claude' | 'codex' | 'anthropic-api' | 'openai-api';
export const ADDABLE: Array<{ value: Addable; label: string }> = [{ value: 'claude', label: 'Claude CLI' }, { value: 'codex', label: 'Codex CLI' }, { value: 'anthropic-api', label: 'Anthropic API' }, { value: 'openai-api', label: 'OpenAI API' }];
export const isApi = (driver: Driver): boolean => driver === 'anthropic-api' || driver === 'openai-api';

export const STATE_WORDS: Record<AgentState, string> = { ready: 'Ready', signin: 'Needs sign-in', off: 'Turned off', missing: 'Not found' };
/** An API agent needs a key, not a sign-in. */
export const stateWord = (agent: Pick<Agent, 'available' | 'reason' | 'enabled' | 'driver'>): string => (isApi(agent.driver) && agentState(agent) === 'signin' ? 'Needs a key' : STATE_WORDS[agentState(agent)]);
export const STATE_KINDS: Record<AgentState, 'ok' | 'warn' | 'plain' | 'bad'> = { ready: 'ok', signin: 'warn', off: 'plain', missing: 'bad' };

/** Ready, needs a sign-in, turned off, or its program can't be found on the server. */
export function agentState(agent: Pick<Agent, 'available' | 'reason' | 'enabled'>): AgentState {
  if (!agent.enabled) return 'off';
  if (agent.available) return 'ready';
  return /wasn.t found|not found|can.t be run/i.test(agent.reason) ? 'missing' : 'signin';
}

export const readyAgents = (agents: Agent[]): Agent[] => agents.filter((agent) => agentState(agent) === 'ready');

export function summaryText(agents: Agent[]): string {
  const ready = readyAgents(agents).length;
  return `${ready} of ${plural(agents.length, 'agent')} ${ready === 1 ? 'is' : 'are'} ready.`;
}

/** The name in a chooser; the CLI is added only where two ready agents share a name. */
export function choiceLabel(agent: Agent, among: Agent[]): string {
  const same = among.filter((item) => item.label.trim().toLowerCase() === agent.label.trim().toLowerCase()).length > 1;
  return same ? `${agent.label} (${DRIVER_LABELS[agent.driver]})` : agent.label;
}

export const modelText = (agent: Agent): string => agent.default_model || (isApi(agent.driver) ? 'Not chosen yet' : 'The CLI’s own choice');
/** How many models the CLI offered; only a ready agent can say, and one that hasn't been asked yet says so. */
export const modelCountText = (agent: Agent): string => (agentState(agent) !== 'ready' ? '' : agent.models.length ? plural(agent.models.length, 'model') : 'models not asked yet');
/** One line for the default model and, when known, how many models there are. */
export const modelLine = (agent: Agent): string => [modelText(agent), modelCountText(agent)].filter(Boolean).join(' · ');

/** The text the admin can paste into the server's terminal to sign this agent in. */
export const loginCommand = (agent: Pick<Agent, 'login_hint'>): string => agent.login_hint.trim();

/** The agents that came with a write, compared with the ones before it: the new one is the one nobody had. */
export function addedAgent(before: AgentView | undefined, after: AgentView): Agent | undefined {
  const known = new Set(before?.agents.map((agent) => agent.id) ?? []);
  return after.agents.find((agent) => !known.has(agent.id));
}

export type FormValues = { name: string; home: string; bin: string; model: string; key?: string; baseUrl?: string };

/** The body of an add: the type and name always, the optional fields only when filled in. */
export function createBody(driver: Addable, values: FormValues): Record<string, string> {
  const body: Record<string, string> = { driver, label: values.name.trim() };
  const fields: Array<[string, string]> = isApi(driver)
    ? [['model', values.model], ['api_key', values.key ?? ''], ['base_url', values.baseUrl ?? '']]
    : [['home', values.home], ['bin', values.bin], ['model', values.model]];
  for (const [field, value] of fields) if (value.trim()) body[field] = value.trim();
  return body;
}

/** Only what changed, so a missing command never blocks renaming an agent. Empty means "back to the default". */
export function patchBody(row: Pick<AgentRecord, 'label' | 'home' | 'bin' | 'model'> & { driver?: Driver; base_url?: string }, values: FormValues): Record<string, string> {
  const api = !!row.driver && isApi(row.driver);
  const next: Record<string, string> = api
    ? { label: values.name.trim(), model: values.model.trim(), base_url: (values.baseUrl ?? '').trim() }
    : { label: values.name.trim(), home: values.home.trim(), bin: values.bin.trim(), model: values.model.trim() };
  const body = Object.fromEntries(Object.entries(next).filter(([key, value]) => value !== ((row as Record<string, string | undefined>)[key] ?? '')));
  // A key is only ever sent when one is typed: empty keeps the saved key.
  if (api && values.key?.trim()) body.api_key = values.key.trim();
  return body;
}

/** What a model name may hold (the server's rule: letters, digits and . _ : / - [ ], up to 80). */
export const MODEL_PATTERN = /^[A-Za-z0-9._:/\-[\]]{0,80}$/;
export const MODEL_HELP = 'Use letters, digits and . _ : / - [ ] in the model name (80 characters at most).';

/** The server's short "Unknown model name" says what is allowed instead. */
export const agentError = (message: string): string => (/^unknown model name\.?$/i.test(message.trim()) ? MODEL_HELP : message);

/** The things worth saying before the server is asked; the server judges the folder and the command. */
export function formProblem(values: FormValues, needsKey = false): string {
  if (!values.name.trim()) return 'Give the agent a name.';
  if (needsKey && !(values.key ?? '').trim()) return 'Paste the API key.';
  if (!MODEL_PATTERN.test(values.model.trim())) return MODEL_HELP;
  return '';
}
