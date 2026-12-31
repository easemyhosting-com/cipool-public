import { useSyncExternalStore } from "react";

export const LAYOUT_STORAGE_KEY = "cipool.overview";

export type OverviewLayout = "board" | "briefing";

export const LAYOUTS: { value: OverviewLayout; label: string; description: string }[] = [
  { value: "board", label: "Slot board", description: "The queue in running order beside the workers. Boxes show each slot and the job in it." },
  { value: "briefing", label: "Briefing", description: "Four questions in order: what to do, what is waiting and why, who is working, and what you save." },
];

const listeners = new Set<() => void>();
// Set when the browser refuses to save the choice: it then lasts until the page is reloaded.
let unsaved: OverviewLayout | null = null;

function read(): OverviewLayout {
  if (unsaved) return unsaved;
  try {
    return window.localStorage.getItem(LAYOUT_STORAGE_KEY) === "briefing" ? "briefing" : "board";
  } catch {
    return "board";
  }
}

function subscribe(listener: () => void) {
  const otherTab = (event: StorageEvent) => {
    if (event.key === LAYOUT_STORAGE_KEY) unsaved = null; // the newer choice, made elsewhere, wins
    listener();
  };
  listeners.add(listener);
  window.addEventListener("storage", otherTab);
  return () => {
    listeners.delete(listener);
    window.removeEventListener("storage", otherTab);
  };
}

export function setOverviewLayout(next: OverviewLayout) {
  unsaved = null;
  try {
    window.localStorage.setItem(LAYOUT_STORAGE_KEY, next);
  } catch {
    unsaved = next;
  }
  listeners.forEach((listener) => listener());
}

/** The Overview layout chosen in this browser. */
export function useOverviewLayout(): OverviewLayout {
  return useSyncExternalStore(subscribe, read, () => "board");
}
