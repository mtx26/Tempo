# The backend image under a clock the bench moves (libfaketime reads /clock/rc).
ARG BASE=tempo-backend:dev
FROM ${BASE}
USER root
RUN apt-get update -qq \
    && apt-get install -y -qq --no-install-recommends libfaketime >/dev/null \
    && rm -rf /var/lib/apt/lists/*
USER 10002
# The wall clock only: a faked monotonic clock starves the solver of its time budget.
ENV LD_PRELOAD=/usr/lib/x86_64-linux-gnu/faketime/libfaketime.so.1 \
    FAKETIME_TIMESTAMP_FILE=/clock/rc \
    FAKETIME_DONT_RESET=1 \
    DONT_FAKE_MONOTONIC=1 \
    FAKETIME_NO_CACHE=0 \
    FAKETIME_CACHE_DURATION=2
