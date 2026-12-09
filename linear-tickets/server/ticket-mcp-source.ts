// Stdio MCP server given to agents launched from a ticket. It is written to disk and run
// by `node`, so it is plain dependency-free ESM; it must not contain backticks or "${".
export const TICKET_MCP_SOURCE = String.raw`
import { randomUUID } from "node:crypto";
import { AsyncLocalStorage } from "node:async_hooks";
import { request } from "node:http";
import { lstat, mkdir, readdir, readFile, realpath, rename, rm, writeFile } from "node:fs/promises";
import { homedir } from "node:os";
import { basename, extname, isAbsolute, join, relative, resolve, sep } from "node:path";

const argv = process.argv.slice(2);
function arg(name) { const index = argv.indexOf(name); return index >= 0 ? argv[index + 1] : undefined; }
const paseoHome = arg("--paseo-home");
const readOnly = argv.includes("--read-only");
const issueArg = arg("--issue");
// The marker the steward generated for the verifier generation this server belongs to
// (steward.ts). Only the verifier Paseo's ticket steward started carries one; it is written into
// the verdict record, so a verdict answers the verifier that was started for it.
const verifierArg = arg("--verifier");
if (verifierArg !== undefined && !/^[A-Za-z0-9-]{1,64}$/.test(verifierArg)) {
  process.stderr.write("linear-ticket MCP: --verifier <marker> must be 1 to 64 characters of letters, digits or dashes\n");
  process.exit(2);
}
if (readOnly === argv.includes("--issue")) {
  process.stderr.write("linear-ticket MCP: pass exactly one of --issue <id> or --read-only, plus --paseo-home <path>\n");
  process.exit(2);
}
if (!paseoHome) {
  process.stderr.write("linear-ticket MCP: --paseo-home <path> is required\n");
  process.exit(2);
}
// Read-only (a project planner): no ticket, so only the two read tools are mounted, nothing is
// written and no directory is keyed by an issue id.
const issueId = readOnly ? null : issueArg;
if (!readOnly && (!issueId || !/^[A-Za-z0-9-]{1,100}$/.test(issueId))) {
  process.stderr.write("linear-ticket MCP: --issue <id> must be 1 to 100 characters of letters, digits or dashes\n");
  process.exit(2);
}
const socketPath = join(paseoHome, "linear-tickets", "linear-broker.sock");
const toolContext = new AsyncLocalStorage();
// Closing a ticket without its work needs a reason, posted on the ticket before the move.
const REASON_TYPES = ["canceled", "duplicate"];
// Paseo's owner-wait state (writeback.ts NEEDS_INPUT_STATE): it is set only with the comment that
// asks the owner and cleared when the answer arrives, so the status tool never moves a ticket there.
const NEEDS_INPUT_STATE = "Needs input";
const MAX_LINE_BYTES = 1024 * 1024;
const MAX_IN_FLIGHT = 4;
let inFlight = 0;

function redact(text, secrets) { return secrets.reduce((result, secret) => secret ? result.split(secret).join("[redacted]") : result, text); }
function text(value, name, max) {
  const result = typeof value === "string" ? value.trim() : "";
  if (!result || result.length > max) throw new Error(name + " must be 1 to " + max + " characters.");
  return result;
}
// steward_verdict's ask_owner options, each refusal naming what is wrong with them.
function optionList(value) {
  if (typeof value === "string") throw new Error("options must be an array of 1 to 6 strings, one item per option; it arrived as a single string. Send each option as its own array item.");
  if (!Array.isArray(value)) throw new Error("options must be an array of 1 to 6 strings.");
  if (!value.length || value.length > 6) throw new Error("options must hold 1 to 6 items; it holds " + value.length + ".");
  return value.map((option, index) => {
    const result = typeof option === "string" ? option.trim() : "";
    if (!result) throw new Error("options[" + index + "] must be a non-empty string.");
    if (result.length > 300) throw new Error("options[" + index + "] is " + result.length + " characters; each option is at most 300. Put the detail in question or reason.");
    return result;
  });
}
// A recovery wait ends within five minutes of now (steward.ts RECOVERY_REACTION_MS).
function waitCheck(reason, instruction, nextCheckAt, now) {
  if (!reason || !instruction) throw new Error("wait needs reason and instruction (the check that ends the wait).");
  if (!nextCheckAt) throw new Error("wait needs checkInSeconds: 30 to 300.");
  const ahead = Date.parse(nextCheckAt) - now;
  if (!Number.isFinite(ahead)) throw new Error("nextCheckAt is not an ISO timestamp; send checkInSeconds (30 to 300) instead.");
  if (ahead <= 0) throw new Error("nextCheckAt is " + Math.ceil(-ahead / 1000) + " s in the past (server time " + new Date(now).toISOString() + "); send checkInSeconds (30 to 300) instead.");
  if (ahead > 5 * 60000) throw new Error("nextCheckAt is " + Math.round(ahead / 1000) + " s ahead, more than 300 (server time " + new Date(now).toISOString() + "); send checkInSeconds (30 to 300) instead.");
}

async function apiKey() {
  const fromEnv = (process.env.LINEAR_API_KEY || "").trim();
  if (fromEnv) return fromEnv;
  try {
    const saved = JSON.parse(await readFile(join(paseoHome, "linear-tickets", "credentials.json"), "utf8"));
    if (typeof saved.apiKey === "string" && saved.apiKey.trim()) return saved.apiKey.trim();
  } catch {}
  throw new Error("Linear is not connected on this Paseo host. Ask the user to connect it in the Linear tickets plugin.");
}

// The Paseo app's access token, which the plugin keeps fresh in the daemon. Read on every call so a
// rotated token is picked up; never refreshed or written here (refresh tokens rotate, so only the
// daemon may use them). Null when the app is not installed or the token is about to expire.
async function appToken() {
  try {
    const saved = JSON.parse(await readFile(join(paseoHome, "linear-tickets", "agent-app", "token.json"), "utf8"));
    const fresh = typeof saved.expires_at !== "number" || saved.expires_at - 60000 > Date.now();
    if (typeof saved.access_token === "string" && saved.access_token && fresh) return saved.access_token;
  } catch {}
  return null;
}

async function post(authorization, query, variables) {
  const reply = await new Promise((resolve, reject) => {
    let connected = false;
    const client = request({ socketPath, path: "/graphql", method: "POST" }, (response) => {
      let body = "";
      response.setEncoding("utf8");
      response.on("data", (chunk) => { body += chunk; });
      response.on("error", () => reject(new Error("The Linear request may have completed; check the ticket before retrying a write.")));
      response.on("end", () => {
        try { resolve(JSON.parse(body)); }
        catch { reject(new Error("The Linear request may have completed; check the ticket before retrying a write.")); }
      });
    });
    client.on("socket", (socket) => {
      if (!socket.connecting) connected = true;
      socket.once("connect", () => { connected = true; });
    });
    client.on("error", () => reject(new Error(connected
      ? "The Linear request may have completed; check the ticket before retrying a write."
      : "The host's Linear budget service is unavailable; no request was sent. Retry after the plugin is running.")));
    client.setTimeout(35000, () => client.destroy());
    client.end(JSON.stringify({ authorization, query, variables, tool: toolContext.getStore() }));
  });
  if (reply.kind !== "answer") throw new Error(reply.message || "The host's Linear budget service is unavailable; no request was sent. Retry after the plugin is running.");
  const payload = reply.payload;
  const codes = payload && Array.isArray(payload.errors) ? payload.errors.map((e) => e && e.extensions && e.extensions.code) : [];
  return { status: reply.status, ok: reply.status >= 200 && reply.status < 300, payload, codes };
}

// Linear did not accept the credential, so it ran nothing.
function unauthenticated(result) { return result.status === 401 || result.codes.includes("AUTHENTICATION_ERROR"); }

function answer(result, secrets, viaKey) {
  const { payload } = result;
  const who = viaKey ? "the Linear API key" : "the Paseo app";
  const errors = payload && Array.isArray(payload.errors) ? redact(payload.errors.map((e) => (e && (e.extensions && e.extensions.userPresentableMessage || e.message)) || "").filter((m) => typeof m === "string" && m).join("; "), secrets).slice(0, 300) : "";
  if (viaKey && (result.status === 401 || result.status === 403)) throw new Error("Linear rejected the host's API key. Reconnect Linear in the Linear tickets plugin.");
  // Linear answers a spent hourly budget with HTTP 400 and the RATELIMITED code (429 from proxies).
  if (result.status === 429 || result.codes.includes("RATELIMITED")) throw new Error("Linear's hourly request limit is reached for " + who + "; try again in about 10 minutes.");
  if (result.status === 403) throw new Error("Linear refused this request for " + who + (errors ? ": " + errors : "."));
  if (!result.ok || errors) throw new Error("The Linear request failed" + (errors ? ": " + errors : " (HTTP " + result.status + ")."));
  return (payload && payload.data) || {};
}

async function withKey(query, variables, secrets) {
  const key = await apiKey();
  return answer(await post(key, query, variables), [...secrets, key], true);
}

// Every request goes out as the Paseo app, so its writes show "Paseo" in Linear. The owner's key
// is used only when Linear authenticated nothing for the app: no usable token, or a rejected one
// that is still rejected (or unchanged) after reading token.json again. Any other failure (a
// refusal, rate limit, invalid input, outage) goes back to the agent and is never retried with the
// key, so nothing is written twice or under the owner's name by mistake.
async function linear(query, variables) {
  const secrets = [];
  let token = await appToken();
  if (token) {
    secrets.push(token);
    let result = await post("Bearer " + token, query, variables);
    if (unauthenticated(result)) {
      const reread = await appToken();
      result = reread && reread !== token ? await post("Bearer " + reread, query, variables) : null;
      if (reread) secrets.push(reread);
    }
    if (result && !unauthenticated(result)) return answer(result, secrets, false);
  }
  return withKey(query, variables, secrets);
}

// The issue a tool acts on: this agent's ticket, or another one by identifier (ENG-123) or ID.
const ISSUE = "query ticket($id: String!) { issue(id: $id) { id identifier title url description priorityLabel state { name type } assignee { name } project { id name } parent { id identifier title } labels(first: 20) { nodes { name } } team { id key name states(first: 50) { nodes { id name type position } } } comments(first: 50) { nodes { body createdAt user { name } } } attachments(first: 20) { nodes { title url } } children(first: 50) { nodes { identifier title state { name } } } relations(first: 50) { nodes { type relatedIssue { identifier title } } } inverseRelations(first: 50) { nodes { type issue { identifier title } } } } }";
// One page of an issue's comments; get_ticket and get_issue only carry the recent ones.
const COMMENTS = "query comments($id: String!, $first: Int!, $after: String) { issue(id: $id) { identifier comments(first: $first, after: $after) { nodes { id body createdAt url user { name } } pageInfo { hasNextPage endCursor } } } }";

function reference(value) {
  if (value === undefined) return issueId;
  const ref = text(value, "issue", 100);
  if (!/^[A-Za-z0-9-]+$/.test(ref)) throw new Error("issue must be an identifier such as ENG-123.");
  return ref;
}

async function loadIssue(ref) {
  const data = await linear(ISSUE, { id: reference(ref) });
  if (!data.issue) throw new Error(ref === undefined ? "Linear did not return this ticket. Check that the host's Linear connection can see it." : "Linear did not return " + ref + ".");
  return data.issue;
}

function states(issue) {
  const nodes = (issue.team && issue.team.states && issue.team.states.nodes) || [];
  return nodes.slice().sort((a, b) => (a.position || 0) - (b.position || 0));
}

// Manual tasks: steps only a person can do (env vars, secrets, settings). Each becomes a sub-issue
// assigned to the owner (the user of the host's key, read with that key, whoever writes), plus a
// private file the plugin's watcher reads. The check command lives only in that file: the plugin
// never runs text taken from Linear.
const MANUAL_WHEN = ["before_merge", "after_merge", "anytime"];
const WHEN_TEXT = { before_merge: "due before the pull request is merged", after_merge: "due once the pull request is merged", anytime: "due now, independent of the merge" };
const MANUAL = "query manual($id: String!) { issue(id: $id) { id identifier project { id } team { id states(first: 50) { nodes { id name type position } } } children(first: 100) { nodes { id identifier url title state { type } } } } }";
const MANUAL_DIRECTORY = join(paseoHome, "linear-tickets", "manual-tasks");
// The ticket steward's verifiers (steward.ts): a short-lived read-only agent records exactly one
// verdict about a landed ticket here, one private file per verdict under the ticket's id, and the
// steward applies it (close the ticket, send it back to its agent, park it on a blocker or a date,
// or put the owner's decision in front of them). Each record carries the marker of the verifier
// generation that wrote it, so a verdict is never taken for a later one.
const VERDICT_DIRECTORY = issueId === null ? null : join(paseoHome, "linear-tickets", "steward-verdicts", issueId);
const DIAGNOSTIC = verifierArg?.startsWith("diagnostic-") === true;
const VERDICT_KINDS = DIAGNOSTIC ? ["continue", "replace", "wait", "ask_owner"] : ["close", "resume", "park", "ask_owner"];
const FINISHED_TYPES = ["completed", "canceled", "duplicate"];

// Atomic, private (0600) JSON record: written to a temporary name, then renamed into place.
async function writePrivate(directory, name, data) {
  await mkdir(directory, { recursive: true, mode: 0o700 });
  const path = join(directory, name);
  const temporary = path + "." + randomUUID() + ".tmp";
  try {
    await writeFile(temporary, JSON.stringify(data, null, 2), { mode: 0o600, flag: "wx" });
    await rename(temporary, path);
  } finally { await rm(temporary, { force: true }); }
}

async function recordedManualTasks() {
  const names = await readdir(MANUAL_DIRECTORY).catch(() => []);
  const tasks = await Promise.all(names.filter((name) => name.endsWith(".json")).map((name) => readFile(join(MANUAL_DIRECTORY, name), "utf8").then(JSON.parse, () => null)));
  return tasks.filter((task) => task && typeof task.title === "string");
}

// Issues this agent created (create_issue), one private file each under the agent's ticket, so
// parallel calls cannot overwrite each other's record. Recorded issues count as the agent's own:
// it may edit them. The directory name is the launch's issue ID, checked above; null in read-only
// mode, where no ticket exists and it is neither created nor read.
const CREATED_DIRECTORY = issueId === null ? null : join(paseoHome, "linear-tickets", "agent-issues", issueId);
// Follow-ups are for substantial findings only and land in Backlog, where nothing plans them until
// the owner promotes one: at most 3 per ticket, so a runaway chain of plans cannot start itself.
// Sub-issues land in Todo and plan again like the ticket, so they keep the wider cap. A record
// written before the split carries no kind and cannot be told apart: it counts against both
// limits, the one shared limit it was filed under.
const MAX_FOLLOW_UPS = 3;
const MAX_SUB_ISSUES = 10;

async function createdIssues() {
  if (CREATED_DIRECTORY === null) return [];
  const names = await readdir(CREATED_DIRECTORY).catch(() => []);
  const records = await Promise.all(names.filter((name) => name.endsWith(".json")).map((name) => readFile(join(CREATED_DIRECTORY, name), "utf8").then(JSON.parse, () => null)));
  return records.filter((record) => record && typeof record.id === "string" && typeof record.title === "string");
}

// Comments this agent posted (add_comment, set_status reasons), one private file each like the
// issues above (format: agent-records.ts). The plugin's comment relay never takes them for the
// owner's (the key writes them as the owner when the app cannot be used), and the owner's replies
// to one on another issue reach this agent. Null in read-only mode, where nothing posts.
const COMMENTS_DIRECTORY = issueId === null ? null : join(paseoHome, "linear-tickets", "agent-comments", issueId);

// Posts and records the comment; null when Linear did not create it. "recorded" false: posted, but
// the record failed.
async function postComment(target, body) {
  if (COMMENTS_DIRECTORY === null) throw new Error("This server is read-only and does not write to Linear.");
  const data = await linear("mutation comment($input: CommentCreateInput!) { commentCreate(input: $input) { success comment { id url createdAt } } }", { input: { issueId: target.id, body } });
  const result = data.commentCreate || {};
  if (!result.success || !result.comment || typeof result.comment.id !== "string") return null;
  const comment = result.comment;
  try {
    await writePrivate(COMMENTS_DIRECTORY, comment.id + ".json", { id: comment.id, issueId: target.id, identifier: target.identifier || null, createdAt: comment.createdAt || new Date().toISOString() });
    return { url: comment.url || null, recorded: true };
  } catch {
    return { url: comment.url || null, recorded: false };
  }
}

// "own": the ticket the agent was launched from; "created": an issue it filed; "other": anything
// else; "read_only": no ticket and no writes, so every issue reads the same.
async function scopeOf(issue) {
  if (readOnly) return "read_only";
  if (issue.id === issueId || issue.identifier === issueId) return "own";
  return (await createdIssues()).some((record) => record.id === issue.id) ? "created" : "other";
}

const ALLOWED = {
  own: ["add_comment", "set_status", "link_url", "attach_file", "add_relation", "remove_relation", "add_manual_task"],
  created: ["add_comment", "set_status", "link_url", "add_relation", "remove_relation", "update_issue"],
  other: ["add_comment", "add_relation and remove_relation (from your ticket or an issue you created)"],
  read_only: [],
};

// The issue a write targets, when the agent may do that there.
async function writable(ref, action) {
  const issue = await loadIssue(ref);
  const scope = await scopeOf(issue);
  if (scope === "other") throw new Error(issue.identifier + " is neither this agent's ticket nor an issue it created, so " + action + " is not allowed there. On other issues you may only comment (add_comment) and add or remove relations from your ticket (add_relation, remove_relation); ask the owner for anything else.");
  return { issue, scope };
}

function relationsOf(issue) {
  const outgoing = { blocks: "blocks", related: "related to", duplicate: "duplicate of", similar: "similar to" };
  const incoming = { blocks: "blocked by", related: "related to", duplicate: "duplicated by", similar: "similar to" };
  const out = ((issue.relations && issue.relations.nodes) || []).filter((r) => r.relatedIssue).map((r) => ({ type: outgoing[r.type] || r.type, identifier: r.relatedIssue.identifier, title: r.relatedIssue.title }));
  const into = ((issue.inverseRelations && issue.inverseRelations.nodes) || []).filter((r) => r.issue).map((r) => ({ type: incoming[r.type] || r.type, identifier: r.issue.identifier, title: r.issue.title }));
  return out.concat(into);
}

async function relate(from, to, type) {
  const input = type === "blocked_by" ? { issueId: to.id, relatedIssueId: from.id, type: "blocks" }
    : { issueId: from.id, relatedIssueId: to.id, type: type === "duplicate_of" ? "duplicate" : type };
  const data = await linear("mutation relate($input: IssueRelationCreateInput!) { issueRelationCreate(input: $input) { success } }", { input });
  if (!data.issueRelationCreate || !data.issueRelationCreate.success) throw new Error("Linear did not create the relation.");
}

const RELATION_TYPES = ["related", "blocks", "blocked_by", "duplicate_of"];
// An issue's relations with their ids, both directions, for remove_relation.
const RELATIONS = "query relations($id: String!) { issue(id: $id) { relations(first: 100) { nodes { id type relatedIssue { id identifier } } } inverseRelations(first: 100) { nodes { id type issue { id identifier } } } } }";
// The relation ids between from and the other issue (an identifier or ID) that match type, read as
// add_relation reads it: "<from> blocks <other>". related is one relation whichever side created it.
function matchingRelations(data, other, type) {
  const node = data.issue || {};
  const same = (candidate) => !!candidate && (candidate.id === other || String(candidate.identifier).toLowerCase() === other.toLowerCase());
  const out = ((node.relations && node.relations.nodes) || []).filter((r) => same(r.relatedIssue));
  const into = ((node.inverseRelations && node.inverseRelations.nodes) || []).filter((r) => same(r.issue));
  if (type === "related") return out.concat(into).filter((r) => r.type === "related").map((r) => r.id);
  if (type === "blocks") return out.filter((r) => r.type === "blocks").map((r) => r.id);
  if (type === "blocked_by") return into.filter((r) => r.type === "blocks").map((r) => r.id);
  return out.filter((r) => r.type === "duplicate").map((r) => r.id);
}
// Plan review and Plan approved are the plan pipeline's states, not an agent's: Paseo opens the
// review and records the owner's decision. An agent setting either leaves a ticket whose status
// promises a review page that does not exist (the responsibility check then reports it).
const PLAN_STAGES = { "plan review": true, "plan approved": true };
const PLAN_STAGE_REFUSAL = "Only a plan review moves a ticket to Plan review, and only the owner's plan decision moves it to Plan approved; an agent setting either leaves a status with no review for the owner to decide. Submit the plan through the plan review flow instead (in omp write the plan file, then write its slug to xd://propose; elsewhere call plannotator_submit_plan), or leave an issue you created to its own planner.";
const ISSUE_PROPERTY = { type: "string", minLength: 1, maxLength: 100, description: "Identifier such as ENG-123. Omit for this agent's own ticket." };

// Evidence files (README, "Agent access to Linear"): only this agent's ticket and its sub-issues
// take them. The bytes go to the storage address Linear returns, with the file's type, a cache
// header and the headers Linear names (as the plan-image upload in linear.ts sends them) and no
// credential; fileUpload and attachmentCreate are the only credentialed calls.
const MAX_UPLOAD_BYTES = 25 * 1024 * 1024;
const UPLOAD_TYPES = {
  ".png": { contentType: "image/png", label: "PNG", test: (bytes) => startsWith(bytes, [0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]) },
  ".jpg": { contentType: "image/jpeg", label: "JPEG", test: (bytes) => startsWith(bytes, [0xff, 0xd8, 0xff]) },
  ".jpeg": { contentType: "image/jpeg", label: "JPEG", test: (bytes) => startsWith(bytes, [0xff, 0xd8, 0xff]) },
  ".gif": { contentType: "image/gif", label: "GIF", test: (bytes) => ascii(bytes, 0, "GIF8") },
  ".webp": { contentType: "image/webp", label: "WebP", test: (bytes) => ascii(bytes, 0, "RIFF") && ascii(bytes, 8, "WEBP") },
  ".pdf": { contentType: "application/pdf", label: "PDF", test: (bytes) => ascii(bytes, 0, "%PDF-") },
  ".mp4": { contentType: "video/mp4", label: "MP4", test: (bytes) => ascii(bytes, 4, "ftyp") },
  ".webm": { contentType: "video/webm", label: "WebM", test: (bytes) => startsWith(bytes, [0x1a, 0x45, 0xdf, 0xa3]) },
  ".json": { contentType: "application/json", label: "JSON" },
  ".txt": { contentType: "text/plain", label: "text" },
  ".zip": { contentType: "application/zip", label: "ZIP", test: (bytes) => startsWith(bytes, [0x50, 0x4b]) && [0x03, 0x05, 0x07].includes(bytes[2]) },
  ".tgz": { contentType: "application/gzip", label: "gzip", test: (bytes) => startsWith(bytes, [0x1f, 0x8b]) },
  ".tar.gz": { contentType: "application/gzip", label: "gzip", test: (bytes) => startsWith(bytes, [0x1f, 0x8b]) },
};
const UPLOAD_TYPE_LIST = "png, jpeg, webp, gif, pdf, mp4, webm, json, txt, zip, tar.gz";
const FILE_UPLOAD = "mutation fileUpload($contentType: String!, $filename: String!, $size: Int!) { fileUpload(contentType: $contentType, filename: $filename, size: $size) { success uploadFile { uploadUrl assetUrl headers { key value } } } }";
const ATTACHMENT_CREATE = "mutation attach($input: AttachmentCreateInput!) { attachmentCreate(input: $input) { success attachment { id url } } }";

function startsWith(bytes, expected) { return expected.every((byte, index) => bytes[index] === byte); }
function ascii(bytes, start, expected) { for (let index = 0; index < expected.length; index++) if (bytes[start + index] !== expected.charCodeAt(index)) return false; return true; }

// True when path is root or lies below it.
function within(root, path) {
  const rel = relative(resolve(root), resolve(path));
  return rel === "" || (rel !== ".." && !rel.startsWith(".." + sep) && !isAbsolute(rel));
}

// A local file the tool may upload. Absolute path, regular file, 25 MB, an allowed type whose
// signature matches its extension, and never a credential directory. A symlink inside the agent's
// worktree may not point outside it (a screenshot copied in is fine; ~/.ssh/id_rsa is not).
async function evidenceFile(value) {
  const path = text(value, "path", 4096);
  if (path.indexOf("\u0000") >= 0) throw new Error("path must be a plain file path.");
  if (!isAbsolute(path)) throw new Error("path must be an absolute path to a local file.");
  const requested = resolve(path);
  const real = await realpath(requested).catch(() => null);
  if (!real) throw new Error("No readable file at " + path + ".");
  const info = await lstat(real).catch(() => null);
  if (!info || !info.isFile()) throw new Error(path + " is not a regular file.");
  const root = await realpath(process.cwd()).catch(() => resolve(process.cwd()));
  if (within(root, requested) && !within(root, real)) throw new Error(path + " is a symbolic link that leaves the agent's worktree, and files outside it are not read through it. Copy the evidence into the worktree or pass the real path.");
  const forbidden = [];
  for (const dir of [join(homedir(), ".ssh"), join(homedir(), ".config"), resolve(paseoHome)]) forbidden.push(await realpath(dir).catch(() => resolve(dir)));
  if (forbidden.some((dir) => within(dir, real))) throw new Error(path + " is under a credential directory (~/.ssh, ~/.config or the Paseo home directory), which is never uploaded. Evidence files belong in the worktree.");
  if (info.size > MAX_UPLOAD_BYTES) throw new Error(path + " is larger than " + (MAX_UPLOAD_BYTES / 1024 / 1024) + " MB, the attachment limit.");
  const name = basename(real);
  const lower = name.toLowerCase();
  const type = lower.endsWith(".tar.gz") ? UPLOAD_TYPES[".tar.gz"] : UPLOAD_TYPES[extname(lower)];
  if (!type) throw new Error(name + " is not an allowed evidence type. Allowed: " + UPLOAD_TYPE_LIST + ".");
  const bytes = await readFile(real);
  if (bytes.byteLength > MAX_UPLOAD_BYTES) throw new Error(path + " is larger than " + (MAX_UPLOAD_BYTES / 1024 / 1024) + " MB, the attachment limit.");
  if (type.test && !type.test(bytes)) throw new Error(name + " does not contain " + type.label + " data; a file is uploaded only as the type its extension names.");
  return { name, contentType: type.contentType, bytes };
}

// PUTs the bytes through the broker's upload route, which validates the address and forwards
// Linear's headers verbatim. The storage address never sees a Linear credential.
function putFile(url, headers, bytes) {
  const encodedUrl = Buffer.from(url, "utf8").toString("base64url");
  const encodedHeaders = Buffer.from(JSON.stringify(headers), "utf8").toString("base64url");
  return new Promise((resolve, reject) => {
    let connected = false;
    const done = (message) => reject(new Error(message));
    const client = request({ socketPath, path: "/upload", method: "POST", headers: {
      "content-type": "application/octet-stream", "content-length": String(bytes.byteLength),
      "x-paseo-upload-url": encodedUrl, "x-paseo-upload-headers": encodedHeaders,
    } }, (response) => {
      let body = "";
      response.setEncoding("utf8");
      response.on("data", (chunk) => { body += chunk; });
      response.on("error", () => done("The file upload may have completed; nothing was attached to the ticket. Retry the attachment."));
      response.on("end", () => {
        let reply;
        try { reply = JSON.parse(body); } catch { return done("The file upload may have completed; nothing was attached to the ticket. Retry the attachment."); }
        if (!reply || reply.kind !== "answer") return done(reply && typeof reply.message === "string" ? reply.message : "The file upload may have completed; nothing was attached to the ticket. Retry the attachment.");
        if (reply.status < 200 || reply.status >= 300) return done("Linear's file storage answered HTTP " + reply.status + "; nothing was attached to the ticket.");
        resolve();
      });
    });
    client.on("socket", (socket) => {
      if (!socket.connecting) connected = true;
      socket.once("connect", () => { connected = true; });
    });
    client.on("error", () => done(connected
      ? "The file upload may have completed; nothing was attached to the ticket. Retry the attachment."
      : "The host's Linear budget service is unavailable; no file was uploaded. Retry after the plugin is running."));
    client.setTimeout(90000, () => client.destroy());
    client.end(bytes);
  });
}

const tools = [
  {
    name: "get_ticket",
    description: "Read this agent's Linear ticket fresh from Linear: title, description, current status, the team's workflow states, recent comments and links.",
    inputSchema: { type: "object", properties: {}, additionalProperties: false },
    annotations: { readOnlyHint: true },
    async run() {
      const issue = await loadIssue(undefined);
      const comments = ((issue.comments && issue.comments.nodes) || []).slice(-20).map((c) => ({ author: c.user ? c.user.name : null, createdAt: c.createdAt, body: c.body }));
      return {
        identifier: issue.identifier, title: issue.title, url: issue.url, status: issue.state, priority: issue.priorityLabel,
        assignee: issue.assignee ? issue.assignee.name : null, team: issue.team ? issue.team.name : null,
        availableStatuses: states(issue).map((s) => ({ name: s.name, type: s.type })),
        description: issue.description, comments, links: (issue.attachments && issue.attachments.nodes) || [],
      };
    },
  },
  {
    name: "get_issue",
    description: "Read any Linear issue by identifier: title, description, status, project, labels, parent, sub-issues, relations, recent comments and links, plus what this agent may change on it.",
    inputSchema: { type: "object", properties: { issue: { ...ISSUE_PROPERTY, description: "Identifier such as ENG-123." } }, required: ["issue"], additionalProperties: false },
    annotations: { readOnlyHint: true },
    async run(input) {
      const issue = await loadIssue(text(input.issue, "issue", 100));
      const scope = await scopeOf(issue);
      const comments = ((issue.comments && issue.comments.nodes) || []).slice(-20).map((c) => ({ author: c.user ? c.user.name : null, createdAt: c.createdAt, body: c.body }));
      return {
        identifier: issue.identifier, title: issue.title, url: issue.url, status: issue.state, priority: issue.priorityLabel,
        assignee: issue.assignee ? issue.assignee.name : null, team: issue.team ? issue.team.name : null, project: issue.project ? issue.project.name : null,
        labels: ((issue.labels && issue.labels.nodes) || []).map((l) => l.name), parent: issue.parent || null,
        subIssues: ((issue.children && issue.children.nodes) || []).map((c) => ({ identifier: c.identifier, title: c.title, status: c.state ? c.state.name : null })),
        relations: relationsOf(issue), description: issue.description, comments, links: (issue.attachments && issue.attachments.nodes) || [],
        scope, youMay: scope !== "own" && issue.parent && issue.parent.id === issueId ? ALLOWED[scope].concat(["attach_file (this ticket's sub-issue)"]) : ALLOWED[scope],
      };
    },
  },
  {
    name: "get_comments",
    description: "Read the full comment history of this agent's Linear ticket, or of another issue (issue), 50 comments per page, including comments the launch snapshot left out. Pass the returned nextCursor as cursor to read the next page.",
    inputSchema: { type: "object", properties: { issue: ISSUE_PROPERTY, cursor: { type: "string", minLength: 1, maxLength: 500, description: "nextCursor of the previous page; omit for the first page." } }, additionalProperties: false },
    annotations: { readOnlyHint: true },
    async run(input) {
      const after = input.cursor === undefined ? null : text(input.cursor, "cursor", 500);
      const data = await linear(COMMENTS, { id: reference(input.issue), first: 50, after });
      if (!data.issue) throw new Error(input.issue === undefined ? "Linear did not return this ticket. Check that the host's Linear connection can see it." : "Linear did not return " + input.issue + ".");
      const page = data.issue.comments || {};
      const info = page.pageInfo || {};
      return {
        issue: data.issue.identifier,
        comments: (page.nodes || []).map((c) => ({ id: c.id, author: c.user ? c.user.name : null, createdAt: c.createdAt, url: c.url, body: c.body })),
        nextCursor: info.hasNextPage === true && typeof info.endCursor === "string" && info.endCursor ? info.endCursor : null,
      };
    },
  },
  {
    name: "search_issues",
    description: "Search all Linear issues by text (title, description, comments). Returns identifier, title, status, team and project; read one with get_issue.",
    inputSchema: { type: "object", properties: { query: { type: "string", minLength: 1, maxLength: 200 }, limit: { type: "integer", minimum: 1, maximum: 50, description: "Default 20." } }, required: ["query"], additionalProperties: false },
    annotations: { readOnlyHint: true },
    async run(input) {
      const term = text(input.query, "query", 200);
      const first = input.limit === undefined ? 20 : input.limit;
      if (!Number.isInteger(first) || first < 1 || first > 50) throw new Error("limit must be an integer from 1 to 50.");
      const data = await linear("query search($term: String!, $first: Int!) { searchIssues(term: $term, first: $first) { nodes { identifier title url state { name type } team { key } project { name } } } }", { term, first });
      const nodes = (data.searchIssues && data.searchIssues.nodes) || [];
      return nodes.map((n) => ({ identifier: n.identifier, title: n.title, url: n.url, status: n.state ? n.state.name : null, team: n.team ? n.team.key : null, project: n.project ? n.project.name : null }));
    },
  },
  {
    name: "add_comment",
    description: "Post a Markdown comment on this agent's Linear ticket, or on any other issue (issue). Use it for a short start note, meaningful progress, blockers, and the final summary with the PR link.",
    inputSchema: { type: "object", properties: { body: { type: "string", minLength: 1, maxLength: 20000 }, issue: ISSUE_PROPERTY }, required: ["body"], additionalProperties: false },
    async run(input) {
      const body = text(input.body, "body", 20000);
      const target = input.issue === undefined ? { id: issueId, identifier: null } : await loadIssue(input.issue);
      const posted = await postComment(target, body);
      if (!posted) throw new Error("Linear did not create the comment.");
      return { posted: true, issue: target.identifier || undefined, url: posted.url, ...(posted.recorded ? {} : { warning: "Posted, but Paseo could not record it: the owner's replies to it will not reach you." }) };
    },
  },
  {
    name: "edit_comment",
    description: "Replace the Markdown body of a comment this agent posted (with add_comment or as a set_status reason), on any issue, as Paseo. Take its id from get_comments. Comments by anyone else, other Paseo agents included, stay as written: post a new comment instead.",
    inputSchema: { type: "object", properties: { comment: { type: "string", minLength: 1, maxLength: 100, description: "The comment's id, from get_comments." }, body: { type: "string", minLength: 1, maxLength: 20000 } }, required: ["comment", "body"], additionalProperties: false },
    async run(input) {
      if (COMMENTS_DIRECTORY === null) throw new Error("This server is read-only and does not write to Linear.");
      const id = text(input.comment, "comment", 100);
      if (!/^[A-Za-z0-9-]+$/.test(id)) throw new Error("comment must be a comment id from get_comments.");
      const body = text(input.body, "body", 20000);
      // Only this agent's own record proves it wrote the comment: Linear shows every agent's comments
      // as Paseo, so the author alone would let one ticket's agent rewrite another's.
      const record = await readFile(join(COMMENTS_DIRECTORY, id + ".json"), "utf8").then(JSON.parse, () => null);
      if (!record || record.id !== id) throw new Error("Comment " + id + " was not posted by this agent, so it cannot be edited. Post a new comment with add_comment instead.");
      const data = await linear("mutation editComment($id: String!, $input: CommentUpdateInput!) { commentUpdate(id: $id, input: $input) { success comment { url } } }", { id, input: { body } });
      const result = data.commentUpdate || {};
      if (!result.success) throw new Error("Linear did not apply the edit.");
      return { edited: true, issue: record.identifier || undefined, url: (result.comment && result.comment.url) || null };
    },
  },
  {
    name: "set_status",
    description: "Move this agent's Linear ticket, or an issue it created (issue), to another workflow state of its team, by exact state name (see get_ticket/get_issue). Plan review and Plan approved are refused: Paseo opens the plan review and records the owner's plan decision; submit the plan instead. A canceled or duplicate state needs a reason, which is posted on the issue first. \"" + NEEDS_INPUT_STATE + "\" is Paseo's owner-wait state: it is set only with a question to the owner and cleared when the answer arrives, so it cannot be set here.",
    inputSchema: { type: "object", properties: { status: { type: "string", minLength: 1, maxLength: 200, description: "The exact name of the target state." }, state: { type: "string", minLength: 1, maxLength: 200, description: "Same as status, for callers that name it state." }, reason: { type: "string", minLength: 1, maxLength: 2000 }, issue: ISSUE_PROPERTY }, additionalProperties: false },
    async run(input) {
      if (input.status === undefined && input.state === undefined) throw new Error("set_status needs status: the exact name of the target state (see get_ticket).");
      const wanted = text(input.status !== undefined ? input.status : input.state, "status", 200).toLowerCase();
      // Moving the ticket there by hand would park it in a wait nothing can end: no comment asks the
      // owner, no record says what it waits for, and no event clears it when the owner answers. The
      // plugin opens that state with the question (README, "Statuses and labels").
      if (wanted === NEEDS_INPUT_STATE.toLowerCase()) throw new Error(NEEDS_INPUT_STATE + " is Paseo's owner-wait state: it is set only together with a question to the owner and cleared when the answer arrives, so it cannot be set here. Ask the owner through your session's question tool, or post the question with add_comment and end your turn, instead of moving the ticket.");
      const { issue } = await writable(input.issue, "changing its status");
      const all = states(issue);
      const target = all.find((s) => s.name.trim().toLowerCase() === wanted);
      if (!target) throw new Error("Unknown status. Choose one of: " + all.map((s) => s.name).join(", "));
      if (PLAN_STAGES[target.name.trim().toLowerCase()]) throw new Error(PLAN_STAGE_REFUSAL);
      if (issue.state && issue.state.name === target.name) return { changed: false, status: target.name };
      if (REASON_TYPES.includes(target.type)) {
        if (input.reason === undefined) throw new Error("Moving the issue to " + target.name + " closes it without its work: give the reason.");
        const reason = text(input.reason, "reason", 2000);
        const posted = await postComment(issue, "Moved to " + target.name + " by its agent: " + reason);
        if (!posted) throw new Error("Linear did not post the reason; the status is unchanged.");
      }
      const data = await linear("mutation status($id: String!, $stateId: String!) { issueUpdate(id: $id, input: { stateId: $stateId }) { success issue { state { name } } } }", { id: issue.id, stateId: target.id });
      if (!data.issueUpdate || !data.issueUpdate.success) throw new Error("Linear did not apply the status change.");
      return { changed: true, from: issue.state ? issue.state.name : null, status: target.name };
    },
  },
  {
    name: "link_url",
    description: "Attach an https link (for example the pull request) to this agent's Linear ticket, or to an issue it created (issue).",
    inputSchema: { type: "object", properties: { url: { type: "string", maxLength: 2000 }, title: { type: "string", maxLength: 200 }, issue: ISSUE_PROPERTY }, required: ["url"], additionalProperties: false },
    async run(input) {
      let url;
      try { url = new URL(text(input.url, "url", 2000)); } catch { throw new Error("url must be an absolute https URL of at most 2000 characters."); }
      if (url.protocol !== "https:") throw new Error("url must be an absolute https URL.");
      const title = input.title === undefined ? undefined : text(input.title, "title", 200);
      const target = input.issue === undefined ? { id: issueId } : (await writable(input.issue, "attaching a link")).issue;
      const data = await linear("mutation link($issueId: String!, $url: String!, $title: String) { attachmentLinkURL(issueId: $issueId, url: $url, title: $title) { success } }", { issueId: target.id, url: url.href, title });
      if (!data.attachmentLinkURL || !data.attachmentLinkURL.success) throw new Error("Linear did not attach the link.");
      return { linked: true, url: url.href };
    },
  },
  {
    name: "attach_file",
    description: "Upload a local evidence file (screenshot, PDF, video, log or archive) and attach it to this agent's Linear ticket or one of its sub-issues (issue), as Paseo. Use it for screenshots and other evidence your pull request body or the ticket should show; it returns the Linear asset URL to paste there. This is never a manual task for the owner. At most 25 MB; allowed types: " + UPLOAD_TYPE_LIST + ". The path must be absolute and inside the worktree or an ordinary folder, never a credential directory.",
    inputSchema: {
      type: "object",
      properties: {
        path: { type: "string", minLength: 1, maxLength: 4096, description: "Absolute path of a local file to upload." },
        title: { type: "string", minLength: 1, maxLength: 200, description: "Attachment title shown on the ticket; default: the file name." },
        subtitle: { type: "string", minLength: 1, maxLength: 500, description: "Optional second line, for example what the screenshot shows." },
        issue: { ...ISSUE_PROPERTY, description: "A sub-issue of this agent's ticket, identifier such as ENG-123. Omit for this ticket." },
      },
      required: ["path"],
      additionalProperties: false,
    },
    async run(input) {
      const issue = await loadIssue(input.issue);
      const own = issue.id === issueId || issue.identifier === issueId;
      if (!own && !(issue.parent && issue.parent.id === issueId)) throw new Error(issue.identifier + " is neither this agent's ticket nor one of its sub-issues, so a file cannot be attached there. Attach evidence to this ticket or a sub-issue of it; for a file elsewhere, link its URL with link_url.");
      const file = await evidenceFile(input.path);
      const title = input.title === undefined ? file.name : text(input.title, "title", 200);
      const subtitle = input.subtitle === undefined ? null : text(input.subtitle, "subtitle", 500);
      const uploaded = await linear(FILE_UPLOAD, { contentType: file.contentType, filename: file.name, size: file.bytes.byteLength });
      const result = uploaded.fileUpload && uploaded.fileUpload.success ? uploaded.fileUpload.uploadFile : null;
      if (!result) throw new Error("Linear did not accept the upload.");
      const uploadUrl = typeof result.uploadUrl === "string" ? result.uploadUrl : "";
      const assetUrl = typeof result.assetUrl === "string" ? result.assetUrl : "";
      if (!uploadUrl.startsWith("https://") || !assetUrl.startsWith("https://")) throw new Error("Linear returned no https upload address; nothing was uploaded.");
      // Content-Type and Cache-Control as Linear's upload guide sets them (the signed storage address
      // checks the type), then exactly the headers Linear names, passed through unchanged and taking
      // precedence. The storage address never sees a Linear credential.
      const named = Array.isArray(result.headers) ? result.headers.filter((entry) => entry && typeof entry.key === "string" && entry.key && typeof entry.value === "string") : [];
      const headers = [{ key: "Content-Type", value: file.contentType }, { key: "Cache-Control", value: "public, max-age=31536000" }]
        .filter((base) => !named.some((entry) => entry.key.toLowerCase() === base.key.toLowerCase()));
      for (const entry of named) headers.push({ key: entry.key, value: entry.value });
      if (headers.length > 16) throw new Error("Linear returned more upload headers than the broker forwards; nothing was uploaded.");
      await putFile(uploadUrl, headers, file.bytes);
      const attachmentInput = { issueId: issue.id, url: assetUrl, title };
      if (subtitle !== null) attachmentInput.subtitle = subtitle;
      const attached = await linear(ATTACHMENT_CREATE, { input: attachmentInput });
      const attachment = attached.attachmentCreate && attached.attachmentCreate.success ? attached.attachmentCreate.attachment : null;
      if (!attachment || typeof attachment.id !== "string" || !attachment.id) throw new Error("Uploaded the file, but Linear did not attach it to " + issue.identifier + ". Retry the attachment; the asset URL is " + assetUrl + ".");
      return { attached: true, issue: issue.identifier, title, assetUrl, attachmentId: attachment.id };
    },
  },
  {
    name: "add_relation",
    description: "Relate this agent's ticket (or an issue it created, from) to any issue: related, blocks, blocked_by or duplicate_of, read as \"<from> blocks <issue>\".",
    inputSchema: {
      type: "object",
      properties: {
        issue: { ...ISSUE_PROPERTY, description: "The other issue, identifier such as ENG-123." },
        type: { type: "string", enum: RELATION_TYPES },
        from: { ...ISSUE_PROPERTY, description: "This agent's ticket (default) or an issue it created." },
      },
      required: ["issue", "type"],
      additionalProperties: false,
    },
    async run(input) {
      if (!RELATION_TYPES.includes(input.type)) throw new Error("type must be one of: " + RELATION_TYPES.join(", "));
      const { issue: from } = await writable(input.from, "adding relations from it");
      const to = await loadIssue(text(input.issue, "issue", 100));
      if (to.id === from.id) throw new Error("An issue cannot be related to itself.");
      await relate(from, to, input.type);
      return { related: true, from: from.identifier, type: input.type, issue: to.identifier };
    },
  },
  {
    name: "remove_relation",
    description: "Remove a relation between this agent's ticket (or an issue it created, from) and another issue, named as add_relation names it: related, blocks, blocked_by or duplicate_of, read as \"<from> blocks <issue>\". get_issue lists an issue's relations. Relations between two other issues stay: ask the owner.",
    inputSchema: {
      type: "object",
      properties: {
        issue: { ...ISSUE_PROPERTY, description: "The other issue, identifier such as ENG-123." },
        type: { type: "string", enum: RELATION_TYPES },
        from: { ...ISSUE_PROPERTY, description: "This agent's ticket (default) or an issue it created." },
      },
      required: ["issue", "type"],
      additionalProperties: false,
    },
    async run(input) {
      if (!RELATION_TYPES.includes(input.type)) throw new Error("type must be one of: " + RELATION_TYPES.join(", "));
      const other = text(input.issue, "issue", 100);
      const { issue: from } = await writable(input.from, "removing relations from it");
      const ids = matchingRelations(await linear(RELATIONS, { id: from.id }), other, input.type);
      // Nothing to remove is the state the call asks for (a retry after an unclear answer lands here).
      if (!ids.length) return { removed: false, from: from.identifier, type: input.type, issue: other, note: "No such relation; get_issue lists the relations " + from.identifier + " has." };
      for (const id of ids) {
        const data = await linear("mutation unrelate($id: String!) { issueRelationDelete(id: $id) { success } }", { id });
        if (!data.issueRelationDelete || !data.issueRelationDelete.success) throw new Error("Linear did not remove the relation.");
      }
      return { removed: true, from: from.identifier, type: input.type, issue: other };
    },
  },
  {
    name: "create_issue",
    description: "File a new issue as Paseo. kind=follow_up (default): a substantial finding of your work that the owner should see on its own — a defect, a data, security or money risk, or a missing guarantee a user or another system relies on — with the evidence in the description; fix necessary corrections within the ticket's approved scope here, never optional extensions merely because they are small. Mention optional improvements in your final comment or the pull request body instead. It is created in the team's Backlog state and the ticket's project, related to your ticket, and nothing plans it until the owner promotes it; at most 3 follow-ups per ticket. kind=sub_issue: a sub-issue of this ticket in Todo, at most 10. Check with search_issues that the work is not filed yet. Not for steps only a person can do: use add_manual_task for those.",
    inputSchema: {
      type: "object",
      properties: {
        title: { type: "string", minLength: 1, maxLength: 200 },
        description: { type: "string", minLength: 1, maxLength: 20000, description: "Markdown: the problem, evidence, goal and when it is done, readable without this conversation." },
        kind: { type: "string", enum: ["follow_up", "sub_issue"], description: "Default follow_up (Backlog, related to this ticket); sub_issue makes it a child of this ticket in Todo." },
        relation: { type: "string", enum: ["related", "blocks", "blocked_by"], description: "Follow-ups only, read as \"<new issue> blocks <this ticket>\". Default related." },
      },
      required: ["title", "description"],
      additionalProperties: false,
    },
    async run(input) {
      const title = text(input.title, "title", 200);
      const body = text(input.description, "description", 20000);
      const kind = input.kind === undefined ? "follow_up" : input.kind;
      if (kind !== "follow_up" && kind !== "sub_issue") throw new Error("kind must be follow_up or sub_issue.");
      const relation = input.relation === undefined ? "related" : input.relation;
      if (!["related", "blocks", "blocked_by"].includes(relation)) throw new Error("relation must be related, blocks or blocked_by.");
      if (kind === "sub_issue" && input.relation !== undefined) throw new Error("relation applies to follow-ups only; a sub-issue is already linked as a child.");
      const origin = await loadIssue(undefined);
      if (!origin.team) throw new Error("Linear did not return this ticket's team.");
      const created = await createdIssues();
      // A retried call returns the issue it already made instead of filing a duplicate.
      const existing = created.find((record) => record.title.trim().toLowerCase() === title.toLowerCase());
      if (existing) return { identifier: existing.identifier, url: existing.url, deduped: true };
      const limit = kind === "follow_up" ? MAX_FOLLOW_UPS : MAX_SUB_ISSUES;
      const filed = created.filter((record) => record.kind === kind || record.kind === undefined).length;
      if (filed >= limit) throw new Error("This agent already filed " + limit + " " + (kind === "follow_up" ? "follow-ups" : "sub-issues") + " for " + origin.identifier + ", the limit." + (kind === "follow_up" ? " Only substantial findings become follow-ups; mention the rest in your final comment." : " Ask the owner before filing more."));
      // A follow-up waits in Backlog: nothing plans it until the owner promotes it. A team without
      // a backlog state gets no stateId, so Linear files it in the team's default state.
      const all = states(origin);
      const target = kind === "follow_up" ? all.find((s) => s.type === "backlog") : all.find((s) => s.type === "unstarted");
      const payload = { teamId: origin.team.id, title, description: body + "\n\n---\nFiled by the Paseo agent working on " + origin.identifier + "." };
      if (target) payload.stateId = target.id;
      if (origin.project) payload.projectId = origin.project.id;
      if (kind === "sub_issue") payload.parentId = origin.id;
      const data = await linear("mutation createIssue($input: IssueCreateInput!) { issueCreate(input: $input) { success issue { id identifier url } } }", { input: payload });
      const issue = data.issueCreate && data.issueCreate.success && data.issueCreate.issue;
      if (!issue) throw new Error("Linear did not create the issue.");
      try {
        await writePrivate(CREATED_DIRECTORY, issue.id + ".json", { id: issue.id, identifier: issue.identifier, url: issue.url, title, kind, origin: origin.identifier, createdAt: new Date().toISOString() });
      } catch (error) {
        throw new Error("Created " + issue.identifier + " but could not record it, so it cannot be edited through these tools: " + (error instanceof Error ? error.message : String(error)));
      }
      if (kind === "follow_up") {
        try { await relate(issue, origin, relation); } catch (error) {
          throw new Error("Created " + issue.identifier + " but could not relate it to " + origin.identifier + " (retry with add_relation): " + (error instanceof Error ? error.message : String(error)));
        }
      }
      return { identifier: issue.identifier, url: issue.url, kind, status: target ? target.name : null, deduped: false };
    },
  },
  {
    name: "update_issue",
    description: "Change the title or description of an issue this agent created with create_issue. Other issues, this agent's own ticket included, keep their text: comment instead.",
    inputSchema: {
      type: "object",
      properties: { issue: { ...ISSUE_PROPERTY, description: "Identifier of an issue this agent created." }, title: { type: "string", minLength: 1, maxLength: 200 }, description: { type: "string", minLength: 1, maxLength: 20000 } },
      required: ["issue"],
      additionalProperties: false,
    },
    async run(input) {
      const changes = {};
      if (input.title !== undefined) changes.title = text(input.title, "title", 200);
      if (input.description !== undefined) changes.description = text(input.description, "description", 20000);
      if (!Object.keys(changes).length) throw new Error("Give a new title, description or both.");
      const { issue, scope } = await writable(text(input.issue, "issue", 100), "editing its text");
      if (scope !== "created") throw new Error(issue.identifier + " is this agent's own ticket; its title and description stay as the owner wrote them. Comment instead.");
      const data = await linear("mutation edit($id: String!, $input: IssueUpdateInput!) { issueUpdate(id: $id, input: $input) { success } }", { id: issue.id, input: changes });
      if (!data.issueUpdate || !data.issueUpdate.success) throw new Error("Linear did not apply the change.");
      return { updated: true, issue: issue.identifier, fields: Object.keys(changes) };
    },
  },
  {
    name: "steward_verdict",
    description: "For Paseo's verifier only. Recovery diagnosticians inspect supplied facts and repository files using read/glob/grep and allowlisted read-only ticket tools; no shell, eval, writes, nested tools or agent creation. Record one verdict and stop. A recovery diagnostic uses continue (instruction for the existing worker), replace (instruction, only after process absence), wait (reason, instruction naming the check, checkInSeconds 30 to 300), or ask_owner (reason, question, options as an array of 1 to 6 strings; owner-only decision/access/approval, never work an agent can do). A completion verifier uses close, resume, park or ask_owner. The generation's role constrains accepted verdicts.",
    inputSchema: {
      type: "object",
      properties: {
        verdict: { type: "string", enum: VERDICT_KINDS, description: "The action this verifier generation recommends." },
        instruction: { type: "string", minLength: 1, maxLength: 4000, description: "resume/continue/replace: concrete remaining work; wait: the check that ends the wait." },
        checkInSeconds: { type: "integer", minimum: 30, maximum: 300, description: "wait: seconds from now until the check, 30 to 300. Paseo computes the time, so prefer this over nextCheckAt." },
        nextCheckAt: { type: "string", maxLength: 40, description: "wait, only without checkInSeconds: ISO timestamp more than now and at most five minutes ahead by the server's clock." },
        blockedBy: { type: "string", pattern: "^[A-Za-z0-9-]{1,40}$", description: "park: the identifier of the ticket this one waits for, for example ENG-42." },
        dueDate: { type: "string", pattern: "^\\d{4}-\\d{2}-\\d{2}$", description: "park: the date (YYYY-MM-DD) the wait is due, when it has one." },
        reason: { type: "string", minLength: 1, maxLength: 2000, description: "park: why the ticket is parked, and what ends the wait; wait: what is being waited for; ask_owner: why only the owner can decide." },
        question: { type: "string", minLength: 1, maxLength: 2000, description: "ask_owner: the one question the owner must answer." },
        options: { type: "array", minItems: 1, maxItems: 6, items: { type: "string", minLength: 1, maxLength: 300 }, description: "ask_owner: the options the owner can choose, one array item per option, each at most 300 characters." },
      },
      required: ["verdict"],
      additionalProperties: false,
    },
    async run(input) {
      if (verifierArg === undefined) throw new Error("This server was not started as a steward verifier; only the verifier Paseo's ticket steward starts records a verdict.");
      if (VERDICT_DIRECTORY === null) throw new Error("This server is read-only; a verdict is recorded by the verifier the steward starts.");
      if (!VERDICT_KINDS.includes(input.verdict)) throw new Error("verdict must be one of: " + VERDICT_KINDS.join(", "));
      const instruction = input.instruction === undefined ? null : text(input.instruction, "instruction", 4000);
      const blockedBy = input.blockedBy === undefined ? null : text(input.blockedBy, "blockedBy", 40);
      const dueDate = input.dueDate === undefined ? null : text(input.dueDate, "dueDate", 10);
      const reason = input.reason === undefined ? null : text(input.reason, "reason", 2000);
      const question = input.question === undefined ? null : text(input.question, "question", 2000);
      const options = input.options === undefined ? null : optionList(input.options);
      const now = Date.now();
      if (input.checkInSeconds !== undefined && input.nextCheckAt !== undefined) throw new Error("Give checkInSeconds or nextCheckAt, not both.");
      if (input.checkInSeconds !== undefined && (!Number.isInteger(input.checkInSeconds) || input.checkInSeconds < 30 || input.checkInSeconds > 300)) throw new Error("checkInSeconds must be a whole number from 30 to 300.");
      const nextCheckAt = input.checkInSeconds !== undefined ? new Date(now + input.checkInSeconds * 1000).toISOString() : input.nextCheckAt === undefined ? null : text(input.nextCheckAt, "nextCheckAt", 40);
      if (["continue", "replace"].includes(input.verdict) && !instruction) throw new Error(input.verdict + " needs a concrete instruction.");
      if (input.verdict === "wait") waitCheck(reason, instruction, nextCheckAt, now);
      if (DIAGNOSTIC && input.verdict === "ask_owner" && !reason) throw new Error("ask_owner needs evidence that bounded automatic diagnosis cannot safely advance.");
      if (input.verdict === "resume" && !instruction) throw new Error("resume needs instruction: what the agent must still do.");
      if (input.verdict === "park" && !reason) throw new Error("park needs reason: why the ticket is parked.");
      if (input.verdict === "ask_owner" && (!question || !options)) throw new Error("ask_owner needs question and options.");
      const names = await readdir(VERDICT_DIRECTORY).catch(() => []);
      const recorded = await Promise.all(names.filter((name) => name.endsWith(".json")).map((name) => readFile(join(VERDICT_DIRECTORY, name), "utf8").then((raw) => JSON.parse(raw), () => null).catch(() => null)));
      if (recorded.some((record) => record && record.verifier === verifierArg)) throw new Error("A verdict was already recorded for this verifier; only the first one counts.");
      await writePrivate(VERDICT_DIRECTORY, randomUUID() + ".json", { issueId, at: new Date(now).toISOString(), verifier: verifierArg, verdict: input.verdict, instruction, blockedBy, dueDate, reason, question, options, nextCheckAt });
      return { recorded: true, verdict: input.verdict, ticket: issueId };
    },
  },
  {
    name: "add_manual_task",
    description: "Register a step a person must do outside the pull request (environment variables, secrets, Railway/Linear/GitHub/Paseo settings, webhooks, integrations). It becomes a sub-issue of this ticket assigned to the owner, who is notified. Never put secret values in it. Give a check command whenever one can prove the step is done: it runs when the owner marks the task done, and a failing check reopens it.",
    inputSchema: {
      type: "object",
      properties: {
        title: { type: "string", minLength: 1, maxLength: 200, description: "Short imperative, for example: Set LINEAR_API_KEY on batch-service (staging)" },
        steps: { type: "string", minLength: 1, maxLength: 10000, description: "Markdown: exact names, commands and UI paths; where to get each secret, never its value." },
        when: { type: "string", enum: MANUAL_WHEN, description: "before_merge blocks the merge; after_merge becomes due when the pull request is merged; anytime is due now without blocking." },
        check: { type: "string", minLength: 1, maxLength: 2000, description: "Optional shell command that exits 0 once the step is done. It must not print secret values." },
      },
      required: ["title", "steps", "when"],
      additionalProperties: false,
    },
    async run(input) {
      const title = text(input.title, "title", 200);
      const steps = text(input.steps, "steps", 10000);
      if (!MANUAL_WHEN.includes(input.when)) throw new Error("when must be one of: " + MANUAL_WHEN.join(", "));
      const check = input.check === undefined ? null : text(input.check, "check", 2000);
      const data = await linear(MANUAL, { id: issueId });
      const issue = data.issue;
      if (!issue || !issue.team) throw new Error("Linear did not return this ticket. Check that the host's Linear connection can see it.");
      const owner = await withKey("query owner { viewer { id } }", {}, []);
      const viewer = owner.viewer && owner.viewer.id;
      if (!viewer) throw new Error("Linear did not return the connected user.");
      const wanted = title.toLowerCase();
      const children = (issue.children && issue.children.nodes) || [];
      const finished = (child) => FINISHED_TYPES.includes(child.state && child.state.type);
      // Linear's children list can lag behind a task created a moment ago; the local record does not.
      const existing = children.find((child) => child.title.trim().toLowerCase() === wanted && !finished(child))
        || (await recordedManualTasks()).find((task) => task.parentId === issue.id && task.title.trim().toLowerCase() === wanted && !children.some((child) => child.id === task.id && finished(child)));
      if (existing) return { identifier: existing.identifier, url: existing.url, deduped: true };
      const all = states(issue);
      const unstarted = all.find((s) => s.type === "unstarted");
      const target = input.when === "after_merge" ? all.find((s) => s.type === "backlog") || unstarted : unstarted;
      const description = steps + "\n\n---\nManual task for " + issue.identifier + ", " + WHEN_TEXT[input.when] + "." + (check ? " Marking it done runs this check, and a failing check reopens it:\n\n    " + check.split("\n").join("\n    ") : "");
      const payload = { teamId: issue.team.id, title, description, parentId: issue.id, assigneeId: viewer };
      if (target) payload.stateId = target.id;
      if (issue.project) payload.projectId = issue.project.id;
      const created = await linear("mutation manualTask($input: IssueCreateInput!) { issueCreate(input: $input) { success issue { id identifier url } } }", { input: payload });
      const task = created.issueCreate && created.issueCreate.success && created.issueCreate.issue;
      if (!task) throw new Error("Linear did not create the task.");
      if (input.when === "before_merge") {
        const related = await linear("mutation manualBlocker($input: IssueRelationCreateInput!) { issueRelationCreate(input: $input) { success } }", { input: { issueId: task.id, relatedIssueId: issue.id, type: "blocks" } });
        if (!related.issueRelationCreate || !related.issueRelationCreate.success) throw new Error("Created " + task.identifier + " but Linear did not mark it as blocking this ticket.");
      }
      try {
        await writePrivate(MANUAL_DIRECTORY, task.id + ".json", { id: task.id, identifier: task.identifier, url: task.url, title, parentId: issue.id, parentIdentifier: issue.identifier, when: input.when, check, cwd: process.cwd(), createdAt: new Date().toISOString(), announced: false, activated: input.when !== "after_merge", verifiedAt: null });
      } catch (error) {
        throw new Error("Created " + task.identifier + " but could not record it for the Paseo plugin: " + (error instanceof Error ? error.message : String(error)));
      }
      return { identifier: task.identifier, url: task.url, when: input.when, deduped: false };
    },
  },
];

// Write tools are simply not mounted in read-only mode: tools/call for one answers "Unknown tool",
// the same as for a name that was never a tool. A verifier (the steward's --verifier marker) gets
// the read tools and the single tool it reports through — never a mutation tool, whatever its brief
// says: a read-only judgement must not be able to change Linear.
const READ_TOOLS = ["get_ticket", "get_issue", "get_comments", "search_issues"];
const exposed = readOnly
  ? tools.filter((tool) => tool.name === "get_issue" || tool.name === "search_issues")
  : verifierArg !== undefined
    ? tools.filter((tool) => READ_TOOLS.includes(tool.name) || tool.name === "steward_verdict")
    : tools.filter((tool) => tool.name !== "steward_verdict");

function send(message) { process.stdout.write(JSON.stringify(message) + "\n"); }

async function handle(message) {
  if (!message || typeof message !== "object" || Array.isArray(message)) return send({ jsonrpc: "2.0", id: null, error: { code: -32600, message: "Invalid Request" } });
  const { id, method, params } = message;
  const validId = id === undefined || typeof id === "string" || (typeof id === "number" && Number.isFinite(id));
  if (message.jsonrpc !== "2.0" || typeof method !== "string" || !validId) {
    return send({ jsonrpc: "2.0", id: validId && id !== undefined ? id : null, error: { code: -32600, message: "Invalid Request" } });
  }
  // A message without an id is a notification: never run a tool for it.
  if (id === undefined) return;
  const reply = (result) => { if (id !== undefined) send({ jsonrpc: "2.0", id, result }); };
  const fail = (code, text) => { if (id !== undefined) send({ jsonrpc: "2.0", id, error: { code, message: text } }); };
  if (method === "initialize") {
    return reply({
      protocolVersion: (params && params.protocolVersion) || "2025-06-18",
      capabilities: { tools: {} },
      serverInfo: { name: "linear-ticket", version: "1.0.0" },
      instructions: readOnly
        ? "Reads cover any Linear issue: search with search_issues, then open one with get_issue. This server is read-only and writes nothing to Linear."
        : "Reads cover any Linear issue. Writes go out as Paseo: comments and relations on any issue (relations from the ticket this agent was launched from or an issue it created), and edits of the comments this agent posted; status and links on that ticket and the issues it created; evidence files (attach_file) on the ticket and its sub-issues; title and description only on the issues it created.",
    });
  }
  if (method === "ping") return reply({});
  if (method === "tools/list") return reply({ tools: exposed.map(({ run, ...tool }) => tool) });
  if (method === "tools/call") {
    const tool = exposed.find((t) => t.name === (params && params.name));
    if (!tool) return fail(-32602, "Unknown tool");
    const args = params && params.arguments;
    if (args !== undefined && (!args || typeof args !== "object" || Array.isArray(args))) return fail(-32602, "arguments must be an object");
    if (inFlight >= MAX_IN_FLIGHT) return reply({ content: [{ type: "text", text: "Too many Linear calls at once; retry when the others finish." }], isError: true });
    inFlight++;
    try {
      const result = await toolContext.run(tool.name, () => tool.run((params && params.arguments) || {}));
      return reply({ content: [{ type: "text", text: JSON.stringify(result, null, 2) }] });
    } catch (error) {
      return reply({ content: [{ type: "text", text: error instanceof Error ? error.message : "The Linear request failed." }], isError: true });
    } finally { inFlight--; }
  }
  fail(-32601, "Method not found");
}

function receive(line) {
  if (!line.trim()) return;
  let message;
  try { message = JSON.parse(line); } catch { return send({ jsonrpc: "2.0", id: null, error: { code: -32700, message: "Parse error" } }); }
  void handle(message).catch(() => send({ jsonrpc: "2.0", id: null, error: { code: -32603, message: "Internal error" } }));
}

// Lines are capped before parsing; an oversized line is dropped up to its newline.
let buffer = "";
let discarding = false;
process.stdin.setEncoding("utf8");
process.stdin.on("data", (chunk) => {
  buffer += chunk;
  let newline;
  while ((newline = buffer.indexOf("\n")) >= 0) {
    const line = buffer.slice(0, newline);
    buffer = buffer.slice(newline + 1);
    if (discarding) { discarding = false; continue; }
    if (Buffer.byteLength(line) > MAX_LINE_BYTES) { send({ jsonrpc: "2.0", id: null, error: { code: -32600, message: "Request too large" } }); continue; }
    receive(line);
  }
  if (Buffer.byteLength(buffer) > MAX_LINE_BYTES) {
    if (!discarding) send({ jsonrpc: "2.0", id: null, error: { code: -32600, message: "Request too large" } });
    discarding = true;
    buffer = "";
  }
});
process.stdin.on("end", () => { if (!discarding) receive(buffer); });
`;
