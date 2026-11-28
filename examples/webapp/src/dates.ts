/** Due dates are shown as YYYY-MM-DD. Deadlines are stored in UTC. */
export function formatDue(deadline: Date): string {
  return deadline.toISOString().slice(0, 10);
}

export function daysLeft(deadline: Date, now: Date): number {
  const ms = deadline.getTime() - now.getTime();
  return Math.ceil(ms / 86_400_000);
}
