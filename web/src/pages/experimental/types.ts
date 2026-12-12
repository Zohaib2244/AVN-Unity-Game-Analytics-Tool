// What GET /v1/experimental returns: the features, whether the server forces them on, and every game.

export type Rollout = {
  published_version: number | null;
  published_at: string | null;
  variables: number;
  builds: number;
  last_build_seen: string | null;
  running_tests: number;
  /** Sent only by a server with the test planner. */
  ai_mode?: 'off' | 'advise' | 'propose';
  kill: boolean;
};

export type ExperimentalGame = {
  id: string;
  name: string;
  platform: string;
  workspace_id: string | null;
  features: { remote_config: boolean };
  /** Null while the feature is off, `{ error }` when the game's config couldn't be read. */
  rollout: null | { error: string } | Rollout;
};

export type ExperimentalList = {
  features: Array<{ id: string; label: string; about: string }>;
  forced_on: boolean;
  games: ExperimentalGame[];
};
