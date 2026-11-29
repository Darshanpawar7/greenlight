/** Due dates are shown as YYYY-MM-DD. Deadlines are stored in UTC. */
export function formatDue(deadline: Date): string {
  return deadline.toISOString().slice(0, 10);
}

export function daysLeft(deadline: Date, now: Date): number {
  const ms = deadline.getTime() - now.getTime();
  return Math.floor(ms / 86_400_000);
}

/** A task is late once its deadline has passed. */
export function isOverdue(deadline: Date, now: Date): boolean {
  return deadline.getTime() < now.getTime();
}
