/** Parse the `job` query parameter without accepting zero, signs, or junk. */
export function parseJobId(value: string): number {
  return /^[1-9][0-9]*$/.test(value) ? Number(value) : 0;
}

/** Keep a requested page inside the result set after a refresh or deletion. */
export function clampJobOffset(offset: number, total: number, pageSize: number): number {
  const size = Math.max(1, Math.floor(pageSize));
  const last = Math.max(0, Math.floor(Math.max(0, total - 1) / size) * size);
  return Math.min(Math.max(0, Math.floor(offset)), last);
}
