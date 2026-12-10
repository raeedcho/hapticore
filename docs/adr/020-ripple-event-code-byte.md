# ADR-020: Ripple event-code byte declared in rig config

**Status:** Accepted
**Date:** 2026-12-09

## Context

The Grapevine manual labels the 16 parallel inputs D1–D16. This ADR uses those labels for inputs, and 0-based bit positions for the 16-bit parallel word, so input D(n+1) is bit n.

ADR-014 wires the Teensy's 8 event-code data lines and strobe to 8 of the Scout's 16 parallel inputs. It doesn't say which 8. Its Ripple-side note ("the high byte reads zero when only 8 of 16 lines are wired") assumes inputs D1–D8, the low byte. So do the bringup script's `verify-xipppy` step, which masks `.parallel` with `& 0xFF`, and the first draft of the Teensy hardware suite's event-code tests.

On rig 2 the event-code lines now land on inputs D9–D16, bits 8–15 of the parallel word, and the strobe on Strobe A (SA). Some wires to the low-byte pins broke while the D-sub cable was being reworked, and the bus was moved to the high byte rather than repairing them.

A bench recording on December 8, 2026 confirmed the reworked cable:
- The six test codes 170, 85, 255, 1, 128 and 0 produced exactly six parallel events.
- The events were recorded as 0xaa00, 0x5500, 0xff00, 0x0100, 0x8000 and 0x0000: every bit correct, shifted up by 8.
- The low byte read 0 on every event.
- Trellis was in its default capture-on-strobe mode, which latches the full 16-bit word. No Trellis setting changes.

A reader that assumes the low byte decodes every one of those events as 0. Because 0 is a valid code, that failure is silent.

Which byte carries the codes is a fact about the D-sub cable on a particular rig, not about the firmware or the protocol. Rig 2's cable uses the high byte. A cable built for another system, or one repaired later, may use the low byte.

## Decision

1. `RippleRecordingConfig` gains `event_code_byte: Literal["low", "high"]`, default `"high"`.
   - It declares which Scout inputs carry the Teensy's event-code bits. Teensy bit k sets parallel-word bit k for `"low"` (input D(k+1)), or bit k+8 for `"high"` (input D(k+9)).
   - It is a rig-layer setting (ADR-009) and must match the rig's cable.
2. All Hapticore code that turns a Ripple parallel value into an event code goes through one decoder.
   - The decoder returns the configured byte and raises an error if the other byte is nonzero.
   - It imports nothing from xipppy, so offline tools can use it.
3. The default is `"high"` because rig 2 and the cable documented in `docs/teensy-bringup.md` use the high byte. A rig with a low-byte cable sets `event_code_byte: low`.
4. The Teensy firmware, the `E<code>` serial protocol, the 8-bit code width, and the SpikeGLX path are unchanged.

## Rationale

**A setting, not a constant.** SessionManager writes the full resolved config into every session and segment receipt (`config_snapshot`), so each recording carries the rule for decoding its own event codes. Suppose rig 2's cable is later repaired to the low byte, or another rig uses an existing low-byte cable. Data from before and after the change still decodes correctly from its own receipt, without anyone needing to know when the change happened. A hardcoded constant would tie decoding to the code version at recording time, and would force every rig onto the same cable.

**Strict decoding.** With only 8 lines wired, the unused byte should always read zero. Anything else means either the setting doesn't match the cable or a line is faulty. Raising turns that into a loud error on the first affected event, normally at bringup, instead of wrong codes discovered during analysis. It also catches a single data line landing on the wrong byte the first time a code uses that line.

**Default `"high"`.** A rig built from the documented cable needs no setting. On a rig with a low-byte cable, the hardware suite's event-code tests fail at the default setting, and their raw hex values point straight at the setting.

### Alternatives considered and rejected

- **Repair the cable to D1–D8.** This would keep ADR-014's note true, but costs another round of soldering for no functional gain. It would also leave the low-byte assumption implicit, so the next cable wired differently would fail silently.
- **Hardcoded constant.** As above: decoding would depend on code history, and every rig would be forced onto one cable.
- **Detect the byte from the data.** This is feasible, since only one byte is nonzero in each event, but it leaves the wiring unrecorded. It also catches a data line on the wrong byte only when a code happens to set lines on both bytes. Strict decoding against a declared byte catches it the first time that line is used.
- **Shift or mask without validating** (for example, `parallel >> 8`). This reproduces the original silent failure in the other direction.

## Consequences

- **ADR-014.** Its note that the high byte reads zero now holds only for rigs with `event_code_byte: low`. ADR-014's status line records the amendment; its decision is otherwise unchanged.
- **The Teensy hardware suite** is the automated check that a cable matches its setting.
  - It takes the byte from an `--event-code-byte` option that defaults to the schema default, the same pattern as `--teensy-port`.
  - It decodes every parallel word with the shared decoder.
  - A mismatched cable fails the walking-bits test, whose table shows the raw words in hex.
  - The bringup script's `verify-xipppy` step, which masked with `& 0xFF`, is retired in favor of the suite.
- **Nothing yet checks a rig's YAML against its cable during a session.** The suite checks the cable against its option, not against the rig config. If the setting in a rig's config is wrong, the error surfaces only when the recording is decoded. The planned `digin()` check in RippleProcess (the 5A.6 TODO) is the natural place to catch it during the session.
- **Offline analysis** reads `recording.ripple.event_code_byte` from the receipt's `config_snapshot` and decodes with the same function. This applies to the planned analysis I/O package and to any script that reads NEV files.
- **Old receipts.** Receipts written before this field existed don't include it. Readers should treat a missing field as an error rather than assume a default.
- **Untested assumption: unconnected Scout parallel inputs read 0.**
  - The unused byte has read 0 on every event recorded so far, but the Grapevine manual doesn't say the inputs are pulled down.
  - The suite exercises this assumption, because its event-code tests decode strictly. Tests that use event codes as timing markers while other outputs run extend the check.
  - If stray bits appear on the unused byte, the decoder will raise. The fix then is to tie the unused inputs to ground at the D-sub, not to loosen the decoder.
- **16-bit codes.** ADR-014 rules out a 16-bit bus while SpikeGLX uses the OneBox. If that ever changes, the unused byte gets wired and this setting is replaced; the two decisions should be revisited together.
- **SpikeGLX (planned).** SpikeGLX decodes event codes from OneBox channels, so this setting doesn't apply to it. Which OneBox channel carries which bit is the same kind of per-cable fact, though. When that integration is designed, this ADR's pattern is the natural starting point: declare the mapping in rig config, record it in receipts, and decode strictly.
