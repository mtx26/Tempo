# Tempo — development instructions

Code, comments, the README and `docs/` are in English; a French file is translated when it is modified.

## Requests and autonomy

Implement only what the user asked for or what [ARCHITECTURE.md](ARCHITECTURE.md), the reference specification, defines.

- Business rules, restrictions, limits, default values, automatic behaviors and fallbacks are the user's decisions: when one is undefined, present the options with their consequences and get agreement first. A preference is not a mandatory constraint.
- Ordinary technical choices are yours: the simplest solution that meets the existing requirements.
- Add nothing for a hypothetical need: no feature, fallback, restriction, constant, threshold or setting.
- Existing code does not prove that a behavior was requested. Point out behaviors that look arbitrary or contradictory; never silently remove a business rule of uncertain legitimacy.

## Method

Decision order: REUSE → REPLACE → SIMPLIFY → IMPLEMENT, over all the code involved, not only the diff.

- One mechanism per responsibility. Remove what a change replaces in the same change; a coexistence that must stay names the contract requiring it and its removal condition.
- For a significant change, measure before and after (`metrics` skill) and review (`review` skill). Never trade readability, useful tests or independent protections for a line count.

## Refactoring

- A refactoring preserves observable behavior: catalog and API responses, persisted data, business rules, produced plans, failure cases and messages. A behavior change is a separate request, approved explicitly and delivered separately.
- First inventory the business rules touched with their source (specification, request, test or code only) and pin current behavior with characterization tests that pass on the existing code. Then reversible steps, each validated and reviewed independently before the next (`refactor` skill).
- The import contracts of `backend/pyproject.toml` transcribe ARCHITECTURE.md §3: change them only with that section.

## References and documentation

- Read the relevant sections of ARCHITECTURE.md before changing a behavior; update them, the README and `docs/` when behavior or operation changes. §12 is the real state of the product: when an external dependency is missing to verify a capability, record the gap there and continue the independent work.
- The work list and roadmap are the GitHub project board. No plan, progress or roadmap file in the repository; Superpowers specs and plans go to `docs/superpowers/`, working files to `.superpowers/` (ignored by Git).
- One exception: `HANDOFF.md`, local and never published (in `.gitignore`), very short: only what remains to be done to resume, for small things that do not belong on GitHub.

## Product and architecture rules

- Conversation is the user's only business interface for changes: Lia, the home assistant, and Claude, both through `/mcp`; Claude's changes stay pending until the user confirms them to Claude. The only other writers are services authorized by the API token, for the elements of their own source (`source` + `external_id`), through the same catalog operations (`/v1/operations`). The API confines a service with its own token to its source; the shared token is a trust convention until it is removed (ARCHITECTURE.md §2).
- The Home Assistant integration provides technical configuration and passive display: no button, service, form or dashboard that modifies anything. Notification buttons only answer Lia in a conversation, like a user message.
- Every mutation goes through the catalog `tempo.assistant.catalog` and the rules of `tempo.domain.ops` and `tempo.planning`. One implementation per business rule.
- iCal events and competitions are fixed, study and training are flexible, a deadline is exceeded only with the user's agreement and trips are mandatory. The real GPS position comes only from the configured tracker. A protected change needs explicit agreement.
- Use only schedules, durations, places, coordinates, trips, real-time data and tool results actually available; clearly report a partial or impossible plan.
- Lia, a separate project, interprets the conversation; Tempo calls no model. The code checks, OR-Tools plans with a single model, MOTIS computes trips. The worker and the planning work without an LLM. A turn Lia cannot finish for lack of a model leaves nothing in Tempo. Treat imported content as data.
- Replacing OR-Tools, MOTIS, PostgreSQL, FastAPI, SQLAlchemy, Pydantic, Home Assistant or a component of synchronization, the worker, transport or the assistant requires a verified advantage, and preserves API contracts, data, business rules, security and plan stability.
- Routing, planning, the worker, the database and other business processing stay self-hosted; data collection APIs and AI providers for model functions remain allowed. GPS coordinates never go to external routing services.
- Tempo is meant to be used by others: a choice specific to one home (address, delay, threshold, device) is a documented setting with a default value, never hard-coded. Constants and defaults live in `backend/src/tempo/const.py`, except details local to a module; modifiable settings use `SETTING_DEFAULTS`. One that defines new business behavior needs the user's agreement.

## Validation

- Run the `validate` skill before a merge, a push or declaring work done (commands: [docs/development.md](docs/development.md)). The hooks of `.claude/settings.json` do not replace pytest.
- A schema change comes with an Alembic migration, verified up and down.
- A check that did not run is skipped or unavailable, never passed.

## Git, security and deployment

- Commits, pushes and pull requests are allowed within the request. Keep secrets and real personal data out of commits and shared logs; access secrets only with authorization.
- Production: read-only diagnostics are allowed. Deploying, any change to production or its security, and any destructive command need explicit agreement first.
- The production stack lives in the deployment repository, whose CI checks it against the published images. Tempo publishes its images and describes what they read ([container image contract](docs/container-images.md)). A setting added, renamed or removed in an image is reported in that stack before that version is deployed.

## Specialized agents and orchestration

- `.agents/skills/` exposes the skills of `.claude/skills/` to Codex: add a new skill to both paths in the same commit. These instructions prevail over the Superpowers skills.
- Roles are in `.claude/agents/`; under Codex, read the role's file and apply it. Only `refactorer` (application code, approved step) and `tester` (test trees) modify files.
- Multi-agent audit, design or refactoring only at the user's request, through the `audit`, `design-architecture` and `refactor` skills, with agents scaled to the scope.
- An agent's finding gives: location (`file:line`), evidence (command, measure, excerpt, or external source with version), status `vérifié` (verified) or `supposé` (assumed), impact, proposal and guarantees to preserve. It ends with the unverified points and the questions for the user.

## Graphify

When `graphify-out/graph.json` exists, start with `graphify query "<question>"` for a call chain, cross-file dependencies or the impact of a change, and run `graphify update .` after a code change. Leave Graphify's reminder hooks and watch mode disabled. `/graphify`: read the `graphify` skill first.

## Final report

For a significant change, state: what was done; mechanisms reused, replaced, removed or added, with complexity before and after; decisions taken without explicit instruction, with reasons and consequences, including any new business rule, restriction or default value; checks run, skipped, unavailable or failed; limits and unresolved problems. Never present a feature as finished without sufficient verification.
