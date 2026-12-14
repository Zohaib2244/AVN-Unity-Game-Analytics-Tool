// Plain-words checks for a JSON value typed into the editor (erasable TypeScript: no imports, no enums).

export type JsonCheck = { ok: true; summary: string } | { ok: false; message: string };

/** "line 3, column 5" for the character index the parser complained about. */
function placeOf(text: string, index: number): string {
  const before = text.slice(0, Math.max(0, index));
  const line = before.split('\n').length;
  const column = index - (before.lastIndexOf('\n') + 1) + 1;
  return `line ${line}, column ${column}`;
}

/** Whether the text is JSON, what it holds in a few words, or what is wrong and where. */
export function checkJson(text: string): JsonCheck {
  if (text.trim() === '') return { ok: false, message: 'Type or paste the JSON value.' };
  try {
    const value: unknown = JSON.parse(text);
    if (Array.isArray(value)) return { ok: true, summary: `a list of ${value.length} item${value.length === 1 ? '' : 's'}` };
    if (value !== null && typeof value === 'object') {
      const keys = Object.keys(value).length;
      return { ok: true, summary: `an object with ${keys} key${keys === 1 ? '' : 's'}` };
    }
    return { ok: true, summary: typeof value === 'string' ? 'a text' : value === null ? 'null' : `a ${typeof value}` };
  } catch (error) {
    const message = error instanceof Error ? error.message : 'Not valid JSON';
    const at = /position (\d+)/.exec(message);
    const where = at ? ` at ${placeOf(text, Number(at[1]))}` : '';
    const what = /Unexpected end/i.test(message) ? 'it ends too early (a bracket or quote is missing)' : /Unexpected token/i.test(message) ? `there is something unexpected${where}` : `${message}${where}`;
    return { ok: false, message: `Not valid JSON yet: ${what}.` };
  }
}

/** The text laid out over several lines (2 spaces), or null when it isn't JSON. */
export function prettyJson(text: string): string | null {
  try { return JSON.stringify(JSON.parse(text), null, 2); } catch { return null; }
}

/** The text on one line, or null when it isn't JSON. */
export function compactJson(text: string): string | null {
  try { return JSON.stringify(JSON.parse(text)); } catch { return null; }
}

/** A value in a few words for a list: an object or list says how big it is and starts with its first entries. */
export function valueGlance(value: unknown, limit = 64): string {
  if (value === null || value === undefined) return '—';
  if (typeof value === 'string') return value === '' ? '(empty text)' : value.length > limit ? `${value.slice(0, limit - 1)}…` : value;
  if (typeof value !== 'object') return String(value);
  const size = Array.isArray(value) ? `${value.length} item${value.length === 1 ? '' : 's'}` : `${Object.keys(value).length} key${Object.keys(value).length === 1 ? '' : 's'}`;
  const text = JSON.stringify(value);
  return `${size} · ${text.length > limit ? `${text.slice(0, limit - 1)}…` : text}`;
}
