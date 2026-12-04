import { cleanup, render as plain, screen } from '@testing-library/react';
import type { ReactElement } from 'react';
import { ToastProvider } from '@avn/ui';
import userEvent from '@testing-library/user-event';
import { afterEach, expect, it, vi } from 'vitest';
import { AgentDialog, AgentItem, Choosers, LoginLine } from './parts';
import type { Agent, AgentView } from './types';

afterEach(cleanup);

// The copy button and the notifications need the app's toast provider around them.
const render = (ui: ReactElement) => {
  const result = plain(<ToastProvider>{ui}</ToastProvider>);
  return { ...result, rerender: (next: ReactElement) => result.rerender(<ToastProvider>{next}</ToastProvider>) };
};

const agent = (id: string, extra: Partial<Agent> = {}): Agent => ({ id, label: id, driver: 'claude', builtin: false, available: true, reason: '', login_hint: '', default_model: null, models: [], efforts: {}, probe_error: '', home: '/h', enabled: true, row: null, ...extra });
const needsLogin = agent('work', { label: 'Claude work', available: false, reason: 'It isn’t signed in yet.', login_hint: 'CLAUDE_CONFIG_DIR=/h claude /login' });
const noop = () => {};

it('shows the sign-in command with the one sentence that says what to do', () => {
  render(<LoginLine agent={needsLogin} />);
  expect(screen.getByText('CLAUDE_CONFIG_DIR=/h claude /login')).toBeInTheDocument();
  expect(screen.getByText('Run this once on the server, then press Check.')).toBeInTheDocument();
  expect(screen.getByRole('button', { name: /Copy the sign-in command for Claude work/ })).toBeInTheDocument();
});

it('shows the reason when there is no command, and nothing for a ready agent', () => {
  const view = render(<LoginLine agent={{ ...needsLogin, login_hint: '' }} />);
  expect(screen.getByText('It isn’t signed in yet.')).toBeInTheDocument();
  view.rerender(<LoginLine agent={agent('ok')} />);
  expect(screen.queryByText('It isn’t signed in yet.')).toBeNull();
  expect(screen.queryByText(/Run this once on the server/)).toBeNull();
});

it('built-in agents can only be checked; added ones can be edited, turned off and removed', async () => {
  const user = userEvent.setup();
  const onCheck = vi.fn();
  const view = render(<ul><AgentItem agent={agent('claude', { builtin: true })} busy={false} onEdit={noop} onToggle={noop} onRemove={noop} onCheck={onCheck} /></ul>);
  expect(screen.getByText('Built in')).toBeInTheDocument();
  expect(screen.queryByRole('button', { name: 'Edit' })).toBeNull();
  expect(screen.queryByRole('button', { name: 'Remove' })).toBeNull();
  await user.click(screen.getByRole('button', { name: 'Check' }));
  expect(onCheck).toHaveBeenCalled();
  view.rerender(<ul><AgentItem agent={agent('x', { label: 'Mine' })} busy={false} onEdit={noop} onToggle={noop} onRemove={noop} onCheck={noop} /></ul>);
  for (const name of ['Check', 'Edit', 'Turn off', 'Remove']) expect(screen.getByRole('button', { name })).toBeInTheDocument();
  view.rerender(<ul><AgentItem agent={agent('x', { label: 'Mine', enabled: false, available: false, reason: 'Turned off' })} busy={false} onEdit={noop} onToggle={noop} onRemove={noop} onCheck={noop} /></ul>);
  expect(screen.getByRole('button', { name: 'Turn on' })).toBeInTheDocument();
  expect(screen.queryByRole('button', { name: 'Check' })).toBeNull();
  expect(screen.getByText('Turned off')).toBeInTheDocument();
});

it('the choosers offer only the agents that are ready, and lock when none is', () => {
  const view: AgentView = { chat: 'claude', planner: 'claude', agents: [agent('claude', { label: 'Claude' }), needsLogin] };
  const rendered = render(<Choosers view={view} onChoose={noop} />);
  expect(screen.getByText('NutBot chats start on')).toBeInTheDocument();
  expect(screen.getByText('Test planner uses')).toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'NutBot chats start on' })).toHaveTextContent('Claude');
  rendered.rerender(<Choosers view={{ ...view, agents: [needsLogin] }} onChoose={noop} />);
  expect(screen.getByRole('button', { name: 'Test planner uses' })).toBeDisabled();
});

it('shows the sign-in command for a built-in agent that is not signed in', () => {
  const builtin = agent('codex', { label: 'Codex', driver: 'codex', builtin: true, available: false, reason: 'It isn\'t signed in on the server yet. Sign in with the command below.', login_hint: 'HOME=/srv/nutbot codex login' });
  render(<ul><AgentItem agent={builtin} busy={false} onEdit={noop} onToggle={noop} onRemove={noop} onCheck={noop} /></ul>);
  expect(screen.getByText('HOME=/srv/nutbot codex login')).toBeInTheDocument();
  expect(screen.getByRole('button', { name: /Copy the sign-in command for Codex/ })).toBeInTheDocument();
  expect(screen.queryByText(/setup notes/)).toBeNull();
});

it('a ready agent whose models could not be listed is Ready with a small warning tag, not an error line', () => {
  render(<ul><AgentItem agent={agent('claude', { label: 'Claude', builtin: true, probe_error: 'timed out' })} busy={false} onEdit={noop} onToggle={noop} onRemove={noop} onCheck={noop} /></ul>);
  expect(screen.getByText('Ready')).toBeInTheDocument();
  expect(screen.getByText('Models not listed')).toBeInTheDocument();
  expect(screen.queryByText(/Couldn’t list its models/)).toBeNull();
  expect(screen.queryByRole('status')).toBeNull();
});

it('the form checks the fields itself: no browser bubble, the app’s own message', async () => {
  const user = userEvent.setup();
  const onSave = vi.fn();
  render(<AgentDialog existing={null} created={null} onClose={noop} onSave={onSave} onCheck={async () => {}} />);
  const form = document.getElementById('agent-form') as HTMLFormElement;
  expect(form).toHaveAttribute('novalidate');
  await user.click(screen.getByRole('button', { name: 'Add agent' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('Give the agent a name.');
  expect(onSave).not.toHaveBeenCalled();
  await user.type(screen.getByLabelText('Name'), 'Claude work');
  await user.type(screen.getByLabelText(/Default model/), 'bad model!');
  await user.click(screen.getByRole('button', { name: 'Add agent' }));
  expect(await screen.findByRole('alert')).toHaveTextContent(/letters, digits and \. _ : \/ - \[ \]/);
  expect(onSave).not.toHaveBeenCalled();
});
