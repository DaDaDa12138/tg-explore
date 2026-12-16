export type RuntimeViewStatus = "fresh" | "stale" | "unavailable" | "invalid" | "disconnected";

export function runtimeViewStatus(
  payloadStatus: RuntimeViewStatus | undefined,
  refreshFailed: boolean,
): RuntimeViewStatus {
  if (refreshFailed) return "disconnected";
  return payloadStatus ?? "unavailable";
}
