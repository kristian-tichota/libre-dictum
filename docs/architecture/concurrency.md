# Threads and locks

## Input processing

Mode changes and input responses share one reentrant lock. Nested responses preserve the
calling layer and timing. Sleep and held-input state locks MUST be released before callbacks.

External programs run independently. A script runs on a worker and delays only subsequent
tokens in the same response. Emergency release cancels pending continuations. Inline Python
and key delays still occupy the command lock.

## Recognition

The audio callback enqueues blocks. Each activation has a distinct identifier. A worker
discards queued audio and late transcriptions from previous activations. Decoder state resets
on the worker before the first block of a new activation.

A transcription timeout includes the wait for any previous call to finish. A timed-out
model call can continue running. Its result is discarded.

## Scheduling

Recognizer workers and the pedal reader request real-time scheduling within the session limits.
Real-time work MUST remain bounded.

## Display updates

Display callbacks MUST avoid blocking I/O. See [Publishing](call-paths.md#publishing).
