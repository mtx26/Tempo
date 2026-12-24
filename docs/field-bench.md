# Field bench

Run Tempo alone on a clock you move, with fictional data, to play whole days in minutes: a
departure, a missed bus, a bus running late or cancelled, a ride on board, a class moved in its
calendar, a deadline that passes.
It complements the automated tests: it uses the real images, the real worker loop and a real
MOTIS graph, without Home Assistant or any assistant.

The bench is in [`deploy/field-bench`](../deploy/field-bench). Its database lives in memory and
its ports are published on `127.0.0.1` only. Never give it real places, names or calendars.

## Requirements

- Docker with Compose and Python 3.11 or later on the host (x86-64 images). The tool uses the
  standard library only.
- A backend image: `docker build -t tempo-backend:dev backend` (or a published one, see below).
- An imported MOTIS graph in a Docker volume, as the [local stack](local-stack.md#local-motis)
  builds it. The bench mounts it read-only and never imports.

| Variable | Default | What it sets |
|---|---|---|
| `BENCH_BACKEND_IMAGE` | `tempo-backend:dev` | The backend image the bench wraps |
| `BENCH_ROUTING_IMAGE` | `tempo-routing:v2.11.4` | The MOTIS image |
| `BENCH_ROUTING_VOLUME` | `tempo-routing-belgium` | The volume holding the imported graph |
| `BENCH_ROUTING_DIR` | `/data/belgium` | The graph's folder in that volume |
| `BENCH_API_PORT` | `28000` | The local port of the API |
| `BENCH_TZ` | `Europe/Brussels` | The time zone of the times you type |
| `BENCH_WAIT` | `70` | Seconds `step` waits for one round of the worker |
| `BENCH_TIMEOUT` | `180` | Seconds `op` waits for an answer (a first plan seeks every journey) |

## Use

```bash
cd deploy/field-bench
./bench up
./bench place home "Home" 50.8466 4.3528
./bench place campus "Campus" 50.8137 4.3822 "Room A"
./bench op set_residence_alternation '{"residences":["home"],"from_date":"2026-12-21"}'
./bench classes classes.example.json
./bench schedule 2026-12-28 2
./bench step "2026-12-28 08:25" 50.8466 4.3528   # still at home after the departure
./bench step "2026-12-28 08:30" 50.8386 4.3560   # on the way
./bench delay 71 12                              # every ride of line 71 runs 12 min late
./bench cancel 71                                # ... or is cancelled
./bench ontime                                   # back to the timetable
./bench down
```

`./bench --help` lists every command. `op` runs any operation of the
[catalogue](connected-services.md) with Home Assistant's token, so a change made this way is
planned by the worker within a minute, as a connected service's is.

## How the clock works

The backend containers run under `libfaketime`, which reads an offset from `clock/rc`. `goto`
writes that offset; time then runs on at its normal pace. Only the wall clock is faked: the
solver's time budget is measured on the real monotonic clock. PostgreSQL and MOTIS keep the real
time, so a timestamp the database writes itself is not simulated.

Jumping over several hours skips the rounds the worker would have run meanwhile: sessions that
were due are found missed at the next round, as after an outage.

## Real time

MOTIS serves the timetable alone here. Tempo reaches it through a small proxy
(`realtime_proxy.py`) that rewrites the journeys MOTIS answers: `delay` shifts every ride of a
line and marks it real time, `cancel` cancels them. A search then leaves out the journeys whose
change no longer holds; the refresh of a published journey shows it late, or broken. Tempo's own
code does the rest, as with real data: the journey is said compromised, the departure advice
changes, a new plan is asked for.

## Limits

- Real time is simulated line by line, not ride by ride, and vehicle positions stay those of the
  timetable.
- No Home Assistant: notifications are read with `notices`, never delivered to a phone.
- No conversation: the assistant is a separate project. Changes are made with `op`.
- A ride on board needs positions that follow a real vehicle of the graph, at its times.
