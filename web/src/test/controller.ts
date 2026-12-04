// A fake controller for page tests: stubs fetch (the network boundary) and records every write.
import { vi } from "vitest";
import state from "./fixtures/state.json";

export type Route = { status?: number; body: unknown };
export interface Post {
  url: string;
  body: Record<string, unknown>;
  headers: Record<string, string>;
}

export function fakeController() {
  const routes: Record<string, Route> = { "/api/v1/state": { body: structuredClone(state) } };
  const posts: Post[] = [];
  vi.stubGlobal("fetch", vi.fn<typeof fetch>(async (input, init) => {
    const url = String(input);
    if (init?.method === "POST") {
      posts.push({ url, body: JSON.parse(String(init.body)), headers: init.headers as Record<string, string> });
      const route = routes[url] ?? { body: { ok: true } };
      return new Response(JSON.stringify(route.body), { status: route.status ?? 200 });
    }
    const route = routes[url];
    return route ? new Response(JSON.stringify(route.body), { status: route.status ?? 200 }) : new Response("{}", { status: 404 });
  }));
  return { routes, posts };
}

/** A mutable copy of the captured /api/v1/state fixture. */
export function stateFixture() {
  return structuredClone(state) as typeof state & Record<string, unknown>;
}
