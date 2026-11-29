import type { QueryClient } from "@tanstack/react-query";
import { useSyncExternalStore } from "react";

/**
 * Whose data the screen shows: the signed-in user and the team they act as. Everything the UI fetches
 * for a team belongs to exactly one scope. A change of scope (sign in, sign out, another user, another
 * team) aborts every request still in flight, drops every cached answer and every mutation, and bumps a
 * generation that `request()` checks again once an answer arrives, so a late response for the old scope
 * can never be stored or shown.
 */
export interface Scope {
  readonly actor: string | null;
  readonly team: string | null;
}

interface State extends Scope {
  readonly generation: number;
  readonly signal: AbortSignal;
}

const NO_SCOPE: Scope = { actor: null, team: null };

let controller = new AbortController();
let snapshot: State = { ...NO_SCOPE, generation: 0, signal: controller.signal };
let client: QueryClient | null = null;
const listeners = new Set<() => void>();

/** Answers that never belong to a scope: who is signed in, the server's own health and sign-in config, a setup link. */
export function isIdentityKey(key: readonly unknown[]): boolean {
  const [root, leaf] = key;
  return root === "health" || root === "setup-link" || (root === "auth" && (leaf === "me" || leaf === "config"));
}

/** The administrator's team list belongs to the person, not to a team: it survives a team change. */
function belongsToActor(key: readonly unknown[]): boolean {
  return key[0] === "auth" && key[1] === "teams";
}

export function attachQueryClient(qc: QueryClient): void {
  client = qc;
}

export const sameScope = (a: Scope, b: Scope) => a.actor === b.actor && a.team === b.team;

export const scopeKey = (s: Scope) => `${s.actor ?? "-"}/${s.team ?? "-"}`;

/** The scope now, with the signal that aborts when it ends. */
export function currentScope(): Readonly<State> {
  return snapshot;
}

/** Switch scope. Returns false when nothing changed. */
export function setScope(next: Scope): boolean {
  if (sameScope(snapshot, next)) return false;
  const previousActor = snapshot.actor;
  controller.abort();
  controller = new AbortController();
  snapshot = { actor: next.actor, team: next.team, generation: snapshot.generation + 1, signal: controller.signal };
  if (client) {
    // Who is signed in always survives. What belongs to the person survives a change of team, and
    // everything else goes.
    const sameActor = previousActor === next.actor;
    client.removeQueries({ predicate: (q) => !isIdentityKey(q.queryKey) && !(sameActor && belongsToActor(q.queryKey)) });
    client.getMutationCache().clear();
  }
  listeners.forEach((l) => l());
  return true;
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export function useScope(): Readonly<State> {
  return useSyncExternalStore(subscribe, currentScope, currentScope);
}

/** Add the current scope to a query key, so the same question asked for another team is another entry. */
export function scoped<K extends readonly unknown[]>(key: K): readonly [...K, string] {
  return [...key, scopeKey(snapshot)];
}
