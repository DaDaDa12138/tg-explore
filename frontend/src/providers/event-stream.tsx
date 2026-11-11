import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { useQueryClient } from "@tanstack/react-query";

export interface AppEvent {
  type: string;
  /** Monotonic id from the server; the client falls back to a local counter. */
  seq?: number;
  [key: string]: unknown;
}

export interface TransferProgress {
  label: string;
  percent: number;
  sent: number;
  total: number;
  at: number;
  accountId?: number;
}

export type ConnectionStatus = "connecting" | "open" | "closed";

interface EventStreamValue {
  status: ConnectionStatus;
  events: AppEvent[];
  transfers: TransferProgress[];
  speed: number;
  clear: () => void;
}

const EventStreamContext = createContext<EventStreamValue | null>(null);

const MAX_EVENTS = 150;
const PROGRESS_TTL = 20000;
const HISTORY_SKIP = 30000;

const INVALIDATE: Record<string, string[]> = {
  queued: ["stats", "deliveries", "routes"],
  delivered: ["stats", "deliveries", "routes"],
  failed: ["stats", "deliveries", "routes"],
  flood: ["stats", "accounts"],
  account: ["accounts", "stats"],
  destinations: ["destinations", "stats"],
  // A backfill only publishes its terminal status; the 3 s poll covers the middle.
  backfill: ["backfills"],
};

export function EventStreamProvider({ children }: { children: ReactNode }) {
  const queryClient = useQueryClient();
  const [status, setStatus] = useState<ConnectionStatus>("connecting");
  const [events, setEvents] = useState<AppEvent[]>([]);
  const [transfers, setTransfers] = useState<TransferProgress[]>([]);
  const [speed, setSpeed] = useState(0);

  const socketRef = useRef<WebSocket | null>(null);
  const retryRef = useRef(0);
  const closedRef = useRef(false);
  const pendingKeys = useRef<Set<string>>(new Set());
  const flushRef = useRef<number | null>(null);
  const sampleRef = useRef<{ at: number; bytes: number }>({ at: 0, bytes: 0 });
  const speedRef = useRef(0);
  const seqRef = useRef(0);
  const lastSeqRef = useRef(0);
  const progressRef = useRef<Map<string, TransferProgress>>(new Map());

  const flushInvalidations = useCallback(() => {
    flushRef.current = null;
    const keys = Array.from(pendingKeys.current);
    pendingKeys.current.clear();
    keys.forEach((key) => {
      void queryClient.invalidateQueries({ queryKey: [key] });
    });
  }, [queryClient]);

  const scheduleInvalidation = useCallback(
    (keys: string[]) => {
      keys.forEach((key) => pendingKeys.current.add(key));
      if (flushRef.current !== null) return;
      flushRef.current = window.setTimeout(flushInvalidations, 400);
    },
    [flushInvalidations]
  );

  useEffect(() => {
    closedRef.current = false;

    const connect = () => {
      if (closedRef.current) return;
      const scheme = window.location.protocol === "https:" ? "wss://" : "ws://";
      const since = lastSeqRef.current;
      const suffix = since > 0 ? "?since=" + since : "";
      const socket = new WebSocket(scheme + window.location.host + "/ws/events" + suffix);
      socketRef.current = socket;
      setStatus("connecting");

      socket.onopen = () => {
        retryRef.current = 0;
        setStatus("open");
        // Catch up on anything missed while the socket was down.
        void queryClient.invalidateQueries();
      };

      socket.onmessage = (message) => {
        let parsed: AppEvent;
        try {
          parsed = JSON.parse(String(message.data)) as AppEvent;
        } catch {
          return;
        }
        if (!parsed || typeof parsed.type !== "string") return;

        // Advance the cursor for every event, including progress; otherwise a
        // reconnect would replay progress frames the client has already seen.
        const serverSeq = typeof parsed.seq === "number" ? parsed.seq : null;
        if (serverSeq !== null) lastSeqRef.current = serverSeq;

        if (parsed.type === "progress") {
          const stamp = typeof parsed.ts === "string" ? Date.parse(parsed.ts) : NaN;
          if (!Number.isNaN(stamp) && Date.now() - stamp > HISTORY_SKIP) return;
          const label = String(parsed.label ?? "");
          if (!label) return;
          const entry: TransferProgress = {
            label,
            percent: Number(parsed.percent ?? 0),
            sent: Number(parsed.sent ?? 0),
            total: Number(parsed.total ?? 0),
            at: Date.now(),
            accountId: typeof parsed.account_id === "number" ? parsed.account_id : undefined,
          };
          progressRef.current.set(label, entry);
          return;
        }

        // Events arrive newest-first and the list is capped, so an index key would
        // re-label every row on each push; a sequence number stays with the event.
        // The server seq also drives the since= catch-up after a reconnect.
        seqRef.current += 1;
        const stamped: AppEvent = { ...parsed, seq: serverSeq ?? seqRef.current };
        setEvents((previous) => [stamped, ...previous].slice(0, MAX_EVENTS));
        const keys = INVALIDATE[parsed.type];
        if (keys) scheduleInvalidation(keys);
      };

      socket.onclose = () => {
        socketRef.current = null;
        setStatus("closed");
        if (closedRef.current) return;
        const delay = Math.min(15000, 800 * 2 ** retryRef.current);
        retryRef.current += 1;
        window.setTimeout(connect, delay);
      };

      socket.onerror = () => {
        socket.close();
      };
    };

    connect();

    const tick = window.setInterval(() => {
      const now = Date.now();
      const live = Array.from(progressRef.current.values()).filter((item) => now - item.at < PROGRESS_TTL);
      progressRef.current.forEach((item, key) => {
        if (now - item.at >= PROGRESS_TTL) progressRef.current.delete(key);
      });
      live.sort((left, right) => right.at - left.at);
      setTransfers(live);

      const bytes = live.reduce((sum, item) => sum + item.sent, 0);
      const sample = sampleRef.current;
      const elapsed = (now - sample.at) / 1000;
      if (sample.at > 0 && elapsed > 0.4) {
        const delta = bytes - sample.bytes;
        if (delta > 0) speedRef.current = delta / elapsed;
        else if (live.length === 0) speedRef.current = 0;
        sampleRef.current = { at: now, bytes };
        setSpeed(speedRef.current);
      } else if (sample.at === 0) {
        sampleRef.current = { at: now, bytes };
      }
      if (live.length === 0) {
        speedRef.current = 0;
        setSpeed(0);
      }
    }, 1000);

    return () => {
      closedRef.current = true;
      window.clearInterval(tick);
      if (flushRef.current !== null) window.clearTimeout(flushRef.current);
      socketRef.current?.close();
      socketRef.current = null;
    };
  }, [queryClient, scheduleInvalidation]);

  const clear = useCallback(() => setEvents([]), []);

  const value = useMemo<EventStreamValue>(
    () => ({ status, events, transfers, speed, clear }),
    [status, events, transfers, speed, clear]
  );

  return <EventStreamContext.Provider value={value}>{children}</EventStreamContext.Provider>;
}

export function useEventStream(): EventStreamValue {
  const context = useContext(EventStreamContext);
  if (!context) throw new Error("useEventStream must be used inside <EventStreamProvider>");
  return context;
}
