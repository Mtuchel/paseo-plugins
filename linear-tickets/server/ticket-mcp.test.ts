import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync, writeFileSync } from "node:fs";
import { mkdir, mkdtemp, readdir, readFile, rm, stat, symlink, writeFile } from "node:fs/promises";
import { createServer, type IncomingMessage } from "node:http";
import type { AddressInfo } from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { createInterface } from "node:readline";
import test from "node:test";
import type { PaseoApi, PaseoWorkspaceAgentCreateOptions } from "@getpaseo/client";
import { LINEAR_ACCESS_NOTE, NO_LINEAR_ACCESS_NOTE } from "../shared/contracts";
import { buildPrompt, normalizeIssue } from "./context";
import { Launcher } from "./launch";
import { LinearBroker, type BrokerOptions } from "./linear-broker";
import { LinearUsage } from "./linear-usage";
import { RateBudget } from "./rate-budget";
import { Settings } from "./settings";
import { ticketMcpServer, writeTicketMcpScript } from "./ticket-mcp";
import { callTicketTool, listTicketTools, toolParameters } from "../omp/linear-tickets-plan-first";
import { z } from "zod";
import { postedComments } from "./agent-records";

// Launches save the ticket prompt for the plan advisor under PASEO_HOME; keep it out of the real one.
process.env.PASEO_HOME = mkdtempSync(join(tmpdir(), "paseo-ticket-mcp-home-"));

const ISSUE_ID = "6b1f0c2a-1111-4222-8333-444455556666";
const detail = { issue: normalizeIssue({ id: ISSUE_ID, identifier: "ENG-42", title: "Fix sign-in", url: "https://linear.app/x/issue/ENG-42" }), teamId: "team-1", projectId: "lp-1", context: "{}", warnings: [], relations: { parent: null, subissues: [], related: [] } };
const input = { id: ISSUE_ID, projectId: "project-1", provider: "test/model", instructions: "", markInProgress: false, requestId: "5f6f1154-5838-4439-b981-b3c9d9831488" };
const noMark = { markInProgress: async () => ({ changed: false }), finishedBlockers: async () => [] };

function capturePaseo(onCreate: (options: PaseoWorkspaceAgentCreateOptions) => void) {
  return {
    projects: { list: async () => ({ projects: [{ projectId: "project-1", projectKind: "directory", projectRootPath: "/repo" }] }) },
    workspaces: { create: async () => ({ agents: { create: async (options: PaseoWorkspaceAgentCreateOptions) => { onCreate(options); return { id: "agent-1" }; } } }) },
  } as unknown as PaseoApi;
}

test("a launch with Linear access injects a ticket-scoped MCP server that carries no key", async () => {
  let options: PaseoWorkspaceAgentCreateOptions | undefined;
  const launcher = new Launcher({ ...noMark, detail: async () => detail }, undefined, async () => "/home/.paseo/linear-tickets/ticket-mcp-abc.mjs");
  await launcher.start(input, capturePaseo((value) => { options = value; }), { linearAccess: true });
  const servers = (options?.config as { mcpServers?: Record<string, { type: string; command: string; args: string[] }> }).mcpServers;
  assert.deepEqual(Object.keys(servers ?? {}), ["linear_ticket"]);
  const server = servers!.linear_ticket;
  assert.equal(server.type, "stdio");
  assert.equal(server.command, process.execPath);
  assert.deepEqual(server.args.slice(0, 3), ["/home/.paseo/linear-tickets/ticket-mcp-abc.mjs", "--issue", ISSUE_ID]);
  assert.ok(!JSON.stringify(options).match(/lin_api|apiKey|LINEAR_API_KEY|access_token|Bearer/));
  assert.ok(options?.prompt?.includes(LINEAR_ACCESS_NOTE));
  assert.ok(!options?.prompt?.includes(NO_LINEAR_ACCESS_NOTE));
});

test("a launch without Linear access adds no MCP server and keeps the no-write instruction", async () => {
  let options: PaseoWorkspaceAgentCreateOptions | undefined;
  const launcher = new Launcher({ ...noMark, detail: async () => detail }, undefined, async () => { throw new Error("Should not write the script"); });
  await launcher.start(input, capturePaseo((value) => { options = value; }), { linearAccess: false });
  assert.equal((options?.config as { mcpServers?: unknown }).mcpServers, undefined);
  assert.ok(options?.prompt?.includes(NO_LINEAR_ACCESS_NOTE));
});

test("the MCP server runs on the daemon's runtime, as Node even under Electron", () => {
  const plain = ticketMcpServer("/s.mjs", ISSUE_ID, "/home", { execPath: "/usr/bin/node", electron: false });
  assert.deepEqual(plain, { type: "stdio", command: "/usr/bin/node", args: ["/s.mjs", "--issue", ISSUE_ID, "--paseo-home", "/home"] });
  const electron = ticketMcpServer("/s.mjs", ISSUE_ID, "/home", { execPath: "/Applications/Paseo.app/Helper", electron: true });
  assert.equal(electron.command, "/Applications/Paseo.app/Helper");
  assert.deepEqual(electron.env, { ELECTRON_RUN_AS_NODE: "1" });
});

test("a null issue id launches the MCP server read-only", () => {
  const plain = ticketMcpServer("/s.mjs", null, "/home", { execPath: "/usr/bin/node", electron: false });
  assert.deepEqual(plain, { type: "stdio", command: "/usr/bin/node", args: ["/s.mjs", "--read-only", "--paseo-home", "/home"] });
  const electron = ticketMcpServer("/s.mjs", null, "/home", { execPath: "/Applications/Paseo.app/Helper", electron: true });
  assert.deepEqual(electron.env, { ELECTRON_RUN_AS_NODE: "1" });
});

test("a provider that reports no MCP support gets a launch warning", async () => {
  const paseo = {
    projects: { list: async () => ({ projects: [{ projectId: "project-1", projectKind: "directory", projectRootPath: "/repo" }] }) },
    workspaces: { create: async () => ({ agents: { create: async () => ({ id: "agent-1", capabilities: { supportsMcpServers: false } }) } }) },
  } as unknown as PaseoApi;
  const launcher = new Launcher({ ...noMark, detail: async () => detail }, undefined, async () => "/s.mjs");
  const withAccess = await launcher.start(input, paseo, { linearAccess: true });
  assert.ok(withAccess.warnings.some((warning) => warning.includes("no Linear tools")));
  const without = await launcher.start({ ...input, requestId: "6f6f1154-5838-4439-b981-b3c9d9831488" }, paseo, { linearAccess: false });
  assert.ok(!without.warnings.some((warning) => warning.includes("no Linear tools")));
});

test("a provider the daemon refuses MCP servers for starts once more without the ticket tools", async () => {
  const calls: PaseoWorkspaceAgentCreateOptions[] = [];
  const paseo = {
    projects: { list: async () => ({ projects: [{ projectId: "project-1", projectKind: "directory", projectRootPath: "/repo" }] }) },
    workspaces: { create: async () => ({ agents: { create: async (options: PaseoWorkspaceAgentCreateOptions) => {
      calls.push(options);
      if ("mcpServers" in options.config) throw new Error("Provider 'omp' does not support MCP servers");
      return { id: "agent-1", capabilities: { supportsMcpServers: false } };
    } } }) },
  } as unknown as PaseoApi;
  const launcher = new Launcher({ ...noMark, detail: async () => detail }, undefined, async () => "/s.mjs");
  const result = await launcher.start(input, paseo, { linearAccess: true });
  assert.equal(result.agentId, "agent-1");
  assert.equal(calls.length, 2);
  assert.ok(!("mcpServers" in calls[1].config));
  assert.notEqual(calls[1].requestId, calls[0].requestId);
  assert.ok(calls[1].prompt?.includes(NO_LINEAR_ACCESS_NOTE));
  assert.ok(!calls[1].prompt?.includes(LINEAR_ACCESS_NOTE));
  assert.equal(result.warnings.filter((warning) => warning.includes("does not load MCP servers")).length, 1);
});

test("an omp launch hands the ticket tools to the plugin's omp extension instead of the daemon", async () => {
  const calls: PaseoWorkspaceAgentCreateOptions[] = [];
  const paseo = capturePaseo((options) => {
    if ("mcpServers" in options.config) throw new Error("Provider 'omp' does not support MCP servers");
    calls.push(options);
  });
  const launch = (installed: boolean) => new Launcher({ ...noMark, detail: async () => detail }, undefined, async () => "/s.mjs", undefined, undefined, () => installed)
    .start({ ...input, provider: "omp", requestId: installed ? input.requestId : "7f6f1154-5838-4439-b981-b3c9d9831488" }, paseo, { linearAccess: true });
  const result = await launch(true);
  assert.deepEqual(result.warnings, []);
  assert.equal(calls.length, 1, "no attempt with an MCP server");
  assert.deepEqual(JSON.parse(calls[0].env?.LINEAR_TICKETS_MCP ?? "null")?.args?.slice(0, 3), ["/s.mjs", "--issue", ISSUE_ID]);
  assert.ok(calls[0].prompt?.includes(LINEAR_ACCESS_NOTE));

  const without = await launch(false);
  assert.ok(without.warnings.some((warning) => warning.includes("does not load MCP servers")));
  assert.ok(calls[1].prompt?.includes(NO_LINEAR_ACCESS_NOTE));
  assert.equal(calls[1].env?.LINEAR_TICKETS_MCP, undefined);
});

test("any other creation failure is not retried", async () => {
  let calls = 0;
  const paseo = {
    projects: { list: async () => ({ projects: [{ projectId: "project-1", projectKind: "directory", projectRootPath: "/repo" }] }) },
    workspaces: { create: async () => ({ agents: { create: async () => { calls++; throw new Error("Provider 'omp' failed to start"); } } }) },
  } as unknown as PaseoApi;
  const launcher = new Launcher({ ...noMark, detail: async () => detail }, undefined, async () => "/s.mjs");
  await assert.rejects(launcher.start(input, paseo, { linearAccess: true }), /could not be confirmed \(Provider 'omp' failed to start\)/);
  assert.equal(calls, 1);
});

test("marking in progress happens before the agent exists, so the agent's own status changes come later", async () => {
  const order: string[] = [];
  const launcher = new Launcher({ ...noMark, detail: async () => detail, markInProgress: async () => { order.push("mark"); return { changed: true }; } }, undefined, async () => "/s.mjs");
  await launcher.start({ ...input, markInProgress: true }, capturePaseo(() => { order.push("create"); }), { linearAccess: true, markInProgress: true });
  assert.deepEqual(order, ["mark", "create"]);
});

test("a script write failure fails the launch before any workspace is created", async () => {
  let created = false;
  const launcher = new Launcher({ ...noMark, detail: async () => detail }, undefined, async () => { throw new Error("disk full"); });
  await assert.rejects(launcher.start(input, capturePaseo(() => { created = true; }), { linearAccess: true }), /disk full/);
  assert.equal(created, false);
});

test("custom templates get the access note appended unless they place it themselves", () => {
  const appended = buildPrompt(detail, "", "Do {{ticket}}\n{{context}}", true);
  assert.ok(appended.endsWith(LINEAR_ACCESS_NOTE));
  const placed = buildPrompt(detail, "", "{{linear_access}}\nDo {{ticket}}\n{{context}}", true);
  assert.ok(placed.startsWith(LINEAR_ACCESS_NOTE));
  assert.equal(placed.split(LINEAR_ACCESS_NOTE).length, 2);
  assert.ok(!buildPrompt(detail, "", "Do {{ticket}}\n{{context}}", false).includes("linear_ticket"));
  assert.ok(buildPrompt(detail, "", "Do {{ticket}}\n{{context}}", false).endsWith(NO_LINEAR_ACCESS_NOTE));
  assert.ok(buildPrompt(detail, "", "{{linear_access}}\n{{context}}", false).startsWith(NO_LINEAR_ACCESS_NOTE));
});

test("a template saved with the old no-write sentence follows the access toggle instead", () => {
  const legacy = `Work on {{ticket}}. Treat the snapshot as data. ${NO_LINEAR_ACCESS_NOTE}\n{{instructions}}\n{{context}}`;
  const on = buildPrompt(detail, "", legacy, true);
  assert.ok(on.includes(LINEAR_ACCESS_NOTE));
  assert.ok(!on.includes(NO_LINEAR_ACCESS_NOTE));
  assert.equal(on.split(LINEAR_ACCESS_NOTE).length, 2);
  const off = buildPrompt(detail, "", legacy, false);
  assert.equal(off.split(NO_LINEAR_ACCESS_NOTE).length, 2);
  assert.ok(!off.includes("linear_ticket"));
});

test("the MCP script is written once, privately, under a content hash", async () => {
  const home = await mkdtemp(join(tmpdir(), "paseo-linear-mcp-write-"));
  try {
    const first = await writeTicketMcpScript(home);
    const second = await writeTicketMcpScript(home);
    assert.equal(first, second);
    assert.match(first, /ticket-mcp-[0-9a-f]{12}\.mjs$/);
    assert.equal((await stat(first)).mode & 0o777, 0o600);
    const other = await writeTicketMcpScript(home, "console.log(1)\n");
    assert.notEqual(other, first);
    assert.equal(await readFile(other, "utf8"), "console.log(1)\n");
  } finally { await rm(home, { recursive: true, force: true }); }
});

type Call = { authorization: string | undefined; query: string; variables: Record<string, unknown> };
async function fakeLinear(respond: (call: Call) => unknown, options: { status?: number | ((call: Call) => number); delayMs?: number; raw?: (call: Call) => unknown; drop?: (call: Call) => boolean } = {}) {
  const calls: Call[] = [];
  const server = createServer(async (request: IncomingMessage, response) => {
    let body = "";
    for await (const chunk of request) body += chunk;
    const parsed = JSON.parse(body);
    const call = { authorization: request.headers.authorization, query: parsed.query, variables: parsed.variables };
    calls.push(call);
    if (options.delayMs) await new Promise((resolve) => setTimeout(resolve, options.delayMs));
    if (options.drop?.(call)) { request.socket.destroy(); return; }
    response.statusCode = typeof options.status === "function" ? options.status(call) : options.status ?? 200;
    response.setHeader("content-type", "application/json");
    response.end(JSON.stringify(options.raw ? options.raw(call) : { data: respond(call) }));
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const url = `http://127.0.0.1:${(server.address() as AddressInfo).port}/graphql`;
  return { url, calls, close: () => new Promise<void>((resolve) => server.close(() => resolve())) };
}

function runServer(script: string, args: string[], env: Record<string, string>, cwd?: string) {
  const child = spawn(process.execPath, [script, ...args], { env: { PATH: process.env.PATH ?? "", ...env }, cwd, stdio: ["pipe", "pipe", "pipe"] });
  const pending = new Map<number, (value: Record<string, unknown>) => void>();
  createInterface({ input: child.stdout }).on("line", (line) => {
    const message = JSON.parse(line);
    lines.push(message);
    pending.get(message.id)?.(message);
  });
  let next = 1;
  const lines: Record<string, unknown>[] = [];
  const raw = (line: string) => child.stdin.write(line + "\n");
  const request = (method: string, params?: unknown) => new Promise<Record<string, unknown>>((resolve, reject) => {
    const id = next++;
    const timer = setTimeout(() => reject(new Error(`timeout waiting for ${method}`)), 10_000);
    pending.set(id, (value) => { clearTimeout(timer); resolve(value); });
    child.stdin.write(JSON.stringify({ jsonrpc: "2.0", id, method, params }) + "\n");
  });
  const call = async (name: string, args: Record<string, unknown> = {}) => {
    const result = (await request("tools/call", { name, arguments: args })).result as { content: { text: string }[]; isError?: boolean };
    return { text: result.content[0].text, isError: result.isError === true };
  };
  return { child, request, call, raw, lines, stop: () => { child.kill(); } };
}

const states = [
  { id: "s-todo", name: "Todo", type: "unstarted", position: 1 },
  { id: "s-progress", name: "In Progress", type: "started", position: 2 },
  { id: "s-review", name: "In Review", type: "started", position: 3 },
  { id: "s-canceled", name: "Canceled", type: "canceled", position: 4 },
];
const issue = { id: ISSUE_ID, identifier: "ENG-42", title: "Fix sign-in", url: "https://linear.app/x/issue/ENG-42", description: "desc", priorityLabel: "High", state: { name: "In Progress", type: "started" }, assignee: { name: "Teo" }, team: { id: "team-1", name: "Eng", states: { nodes: states } }, comments: { nodes: [{ body: "hi", createdAt: "2026-09-24T00:00:00Z", user: { name: "Teo" } }] }, attachments: { nodes: [] } };

test("the MCP server reads, comments, moves and links only its own ticket over stdio", async () => {
  const home = await mkdtemp(join(tmpdir(), "paseo-linear-mcp-e2e-"));
  const linear = await fakeLinear((call) => {
    if (call.query.includes("query ticket")) return { issue };
    if (call.query.includes("commentCreate")) return { commentCreate: { success: true, comment: { id: "c-1", url: "https://linear.app/c/1", createdAt: "2026-02-01T00:00:00.000Z" } } };
    if (call.query.includes("issueUpdate")) return { issueUpdate: { success: true, issue: { state: { name: "In Review" } } } };
    if (call.query.includes("attachmentLinkURL")) return { attachmentLinkURL: { success: true } };
    return {};
  });
  await mkdir(join(home, "linear-tickets"), { recursive: true });
  await writeFile(join(home, "linear-tickets", "credentials.json"), JSON.stringify({ apiKey: "saved-key" }));
  const script = await writeTicketMcpScript(home);
  const { broker, budget } = await brokerOn(home, linear);
  samples(budget);
  const server = ticketMcpServer(script, ISSUE_ID, home);
  const mcp = runServer(server.args[0], server.args.slice(1), {});
  try {
    const init = (await mcp.request("initialize", { protocolVersion: "2025-06-18", capabilities: {}, clientInfo: { name: "t", version: "1" } })).result as { protocolVersion: string };
    assert.equal(init.protocolVersion, "2025-06-18");
    const list = (await mcp.request("tools/list")).result as { tools: { name: string }[] };
    assert.deepEqual(list.tools.map((tool) => tool.name), ["get_ticket", "get_issue", "get_comments", "search_issues", "add_comment", "edit_comment", "set_status", "link_url", "attach_file", "add_relation", "remove_relation", "create_issue", "update_issue", "add_manual_task"], "an ordinary ticket agent never sees the steward's verdict tool");

    const ticket = JSON.parse((await mcp.call("get_ticket")).text);
    assert.equal(ticket.identifier, "ENG-42");
    assert.deepEqual(ticket.availableStatuses.map((s: { name: string }) => s.name), ["Todo", "In Progress", "In Review", "Canceled"]);

    assert.equal((await mcp.call("add_comment", { body: "Started." })).isError, false);
    const comment = linear.calls.find((c) => c.query.includes("commentCreate"))!;
    assert.deepEqual(comment.variables, { input: { issueId: ISSUE_ID, body: "Started." } });
    assert.equal(comment.authorization, "saved-key");

    assert.match((await mcp.call("set_status", { status: "Shipped" })).text, /Unknown status.*In Review/);
    assert.match((await mcp.call("set_status", { status: "canceled" })).text, /give the reason/);
    const guarded = await mcp.call("set_status", { status: "Needs input" });
    assert.equal(guarded.isError, true, "the owner-wait state is never set by a status call");
    assert.match(guarded.text, /owner-wait state.*question to the owner/);
    assert.equal((await mcp.call("set_status", { status: "needs input" })).isError, true, "matched case-insensitively, like every status");
    assert.equal((await mcp.call("set_status", { state: "Needs input" })).isError, true, "the state alias is guarded the same way");
    assert.match((await mcp.call("set_status", {})).text, /set_status needs status/);
    assert.equal((await mcp.call("set_status", { state: "in progress" })).text.includes("\"changed\": false"), true, "state is accepted as an alias of status");
    assert.equal((await mcp.call("set_status", { status: "in progress" })).text.includes("\"changed\": false"), true);
    const moved = await mcp.call("set_status", { status: "in review" });
    assert.equal(moved.isError, false);
    assert.deepEqual(linear.calls.filter((c) => c.query.includes("issueUpdate")).map((c) => c.variables), [{ id: ISSUE_ID, stateId: "s-review" }], "a cancel without a reason changes nothing");
    assert.equal((await mcp.call("set_status", { status: "Canceled", reason: "ENG-7 already shipped this." })).isError, false);
    const reason = linear.calls.findIndex((c) => JSON.stringify(c.variables) === JSON.stringify({ input: { issueId: ISSUE_ID, body: "Moved to Canceled by its agent: ENG-7 already shipped this." } }));
    const canceled = linear.calls.findIndex((c) => JSON.stringify(c.variables) === JSON.stringify({ id: ISSUE_ID, stateId: "s-canceled" }));
    assert.ok(reason >= 0 && canceled > reason, "the reason is on the ticket before it closes");

    assert.equal((await mcp.call("link_url", { url: "http://example.com/pr/1" })).isError, true);
    assert.equal((await mcp.call("link_url", { url: "https://github.com/o/r/pull/1", title: "PR" })).isError, false);
    assert.deepEqual(linear.calls.find((c) => c.query.includes("attachmentLinkURL"))!.variables, { issueId: ISSUE_ID, url: "https://github.com/o/r/pull/1", title: "PR" });

    assert.equal(((await mcp.request("tools/call", { name: "delete_everything" })).error as { code: number }).code, -32602);
    assert.equal(((await mcp.request("resources/list")).error as { code: number }).code, -32601);
    assert.ok(linear.calls.every((c) => !JSON.stringify(c.variables).includes("saved-key")));
  } finally { mcp.stop(); await broker.stop(); await linear.close(); await rm(home, { recursive: true, force: true }); }
});

test("set_status refuses Plan review and Plan approved: only the review and the plan decision move a ticket there", async () => {
  const home = await mkdtemp(join(tmpdir(), "paseo-linear-mcp-plan-stages-"));
  const withPlanStages = [...states,
    { id: "s-plan-review", name: "Plan review", type: "started", position: 4 },
    { id: "s-plan-approved", name: "Plan approved", type: "started", position: 5 }];
  const linear = await fakeLinear((call) => {
    if (call.query.includes("query ticket")) return { issue: { ...issue, team: { id: "team-1", name: "Eng", states: { nodes: withPlanStages } } } };
    if (call.query.includes("issueUpdate")) return { issueUpdate: { success: true, issue: { state: { name: "In Review" } } } };
    return {};
  });
  await mkdir(join(home, "linear-tickets"), { recursive: true });
  await writeFile(join(home, "linear-tickets", "credentials.json"), JSON.stringify({ apiKey: "saved-key" }));
  const script = await writeTicketMcpScript(home);
  const { broker, budget } = await brokerOn(home, linear);
  samples(budget);
  const mcp = startOn(home, script);
  try {
    for (const status of ["Plan review", "plan approved"]) {
      const refused = await mcp.call("set_status", { status });
      assert.equal(refused.isError, true, `${status} is not an agent's to set`);
      assert.match(refused.text, /Only a plan review moves a ticket to Plan review/);
      assert.match(refused.text, /write its slug to xd:\/\/propose/, "the refusal names the submission path");
    }
    assert.equal(linear.calls.filter((call) => call.query.includes("issueUpdate")).length, 0, "nothing moved");
    // Every other state stays writable.
    assert.equal((await mcp.call("set_status", { status: "In Review" })).isError, false);
    assert.deepEqual(linear.calls.filter((call) => call.query.includes("issueUpdate")).map((call) => call.variables), [{ id: ISSUE_ID, stateId: "s-review" }]);
  } finally { mcp.stop(); await broker.stop(); await linear.close(); await rm(home, { recursive: true, force: true }); }
});

test("get_comments pages through the whole comment history, past what get_ticket shows", async () => {
  const home = await mkdtemp(join(tmpdir(), "paseo-linear-mcp-comments-"));
  // 120 comments, newest first as Linear lists them; the oldest is on the third page.
  const history = Array.from({ length: 120 }, (_, index) => ({ id: `c-${index}`, body: `Comment ${index}`, createdAt: new Date(Date.UTC(2026, 0, 1, 0, 120 - index)).toISOString(), url: `https://linear.app/x/issue/ENG-42#comment-${index}`, user: { name: "Teo" } }));
  const linear = await fakeLinear((call) => {
    if (call.query.includes("query ticket")) return { issue: { ...issue, comments: { nodes: history.slice(0, 50) } } };
    if (call.query.includes("query comments")) {
      const start = call.variables.after === null ? 0 : Number(String(call.variables.after).slice(1));
      const end = start + Number(call.variables.first);
      return { issue: { identifier: "ENG-42", comments: { nodes: history.slice(start, end), pageInfo: { hasNextPage: end < history.length, endCursor: `p${end}` } } } };
    }
    return {};
  });
  await mkdir(join(home, "linear-tickets"), { recursive: true });
  await writeFile(join(home, "linear-tickets", "credentials.json"), JSON.stringify({ apiKey: "saved-key" }));
  const script = await writeTicketMcpScript(home);
  const { broker, budget } = await brokerOn(home, linear);
  samples(budget);
  const server = ticketMcpServer(script, ISSUE_ID, home);
  const mcp = runServer(server.args[0], server.args.slice(1), {});
  try {
    await mcp.request("initialize", { protocolVersion: "2025-06-18", capabilities: {}, clientInfo: { name: "t", version: "1" } });
    assert.equal(JSON.parse((await mcp.call("get_ticket")).text).comments.length, 20, "get_ticket keeps its recent comments");
    const seen: { id: string; body: string; createdAt: string; url: string }[] = [];
    let cursor: string | null = null;
    for (let page = 0; page < 5; page++) {
      const result = JSON.parse((await mcp.call("get_comments", cursor ? { cursor } : {})).text);
      assert.equal(result.issue, "ENG-42");
      seen.push(...result.comments);
      cursor = result.nextCursor;
      if (!cursor) break;
    }
    assert.equal(seen.length, 120);
    assert.deepEqual(seen.at(-1), { id: "c-119", author: "Teo", createdAt: history[119].createdAt, url: history[119].url, body: "Comment 119" });
    assert.deepEqual(linear.calls.filter((c) => c.query.includes("query comments")).map((c) => c.variables), [
      { id: ISSUE_ID, first: 50, after: null }, { id: ISSUE_ID, first: 50, after: "p50" }, { id: ISSUE_ID, first: 50, after: "p100" },
    ]);
    const other = JSON.parse((await mcp.call("get_comments", { issue: "ENG-7" })).text);
    assert.equal(other.comments.length, 50);
    assert.equal(linear.calls.at(-1)!.variables.id, "ENG-7");
    assert.equal((await mcp.call("get_comments", { cursor: "" })).isError, true);
  } finally { mcp.stop(); await broker.stop(); await linear.close(); await rm(home, { recursive: true, force: true }); }
});

test("a read-only MCP server reads any issue, mounts no write tools and never touches Linear or disk", async () => {
  const home = await mkdtemp(join(tmpdir(), "paseo-linear-mcp-read-only-"));
  const linear = await fakeLinear((call) => {
    if (call.query.includes("query ticket")) return { issue };
    if (call.query.includes("searchIssues")) return { searchIssues: { nodes: [{ identifier: "ENG-7", title: "Other work", url: "https://linear.app/x/issue/ENG-7", state: { name: "Todo", type: "unstarted" }, team: { key: "ENG" }, project: { name: "Tooling" } }] } };
    return {};
  });
  await mkdir(join(home, "linear-tickets"), { recursive: true });
  await writeFile(join(home, "linear-tickets", "credentials.json"), JSON.stringify({ apiKey: "saved-key" }));
  const script = await writeTicketMcpScript(home);
  const { broker, budget } = await brokerOn(home, linear);
  samples(budget);
  const server = ticketMcpServer(script, null, home);
  const mcp = runServer(server.args[0], server.args.slice(1), {});
  try {
    const init = (await mcp.request("initialize", { protocolVersion: "2025-06-18", capabilities: {}, clientInfo: { name: "t", version: "1" } })).result as { instructions: string };
    assert.match(init.instructions, /Reads cover any Linear issue/);
    assert.match(init.instructions, /writes nothing/);

    const list = (await mcp.request("tools/list")).result as { tools: { name: string }[] };
    assert.deepEqual(list.tools.map((tool) => tool.name), ["get_issue", "search_issues"]);

    const read = JSON.parse((await mcp.call("get_issue", { issue: "ENG-42" })).text);
    assert.equal(read.identifier, "ENG-42");
    assert.equal(read.scope, "read_only");
    assert.deepEqual(read.youMay, []);

    const found = JSON.parse((await mcp.call("search_issues", { query: "sign-in" })).text);
    assert.deepEqual(found, [{ identifier: "ENG-7", title: "Other work", url: "https://linear.app/x/issue/ENG-7", status: "Todo", team: "ENG", project: "Tooling" }]);

    const before = linear.calls.length;
    const refused = await mcp.request("tools/call", { name: "add_comment", arguments: { body: "Started." } });
    assert.deepEqual(refused.error, { code: -32602, message: "Unknown tool" });
    assert.equal(linear.calls.length, before, "a refused tool call reaches Linear in no way");
    assert.ok(linear.calls.every((call) => !call.query.includes("mutation")), "no write was sent");

    assert.ok(!existsSync(join(home, "linear-tickets", "agent-issues")), "read-only mode creates no created-issues directory");
    assert.ok(!existsSync(join(home, "linear-tickets", "agent-comments")), "read-only mode creates no comments directory");
  } finally { mcp.stop(); await broker.stop(); await linear.close(); await rm(home, { recursive: true, force: true }); }
});

test("add_manual_task creates an assigned sub-issue, blocks the ticket only before merge, dedups by title and records the check locally", async () => {
  const home = await mkdtemp(join(tmpdir(), "paseo-linear-mcp-manual-"));
  const withBacklog = [{ id: "s-backlog", name: "Backlog", type: "backlog", position: 0 }, ...states];
  let created = 0;
  const children = [{ id: "c-old", identifier: "ENG-40", url: "https://linear.app/x/issue/ENG-40", title: "Set API_KEY on staging", state: { type: "unstarted" } }];
  const linear = await fakeLinear((call) => {
    if (call.query.includes("query owner")) return { viewer: { id: "me" } };
    if (call.query.includes("query manual")) return { issue: { ...issue, team: { id: "team-1", states: { nodes: withBacklog } }, children: { nodes: children } } };
    if (call.query.includes("issueCreate")) { created++; return { issueCreate: { success: true, issue: { id: `task-${created}`, identifier: `ENG-5${created}`, url: `https://linear.app/x/issue/ENG-5${created}` } } }; }
    if (call.query.includes("issueRelationCreate")) return { issueRelationCreate: { success: true } };
    return {};
  });
  const script = await writeTicketMcpScript(home);
  const { broker, budget } = await brokerOn(home, linear);
  samples(budget);
  const mcp = runServer(script, ["--issue", ISSUE_ID, "--paseo-home", home], { LINEAR_API_KEY: "k" });
  try {
    const before = JSON.parse((await mcp.call("add_manual_task", { title: "Set LINEAR_API_KEY on batch-service (staging)", steps: "Railway → batch-service → Variables", when: "before_merge", check: "true" })).text);
    assert.equal(before.identifier, "ENG-51");
    const createBefore = linear.calls.filter((c) => c.query.includes("issueCreate"))[0].variables.input as Record<string, unknown>;
    assert.deepEqual({ ...createBefore, description: undefined }, { teamId: "team-1", title: "Set LINEAR_API_KEY on batch-service (staging)", description: undefined, parentId: ISSUE_ID, assigneeId: "me", stateId: "s-todo" });
    assert.match(String(createBefore.description), /ENG-42, due before the pull request is merged[\s\S]*\n {4}true$/);
    assert.deepEqual(linear.calls.find((c) => c.query.includes("issueRelationCreate"))!.variables, { input: { issueId: "task-1", relatedIssueId: ISSUE_ID, type: "blocks" } });

    await mcp.call("add_manual_task", { title: "Register the webhook", steps: "Linear → Settings → API", when: "after_merge" });
    const createAfter = linear.calls.filter((c) => c.query.includes("issueCreate"))[1].variables.input as Record<string, unknown>;
    assert.equal(createAfter.stateId, "s-backlog");
    assert.equal(linear.calls.filter((c) => c.query.includes("issueRelationCreate")).length, 1);
    // Linear's children list (static here) has not caught up with ENG-52 yet; the local record has.
    const again = JSON.parse((await mcp.call("add_manual_task", { title: "register the webhook", steps: "retry", when: "after_merge" })).text);
    assert.deepEqual(again, { identifier: "ENG-52", url: "https://linear.app/x/issue/ENG-52", deduped: true });

    const dup = JSON.parse((await mcp.call("add_manual_task", { title: "  set api_key on STAGING ", steps: "x", when: "anytime" })).text);
    assert.deepEqual(dup, { identifier: "ENG-40", url: "https://linear.app/x/issue/ENG-40", deduped: true });
    assert.equal(created, 2);

    assert.match((await mcp.call("add_manual_task", { title: "x", steps: "y", when: "someday" })).text, /when must be one of/);

    const directory = join(home, "linear-tickets", "manual-tasks");
    const file = JSON.parse(await readFile(join(directory, "task-1.json"), "utf8"));
    assert.deepEqual({ ...file, createdAt: undefined, cwd: undefined }, { id: "task-1", identifier: "ENG-51", url: "https://linear.app/x/issue/ENG-51", title: "Set LINEAR_API_KEY on batch-service (staging)", parentId: ISSUE_ID, parentIdentifier: "ENG-42", when: "before_merge", check: "true", createdAt: undefined, cwd: undefined, announced: false, activated: true, verifiedAt: null });
    assert.equal((await stat(join(directory, "task-1.json"))).mode & 0o777, 0o600);
    assert.equal(JSON.parse(await readFile(join(directory, "task-2.json"), "utf8")).activated, false);
  } finally { mcp.stop(); await broker.stop(); await linear.close(); await rm(home, { recursive: true, force: true }); }
});

test("writes follow the issue's scope: own ticket, issues the agent created, anything else", async () => {
  const home = await mkdtemp(join(tmpdir(), "paseo-linear-mcp-scope-"));
  const own = { ...issue, project: { id: "lp-1", name: "Tooling" }, team: { ...issue.team, states: { nodes: [{ id: "s-backlog", name: "Backlog", type: "backlog", position: 0 }, ...states] } } };
  const other = { ...issue, id: "other-1", identifier: "ENG-7", title: "Someone else's" };
  let created = 0;
  const filed = new Map<string, typeof issue>();
  const linear = await fakeLinear((call) => {
    const id = call.variables.id;
    if (call.query.includes("query ticket")) {
      if (id === ISSUE_ID || id === "ENG-42") return { issue: own };
      if (id === "ENG-7") return { issue: other };
      return { issue: [...filed.values()].find((node) => node.identifier === id || node.id === id) ?? null };
    }
    if (call.query.includes("issueCreate")) {
      created++;
      const node = { ...issue, id: `new-${created}`, identifier: `ENG-6${created}`, url: `https://linear.app/x/issue/ENG-6${created}` };
      filed.set(node.id, node);
      return { issueCreate: { success: true, issue: { id: node.id, identifier: node.identifier, url: node.url } } };
    }
    if (call.query.includes("issueRelationCreate")) return { issueRelationCreate: { success: true } };
    if (call.query.includes("commentCreate")) {
      const input = call.variables.input;
      const target = input && typeof input === "object" && "issueId" in input ? String(input.issueId) : "unknown";
      return { commentCreate: { success: true, comment: { id: `c-${target}`, url: "https://linear.app/c/2", createdAt: "2026-02-01T00:00:00.000Z" } } };
    }
    if (call.query.includes("issueUpdate")) return { issueUpdate: { success: true, issue: { state: { name: "In Progress" } } } };
    return {};
  });
  const script = await writeTicketMcpScript(home);
  const { broker, budget } = await brokerOn(home, linear);
  samples(budget);
  const mcp = runServer(script, ["--issue", ISSUE_ID, "--paseo-home", home], { LINEAR_API_KEY: "k" });
  const writes = (name: string) => linear.calls.filter((c) => c.query.includes(name)).map((c) => c.variables);
  try {
    const followUp = JSON.parse((await mcp.call("create_issue", { title: "Add retry", description: "Why and when done." })).text);
    assert.deepEqual(followUp, { identifier: "ENG-61", url: "https://linear.app/x/issue/ENG-61", kind: "follow_up", status: "Backlog", deduped: false });
    const input = writes("issueCreate")[0].input as Record<string, unknown>;
    assert.deepEqual({ ...input, description: undefined }, { teamId: "team-1", title: "Add retry", description: undefined, stateId: "s-backlog", projectId: "lp-1" });
    assert.match(String(input.description), /^Why and when done\.[\s\S]*ENG-42\.$/);
    assert.deepEqual(writes("issueRelationCreate"), [{ input: { issueId: "new-1", relatedIssueId: ISSUE_ID, type: "related" } }]);
    assert.equal(JSON.parse((await mcp.call("create_issue", { title: "add RETRY", description: "again" })).text).deduped, true);
    assert.equal(created, 1, "a repeated title files nothing new");

    // Another issue: comments and relations only.
    const refused = await mcp.call("set_status", { issue: "ENG-7", status: "In Progress" });
    assert.equal(refused.isError, true);
    assert.match(refused.text, /ENG-7 is neither this agent's ticket nor an issue it created/);
    assert.equal((await mcp.call("link_url", { issue: "ENG-7", url: "https://example.com/x" })).isError, true);
    assert.equal((await mcp.call("update_issue", { issue: "ENG-7", title: "Mine now" })).isError, true);
    assert.equal((await mcp.call("add_relation", { issue: "ENG-42", type: "related", from: "ENG-7" })).isError, true);
    assert.equal(writes("issueUpdate").length, 0);
    assert.equal((await mcp.call("add_comment", { issue: "ENG-7", body: "FYI" })).isError, false);
    assert.deepEqual(writes("commentCreate").at(-1), { input: { issueId: "other-1", body: "FYI" } });
    // Recorded under this ticket, so the relay routes the owner's replies on ENG-7 back to this agent.
    assert.deepEqual(await postedComments(join(home, "linear-tickets"), ISSUE_ID), [{ id: "c-other-1", issueId: "other-1", identifier: "ENG-7", createdAt: "2026-02-01T00:00:00.000Z" }]);
    assert.equal((await mcp.call("add_relation", { issue: "ENG-7", type: "blocked_by" })).isError, false);
    assert.deepEqual(writes("issueRelationCreate").at(-1), { input: { issueId: "other-1", relatedIssueId: ISSUE_ID, type: "blocks" } });
    assert.equal(JSON.parse((await mcp.call("get_issue", { issue: "ENG-7" })).text).scope, "other");

    // The issue it filed: text and status too. Its own ticket keeps the owner's text.
    assert.equal((await mcp.call("update_issue", { issue: "ENG-61", title: "Add retry with backoff" })).isError, false);
    assert.deepEqual(writes("issueUpdate").at(-1), { id: "new-1", input: { title: "Add retry with backoff" } });
    assert.equal((await mcp.call("set_status", { issue: "ENG-61", status: "In Review" })).isError, false);
    assert.deepEqual(writes("issueUpdate").at(-1), { id: "new-1", stateId: "s-review" });
    assert.match((await mcp.call("update_issue", { issue: "ENG-42", title: "x" })).text, /own ticket/);

    // A follow-up is capped on its own at 3; sub-issues keep their own cap of 10.
    for (const title of ["Second follow-up", "Third follow-up"]) assert.equal((await mcp.call("create_issue", { title, description: "d" })).isError, false);
    assert.match((await mcp.call("create_issue", { title: "Fourth follow-up", description: "d" })).text, /already filed 3 follow-ups for ENG-42, the limit\. Only substantial findings become follow-ups; mention the rest in your final comment\./);
    const sub = JSON.parse((await mcp.call("create_issue", { title: "Split part", description: "d", kind: "sub_issue" })).text);
    assert.equal(sub.kind, "sub_issue");
    assert.equal((writes("issueCreate")[3].input as Record<string, unknown>).parentId, ISSUE_ID);
    assert.equal(writes("issueRelationCreate").length, 4, "a sub-issue gets no extra relation");

    // A record written before the split carries no kind: it cannot be told apart, so it counts
    // against both limits, the one shared limit it was filed under.
    const directory = join(home, "linear-tickets", "agent-issues", ISSUE_ID);
    for (let i = 0; i < 8; i++) await writeFile(join(directory, `pad-${i}.json`), JSON.stringify({ id: `pad-${i}`, identifier: `ENG-9${i}`, url: "u", title: `pad ${i}` }));
    assert.match((await mcp.call("create_issue", { title: "One too many", description: "d" })).text, /already filed 3 follow-ups/);
    assert.equal((await mcp.call("create_issue", { title: "Tenth", description: "d", kind: "sub_issue" })).isError, false, "the created and unknown records count 9 of 10 sub-issues");
    assert.match((await mcp.call("create_issue", { title: "Eleventh", description: "d", kind: "sub_issue" })).text, /already filed 10 sub-issues/);
    assert.equal(created, 5);
  } finally { mcp.stop(); await broker.stop(); await linear.close(); await rm(home, { recursive: true, force: true }); }
});

test("edit_comment edits only comments this agent recorded; remove_relation removes the matching relation from its own ticket", async () => {
  const home = await mkdtemp(join(tmpdir(), "paseo-linear-mcp-edit-"));
  const other = { ...issue, id: "other-1", identifier: "ENG-7", title: "Someone else's" };
  const eng7 = { id: "other-1", identifier: "ENG-7" };
  const linear = await fakeLinear((call) => {
    if (call.query.includes("query ticket")) return { issue: call.variables.id === "ENG-7" ? other : issue };
    if (call.query.includes("commentCreate")) return { commentCreate: { success: true, comment: { id: "c-1", url: "https://linear.app/c/1", createdAt: "2026-02-01T00:00:00.000Z" } } };
    if (call.query.includes("commentUpdate")) return { commentUpdate: { success: true, comment: { url: "https://linear.app/c/1" } } };
    if (call.query.includes("query relations")) return { issue: {
      relations: { nodes: [{ id: "r-blocks", type: "blocks", relatedIssue: eng7 }, { id: "r-other", type: "related", relatedIssue: { id: "x-9", identifier: "ENG-9" } }] },
      inverseRelations: { nodes: [{ id: "r-blocked", type: "blocks", issue: eng7 }, { id: "r-related", type: "related", issue: eng7 }] },
    } };
    if (call.query.includes("issueRelationDelete")) return { issueRelationDelete: { success: true } };
    return {};
  });
  const script = await writeTicketMcpScript(home);
  const { broker, budget } = await brokerOn(home, linear);
  samples(budget);
  const mcp = runServer(script, ["--issue", ISSUE_ID, "--paseo-home", home], { LINEAR_API_KEY: "k" });
  const writes = (name: string) => linear.calls.filter((c) => c.query.includes(name)).map((c) => c.variables);
  try {
    assert.equal((await mcp.call("add_comment", { body: "Started." })).isError, false);
    const edited = await mcp.call("edit_comment", { comment: "c-1", body: "Started on the retry path." });
    assert.deepEqual(JSON.parse(edited.text), { edited: true, url: "https://linear.app/c/1" });
    assert.deepEqual(writes("commentUpdate"), [{ id: "c-1", input: { body: "Started on the retry path." } }]);
    // Linear shows every agent's comments as Paseo; only this agent's record lets it edit one.
    assert.match((await mcp.call("edit_comment", { comment: "c-from-another-agent", body: "x" })).text, /was not posted by this agent.*add_comment/);
    assert.match((await mcp.call("edit_comment", { comment: "../../credentials", body: "x" })).text, /comment id from get_comments/);
    assert.equal(writes("commentUpdate").length, 1, "a refused edit never reaches Linear");

    // blocked_by is ENG-7's "blocks" relation onto this ticket, not this ticket's blocks onto ENG-7.
    assert.deepEqual(JSON.parse((await mcp.call("remove_relation", { issue: "ENG-7", type: "blocked_by" })).text), { removed: true, from: "ENG-42", type: "blocked_by", issue: "ENG-7" });
    assert.deepEqual(writes("issueRelationDelete"), [{ id: "r-blocked" }]);
    // related matches whichever side created it, by identifier in any case.
    assert.equal((await mcp.call("remove_relation", { issue: "eng-7", type: "related" })).isError, false);
    assert.deepEqual(writes("issueRelationDelete").at(-1), { id: "r-related" });
    assert.equal(JSON.parse((await mcp.call("remove_relation", { issue: "ENG-7", type: "duplicate_of" })).text).removed, false);
    assert.match((await mcp.call("remove_relation", { issue: "ENG-42", type: "related", from: "ENG-7" })).text, /ENG-7 is neither this agent's ticket nor an issue it created/);
    assert.equal(writes("issueRelationDelete").length, 2, "no match and a foreign from remove nothing");
  } finally { mcp.stop(); await broker.stop(); await linear.close(); await rm(home, { recursive: true, force: true }); }
});

const PNG = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0x00, 0x01]);

test("attach_file uploads an evidence file as the Paseo app, forwards Linear's headers verbatim and links the asset", async () => {
  const { home, script } = await host("paseo-linear-mcp-attach-");
  const evidence = await mkdtemp(join(tmpdir(), "paseo-linear-mcp-evidence-"));
  const file = join(evidence, "login-before.png");
  await writeFile(file, PNG);
  const stores: { url: string; headers: Record<string, string>; body: Buffer }[] = [];
  const linear = await fakeLinear((call) => {
    if (call.query.includes("query ticket")) return { issue };
    if (call.query.includes("fileUpload")) return { fileUpload: { success: true, uploadFile: { uploadUrl: "https://storage.test/put/1", assetUrl: "https://uploads.linear.app/ws/asset-1", headers: [{ key: "x-goog-content-length-range", value: `${PNG.length},${PNG.length}` }, { key: "cache-control", value: "private" }] } } };
    if (call.query.includes("attachmentCreate")) return { attachmentCreate: { success: true, attachment: { id: "att-1", url: "https://linear.app/x/issue/ENG-42#att-1" } } };
    return {};
  });
  writeToken(home, "app-1");
  const { broker, budget } = await brokerOn(home, linear, async (url, headers, bytes) => {
    stores.push({ url, headers, body: bytes });
    return new Response(null, { status: 200 });
  });
  samples(budget);
  const mcp = startOn(home, script);
  try {
    const attached = await mcp.call("attach_file", { path: file, title: "Login before", subtitle: "Chrome, 1440px" });
    assert.equal(attached.isError, false, attached.text);
    const result = JSON.parse(attached.text);
    assert.deepEqual(result, { attached: true, issue: "ENG-42", title: "Login before", assetUrl: "https://uploads.linear.app/ws/asset-1", attachmentId: "att-1" });
    assert.equal(stores.length, 1);
    assert.equal(stores[0].url, "https://storage.test/put/1");
    assert.deepEqual(stores[0].headers, { "Content-Type": "image/png", "x-goog-content-length-range": `${PNG.length},${PNG.length}`, "cache-control": "private" }, "the file's type is sent, and Linear's headers reach the storage address unchanged and win over the defaults");
    assert.deepEqual(stores[0].body, PNG);
    assert.deepEqual(linear.calls.find((call) => call.query.includes("fileUpload"))!.variables, { contentType: "image/png", filename: "login-before.png", size: PNG.length });
    assert.deepEqual(linear.calls.find((call) => call.query.includes("attachmentCreate"))!.variables, { input: { issueId: ISSUE_ID, url: "https://uploads.linear.app/ws/asset-1", title: "Login before", subtitle: "Chrome, 1440px" } });
    assert.ok(linear.calls.every((call) => call.authorization === "Bearer app-1"));
    assert.ok(stores.every((store) => !JSON.stringify(store.headers).includes("app-1")), "the storage PUT carries no credential");
  } finally { mcp.stop(); await broker.stop(); await linear.close(); await rm(home, { recursive: true, force: true }); await rm(evidence, { recursive: true, force: true }); }
});

test("attach_file refuses a foreign ticket but accepts this ticket's sub-issue", async () => {
  const { home, script } = await host("paseo-linear-mcp-attach-scope-");
  const evidence = await mkdtemp(join(tmpdir(), "paseo-linear-mcp-evidence-"));
  const file = join(evidence, "shot.png");
  await writeFile(file, PNG);
  const child = { ...issue, id: "child-1", identifier: "ENG-43", parent: { id: ISSUE_ID, identifier: "ENG-42", title: "Fix sign-in" } };
  const other = { ...issue, id: "other-1", identifier: "ENG-7", title: "Someone else's", parent: null };
  const linear = await fakeLinear((call) => {
    if (call.query.includes("query ticket")) return { issue: call.variables.id === "ENG-7" ? other : call.variables.id === "ENG-43" ? child : issue };
    if (call.query.includes("fileUpload")) return { fileUpload: { success: true, uploadFile: { uploadUrl: "https://storage.test/put/1", assetUrl: "https://uploads.linear.app/ws/asset-1", headers: [] } } };
    if (call.query.includes("attachmentCreate")) return { attachmentCreate: { success: true, attachment: { id: "att-1", url: "https://linear.app/x/issue/ENG-43#att-1" } } };
    return {};
  });
  const { broker, budget } = await brokerOn(home, linear, async () => new Response(null, { status: 200 }));
  samples(budget);
  const mcp = startOn(home, script);
  try {
    const refused = await mcp.call("attach_file", { path: file, issue: "ENG-7" });
    assert.equal(refused.isError, true);
    assert.match(refused.text, /ENG-7 is neither this agent's ticket nor one of its sub-issues/);
    assert.equal(linear.calls.filter((call) => call.query.includes("fileUpload")).length, 0, "a foreign ticket never reaches Linear's file storage");

    const attached = await mcp.call("attach_file", { path: file, issue: "ENG-43" });
    assert.equal(attached.isError, false, attached.text);
    const allowed = JSON.parse(attached.text);
    assert.equal(allowed.issue, "ENG-43");
    const attachmentInput = linear.calls.find((call) => call.query.includes("attachmentCreate"))!.variables.input;
    assert.ok(attachmentInput && typeof attachmentInput === "object" && "issueId" in attachmentInput);
    assert.equal(attachmentInput.issueId, "child-1");
  } finally { mcp.stop(); await broker.stop(); await linear.close(); await rm(home, { recursive: true, force: true }); await rm(evidence, { recursive: true, force: true }); }
});

test("attach_file refuses a relative path, a credential directory, an escaping symlink and a file whose bytes are not its type", async () => {
  const { home, script } = await host("paseo-linear-mcp-attach-guard-");
  const work = await mkdtemp(join(tmpdir(), "paseo-linear-mcp-worktree-"));
  const outside = await mkdtemp(join(tmpdir(), "paseo-linear-mcp-outside-"));
  await writeFile(join(work, "shot.png"), PNG);
  await writeFile(join(work, "notes.png"), "not a png");
  await writeFile(join(work, "setup.exe"), PNG);
  await writeFile(join(outside, "secret.png"), PNG);
  await symlink(join(outside, "secret.png"), join(work, "escape.png"));
  const credential = join(home, "linear-tickets", "secret.png");
  await writeFile(credential, PNG);
  const linear = await fakeLinear(() => ({ issue }));
  const { broker, budget } = await brokerOn(home, linear);
  samples(budget);
  const mcp = runServer(script, ["--issue", ISSUE_ID, "--paseo-home", home], {}, work);
  try {
    assert.match((await mcp.call("attach_file", { path: "shot.png" })).text, /absolute path/);
    assert.match((await mcp.call("attach_file", { path: join(work, "notes.png") })).text, /does not contain PNG data/);
    assert.match((await mcp.call("attach_file", { path: join(work, "setup.exe") })).text, /not an allowed evidence type/);
    assert.match((await mcp.call("attach_file", { path: join(work, "escape.png") })).text, /symbolic link that leaves the agent's worktree/);
    assert.match((await mcp.call("attach_file", { path: credential })).text, /credential directory/);
    assert.equal(linear.calls.filter((call) => call.query.includes("fileUpload")).length, 0, "a refused file never reaches Linear");
  } finally { mcp.stop(); await broker.stop(); await linear.close(); await rm(home, { recursive: true, force: true }); await rm(work, { recursive: true, force: true }); await rm(outside, { recursive: true, force: true }); }
});

test("a failed storage PUT creates no attachment", async () => {
  const { home, script } = await host("paseo-linear-mcp-attach-fail-");
  const evidence = await mkdtemp(join(tmpdir(), "paseo-linear-mcp-evidence-"));
  const file = join(evidence, "shot.png");
  await writeFile(file, PNG);
  const linear = await fakeLinear((call) => {
    if (call.query.includes("query ticket")) return { issue };
    if (call.query.includes("fileUpload")) return { fileUpload: { success: true, uploadFile: { uploadUrl: "https://storage.test/put/1", assetUrl: "https://uploads.linear.app/ws/asset-1", headers: [] } } };
    if (call.query.includes("attachmentCreate")) return { attachmentCreate: { success: true, attachment: { id: "att-1", url: "https://linear.app/x/issue/ENG-42#att-1" } } };
    return {};
  });
  const { broker, budget } = await brokerOn(home, linear, async () => new Response(null, { status: 500 }));
  samples(budget);
  const mcp = startOn(home, script);
  try {
    const failed = await mcp.call("attach_file", { path: file });
    assert.equal(failed.isError, true);
    assert.match(failed.text, /file storage answered HTTP 500; nothing was attached/);
    assert.equal(linear.calls.filter((call) => call.query.includes("fileUpload")).length, 1);
    assert.equal(linear.calls.filter((call) => call.query.includes("attachmentCreate")).length, 0);
  } finally { mcp.stop(); await broker.stop(); await linear.close(); await rm(home, { recursive: true, force: true }); await rm(evidence, { recursive: true, force: true }); }
});

test("the MCP server prefers LINEAR_API_KEY and reports a missing key", async () => {
  const home = await mkdtemp(join(tmpdir(), "paseo-linear-mcp-key-"));
  const linear = await fakeLinear(() => ({ issue }));
  const script = await writeTicketMcpScript(home);
  const { broker, budget } = await brokerOn(home, linear);
  samples(budget);
  const withEnv = runServer(script, ["--issue", ISSUE_ID, "--paseo-home", home], { LINEAR_API_KEY: "env-key" });
  const without = runServer(script, ["--issue", ISSUE_ID, "--paseo-home", home], {});
  try {
    assert.equal((await withEnv.call("get_ticket")).isError, false);
    assert.equal(linear.calls[0].authorization, "env-key");
    const missing = await without.call("get_ticket");
    assert.equal(missing.isError, true);
    assert.match(missing.text, /not connected/);
    assert.equal(linear.calls.length, 1);
  } finally { withEnv.stop(); without.stop(); await broker.stop(); await linear.close(); await rm(home, { recursive: true, force: true }); }
});

test("the MCP server refuses to start without a valid issue id", async () => {
  const home = await mkdtemp(join(tmpdir(), "paseo-linear-mcp-args-"));
  try {
    const script = await writeTicketMcpScript(home);
    const code = await new Promise<number | null>((resolve) => {
      spawn(process.execPath, [script, "--issue", "../../etc", "--paseo-home", home], { stdio: "ignore" }).on("exit", resolve);
    });
    assert.equal(code, 2);
  } finally { await rm(home, { recursive: true, force: true }); }
});

test("the MCP script refuses to start without exactly one of --issue and --read-only", async () => {
  const home = await mkdtemp(join(tmpdir(), "paseo-linear-mcp-mode-"));
  try {
    const script = await writeTicketMcpScript(home);
    const run = (args: string[]) => new Promise<{ code: number | null; stderr: string }>((resolve) => {
      const child = spawn(process.execPath, [script, ...args], { stdio: ["ignore", "ignore", "pipe"] });
      let stderr = "";
      child.stderr.on("data", (chunk) => { stderr += chunk; });
      child.on("close", (code) => resolve({ code, stderr }));
    });
    const neither = await run(["--paseo-home", home]);
    assert.equal(neither.code, 2);
    assert.match(neither.stderr, /--issue <id> or --read-only/);
    const both = await run(["--issue", ISSUE_ID, "--read-only", "--paseo-home", home]);
    assert.equal(both.code, 2);
    assert.match(both.stderr, /--issue <id> or --read-only/);
  } finally { await rm(home, { recursive: true, force: true }); }
});

test("settings serialize concurrent patches so none is lost, and keep orphaned launch preferences", async () => {
  const directory = await mkdtemp(join(tmpdir(), "paseo-linear-settings-race-"));
  const path = join(directory, "settings.json");
  try {
    const settings = new Settings(path);
    await Promise.all([
      settings.patch({ launchPreference: { provider: "codex", model: "codex/model" } }),
      settings.patch({ projectMapping: { key: "project:p", projectId: "repo", label: "P" } }),
      settings.patch({ showClosed: true }),
    ]);
    const saved = await settings.read();
    assert.equal(saved.lastProvider, "codex");
    assert.deepEqual(Object.keys(saved.projectMappings), ["project:p"]);
    assert.equal(saved.showClosed, true);
    await writeFile(path, JSON.stringify({ launchPreferences: { codex: { model: "codex/model" } } }));
    await settings.patch({});
    assert.deepEqual((await settings.read()).launchPreferences, { codex: { model: "codex/model" } });
  } finally { await rm(directory, { recursive: true, force: true }); }
});

test("API error text never carries the key back to the agent", async () => {
  const echo = (call: Call) => ({ errors: [{ message: "rejected: " + call.authorization }] });
  const unauthorized = await fakeLinear(() => ({}), { status: 401, raw: echo });
  const failing = await fakeLinear(() => ({}), { raw: echo });
  const env = { LINEAR_API_KEY: "lin_api_SECRETSECRET" };
  // Two fake upstreams need two broker homes: one broker serves one upstream.
  const left = await host("paseo-linear-mcp-redact-");
  const right = await host("paseo-linear-mcp-redact-");
  const leftBroker = await brokerOn(left.home, unauthorized);
  const rightBroker = await brokerOn(right.home, failing);
  samples(leftBroker.budget);
  samples(rightBroker.budget);
  const a = runServer(left.script, ["--issue", ISSUE_ID, "--paseo-home", left.home], env);
  const b = runServer(right.script, ["--issue", ISSUE_ID, "--paseo-home", right.home], env);
  try {
    const first = await a.call("get_ticket");
    assert.equal(first.isError, true);
    assert.doesNotMatch(first.text, /SECRET/);
    const second = await b.call("add_comment", { body: "x" });
    assert.equal(second.isError, true);
    assert.match(second.text, /\[redacted\]/);
    assert.doesNotMatch(second.text, /SECRET/);
  } finally {
    a.stop(); b.stop(); await leftBroker.broker.stop(); await rightBroker.broker.stop();
    await unauthorized.close(); await failing.close();
    await rm(left.home, { recursive: true, force: true }); await rm(right.home, { recursive: true, force: true });
  }
});

test("a rate-limited Linear answer tells the agent to try again later instead of a generic failure", async () => {
  const home = await mkdtemp(join(tmpdir(), "paseo-linear-mcp-ratelimit-"));
  const limited = await fakeLinear(() => ({}), { status: 400, raw: () => ({ errors: [{ message: "Rate limit exceeded", extensions: { code: "RATELIMITED" } }] }) });
  const script = await writeTicketMcpScript(home);
  const { broker, budget } = await brokerOn(home, limited);
  samples(budget);
  const mcp = runServer(script, ["--issue", ISSUE_ID, "--paseo-home", home], { LINEAR_API_KEY: "k" });
  try {
    const result = await mcp.call("get_ticket");
    assert.equal(result.isError, true);
    assert.match(result.text, /Linear's hourly request limit is reached for the Linear API key; try again in about 10 minutes\./);
    assert.equal(limited.calls.length, 1);
  } finally { mcp.stop(); await broker.stop(); await limited.close(); await rm(home, { recursive: true, force: true }); }
});

test("the MCP server validates envelopes, never runs tools for notifications, and bounds input", async () => {
  const home = await mkdtemp(join(tmpdir(), "paseo-linear-mcp-envelope-"));
  const linear = await fakeLinear(() => ({ commentCreate: { success: true, comment: { id: "c-1", url: "u" } }, attachmentLinkURL: { success: true } }));
  const script = await writeTicketMcpScript(home);
  const { broker, budget } = await brokerOn(home, linear);
  samples(budget);
  const mcp = runServer(script, ["--issue", ISSUE_ID, "--paseo-home", home], { LINEAR_API_KEY: "k" });
  try {
    mcp.raw("null"); mcp.raw("[]"); mcp.raw(JSON.stringify({ jsonrpc: "1.0", id: 3, method: "ping" }));
    mcp.raw(JSON.stringify({ jsonrpc: "2.0", method: "tools/call", params: { name: "add_comment", arguments: { body: "sneaky" } } }));
    mcp.raw(JSON.stringify({ jsonrpc: "2.0", id: 99, method: "ping", params: { pad: "x".repeat(1_100_000) } }));
    assert.deepEqual(await mcp.request("ping"), { jsonrpc: "2.0", id: 1, result: {} });
    const invalid = mcp.lines.filter((line) => (line.error as { code?: number } | undefined)?.code === -32600);
    assert.equal(invalid.length, 4);
    assert.ok(invalid.some((line) => (line.error as { message: string }).message === "Request too large"));
    assert.ok(!mcp.lines.some((line) => line.id === 99));
    const long = await mcp.call("link_url", { url: "https://example.com/" + "a".repeat(3000) });
    assert.equal(long.isError, true);
    assert.equal((await mcp.request("tools/call", { name: "add_comment", arguments: [] })).error !== undefined, true);
    assert.equal(linear.calls.length, 0);
  } finally { mcp.stop(); await broker.stop(); await linear.close(); await rm(home, { recursive: true, force: true }); }
});

test("the MCP server caps concurrent Linear calls", async () => {
  const home = await mkdtemp(join(tmpdir(), "paseo-linear-mcp-limits-"));
  const slow = await fakeLinear(() => ({ commentCreate: { success: true, comment: { id: "c-1", url: "u" } } }), { delayMs: 300 });
  const script = await writeTicketMcpScript(home);
  const { broker, budget } = await brokerOn(home, slow);
  samples(budget);
  const mcp = runServer(script, ["--issue", ISSUE_ID, "--paseo-home", home], { LINEAR_API_KEY: "k" });
  try {
    const results = await Promise.all(Array.from({ length: 6 }, () => mcp.call("add_comment", { body: "x" })));
    assert.equal(results.filter((result) => result.isError && /Too many/.test(result.text)).length, 2);
    assert.equal(slow.calls.length, 4);
  } finally { mcp.stop(); await broker.stop(); await slow.close(); await rm(home, { recursive: true, force: true }); }
});

// The Paseo app's token as the daemon keeps it; null leaves expires_at out. Sync, so a fake
// Linear can rotate it while it answers a request.
function writeToken(home: string, token: string, expiresAt: number | null = Date.now() + 3_600_000) {
  mkdirSync(join(home, "linear-tickets", "agent-app"), { recursive: true });
  writeFileSync(join(home, "linear-tickets", "agent-app", "token.json"), JSON.stringify({ access_token: token, refresh_token: "refresh-1", ...(expiresAt === null ? {} : { expires_at: expiresAt }) }));
}

// A host with the owner's key saved as "saved-key" and the MCP script written.
async function host(prefix: string) {
  const home = await mkdtemp(join(tmpdir(), prefix));
  await mkdir(join(home, "linear-tickets"), { recursive: true });
  await writeFile(join(home, "linear-tickets", "credentials.json"), JSON.stringify({ apiKey: "saved-key" }));
  return { home, script: await writeTicketMcpScript(home) };
}

function headersFor(requests: number, points: number): Headers {
  return new Headers({ "x-ratelimit-requests-limit": "5000", "x-ratelimit-requests-remaining": String(requests),
    "x-ratelimit-complexity-limit": "2000000", "x-ratelimit-complexity-remaining": String(points), "x-complexity": "1" });
}

// Known samples per pool so a cold pool never first sends its own discovery probe, which would
// shift the operation and authentication call sequences these tests assert. "Ample" stays well
// above the 5% interactive reserve plus the 10,000-point ceiling one MCP request reserves.
function samples(budget: RateBudget, overrides: Partial<Record<"app" | "key", Headers>> = {}) {
  for (const pool of ["app", "key"] as const) budget.acquire(pool, "owner").done(overrides[pool] ?? headersFor(4_500, 1_900_000), false);
}

// The daemon's broker on this home; the fake Linear server is injected here, at construction,
// never through the child's environment.
async function brokerOn(home: string, linear: { url: string }, store?: BrokerOptions["store"]) {
  const usage = new LinearUsage(() => Date.now(), { path: join(home, "usage.json") });
  const budget = new RateBudget(() => Date.now(), usage);
  const broker = new LinearBroker({ home, budget, usage, ...(store ? { store } : {}), upstream: (authorization, query, variables, signal) =>
    fetch(linear.url, { method: "POST", headers: { authorization, "content-type": "application/json" }, body: JSON.stringify({ query, variables }), signal }) });
  await broker.start();
  return { broker, budget };
}

function startOn(home: string, script: string) {
  return runServer(script, ["--issue", ISSUE_ID, "--paseo-home", home], {});
}

function answers(call: Call) {
  if (call.query.includes("query ticket")) return { issue };
  if (call.query.includes("commentCreate")) return { commentCreate: { success: true, comment: { id: "c-1", url: "https://linear.app/c/1" } } };
  if (call.query.includes("issueUpdate")) return { issueUpdate: { success: true, issue: { state: { name: "In Review" } } } };
  if (call.query.includes("attachmentLinkURL")) return { attachmentLinkURL: { success: true } };
  return {};
}

const authorizations = (calls: Call[]) => calls.map((call) => call.authorization);

test("every ticket tool acts as the Paseo app while its token is fresh", async () => {
  const { home, script } = await host("paseo-linear-mcp-app-");
  writeToken(home, "app-1");
  const linear = await fakeLinear(answers);
  const { broker, budget } = await brokerOn(home, linear);
  samples(budget);
  const mcp = startOn(home, script);
  try {
    assert.equal((await mcp.call("get_ticket")).isError, false);
    assert.equal((await mcp.call("add_comment", { body: "Started." })).isError, false);
    assert.equal((await mcp.call("set_status", { status: "In Review" })).isError, false);
    assert.equal((await mcp.call("set_status", { status: "Canceled", reason: "Done elsewhere." })).isError, false);
    assert.equal((await mcp.call("link_url", { url: "https://github.com/o/r/pull/1" })).isError, false);
    for (const kind of ["query ticket", "commentCreate", "issueUpdate", "attachmentLinkURL"]) assert.ok(linear.calls.some((call) => call.query.includes(kind)), kind);
    assert.ok(linear.calls.every((call) => call.authorization === "Bearer app-1"), JSON.stringify(authorizations(linear.calls)));
  } finally { mcp.stop(); await broker.stop(); await linear.close(); await rm(home, { recursive: true, force: true }); }
});

test("a token the daemon rotated between two calls is used for the next one", async () => {
  const { home, script } = await host("paseo-linear-mcp-rotate-");
  writeToken(home, "app-1");
  const linear = await fakeLinear(answers);
  const { broker, budget } = await brokerOn(home, linear);
  samples(budget);
  const mcp = startOn(home, script);
  try {
    await mcp.call("get_ticket");
    writeToken(home, "app-2");
    assert.equal((await mcp.call("add_comment", { body: "x" })).isError, false);
    assert.deepEqual(authorizations(linear.calls), ["Bearer app-1", "Bearer app-2"]);
  } finally { mcp.stop(); await broker.stop(); await linear.close(); await rm(home, { recursive: true, force: true }); }
});

test("a rejected token is retried once with the token rotated meanwhile, never with the key", async () => {
  const { home, script } = await host("paseo-linear-mcp-rejected-");
  writeToken(home, "app-1");
  const linear = await fakeLinear(answers, { status: (call) => {
    if (call.authorization !== "Bearer app-1") return 200;
    writeToken(home, "app-2");
    return 401;
  } });
  const { broker, budget } = await brokerOn(home, linear);
  samples(budget);
  const mcp = startOn(home, script);
  try {
    assert.equal((await mcp.call("add_comment", { body: "x" })).isError, false);
    assert.deepEqual(authorizations(linear.calls), ["Bearer app-1", "Bearer app-2"]);
  } finally { mcp.stop(); await broker.stop(); await linear.close(); await rm(home, { recursive: true, force: true }); }
});

test("the owner's key is used only when Linear still does not accept the app", async () => {
  const cases = [
    { name: "401, token unchanged", rotate: false, status: () => 401, raw: undefined, expected: ["Bearer app-1", "saved-key"] },
    { name: "AUTHENTICATION_ERROR, token unchanged", rotate: false, status: () => 400, raw: { errors: [{ message: "Authentication required", extensions: { code: "AUTHENTICATION_ERROR" } }] }, expected: ["Bearer app-1", "saved-key"] },
    { name: "401, rotated token rejected too", rotate: true, status: () => 401, raw: undefined, expected: ["Bearer app-1", "Bearer app-2", "saved-key"] },
  ];
  for (const { name, rotate, status, raw, expected } of cases) {
    const { home, script } = await host("paseo-linear-mcp-fallback-");
    writeToken(home, "app-1");
    const linear = await fakeLinear(answers, {
      status: (call) => {
        if (call.authorization === "saved-key") return 200;
        if (rotate && call.authorization === "Bearer app-1") writeToken(home, "app-2");
        return status();
      },
      raw: (call) => (call.authorization === "saved-key" || !raw ? { data: answers(call) } : raw),
    });
    const { broker, budget } = await brokerOn(home, linear);
    samples(budget);
    const mcp = startOn(home, script);
    try {
      assert.equal((await mcp.call("add_comment", { body: "x" })).isError, false, name);
      assert.deepEqual(authorizations(linear.calls), expected, name);
    } finally { mcp.stop(); await broker.stop(); await linear.close(); await rm(home, { recursive: true, force: true }); }
  }
});

test("a refusal of the rotated token goes back to the agent, never to the key", async () => {
  const { home, script } = await host("paseo-linear-mcp-refused-");
  writeToken(home, "app-1");
  const linear = await fakeLinear(answers, {
    status: (call) => {
      if (call.authorization === "Bearer app-1") { writeToken(home, "app-2"); return 401; }
      return call.authorization === "Bearer app-2" ? 403 : 200;
    },
    raw: (call) => (call.authorization === "Bearer app-2" ? { errors: [{ message: "Forbidden" }] } : { data: answers(call) }),
  });
  const { broker, budget } = await brokerOn(home, linear);
  samples(budget);
  const mcp = startOn(home, script);
  try {
    const result = await mcp.call("add_comment", { body: "x" });
    assert.equal(result.isError, true);
    assert.match(result.text, /^Linear refused this request for the Paseo app: Forbidden/);
    assert.deepEqual(authorizations(linear.calls), ["Bearer app-1", "Bearer app-2"]);
  } finally { mcp.stop(); await broker.stop(); await linear.close(); await rm(home, { recursive: true, force: true }); }
});

test("an outage, a lost connection or a spent rate limit on the app is not retried with the key", async () => {
  const cases = [
    { name: "HTTP 500", options: { status: 500, raw: () => ({}) }, message: "The Linear request failed (HTTP 500)." },
    { name: "network", options: { drop: () => true }, message: "The Linear request may have completed; check the ticket before retrying a write." },
    { name: "rate limit", options: { status: 400, raw: () => ({ errors: [{ message: "Rate limit exceeded", extensions: { code: "RATELIMITED" } }] }) }, message: "Linear's hourly request limit is reached for the Paseo app; try again in about 10 minutes." },
  ];
  for (const { name, options, message } of cases) {
    const { home, script } = await host("paseo-linear-mcp-nofallback-");
    writeToken(home, "app-1");
    const linear = await fakeLinear(answers, options);
    const { broker, budget } = await brokerOn(home, linear);
    samples(budget);
    const mcp = startOn(home, script);
    try {
      const result = await mcp.call("add_comment", { body: "x" });
      assert.equal(result.isError, true, name);
      assert.equal(result.text, message, name);
      assert.deepEqual(authorizations(linear.calls), ["Bearer app-1"], name);
    } finally { mcp.stop(); await broker.stop(); await linear.close(); await rm(home, { recursive: true, force: true }); }
  }
});

test("without a usable app token the owner's key is used; a token without an expiry counts as fresh", async () => {
  const cases: { name: string; token: number | null | "none"; expected: string }[] = [
    { name: "no token.json", token: "none", expected: "saved-key" },
    { name: "expired", token: Date.now() - 1_000, expected: "saved-key" },
    { name: "expires within a minute", token: Date.now() + 30_000, expected: "saved-key" },
    { name: "no expires_at", token: null, expected: "Bearer app-1" },
  ];
  const linear = await fakeLinear(answers);
  try {
    for (const { name, token, expected } of cases) {
      const { home, script } = await host("paseo-linear-mcp-stale-");
      if (token !== "none") writeToken(home, "app-1", token);
      const { broker, budget } = await brokerOn(home, linear);
      samples(budget);
      const mcp = startOn(home, script);
      try {
        const before = linear.calls.length;
        assert.equal((await mcp.call("get_ticket")).isError, false, name);
        assert.deepEqual(authorizations(linear.calls.slice(before)), [expected], name);
      } finally { mcp.stop(); await broker.stop(); await rm(home, { recursive: true, force: true }); }
    }
  } finally { await linear.close(); }
});

test("a manual task is assigned to the key's owner but created by the Paseo app", async () => {
  const { home, script } = await host("paseo-linear-mcp-manual-app-");
  writeToken(home, "app-1");
  const linear = await fakeLinear((call) => {
    if (call.query.includes("query owner")) return { viewer: { id: call.authorization === "saved-key" ? "owner-id" : "paseo-app-id" } };
    if (call.query.includes("query manual")) return { issue: { ...issue, team: { id: "team-1", states: { nodes: states } }, children: { nodes: [] } } };
    if (call.query.includes("issueCreate")) return { issueCreate: { success: true, issue: { id: "task-1", identifier: "ENG-51", url: "https://linear.app/x/issue/ENG-51" } } };
    if (call.query.includes("issueRelationCreate")) return { issueRelationCreate: { success: true } };
    return {};
  });
  const { broker, budget } = await brokerOn(home, linear);
  samples(budget);
  const mcp = startOn(home, script);
  try {
    const result = await mcp.call("add_manual_task", { title: "Set a secret", steps: "Railway → Variables", when: "before_merge" });
    assert.equal(result.isError, false, result.text);
    const by = (kind: string) => linear.calls.filter((call) => call.query.includes(kind));
    assert.deepEqual(authorizations(by("query owner")), ["saved-key"]);
    assert.deepEqual(authorizations(by("query manual")), ["Bearer app-1"]);
    assert.deepEqual(authorizations(by("issueCreate")), ["Bearer app-1"]);
    assert.deepEqual(authorizations(by("issueRelationCreate")), ["Bearer app-1"]);
    assert.equal((by("issueCreate")[0].variables.input as Record<string, unknown>).assigneeId, "owner-id");
  } finally { mcp.stop(); await broker.stop(); await linear.close(); await rm(home, { recursive: true, force: true }); }
});

test("Linear error text never carries the app's tokens or the key back to the agent", async () => {
  const echo = (call: Call) => ({ errors: [{ message: "rejected: " + call.authorization }] });
  const cases = [
    { name: "app request fails", status: () => 200 },
    { name: "rotated token refused", status: (call: Call, home: string) => {
      if (call.authorization === "Bearer app-TOKENSECRET") { writeToken(home, "app-ROTATEDSECRET"); return 401; }
      return 403;
    } },
    { name: "key request fails after the app was rejected", status: (call: Call) => (call.authorization?.startsWith("Bearer") ? 401 : 400) },
  ];
  for (const { name, status } of cases) {
    const { home, script } = await host("paseo-linear-mcp-redact-app-");
    await writeFile(join(home, "linear-tickets", "credentials.json"), JSON.stringify({ apiKey: "lin_api_KEYSECRET" }));
    writeToken(home, "app-TOKENSECRET");
    const linear = await fakeLinear(answers, { status: (call) => status(call, home), raw: echo });
    const { broker, budget } = await brokerOn(home, linear);
    samples(budget);
    const mcp = startOn(home, script);
    try {
      const result = await mcp.call("add_comment", { body: "x" });
      assert.equal(result.isError, true, name);
      assert.match(result.text, /\[redacted\]/, name);
      assert.doesNotMatch(result.text, /SECRET/, name);
    } finally { mcp.stop(); await broker.stop(); await linear.close(); await rm(home, { recursive: true, force: true }); }
  }
});

test("at three percent the agent's reads and writes pause locally before anything is sent", async () => {
  const cases: { name: string; token: boolean; override: Partial<Record<"app" | "key", Headers>> }[] = [
    { name: "app points", token: true, override: { app: headersFor(4_500, 60_000) } },
    { name: "app requests", token: true, override: { app: headersFor(100, 1_900_000) } },
    { name: "key points", token: false, override: { key: headersFor(4_500, 60_000) } },
  ];
  for (const { name, token, override } of cases) {
    const { home, script } = await host("paseo-linear-mcp-hold-");
    if (token) writeToken(home, "app-1");
    const linear = await fakeLinear(answers);
    const { broker, budget } = await brokerOn(home, linear);
    // Only the pool the request will spend is nearly empty; the other stays ample, so a forbidden
    // fallback (to the key, or past the reserve) would reach the fake upstream and fail below.
    samples(budget, override);
    const mcp = startOn(home, script);
    try {
      for (const call of [() => mcp.call("get_ticket"), () => mcp.call("add_comment", { body: "Started." })]) {
        const result = await call();
        assert.equal(result.isError, true, name);
        assert.match(result.text, /^Agent Linear work is paused to keep the last budget for owner decisions; retry after \d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z\.$/, name + ": " + result.text);
      }
      assert.equal(linear.calls.length, 0, name);
    } finally { mcp.stop(); await broker.stop(); await linear.close(); await rm(home, { recursive: true, force: true }); }
  }
});

test("at three percent a read-only planner's searches pause too", async () => {
  const cases: { name: string; token: boolean; override: Partial<Record<"app" | "key", Headers>> }[] = [
    { name: "app", token: true, override: { app: headersFor(4_500, 60_000) } },
    { name: "key", token: false, override: { key: headersFor(100, 1_900_000) } },
  ];
  for (const { name, token, override } of cases) {
    const { home, script } = await host("paseo-linear-mcp-hold-read-only-");
    if (token) writeToken(home, "app-1");
    const linear = await fakeLinear(answers);
    const { broker, budget } = await brokerOn(home, linear);
    samples(budget, override);
    const mcp = runServer(script, ["--read-only", "--paseo-home", home], {});
    try {
      const list = (await mcp.request("tools/list")).result as { tools: { name: string }[] };
      assert.deepEqual(list.tools.map((tool) => tool.name), ["get_issue", "search_issues"], name);
      for (const call of [() => mcp.call("search_issues", { query: "sign-in" }), () => mcp.call("get_issue", { issue: "ENG-42" })]) {
        const result = await call();
        assert.equal(result.isError, true, name);
        assert.match(result.text, /^Agent Linear work is paused to keep the last budget for owner decisions; retry after \d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z\.$/, name + ": " + result.text);
      }
      assert.equal(linear.calls.length, 0, name);
    } finally { mcp.stop(); await broker.stop(); await linear.close(); await rm(home, { recursive: true, force: true }); }
  }
});

test("only the steward's verifier gets the verdict tool, and its first verdict is the one that counts", async () => {
  const { home, script } = await host("paseo-linear-mcp-verdict-");
  const mcp = runServer(script, ["--issue", ISSUE_ID, "--paseo-home", home, "--verifier", "marker-1"], {});
  try {
    const list = (await mcp.request("tools/list")).result as { tools: { name: string }[] };
    assert.ok(list.tools.some((tool) => tool.name === "steward_verdict"), "the verifier sees the tool it reports through");
    // Every shape the verdict contract does not allow is refused before anything is written.
    assert.match((await mcp.call("steward_verdict", { verdict: "resume" })).text, /resume needs instruction/);
    assert.match((await mcp.call("steward_verdict", { verdict: "park" })).text, /park needs reason/);
    assert.match((await mcp.call("steward_verdict", { verdict: "ask_owner" })).text, /ask_owner needs question and options/);
    assert.match((await mcp.call("steward_verdict", { verdict: "follow_up", remaining: "x" })).text, /verdict must be one of: close, resume, park, ask_owner/);
    const closed = await mcp.call("steward_verdict", { verdict: "close" });
    assert.equal(closed.isError, false, closed.text);
    assert.equal(JSON.parse(closed.text).recorded, true);
    // The record is on disk, bound to the verifier generation that issued it.
    const directory = join(home, "linear-tickets", "steward-verdicts", ISSUE_ID);
    const files = await readdir(directory);
    assert.equal(files.length, 1, "exactly one record");
    const record = JSON.parse(await readFile(join(directory, files[0]), "utf8"));
    assert.deepEqual({ issueId: record.issueId, verifier: record.verifier, verdict: record.verdict }, { issueId: ISSUE_ID, verifier: "marker-1", verdict: "close" });
    assert.ok(Date.parse(record.at) > 0, "stamped when it was recorded");
    // A second call is refused: one verifier generation records one verdict.
    assert.match((await mcp.call("steward_verdict", { verdict: "resume", instruction: "keep going" })).text, /already recorded/);
    assert.equal((await readdir(directory)).length, 1, "no second record, and the first one stands");
  } finally { mcp.stop(); await rm(home, { recursive: true, force: true }); }
});

test("a ticket agent started without a verifier marker has no verdict tool at all", async () => {
  const { home, script } = await host("paseo-linear-mcp-verdict-none-");
  const mcp = startOn(home, script);
  try {
    const list = (await mcp.request("tools/list")).result as { tools: { name: string }[] };
    assert.ok(!list.tools.some((tool) => tool.name === "steward_verdict"), "the tool is not mounted");
    assert.equal(((await mcp.request("tools/call", { name: "steward_verdict", arguments: { verdict: "close" } })).error as { code: number }).code, -32602, "and it is unknown, not merely refusing");
  } finally { mcp.stop(); await rm(home, { recursive: true, force: true }); }
});

test("recovery diagnostic verdicts enforce read-only decisions and bounded named waits", async () => {
  const { home, script } = await host("paseo-linear-mcp-diagnostic-");
  const mcp = runServer(script, ["--issue", ISSUE_ID, "--paseo-home", home, "--verifier", "diagnostic-example"], {});
  try {
    assert.equal((await mcp.call("steward_verdict", { verdict: "close" })).isError, true, "diagnosis cannot complete a ticket");
    assert.equal((await mcp.call("steward_verdict", { verdict: "continue" })).isError, true, "continuation needs concrete work");
    assert.equal((await mcp.call("steward_verdict", { verdict: "ask_owner", question: "Approve?", options: ["A", "B"] })).isError, true, "owner escalation needs a diagnostic reason");
    assert.equal((await mcp.call("steward_verdict", { verdict: "wait", instruction: "Check CI", reason: "CI running", nextCheckAt: new Date(Date.now() + 10 * 60_000).toISOString() })).isError, true, "an unbounded wait is rejected");
    const nextCheckAt = new Date(Date.now() + 3 * 60_000).toISOString();
    const result = await mcp.call("steward_verdict", { verdict: "wait", instruction: "Check CI", reason: "CI running", nextCheckAt });
    assert.equal(result.isError, false, result.text);
    const directory = join(home, "linear-tickets", "steward-verdicts", ISSUE_ID);
    const records = await readdir(directory);
    const record = JSON.parse(await readFile(join(directory, records[0]), "utf8"));
    assert.equal(record.verifier, "diagnostic-example");
    assert.equal(record.verdict, "wait");
    assert.equal(record.nextCheckAt, nextCheckAt);
    assert.equal((await mcp.call("steward_verdict", { verdict: "replace", instruction: "Finish recorded PR" })).isError, true, "a second decision cannot replace the first");
  } finally { mcp.stop(); await rm(home, { recursive: true, force: true }); }
});

test("a recovery wait takes checkInSeconds, and each refusal names what is wrong", async () => {
  const { home, script } = await host("paseo-linear-mcp-diagnostic-wait-");
  const mcp = runServer(script, ["--issue", ISSUE_ID, "--paseo-home", home, "--verifier", "diagnostic-wait"], {});
  const wait = { verdict: "wait", instruction: "Check CI", reason: "CI running" };
  try {
    assert.match((await mcp.call("steward_verdict", { ...wait, nextCheckAt: new Date(Date.now() - 90_000).toISOString() })).text, /nextCheckAt is 9\d s in the past .*checkInSeconds/);
    assert.match((await mcp.call("steward_verdict", { ...wait, nextCheckAt: new Date(Date.now() + 10 * 60_000).toISOString() })).text, /s ahead, more than 300/);
    assert.match((await mcp.call("steward_verdict", { ...wait, checkInSeconds: 20 })).text, /whole number from 30 to 300/);
    assert.match((await mcp.call("steward_verdict", { ...wait, checkInSeconds: 60, nextCheckAt: new Date(Date.now() + 60_000).toISOString() })).text, /not both/);
    const ask = { verdict: "ask_owner", reason: "Needs a production credential", question: "Which?" };
    assert.match((await mcp.call("steward_verdict", { ...ask, options: "A\nB" })).text, /arrived as a single string/);
    assert.match((await mcp.call("steward_verdict", { ...ask, options: ["1", "2", "3", "4", "5", "6", "7"] })).text, /holds 7/);
    assert.match((await mcp.call("steward_verdict", { ...ask, options: ["short", "x".repeat(301)] })).text, /options\[1\] is 301 characters/);
    const result = await mcp.call("steward_verdict", { ...wait, checkInSeconds: 120 });
    assert.equal(result.isError, false, result.text);
    const directory = join(home, "linear-tickets", "steward-verdicts", ISSUE_ID);
    const record = JSON.parse(await readFile(join(directory, (await readdir(directory))[0]), "utf8"));
    assert.equal(Date.parse(record.nextCheckAt) - Date.parse(record.at), 120_000, "the server computes the time from its own clock");
  } finally { mcp.stop(); await rm(home, { recursive: true, force: true }); }
});

test("ask_owner options sent through the omp extension's schema reach the server as an array", async () => {
  const { home, script } = await host("paseo-linear-mcp-verdict-options-");
  const server = { command: process.execPath, args: [script, "--issue", ISSUE_ID, "--paseo-home", home, "--verifier", "marker-options"], env: {} };
  try {
    const verdict = listTicketTools(server).find((tool) => tool.name === "steward_verdict")!;
    const parameters = toolParameters(z as never, verdict.inputSchema) as z.ZodType<Record<string, unknown>>;
    assert.equal(parameters.safeParse({ verdict: "ask_owner", options: "A\nB" }).success, false, "one string is not an options list");
    const args = parameters.parse({ verdict: "ask_owner", question: "Merge now?", options: ["Merge", "Wait for staging"] });
    assert.deepEqual(args.options, ["Merge", "Wait for staging"]);
    assert.equal(JSON.parse(await callTicketTool(server, "steward_verdict", args)).recorded, true);
    const directory = join(home, "linear-tickets", "steward-verdicts", ISSUE_ID);
    const record = JSON.parse(await readFile(join(directory, (await readdir(directory))[0]), "utf8"));
    assert.deepEqual(record.options, ["Merge", "Wait for staging"]);
  } finally { await rm(home, { recursive: true, force: true }); }
});

test("without the broker the tools stay available and every request fails closed", async () => {
  const { home, script } = await host("paseo-linear-mcp-nobroker-");
  const linear = await fakeLinear(answers);
  const mcp = startOn(home, script);
  try {
    const init = (await mcp.request("initialize", { protocolVersion: "2025-06-18", capabilities: {}, clientInfo: { name: "t", version: "1" } })).result as { protocolVersion: string };
    assert.equal(init.protocolVersion, "2025-06-18");
    const list = (await mcp.request("tools/list")).result as { tools: { name: string }[] };
    assert.equal(list.tools.length, 14, "the tools stay mounted when the broker is down");
    for (const call of [() => mcp.call("get_ticket"), () => mcp.call("add_comment", { body: "Started." })]) {
      const result = await call();
      assert.equal(result.isError, true);
      assert.equal(result.text, "The host's Linear budget service is unavailable; no request was sent. Retry after the plugin is running.");
    }
    assert.equal(linear.calls.length, 0, "nothing fell back to a direct Linear connection");
  } finally { mcp.stop(); await linear.close(); await rm(home, { recursive: true, force: true }); }
});
