import assert from "node:assert/strict";
import test from "node:test";
import type { PaseoApi } from "@getpaseo/client";
import type { PluginSessionOpenRequest } from "@getpaseo/plugin/server";
import { sessionPrepare } from "./session-open";

// Plannotator answers only Host names it knows; a review opened through `tailscale serve` arrives
// under this host's MagicDNS name, so every session that gets the review hook must allow it.
const HOST = "agents-hh.tail5efd6b.ts.net";
const BROWSER = "/home/me/.paseo/linear-tickets/plannotator/open";

function request(env: Record<string, string> = {}): PluginSessionOpenRequest {
  return { agentId: "agent-1", workspaceId: null, provider: "omp", cwd: "/repo/wt", reason: "create", purpose: "interactive", env } as PluginSessionOpenRequest;
}

const paseo = { agents: { ref: () => ({ refresh: async () => ({ agent: { labels: {} } }) }) } } as unknown as PaseoApi;

async function envFor(options: { browser?: string | null; tailnet?: string | null; env?: Record<string, string>; daemon?: string }) {
  const saved = process.env.PLANNOTATOR_ALLOWED_HOSTS;
  if (options.daemon === undefined) delete process.env.PLANNOTATOR_ALLOWED_HOSTS; else process.env.PLANNOTATOR_ALLOWED_HOSTS = options.daemon;
  try {
    const prepare = sessionPrepare({
      attach: () => {},
      plannotator: async () => options.browser === undefined ? BROWSER : options.browser,
      tailnet: async () => options.tailnet === undefined ? HOST : options.tailnet,
      envs: { read: async () => ({}) },
    });
    const prepared = await prepare({ request: request(options.env) }, { paseo });
    return prepared?.env ?? {};
  } finally {
    if (saved === undefined) delete process.env.PLANNOTATOR_ALLOWED_HOSTS; else process.env.PLANNOTATOR_ALLOWED_HOSTS = saved;
  }
}

test("a session with the review hook allows this host's tailnet name in Plannotator", async () => {
  const env = await envFor({});
  assert.equal(env.PLANNOTATOR_BROWSER, BROWSER);
  assert.equal(env.PLANNOTATOR_ALLOWED_HOSTS, HOST);
});

test("hostnames the session or the daemon already allows are kept, and the tailnet name is added once", async () => {
  assert.equal((await envFor({ env: { PLANNOTATOR_ALLOWED_HOSTS: "proxy.example.com" } })).PLANNOTATOR_ALLOWED_HOSTS, `proxy.example.com,${HOST}`);
  assert.equal((await envFor({ daemon: "proxy.example.com" })).PLANNOTATOR_ALLOWED_HOSTS, `proxy.example.com,${HOST}`);
  assert.equal((await envFor({ env: { PLANNOTATOR_ALLOWED_HOSTS: `proxy.example.com, ${HOST.toUpperCase()}` } })).PLANNOTATOR_ALLOWED_HOSTS, `proxy.example.com, ${HOST.toUpperCase()}`);
  assert.equal((await envFor({ daemon: "*" })).PLANNOTATOR_ALLOWED_HOSTS, "*");
});

test("without a tailnet name or without the review hook the allowlist is left as it was", async () => {
  assert.equal((await envFor({ tailnet: null })).PLANNOTATOR_ALLOWED_HOSTS, undefined);
  assert.equal((await envFor({ tailnet: null, env: { PLANNOTATOR_ALLOWED_HOSTS: "proxy.example.com" } })).PLANNOTATOR_ALLOWED_HOSTS, "proxy.example.com");
  const unhooked = await envFor({ browser: null });
  assert.equal(unhooked.PLANNOTATOR_BROWSER, undefined);
  assert.equal(unhooked.PLANNOTATOR_ALLOWED_HOSTS, undefined);
});
