export function clampFocusCoord(v: number): number {
  const clamped = Math.min(0.95, Math.max(0.05, Number.isFinite(v) ? v : 0.5));
  return Math.round(clamped * 10000) / 10000;
}
