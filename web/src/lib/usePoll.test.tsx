import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { usePoll } from "./usePoll";

function setVisibility(state: DocumentVisibilityState) {
  Object.defineProperty(document, "visibilityState", { configurable: true, get: () => state });
}

afterEach(() => {
  vi.useRealTimers();
  setVisibility("visible");
});

describe("usePoll", () => {
  it("loads once on mount and reports data", async () => {
    const load = vi.fn(async () => ({ n: 1 }));
    const { result } = renderHook(() => usePoll(load, 1000));
    expect(result.current.loading).toBe(true);
    await waitFor(() => expect(result.current.data).toEqual({ n: 1 }));
    expect(result.current).toMatchObject({ loading: false, error: null });
    expect(load).toHaveBeenCalledOnce();
  });

  it("polls only while the tab is visible", async () => {
    vi.useFakeTimers();
    let n = 0;
    const load = vi.fn(async () => ++n);
    const { result } = renderHook(() => usePoll(load, 1000));
    await act(async () => {});
    expect(result.current.data).toBe(1);

    setVisibility("hidden");
    await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
    expect(load).toHaveBeenCalledTimes(1);

    setVisibility("visible");
    await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
    expect(load).toHaveBeenCalledTimes(2);
    expect(result.current.data).toBe(2);
  });

  it("asks at once when a hidden tab is shown again, and not when it is hidden", async () => {
    vi.useFakeTimers();
    const load = vi.fn(async () => 1);
    const { unmount } = renderHook(() => usePoll(load, 60000));
    await act(async () => {});
    for (const [state, calls] of [["hidden", 1], ["visible", 2]] as const) {
      setVisibility(state);
      await act(async () => { document.dispatchEvent(new Event("visibilitychange")); });
      expect(load).toHaveBeenCalledTimes(calls);
    }
    unmount();
    document.dispatchEvent(new Event("visibilitychange"));
    expect(load).toHaveBeenCalledTimes(2);
  });

  it("keeps the last good data when a later load fails, then clears the error on recovery", async () => {
    let fail: unknown = null;
    const load = vi.fn(async () => {
      if (fail) throw fail;
      return "snapshot";
    });
    const { result } = renderHook(() => usePoll(load, 60000));
    await waitFor(() => expect(result.current.data).toBe("snapshot"));

    fail = new Error("controller unavailable");
    await act(() => result.current.refresh());
    expect(result.current).toMatchObject({ data: "snapshot", error: "controller unavailable" });

    fail = "not an Error";
    await act(() => result.current.refresh());
    expect(result.current.error).toBe("Could not reach the controller.");

    fail = null;
    await act(() => result.current.refresh());
    expect(result.current.error).toBeNull();
  });

  it("ignores an older request that answers after a newer one", async () => {
    const answers: ((value: string) => void)[] = [];
    const { result } = renderHook(() => usePoll(() => new Promise<string>((resolve) => answers.push(resolve)), 60000));
    act(() => { void result.current.refresh(); });
    await act(async () => answers[1]!("new"));
    await act(async () => answers[0]!("old"));
    expect(result.current.data).toBe("new");
  });

  it("ignores an older answer that arrives after a newer request failed", async () => {
    const requests: { resolve: (value: string) => void; reject: (reason: Error) => void }[] = [];
    const { result } = renderHook(() => usePoll(() => new Promise<string>((resolve, reject) => requests.push({ resolve, reject })), 60000));
    act(() => { void result.current.refresh(); });
    await act(async () => requests[1]!.reject(new Error("controller stopped")));
    await act(async () => requests[0]!.resolve("old"));
    expect(result.current).toMatchObject({ data: null, error: "controller stopped" });
  });

  it("stops polling after unmount", async () => {
    vi.useFakeTimers();
    const load = vi.fn(async () => 1);
    const { unmount } = renderHook(() => usePoll(load, 1000));
    await act(async () => {});
    unmount();
    await vi.advanceTimersByTimeAsync(5000);
    expect(load).toHaveBeenCalledOnce();
  });
});
