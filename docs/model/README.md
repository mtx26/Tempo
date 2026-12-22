# Software model

A simplified model of Tempo, the self-hosted planner that the user drives only through
conversation (Lia or Claude) and that shows its plan in Home Assistant. It is meant for anyone who
reads or changes the code: where each part lives, how a request flows, how each object with a
lifecycle changes state, and what is stored.

| Model | 4+1 view | Diagrams |
|---|---|---|
| [Architectural](architecture.md) | Development view, physical view | [D02 Backend packages](architecture.md#d02--backend-packages), [D16 Deployment](architecture.md#d16--deployment) |
| [Structural](structure.md) | Logical view | [D18 Planning](structure.md#d18--planning), [D19 Conversation and operations](structure.md#d19--conversation-and-operations), [D20 Transport](structure.md#d20--transport) |
| [Dynamic](behaviour.md) | Process view, scenarios (+1) | Use cases: [D01](behaviour.md#d01--use-cases) and two use-case cards; sequences: [D03 compound request](behaviour.md#d03--sequence-of-a-compound-request-with-a-clarification), [D24 Home Assistant](behaviour.md#d24--sequence-of-the-home-assistant-integration), [D25 real-time relay](behaviour.md#d25--sequence-of-the-real-time-relay); states: [D05 activity](behaviour.md#d05--activity), [D21 session](behaviour.md#d21--session-of-an-activity), [D14 proposal](behaviour.md#d14--proposal), [D22 departure check](behaviour.md#d22--departure-check), [D23 notification](behaviour.md#d23--notification); activities: [D06 calendar sync](behaviour.md#d06--synchronisation-of-the-imported-calendars), [D07 where the user is](behaviour.md#d07--where-the-user-is-at-an-instant), [D10 replanning](behaviour.md#d10--replanning); the order of the worker jobs ([D15](behaviour.md#d15--worker-cycle), a list) |
| [Data](data.md) | Persistent data | [D04 Activities, plan and requests](data.md#d04--activities-plan-and-requests), [D17 Places and presence](data.md#d17--places-and-presence) |

The views follow Philippe Kruchten's 4+1 model: the architectural model gives the development
view (packages and their dependencies) and the physical view (containers, hosts, external
systems); the structural model gives the logical view (the main classes of the code); the
dynamic model gives the process view (sequences, states, activities) and the scenarios (use
cases, use-case cards, key scenarios); the data model describes what is stored.

Every name in a diagram is the code's name: a class, table, column, state or function written
`like_this` exists in the code. In a state diagram, a capitalised state is not a value of the code:
it groups states, or names a situation such as `NoCheck` (no departure check).

The CI test [`test_model_sync.py`](../../backend/tests/test_model_sync.py) keeps this model in
sync with the code: every snake_case, CamelCase or called name of a diagram exists in the code; a
diagram marked `%% sync: states <enum or table.column>` (D14, D22) has exactly the code's states;
the tables of a diagram marked `%% sync: tables` (D04, D17) have exactly the schema's columns,
and every table is in the data model. The CI also renders every diagram. `activity.status` and
`plan_item.state` have no list of values in the code, so D05 and D21 are only checked for their
names.

Diagram numbers (Dnn) are stable identifiers, also used by
[ARCHITECTURE.md](../../ARCHITECTURE.md); gaps in the numbering are diagrams that were removed.
