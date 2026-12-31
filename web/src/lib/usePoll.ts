"use client";
import { useCallback, useEffect, useRef, useState } from "react";

export interface Poll<T> {
  data: T | null;
  error: string | null;
  loading: boolean;
  refresh: () => Promise<void>;
}

/** Poll a loader every `intervalMs` while the tab is visible, and at once when it becomes visible again. Keeps the last good data on errors. */
export function usePoll<T>(load: () => Promise<T>, intervalMs = 4000): Poll<T> {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const loader = useRef(load);
  loader.current = load;
  const started = useRef(0);
  const shown = useRef(0);

  const refresh = useCallback(async () => {
    const request = ++started.current;
    // An older request that answers late must not replace what a newer one showed.
    const outdated = () => request < shown.current;
    try {
      const next = await loader.current();
      if (outdated()) return;
      shown.current = request;
      setData(next);
      setError(null);
    } catch (e) {
      if (outdated()) return;
      shown.current = request;
      setError(e instanceof Error ? e.message : "Could not reach the controller.");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void refresh();
    const poll = () => {
      if (document.visibilityState === "visible") void refresh();
    };
    const timer = setInterval(poll, intervalMs);
    document.addEventListener("visibilitychange", poll);
    return () => {
      clearInterval(timer);
      document.removeEventListener("visibilitychange", poll);
    };
  }, [refresh, intervalMs]);

  return { data, error, loading, refresh };
}
