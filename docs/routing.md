# How routing works

Tempo computes every trip with its own MOTIS instance (see [components](how-it-works.md#components)).
MOTIS reads the Belgian timetables and OpenStreetMap, and receives real-time data through
Tempo's relay. This page explains how Tempo searches itineraries, keeps real-time data fresh
and tells an outage from a refused request. To run MOTIS locally, see
[local MOTIS](local-stack.md#local-motis).

## Itinerary search

An itinerary search sends one request to MOTIS (`POST /api/v6/plan`):

- over the whole search window, in general;
- only for the first trips (with the alternatives) when the objective follows the search
  direction: the earliest arrival in a forward search, the latest departure in a backward one,
  unless Tempo ranks or filters the trips itself.

When that first answer holds no acceptable trip and MOTIS stopped before the edge of the window,
Tempo sends a single request for the whole window. There is never any pagination.

## Places and stops

- Saved places and their aliases are searched before the local MOTIS geocoder.
- The identifier of the stop the user confirmed is used directly for routing.
- For an access point, public transport starts from or arrives at its platforms.
- A homonym triggers a clarification question.

## Real-time data

The relay sits between the Belgian Mobility portal and MOTIS. It holds the key and the quota,
validates each feed and repairs TEC data before MOTIS reads it.

The exchange is the sequence [D25](model/behaviour.md#d25--sequence-of-the-real-time-relay).

- The relay serves TripUpdates copies up to 3 minutes old: one poll plus the portal's delay, up
  to 115 s for TEC. It serves alerts up to 10 minutes old.
- A copy already too old when it arrives is asked again after the feed's interval, without
  back-off.
- A recent feed header lets the relay pass on entities without an individual timestamp, and
  cancellations. Dated predictions that are too old are filtered out.
- A feed that is stale or broken is never served as live data. MOTIS then routes on the static
  timetable for that feed.

The worker refreshes the native itineraries of nearby trips. The calendars (iCal) and Home
Assistant show scheduled times and platforms apart from predictions.

## Outages and refused requests

| MOTIS answer | Meaning | Effect |
|---|---|---|
| HTTP 400 for a date outside the validity of the routing data | Refused request | The trips concerned are impossible, with that cause, and the plan is published. |
| Any other error specific to one request (HTTP 4xx, malformed response) | Refused request, not an outage | That trip has no journey, with its cause. |
| Failed probe, connection failure, timeout, HTTP 5xx | Outage | The computation stops and the previous plan stays in place. |
