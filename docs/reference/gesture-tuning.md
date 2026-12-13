# Hand gesture tuning

```bash
libre-dictum --gesture-capture DIR      # guided, resumable, interruptible
libre-dictum --gesture-report  DIR      # takes, matrix, per-gesture, ratios, proposal
libre-dictum --gesture-replay  DIR --candidate try.json
```

## Recordings

Capture stores hand landmarks and timestamps. Each round includes one take per gesture.
The neutral pass records activity without deliberate gestures.

## Report

The matrix compares sustained scores across labels. The per-gesture report shows variation
between takes. The calibration proposal uses the median measurement across takes.

Replay evaluates complete gesture definitions, including holds and releases. Use the same
stride as the live session. Check neutral activity for unintended activations.
