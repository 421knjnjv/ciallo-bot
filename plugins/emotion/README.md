# Emotion Core v1.0 — Ciallo Bot adapter

This plugin hosts the supplied `emotion-core v1.0` package without rewriting its model.
The kernel remains the source of truth for appraisal, S/W/J dynamics, D_t readout,
relationship permissions, repair, and persistence. The adapter only maps Ciallo Bot
message payloads to `Event`, exposes `prompt_block(payload)`, and records `finish()`
when the reply is delivered.

## Enable

Add `emotion` to `plugins.enabled` and remove `mood` from that list. Configure:

```json
"emotion": {
  "enabled": true,
  "file": "emotion-core.json",
  "p": 0.0
}
```

The old `mood` plugin is retained as a compatibility fallback if `emotion` is not
loaded. Do not enable both as active prompt sources; Persona deliberately prefers
Emotion Core whenever it is available.

## Notes

- State is stored separately in `data/emotion-core.json`; the old `mood.json` is not
  migrated or overwritten.
- `group:<group_id>` and `private:<user_id>` are independent channels.
- Rare operators remain unavailable until the user grants the corresponding permit
  through the adapter's self-service `permit()` API. No administrator can grant a
  user's personal permit on their behalf.
- Any adapter exception fails open to ordinary persona generation.
- The adapter does not infer user emotion beyond the exact appraisal rules in SPEC.

Run host adapter tests with `python -m unittest tests.test_emotion_adapter -v`.
Run kernel tests from this directory with `PYTHONPATH=plugins/emotion python -m unittest discover -s plugins/emotion/tests -v`.
