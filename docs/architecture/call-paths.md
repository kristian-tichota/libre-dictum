# Call paths

The traces themselves are readable from the code. The order and the threading below are not.

## Dispatch order

`dispatch._dispatch`, after `text.normalize`:

```
panic phrase → reload phrase → sleep gate (drop the rest) → previous-mode phrase → mode name
→ HudService.handle(phrase) → banned_strings (dropped, not shown) → commands, first match
```

The display sits above the command table, so that a phrase spoken *because* a command cannot be
remembered reaches the display rather than the command table. A VOSK command fires
from a **partial** result, so it runs before the speaker stops. The report to the display is sent
*before* the response runs.

## Callback threads

`rotation_callback` and `gesture_callback` run on the `head-tracking` thread, and pedal edges run on
the `pedals` thread. A control request runs on the `control` thread, one connection at a time, and
its reply is written after its response has run. `chunk_callback` runs on that mode's recognizer worker, and therefore so do
**the whole command, the executor and the keystrokes**.

## Edges

A gesture and a pedal share `app._edge`. The press records `(mode, binding)` and the release runs
what the press recorded, because a hold outlives the mode it started in. Both are gated by sleep
*before* the press is recorded, so no release is ever left behind.

## Meters

`tracker._report_meters` asks `HudService.wants_meters` **before** building anything, and is capped
at `METER_INTERVAL_SECONDS`. That flag is false unless the sheet is open at the gestures page. Held
gestures take the other path and are always published, as names only, because the bindings are
already in the display's catalogue.

## Publishing

Display updates MUST NOT perform socket I/O on the calling thread. Each display writer
sends the latest state after its corresponding catalogue.

## Symptoms

| Symptom | Where to look |
|---|---|
| A command does nothing | the chip's utterance line, or `_report_near_miss` at DEBUG |
| Nothing responds at all | whether a mechanism is asleep: the chip's italic line, which `overlay.sleep.hide` may have removed |
| A command stopped working after an edit | `model.check_display` — a generated phrase may have taken it |
| A command fires twice | `partials.PartialTracker` |
| A command fires late | a blocked worker; [Input processing](concurrency.md#input-processing) |
| A mode will not activate | `modes._unavailable`, then `failed_modes` |
| An edit did not take effect | `modes._stream_signature` |
| The pointer drifts | `PointerFilter.filter`, `ht_dead_angle_*` |
| The pointer is on the wrong monitor | `ht_screen_bounds` |
| A gesture will not fire | `overlay meters`, where the `now` column names the blocking condition |
| Head tracking stopped | `tracker._run` retry loop, `RETRY_DELAYS` |
| The overlay is blank or stale | `HudService.failure`, then `hud-client-N` in the log |
| The overlay never appears | `libre-dictum-hud --dump`. Output there means the toolkit is at fault |
| The overlay is on no screen | `overlay.output.name` against `libre-dictum-hud --outputs` |
