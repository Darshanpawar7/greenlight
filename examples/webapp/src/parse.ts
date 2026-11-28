/** Parses "2026-11-30" or "2026-11-30T18:00:00Z" into a Date (UTC). */
export function parseDeadline(text: string): Date {
  const value = text.trim();
  const date = new Date(value.length === 10 ? `${value}T00:00:00Z` : value);
  if (Number.isNaN(date.getTime())) throw new Error(`not a date: ${text}`);
  return date;
}
