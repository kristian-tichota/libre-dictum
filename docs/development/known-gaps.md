# Known gaps

## Hardware coverage

- Layer-shell placement, input pass-through and monitor changes require a Wayland session.
- The absolute tablet requires a writable virtual input device.
- Pedal offsets require verification against the physical board.

## Input behavior

- Voice mode changes run entry and exit commands. Independent pedal layout changes do not.
- An unqualified mode switch replaces a secondary layer selected at startup.
- A shorter tap sequence can consume a prefix of a longer binding.
