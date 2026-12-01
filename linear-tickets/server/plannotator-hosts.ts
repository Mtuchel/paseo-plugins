// Plannotator (0.29.6+) answers only Host names it knows: loopback, plus the names listed in
// PLANNOTATOR_ALLOWED_HOSTS, read once when a review server starts. Review links reach its servers
// through `tailscale serve` and the review proxy, which keep this host's MagicDNS name as Host, so
// every Plannotator the plugin starts or hooks must list that name (README, "Plannotator reviews",
// "Allowed host names").
export const PLANNOTATOR_ALLOWED_HOSTS_ENV = "PLANNOTATOR_ALLOWED_HOSTS";

// `current` with `host` added. Entries the owner set stay as they are; a list that already names
// the host or turns the check off (`*`) is returned unchanged, and no host adds nothing.
export function withAllowedHost(current: string | undefined, host: string | null): string | undefined {
  if (!host) return current;
  const entries = (current ?? "").split(",").map((entry) => entry.trim().toLowerCase()).filter(Boolean);
  if (entries.includes("*") || entries.includes(host.toLowerCase())) return current;
  return entries.length ? `${current},${host}` : host;
}
