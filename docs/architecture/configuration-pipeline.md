# Configuration pipeline

## Loading

The loader reads included documents and rejects duplicate mode names and global settings.
Imports resolve depth first. Objects merge recursively, lists extend, and local scalar values
take precedence. The mode type selects the applicable settings from typed template blocks.

Parsing and validation precede device access. File checks include model paths and literal
script targets. Script modules remain unexecuted during validation. Dynamic targets and
captured arguments resolve at execution.

## Reload scope

A rejected configuration leaves the session unchanged. A successful reload releases held
input, clears saved values and refreshes the displays. Changes to VOSK command responses
preserve the recognizer when the model, patterns and vocabulary remain unchanged.

## Configuration reference

New settings MUST use a literal key in the loader and a matching table entry in the
[configuration reference](../reference/configuration.md).
