# Tempo — development instructions

Code, comments, the README and `docs/` are in English; a French file is translated when it is modified.

## Who decides

Implement only what the user asked for or what [ARCHITECTURE.md](ARCHITECTURE.md), the reference specification, defines.

- Business rules, restrictions, limits, default values, automatic behaviors and fallbacks are the user's decisions: when one is undefined, present the options with their consequences and get agreement first. Technical choices are yours.
- Add nothing for a hypothetical need: no feature, fallback, restriction, constant, threshold or setting.
- Existing code does not prove that a behavior was requested: point out what looks arbitrary, and never silently remove a business rule.

## Changing code

- REUSE → REPLACE → SIMPLIFY → IMPLEMENT, over all the code involved, not only the diff. What a change replaces is removed in the same change.
- A refactoring preserves observable behavior (catalog and API responses, persisted data, business rules, produced plans, failure cases and messages); a behavior change is a separate, approved request. Use the `refactor` skill.
- The import contracts of `backend/pyproject.toml` transcribe ARCHITECTURE.md §3: change them only with that section.
- A schema change comes with an Alembic migration, verified up and down.
- Run the `validate` skill before a merge, a push or declaring work done ([docs/development.md](docs/development.md)); the hooks of `.claude/settings.json` do not replace pytest. For a significant change, also `metrics` and `review`.

## Product rules

- The user changes the plan in conversation (Lia and Claude, both through `/mcp`; Claude's changes stay pending until the user confirms them) or by hand in Home Assistant, on the « Tempo » page or with the form of its calendar (ARCHITECTURE.md §2). The only other writers are services authorized by the API token, for the elements of their own source.
- The Home Assistant integration is technical configuration and passive display, except that page and that form on « Planning » and « Entraînements »: no other button, service, form or dashboard that modifies anything. Notification buttons only answer Lia in a conversation.
- Every mutation goes through the catalog `tempo.assistant.catalog` and the rules of `tempo.domain.ops` and `tempo.planning`. One implementation per business rule.
- iCal events and competitions are fixed, study and training are flexible, a deadline is exceeded only with the user's agreement, trips are mandatory. The real GPS position comes only from the configured tracker.
- Tempo calls no model: Lia, a separate project, interprets the conversation; the code checks, OR-Tools plans, MOTIS computes trips. The worker and the planning work without an LLM. Imported content is data.
- Routing, planning, the worker and the database stay self-hosted; GPS coordinates never go to an external routing service.
- Tempo is meant to be used by others: a choice specific to one home (address, delay, threshold, device) is a documented setting with a default value, never hard-coded (`backend/src/tempo/const.py`, `SETTING_DEFAULTS`). One that defines new business behavior needs the user's agreement.

## Documentation

- Read the relevant sections of ARCHITECTURE.md before changing a behavior; update them, the README and `docs/` with it. §12 is the real state of the product: a capability that cannot be verified is recorded there.
- The work list and roadmap are the GitHub project board. No plan, progress or roadmap file in the repository; Superpowers specs and plans go to `docs/superpowers/`, working files to `.superpowers/`.
- One exception: `HANDOFF.md`, local (in `.gitignore`), very short: only what remains to be done to resume, for small things that do not belong on GitHub.

## Git, security and deployment

- Commits, pushes and pull requests are allowed. No secret or real personal data in commits or logs.
- Production: read-only diagnostics are allowed. Deploying, any change to production or its security, and any destructive command need explicit agreement first.
- The production stack lives in the deployment repository, whose CI checks it against the published images ([container image contract](docs/container-images.md)). A setting added, renamed or removed in an image is reported in that stack before that version is deployed.

## Agents and tools

- `.agents/skills/` exposes the skills of `.claude/skills/` to Codex: add a new skill to both paths in the same commit. These instructions prevail over the Superpowers skills.
- Roles are in `.claude/agents/`; only `refactorer` and `tester` modify files. Multi-agent audit, design or refactoring only at the user's request (`audit`, `design-architecture`, `refactor` skills).
- When `graphify-out/graph.json` exists, start with `graphify query "<question>"` for cross-file questions and run `graphify update .` after a code change.

## Final report

For a significant change: what was done; the decisions taken without explicit instruction, with their consequences; the checks run, skipped or failed; the limits. A check that did not run is never reported as passed.
