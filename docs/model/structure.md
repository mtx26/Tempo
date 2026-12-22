# Structural model

The main classes of the backend code (`backend/src/tempo`), in three groups: planning,
conversation and operations, transport. These are the classes the code works with in memory;
the tables they are read from and written to are the [data model](data.md). Many of them are
frozen dataclasses; a module whose work is a function is shown as a class with the stereotype
«module». Only the attributes and operations that explain the structure are shown.

## D18 — Planning

One computation (`planning/service.py` `replan`) turns the database into a `PlanningInput`,
which the planner (`planning/planner.py` `plan`) solves with one CP-SAT model
(`scheduler/solver.py` `solve`) and checks with an independent validator
(`scheduler/validate.py`) before anything is published.

```mermaid
classDiagram
  class service {
    <<module>>
    replan(session, routing, now, tz) ScheduleVersion
    calculate(...) dict
    publish(session, computed, ...) ScheduleVersion
  }
  class planner {
    <<module>>
    plan(data: PlanningInput, routing: Routing) PlanningOutcome
  }
  class solver {
    <<module>>
    solve(problem: PlanningProblem) PlanResult
  }
  class validate {
    <<module>>
    validate_plan(...) list~str~
    validate_journeys(...) list~str~
  }
  class PlanningInput {
    now: datetime
    horizon_end: datetime
    preferences: Preferences
    trips: TripConditions
  }
  class Commitment {
    ref: str
    start, end: datetime
    kind: CommitmentKind
    late_allowed: bool
    travel_to, travel_back: bool
  }
  class ActivityRequest {
    activity_id: str
    duration: timedelta
    earliest_start: datetime
    latest_end: datetime?
    sessions: tuple?
    after: tuple
  }
  class Alternation {
    bases: tuple~BaseLocation~
    switches: dict
    residence_at(at) Place
    changes(start, end) list
  }
  class DeclaredStay {
    place: Place
    start, end: datetime
  }
  class PlanningProblem {
    horizon: Interval
    busy: list~Interval~
  }
  class Demand {
    id: str
    minutes: int
    low, high: int
    start: datetime
    end: datetime?
  }
  class TravelNetwork {
    <<interface>>
    nodes
  }
  class PlanResult {
    status: PlanStatus
    unplanned_minutes: dict
    deadline_misses: list
  }
  class Session {
    demand: str
    start, end: datetime
    locked: bool
  }
  class PlanningOutcome {
    status: OutcomeStatus
    violations: list~str~
    questions: list~str~
  }
  class TravelBlock {
    start, end: datetime
    status: TravelStatus
    anchor: str
  }
  service ..> planner : calls
  PlanningInput "1" *-- "0..*" Commitment
  PlanningInput "1" *-- "0..*" ActivityRequest
  PlanningInput "1" --> "1" Alternation
  PlanningInput "1" *-- "0..*" DeclaredStay : stays
  PlanningInput "1" *-- "0..*" Session : kept
  planner ..> PlanningInput : reads
  planner ..> PlanningProblem : builds
  planner ..> solver : calls
  planner ..> validate : calls
  planner ..> PlanningOutcome : returns
  PlanningProblem "1" *-- "0..*" Demand
  PlanningProblem "1" --> "1" TravelNetwork : travel
  solver ..> PlanResult : returns
  PlanResult "1" *-- "0..*" Session
  PlanningOutcome "1" *-- "0..1" PlanResult
  PlanningOutcome "1" *-- "0..*" TravelBlock : travel
```

`TravelNetwork` is implemented by the planner's private `_Network`, which reads its journeys from
`Tables` (the travel profiles, else a MOTIS search of the day). `Commitment` covers what never
moves (classes, fixed activities, locked and started items); `ActivityRequest` what the model
places.

## D19 — Conversation and operations

Every business read and change is an `Operation` of the catalogue (`assistant/catalog.py`),
run by `run_operation` with an `OpContext`. A turn of Lia (`application/requests.py`) is
rebuilt at each call from the `TurnState` Lia keeps; `/mcp` serves Lia and Claude, one server
per token (`api/mcp.py` `McpClients`, `api/lia.py`).

```mermaid
classDiagram
  class catalog {
    <<module>>
    CATALOG: dict~str, Operation~
    run_operation(ctx, name, arguments) dict
  }
  class Operation {
    name: str
    model: type
    mutates: bool
    replan: bool
    label: str
    tool: bool
    handler(ctx, body) dict
  }
  class OpContext {
    session: Session
    now: datetime
    actor: str
    user_id: str?
    conversation_id: str
  }
  class requests {
    <<module>>
    start_turn(ctx, message) prompt, TurnState
    turn_call(ctx, state, name, arguments) dict
    end_turn(ctx, state, text) Reply
    prepare(ctx, body) Reply
    confirm(ctx, body) Decided, fact
  }
  class Turn {
    message: str
    steps: list
    deferred: bool
    answer: int?
  }
  class TurnState {
    user_id: str?
    conversation_id: str
    message: str
    request: str?
    decidable: list~str~
  }
  class TurnCall {
    name: str
    arguments: dict
    ids: list~str~
  }
  class Reply {
    text: str
    status: str
    proposal_id: str?
    draft_id: str?
  }
  class Item {
    type: str
    text: str
    choices: tuple
    hand_over(now)
  }
  class questions {
    <<module>>
    inbox(session) list~Item~
    start_review(ctx, item_id)
    end_review(ctx, review) dict
    press(ctx, item, choice) Reply
  }
  class McpClients {
    tokens: dict
    managers: dict
  }
  catalog "1" *-- "1..*" Operation
  Operation ..> OpContext : runs in
  requests ..> catalog : run_operation
  requests ..> Turn : rebuilds
  Turn "1" --> "1" OpContext : ctx
  TurnState "1" *-- "0..*" TurnCall : calls
  requests ..> Reply : returns
  McpClients ..> requests : Lia's and Claude's servers
  McpClients ..> questions : Lia's inbox
  questions ..> Item : hands over
```

## D20 — Transport

Every journey, of the plan, of a search or of the departure check, goes through one itinerary
service (`transport/itinerary.py` `find_trips`) over a routing provider: MOTIS
(`transport/motis.py`), wrapped by the declared access points (`transport/access.py`).

```mermaid
classDiagram
  class RoutingProvider {
    <<interface>>
    plan(request: PlanRequest) PlanPage
  }
  class MotisClient {
    plan(request) PlanPage
    geocode(text) list~AddressMatch~
    vehicles(...) list~Vehicle~
    refresh_itinerary(id) Journey
    check()
  }
  class AccessRouting {
    max_journey: timedelta
    regimes(point, start, end) list
  }
  class Access {
    duration: timedelta
    start, end: datetime?
    one_off: bool
  }
  class itinerary {
    <<module>>
    find_trips(provider: Routing, query: TripQuery) TripResult
  }
  class TripQuery {
    origin, destination: Coordinates
    depart_after, arrive_before: datetime?
    objective: Objective
    realtime: bool
  }
  class TripResult {
    refused: str?
  }
  class Journey {
    departure, arrival: datetime
    transfers: int
  }
  class Leg {
    mode: str
    line: str?
    start, end: datetime
    realtime: bool
    cancelled: bool
  }
  class TravelProfile {
    trips(query: TripQuery) TripResult
  }
  class Place {
    id: str
    name: str
    zone: str?
  }
  class PlaceDirectory {
    resolve(text) Place?
  }
  class departure {
    <<module>>
    check_departure(target, position, provider) DepartureAdvice
  }
  class DepartureAdvice {
    status: DepartureStatus
    leave_at: datetime?
    minutes_late: int
  }
  MotisClient ..|> RoutingProvider
  AccessRouting "1" --> "1" RoutingProvider : inner
  AccessRouting "1" *-- "0..*" Access
  Access "0..*" --> "1" Place : place
  Access "0..*" --> "1" Place : point
  itinerary ..> RoutingProvider : searches
  itinerary ..> TripQuery : reads
  itinerary ..> TripResult : returns
  TripResult "1" *-- "0..*" Journey
  Journey "1" *-- "1..*" Leg
  TravelProfile ..> TripResult : same choice as find_trips
  PlaceDirectory "1" o-- "0..*" Place
  departure ..> itinerary : find_trips
  departure ..> DepartureAdvice : returns
  DepartureAdvice "1" --> "0..1" Journey
```

`Routing` is `RoutingProvider | AccessRouting`: an access point is one more way to reach a
stop, never a replacement for the direct search. The states of the departure check are in
[behaviour](behaviour.md) (D22).
