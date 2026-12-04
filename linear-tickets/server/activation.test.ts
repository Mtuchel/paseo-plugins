import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test, { type TestContext } from "node:test";
import { promisify } from "node:util";
import type { PaseoApi } from "@getpaseo/client";
import type { TicketDetail } from "../shared/contracts";
import { DEFAULT_AUTO_APPROVE } from "../shared/plan-risk";
import type { ActivationEnvelope, ActivationResume, ActivationRoute, RequestLike } from "./activation";
import { Credentials } from "./credentials";
import { LinearService } from "./linear";
import { PeerAppUser } from "./peer-identity";
import { ACTIVATION_HEADER, activationEnvelopeSchema, recoverActivationId } from "./activation";
import { activationEndpoints } from "./activation-endpoints";
import { ActivationIntake } from "./activation-intake";
import { DrainRouter, SEED_FILE } from "./drain";
import { Handover } from "./handover";
import { Launcher, type ResumeTarget } from "./launch";
import { PermissionReplies } from "./permission-replies";
import { SessionStore } from "./sessions";
import { isUntrusted, ResumeUnavailableError, TicketStarter } from "./starter";
import { RepairBusyError } from "./repair-exclusion";
import { DEFAULT_WORKTREE_SHARDS, DEFAULT_ACTIVATION, DEFAULT_BACKSTOP, DEFAULT_DISPATCH, DEFAULT_WRITEBACK, DEFAULT_WATCHDOG, DEFAULT_STEWARD, DEFAULT_DEPUTY, Settings, type ActivationSettings, type PluginSettings } from "./settings";
import { WATCHDOG_LABEL, WatchdogStore } from "./watchdog";

const exec = promisify(execFile);

const OWNER = "owner-1";
const ISSUE = "i1";
const SECRET = "sh4red-secret";
const PEER = "https://server087.tail5efd6b.ts.net:8444";
const MAC = "https://macbook-pro-von-mirko.tail5efd6b.ts.net:8444";
// Both hosts read the shared secret from here; the file path has its own test.
process.env.PASEO_ACTIVATION_SECRET = SECRET;

function settingsFor(activation: ActivationSettings = DEFAULT_ACTIVATION): PluginSettings {
  return {
    template: null, markInProgress: false, showClosed: false, lastProvider: null, launchPreferences: {}, projectMappings: {}, agentLinearAccess: false,
    dispatch: DEFAULT_DISPATCH, writeback: DEFAULT_WRITEBACK, watchdog: DEFAULT_WATCHDOG, steward: DEFAULT_STEWARD, autoApprove: DEFAULT_AUTO_APPROVE, cheapModels: {}, reviewPeers: [], activation, backstop: DEFAULT_BACKSTOP, deputy: DEFAULT_DEPUTY, worktreeShards: DEFAULT_WORKTREE_SHARDS,
  };
}

type FakeAgentSpec = {
  id: string;
  issueId: string;
  identifier?: string;
  status?: string;
  createdAt?: string;
  parent?: string;
  pending?: boolean;
  archived?: boolean;
};

type FakeAgent = {
  id: string;
  title: string;
  status: string;
  cwd: string;
  createdAt: string;
  updatedAt: string;
  provider: string;
  labels: Record<string, string>;
  pendingPermissions: unknown[];
};

function fakeAgent(spec: FakeAgentSpec): FakeAgent {
  return {
    id: spec.id,
    title: `${spec.identifier ?? spec.issueId}: work`,
    status: spec.status ?? "running",
    cwd: "/repo/wt",
    createdAt: spec.createdAt ?? "2026-01-01T00:00:00Z",
    updatedAt: spec.createdAt ?? "2026-01-01T00:00:00Z",
    provider: "omp",
    labels: { "linear.issueId": spec.issueId, "linear.identifier": spec.identifier ?? spec.issueId, ...(spec.parent ? { "paseo.parent-agent-id": spec.parent } : {}) },
    pendingPermissions: spec.pending ? [{}] : [],
  };
}

// The daemon fake as the routers read it, named for the helpers that thread it through.
type FakeDaemon = {
  paseo: PaseoApi;
  agents: FakeAgent[];
  sent: { agentId: string; message: string }[];
  answers: { agentId: string; requestId: string; response: unknown }[];
  archived: Set<string>;
};

// A daemon in memory: exactly what the routers read (agents.list / agents.ref).
function fakeDaemon(specs: FakeAgentSpec[]): FakeDaemon {
  const agents = specs.map(fakeAgent);
  const archived = new Set(specs.filter((spec) => spec.archived).map((spec) => spec.id));
  const sent: { agentId: string; message: string }[] = [];
  const answers: { agentId: string; requestId: string; response: unknown }[] = [];
  const listed = (filter?: { labels?: Record<string, string>; includeArchived?: boolean }) =>
    agents.filter((agent) => (!archived.has(agent.id) || filter?.includeArchived === true) && Object.entries(filter?.labels ?? {}).every(([key, value]) => agent.labels[key] === value));
  const paseo = {
    agents: {
      list: async (input?: { filter?: { labels?: Record<string, string>; includeArchived?: boolean } }) => ({
        entries: listed(input?.filter).map((agent) => ({ agent })),
        pageInfo: { hasMore: false, nextCursor: null },
      }),
      ref: (id: string) => ({
        refresh: async () => (agents.find((agent) => agent.id === id) ? { agent: agents.find((agent) => agent.id === id) } : null),
        send: async (message: string) => { sent.push({ agentId: id, message }); },
        archive: async () => { archived.add(id); },
        respondToPermission: async (input: { requestId: string; response: unknown }) => { answers.push({ agentId: id, ...input }); },
      }),
    },
  } as unknown as PaseoApi;
  return { paseo, agents, sent, answers, archived };
}

type PeerCall = { url: string; headers: Record<string, string>; body: unknown };
function fakeRequest(respond?: (url: string, body: unknown) => { ok: boolean; status: number; text?: string }) {
  const calls: PeerCall[] = [];
  const request: RequestLike = async (url, init) => {
    const body: unknown = init.body ? JSON.parse(init.body) : null;
    calls.push({ url, headers: init.headers, body });
    const answer = respond?.(url, body) ?? { ok: true, status: 202 };
    return { ok: answer.ok, status: answer.status, text: async () => answer.text ?? JSON.stringify({ ok: answer.ok }) };
  };
  return { request, calls };
}

async function withHome(t: TestContext): Promise<string> {
  const root = await mkdtemp(join(tmpdir(), "paseo-activation-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const home = join(root, "linear-tickets");
  await mkdir(home, { recursive: true });
  return home;
}

function drainFor(home: string, daemon: FakeDaemon, options: {
  request?: RequestLike;
  settings?: ActivationSettings;
  sessionFor?: (agentId: string) => Promise<{ closed?: boolean } | null>;
  ticketStates?: (issueIds: string[]) => Promise<Map<string, { statusType: string }>>;
  ghosts?: (agents: FakeAgent[]) => Promise<Set<string>>;
  resumeSnapshot?: (issueId: string) => Promise<ActivationResume | null>;
  now?: () => number;
} = {}) {
  return new DrainRouter({
    settings: { read: async () => settingsFor(options.settings ?? { mode: "remote", peer: PEER }) },
    paseo: () => daemon.paseo,
    sessionFor: options.sessionFor,
    ticketStates: options.ticketStates,
    now: options.now,
    request: options.request ?? fakeRequest().request,
    home, host: "mac", log: () => {},
    // The process check has its own tests; these fixtures' in-memory agents have no process.
    ghosts: (options.ghosts ?? (async () => new Set<string>())) as never,
    handover: options.resumeSnapshot ? { resumeSnapshot: options.resumeSnapshot } : undefined,
  });
}

test("seeding takes every root with a ticket (never a subagent, an archived one or a ghost), and never re-enrolls on reload", async (t) => {
  const home = await withHome(t);
  const daemon = fakeDaemon([
    { id: "a-run", issueId: "i1", status: "running" },
    { id: "a-wait", issueId: "i2", status: "idle", pending: true },
    { id: "a-idle", issueId: "i3", status: "idle" },
    { id: "a-sub", issueId: "i4", status: "running", parent: "a-run" },
    { id: "a-ghost", issueId: "i5", status: "running" },
    { id: "a-archived", issueId: "i6", status: "running", archived: true },
  ]);
  const drain = drainFor(home, daemon, { ghosts: async (agents) => new Set(agents.filter((agent) => agent.id === "a-ghost").map((agent) => agent.id)) });
  await drain.readyNow();
  const status = await drain.status();
  assert.deepEqual({ agents: status.agents, seedSource: status.seedSource, seedRejected: status.seedRejected }, { agents: 3, seedSource: "daemon", seedRejected: 0 }, "the working, owner-waiting and turn-ended roots were seeded");
  assert.equal(await drain.ownerFor("i5"), null, "an agent without a process owns nothing");
  assert.ok(await drain.ownerFor("i1"), "a working root owns its ticket");
  assert.ok(await drain.ownerFor("i2"), "a root waiting for the owner owns its ticket");
  assert.ok(await drain.ownerFor("i3"), "a root whose turn ended normally still owns its open ticket");
  assert.equal(await drain.ownerFor("i4"), null, "a subagent never owns a ticket");

  // A later root is never enrolled, even after a reload.
  daemon.agents.push(fakeAgent({ id: "a-new", issueId: "i7", status: "running" }));
  const reloaded = drainFor(home, daemon);
  await reloaded.readyNow();
  assert.equal((await reloaded.status()).agents, 3, "the persisted allowlist is not extended");
  assert.equal(await reloaded.ownerFor("i7"), null, "a later root is not grandfathered");
});

test("the owner's initializer seeds the exact roots: a working one stays local, the daemon's others are forwarded", async (t) => {
  const home = await withHome(t);
  const daemon = fakeDaemon([
    { id: "a-pinned", issueId: "i1", status: "running" },
    { id: "a-other", issueId: "i2", status: "running" },
  ]);
  await writeFile(join(home, "activation-allowlist-seed.json"), JSON.stringify({
    agents: [
      { agentId: "a-pinned", issueId: "i1", identifier: "TUC-1" },
      { agentId: "a-broken" },
    ],
  }));
  const { request, calls } = fakeRequest();
  const drain = drainFor(home, daemon, { request });
  await drain.readyNow();
  const status = await drain.status();
  assert.deepEqual({ agents: status.agents, seedSource: status.seedSource, seedRejected: status.seedRejected }, { agents: 1, seedSource: "file", seedRejected: 1 });
  assert.ok(await drain.ownerFor("i1"), "the pinned root owns its ticket");
  assert.equal(await drain.ownerFor("i2"), null, "the daemon's other root was not grandfathered");
  assert.deepEqual(await drain.take({ kind: "session", issueId: "i2", identifier: "TUC-2", sessionId: "s2" }), { peer: "server087" });
  assert.equal(calls.filter((call) => call.url === `${PEER}/activation`).length, 1);
});

test("an initializer that cannot be used seeds nothing and keeps every activation local, never the daemon list", async (t) => {
  const home = await withHome(t);
  const daemon = fakeDaemon([{ id: "a-other", issueId: "i2", status: "running" }]);
  await writeFile(join(home, "activation-allowlist-seed.json"), "{ not json");
  const { request, calls } = fakeRequest();
  const drain = drainFor(home, daemon, { request });
  const unusable = await drain.take({ kind: "session", issueId: "i2", identifier: "TUC-2", sessionId: "s2" });
  assert.ok(unusable && "held" in unusable, "the activation is held, not started or forwarded");
  assert.deepEqual(calls, [], "nothing was forwarded");
  const status = await drain.status();
  assert.deepEqual({ seededAt: status.seededAt, agents: status.agents }, { seededAt: null, agents: 0 });
  assert.equal(await drain.ownerFor("i2"), null);

  // An explicit empty list is a decision, not a mistake: it seeds an empty allowlist.
  await writeFile(join(home, "activation-allowlist-seed.json"), JSON.stringify({ agents: [] }));
  const empty = drainFor(home, daemon);
  await empty.readyNow();
  assert.equal((await empty.status()).seededAt !== null, true, "the empty initializer counts as seeded");
  assert.deepEqual(await empty.take({ kind: "session", issueId: "i2", identifier: "TUC-2", sessionId: "s3" }), { peer: "server087" });
});

test("a host whose daemon is not attached yet keeps activations local until it has seeded", async (t) => {
  const home = await withHome(t);
  const daemon = fakeDaemon([]);
  const { request, calls } = fakeRequest();
  let paseo: PaseoApi | null = null;
  const drain = new DrainRouter({ settings: { read: async () => settingsFor({ mode: "remote", peer: PEER }) }, paseo: () => paseo, request, home, host: "mac", log: () => {} });
  const held = await drain.take({ kind: "reply", issueId: "i9", identifier: "TUC-9", sessionId: "s1", text: "Retry." });
  assert.ok(held && "held" in held && /not read the agents|acknowledged/.test(held.held), "an unseeded host starts nothing remotely, forwards nothing, and says so");
  assert.equal(calls.length, 0, "nothing was sent before the handshake");
  paseo = daemon.paseo;
  assert.deepEqual(await drain.take({ kind: "reply", issueId: "i9", identifier: "TUC-9", sessionId: "s1", text: "Retry." }), { peer: "server087" });
  const forwarded = calls.filter((call) => call.url === `${PEER}/activation`);
  assert.ok(forwarded.length >= 1, "the activation was forwarded once the handshake was done");
  assert.equal(new Set(forwarded.map((call) => (call.body as ActivationEnvelope).id)).size, 1, "every attempt carried the same activation id");
});

test("ownership is retired for a finished ticket, an archived or failed root, or a closed thread, never for a turn that ended", async (t) => {
  const home = await withHome(t);
  const statuses: Record<string, string> = { i1: "started", i2: "completed", i3: "canceled", i4: "started", i5: "started", i7: "started" };
  const daemon = fakeDaemon([
    { id: "a-keep", issueId: "i1", status: "idle" },
    { id: "a-done", issueId: "i2", status: "idle" },
    { id: "a-canceled", issueId: "i3", status: "running" },
    { id: "a-error", issueId: "i4", status: "error" },
    { id: "a-archived", issueId: "i5", status: "running", archived: true },
    { id: "a-closed", issueId: "i6", status: "running" },
    { id: "a-stopped", issueId: "i7", status: "closed" },
  ]);
  const { request, calls } = fakeRequest();
  const drain = drainFor(home, daemon, {
    request,
    ticketStates: async (issueIds) => new Map(issueIds.filter((id) => statuses[id]).map((id) => [id, { statusType: statuses[id] }])),
    sessionFor: async (agentId) => (agentId === "a-closed" ? { closed: true } : null),
  });
  await drain.readyNow();
  assert.ok(await drain.ownerFor("i1"), "a root whose turn ended normally and whose ticket is open keeps it");
  assert.ok(await drain.ownerFor("i7"), "a root Paseo closed while it idled on an open ticket keeps it");
  assert.equal(await drain.ownerFor("i2"), null, "a finished ticket is retired");
  assert.equal(await drain.ownerFor("i3"), null, "a canceled ticket is retired");
  assert.equal(await drain.ownerFor("i4"), null, "a failed root is retired");
  assert.equal(await drain.ownerFor("i5"), null, "an archived root is retired");
  assert.equal(await drain.ownerFor("i6"), null, "a root whose thread was closed is retired");
  assert.deepEqual(await drain.take({ kind: "reply", issueId: "i2", identifier: "TUC-2", sessionId: "s2", text: "Anything left?" }), { peer: "server087" }, "new work for a finished ticket goes to the peer");
  assert.equal(calls.filter((call) => call.url === `${PEER}/activation`).length, 1);
});

test("kept tickets' states are read in one request per window, a finished one never again (TUC-3779)", async (t) => {
  const home = await withHome(t);
  const ids = Array.from({ length: 13 }, (_, i) => `i${i + 1}`);
  const statuses: Record<string, string> = Object.fromEntries(ids.map((id) => [id, "started"]));
  const requests: string[][] = [];
  const fail = { read: false };
  const clock = { now: Date.parse("2026-12-04T12:00:00Z") };
  const daemon = fakeDaemon(ids.map((issueId) => ({ id: `a-${issueId}`, issueId, status: "idle" as const })));
  const drain = drainFor(home, daemon, {
    now: () => clock.now,
    ticketStates: async (issueIds) => {
      requests.push([...issueIds].sort());
      if (fail.read) throw new Error("Linear unreachable");
      return new Map(issueIds.filter((id) => statuses[id]).map((id) => [id, { statusType: statuses[id] }]));
    },
  });
  await drain.readyNow();
  // An hour of one-minute claim sweeps, each also asking ownership of a few tickets.
  for (let minute = 0; minute < 60; minute++, clock.now += 60_000) {
    assert.equal((await drain.ownedTickets())!.size, 13);
    for (const id of ["i1", "i5", "i13"]) assert.ok(await drain.ownerFor(id));
  }
  assert.equal(requests.length, 12, "one request per 5-minute window");
  assert.ok(requests.every((batch) => batch.length === 13), "every kept ticket in it");
  statuses.i1 = "completed";
  delete statuses.i2;
  requests.length = 0;
  assert.equal(await drain.ownerFor("i1"), null, "a finished ticket is retired");
  assert.ok(await drain.ownerFor("i2"), "a ticket missing from the result keeps its agent");
  clock.now += 5 * 60_000;
  assert.equal((await drain.ownedTickets())!.size, 12);
  assert.deepEqual(requests.map((batch) => batch.includes("i1")), [true, false], "the finished state is never read again");
  fail.read = true;
  statuses.i3 = "canceled";
  clock.now += 5 * 60_000;
  assert.ok(await drain.ownerFor("i3"), "a failed read keeps every agent");
  fail.read = false;
  assert.equal(await drain.ownerFor("i3"), null, "and is retried on the next question");
  assert.equal(requests.length, 4);
});

test("overlapping sweeps and ownership questions share one state read in flight; its answer is final for all of them (TUC-3779)", async (t) => {
  const home = await withHome(t);
  const ids = ["i1", "i2", "i3"];
  const requests: string[][] = [];
  const clock = { now: Date.parse("2026-12-04T12:00:00Z") };
  // Executor form: the plugin's TypeScript lib predates Promise.withResolvers.
  let gate: { open: (states: Map<string, { statusType: string }>) => void } | null = null;
  // Holds each caller at its first thread lookup until all four callers wait, so they reach the state read together.
  let barrier: { calls: number; release: () => void; held: Promise<void> } | null = null;
  const daemon = fakeDaemon(ids.map((issueId) => ({ id: `a-${issueId}`, issueId, status: "idle" as const })));
  const drain = drainFor(home, daemon, {
    now: () => clock.now,
    sessionFor: async () => {
      if (barrier && ++barrier.calls === 4) barrier.release();
      if (barrier) await barrier.held;
      return null;
    },
    ticketStates: (issueIds) => {
      requests.push([...issueIds].sort());
      if (!gate) return Promise.resolve(new Map(issueIds.map((id) => [id, { statusType: "started" }])));
      return new Promise((resolve) => { gate!.open = resolve; });
    },
  });
  await drain.readyNow();
  assert.equal((await drain.ownedTickets())!.size, 3);
  requests.length = 0;

  // The window expires; a claim sweep and two ownership questions overlap while Linear is slow.
  clock.now += 5 * 60_000;
  gate = { open: () => assert.fail("no read started") };
  let release = () => {};
  barrier = { calls: 0, release: () => release(), held: new Promise<void>((resolve) => { release = resolve; }) };
  const pending = [drain.ownedTickets(), drain.ownerFor("i1"), drain.ownerFor("i2"), drain.ownedTickets()] as const;
  await barrier.held;
  barrier = null;
  // Released callers reach the read through microtasks only; one event-loop turn lets all of them arrive.
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(requests, [ids], "one read for all of them");
  gate.open(new Map([["i1", { statusType: "completed" }], ["i2", { statusType: "started" }]]));
  const [sweep, first, second, again] = await Promise.all(pending);
  assert.deepEqual([...sweep!].sort(), ["i2", "i3"], "the finished ticket is retired for every waiter");
  assert.equal(first, null);
  assert.ok(second);
  assert.deepEqual([...again!].sort(), ["i2", "i3"]);

  // The next window reads only the open tickets; the finished one stays finished.
  gate = null;
  clock.now += 5 * 60_000;
  assert.deepEqual([...(await drain.ownedTickets())!].sort(), ["i2", "i3"]);
  assert.deepEqual(requests.slice(1), [["i2", "i3"]]);
  assert.equal(await drain.ownerFor("i1"), null);
});

test("an allowlisted root whose thread was closed is retired and released from the claims", async (t) => {
  const home = await withHome(t);
  const daemon = fakeDaemon([{ id: "a-run", issueId: "i1", status: "running" }]);
  const { request, calls } = fakeRequest();
  const closed = new Set<string>();
  const drain = drainFor(home, daemon, { request, sessionFor: async (agentId) => (closed.has(agentId) ? { closed: true } : null) });
  await drain.readyNow();
  assert.ok(await drain.ownerFor("i1"));
  const registered = calls.filter((call) => call.url === `${PEER}/activation/claims`);
  assert.deepEqual((registered.at(-1)!.body as { claims: unknown[] }).claims, [{ issueId: "i1", identifier: "i1", agentId: "a-run" }]);

  closed.add("a-run");
  assert.equal(await drain.ownerFor("i1"), null, "a closed thread no longer owns its ticket");
  await drain.sweep();
  const released = calls.filter((call) => call.url === `${PEER}/activation/claims`);
  assert.deepEqual((released.at(-1)!.body as { claims: unknown[] }).claims, [], "the release is registered");
  assert.ok((released.at(-1)!.body as { revision: number }).revision > (released.at(-2)!.body as { revision: number }).revision, "a release bumps the revision");
});

test("a new session for a ticket nobody here owns is forwarded whole, and never started locally", async (t) => {
  const home = await withHome(t);
  const daemon = fakeDaemon([]);
  const { request, calls } = fakeRequest();
  const drain = drainFor(home, daemon, { request });
  assert.deepEqual(await drain.take({ kind: "session", issueId: "i9", identifier: "TUC-9", sessionId: "sess-9", text: "Please fix the login." }), { peer: "server087" });
  const forwarded = calls.find((call) => call.url === `${PEER}/activation`);
  assert.ok(forwarded, "the activation was POSTed to the peer");
  assert.equal(forwarded!.headers[ACTIVATION_HEADER], SECRET);
  const envelope = forwarded!.body as ActivationEnvelope;
  assert.deepEqual({ id: envelope.id, kind: envelope.kind, text: envelope.text, host: envelope.host }, { id: "session:sess-9", kind: "session", text: "Please fix the login.", host: "mac" });
});

test("an allowed root keeps its tickets local: no forward, not even while draining", async (t) => {
  const home = await withHome(t);
  const daemon = fakeDaemon([{ id: "a-run", issueId: "i1", status: "running" }]);
  const { request, calls } = fakeRequest();
  const draining = drainFor(home, daemon, { request });
  assert.equal(await draining.take({ kind: "reply", issueId: "i1", identifier: "TUC-1", sessionId: "s1", text: "How is it going?" }), null);
  assert.equal(calls.filter((call) => call.url === `${PEER}/activation`).length, 0, "nothing was sent for a ticket the allowlist still owns");
  const local = new DrainRouter({ settings: { read: async () => settingsFor() }, paseo: () => daemon.paseo, request, home, host: "mac", log: () => {} });
  assert.equal(await local.take({ kind: "session", issueId: "i1", identifier: "TUC-1", sessionId: "s2" }), null, "a host that is not draining routes locally");
});

test("an unreachable peer keeps the forward durable: reloaded and retried without a local start", async (t) => {
  const home = await withHome(t);
  const daemon = fakeDaemon([]);
  const down = fakeRequest(() => ({ ok: false, status: 502, text: JSON.stringify({ error: "peer is restarting" }) }));
  const first = drainFor(home, daemon, { request: down.request });
  // The peer never answered the handshake, so this host forwards nothing yet -- and starts
  // nothing: the prompt is queued durably instead.
  const heldDown = await first.take({ kind: "reply", issueId: "i9", identifier: "TUC-9", sessionId: "s1", activityId: "act-7", text: "Retry the deploy." });
  assert.ok(heldDown && "held" in heldDown, "an unacknowledged peer holds the activation, it does not forward it");
  const stored = JSON.parse(await readFile(join(home, "activation-outbox.json"), "utf8")) as { entries: Record<string, unknown> };
  assert.deepEqual(Object.keys(stored.entries), ["activity:act-7"], "the prompt is persisted before the answer");
  assert.equal((await first.status()).outbox, 1);

  const up = fakeRequest();
  const reloaded = drainFor(home, daemon, { request: up.request });
  await reloaded.sweep();
  const forwarded = up.calls.filter((call) => call.url === `${PEER}/activation`);
  assert.equal(forwarded.length, 1, "the reload retried the same activation once");
  assert.equal((forwarded[0].body as ActivationEnvelope).text, "Retry the deploy.");
  assert.equal((await reloaded.status()).outbox, 0, "the answer clears the outbox");
});

test("the intake starts an unclaimed activation through admission, with the original prompt as the lead", async (t) => {
  const home = await withHome(t);
  const daemon = fakeDaemon([]);
  const options: unknown[] = [];
  const intake = new ActivationIntake({
    settings: { read: async () => settingsFor() }, home, host: "server087", log: () => {},
    paseo: () => daemon.paseo,
    linear: () => ({ comment: async () => {}, addLabel: async () => {}, removeLabel: async () => {} }),
    launcher: () => ({ gate: () => ({ release: () => {} }) }),
    starter: () => ({
      admission: async () => ({ ok: true as const }),
      start: async (_issueId, _paseo, _settings, startOptions) => {
        options.push(startOptions);
        return { agentId: "agent-1", warnings: [], provider: "claude/opus", target: "App", resumed: false, untrusted: false, plan: null };
      },
    }),
  });
  await intake.applyClaims({ host: "mac", seed: "seed-1", revision: 1, claims: [] });
  const answer = await intake.accept({ id: "session:sess-9", kind: "session", issueId: "i9", identifier: "TUC-9", sessionId: "sess-9", text: "Please fix the login.", host: "mac", requestedAt: "2026-01-01T00:00:00Z" });
  assert.equal(answer.status, 202);
  await intake.idle();
  assert.equal((await intake.status()).done, 1, "the forwarded activation was processed");
  assert.deepEqual(options, [{ retryHint: "mac forwarded it again, or assign Paseo on the ticket here", lead: "Please fix the login." }]);
});

test("a forwarded ticket carries its watchdog history; the receiving host takes it over before the start and labels the watchdog's replacement", async (t) => {
  const home = await withHome(t);
  const now = Date.now();
  const source = new WatchdogStore(join(home, "source-watchdog.json"));
  const started = new Date(now - 60 * 60_000).toISOString();
  await source.update((file) => { file.tickets.i9 = { identifier: "TUC-9", starts: [started], cycle: null, exhausted: null }; });
  const { request, calls } = fakeRequest();
  const drain = new DrainRouter({
    settings: { read: async () => settingsFor({ mode: "remote", peer: PEER }) }, paseo: () => fakeDaemon([]).paseo, request, home, host: "mac", log: () => {},
    ghosts: async () => new Set<string>(),
    watchdog: { history: (issueId, at) => source.history(issueId, at), transferred: (issueId, identifier) => source.transferred(issueId, identifier) },
  });
  assert.deepEqual(await drain.take({ kind: "session", issueId: "i9", identifier: "TUC-9", sessionId: "sess-9", text: "Please fix the login." }), { peer: "server087" });
  const envelope = calls.find((call) => call.url === `${PEER}/activation`)!.body as ActivationEnvelope;
  assert.deepEqual(envelope.watchdog, { v: 1, starts: [started], exhaustedAt: null, cycle: null });
  assert.ok((await source.read()).tickets.i9.transferredAt, "the source stops recovering the ticket");

  const target = new WatchdogStore(join(home, "target-watchdog.json"));
  const options: { labels?: Record<string, string>; resume?: ActivationResume }[] = [];
  const order: string[] = [];
  const intake = new ActivationIntake({
    settings: { read: async () => settingsFor() }, home, host: "server087", log: () => {},
    paseo: () => fakeDaemon([]).paseo,
    linear: () => ({ comment: async () => {}, addLabel: async () => {}, removeLabel: async () => {} }),
    launcher: () => ({ gate: () => ({ release: () => {} }) }),
    watchdog: { adopt: async (...args) => { order.push("adopt"); return target.adopt(...args); } },
    starter: () => ({
      admission: async () => ({ ok: true as const }),
      start: async (_issueId, _paseo, _settings, startOptions) => {
        order.push("start");
        options.push(startOptions);
        return { agentId: "agent-1", warnings: [], provider: "omp/opus", target: "App", resumed: true, untrusted: false, plan: null };
      },
    }),
  });
  await intake.applyClaims({ host: "mac", seed: "seed-1", revision: 1, claims: [] });
  const marker = "cycle-1:succeed";
  const snapshot: ActivationResume = { branch: "mtuchel/tuc-9-fix", commit: "9".repeat(40), dirty: false, handover: "Continue the recorded work." };
  await intake.accept({ ...envelope, id: "watchdog:i9:cycle-1:succeed", kind: "recover", strictResume: true, resume: snapshot, watchdog: { v: 1, starts: [started], exhaustedAt: null, cycle: { id: "cycle-1", kind: "ghost", startedAt: started, marker } } });
  await intake.accept({ id: "session:sess-8", kind: "session", issueId: "i8", identifier: "TUC-8", sessionId: "sess-8", host: "mac", requestedAt: "2026-01-01T00:00:00Z" });
  await intake.idle();
  assert.deepEqual(order, ["adopt", "start", "adopt", "start"], "the history is saved before each start");
  const file = await target.read();
  assert.deepEqual(file.tickets.i9.starts, [started], "the budget is not reset by the transfer");
  assert.equal(file.tickets.i9.cycle?.successor?.marker, marker, "the forwarded replacement continues its cycle");
  assert.deepEqual(options[0].labels, { [WATCHDOG_LABEL]: marker });
  assert.deepEqual(options[0].resume, snapshot, "the replacement's recorded work travels with it");
  assert.ok(file.tickets.i8.quarantineUntil, "a ticket that came without history waits a day");
});

test("a claimed ticket defers to its owner host, and a replayed activation starts nothing", async (t) => {
  const home = await withHome(t);
  const daemon = fakeDaemon([]);
  let starts = 0;
  const { request, calls } = fakeRequest();
  const intake = new ActivationIntake({
    settings: { read: async () => settingsFor({ mode: "local", peer: MAC }) }, home, host: "server087", log: () => {}, request,
    paseo: () => daemon.paseo,
    linear: () => ({ comment: async () => {}, addLabel: async () => {}, removeLabel: async () => {} }),
    launcher: () => ({ gate: () => ({ release: () => {} }) }),
    starter: () => ({ admission: async () => ({ ok: true as const }), start: async () => { starts += 1; return { agentId: "agent-1", warnings: [], provider: "claude/opus", target: "App", resumed: false, untrusted: false, plan: null }; } }),
  });
  await intake.applyClaims({ host: "mac", seed: "seed-1", revision: 3, claims: [{ issueId: "i1", identifier: "TUC-1", agentId: "a-run" }] });
  const envelope = { id: "session:s1", kind: "session" as const, issueId: "i1", identifier: "TUC-1", sessionId: "s1", text: "Any news?", host: "mac", requestedAt: "2026-01-01T00:00:00Z" };
  const first = await intake.accept(envelope);
  assert.equal(first.status, 202);
  await intake.idle();
  assert.equal(starts, 0, "a claimed ticket starts nothing here");
  assert.deepEqual(calls.map((call) => call.url), [`${MAC}/activation/deliver`]);
  assert.deepEqual(calls[0].body, { issueId: "i1", text: "Any news?", receipt: "session:s1" });
  const replay = await intake.accept(envelope);
  assert.equal(JSON.parse(replay.body).duplicate, true);
  assert.equal(starts, 0);
});

test("a released claim lets the pending activation start once; an unreachable owner host is never treated as free", async (t) => {
  const home = await withHome(t);
  const daemon = fakeDaemon([]);
  let starts = 0;
  let now = Date.parse("2026-01-01T00:00:00Z");
  const down = fakeRequest(() => ({ ok: false, status: 502, text: JSON.stringify({ error: "Mac is asleep" }) }));
  const intake = new ActivationIntake({
    settings: { read: async () => settingsFor({ mode: "local", peer: MAC }) }, home, host: "server087", log: () => {}, now: () => now, request: down.request,
    paseo: () => daemon.paseo,
    linear: () => ({ comment: async () => {}, addLabel: async () => {}, removeLabel: async () => {} }),
    launcher: () => ({ gate: () => ({ release: () => {} }) }),
    starter: () => ({ admission: async () => ({ ok: true as const }), start: async () => { starts += 1; return { agentId: "agent-1", warnings: [], provider: "claude/opus", target: "App", resumed: false, untrusted: false, plan: null }; } }),
  });
  await intake.applyClaims({ host: "mac", seed: "seed-1", revision: 1, claims: [{ issueId: "i1", identifier: "TUC-1", agentId: "a-run" }] });
  const deferred = await intake.accept({ id: "reply:s1:pls", kind: "reply", issueId: "i1", identifier: "TUC-1", sessionId: "s1", text: "Please look again.", host: "mac", requestedAt: "2026-01-01T00:00:00Z" });
  assert.equal(deferred.status, 202);
  await intake.idle();
  assert.equal(JSON.parse(deferred.body).state, "pending", "the owner host being unreachable never frees the ticket");
  assert.equal(starts, 0);

  await intake.applyClaims({ host: "mac", seed: "seed-1", revision: 2, claims: [] });
  now += 10 * 60 * 1000;
  await intake.retry();
  assert.equal(starts, 1, "the release starts it exactly once");
  await intake.retry();
  assert.equal(starts, 1, "a finished activation is not started again");
});

test("a successor whose recorded branch cannot be continued is queued with its handoff, never replaced by a fresh branch", async (t) => {
  const home = await withHome(t);
  const daemon = fakeDaemon([]);
  let now = Date.parse("2026-01-01T00:00:00Z");
  const comments: string[] = [];
  const starts: { resumeOnly?: boolean }[] = [];
  const intake = new ActivationIntake({
    settings: { read: async () => settingsFor() }, home, host: "server087", log: () => {}, now: () => now,
    paseo: () => daemon.paseo,
    linear: () => ({ comment: async (_id: string, body: string) => { comments.push(body); }, addLabel: async () => {}, removeLabel: async () => {} }),
    launcher: () => ({ gate: () => ({ release: () => {} }) }),
    starter: () => ({
      admission: async () => ({ ok: true as const }),
      start: async (_issueId, _paseo, _settings, startOptions) => {
        starts.push(startOptions as never);
        throw new ResumeUnavailableError("Could not continue TUC-1 on mtuchel/tuc-1-fix: the branch does not exist here");
      },
    }),
  });
  await intake.applyClaims({ host: "mac", seed: "seed-1", revision: 1, claims: [] });
  const answer = await intake.accept({
    id: recoverActivationId("i1", "a-gone", "Fix the failing check."),
    kind: "recover", issueId: "i1", identifier: "TUC-1", text: "Fix the failing check.", strictResume: true,
    resume: { branch: "mtuchel/tuc-1-fix", commit: "1".repeat(40), dirty: false, handover: "https://github.com/o/r/pull/7" },
    host: "mac", requestedAt: "2026-01-01T00:00:00Z",
  });
  assert.equal(answer.status, 202);
  await intake.idle();
  assert.equal((await intake.status()).handoffs, 1, "the successor waits as a handoff");
  assert.equal(starts.length, 1);
  assert.equal(starts[0].resumeOnly, true, "a strict successor never starts fresh");
  assert.equal(comments.length, 1, "the queued handoff is reported once");
  assert.match(comments[0], /queued the work/);
  assert.match(comments[0], /mtuchel\/tuc-1-fix/);
  assert.match(comments[0], /pull\/7/);

  now += 60 * 60 * 1000;
  await intake.retry();
  assert.equal(comments.length, 1, "the report is not repeated on every retry");
});

test("admission keeps an activation pending with its prompt, and the retry starts it once", async (t) => {
  const home = await withHome(t);
  const daemon = fakeDaemon([]);
  let ok = false;
  let now = Date.parse("2026-01-01T00:00:00Z");
  const leads: (string | undefined)[] = [];
  const intake = new ActivationIntake({
    settings: { read: async () => settingsFor() }, home, host: "server087", log: () => {}, now: () => now,
    paseo: () => daemon.paseo,
    linear: () => ({ comment: async () => {}, addLabel: async () => {}, removeLabel: async () => {} }),
    launcher: () => ({ gate: () => ({ release: () => {} }) }),
    starter: () => ({
      admission: async () => (ok ? { ok: true as const } : { ok: false as const, reason: "Queued: 1 of 1 ticket agents are working." }),
      start: async (_issueId, _paseo, _settings, startOptions) => { leads.push((startOptions as { lead?: string }).lead); return { agentId: "agent-1", warnings: [], provider: "claude/opus", target: "App", resumed: false, untrusted: false, plan: null }; },
    }),
  });
  await intake.applyClaims({ host: "mac", seed: "seed-1", revision: 1, claims: [] });
  const queued = await intake.accept({ id: "session:s7", kind: "session", issueId: "i7", identifier: "TUC-7", sessionId: "s7", text: "Do the thing.", host: "mac", requestedAt: "2026-01-01T00:00:00Z" });
  assert.equal(JSON.parse(queued.body).state, "pending");
  assert.deepEqual(leads, []);
  ok = true;
  now += 60 * 60 * 1000;
  await intake.retry();
  assert.deepEqual(leads, ["Do the thing."], "the prompt survives the wait");
});

test("a live root on the receiving host takes the message instead of a second start", async (t) => {
  const home = await withHome(t);
  const daemon = fakeDaemon([{ id: "legacy", issueId: "i1", status: "running" }]);
  let starts = 0;
  const intake = new ActivationIntake({
    settings: { read: async () => settingsFor() }, home, host: "server087", log: () => {},
    paseo: () => daemon.paseo,
    linear: () => ({ comment: async () => {}, addLabel: async () => {}, removeLabel: async () => {} }),
    launcher: () => ({ gate: () => ({ release: () => {} }) }),
    starter: () => ({ admission: async () => ({ ok: true as const }), start: async () => { starts += 1; return { agentId: "agent-1", warnings: [], provider: "claude/opus", target: "App", resumed: false, untrusted: false, plan: null }; } }),
  });
  await intake.applyClaims({ host: "mac", seed: "seed-1", revision: 1, claims: [] });
  const answer = await intake.accept({ id: "reply:s1:hello", kind: "reply", issueId: "i1", identifier: "TUC-1", sessionId: "s1", text: "Any update?", host: "mac", requestedAt: "2026-01-01T00:00:00Z" });
  assert.equal(answer.status, 202);
  await intake.idle();
  assert.equal(starts, 0);
  assert.deepEqual(daemon.sent, [{ agentId: "legacy", message: "Any update?" }]);
});

// TUC-1258 AC-5: an activation's message goes through the plugin's one checked answer path like
// every other Linear text. The sender's stable id (the forwarded envelope's id, the delivery
// POST's receipt) is its ref there; an activation names no author, so the text keeps the owner's
// precedence but is never recorded as the owner's answer.
test("a forwarded message reaches the agent once through the shared ledger, unattributed", async (t) => {
  const home = await withHome(t);
  const daemon = fakeDaemon([{ id: "legacy", issueId: "i1", status: "running" }]);
  const effects = { owner: 0, corrections: 0 };
  const replies = new PermissionReplies({ directory: home, daemon: async () => null });
  replies.recordEffects({
    ownerAnswered: async () => { effects.owner += 1; },
    correctLate: async () => { effects.corrections += 1; return { delivered: false, reply: "" }; },
    needsYou: async () => {},
  });
  const intake = new ActivationIntake({
    settings: { read: async () => settingsFor() }, home, host: "server087", log: () => {},
    paseo: () => daemon.paseo,
    linear: () => null, starter: () => null, launcher: () => null,
    replies,
  });

  // The delivery route of a host the activation was forwarded to: the POST's receipt is the ref.
  assert.deepEqual(await intake.deliverLocal("i1", "Any news?", "session:s2"), { ok: true });
  // The queue of that host: the forwarded envelope's id is.
  assert.equal((await intake.accept({ id: "reply:s1:hello", kind: "reply", issueId: "i1", identifier: "TUC-1", sessionId: "s1", text: "Any update?", host: "mac", requestedAt: "2026-01-01T00:00:00Z" })).status, 202);
  await intake.idle();

  assert.deepEqual(daemon.sent, [
    { agentId: "legacy", message: "Any news?" },
    { agentId: "legacy", message: "Any update?" },
  ]);
  assert.deepEqual([effects.owner, effects.corrections, daemon.answers], [0, 0, []], "an activation names no author: nothing here counts as the owner's answer");
});

// TUC-1258 AC-5: a forwarding host without a receipt (an older one) is still covered: the same
// ticket and text are the same delivery, another text is a new one.
test("without a receipt the same ticket and text reach the agent once", async (t) => {
  const home = await withHome(t);
  const daemon = fakeDaemon([{ id: "legacy", issueId: "i1", status: "running" }]);
  const replies = new PermissionReplies({ directory: home, daemon: async () => null });
  const intake = new ActivationIntake({
    settings: { read: async () => settingsFor() }, home, host: "server087", log: () => {},
    paseo: () => daemon.paseo,
    linear: () => null, starter: () => null, launcher: () => null,
    replies,
  });
  assert.deepEqual(await intake.deliverLocal("i1", "Any news?"), { ok: true });
  assert.deepEqual(await intake.deliverLocal("i1", "Any news?"), { ok: true });
  assert.deepEqual(daemon.sent, [{ agentId: "legacy", message: "Any news?" }], "the repeated text is answered from the shared record, not sent again");
  assert.deepEqual(await intake.deliverLocal("i1", "Another thing?"), { ok: true });
  assert.deepEqual(daemon.sent.map((entry) => entry.message), ["Any news?", "Another thing?"]);
});

// TUC-1258 AC-5/AC-19: the retry of a queued activation whose own answer was lost is answered from
// the checked path's record. It sends nothing again, and it cannot land on the question the agent
// asks in the meantime.
test("a queued activation whose answer was lost is retried without a second send, and never answers a newer question", async (t) => {
  const home = await withHome(t);
  const daemon = fakeDaemon([{ id: "legacy", issueId: "i1", status: "running" }]);
  const replies = new PermissionReplies({ directory: home, daemon: async () => null });
  let now = Date.parse("2026-01-01T00:00:00Z");
  let lost = true;
  const intake = new ActivationIntake({
    settings: { read: async () => settingsFor() }, home, host: "server087", log: () => {}, now: () => now,
    paseo: () => daemon.paseo,
    linear: () => null, starter: () => null, launcher: () => null,
    replies,
    deliver: async (paseo, agentId, text, origin, given) => {
      const result = await given.deliver(paseo, agentId, text, origin);
      // The message went out; the answer to this activation was lost (a crash between the send and
      // the queue's record). The sweep retries the same envelope.
      if (lost) { lost = false; throw new Error("the answer to this delivery was lost"); }
      return result;
    },
  });
  assert.equal((await intake.accept({ id: "reply:s1:hello", kind: "reply", issueId: "i1", identifier: "TUC-1", sessionId: "s1", text: "Any update?", host: "mac", requestedAt: "2026-01-01T00:00:00Z" })).status, 202);
  await intake.idle();
  assert.deepEqual(daemon.sent, [{ agentId: "legacy", message: "Any update?" }], "the message went out once");
  assert.equal((await intake.status()).pending, 1, "the lost answer kept the activation queued");

  // The agent can now be waiting for a newer question; the retry must not answer it.
  daemon.agents[0].pendingPermissions = [{ id: "q2", kind: "question", title: "Which one?", description: "A or B?", options: [{ label: "A" }, { label: "B" }] }];
  now += 60 * 60 * 1000;
  await intake.retry();
  assert.deepEqual(daemon.sent, [{ agentId: "legacy", message: "Any update?" }], "the retry sent nothing again");
  assert.deepEqual(daemon.answers, [], "the retry answered no question, the newer one included");
  const status = await intake.status();
  assert.deepEqual({ pending: status.pending, done: status.done }, { pending: 0, done: 1 }, "the retry settled the delivered activation");
});

// TUC-1258 AC-5/AC-13: a delivery Paseo refuses is reported to the sender, is never submitted
// again (the same receipt reports the same outcome), leaves no receipt behind, and keeps the
// activation queued instead of reaching the agent with anything later.
test("a refused delivery is reported, never submitted twice, and leaves the activation queued", async (t) => {
  const home = await withHome(t);
  const daemon = fakeDaemon([{ id: "legacy", issueId: "i1", status: "running" }]);
  daemon.agents[0].pendingPermissions = [{ id: "q1", provider: "omp", name: "ask", kind: "question", title: "Test runner", input: { questions: [{ header: "Runner", question: "Which runner?", options: [{ label: "node:test" }, { label: "vitest" }] }] } }];
  const submitted: string[] = [];
  const replies = new PermissionReplies({ directory: home, daemon: async () => ({ respondToPermissionAndWait: async (_agentId: string, requestId: string) => { submitted.push(requestId); throw new Error(`No pending permission request with id '${requestId}'`); } }) });
  const intake = new ActivationIntake({
    settings: { read: async () => settingsFor() }, home, host: "server087", log: () => {},
    paseo: () => daemon.paseo,
    linear: () => null, starter: () => null, launcher: () => null,
    replies,
  });
  const first = await intake.deliverLocal("i1", "Use node:test.", "session:s2");
  assert.equal(first.ok, false, "the daemon's refusal is reported to the sender");
  assert.deepEqual(await intake.deliverLocal("i1", "Use node:test.", "session:s2"), first, "the same receipt reports the same outcome");
  assert.deepEqual(submitted, ["q1"], "one submission, never a retry");
  assert.deepEqual(daemon.answers, [], "a host with a checked connection does not fall back to the untagged response");

  assert.equal((await intake.accept({ id: "reply:s1:hello", kind: "reply", issueId: "i1", identifier: "TUC-1", sessionId: "s1", text: "Any update?", host: "mac", requestedAt: "2026-01-01T00:00:00Z" })).status, 202);
  await intake.idle();
  assert.equal(submitted.length, 2, "the queued activation tried once, and only once");
  const pending = JSON.parse(await readFile(join(home, "activation-pending.json"), "utf8")) as { entries: Record<string, { state: string }> };
  assert.equal(pending.entries["reply:s1:hello"].state, "pending", "a refused message keeps the activation queued");
  const claims = JSON.parse(await readFile(join(home, "activation-claims.json"), "utf8").catch(() => "{\"receipts\":{}}")) as { receipts?: Record<string, string> };
  assert.deepEqual(claims.receipts ?? {}, {}, "a refused delivery leaves no receipt");
});

// TUC-1258 AC-5 (owner-approved addition): the draining host delivers a peer's message for a
// ticket its own allowlisted agent still owns through the same shared ledger, so a receipt that
// could not be written is covered by the record: the agent gets the message once, and what the
// host keeps (its allowlist) is not touched by a delivery.
test("the draining host's delivery survives a lost receipt through the shared ledger, without changing what it keeps", async (t) => {
  const home = await withHome(t);
  await writeFile(join(home, SEED_FILE), JSON.stringify({ agents: [{ agentId: "legacy", issueId: "i1", identifier: "TUC-1" }] }));
  const daemon = fakeDaemon([{ id: "legacy", issueId: "i1", status: "running" }]);
  const { request } = fakeRequest();
  const replies = new PermissionReplies({ directory: home, daemon: async () => null });
  const drain = new DrainRouter({
    settings: { read: async () => settingsFor({ mode: "remote", peer: PEER }) }, paseo: () => daemon.paseo, request, home, host: "mac", log: () => {},
    ghosts: async () => new Set<string>(),
    replies,
  });
  await drain.readyNow();
  const allowlistPath = join(home, "activation-allowlist.json");
  const before = JSON.parse(await readFile(allowlistPath, "utf8")) as { seed: string; seedSource: string; agents: Record<string, { issueId: string; identifier: string }> };
  assert.deepEqual(before.agents, { legacy: { issueId: "i1", identifier: "TUC-1" } });

  // The message goes out, the receipt cannot be written -- the crash window the peer's retry covers.
  await rm(allowlistPath);
  await mkdir(allowlistPath, { recursive: true });
  await assert.rejects(drain.deliver("i1", "Any news?", "session:s2"));
  await rm(allowlistPath, { recursive: true });

  assert.deepEqual(await drain.deliver("i1", "Any news?", "session:s2"), { ok: true }, "the retry is answered from the shared record");
  assert.deepEqual(daemon.sent, [{ agentId: "legacy", message: "Any news?" }], "the agent got the message exactly once");
  const after = JSON.parse(await readFile(allowlistPath, "utf8")) as { seed: string; seedSource: string; agents: Record<string, { issueId: string; identifier: string }>; receipts?: Record<string, string> };
  assert.deepEqual(after.agents, before.agents, "a delivery does not change the agents this host keeps");
  assert.deepEqual([after.seed, after.seedSource], [before.seed, before.seedSource]);
  assert.deepEqual(Object.keys(after.receipts ?? {}), ["session:s2"]);
});

test("the intake defers this host's own new session for a claimed ticket, and never consults the peer for the rest", async (t) => {
  const home = await withHome(t);
  const daemon = fakeDaemon([]);
  const { request, calls } = fakeRequest();
  const intake = new ActivationIntake({
    settings: { read: async () => settingsFor({ mode: "local", peer: MAC }) }, home, host: "server087", log: () => {}, request,
    paseo: () => daemon.paseo,
    linear: () => ({ comment: async () => {}, addLabel: async () => {}, removeLabel: async () => {} }),
    launcher: () => ({ gate: () => ({ release: () => {} }) }),
    starter: () => ({ admission: async () => ({ ok: true as const }), start: async () => { throw new Error("must not start"); } }),
  });
  await intake.applyClaims({ host: "mac", seed: "seed-1", revision: 1, claims: [{ issueId: "i1", identifier: "TUC-1", agentId: "a-run" }] });
  assert.deepEqual(await intake.take({ kind: "session", issueId: "i1", identifier: "TUC-1", sessionId: "s-new", text: "Over here too." }), { peer: "mac" });
  await intake.idle();
  assert.deepEqual(calls.map((call) => call.url), [`${MAC}/activation/deliver`]);
  assert.equal(await intake.take({ kind: "session", issueId: "i2", identifier: "TUC-2", sessionId: "s-2" }), null, "unclaimed tickets never contact the draining host");
});

test("the activation routes require the shared secret; a draining host refuses them", async (t) => {
  const home = await withHome(t);
  const daemon = fakeDaemon([]);
  const idleDrain = { deliver: async () => ({ ok: false, reason: "no owner" }), status: async () => ({ mode: "local" as const, peer: null, host: "server087", seededAt: null, seedSource: null, seedRejected: 0, agents: 0, claims: 0, revision: 0, ackedRevision: 0, outbox: 0 }) };
  const route: ActivationRoute = activationEndpoints({
    settings: { read: async () => settingsFor() },
    secret: async () => SECRET,
    intake: new ActivationIntake({
      settings: { read: async () => settingsFor() }, home, host: "server087", log: () => {},
      paseo: () => daemon.paseo,
      linear: () => ({ comment: async () => {}, addLabel: async () => {}, removeLabel: async () => {} }),
      launcher: () => ({ gate: () => ({ release: () => {} }) }),
      starter: () => ({ admission: async () => ({ ok: true as const }), start: async () => ({ agentId: "agent-1", warnings: [], provider: "p/opus", target: "App", resumed: false, untrusted: false, plan: null }) }),
    }),
    drain: idleDrain,
  });
  const call = (headers: Record<string, string>) => route({ method: "POST", path: "/activation", headers, body: "{}" });
  assert.equal((await call({}))!.status, 401);
  assert.equal((await call({ [ACTIVATION_HEADER]: "wrong" }))!.status, 401);
  assert.equal((await call({ [ACTIVATION_HEADER]: SECRET }))!.status, 400, "a malformed activation is refused, not started");
  assert.equal((await route({ method: "GET", path: "/activation/health", headers: { [ACTIVATION_HEADER]: SECRET }, body: "" }))!.status, 200);
  assert.equal(await route({ method: "GET", path: "/api/inbox", headers: { [ACTIVATION_HEADER]: SECRET }, body: "" }), null, "other review routes are not touched");

  const draining: ActivationRoute = activationEndpoints({
    settings: { read: async () => settingsFor({ mode: "remote", peer: PEER }) },
    secret: async () => SECRET,
    intake: new ActivationIntake({ settings: { read: async () => settingsFor({ mode: "remote", peer: PEER }) }, home, host: "mac", log: () => {}, paseo: () => daemon.paseo, linear: () => null, launcher: () => null, starter: () => null }),
    drain: { deliver: async () => ({ ok: false, reason: "no owner" }), status: async () => ({ mode: "remote" as const, peer: PEER, host: "mac", seededAt: "2026-01-01T00:00:00Z", seedSource: "daemon" as const, seedRejected: 0, agents: 1, claims: 1, revision: 1, ackedRevision: 1, outbox: 0 }) },
  });
  assert.equal((await draining({ method: "POST", path: "/activation", headers: { [ACTIVATION_HEADER]: SECRET }, body: "{}" }))!.status, 409);
  assert.equal((await draining({ method: "POST", path: "/activation/claims", headers: { [ACTIVATION_HEADER]: SECRET }, body: "{}" }))!.status, 409);
  const health = JSON.parse((await draining({ method: "GET", path: "/activation/health", headers: { [ACTIVATION_HEADER]: SECRET }, body: "" }))!.body) as { drain: { seedSource: string } };
  assert.equal(health.drain.seedSource, "daemon");
});

// The two hosts each install their own Paseo app ("Paseo" on the laptop, "Paseo Server" on the
// server), so the tickets the peer's agents file carry the peer's app as creator.
test("tickets the peer host's Paseo app wrote are trusted like this host's own, once the peer said who its app is", async (t) => {
  const home = await withHome(t);
  const daemon = fakeDaemon([]);
  const idleDrain = { deliver: async () => ({ ok: false, reason: "no owner" }), status: async () => ({ mode: "local" as const, peer: null, host: "mac", seededAt: null, seedSource: null, seedRejected: 0, agents: 0, claims: 0, revision: 0, ackedRevision: 0, outbox: 0 }) };
  const peerRoute = activationEndpoints({
    settings: { read: async () => settingsFor({ mode: "remote", peer: PEER }) },
    secret: async () => SECRET,
    intake: new ActivationIntake({ settings: { read: async () => settingsFor({ mode: "remote", peer: PEER }) }, home, host: "mac", log: () => {}, paseo: () => daemon.paseo, linear: () => null, launcher: () => null, starter: () => null }),
    drain: idleDrain,
    appUserId: async () => "peer-app",
  });
  let reachable = true;
  const asked: string[] = [];
  const request: RequestLike = async (url, init) => {
    asked.push(url);
    if (!reachable) throw new Error("connect ECONNREFUSED");
    const answer = await peerRoute({ method: init.method, path: new URL(url).pathname, headers: init.headers, body: init.body ?? "" });
    return { ok: answer!.status < 300, status: answer!.status, text: async () => answer!.body };
  };
  let now = Date.parse("2026-10-09T00:00:00Z");
  const settings = { read: async () => settingsFor({ mode: "local", peer: MAC }) };
  const logs: string[] = [];
  const peer = new PeerAppUser({ settings, home, secret: async () => SECRET, request, now: () => now, log: (line) => logs.push(line) });
  const linear = new LinearService(new Credentials("/unused", "key"), async () => ({}), { query: () => Promise.reject(new Error("unused")), mutate: () => Promise.reject(new Error("unused")), viewer: async () => ({ id: "own-app", name: "Paseo Server" }) });
  linear.peerAppUser = () => peer.id();

  const ids = await linear.trustedAppIds();
  assert.deepEqual(ids, ["own-app", "peer-app"]);
  assert.deepEqual(asked, [`${MAC}/activation/health`]);
  assert.equal(isUntrusted({ creatorId: "peer-app", labels: [] }, OWNER, ids), false);
  assert.equal(isUntrusted({ creatorId: "peer-app", labels: [{ name: "feedback" }] }, OWNER, ids), true, "the feedback intake stays untrusted whoever filed it");
  assert.equal(isUntrusted({ creatorId: "someone", labels: [] }, OWNER, ids), true);

  // A restart while the peer is down keeps the id it gave; a refresh that fails keeps it too.
  reachable = false;
  const restarted = new PeerAppUser({ settings, home, secret: async () => SECRET, request, now: () => now, log: (line) => logs.push(line) });
  assert.equal(await restarted.id(), "peer-app");
  assert.equal(asked.length, 1, "a fresh id needs no question");
  now += 7 * 60 * 60 * 1000;
  assert.equal(await restarted.id(), "peer-app");
  assert.equal(asked.length, 2);
  assert.equal(logs.length, 1);

  // Another peer is another app: the old answer no longer counts.
  const moved = new PeerAppUser({ settings: { read: async () => settingsFor({ mode: "local", peer: "https://other.tail5efd6b.ts.net:8444" }) }, home, secret: async () => SECRET, request, now: () => now, log: () => {} });
  assert.equal(await moved.id(), null);
});

test("a peer that never answered widens nothing, and is asked again only after ten minutes", async (t) => {
  const home = await withHome(t);
  const asked: string[] = [];
  const request: RequestLike = async (url) => { asked.push(url); throw new Error("connect ECONNREFUSED"); };
  let now = Date.parse("2026-10-09T00:00:00Z");
  const peer = new PeerAppUser({ settings: { read: async () => settingsFor({ mode: "local", peer: MAC }) }, home, secret: async () => SECRET, request, now: () => now, log: () => {} });
  const linear = new LinearService(new Credentials("/unused", "key"), async () => ({}), { query: () => Promise.reject(new Error("unused")), mutate: () => Promise.reject(new Error("unused")), viewer: async () => ({ id: "own-app", name: "Paseo Server" }) });
  linear.peerAppUser = () => peer.id();
  assert.deepEqual(await linear.trustedAppIds(), ["own-app"]);
  assert.equal(isUntrusted({ creatorId: "peer-app", labels: [] }, OWNER, await linear.trustedAppIds()), true);
  assert.equal(asked.length, 1);
  now += 10 * 60 * 1000;
  await peer.id();
  assert.equal(asked.length, 2);
  const alone = new PeerAppUser({ settings: { read: async () => settingsFor() }, home, secret: async () => SECRET, request, now: () => now, log: () => {} });
  assert.equal(await alone.id(), null);
  assert.equal(asked.length, 2, "a host without a peer asks nobody");
});

test("claims snapshots apply only a newer revision and a re-seed replaces the set", async (t) => {
  const home = await withHome(t);
  const daemon = fakeDaemon([]);
  const intake = new ActivationIntake({
    settings: { read: async () => settingsFor() }, home, host: "server087", log: () => {},
    paseo: () => daemon.paseo, linear: () => null, launcher: () => null, starter: () => null,
  });
  await intake.applyClaims({ host: "mac", seed: "seed-1", revision: 5, claims: [{ issueId: "i1", identifier: "TUC-1", agentId: "a1" }] });
  assert.ok(await intake.claimFor("i1"));
  await intake.applyClaims({ host: "mac", seed: "seed-1", revision: 4, claims: [] });
  assert.ok(await intake.claimFor("i1"), "a stale revision never prunes a claim");
  await intake.applyClaims({ host: "mac", seed: "seed-2", revision: 1, claims: [{ issueId: "i2", identifier: "TUC-2", agentId: "a2" }] });
  assert.equal(await intake.claimFor("i1"), null, "seeding again replaces the set");
  assert.ok(await intake.claimFor("i2"));
});

test("the session store names the ticket of a known agent, newest thread first", async (t) => {
  const home = await withHome(t);
  const store = new SessionStore(join(home, "sessions.json"));
  await store.put({ sessionId: "s-old", agentId: "a1", issueId: ISSUE, identifier: "TUC-1", createdAt: "2026-01-01T00:00:00Z", handled: [], review: null, offer: null });
  await store.put({ sessionId: "s-new", agentId: "a1", issueId: "i2", identifier: "TUC-2", createdAt: "2026-02-01T00:00:00Z", handled: [], review: null, offer: null });
  assert.deepEqual(await store.agentTicket("a1"), { issueId: "i2", identifier: "TUC-2" });
  assert.equal(await store.agentTicket("nobody"), null);
});

test("the launcher refuses a blocked start and lets an unblocked one through", async () => {
  const launcher = new Launcher(
    { detail: async () => { throw new Error("Linear was reached, so the guard passed"); }, markInProgress: async () => ({ changed: false }), finishedBlockers: async () => [] },
    undefined, undefined, undefined, undefined, undefined, undefined,
    async (issueId: string) => (issueId === "i1" ? "This host forwards new Linear work to server087." : null),
  );
  const input = { id: "i1", projectId: "p1", baseBranch: "refs/heads/main", provider: "claude/opus", instructions: "", markInProgress: false, requestId: "8a1f2c3d-0000-4000-8000-000000000001" };
  const daemon = fakeDaemon([]);
  (daemon.paseo as unknown as { projects: unknown }).projects = {
    list: async () => ({ projects: [{ projectId: "p1", projectRootPath: process.cwd(), projectKind: "git", projectCustomName: null, projectDisplayName: "App" }] }),
  };
  await assert.rejects(launcher.start(input, daemon.paseo), /forwards new Linear work to server087/);
  await assert.rejects(launcher.start({ ...input, id: "i2" }, daemon.paseo), /the guard passed/);
});

test("the secret never lands in settings.json and the patch stores it host-locally", async (t) => {
  const root = await mkdtemp(join(tmpdir(), "paseo-activation-settings-"));
  const previous = process.env.PASEO_HOME;
  process.env.PASEO_HOME = root;
  t.after(async () => {
    if (previous === undefined) delete process.env.PASEO_HOME;
    else process.env.PASEO_HOME = previous;
    await rm(root, { recursive: true, force: true });
  });
  const settings = new Settings();
  const saved = await settings.patch({ activation: { mode: "remote", peer: PEER, secret: SECRET } });
  assert.deepEqual(saved.activation, { mode: "remote", peer: PEER });
  const file = JSON.parse(await readFile(join(root, "linear-tickets", "settings.json"), "utf8")) as { activation?: unknown };
  assert.deepEqual(file.activation, { mode: "remote", peer: PEER }, "the file holds the routing, not the secret");
  const cleared = await settings.patch({ activation: { secret: null } });
  assert.deepEqual(cleared.activation, { mode: "remote", peer: PEER });
  await assert.rejects(readFile(join(root, "linear-tickets", "activation-secret"), "utf8"));
});

test("an ordinary host starts without a drain handshake, but a configured peer gates new work", async (t) => {
  const home = await withHome(t);
  let peer: string | null = null;
  const intake = new ActivationIntake({
    settings: { read: async () => settingsFor({ mode: "local", peer }) },
    home, paseo: () => null, linear: () => null, starter: () => null, launcher: () => null, log: () => {},
  });
  const activation = { kind: "session" as const, issueId: ISSUE, identifier: "TUC-1", sessionId: "new" };
  assert.equal(await intake.take(activation), null);
  peer = MAC;
  assert.match((await intake.take(activation) as { held: string }).held, /has not registered/);
});

test("a queued activation never crosses during a sweep before claims are acknowledged", async (t) => {
  const home = await withHome(t);
  const daemon = fakeDaemon([{ id: "working", issueId: ISSUE }]);
  let acknowledge = false;
  const { request, calls } = fakeRequest((url) => url.endsWith("/activation/claims") && !acknowledge
    ? { ok: false, status: 503, text: "offline" }
    : { ok: true, status: 202 });
  const drain = drainFor(home, daemon, { request });
  const activation = { kind: "session" as const, issueId: "another", identifier: "TUC-2", sessionId: "s2" };
  assert.ok("held" in (await drain.take(activation))!);
  await drain.sweep();
  assert.equal((await drain.status()).outbox, 1);
  assert.deepEqual(calls.filter((call) => call.url.endsWith("/activation")), []);
  acknowledge = true;
  await drain.sweep();
  assert.equal((await drain.status()).outbox, 0);
  assert.equal(calls.filter((call) => call.url.endsWith("/activation")).length, 1);
});

test("activations queued before this host started draining go on to the peer under their own id; a plan parked here waits for its decision", async (t) => {
  const home = await withHome(t);
  const daemon = fakeDaemon([]);
  let activation: ActivationSettings = { mode: "local", peer: MAC };
  let now = Date.parse("2026-01-01T00:00:00Z");
  const { request, calls } = fakeRequest();
  const drain = drainFor(home, daemon, { request });
  const parked = new Set(["i8"]);
  let starts = 0;
  const intake = new ActivationIntake({
    settings: { read: async () => settingsFor(activation) }, home, host: "server087", log: () => {}, now: () => now,
    paseo: () => daemon.paseo,
    linear: () => ({ comment: async () => {}, addLabel: async () => {}, removeLabel: async () => {} }),
    launcher: () => ({ gate: () => ({ release: () => {} }) }),
    starter: () => ({
      admission: async () => ({ ok: false as const, reason: "Waiting for TUC-1." }),
      start: async () => { starts += 1; return { agentId: "agent-1", warnings: [], provider: "claude/opus", target: "App", resumed: false, untrusted: false, plan: null }; },
    }),
    forward: (envelope) => drain.forward(envelope),
    parked: { has: async (issueId) => parked.has(issueId) },
  });
  await intake.applyClaims({ host: "mac", seed: "seed-1", revision: 1, claims: [] });
  for (const n of [7, 8]) await intake.accept({ id: `session:s${n}`, kind: "session", issueId: `i${n}`, identifier: `TUC-${n}`, sessionId: `s${n}`, text: `Do thing ${n}.`, host: "mac", requestedAt: "2026-01-01T00:00:00Z" });
  await intake.idle();
  assert.equal((await intake.status()).pending, 2, "both wait for admission while this host is a destination");

  activation = { mode: "remote", peer: PEER };
  now += 60 * 60 * 1000;
  await intake.retry();
  const forwarded = () => calls.filter((call) => call.url === `${PEER}/activation`).map((call) => call.body as ActivationEnvelope);
  assert.deepEqual(forwarded().map((envelope) => [envelope.id, envelope.text, envelope.host]), [["session:s7", "Do thing 7.", "mac"]], "the queued activation travels as it arrived");
  assert.deepEqual([(await intake.status()).pending, (await intake.status()).done], [1, 1], "the parked ticket stays here");

  parked.delete("i8");
  now += 60 * 60 * 1000;
  await intake.retry();
  now += 60 * 60 * 1000;
  await intake.retry();
  assert.deepEqual(forwarded().map((envelope) => envelope.id), ["session:s7", "session:s8"], "each goes on once the plan is decided, and only once");
  assert.equal((await intake.status()).pending, 0);
  assert.equal(starts, 0, "a draining host starts none of them");
});


// The receiving host of the resume tests: the real TicketStarter imports the envelope's resume
// against a real repository (the branch and commit checks are real git), while a launcher records
// the resume it was handed instead of starting an agent.
const RESUME_SETTINGS: PluginSettings = {
  ...settingsFor(),
  lastProvider: "claude",
  launchPreferences: { claude: { model: "claude/opus", modeId: "default" } },
  projectMappings: { "project:lp-1": { projectId: "p1", label: "App", baseBranch: "refs/heads/dev" } },
};

function resumeDestination(home: string, repo: string, failure: { error?: Error } = {}): { intake: ActivationIntake; resumes: (ResumeTarget | undefined)[]; comments: string[]; failure: { error?: Error } } {
  const daemon = fakeDaemon([]);
  Object.assign(daemon.paseo, { projects: { list: async () => ({ projects: [{ projectId: "p1", projectKind: "git", projectRootPath: repo, projectDisplayName: "repo" }] }) } });
  const resumes: (ResumeTarget | undefined)[] = [];
  const comments: string[] = [];
  const linear = {
    detail: async () => ({
      issue: { id: ISSUE, identifier: "TUC-1", title: "Fix the sign-in flow", url: "https://linear.app/i/i1", branchName: "mtuchel/tuc-1-fix", project: "App", team: "Engineering", labels: [] },
      teamId: "t1", projectId: "lp-1", context: "{}", warnings: [], relations: { related: [] },
    } as unknown as TicketDetail),
    issueState: async () => ({ id: ISSUE, identifier: "TUC-1", projectId: "lp-1", creatorId: OWNER, blockedBy: [], status: "Todo", statusId: "todo", statusType: "unstarted", teamId: "t1", labels: [], attachmentUrls: [], priority: 0, createdAt: "2026-01-01T00:00:00Z", unblocks: 0 }),
    issueCore: async () => ({ id: ISSUE, identifier: "TUC-1", projectId: "lp-1", creatorId: OWNER, status: "Todo", statusId: "todo", statusType: "unstarted", teamId: "t1", labels: [], attachmentUrls: [] }),
    viewerId: async () => OWNER,
    trustedAppIds: async () => ["app-1"],
    issueDocument: async () => null,
  };
  const starter = new TicketStarter({
    linear: linear as never,
    launcher: { start: async (_input: unknown, _paseo: unknown, launchOptions: { resume?: ResumeTarget }) => { resumes.push(launchOptions.resume); if (failure.error) throw failure.error; return { agentId: "agent-1", warnings: [] }; } } as never,
    // A record of this host's own, which a forwarded resume must never silently fall back to.
    handover: { resumeTarget: async () => ({ branch: "local-old-work", worktreePath: null, handover: "This host's own record." }) } as never,
    branches: async () => ({ branches: [{ id: "refs/heads/mtuchel/tuc-1-fix", label: "mtuchel/tuc-1-fix" }], defaultBranch: null }),
  });
  const intake = new ActivationIntake({
    settings: { read: async () => RESUME_SETTINGS }, home, host: "server087", log: () => {},
    paseo: () => daemon.paseo,
    linear: () => ({ comment: async (_issue: string, body: string) => { comments.push(body); }, addLabel: async () => {}, removeLabel: async () => {} }),
    launcher: () => ({ gate: () => ({ release: () => {} }) }),
    starter: () => starter,
  });
  return { intake, resumes, comments, failure };
}

// The actual failure, end to end with real git on both sides: the source host has the record and
// the worktree, the receiving host has neither -- and the resume still continues exactly the
// recorded commit (dirty source work holds instead of starting on a fresh branch).
test("a source-only handover resume starts on the receiving host at the exact recorded commit, and dirty work holds", async (t) => {
  const home = await withHome(t);
  const source = await mkdtemp(join(tmpdir(), "paseo-resume-source-"));
  const destination = await mkdtemp(join(tmpdir(), "paseo-resume-destination-"));
  t.after(() => rm(source, { recursive: true, force: true }));
  t.after(() => rm(destination, { recursive: true, force: true }));
  const git = async (cwd: string, args: string[]) => (await exec("git", ["-C", cwd, ...args], { maxBuffer: 1_000_000 })).stdout.trim();
  await git(source, ["init", "--quiet"]);
  await git(source, ["config", "user.email", "test@example.com"]);
  await git(source, ["config", "user.name", "Test"]);
  await writeFile(join(source, "work.txt"), "the fix\n");
  await git(source, ["add", "work.txt"]);
  await git(source, ["commit", "--quiet", "-m", "fix"]);
  await git(source, ["checkout", "--quiet", "-b", "mtuchel/tuc-1-fix"]);
  const head = await git(source, ["rev-parse", "HEAD"]);

  // The source keeps the ticket's record; the worktree is read with real git.
  const handover = new Handover({ upsertComment: async () => "c1", comment: async () => {}, upsertAttachment: async () => {}, removeAttachments: async () => {} } as never, join(home, "handover-records"));
  await handover.update({ id: ISSUE, identifier: "TUC-1" }, { id: "agent-1", title: "TUC-1: Fix sign-in", cwd: source }, { summary: "Rebased on main and pushed the fix." });

  const { request, calls } = fakeRequest();
  const drain = drainFor(home, fakeDaemon([]), { request, resumeSnapshot: (issueId) => handover.resumeSnapshot(issueId) });
  const cycle = { v: 1, starts: ["2026-01-01T00:00:00.000Z"], exhaustedAt: null, cycle: { id: "cycle-1", kind: "ghost", startedAt: "2026-01-01T00:00:00.000Z", marker: "cycle-1:succeed" } };
  assert.deepEqual(await drain.take({ kind: "recover", issueId: ISSUE, identifier: "TUC-1", id: "watchdog:i1:cycle-1:succeed", text: "The previous agent stopped making progress.", strictResume: true, watchdog: cycle }), { peer: "server087" });
  const envelope = activationEnvelopeSchema.parse(calls.find((call) => call.url === `${PEER}/activation`)!.body);
  assert.equal(envelope.strictResume, true);
  assert.deepEqual({ branch: envelope.resume?.branch, commit: envelope.resume?.commit, dirty: envelope.resume?.dirty }, { branch: "mtuchel/tuc-1-fix", commit: head, dirty: false });
  assert.match(envelope.resume?.handover ?? "", /continuing work on Linear ticket TUC-1/);
  assert.ok(!JSON.stringify(envelope).includes(source), "the source worktree path never travels");

  // The receiving host: a clone that has the branch at exactly that commit, and no record of the ticket.
  await exec("git", ["clone", "--quiet", "--shared", source, destination]);
  await git(destination, ["update-ref", "refs/heads/mtuchel/tuc-1-fix", head]);
  const dest = resumeDestination(home, destination);

  assert.equal((await dest.intake.accept(envelope)).status, 202);
  await dest.intake.idle();
  assert.equal(dest.resumes.length, 1, "the source-only snapshot starts exactly one agent");
  assert.deepEqual(dest.resumes[0], { branch: "mtuchel/tuc-1-fix", worktreePath: null, handover: envelope.resume!.handover }, "it continues the recorded branch, never the source's worktree");
  assert.equal((await dest.intake.status()).done, 1);
  assert.deepEqual(dest.comments, [], "nothing waits as a handoff");
  // A retry of the same envelope starts nothing again.
  assert.equal((await dest.intake.accept(envelope)).status, 202);
  await dest.intake.idle();
  assert.equal(dest.resumes.length, 1);

  // The same resume with uncommitted work on the source side is a queued handoff, never a fresh start.
  await writeFile(join(source, "work.txt"), "uncommitted\n");
  const cycle2 = { ...cycle, cycle: { ...cycle.cycle, id: "cycle-2", marker: "cycle-2:succeed" } };
  assert.deepEqual(await drain.take({ kind: "recover", issueId: ISSUE, identifier: "TUC-1", id: "watchdog:i1:cycle-2:succeed", text: "The previous agent stopped making progress again.", strictResume: true, watchdog: cycle2 }), { peer: "server087" });
  const dirty = calls.filter((call) => call.url === `${PEER}/activation`).map((call) => activationEnvelopeSchema.parse(call.body)).filter((sent) => sent.id === "watchdog:i1:cycle-2:succeed").at(-1)!;
  assert.equal(dirty.resume?.dirty, true);
  assert.equal((await dest.intake.accept(dirty)).status, 202);
  await dest.intake.idle();
  assert.equal(dest.resumes.length, 1, "dirty work is never continued as if it were pushed");
  assert.equal((await dest.intake.status()).handoffs, 1);
  assert.match(dest.comments.join("\n"), /uncommitted changes/);
  assert.match(dest.comments.join("\n"), /mtuchel\/tuc-1-fix/, "the ticket says which branch must be made available");

  // A strict resume that arrives without any snapshot is held: this host's own record for the
  // ticket is different work and is never silently continued in its place.
  const bare = activationEnvelopeSchema.parse({ id: "watchdog:i1:cycle-3:succeed", kind: "recover", issueId: ISSUE, identifier: "TUC-1", text: "The previous agent stopped making progress a third time.", strictResume: true, host: "mac", requestedAt: "2026-01-01T00:00:00Z" });
  assert.equal((await dest.intake.accept(bare)).status, 202);
  await dest.intake.idle();
  assert.equal(dest.resumes.length, 1, "without a snapshot nothing resumes, this host's own record included");
  assert.equal((await dest.intake.status()).handoffs, 2, "it waits as a queued handoff for the sending host's snapshot");
  assert.match(dest.comments.at(-1) ?? "", /did not carry the recorded branch, its exact commit and the dirty state/);
  assert.match(dest.comments.at(-1) ?? "", /The sending host must forward the recorded branch's exact commit and dirty state/, "the way to fix it is named");
});

// A destination whose launcher is refused by the repair's reservation: the recorded resume is
// attempted once, the envelope stays pending, and its own retry starts it after the repair.
test("a resume refused while a repair holds the ticket stays pending and starts on its retry, not as a handoff", async (t) => {
  const home = await withHome(t);
  const repo = await mkdtemp(join(tmpdir(), "paseo-repair-resume-"));
  t.after(() => rm(repo, { recursive: true, force: true }));
  const git = async (...args: string[]) => (await exec("git", ["-C", repo, ...args], { maxBuffer: 1_000_000 })).stdout.trim();
  await git("init", "--quiet");
  await git("config", "user.email", "test@example.com");
  await git("config", "user.name", "Test");
  await writeFile(join(repo, "work.txt"), "the fix\n");
  await git("add", "work.txt");
  await git("commit", "--quiet", "-m", "fix");
  await git("checkout", "--quiet", "-b", "mtuchel/tuc-1-fix");
  const head = await git("rev-parse", "HEAD");
  const dest = resumeDestination(home, repo, { error: new RepairBusyError() });
  const resume: ActivationResume = { branch: "mtuchel/tuc-1-fix", commit: head, dirty: false, handover: "Continue the recorded work." };
  const envelope = activationEnvelopeSchema.parse({ id: "watchdog:i1:cycle-1:succeed", kind: "recover", issueId: ISSUE, identifier: "TUC-1", text: "The previous agent stopped making progress.", strictResume: true, resume, watchdog: { v: 1 }, host: "mac", requestedAt: "2026-01-01T00:00:00Z" });

  assert.equal((await dest.intake.accept(envelope)).status, 202);
  await dest.intake.idle();
  const waiting = await dest.intake.status();
  assert.deepEqual({ pending: waiting.pending, handoffs: waiting.handoffs }, { pending: 1, handoffs: 0 }, "kept for its retry pass, never queued for the owner");
  assert.deepEqual(dest.resumes, [{ branch: "mtuchel/tuc-1-fix", worktreePath: null, handover: resume.handover }], "the recorded resume was tried once, no fresh start");
  assert.deepEqual(dest.comments, [], "no handoff note");

  const file = JSON.parse(await readFile(join(home, "activation-pending.json"), "utf8")) as { entries: Record<string, { retryAt: string }> };
  for (const entry of Object.values(file.entries)) entry.retryAt = "";
  await writeFile(join(home, "activation-pending.json"), JSON.stringify(file));
  // A fresh intake reads the due record: the same envelope goes through its retry pass, which
  // now finds no repair holding the ticket.
  const restarted = resumeDestination(home, repo);
  await restarted.intake.retry();
  await restarted.intake.idle();
  assert.equal(restarted.resumes.length, 1, "the retry continues the recorded branch, once");
  assert.deepEqual(restarted.resumes[0], { branch: "mtuchel/tuc-1-fix", worktreePath: null, handover: resume.handover });
  assert.equal((await restarted.intake.status()).done, 1);
  assert.deepEqual(restarted.comments, [], "still nothing waits as a handoff");
});

// A queued strict resume whose snapshot did not travel when it was first forwarded (the six
// watchdog envelopes): the same action re-sent with the snapshot fills the stored envelope in
// place and runs under the original identity, exactly once.
test("a queued strict resume is enriched by the same action re-sent with its snapshot, and starts exactly once", async (t) => {
  const home = await withHome(t);
  const daemon = fakeDaemon([]);
  const attempts: { resumeOnly?: boolean; resume?: ActivationResume }[] = [];
  const comments: string[] = [];
  let ready = false;
  const intake = new ActivationIntake({
    settings: { read: async () => settingsFor() }, home, host: "server087", log: () => {},
    paseo: () => daemon.paseo,
    linear: () => ({ comment: async (_issue: string, body: string) => { comments.push(body); }, addLabel: async () => {}, removeLabel: async () => {} }),
    launcher: () => ({ gate: () => ({ release: () => {} }) }),
    starter: () => ({
      admission: async () => ({ ok: true as const }),
      start: async (_issueId: string, _paseo: unknown, _settings: unknown, startOptions: { resumeOnly?: boolean; resume?: ActivationResume }) => {
        attempts.push(startOptions);
        if (!ready) throw new ResumeUnavailableError("TUC-1 has no recorded branch to continue on.");
        return { agentId: "agent-1", warnings: [], provider: "claude/opus", target: "App", resumed: true, untrusted: false, plan: null };
      },
    }),
  });
  await intake.applyClaims({ host: "mac", seed: "seed-1", revision: 1, claims: [] });
  const envelope: ActivationEnvelope = {
    id: "watchdog:i1:cycle-1:succeed", kind: "recover", issueId: ISSUE, identifier: "TUC-1", text: "The previous agent stopped making progress.", strictResume: true,
    watchdog: { v: 1, starts: [], exhaustedAt: null, cycle: { id: "cycle-1", kind: "ghost", startedAt: "2026-01-01T00:00:00.000Z", marker: "cycle-1:succeed" } },
    host: "mac", requestedAt: "2026-01-01T00:00:00Z",
  };
  assert.equal((await intake.accept(envelope)).status, 202);
  await intake.idle();
  assert.equal((await intake.status()).handoffs, 1, "without a snapshot the resume is a queued handoff");
  assert.equal(attempts.length, 0, "nothing started, not even an attempt");

  ready = true;
  const snapshot: ActivationResume = { branch: "mtuchel/tuc-1-fix", commit: "1".repeat(40), dirty: false, handover: "Continue the recorded work." };
  const enriched = await intake.accept({ ...envelope, resume: snapshot });
  assert.deepEqual(JSON.parse(enriched.body), { ok: true, id: envelope.id, state: "handoff", duplicate: true, enriched: true });
  await intake.idle();
  assert.equal(attempts.length, 1, "the enriched retry runs under the original identity");
  assert.equal(attempts[0].resumeOnly, true);
  assert.deepEqual(attempts[0].resume, snapshot);
  assert.equal((await intake.status()).done, 1);
  assert.equal(comments.length, 1, "the queued-handoff note is posted once, before the enrichment");

  // A sender retrying the enriched action starts nothing again.
  const again = await intake.accept({ ...envelope, resume: snapshot });
  assert.deepEqual(JSON.parse(again.body), { ok: true, id: envelope.id, state: "done", duplicate: true });
  await intake.idle();
  assert.equal(attempts.length, 1);
});

// The enrichment's safeguards: only the queued action's own snapshot is accepted, a stored
// snapshot is never replaced, and a finished activation is never reopened.
test("enrichment never rewrites a stored resume, a changed action or a finished activation", async (t) => {
  const home = await withHome(t);
  const daemon = fakeDaemon([]);
  let attempts = 0;
  const intake = new ActivationIntake({
    settings: { read: async () => settingsFor() }, home, host: "server087", log: () => {},
    paseo: () => daemon.paseo,
    linear: () => ({ comment: async () => {}, addLabel: async () => {}, removeLabel: async () => {} }),
    launcher: () => ({ gate: () => ({ release: () => {} }) }),
    starter: () => ({
      admission: async () => ({ ok: true as const }),
      start: async (_issueId: string, _paseo: unknown, _settings: unknown, startOptions: { resume?: ActivationResume }) => {
        attempts += 1;
        if (!startOptions.resume) throw new ResumeUnavailableError("TUC-1 has no recorded branch to continue on.");
        return { agentId: "agent-1", warnings: [], provider: "claude/opus", target: "App", resumed: true, untrusted: false, plan: null };
      },
    }),
  });
  await intake.applyClaims({ host: "mac", seed: "seed-1", revision: 1, claims: [] });
  const base: ActivationEnvelope = { id: "watchdog:i1:cycle-1:succeed", kind: "recover", issueId: ISSUE, identifier: "TUC-1", text: "The previous agent stopped making progress.", strictResume: true, watchdog: { v: 1 }, host: "mac", requestedAt: "2026-01-01T00:00:00Z" };
  // The pending file is the intake's own record; JSON.parse's any is narrowed here for the test's reads.
  const pending = async () => {
    const file = JSON.parse(await readFile(join(home, "activation-pending.json"), "utf8")) as { entries: Record<string, { state: string; envelope: ActivationEnvelope }> };
    return file.entries[base.id];
  };
  const enrichedFlag = (body: string): unknown => JSON.parse(body).enriched;

  await intake.accept(base);
  await intake.idle();
  assert.equal(attempts, 0);
  assert.equal((await pending()).state, "handoff");

  // A re-send whose text or watchdog differs is a different action: it never rewrites this one.
  assert.equal(enrichedFlag((await intake.accept({ ...base, text: "A different demand.", resume: { branch: "b", commit: "2".repeat(40), dirty: false, handover: null } })).body), undefined);
  assert.equal(enrichedFlag((await intake.accept({ ...base, watchdog: { v: 1, other: true }, resume: { branch: "b", commit: "2".repeat(40), dirty: false, handover: null } })).body), undefined);
  await intake.idle();
  assert.equal(attempts, 0, "a different action does not re-run the queued one");
  assert.equal((await pending()).envelope.text, base.text, "the stored action keeps its text");
  assert.deepEqual((await pending()).envelope.watchdog, base.watchdog, "and its watchdog history");

  // A resume without a branch points the work nowhere: not a snapshot.
  assert.equal(enrichedFlag((await intake.accept({ ...base, resume: { branch: null, handover: "Somewhere." } })).body), undefined);
  assert.equal((await pending()).envelope.resume, undefined);

  // The queued action's own snapshot is accepted and starts it; after that a late re-send cannot
  // start a second agent, whatever it carries.
  const snapshot: ActivationResume = { branch: "mtuchel/tuc-1-fix", commit: "1".repeat(40), dirty: false, handover: "Continue." };
  assert.deepEqual(JSON.parse((await intake.accept({ ...base, resume: snapshot })).body), { ok: true, id: base.id, state: "handoff", duplicate: true, enriched: true });
  await intake.idle();
  assert.equal(attempts, 1, "the enriched queued action runs once");
  assert.equal((await pending()).state, "done");
  assert.deepEqual((await pending()).envelope.resume, snapshot, "the stored envelope keeps the accepted snapshot");
  assert.deepEqual(JSON.parse((await intake.accept({ ...base, resume: { ...snapshot, branch: "somewhere-else" } })).body), { ok: true, id: base.id, state: "done", duplicate: true });
  await intake.idle();
  assert.equal(attempts, 1, "a finished activation is never enriched or restarted");
});

// Strict resumes require complete evidence. Reject partial enrichment without losing the
// original snapshot-less action's ability to accept a later complete resend.
test("strict resumes hold incomplete evidence and reject partial enrichment", async (t) => {
  const home = await withHome(t);
  const daemon = fakeDaemon([]);
  const attempts: { resume?: ActivationResume }[] = [];
  const comments: string[] = [];
  const intake = new ActivationIntake({
    settings: { read: async () => settingsFor() }, home, host: "server087", log: () => {},
    paseo: () => daemon.paseo,
    linear: () => ({ comment: async (_issue: string, body: string) => { comments.push(body); }, addLabel: async () => {}, removeLabel: async () => {} }),
    launcher: () => ({ gate: () => ({ release: () => {} }) }),
    starter: () => ({
      admission: async () => ({ ok: true as const }),
      start: async (_issueId: string, _paseo: unknown, _settings: unknown, startOptions: { resume?: ActivationResume }) => {
        attempts.push(startOptions);
        if (startOptions.resume?.dirty) throw new ResumeUnavailableError("The agent on the other host still had uncommitted changes on mtuchel/tuc-1-fix; they cannot move between hosts automatically.");
        return { agentId: "agent-1", warnings: [], provider: "claude/opus", target: "App", resumed: true, untrusted: false, plan: null };
      },
    }),
  });
  await intake.applyClaims({ host: "mac", seed: "seed-1", revision: 1, claims: [] });
  const base: ActivationEnvelope = { id: "watchdog:i1:cycle-1:succeed", kind: "recover", issueId: ISSUE, identifier: "TUC-1", text: "The previous agent stopped making progress.", strictResume: true, watchdog: { v: 1 }, host: "mac", requestedAt: "2026-01-01T00:00:00Z" };
  const entry = async (id: string) => {
    const file = JSON.parse(await readFile(join(home, "activation-pending.json"), "utf8")) as { entries: Record<string, { state: string; envelope: ActivationEnvelope }> };
    return file.entries[id];
  };
  const enrichedFlag = (body: string): unknown => JSON.parse(body).enriched;
  const branch = "mtuchel/tuc-1-fix";

  // The incident's shape: a strict resume with no snapshot at all is held.
  await intake.accept(base);
  await intake.idle();
  assert.equal((await entry(base.id)).state, "handoff");
  assert.equal(attempts.length, 0);

  // A partial snapshot is preserved but cannot authorize a launch.
  const partial = "watchdog:i1:cycle-2:succeed";
  await intake.accept({ ...base, id: partial, text: "A partial forward.", resume: { branch, handover: "Partial." } });
  await intake.idle();
  assert.equal((await entry(partial)).state, "handoff");
  assert.deepEqual((await entry(partial)).envelope.resume, { branch, handover: "Partial." });
  assert.equal(attempts.length, 0, "a partial snapshot never launches");
  assert.match(comments.join("\n"), /did not carry the recorded branch, its exact commit and the dirty state/);
  assert.match(comments.join("\n"), /The sending host must forward the recorded branch's exact commit and dirty state/, "the remedy is at the sending host, not a push here");

  // Partial re-sends change nothing, so the entry stays repairable by a later complete one.
  for (const resume of [
    { branch, handover: null },
    { branch, commit: "abc123", dirty: false, handover: null },
    { branch, commit: "1".repeat(40), handover: null },
    { branch: null, commit: "1".repeat(40), dirty: false, handover: null },
  ]) {
    assert.equal(enrichedFlag((await intake.accept({ ...base, resume })).body), undefined);
  }
  await intake.idle();
  assert.equal(attempts.length, 0, "no partial snapshot is used");
  assert.equal((await entry(base.id)).state, "handoff");
  assert.equal((await entry(base.id)).envelope.resume, undefined, "and none is stored");

  // The recorded branch with its exact commit and known dirty state: complete evidence. Dirty work
  // is evidence too -- the entry is repaired and the launch is attempted, where the starter keeps
  // it queued rather than continuing uncommitted work.
  const complete: ActivationResume = { branch, commit: "1".repeat(40), dirty: true, handover: "Continue." };
  assert.deepEqual(JSON.parse((await intake.accept({ ...base, resume: complete })).body), { ok: true, id: base.id, state: "handoff", duplicate: true, enriched: true });
  await intake.idle();
  assert.equal(attempts.length, 1, "complete evidence is used, dirty or not");
  assert.deepEqual(attempts[0].resume, complete);
  assert.equal((await entry(base.id)).state, "handoff", "dirty work stays queued");
  assert.deepEqual((await entry(base.id)).envelope.resume, complete, "the accepted evidence is kept");
});

// A snapshot that is already stored is never replaced, whatever a later re-send carries: the entry
// an older host left with a partial snapshot stays held, and a later snapshot -- even for another
// branch -- never takes it over.
test("a stored snapshot is never replaced by a complete re-send, partial or not", async (t) => {
  const home = await withHome(t);
  const daemon = fakeDaemon([]);
  let attempts = 0;
  const base: ActivationEnvelope = { id: "watchdog:i1:cycle-1:succeed", kind: "recover", issueId: ISSUE, identifier: "TUC-1", text: "The previous agent stopped making progress.", strictResume: true, watchdog: { v: 1 }, host: "mac", requestedAt: "2026-01-01T00:00:00Z" };
  const starter = () => ({
    admission: async () => ({ ok: true as const }),
    start: async () => { attempts += 1; return { agentId: "agent-1", warnings: [], provider: "claude/opus", target: "App", resumed: true, untrusted: false, plan: null }; },
  });
  const deps = {
    settings: { read: async () => settingsFor() }, home, host: "server087", log: () => {},
    paseo: () => daemon.paseo,
    linear: () => ({ comment: async () => {}, addLabel: async () => {}, removeLabel: async () => {} }),
    launcher: () => ({ gate: () => ({ release: () => {} }) }),
    starter,
  };
  const first = new ActivationIntake(deps);
  await first.applyClaims({ host: "mac", seed: "seed-1", revision: 1, claims: [] });
  await first.accept(base);
  await first.idle();

  // The durable record an older host could have left: the same action, holding a partial snapshot.
  const stored = { branch: "mtuchel/tuc-1-fix", handover: "Partial from an older host." };
  const file = JSON.parse(await readFile(join(home, "activation-pending.json"), "utf8")) as { entries: Record<string, { envelope: ActivationEnvelope }> };
  file.entries[base.id].envelope.resume = stored;
  await writeFile(join(home, "activation-pending.json"), JSON.stringify(file));

  const intake = new ActivationIntake(deps);
  const enrichedFlag = (body: string): unknown => JSON.parse(body).enriched;
  for (const resume of [
    { branch: stored.branch, handover: null },
    { branch: stored.branch, commit: "1".repeat(40), dirty: false, handover: null },
    { branch: "somewhere-else", commit: "1".repeat(40), dirty: false, handover: null },
  ]) {
    assert.equal(enrichedFlag((await intake.accept({ ...base, resume })).body), undefined, "a stored snapshot is never replaced");
  }
  await intake.idle();
  assert.equal(attempts, 0, "a partial stored snapshot never launches");
  const record = (await intake.status()).handoffs;
  assert.equal(record, 1, "the entry stays held");
  const after = JSON.parse(await readFile(join(home, "activation-pending.json"), "utf8")) as { entries: Record<string, { state: string; envelope: ActivationEnvelope }> };
  assert.equal(after.entries[base.id].state, "handoff");
  assert.deepEqual(after.entries[base.id].envelope.resume, stored, "and keeps exactly the snapshot it had");
  assert.equal(after.entries[base.id].envelope.text, base.text, "the original action is untouched");
});

// A sweep captures its list before it processes earlier activations, so the record it holds for a
// later entry can be stale. This interleaving proves the id boundary reloads the durable record: an
// activation enriched and settled while an earlier sweep run was held open stays done -- the stale
// run neither reopens it (which would start a second agent once the first closed) nor touches its
// record, and an independent held ticket keeps its own wait.
test("a stale sweep record never reopens or restarts an activation enriched and settled meanwhile", async (t) => {
  const home = await withHome(t);
  const daemon = fakeDaemon([]);
  const attempts: { resume?: ActivationResume }[] = [];
  // Executor form: the plugin's TypeScript lib predates Promise.withResolvers.
  let signalBegan!: () => void;
  const began = new Promise<void>((resolve) => { signalBegan = () => resolve(); });
  let releaseA!: () => void;
  const heldOpen = new Promise<void>((resolve) => { releaseA = () => resolve(); });
  let settledB!: () => void;
  const bSettled = new Promise<void>((resolve) => { settledB = () => resolve(); });
  let admission = 0;
  const starter = () => ({
    admission: async () => {
      admission += 1;
      if (admission === 1) { signalBegan(); await heldOpen; }
      return { ok: true as const };
    },
    start: async (_issueId: string, _paseo: unknown, _settings: unknown, startOptions: { resume?: ActivationResume }) => {
      attempts.push(startOptions);
      return { agentId: `agent-${attempts.length}`, warnings: [], provider: "claude/opus", target: "App", resumed: true, untrusted: false, plan: null };
    },
  });
  const deps = {
    settings: { read: async () => settingsFor() }, home, host: "server087", log: () => {},
    paseo: () => daemon.paseo,
    linear: () => ({ comment: async () => {}, addLabel: async () => {}, removeLabel: async () => {} }),
  };
  const first = new ActivationIntake({ ...deps, launcher: () => ({ gate: () => ({ release: () => {} }) }), starter: () => ({
    admission: async () => ({ ok: true as const }),
    start: async () => ({ agentId: "agent-0", warnings: [], provider: "claude/opus", target: "App", resumed: true, untrusted: false, plan: null }),
  }) });
  await first.applyClaims({ host: "mac", seed: "seed-1", revision: 1, claims: [] });
  const envelope = (issueId: string, identifier: string, id: string): ActivationEnvelope => ({ id, kind: "recover", issueId, identifier, text: `The previous agent for ${identifier} stopped making progress.`, strictResume: true, host: "mac", requestedAt: "2026-01-01T00:00:00Z" });
  const heldA = envelope("i1", "TUC-1", "watchdog:i1:cycle-1:succeed");
  const heldB = envelope("i2", "TUC-2", "watchdog:i2:cycle-1:succeed");
  const entry = async (id: string) => {
    const file = JSON.parse(await readFile(join(home, "activation-pending.json"), "utf8")) as { entries: Record<string, { state: string; note: string | null; attempts: number; envelope: ActivationEnvelope }> };
    return file.entries[id];
  };
  await first.accept(heldA);
  await first.idle();
  await first.accept(heldB);
  await first.idle();
  assert.equal((await first.status()).handoffs, 2, "both waits are queued");

  // The same records, due for a sweep pass (their waits have passed); the pass is held open inside
  // TUC-1 after it took its list, so the record it will use for TUC-2 is the pre-enrichment one.
  const due = JSON.parse(await readFile(join(home, "activation-pending.json"), "utf8")) as { entries: Record<string, { retryAt: string }> };
  for (const stored of Object.values(due.entries)) stored.retryAt = "";
  await writeFile(join(home, "activation-pending.json"), JSON.stringify(due));
  const intake = new ActivationIntake({ ...deps, starter,
    // The launch gate's release runs right after a run settled its record: the signal that TUC-2's
    // enriched run is on disk, without a timer or a poll.
    launcher: () => ({ gate: (issueId: string) => ({ release: () => { if (issueId === heldB.issueId) settledB(); } }) }),
  });
  const sweep = intake.retry();
  await began;

  // TUC-2's complete snapshot arrives while the sweep is still held open on TUC-1.
  const snapshot: ActivationResume = { branch: "mtuchel/tuc-2-fix", commit: "2".repeat(40), dirty: false, handover: "Continue." };
  assert.deepEqual(JSON.parse((await intake.accept({ ...heldB, resume: snapshot })).body), { ok: true, id: heldB.id, state: "handoff", duplicate: true, enriched: true });
  await bSettled;
  const settled = { state: (await entry(heldB.id)).state, attempts: (await entry(heldB.id)).attempts, note: (await entry(heldB.id)).note };
  assert.equal(settled.state, "done", "the enriched activation settles while the sweep is still held");

  // The pass then reaches TUC-2's stale record: it must leave the settled activation alone.
  releaseA();
  await sweep;
  assert.deepEqual({ state: (await entry(heldB.id)).state, attempts: (await entry(heldB.id)).attempts, note: (await entry(heldB.id)).note }, settled, "a stale record never reopens, restarts or rewrites a finished activation");
  assert.equal((await entry(heldA.id)).state, "handoff", "the independent held ticket keeps its own wait");
  assert.equal((await intake.status()).handoffs, 1, "only the independent ticket still waits");
  assert.equal(attempts.length, 1, "exactly one agent was started");
  assert.deepEqual(attempts[0].resume, snapshot);
});
