// What GET /v1/nutbot/agents returns (every write on that page returns the same object).

export type Driver = 'claude' | 'codex' | 'opencode' | 'anthropic-api' | 'openai-api';

/** The row an admin saved for an added agent; built-in agents have none. */
export type AgentRecord = {
  id: string; driver: Driver; label: string; home: string; bin: string; model: string; base_url: string; enabled: boolean;
  created_by: string; created_at: string; updated_at: string;
};

export type Agent = {
  id: string;
  label: string;
  driver: Driver;
  builtin: boolean;
  /** An API agent: an API key instead of a CLI sign-in. The key itself never reaches the browser. */
  api?: boolean;
  endpoint?: string;
  has_key?: boolean | null;
  available: boolean;
  reason: string;
  login_hint: string;
  default_model: string | null;
  models: string[];
  efforts: Record<string, string[]>;
  probe_error: string;
  home: string;
  enabled: boolean;
  row: AgentRecord | null;
};

export type AgentView = { agents: Agent[]; chat: string; planner: string };
export type AgentState = 'ready' | 'signin' | 'off' | 'missing';
