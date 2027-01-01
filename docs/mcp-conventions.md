# MCP Conventions

Standards every personal MCP service in this repo follows. Each entry is recorded as
a decision with a short reason so future maintainers (or agents) understand why the
rule exists and what was rejected.

See `docs/mcp-roadmap.md` for the service index and build order.

---

## Naming

**Decision:** kebab-case service names throughout.

| Artifact | Pattern | Example |
|---|---|---|
| Service name | `kebab-case` | `spotbook`, `liftbook` |
| Docker directory | `docker/<name>/` | `docker/spotbook/` |
| Service doc | `docs/<name>.md` | `docs/spotbook.md` |
| Env var prefix | `<NAME>_` (uppercase) | `SPOTBOOK_`, `LIFTBOOK_` |
| Hostname | `<name>.xransum.com` | `spotbook.xransum.com` |
| Compose service | same as service name | `spotbook` |

**Reason:** consistent naming makes it obvious which file, variable, or host belongs to
which service. No exceptions to prevent drift.

### Port Table

One port per service, recorded here. Never reuse a port across services.

| Service | Port |
|---|---|
| spotbook | 8086 |
| liftbook | 8087 |
| mealbook | 8088 |
| cookbook | 8089 |

Assign the next available port in the 8080–8099 range when a service is built.

---

## CRUD — Every Entity Gets Four Tools

**Decision:** every entity exposed by a service has `list`, `get`, `update`, and
`delete` tools. Soft delete by default (`archived` flag); hard delete requires an
explicit `hard=true` parameter and additional safeguards (e.g. remove dependent
records).

**Reason:** agents (and users) need to correct mistakes. A write-only or read-only
surface forces workarounds and leads to stale data accumulating. Soft delete preserves
history and allows restore.

**Rejected:** omitting delete on the assumption data is always additive — rejected
because personal data always needs correction and cleanup.

---

## Handles and Resolver

**Decision:** every entity gets a human-readable handle (lowercase slug, `a-z 0-9`
and hyphens, max 40 chars, unique including archived). Entities also support aliases
(a list of alternate names). One shared `resolve(ref)` function accepts UUID, handle,
alias, or display name (case-insensitive). Ambiguous matches return a candidate list
and never guess.

**Reason:** agents work better with names than UUIDs. Handles are stable across renames
(old handle becomes an alias automatically). Ambiguity errors force the agent to
confirm rather than silently operate on the wrong record.

**Rejected:** UUID-only references — rejected because they are opaque and require the
agent to maintain a mental mapping. Name-only lookup without handles — rejected because
display names can change and collide.

---

## Idempotent Writes

**Decision:** write tools accept a client-supplied `id` (UUID). If a record with that
id already exists, the write is a no-op or update rather than a duplicate insert.

**Reason:** MCP tool calls can be retried by the client on timeout or error. Without
idempotency, retries create duplicate records (e.g. double-logged visits, duplicate
spots).

---

## Datetime Handling

**Decision:** a datetime string without a UTC offset is interpreted in the user's
timezone or the place/area's timezone, never UTC. UTC offsets are stored in the
database alongside timestamps. The service's configured default timezone is used as a
fallback when no place timezone is available.

**Reason:** personal data (visit times, workout sessions, meal logs) is always local
time. Storing or interpreting as UTC silently shifts times and corrupts trend data
(e.g. a 10 PM visit appearing as 3 AM the next day).

**Rejected:** always UTC — rejected because it requires every caller to convert and
silently breaks when they don't.

---

## Tool Result Size

**Decision:** list and search tools return short summaries (handle, name, one-line
description, key fields). Full detail — including all notes, hours, history — is
returned only by `get_<entity>`. Hard limits on list results (default 25, max 100).

**Reason:** MCP responses feed directly into the model context window. Large list
results bloat the context and crowd out other information. Agents can call `get` for
detail when needed.

---

## Tool Hints

**Decision:** read-only tools carry `readOnlyHint = true` in their MCP metadata. Tool
descriptions explicitly tell Claude to prefer handles and names over ids, and to call
`list_<entities>` with a query before attempting a lookup by id if unsure.

**Reason:** `readOnlyHint` lets Claude plan tool calls more efficiently (read-only calls
are safe to parallelize or retry). Explicit guidance in descriptions reduces incorrect
tool usage patterns observed in practice.

---

## Data Safety

**Decision:** the following rules apply to every service.

1. **Schema versioning:** `SCHEMA_VERSION` integer in the DB. Every migration is
   idempotent and tested against a copy of a real database with data.
2. **Backup before migration:** reuse `backup.py` to snapshot the DB before any schema
   change runs. Never migrate without a backup in place.
3. **Daily online backup:** SQLite `.backup()` API (safe for live DBs), 14 copies kept,
   stored to a named path separate from the live DB. Backup scheduler runs at 03:00 UTC.
4. **Export tool:** every service exposes an `export` tool that dumps all personal data
   as JSON. The export must be runnable without stopping the container.
5. **Personal DB separate from derived/rebuildable data:** irreplaceable personal
   records (visits, ratings, notes, personal recipes, workout logs) live in a separate
   SQLite file from data that can be rebuilt from a public source (e.g. recipe index,
   Google place cache). The personal DB is the only file that must be backed up.
6. **SQLite on local disk, never NFS:** named Docker volumes on the host's local disk.
   NFS introduces locking issues and unreliable `fsync` behaviour under SQLite WAL mode.

**Reason for separate personal DB:** blast radius isolation. If a rebuild script
corrupts the derived DB, personal data is unaffected. Independent restore paths. Health
data (liftbook, mealbook) must never share a file with place cache or recipe index.

---

## Cost Controls (Paid APIs)

**Decision:** where a service calls a paid API, apply two layers of protection.

1. **Code caps:** atomic SQLite check-and-increment before every API call. Monthly cap
   at 80% of the free tier. Daily burst limit at 10% of the monthly cap. One Discord
   alert per SKU per month when usage crosses 80% of the monthly cap.
2. **Cloud Console hard quotas:** set at the provider level as a last-resort backstop.

Expose a `usage_status` tool that shows all cap counters, percentages, and reset date.
Call it before batch operations.

**Reason:** personal homelab services have no billing alert infrastructure beyond what
is built in. Without two layers, a bug or an aggressive agent session can generate
unexpected charges. The 80% cap preserves headroom without blocking normal use.

---

## Ops

**Decision:** the following apply to every service container.

1. **Non-root container:** run as a dedicated non-root user. Create the user in the
   Dockerfile; `chown` data directories at build time or via an entrypoint script.
   *Known issue: spotbook currently runs as root due to a named volume ownership
   problem introduced in commit ee303d2. Fix is tracked in the spotbook-handles job.*
2. **`/health` endpoint:** returns `{"status": "ok"}` with HTTP 200. No auth required.
   Used by NPM health checks and manual verification after deploy.
3. **Logs to stdout:** structured log lines, no secrets, no personal data, no place
   names or visit details in log output. Operational events only (startup, errors,
   backup status, cap warnings).
4. **Discord webhook (optional):** per-service env var `<NAME>_DISCORD_WEBHOOK_URL`.
   Carries operational events only (startup, schema migration, cap warnings, backup
   failures). Never includes personal data. Requires `User-Agent: <name>/1.0` header
   to avoid 403s.

---

## Connector Setup (Gotchas Learned from spotbook)

This section records every non-obvious step required to wire a new MCP service into
Claude. Future services will hit the same issues.

**Streamable HTTP transport:**
- MCP endpoint at `/mcp` (Streamable HTTP, not SSE).
- SDK default DNS-rebinding protection returns HTTP 421 for any non-localhost hostname.
  Fix: pass `TransportSecuritySettings(allowed_hosts=["<name>.xransum.com"])` to the
  server constructor.
- uvicorn behind NPM needs `--proxy-headers --forwarded-allow-ips=*` or the SDK sees
  the wrong host and rejects requests.

**NPM proxy host:**
- Add `proxy_buffering off` to the NPM advanced config for the proxy host. Without it,
  streaming MCP responses are buffered and the connector times out.
- Do not add an NPM access list to the MCP proxy host. Claude's auth callback comes
  from claude.ai, not the homelab network, so an IP-based access list blocks it.

**Cloudflare Tunnel:**
- Add an ingress rule for `<name>.xransum.com` → `nginx-proxy-manager:80` in the
  tunnel config. The tunnel token must have Zone:Edit scope (`CF_TUNNEL_EDIT_TOKEN`).
- The CF tunnel does not auto-create DNS records for token-managed tunnels. Create the
  CNAME manually in the Cloudflare dashboard after adding the ingress rule.

**GitHub OAuth (one app per service):**
- Each service gets its own GitHub OAuth app. Reason: GitHub OAuth apps register a
  single callback URL; sharing one app across multiple hostnames is not supported.
  *Unverified: whether a GitHub OAuth app supports multiple callback URLs. Assumed
  one-per-service until verified.*
- Callback URL: `https://claude.ai/api/mcp/auth_callback` (Claude's fixed redirect URI).
- Store `CLIENT_ID` and `CLIENT_SECRET` in the gitignored env file on services-vm only.
  Never commit.
- Identity verification: check the numeric GitHub user ID, not the username (usernames
  can change).

**Port binding:**
- Bind to `0.0.0.0:<port>`, not `127.0.0.1:<port>`. NPM on edge-vm reaches services-vm
  over the LAN; `127.0.0.1` blocks it.

---

## Multi-User Identity and Data Isolation

**Decision:** permanent user identity is the numeric GitHub ID (never username, which can change
and be re-registered). All attribution columns (`created_by`, `updated_by`, `user_id`) store
the numeric ID. Display names are a cache only.

**Reason:** usernames can change and can be re-registered by someone else. Using a numeric ID
as the key means a username rename never corrupts attribution or data ownership.

**Rejected:** username as key — rejected because usernames are mutable and not globally unique
over time.

---

## Permission Scopes (Schema Manifest)

Every table in every service must be classified as one of:

| Scope | Meaning | Example |
|---|---|---|
| `PRIVATE` | Lives in `/data/users/<id>/<service>.db` only. Only the owner can access via tools. | liftbook sessions, mealbook meal_log |
| `SHARED_OPEN` | Lives in `/data/shared/<service>.db`. Every allowed user can read and write. | cookbook recipes |
| `SHARED_APPEND_ONLY` | Lives in `/data/shared/<service>.db`. Anyone can append; nobody can edit in place. | future mealbook food catalog |

**Rule:** a manifest test fails if any table is unclassified, or if a shared table holds a column
that is per-user behavior (amounts eaten, usage logs, favorites). New tables are PRIVATE until
explicitly classified.

**No foreign keys across DB files.** Logs keep a title/name snapshot so they survive shared
items being archived.

---

## Identity Helpers

Tool handlers must never accept a `user_id`, `user`, `label`, or `owner` argument. Identity
comes only from the verified access token via:

```python
from mcp_common.context import current_user
user_id = current_user()  # raises RuntimeError if not authenticated
```

```python
from mcp_common.db import DbRegistry
registry = DbRegistry(data_root="/data", service_name="liftbook", db_class=Db)
db = registry.private_db(current_user())   # per-user private DB
shared = registry.shared_db()              # shared DB (requires shared_db_class)
```

`McpAuthProvider.display_name(user_id)`: returns label > cached GitHub login > "user-<id>".
Never blocks; falls back immediately on GitHub API failure.

---

## Per-User Defaults Rule

A new user's database must never receive another user's data. Seed files must declare a
`"user"` field (numeric GitHub ID or configured label). If the declared user does not match
the new DB's user, skip the seed entirely. New users start with neutral defaults only
(empty food library, no targets, no split configured). First-run messages tell Claude to
ask the user and set the missing configuration — never fall back to another user's value.

---

## No Personal Data in Tool Descriptions

Tool descriptions are visible to every connected user. They must contain nothing personal:
no goal values, no weight targets, no gym-specific notes, no names. If a tool's behavior
depends on a user's settings, say "use the user's configured goal" or "if no goal is set,
prompt the user to configure one".

---

## Testing Checklist

Every service must pass this checklist before merging to main.

| Area | Check |
|---|---|
| Auth | OAuth flow completes end-to-end; expired token is refreshed; unknown user is rejected |
| Schema migration | Migration runs on a copy of a real database with data; idempotent on re-run; backup was taken first |
| Cap behaviour | Cap is enforced before the API call; cap exceeded returns a clear error; daily burst limit works |
| Restart persistence | Container restart does not lose data; schema version survives restart |
| Backup and restore | Daily backup runs; a backup can be restored to a fresh container; 14-copy rotation works |
| No secrets in logs | `docker logs` output contains no API keys, tokens, passwords, or personal data |
| No secrets in git | `git diff HEAD` scan before every push; example.env uses placeholders only |
| `/health` | Returns `{"status": "ok"}` without auth |
| Non-root | `docker exec <name> id` returns a non-root user (uid != 0) |
| Private isolation | Two users with identical data: each sees only their own; using user A's ID as user B returns not-found |
| No personal data in descriptions | No tool description contains goal values, names, or gym-specific notes |
| Manifest | A test fails if a table is unclassified or a shared table holds per-user behavior |
