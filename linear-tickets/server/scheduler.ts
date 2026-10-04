import type { PaseoApi } from "@getpaseo/client";
import type { Tier } from "../shared/plan-model";
import type { EffectiveLimit } from "./capacity";
import { launchTier, type TierRecord } from "./model-tiers";
import { planPolicy } from "./plan-policy";

// Who gets the next free agent slot (README, "Who starts next"). Every path that wants to start a
// ticket asks here: threads waiting their turn, labelled tickets and project tickets. Each ask
// registers the ticket as waiting; while slots are short, the waiting tickets are ranked and only
// the first ones are admitted:
// 0. a queue blocker (tuchel-platform's `queue-blocker-alert.mjs` ticket, `queueBlocker`) first:
//    while it waits, every stack's merge-queue run waits with it, so it takes the next free slot
//    ahead of every other ticket, whatever its project's load or the night order;
// 1. while the owner is away, the night class first (see Night): a ticket whose approved plan
//    implements on the cheap tier, then one on the standard tier, then the rest — so the work that
//    can finish without the owner starts first. The class only orders the line; nothing waits
//    because of it;
// 2. tickets that have waited AGED_MS or longer, those that may need the owner first, then the
//    longest wait, so neither project balance nor priority can hold a ticket back for good;
// 3. the project with the fewest agents working first, so one project takes every slot only
//    while nothing else waits, and a project that waits gets the next free slot;
// 4. then tickets that may need the owner (`attended`), so the time they are present is used for those;
// 5. then priority (urgent first, none last), then the ticket that unblocks the most open tickets,
//    then the oldest.
// While the owner is away, `attended` tickets are not admitted and take no place in the line.
// An admitted ticket keeps its slot (a reservation) until its agent shows up or a few minutes pass.

// The night order's input (README, "Who starts next"): `planReady`, the ticket implements an
// approved plan (`plan-ready`) rather than planning, and `tier`, the tier that implementation runs
// on. A build site that cannot tell leaves it out: the ticket ranks in class 2 like everything the
// night order does not place.
export type Night = { planReady: boolean; tier: Tier | null };

// The night input of a ticket, from data the plugin already has when it builds a candidate: the
// label names the ticket carries and its tier store record (null where a site has no record). The
// tier is the strongest of the ticket's `model:` label and its recorded decision, as launchTier
// does; the plan document is not read before a start.
export function nightInput(labelNames: readonly string[], record: TierRecord | null): Night {
  const labels = labelNames.map((name) => ({ name }));
  return { planReady: planPolicy(labels) === null, tier: launchTier(labels, record, null) };
}

// `blocked` tickets never ask: their blockers are checked before.
export type Candidate = {
  issueId: string; identifier: string; projectId: string | null; priority: number; unblocks: number; createdAt: string; attended?: boolean;
  // A queue blocker (IssueState.queueBlocker) ranks ahead of everything (rankWaiting); absent: not one.
  queueBlocker?: boolean;
  // While the owner is away this ticket's night class decides first (see rankWaiting); absent:
  // class 2.
  night?: Night;
  // When the ticket started waiting (ms), where the caller remembers it across reloads (a queued
  // thread's `queuedAt`); otherwise the scheduler counts from the ticket's first ask (see note).
  waitingSince?: number;
};

// Two hours: with agents that plan and implement in 30 to 60 minutes, a ticket has seen several
// slots free by then and lost each to balance or priority. Shorter would turn the order into
// first come, first served whenever slots are short; longer let an approved, unblocked ticket
// wait 5 hours while later tickets started (TUC-527).
export const AGED_MS = 2 * 60 * 60_000;

export const AWAY_REASON = "Waits until you are present: it may need you while it runs.";
export type Admission = { ok: true } | { ok: false; reason: string };

// A waiting ticket that has not asked for this long has started, closed or stopped waiting.
const WAITING_MS = 3 * 60_000;
// A reservation whose agent never showed up (a failed start) frees its slot after this long.
const RESERVED_MS = 3 * 60_000;
// The working agents are read once per burst of asks.
const RUNNING_CACHE_MS = 5_000;

type Deps = {
  // Issue ids of the ticket agents working right now.
  running: (paseo: PaseoApi) => Promise<string[]>;
  projectOf: (issueId: string) => Promise<string | null>;
  // Whether the owner is away (presence.ts); absent: always present.
  away?: () => Promise<boolean>;
  now?: () => number;
};

// The class a waiting ticket ranks in while the owner is away (README, "Who starts next"): 0 a
// cheap implementation, 1 a standard one, 2 everything else — a strong implementation, one whose
// tier is not known here, a ticket that still plans, one whose site passed no input.
function nightClass(candidate: Candidate): number {
  if (!candidate.night?.planReady) return 2;
  return candidate.night.tier === "cheap" ? 0 : candidate.night.tier === "standard" ? 1 : 2;
}

// `now` (ms): the time the waits are counted to (see AGED_MS).
export function rankWaiting(waiting: Candidate[], load: Map<string | null, number>, slots: number, away = false, now = Date.now()): Candidate[] {
  const aged = (item: Candidate) => item.waitingSince !== undefined && now - item.waitingSince >= AGED_MS;
  const loads = new Map(load);
  const left = [...waiting];
  const picked: Candidate[] = [];
  while (picked.length < slots && left.length) {
    left.sort((a, b) => Number(Boolean(b.queueBlocker)) - Number(Boolean(a.queueBlocker))
      || (away ? nightClass(a) - nightClass(b) : 0)
      || Number(aged(b)) - Number(aged(a))
      // Past the key above both are aged or neither is.
      || (aged(a) ? Number(Boolean(b.attended)) - Number(Boolean(a.attended)) || a.waitingSince! - b.waitingSince! : 0)
      || (loads.get(a.projectId) ?? 0) - (loads.get(b.projectId) ?? 0)
      || Number(Boolean(b.attended)) - Number(Boolean(a.attended))
      || (a.priority || 5) - (b.priority || 5)
      || b.unblocks - a.unblocks
      || a.createdAt.localeCompare(b.createdAt)
      || a.identifier.localeCompare(b.identifier, undefined, { numeric: true }));
    const next = left.shift()!;
    picked.push(next);
    loads.set(next.projectId, (loads.get(next.projectId) ?? 0) + 1);
  }
  return picked;
}

export class Scheduler {
  private readonly waiting = new Map<string, Candidate & { seenAt: number; waitingSince: number }>();
  private readonly reserved = new Map<string, { projectId: string | null; until: number }>();
  private readonly projects = new Map<string, string | null>();
  private runningCache: { at: number; ids: string[] } | null = null;

  constructor(private readonly deps: Deps) {}

  // Registers tickets as waiting without deciding, so a caller with several tickets has them all
  // ranked before it asks for the first one. A ticket that keeps asking keeps its earliest wait
  // start: its own `waitingSince`, or its first ask since it last left the line.
  note(candidates: Candidate[]): void {
    const now = (this.deps.now ?? Date.now)();
    for (const candidate of candidates) {
      const starts = [now, this.waiting.get(candidate.issueId)?.waitingSince, candidate.waitingSince].filter((at): at is number => at !== undefined && Number.isFinite(at));
      this.waiting.set(candidate.issueId, { ...candidate, seenAt: now, waitingSince: Math.min(...starts) });
      this.projects.set(candidate.issueId, candidate.projectId);
    }
  }

  // An admitted ticket that will not start after all (handing it to Paseo failed). Paths that
  // cannot tell let the reservation run out instead.
  release(issueId: string): void {
    this.reserved.delete(issueId);
  }

  // `cap.limit` null: no limit; 0 admits nothing (a memory lease). Asking registers the ticket as waiting.
  async admit(candidate: Candidate, paseo: PaseoApi, cap: EffectiveLimit): Promise<Admission> {
    if (this.reserved.has(candidate.issueId)) return { ok: true };
    const away = (await this.deps.away?.()) ?? false;
    if (away && candidate.attended) {
      this.waiting.delete(candidate.issueId);
      return { ok: false, reason: AWAY_REASON };
    }
    this.note([candidate]);
    const now = (this.deps.now ?? Date.now)();
    const limit = cap.limit;
    if (limit === null) return this.reserve(candidate, now);
    const running = await this.refresh(paseo, now);
    const used = running.length + this.reserved.size;
    if (used >= limit) {
      return { ok: false, reason: cap.source === "ram" && cap.lease
        ? `Queued: RAM-limited, ${used} of ${limit} slots used (${cap.lease.reason}). It starts when memory frees up.`
        : `Queued: ${used} of ${limit} ticket agents are working. It starts when one finishes.` };
    }
    const load = new Map<string | null, number>();
    for (const issueId of running) {
      if (!this.projects.has(issueId)) this.projects.set(issueId, await this.deps.projectOf(issueId).catch(() => null));
      const projectId = this.projects.get(issueId) ?? null;
      load.set(projectId, (load.get(projectId) ?? 0) + 1);
    }
    for (const { projectId } of this.reserved.values()) load.set(projectId, (load.get(projectId) ?? 0) + 1);
    const line = [...this.waiting.values()].filter((item) => !(away && item.attended));
    const picked = rankWaiting(line, load, limit - used, away, now);
    if (picked.some((item) => item.issueId === candidate.issueId)) return this.reserve(candidate, now);
    const ahead = rankWaiting(line, load, line.length, away, now).findIndex((item) => item.issueId === candidate.issueId);
    return { ok: false, reason: `Queued: ${limit - used} free agent slot${limit - used === 1 ? "" : "s"}, ${ahead} ticket${ahead === 1 ? "" : "s"} ahead. It starts when its turn comes.` };
  }

  // Ticket agents working, admitted ones whose agent is not visible yet, and tickets waiting for a slot.
  async counts(paseo: PaseoApi): Promise<{ running: number; reserved: number; waiting: number }> {
    const running = await this.refresh(paseo, (this.deps.now ?? Date.now)());
    return { running: running.length, reserved: this.reserved.size, waiting: this.waiting.size };
  }

  // Tickets asked for within the last WAITING_MS and not admitted: the wait line as it stands.
  waitingIds(): string[] {
    const now = (this.deps.now ?? Date.now)();
    const admitted = new Set(this.admittedIds());
    return [...this.waiting.values()].filter((item) => now - item.seenAt <= WAITING_MS && !admitted.has(item.issueId)).map((item) => item.issueId);
  }

  // Tickets out of the line: admitted (a reservation not run out) or with a working agent, as last read.
  admittedIds(): string[] {
    const now = (this.deps.now ?? Date.now)();
    const reserved = [...this.reserved].filter(([, reservation]) => reservation.until >= now).map(([issueId]) => issueId);
    return [...new Set([...reserved, ...(this.runningCache?.ids ?? [])])];
  }

  // The working agents (read once per burst), with stale reservations and waiting tickets dropped.
  private async refresh(paseo: PaseoApi, now: number): Promise<string[]> {
    if (!this.runningCache || now - this.runningCache.at > RUNNING_CACHE_MS) this.runningCache = { at: now, ids: await this.deps.running(paseo) };
    const running = this.runningCache.ids;
    for (const [issueId, reservation] of this.reserved) if (reservation.until < now || running.includes(issueId)) this.reserved.delete(issueId);
    for (const [issueId, waiting] of this.waiting) if (now - waiting.seenAt > WAITING_MS || running.includes(issueId)) this.waiting.delete(issueId);
    return running;
  }

  private reserve(candidate: Candidate, now: number): Admission {
    this.waiting.delete(candidate.issueId);
    this.reserved.set(candidate.issueId, { projectId: candidate.projectId, until: now + RESERVED_MS });
    return { ok: true };
  }
}
