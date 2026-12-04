import { describe, expect, it } from 'vitest';
import { addedAgent, agentState, choiceLabel, createBody, agentError, formProblem, modelLine, patchBody, summaryText } from './model';
import type { Agent, AgentView } from './types';

const agent = (id: string, extra: Partial<Agent> = {}): Agent => ({ id, label: id, driver: 'claude', builtin: false, available: true, reason: '', login_hint: '', default_model: null, models: [], efforts: {}, probe_error: '', home: '', enabled: true, row: null, ...extra });

describe('agentState', () => {
  it('names the four states', () => {
    expect(agentState(agent('a'))).toBe('ready');
    expect(agentState(agent('a', { enabled: false, available: false, reason: 'Turned off' }))).toBe('off');
    expect(agentState(agent('a', { available: false, reason: 'It isn’t signed in yet. Sign in on the server with the command below.' }))).toBe('signin');
    expect(agentState(agent('a', { available: false, reason: 'The claude adapter wasn’t found on the server.' }))).toBe('missing');
    expect(agentState(agent('a', { available: false, reason: 'The claude adapter wasn\'t found on the server.' }))).toBe('missing');
  });
  it('lets turned off win over everything else', () => {
    expect(agentState(agent('a', { enabled: false, available: true }))).toBe('off');
  });
});

describe('summaryText', () => {
  it('counts ready agents', () => {
    expect(summaryText([agent('a'), agent('b', { available: false, reason: 'x' }), agent('c')])).toBe('2 of 3 agents are ready.');
    expect(summaryText([agent('a')])).toBe('1 of 1 agent is ready.');
    expect(summaryText([agent('a', { available: false, reason: 'x' })])).toBe('0 of 1 agent are ready.');
  });
});

describe('choiceLabel', () => {
  it('adds the CLI only for equal names', () => {
    const list = [agent('claude', { label: 'Claude' }), agent('claude-2', { label: 'Claude' }), agent('codex', { label: 'Codex', driver: 'codex' })];
    expect(choiceLabel(list[0]!, list)).toBe('Claude (Claude)');
    expect(choiceLabel(list[2]!, list)).toBe('Codex');
  });
});

describe('modelLine', () => {
  it('says the default model and how many models there are, once the agent can say', () => {
    expect(modelLine(agent('a'))).toBe('The CLI’s own choice · models not asked yet');
    expect(modelLine(agent('a', { default_model: 'sonnet', models: ['sonnet'] }))).toBe('sonnet · 1 model');
    expect(modelLine(agent('a', { default_model: 'sonnet', models: ['sonnet', 'opus'] }))).toBe('sonnet · 2 models');
    expect(modelLine(agent('a', { default_model: 'sonnet', available: false, reason: 'x' }))).toBe('sonnet');
  });
});

describe('addedAgent', () => {
  it('finds the agent the write added', () => {
    const before: AgentView = { agents: [agent('claude')], chat: 'claude', planner: 'claude' };
    const after: AgentView = { agents: [agent('claude'), agent('claude-2')], chat: 'claude', planner: 'claude' };
    expect(addedAgent(before, after)?.id).toBe('claude-2');
    expect(addedAgent(after, after)).toBeUndefined();
  });
});

describe('form bodies', () => {
  const values = { name: ' Work Claude ', home: '', bin: ' /usr/bin/claude ', model: '' };
  it('sends only what was filled in when adding', () => {
    expect(createBody('claude', values)).toEqual({ driver: 'claude', label: 'Work Claude', bin: '/usr/bin/claude' });
  });
  it('sends only what changed when editing, and an empty value to go back to the default', () => {
    const row = { label: 'Work Claude', home: '/x', bin: '/usr/bin/claude', model: 'opus' };
    expect(patchBody(row, { name: 'Work Claude', home: '/x', bin: '/usr/bin/claude', model: 'opus' })).toEqual({});
    expect(patchBody(row, { name: 'Personal', home: '', bin: '/usr/bin/claude', model: 'opus' })).toEqual({ label: 'Personal', home: '' });
  });
  it('asks for a name before asking the server', () => {
    expect(formProblem({ name: ' ', home: '', bin: '', model: '' })).toMatch(/name/);
    expect(formProblem({ name: 'A', home: '', bin: 'claude', model: '' })).toBe('');
  });
});

it('says what a model name may hold, before and after the server is asked', () => {
  expect(formProblem({ name: 'A', home: '', bin: '', model: 'claude-opus-4.5[1m]' })).toBe('');
  expect(formProblem({ name: 'A', home: '', bin: '', model: 'gpt 5' })).toMatch(/letters, digits and \. _ : \/ - \[ \]/);
  expect(formProblem({ name: 'A', home: '', bin: '', model: 'x'.repeat(81) })).toMatch(/80 characters/);
  expect(agentError('Unknown model name')).toMatch(/letters, digits/);
  expect(agentError('That folder isn\'t allowed')).toBe('That folder isn\'t allowed');
});
