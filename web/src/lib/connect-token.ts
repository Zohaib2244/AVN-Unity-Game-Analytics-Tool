// Plain words for the connect token dialog.
import { displayDate } from './format';

/** The token as a placeholder before it is shown: its prefix and a fixed run of dots, never its length. */
export const maskedToken = (prefix: string | null): string => `${prefix ?? 'avnp_'}${'•'.repeat(24)}`;

export const tokenStatusNote = (token: { active: boolean; created_at: string | null }): string =>
  token.active ? `since ${displayDate(token.created_at)}` : 'Make one for the plugin.';
