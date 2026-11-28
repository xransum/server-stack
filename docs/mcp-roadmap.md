# MCP Roadmap

Personal MCP server fleet for xransum.com. Each service is a separate MCP connector
in Claude, with its own hostname, GitHub OAuth app, SQLite database, and Docker
container. Services are added individually and authenticated once per connector.

See `docs/mcp-conventions.md` for standards every service follows.

---

## Status Table

| Name | Purpose | Status | Notes |
|---|---|---|---|
| [spotbook](spotbook.md) | Places, activities, and visits by area. Google hours, travel times, visit log. | **Live** (merged to main) | Follow-up: spotbook-handles job queued. See `docs/mcp-jobs/spotbook-handles.md`. |
| [liftbook](liftbook.md) | Workout and body tracking. Sessions, sets, PRs, volume trends, weight suggestions. | **Planned** | Data currently in claude.ai artifact DB; export needed before import. |
| [mealbook](mealbook.md) | Meal logging, macro tracking, pantry and food database integration. | **Idea — needs scoping** | Open questions on food data source and liftbook integration. See doc. |
| [cookbook](cookbook.md) | 70K+ recipe collection (xransum/recipes). Search, pantry matching, shopping lists, personal recipes. | **Backlog — no timeline** | Big project, deferred. Full spec saved at `docs/mcp-jobs/cookbook.md`. |

---

## Proposed Build Order

**Status: awaiting confirmation before any work starts.**

| # | Job | Depends on |
|---|---|---|
| 1 | spotbook-handles | spotbook live (done) |
| 2 | mcp-common (shared package) | spotbook-handles done; decision to build shared package (open) |
| 3 | liftbook | mcp-common (or copy from spotbook if deferred) |
| 4 | mealbook | liftbook (bodyweight question), food data source decision |
| 5 | cookbook | backlog, no timeline |

The shared `mcp-common` package (step 2) is an open decision — see `AGENTS.md` open
decisions and `docs/mcp-conventions.md`. If deferred, liftbook copies auth/db/cap
helpers from spotbook directly and mcp-common is built retroactively.

---

## Port Table

| Service | Port | Host |
|---|---|---|
| spotbook | 8086 | media-vm |
| liftbook | unassigned | media-vm |
| mealbook | unassigned | media-vm |
| cookbook | unassigned | media-vm |

---

## Data Migration Note

The following personal datasets currently live in **claude.ai artifact databases** that
no agent can read directly. Exports must be done manually from the Claude chat session
as JSON files and then handed to the agent that will perform the import.

| Dataset | Destination service | Export format |
|---|---|---|
| Workout Log | liftbook | JSON: `{date, day, notes, exercises[{name, note, sets[{r,w}]}]}` |
| Workout Plan | liftbook | JSON (structure TBD at export time) |
| Food Guide | mealbook | JSON (structure TBD at export time) |
| Portion Cheat Sheet | mealbook | JSON (structure TBD at export time) |
| Meal Planner | mealbook | JSON (structure TBD at export time) |

**Open item:** establish an export workflow and format per dataset before each service
build begins. No data should be re-entered manually.

---

## Job Specs

Detailed build specs for queued jobs are saved verbatim in `docs/mcp-jobs/`:

| File | Job |
|---|---|
| `docs/mcp-jobs/spotbook-handles.md` | Handles, resolver, get/update/delete for spotbook |
| `docs/mcp-jobs/cookbook.md` | Full cookbook build spec (backlog) |
