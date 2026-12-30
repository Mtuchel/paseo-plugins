import { createHash, randomUUID } from "node:crypto";
import { accessSync, constants, existsSync, readFileSync, renameSync, statSync } from "node:fs";
import { link, mkdir, open, readdir, readFile, rename, rm, stat, writeFile } from "node:fs/promises";
import { homedir } from "node:os";
import { delimiter, join } from "node:path";
import { setTimeout as sleep } from "node:timers/promises";
import { execFile, spawn } from "./child-processes";
import { plannotatorPaths } from "./plannotator";
import { PLANNOTATOR_HOST_SOURCE } from "./plannotator-host-source";
import { PLANNOTATOR_ALLOWED_HOSTS_ENV, withAllowedHost } from "./plannotator-hosts";
import { type RepairExclusion, withEffect } from "./repair-exclusion";

// Parked plans (README, "Parked plans"). A plan the risk policy leaves to the owner does not keep
// its agent (a slot and its memory) waiting: the plan is parked here and the agent retired. The
// central Plannotator host serves every parked plan with Plannotator's own review page; the owner's
// decision starts a fresh agent that implements the plan, or plans again with the feedback.

// `announced`: the owner was told (comment, panel question, tab) once; a host restart only rebinds.
// `staged`: the ticket's status (Plan review) and labels were written for this parked plan.
export type ParkedPlan = {
  issueId: string;
  identifier: string;
  agentId: string;
  plan: string;
  line: string;
  reasons: string[];
  model: string | null;
  parkedAt: string;
  announced: boolean;
  staged?: boolean;
  // When the planning round that produced this plan began (a replan request's time, or the agent's
  // creation): a request older than it was answered by this plan (README, "Related work").
  roundStartedAt?: string | null;
  // The responsibility check's repair that parked this plan again (README, "Responsibility
  // check"); absent on an ordinary parked plan.
  responsibilityRepairId?: string;
};

export function parkedPaths(home?: string) {
  const plannotator = plannotatorPaths(home);
  const directory = plannotator.directory;
  return {
    parked: join(directory, "parked"),
    script: join(directory, "host.mjs"),
    // The host's heartbeat ({ pid, version, at }), its output, the plugin's own heartbeat, and the
    // port each parked issue is served on.
    state: join(directory, "host.json"),
    log: join(directory, "host.log"),
    alive: join(directory, "plugin.alive"),
    ports: join(directory, "ports.json"),
    events: plannotator.events,
    // The decision journal (decision-journal.ts `decisionsDirectory()`: the same directory under
    // the same home). The host checks it so a plan whose decision is not settled is not served.
    decisions: join(directory, "decisions"),
    open: plannotator.launcher,
  };
}

export class ParkedPlans {
  private exclusion: Pick<RepairExclusion, "admit"> | null = null;

  constructor(private readonly directory = parkedPaths().parked) {}

  // Writing and removing a parked plan are effects the responsibility check's repair excludes
  // (repair-exclusion.ts); the repair itself writes with `putIfAbsent` under its reservation.
  useExclusion(exclusion: Pick<RepairExclusion, "admit">): void {
    this.exclusion = exclusion;
  }

  private path(issueId: string): string {
    return join(this.directory, `${issueId.replace(/[^0-9A-Za-z-]/g, "")}.json`);
  }

  async all(): Promise<ParkedPlan[]> {
    const names = (await readdir(this.directory).catch(() => [] as string[])).filter((name) => name.endsWith(".json") && !name.startsWith("."));
    const plans: ParkedPlan[] = [];
    for (const name of names) {
      try { plans.push(JSON.parse(await readFile(join(this.directory, name), "utf8")) as ParkedPlan); } catch { /* half-written or removed meanwhile */ }
    }
    return plans;
  }

  async forAgent(agentId: string): Promise<ParkedPlan | null> {
    return (await this.all()).find((plan) => plan.agentId === agentId) ?? null;
  }

  async get(issueId: string): Promise<ParkedPlan | null> {
    try { return JSON.parse(await readFile(this.path(issueId), "utf8")) as ParkedPlan; } catch (error) {
      if ((error as NodeJS.ErrnoException).code === "ENOENT") return null;
      throw error;
    }
  }

  async has(issueId: string): Promise<boolean> {
    return stat(this.path(issueId)).then(() => true, (error: NodeJS.ErrnoException) => { if (error.code === "ENOENT") return false; throw error; });
  }

  put(plan: ParkedPlan): Promise<void> {
    return withEffect(this.exclusion, plan.issueId, async () => {
      await mkdir(this.directory, { recursive: true, mode: 0o700 });
      const path = this.path(plan.issueId);
      const temporary = join(this.directory, `.${randomUUID()}.tmp`);
      try {
        await writeFile(temporary, JSON.stringify(plan), { mode: 0o600, flag: "wx" });
        await rename(temporary, path);
      } finally { await rm(temporary, { force: true }); }
    });
  }

  // Creates the record only if the ticket has none: false (nothing written) when one exists, so
  // a parked plan that appeared meanwhile is never overwritten. The record appears complete or not
  // at all.
  async putIfAbsent(plan: ParkedPlan): Promise<boolean> {
    await mkdir(this.directory, { recursive: true, mode: 0o700 });
    const temporary = join(this.directory, `.${randomUUID()}.tmp`);
    try {
      await writeFile(temporary, JSON.stringify(plan), { mode: 0o600, flag: "wx" });
      await link(temporary, this.path(plan.issueId));
      return true;
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code === "EEXIST") return false;
      throw error;
    } finally { await rm(temporary, { force: true }); }
  }

  remove(issueId: string): Promise<void> {
    return withEffect(this.exclusion, issueId, () => rm(this.path(issueId), { force: true }));
  }
}

// Where the host's two prerequisites live, or which one is missing and where it was looked for
// (then plans are not parked and their agents wait for the owner as before). The env overrides
// and the search path exist for tests.
export type HostLocation = { bun: string; plannotator: string };
export type HostMissing = { missing: string };
export type HostLookup = HostLocation | HostMissing;

function executable(candidate: string): boolean {
  try {
    if (!statSync(candidate).isFile()) return false;
    accessSync(candidate, constants.X_OK);
    return true;
  } catch { return false; }
}

export function locateHost(home = homedir(), searchPath = process.env.PATH ?? ""): HostLookup {
  // A mise or asdf shim is a symlink to its manager and dispatches on its own name, so the
  // candidate stays as found: resolving it would name the manager instead of Bun. The fixed
  // installs stay last so an existing ~/.bun keeps the host version it already runs with.
  const bun = [process.env.LINEAR_TICKETS_BUN, join(home, ".bun", "bin", "bun"), ...searchPath.split(delimiter).filter(Boolean).map((directory) => join(directory, "bun")), "/opt/homebrew/bin/bun", "/usr/local/bin/bun"].find((candidate): candidate is string => Boolean(candidate) && executable(candidate!));
  const plannotator = process.env.LINEAR_TICKETS_PLANNOTATOR_PACKAGE ?? join(home, ".omp", "plugins", "node_modules", "@plannotator", "pi-extension");
  const missing = [
    ...(bun ? [] : ["Bun not found (looked in LINEAR_TICKETS_BUN, ~/.bun/bin/bun, PATH, /opt/homebrew/bin/bun, /usr/local/bin/bun)"]),
    ...(existsSync(join(plannotator, "server", "serverPlan.ts")) && existsSync(join(plannotator, "plannotator.html")) ? [] : [`omp's @plannotator/pi-extension not found at ${plannotator}${process.env.LINEAR_TICKETS_PLANNOTATOR_PACKAGE ? " (LINEAR_TICKETS_PLANNOTATOR_PACKAGE)" : ""}`]),
  ];
  return bun && !missing.length ? { bun, plannotator } : { missing: missing.join("; ") };
}

// How often the plugin checks the host, how old its heartbeat may be, and how long a host just
// started gets before it must answer (and before a host that keeps exiting is started again).
export type HostTimings = { monitorMs: number; staleMs: number; startupMs: number };
const TIMINGS: HostTimings = { monitorMs: 5_000, staleMs: 15_000, startupMs: 30_000 };
const STOP_WAIT_MS = 5_000;
const LOG_ROTATE_BYTES = 5 * 1024 * 1024;
const LOG_CHUNK_BYTES = 256 * 1024;

type HostState = { pid: number; version: string; at: string };

// What the running host must match to be kept: its source, Bun, the Plannotator it serves, and the
// Host names its review servers allow (a new tailnet name replaces it once).
function hostVersion(found: HostLocation, allowedHosts: string | undefined): string {
  let plannotatorPackage = "";
  try { plannotatorPackage = readFileSync(join(found.plannotator, "package.json"), "utf8"); } catch { /* versioned by path only */ }
  return createHash("sha256").update(PLANNOTATOR_HOST_SOURCE).update("\0").update(found.bun).update("\0").update(found.plannotator).update("\0").update(plannotatorPackage).update("\0").update(allowedHosts ?? "").digest("hex").slice(0, 16);
}

function processAlive(pid: number): boolean {
  try { process.kill(pid, 0); return true; } catch (error) { return (error as NodeJS.ErrnoException).code === "EPERM"; }
}

// Runs the central Plannotator host (plannotator-host-source.ts) as a detached Bun process that
// outlives plugin reloads: a reload adopts the running host, so review pages stay connected to
// their servers. The host is replaced when its version differs and started again when its
// heartbeat stops; it exits by itself once the plugin has been gone for ten minutes. Its output
// goes to host.log, which the plugin forwards to its own log.
export class PlannotatorHost {
  private stopped = true;
  private monitor: NodeJS.Timeout | null = null;
  private found: HostLocation | null = null;
  // Why the last lookup found nothing, so the monitor repeats it only when the reason changes.
  private unavailable: string | null = null;
  private version = "";
  private allowedHosts: string | undefined;
  private spawned: { pid: number; at: number } | null = null;
  private live = false;
  private checking: Promise<void> | null = null;
  private logOffset = 0;
  private logRest = "";

  constructor(
    private readonly paths = parkedPaths(),
    private readonly locate: () => HostLookup = () => locateHost(),
    private readonly timings: HostTimings = TIMINGS,
    // This host's MagicDNS name, or null: review links reach the plan servers under it.
    private readonly tailnet: () => Promise<string | null> = async () => null,
  ) {}

  // Whether parked plans are served right now; false keeps agents waiting for the owner.
  available(): boolean {
    return this.live;
  }

  async start(): Promise<void> {
    this.stopped = false;
    this.found = null;
    this.unavailable = null;
    // The monitor also runs while a prerequisite is missing, so installing it later needs no
    // plugin reload; the lookup repeats on every tick and its reason is logged once.
    clearInterval(this.monitor ?? undefined);
    await this.check();
    if (this.stopped) return;
    this.monitor = setInterval(() => { void this.check(); }, this.timings.monitorMs);
    this.monitor.unref?.();
  }

  // The host keeps running: the next plugin run adopts it, and it exits by itself when none comes.
  stop(): void {
    this.stopped = true;
    clearInterval(this.monitor ?? undefined);
    this.monitor = null;
    this.live = false;
  }

  private check(): Promise<void> {
    return this.checking ??= this.checkOnce()
      .catch((error: unknown) => console.error(`[linear-tickets] checking the Plannotator host failed: ${error instanceof Error ? error.message : error}`))
      .finally(() => { this.checking = null; });
  }

  private async checkOnce(): Promise<void> {
    if (this.stopped) return;
    if (!this.found && !(await this.prepare())) return;
    const found = this.found;
    if (this.stopped || !found) return;
    await writeFile(this.paths.alive, new Date().toISOString(), { mode: 0o600 });
    await this.forwardLog();
    const state = await this.readState();
    const answering = state !== null && Date.now() - Date.parse(state.at) < this.timings.staleMs && processAlive(state.pid);
    if (answering && state.version === this.version) { this.live = true; return; }
    const spawned = this.spawned;
    if (spawned && Date.now() - spawned.at < this.timings.startupMs) {
      // Just started: serving as soon as it runs; one that exited at once is not started in a loop.
      this.live = processAlive(spawned.pid);
      return;
    }
    this.live = false;
    if (answering) console.log(`[linear-tickets] Plannotator host ${state.pid} runs another version; replacing it`);
    else if (state || spawned) console.error("[linear-tickets] Plannotator host stopped answering; starting it again");
    await this.stopHosts();
    if (this.stopped) return;
    await this.spawn(found);
  }

  // Locates Bun and Plannotator, then prepares the script the next plugin run adopts. False keeps
  // the monitor retrying; the reason reaches the log only when it differs from the last one.
  private async prepare(): Promise<boolean> {
    const located = this.locate();
    if ("missing" in located) {
      if (located.missing !== this.unavailable) console.error(`[linear-tickets] Plannotator host unavailable: ${located.missing}; plans that need the owner keep their agents waiting`);
      this.unavailable = located.missing;
      this.found = null;
      this.live = false;
      return false;
    }
    this.unavailable = null;
    this.found = located;
    this.allowedHosts = withAllowedHost(process.env[PLANNOTATOR_ALLOWED_HOSTS_ENV], await this.tailnet());
    if (this.stopped) return false;
    this.version = hostVersion(located, this.allowedHosts);
    await mkdir(this.paths.parked, { recursive: true, mode: 0o700 });
    const temporary = `${this.paths.script}.${randomUUID()}.tmp`;
    try {
      await writeFile(temporary, PLANNOTATOR_HOST_SOURCE, { mode: 0o600, flag: "wx" });
      await rename(temporary, this.paths.script);
    } finally { await rm(temporary, { force: true }); }
    // Output from before this plugin run is not repeated.
    this.logOffset = (await stat(this.paths.log).catch(() => null))?.size ?? 0;
    this.logRest = "";
    return !this.stopped;
  }

  private async readState(): Promise<HostState | null> {
    try {
      const state = JSON.parse(await readFile(this.paths.state, "utf8")) as Partial<HostState>;
      return typeof state.pid === "number" && typeof state.version === "string" && typeof state.at === "string" ? state as HostState : null;
    } catch { return null; }
  }

  // The helper starts the host and opens its log itself (a file descriptor cannot cross the
  // helper's channel). The host is detached: it outlives the plugin, and the helper exiting does
  // not end it.
  private async spawn(found: HostLocation): Promise<void> {
    try {
      if (statSync(this.paths.log).size > LOG_ROTATE_BYTES) renameSync(this.paths.log, `${this.paths.log}.1`);
    } catch { /* no log yet, or it keeps appending */ }
    const child = spawn(found.bun, [this.paths.script], {
      cwd: this.paths.parked,
      detached: true,
      env: {
        ...process.env,
        LINEAR_TICKETS_PARKED: this.paths.parked,
        LINEAR_TICKETS_PLANNOTATOR_EVENTS: this.paths.events,
        LINEAR_TICKETS_DECISIONS: this.paths.decisions,
        LINEAR_TICKETS_PLANNOTATOR_OPEN: this.paths.open,
        LINEAR_TICKETS_PLANNOTATOR_PACKAGE: found.plannotator,
        LINEAR_TICKETS_PLANNOTATOR_HOST_STATE: this.paths.state,
        LINEAR_TICKETS_PLANNOTATOR_HOST_VERSION: this.version,
        LINEAR_TICKETS_PLANNOTATOR_PORTS: this.paths.ports,
        LINEAR_TICKETS_PLANNOTATOR_PLUGIN_ALIVE: this.paths.alive,
        ...(this.allowedHosts ? { [PLANNOTATOR_ALLOWED_HOSTS_ENV]: this.allowedHosts } : {}),
      },
      stdio: ["ignore", { file: this.paths.log, flags: "a", mode: 0o600 }, { file: this.paths.log, flags: "a", mode: 0o600 }],
    });
    child.on("error", (error) => console.error(`[linear-tickets] Plannotator host failed to start: ${error.message}`));
    // The pid arrives with "spawn"; a host the helper could not start has none.
    const pid = await new Promise<number | null>((resolve) => {
      child.on("spawn", () => resolve(child.pid ?? null));
      child.on("close", () => resolve(null));
    });
    child.unref();
    this.spawned = pid === null ? null : { pid, at: Date.now() };
    this.live = pid !== null;
  }

  // Every process running this host's script (an older version, one that stopped answering, or a
  // leftover); each gets SIGTERM, then SIGKILL, and is gone before a new host binds its ports.
  private async stopHosts(): Promise<void> {
    let pids: number[] = [];
    try {
      const pattern = this.paths.script.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      const { stdout } = await execFile("pgrep", ["-f", pattern], { timeout: 5_000 });
      pids = stdout.split("\n").map(Number).filter((pid) => Number.isInteger(pid) && pid > 0 && pid !== process.pid);
    } catch { /* none running */ }
    for (const pid of pids) { try { process.kill(pid, "SIGTERM"); } catch { /* gone */ } }
    const deadline = Date.now() + STOP_WAIT_MS;
    while (pids.some(processAlive) && Date.now() < deadline) await sleep(100);
    for (const pid of pids.filter(processAlive)) { try { process.kill(pid, "SIGKILL"); } catch { /* gone */ } }
  }

  private async forwardLog(): Promise<void> {
    const handle = await open(this.paths.log, "r").catch(() => null);
    if (!handle) return;
    try {
      const { size } = await handle.stat();
      if (size < this.logOffset) { this.logOffset = 0; this.logRest = ""; }
      if (size === this.logOffset) return;
      const length = Math.min(size - this.logOffset, LOG_CHUNK_BYTES);
      const buffer = Buffer.alloc(length);
      const { bytesRead } = await handle.read(buffer, 0, length, this.logOffset);
      this.logOffset += bytesRead;
      const lines = (this.logRest + buffer.subarray(0, bytesRead).toString("utf8")).split("\n");
      this.logRest = lines.pop() ?? "";
      for (const line of lines) if (line.trim()) console.log(`[linear-tickets] Plannotator host: ${line}`);
    } finally { await handle.close(); }
  }
}
