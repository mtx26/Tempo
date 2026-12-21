# Licenses

Tempo's source code is released under the [MIT License](../LICENSE). The MIT License does not
cover the items below, which keep their own licenses.

## Third-party data

| Data | Used for | License |
|---|---|---|
| © OpenStreetMap contributors | Walking network and geocoding data used by MOTIS; coordinates of the UMONS buildings loaded by the database schema (`0037_schema.sql`) | [Open Database License (ODbL)](https://opendatacommons.org/licenses/odbl/) |
| STIB, SNCB/NMBS, TEC and De Lijn, Open Data through Belgian Mobility | GTFS timetables used by MOTIS, and the real-time feeds of SNCB, TEC and De Lijn | [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/), attribution « Source : <opérateur> – Open Data – <date> » |

## Dependencies and container images

Third-party dependencies and container images (Python packages, MOTIS, PostgreSQL) keep their
own licenses.

## Graphify skill files

The files in [`.claude/skills/graphify/`](../.claude/skills/graphify), mirrored in
[`.agents/skills/graphify/`](../.agents/skills/graphify), are copied from the `graphifyy` package
and distributed under the Apache License 2.0. See the `LICENSE`, `LICENSE-MIT` and `NOTICE` files
in that directory.
