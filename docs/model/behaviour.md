# Dynamic model

What Tempo does over time: who uses it (scenarios, the "+1" view), how a request flows between
Lia, Claude, Home Assistant and Tempo (sequences), the life of the objects that have one (states)
and the decisions of the worker and the planner (activities). The rules themselves are specified
in [ARCHITECTURE.md](../../ARCHITECTURE.md); each diagram names the code it follows.

## Scenarios

### D01 — Use cases

The use cases of Tempo alone. The use cases of the whole home (Lia, Home Assistant, coachbox,
moodlebox…) are in [infrastructure: use cases](https://github.com/mtx26/infrastructure/blob/main/docs/use-cases.md)
(private repository).
Arrows go from the actor that starts a use case to it, and from a use case to the system it uses. The user never calls Tempo directly: Lia and Claude talk for them through `/mcp`, Home Assistant
shows the plan and pushes the phone's data, the worker acts on its own clock.

```mermaid
flowchart LR
  lia(["Lia<br/>conversation agent"])
  claude(["Claude<br/>MCP client"])
  ha(["Home Assistant<br/>Tempo integration"])
  coachbox(["coachbox<br/>connected service"])
  clock(["Worker clock"])
  subgraph tempo["Tempo"]
    uc5(["Review a question of Tempo"])
    uc1(["Prepare a change<br/>(preview)"])
    uc2(["Decide a waiting request"])
    uc3(["Read the plan and its explanations"])
    uc4(["Search a journey"])
    uc7(["Push position, zones and calendars"])
    uc6(["Write a service's own items"])
    uc9(["Replan"])
    uc10(["Check the next departure"])
    uc8(["Synchronise the university feed"])
  end
  motis(["MOTIS"])
  ical(["University iCal feed"])
  lia --> uc5 & uc1 & uc2 & uc3 & uc4
  claude --> uc1 & uc2 & uc3 & uc4
  ha --> uc3 & uc7
  coachbox --> uc6
  clock --> uc9 & uc10 & uc8
  uc9 -. "«extend» [the change touches the plan]" .-> uc1
  uc5 -. "«include»" .-> uc3
  uc4 --> motis
  uc9 --> motis
  uc10 --> motis
  uc8 --> ical
```

| ID | UC1 |
|---|---|
| Name | Prepare a change |
| Description | The user asks Lia for a change in words; Tempo runs it for real, previews it with the plan it would publish, and keeps it waiting for the user's decision. Nothing is applied. |
| Primary actor | Lia (for the user) |
| Preconditions | `/mcp` is mounted with Lia's token; the turn has a user and a thread. |
| Postconditions | One request waits in the thread (a preview valid 15 min, or a draft valid 24 h); the published plan is unchanged. |
| Main scenario | 1. Lia calls `start_turn` with the message, the thread and Home Assistant's idempotency key. 2. Tempo returns the prompt: the local time, the request waiting in the thread and those waiting for a decision, as data. 3. Lia's model calls catalogue operations; Tempo runs each in a savepoint, returns its real result and undoes it. 4. Lia calls `end_turn` with the model's answer. 5. Tempo runs the changes again, recomputes the plan when they touch it, rolls everything back and saves the request (`plan_changes`) with the plan computed. 6. Lia shows the preview and asks for agreement. |
| Alternate scenarios | 3a. A fact is missing: the model calls `clarify_request` alone; Tempo keeps the steps in a draft and Lia asks the question. 3a.1. The user answers; the model calls `resume_request`; return to step 5. 3b. A change fails and the model does not correct it in the turn: the batch is interrupted, nothing is kept. 3c. Lia's model is unavailable: Lia calls `interrupt_turn`, nothing is kept. 5a. A request already waits in the thread: the new steps follow its own, and the joined preview replaces it. 5b. The recomputed plan is not valid: nothing is kept, the reply says why. |
| Trigger | A message of the user to Lia. |

| ID | UC2 |
|---|---|
| Name | Decide a waiting request |
| Description | The user agrees to or refuses a request that waited before their message; an agreement publishes the plan the preview showed, as it is. |
| Primary actor | Lia (Claude: `confirm_changes`) |
| Preconditions | A preview of the thread, or a source's proposal, waits for the user's decision. |
| Postconditions | The request is approved (its steps replayed, its plan published), rejected, or obsolete; the decision is audited. |
| Main scenario | 1. The user answers ("oui"). 2. Lia calls `start_turn`; the prompt lists the requests waiting for a decision. 3. The model calls `decide_proposal` first, in its first answer. 4. Lia calls `end_turn`. 5. Tempo checks owner, thread, expiry, input revision and that the preview is not out of date, replays the steps at the time the plan was computed and publishes that plan, in one transaction. 6. Lia tells the fact ("Confirmé : …"). |
| Alternate scenarios | 3a. The decision comes after another call of the turn: refused, the request still waits. 3b. The user refuses: the request is rejected and nothing else is prepared in that message. 5a. Expired, inputs changed, a session started or a trip left since the preview: the request is obsolete ("Demandez un nouvel aperçu"). 5b. The request is a draft: it can only be refused. |
| Trigger | A message of the user that answers a waiting request. |

## Sequences

### D03 — Sequence of a compound request with a clarification

One scenario over three messages: the user adds work in a place without a trip, Tempo needs to
know whether the training stays, then the user agrees. Lia reaches Tempo's `/mcp`
(`api/lia.py`); the turn itself is `application/requests.py`. Home Assistant, which carries the
messages between the user and Lia, is left out.

```mermaid
sequenceDiagram
  actor U as User
  participant L as Lia (and its model)
  participant T as Tempo /mcp
  participant DB as PostgreSQL
  U->>L: Add the work in Solre-sur-Sambre, no trip
  L->>T: start_turn(message, thread, idempotency key)
  T-->>L: prompt (waiting requests as data), lia/turn
  L->>T: create_event(...) with lia/turn
  T-->>L: real result (run in a savepoint, undone), new lia/turn
  L->>T: clarify_request(question, steps, activities to keep)
  T->>DB: draft conversation_draft, valid 24 h
  T-->>L: lia/reply: the question
  L-->>U: Do you keep the training?
  U->>L: Cancel the training, I keep the dinner
  L->>T: start_turn(message)
  T-->>L: prompt with the draft
  L->>T: resume_request(draft_id, cancel_event, keep the dinner)
  T->>T: steps run again with their ids, plan_now, kept activities checked, all rolled back
  T->>DB: same row becomes plan_changes with the plan computed, valid 15 min
  T-->>L: lia/reply: preview, "Êtes-vous d'accord ?"
  L-->>U: preview
  U->>L: Yes, go ahead
  L->>T: start_turn(message)
  L->>T: decide_proposal(id, approve), first call of the first answer
  T-->>L: "Confirmé : …" (simulated, undone)
  L->>T: end_turn(answer)
  T->>DB: check owner, thread, expiry, revision, out of date
  alt request still valid
    T->>DB: replay the steps at planned_at, publish the previewed plan, record the decision
    T-->>L: lia/reply: "Confirmé : …"
  else expired, inputs changed, session started or trip left
    T->>DB: request obsolete
    T-->>L: lia/reply: "Cette demande n'est plus valable…"
  end
  L-->>U: the fact
```

Claude has no turn: `propose_changes` prepares and previews in one call (`requests.prepare`),
`confirm_changes` decides (`requests.confirm`), and any other tool of Claude after its preview
makes it lapse (`api/mcp.py`).

### D24 — Sequence of the Home Assistant integration

How the integration (`custom_components/tempo`) keeps Home Assistant in step with the backend.
The integration has no conversation agent and never changes the plan.

```mermaid
sequenceDiagram
  participant Phone as Phone device_tracker
  participant Int as Tempo integration
  participant API as Tempo backend
  participant Phones as Phones to notify
  participant Lia
  Int->>API: GET /v1/status (token), first refresh
  Note over Int,API: Home Assistant has started
  Int->>API: PUT /v1/zones (chosen zones: name, position, radius)
  Int->>API: PUT /v1/calendars (ticked calendars)
  Phone-)Int: current state, then each state change
  opt position with accuracy, and 60 s passed, 100 m moved or zones changed
    Int->>API: POST /v1/location (position, in_zones)
  end
  loop every polling interval (60 s by default)
    Int->>API: read operations and GET /v1/diagnostics
    API-->>Int: plan, remaining work, proposals, notifications, context, places, problems
    opt 5 min since the last read, and events changed or a new day
      Int->>API: PUT /v1/calendars
    end
    loop each unread notification that only informs (not Lia's)
      Int->>Int: persistent notification
      opt a trip's notification asks a question, not yet asked to Lia for this version
        Int->>Lia: lia.buttons (the question's thread and choices)
        Lia-->>Int: buttons
      end
      Int->>Phones: notify.mobile_app_<name> (title, message, data)
      Phones-->>Int: delivered
      Int->>API: acknowledge_notification (only once every phone has it)
    end
    opt trip checked, 30 min before its departure (planned or advised) or later, not on board, 2 min since the last request
      Int->>Phone: request_location_update
    end
    opt questions or problems not yet handed to Lia
      Int-)Lia: event lia_inbox
    end
  end
  Lia-)Int: event lia_reply (Tempo changed the plan or prepared a preview)
  Int->>API: refresh at once
```

A request prepared with Claude is pushed once to the phones with a hint to confirm it with
Claude; a trip's live notification is ended (`clear_notification`) once its commitment starts.

### D25 — Sequence of the real-time relay

The relay (`transport/rt_relay.py`) sits between the Belgian Mobility portal and MOTIS. It holds
the key and the quota, validates each feed and repairs TEC data before MOTIS reads it.

```mermaid
sequenceDiagram
  participant M as MOTIS
  participant R as Relay
  participant P as Belgian Mobility portal
  loop every 30 s, per feed
    M->>R: GET /feeds/{operator}/{kind}.pbf
    opt feed interval elapsed, no back-off or 429 pause, quota left
      R->>P: download the feed
      P-->>R: copy
      R->>R: validate, repair TEC, keep the copy if valid and fresh
    end
    alt the kept copy is fresh enough
      R-->>M: 200, the entities fit to relay
    else no copy, a copy too old, or nothing fit to relay
      R-->>M: 503
      M->>M: drop its real-time data for that feed
    end
  end
```

## States

### D05 — Activity

The statuses of `activity.status` (`db/models.py`, `domain/ops.py`, `assistant/catalog.py`,
`planning/service.py`, `sync/ics_repository.py`). Its sessions have their own states (D21).

```mermaid
stateDiagram-v2
  %% sync: states activity.status
  [*] --> Open : create
  [*] --> done : create [already over]
  state Open {
    state duration <<choice>>
    [*] --> duration
    duration --> active : [duration known, and a race's start]
    duration --> to_confirm : [else]
    to_confirm --> active : confirm
  }
  Open --> done : complete
  Open --> partial : report partial
  Open --> missed : report missed
  active --> partial : period over [work logged]
  active --> missed : period over [no work logged]
  Open --> cancelled : cancel
  cancelled --> Open : restore
  done --> Open : reopen
  partial --> done : complete
  missed --> done : complete
  done --> partial : report partial
  done --> missed : report missed
  partial --> missed : report missed
  missed --> partial : report partial
  Open --> [*] : delete [not protected]
```

| Event | Code |
|---|---|
| create | `create_event` (told once over, with its time: kept as done), or a class first read from its calendar |
| confirm | `update_event` that gives what it lacked: its duration, and for a race its start |
| complete | study or task: `log_work` that brings the rest to 0, or `update_event completed` (from partial or missed: `log_work` only); another category: `report_activity done`, before its planned time too (its planned session is then removed) |
| report partial, report missed | `report_activity`, for a category other than study and task (missed: once started); from another report, that category only: the last report counts (owner's decision of 22/12) |
| period over | `service.close_periods`: the period of an occurrence of a recurring goal has ended |
| cancel | `cancel_event`, a series cut or cancelled, or a class gone from its calendar |
| restore | `update_event restore`, or a class back in its calendar |
| reopen | a `log_work` correction that leaves work to do, or `update_event completed` false |
| delete | `delete_event` of a service's item; protected: edited by the user (a time given included), or no longer open (`done`, `partial`, `missed`, `cancelled`) |

Study and tasks are corrected in minutes (`log_work`); another category is reported again. A
cancelled activity is never reported. Activities are never purged: they are the history. A
protected item is never rewritten by its service: a new version becomes a proposal
(`upsert_from_source`, D14), which changes nothing on one done, partly done or missed once
approved; deleted by its service, it is kept and the user is told.

### D21 — Session of an activity

A row `plan_item` of kind `session` and its `state` (`planning/service.py` `_publish_sessions`,
`mark_missed_blocks`; `domain/ops.py` `close`, `complete_block`; `worker/jobs.py`
`retention_job`).

```mermaid
stateDiagram-v2
  %% sync: states plan_item.state
  [*] --> planned : publication [new session], or a time given (placed there)
  planned --> planned : publication [movable] / moved or resized
  planned --> [*] : publication [movable, not matched any more]
  planned --> done : log_work or report_activity [whole session]
  planned --> partial : log_work or report_activity [part of it]
  planned --> missed : mark_missed_blocks [ended, study or task still active], or report_activity missed
  missed --> done : log_work [whole session], or report_activity again
  missed --> partial : log_work [part of it], or report_activity again
  done --> partial : report_activity again
  done --> missed : report_activity again
  partial --> done : report_activity again
  partial --> missed : report_activity again
  planned --> cancelled : its activity is closed
  done --> [*] : retention [study or task, ended 30 days ago]
  partial --> [*] : retention [study or task, ended 30 days ago]
  missed --> [*] : retention [study or task, ended 30 days ago]
  cancelled --> [*] : retention [study or task, ended 30 days ago]
```

Movable: planned, not under way, and to come (or of an activity this computation placed); a
time given holds its activity by a condition of source `time`, not by its session. Reported
again: the session of a category other than study and task takes the last report. A session
goes with its activity when the activity is deleted. The `state` of a journey (`kind` travel) is
its routing status, not drawn here.

### D14 — Proposal

A row `proposal` (`planning/proposals.py` `decide_proposal`, `application/requests.py`,
`domain/ops.py` `upsert_from_source`). `kind` tells the three origins.

```mermaid
stateDiagram-v2
  %% sync: states proposal.status
  [*] --> pending
  state pending {
    state origin <<choice>>
    [*] --> origin
    origin --> Draft : clarify_request [a fact is missing]
    origin --> Preview : end of a turn, or propose_changes [changes previewed]
    origin --> SourceChange : upsert_from_source [a protected item changed by its source]
    Draft --> Preview : resume_request [no other question]
    SourceChange --> SourceChange : handed to Lia / handed_at
  }
  state decision <<choice>>
  pending --> decision : decide_proposal or confirm_changes
  decision --> approved : [agreed, still valid]
  decision --> rejected : [refused, not expired]
  decision --> obsolete : [else]
  state Decided {
    approved
    rejected
    obsolete
  }
  Draft --> obsolete : replaced by its revised request
  Preview --> obsolete : replaced by a revised or joined preview (superseded_by)
  Decided --> [*] : retention [decided 180 days ago]
  Preview --> [*] : retention [expired 180 days ago]
  Draft --> [*] : retention [expired 7 days ago]
```

Still valid: not expired, inputs unchanged
(`input_revision`), and no session started nor trip left since the preview. A draft
(`conversation_draft`, 24 h) cannot be agreed, only refused. A preview (`plan_changes`) is valid
15 min; any tool of Claude other than `propose_changes` makes Claude's preview expire. A
source's change (`coach_plan_change`) has no expiry; approved, it is applied and a re-plan is
requested.

### D22 — Departure check

The check of the next outbound trip, kept in the setting `departure_check`, every 2 min
(`worker/trip_tracking.py` `departure_job`, `transport/departure.py` `DepartureStatus`,
`check_departure`). Home Assistant shows it; the status chooses the trip's notification.

```mermaid
stateDiagram-v2
  %% sync: states tempo.transport.departure.DepartureStatus
  [*] --> NoCheck
  NoCheck --> Checked : tick [an outbound trip leaves within 2 h and is not over]
  state Checked {
    state position <<choice>>
    state search <<choice>>
    state keeps <<choice>>
    [*] --> position
    position --> unknown_position : [phone position stale, inaccurate or missing]
    position --> already_there : [fresh, within 150 m of the place]
    position --> late : [fresh, farther, commitment started]
    position --> search : [fresh, farther, commitment to come]
    search --> unknown_routing : [MOTIS outage or refused search]
    search --> keeps : [a journey arrives before start minus the margin]
    search --> at_risk : [none, earliest arrival before the start]
    search --> late : [none, earliest arrival after the start]
    search --> impossible : [no journey at all]
    keeps --> leave_earlier : [leaves before the planned departure]
    keeps --> leave_now : [else, leaves within 5 min]
    keeps --> on_time : [else]
  }
  Checked --> Checked : tick [else] / check_departure again
  Checked --> on_board : tick [seen in the same vehicle in two places]
  on_board --> on_board : tick [no fresh position, or still in the vehicle] / ride followed
  on_board --> Checked : tick [fresh position, no longer in the vehicle]
  on_board --> NoCheck : tick [the last ride was reached (departure_end)]
  Checked --> NoCheck : tick [no outbound trip within 2 h, or the user is on its journey]
```

Before storing, the worker turns `at_risk`, `late` and `impossible` into `leave_now` while the
planned ride can still be caught and arrives in time (issue #4), and keeps the previous status
once the phone was seen with the planned ride after it left. `leave_now`, `leave_earlier`,
`at_risk`, `late` and `impossible` are alerts; `leave_earlier`, `at_risk`, `late` and
`impossible` away from the planned origin ask for a re-plan (cause `departure`).

### D23 — Notification

A row `notification` (`db/store.py` `notify`, `notify_trip`, `resolve_absent`, `for_lia`;
`application/questions.py`; `custom_components/tempo/notify_bridge.py`). `due_at` is when a
question needs its answer (Lia's order), or the start of a trip's commitment.

```mermaid
stateDiagram-v2
  [*] --> ToDeliver : notify or notify_trip [new key]
  state Open {
    ToDeliver --> Delivered : acknowledge_notification [information] / pushed by Home Assistant
    ToDeliver --> Delivered : handed to Lia or to a trip's notification [asks the user]
    ToDeliver --> ToDeliver : notify [same key] / text updated
    Delivered --> Delivered : notify [same key] / text updated, not delivered again
    Delivered --> ToDeliver : notify_trip [the trip's text changed] / new id, sounds if more urgent
  }
  Open --> Resolved : resolve
  Resolved --> ToDeliver : notify [same key]
  Delivered --> [*] : retention [acknowledged 90 days ago]
  Resolved --> [*] : retention [acknowledged 90 days ago]
```

Resolve: `resolve_absent` (no longer raised by its writer) or `notify_trip` with nothing more
to say; it acknowledges the notification too. Notify stands for `notify` or `notify_trip`; a
resolved notification notified again is reopened and delivered again.

Information (`INFORMATION_KINDS`: departures, reminders, class changes, a journey's news, a
routing outage, a service's item kept) goes to Home Assistant; everything else goes to Lia's
inbox first, and the notification left for the user is sent by Lia. « Tu vas au cours ? », asked
by a trip's notification, is acknowledged at once and never handed to Lia (`trip_tracking._carried`).

## Activities

### D06 — Synchronisation of the imported calendars

The university iCal feed read by the worker and the calendars of Home Assistant pushed by the
integration share one reconciliation (`sync/ics_repository.py` `sync_feed`, `take_over`;
`api/calendars.py`; `worker/jobs.py` `ics_sync`). Swimlanes: who starts it.

```mermaid
flowchart TD
  subgraph worker["Worker: job ics_sync"]
    w0((start)) --> w1[Download and parse the feed of the saved URL]
    w1 --> w2{ }
    w2 -->|"[failed, or URL no longer saved]"| w3[Nothing imported; a failure stays in job_run]
    w3 --> w4(((end)))
  end
  subgraph api["API: PUT /v1/calendars"]
    c0((start)) --> c1{ }
    c1 -->|"[course calendars pushed]"| c2{ }
    c1 -->|"[else]"| c5{ }
    c2 -->|"[the iCal feed has no class over the read, or a calendar names one]"| c3[Take over: named classes become the calendar's, the feed's others cancelled, the iCal URL erased]
    c2 -->|"[else]"| c4[Told 'horaire non reconnu': course calendars left out]
    c3 --> c5
    c4 --> c5
  end
  w2 -->|"[else]"| s1
  c5 --> s1[sync_feed, per feed: pair moved events, add, change, restore]
  s1 --> s2{ }
  s2 -->|"[empty read while events were active, calendar still ticked]"| s3[Run suspect: removals withheld, user told]
  s2 -->|"[else]"| s4[Events gone from the read cancelled]
  s3 --> s5{ }
  s4 --> s5
  s5 --> s6[Tell the coming changes, ask where an unknown location is]
  s6 --> s7{ }
  s7 -->|"[a change told, or one before what the planner reads]"| s8[Ask for a re-plan, cause ics]
  s7 -->|"[else]"| s9(((end)))
  s8 --> s9
```

A calendar Home Assistant could not read keeps its events; an unticked one loses those of the
period read.

### D07 — Where the user is at an instant

The origin of a journey searched in the conversation (`assistant/catalog.py` `_endpoint`,
`get_location`) and the presence model it reads (`transport/location.py` `assess_position`,
`planned_place`, `base_at`, `Alternation`). The planner's own trips follow the chain of
[ARCHITECTURE.md §7](../../ARCHITECTURE.md#7-localisation-et-transport).

```mermaid
flowchart TD
  o0((start)) --> o1{ }
  o1 -->|"[a place, alias, address or activity given]"| known[Known place, or the address found by find_address]
  o1 -->|"['gps' given]"| g1{ }
  o1 -->|"[none: 'planned']"| g2{ }
  g1 -->|"[departure within 10 min, position fresh and within 200 m]"| gps[Real phone position]
  g1 -->|"[else]"| unknown[origin_unknown: Lia asks]
  g2 -->|"[departure within 10 min, position fresh and within 200 m]"| gps
  g2 -->|"[else]"| p1{ }
  p1 -->|"[a trip under way then]"| unknown
  p1 -->|"[else]"| p2{ }
  p2 -->|"[a commitment with a place under way]"| known
  p2 -->|"[else]"| p3{ }
  p3 -->|"[planned locations overlap]"| unknown
  p3 -->|"[one planned location]"| known
  p3 -->|"[none]"| p4{ }
  p4 -->|"[a place reached since the last change of base]"| known
  p4 -->|"[else, no base location set]"| unknown
  p4 -->|"[else]"| base[Residence of that instant: base location, changed after the last class, at noon without class, or at the stated time]
  base --> known
  known --> m{ }
  gps --> m
  m --> q[MOTIS search to the destination, resolved the same way]
  q --> e(((end)))
  unknown --> e
```

### D10 — Replanning

`planning/service.py` `replan` (`calculate`, then `publish`), called by the worker and by a
preview; `planning/planner.py` `plan`; `scheduler/solver.py`; `scheduler/validate.py`.

```mermaid
flowchart TD
  r0((start)) --> r1[Take the planner lock]
  r1 --> r2[Mark missed sessions of open work; close the periods of recurring goals that are over]
  r2 --> r3[Load the inputs: activities, presence, conditions, published plan]
  r3 --> r4[Planner: trip chain of fixed and started items; one CP-SAT model for every flexible activity and its trips; travel tables from the profiles, else a MOTIS search]
  r4 --> r5{ }
  r5 -->|"[MOTIS unavailable: probe or search failed]"| r6[Nothing computed: the published plan stays; the worker retries after 15 min]
  r5 -->|"[else]"| r7[Independent validator on the final plan]
  r7 --> r8{ }
  r8 -->|"[complete or partial]"| r9[Publish in one transaction: rows keep their ids; conflicts, questions and deadlines notified; request acknowledged]
  r8 -->|"[no_solution or invalid]"| r10[Version rejected: the previous plan stays; plan_rejected notified]
  r6 --> r11(((end)))
  r9 --> r11
  r10 --> r11
```

### D15 — Worker cycle

One round every 30 s (`worker/__main__.py` `tick`), until SIGTERM or SIGINT. The jobs run in
this order; each records its outcome in `job_run`, and a failing job never stops the next ones.

1. `ics_sync`: the saved URL, every 30 min, and at once for a new URL.
2. `series`: recurring series expanded, every 30 min.
3. `refresh_travel`: native itineraries of nearby trips (with MOTIS only).
4. `replan` ([D10](#d10--replanning)): when requested, for the first plan, nightly at 03:00 or
   when older than 6 h; 15 min after a failed attempt.
5. `reminders`: due reminders notified.
6. `departure_check`, every 2 min ([D22](#d22--departure-check)).
7. `retention` and `conversation_retention`: once a day from 04:00.
8. `travel_profiles`: day profiles of the timetable served, last (with MOTIS only).

Then the worker touches its heartbeat file and waits for the next round.
