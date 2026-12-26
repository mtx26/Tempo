# Tempo for Home Assistant: development project

This folder is the development project of the Tempo integration for Home Assistant. The
integration itself is in [`custom_components/tempo`](../custom_components/tempo), at the
repository root, where HACS looks for it.

The integration is the Home Assistant interface to the [Tempo](../README.md) backend. It shows
the plan (its calendars take small changes by hand), relays the backend's notifications and sends the phone's real
position to the backend. It contains no planning logic.

- Install and configure: [Set up the Home Assistant integration](../docs/home-assistant.md).
- Entities, notifications and behaviour: [reference](../docs/home-assistant-reference.md).
- Development and tests: [Home Assistant integration](../docs/development.md#home-assistant-integration).
- Real Home Assistant acceptance test:
  [local stack](../docs/local-stack.md#real-home-assistant-acceptance-test).
- License: [MIT](../LICENSE).
