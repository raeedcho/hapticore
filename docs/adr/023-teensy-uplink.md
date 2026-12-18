# ADR-023: Teensy uplink: timestamped reports to the host

**Status:** Accepted
**Date:** 2026-12-18
**Amends:** ADR-013, by adding a Teensy-to-host direction to its serial protocol

## Context

The serial link between `SyncProcess` and the Teensy runs one way. The host writes commands (`E`, `R`, `S`, `T`, `C`), and the firmware never writes to `Serial`. Several decisions now need the other direction:

- **Handle safety (ADR-019).** The Teensy reads the handle-contact input and must report each confirmed change, plus periodic affirmations, so that `SyncProcess` can publish `SafetyState` and treat silence as a release.
- **The photodiode.** Its edges need a Teensy-clock record for behavior-only sessions, live checks, and the sync cross-check that `architecture.md` assigns to it.
- **The recording contract.** ADR-019 and ADR-022 put handle edges in a Teensy report log and require a mapping from Teensy time to the neural clock, through strobe or sync echoes stamped with the Teensy's clock.
- **Dropped rewards.** `start_reward()` drops a request that arrives while a reward is running, and leaves a `TODO(uplink)` to report it. Today the host never learns.
- **Receipts.** They can't record which firmware is flashed.

The firmware constrains the design:

- **`loop()` blocks during code strobes.** Each event code blocks it for about 2 ms (500 µs settle, 1 ms strobe, 500 µs clear), and ADR-022 makes bursts of two or three codes routine.
- **No timer channel is free.** Sync, camera, and reward use three of the four PIT channels, which share one interrupt priority. `main.cpp` says to leave the fourth unused, and no ISR may block or call `Serial`.
- **USB writes can stall.** A USB serial write can stall when the host isn't draining the port.
- **`micros()` wraps.** It's 32-bit and wraps every 71.6 minutes, which can happen within a session.

The photodiode is an LM393 light-sensor module. It has a comparator with a trimpot threshold, a digital output (DO), and the raw analog sensor voltage (AO), and it swings 0–3.3 V. Like most such boards, it probably has no hysteresis.

## Decision

### Transport and framing

- **The same USB serial link, both directions.** No new port, device, or wiring.
- **One report per ASCII line**, as `<kind> <sequence> <teensy_us> <key>=<value> ...`.
  - `kind` is a lowercase word.
  - `sequence` counts reports from 0, starting at the `id` report described below.
  - `teensy_us` is the Teensy's clock.
  - Keys are lowercase words, and values are integers or short tokens without spaces.
- **Keys can grow.** `SyncProcess` ignores keys it doesn't know. Adding a key leaves the protocol version unchanged; removing one or changing a meaning raises it.
- **Spec location.** The exact grammar goes in `docs/architecture.md` § Serial protocol, next to the downlink.

### The Teensy's clock

- **64-bit microseconds since boot,** from `micros()` extended past its 32-bit wrap.
  - Every timestamp comes from one function that is safe to call from any ISR and from `loop()`.
  - `loop()` calls it every pass, so a wrap is never missed.
- **Timestamps are taken where the event happens.** That means inside the ISR that toggles a pin, or at the instant `loop()` drives one. Delivery latency therefore never moves a timestamp, only the time its report arrives.
- **A timestamp marks when the firmware drove the pin,** within a few instructions of the edge reaching the wire. A scope stays the reference for wire-level timing.

### Handshake and identity

- **Reports start at `V`.** The downlink gains one command, `V`. On `V`, the Teensy discards any pending reports, resets `sequence` to 0, sends an `id` report, and keeps reporting until it resets. Before the first `V`, it queues no reports, so standalone use and the bringup tools see nothing new.
- **Version interlock.**
  - At startup, `SyncProcess` sends `V` and waits for an `id` report whose `protocol` matches the host's expected version.
  - Only then does it set its ready event. A missing or mismatched `id` stops it, so the session doesn't start.
  - ADR-019 relies on the firmware's handle input, so old firmware must keep a session from starting rather than run without it.
- **Identity in receipts.** Session and segment receipts record the `id` report's protocol version and firmware commit.

### Reports

| `kind` | Sent by | When | Keys |
|---|---|---|---|
| `id` | `loop()` | In reply to `V` | `protocol`; `firmware`, the build's git commit |
| `hb` | `loop()` | Every 100 ms | Each input's current confirmed state; `sync`, `camera`, and `reward` running flags (0/1); `dropped`, the count of reports lost since `V` |
| `strobe` | `loop()` | Each event code, timestamped as the strobe rises | `code` |
| `sync` | Sync ISR, and `stop_sync()` | Each toggle, and each stop that ends a running sync | `edge`, the toggle's index since the last `S1`; `level`. A stop sends `event=stop` and `changed`, which is 1 if it drove the pin low |
| `input` | `loop()`, with the timestamp from the pin-change ISR | Each confirmed change of an input | `name`; `state` or `level`; `transitions`, the raw count since the last confirmed change |
| `reward` | `loop()` and the reward ISR | Pulse start, pulse end, an ignored request, and a backstop close | `event` (`start`, `end`, `ignored`, or `backstop`); `ms` on `start` and `ignored` |
| `camera` | Camera ISR and `loop()` | The first rising edge after `T1`, the first rising edge that uses a new rate, and each stop that ends a running trigger | `event` (`start`, `rate`, or `stop`); `period_us` on `start` and `rate`; `pulses` on `stop`, the rising edges since `start` |

Example lines:

```
id 0 81234567 protocol=1 firmware=3f2a9c1
sync 1 81500000 edge=0 level=1
strobe 2 81512345 code=10
input 3 81530120 name=photodiode level=1 transitions=3
hb 4 81600012 handle=held photodiode=1 sync=1 camera=1 reward=0 dropped=0
```

- **Echoes of every output the Teensy times.** `strobe` and `sync` reports pair one to one with what the recording systems capture.
  - Each `strobe` report marks the strobe edge on which the Scout latches the code.
  - Each sync toggle, and each stop with `changed=1`, marks an edge the Scout records on its sync input. A stop drives the pin low, so it makes an edge whenever the pin was high. Since #213, `S1` restarts a running sync by stopping it first, so a restart can send a stop report too. `T1` restarts a running camera trigger the same way.
  - Together they provide the Teensy-to-neural mapping that ADR-019 and ADR-022 require.
  - `edge` numbers sync edges from each `S1`, which anchors the edge numbering for the recorded sync edges.
- **Camera pulses aren't echoed one by one.** The PIT reloads in hardware, so rising edges stay one period apart. The `start` and `rate` reports, together with `period_us`, reconstruct every edge.
- **Rewards.** `reward` reports give each pulse's actual start and end, and make dropped requests and backstop closes visible.

### Inputs

- **Capture.**
  - A pin-change interrupt timestamps every transition of each declared input.
  - `loop()` confirms a change once the level has held for the input's settle window.
  - It then reports the timestamp of the first transition of that change, with the count of raw transitions.
  - Chatter that settles back to the old level is never reported.
- **Handle.** The firmware reports `state=held` or `state=released`.
  - The polarity is fixed in firmware (ADR-019), so no host configuration can invert it.
  - Its settle windows follow ADR-019: about 1–2 ms to accept a release, and 20–50 ms to accept a hold.
- **Photodiode.**
  - The module's DO connects to a Teensy input, and the firmware reports the raw `level`.
  - Its settle window is about 1 ms in both directions, well under one frame at 120 Hz.
  - Which level means white is a rig fact. It's declared in rig config and recorded in receipts.
- **Settle windows** are compile-time constants in `timing.h`, alongside the other timing constants. The firmware commit in the receipt identifies them.

### Photodiode wiring

- **Two destinations.**
  - DO goes to the Teensy input.
  - AO goes to a Scout analog input, which records the raw trace on the neural clock at up to 30 kS/s. That trace is the record for analysis, with any onset criterion chosen offline.
  - DO may also go to the Scout's free digital input 4. The Teensy and the Scout then timestamp the same physical edge.
- **Power.** The module runs on 3.3 V. At 5 V its outputs could exceed the Teensy's input limit, since the Teensy's pins aren't 5 V tolerant.
- **Sensor.** The sensor must be a photodiode or phototransistor. A CdS photoresistor responds over tens of milliseconds, too slowly for frame timing.

### Firmware rules

- **One queue.**
  - ISRs and `loop()` push fixed-size records into one queue, each push inside a short critical section.
  - `sequence` is assigned at the push, so a record dropped from a full queue leaves a gap and increments `dropped`.
- **Only `loop()` writes reports.** It formats them as lines and writes only while `Serial.availableForWrite()` has room, so reporting never blocks. A slow host loses reports, never event codes or rewards.
- **No new `IntervalTimer`.** The heartbeat is timed from `loop()`, and inputs use pin-change interrupts.

### Host side

- **Reading.**
  - `SyncProcess` adds the serial port's file descriptor to its ZMQ poller, so it reads lines as they arrive without delaying writes.
  - It stamps each line with `time.monotonic()` at receipt and publishes it as a new `TeensyReport` message on `sync_event_address`, the socket RC.1 added.
  - Malformed lines are counted and logged, with throttling, and dropped.
- **`SafetyState`.** `SyncProcess` derives `SafetyState` from `input` and `hb` reports for the handle (ADR-019).
  - When no report has arrived for `SyncConfig.uplink_silence_s` (default 0.3 s), it publishes released and a host-only `silent` record.
  - When reports return, it publishes a `resumed` record.
- **A lost port is a fault for the rest of the session.** On a read or write error, or a Teensy reset (which re-enumerates USB), `SyncProcess` publishes released and `silent`, and doesn't reconnect. A reset restarts the Teensy's clock, so a session that continued across one would need two mappings.

### The report log

- **The file.** The logger writes every `TeensyReport` to `{prefix}_teensy_reports.tsv`, heartbeats included, with columns:
  - `host_time_s`, the host receipt time;
  - `sequence`;
  - `teensy_us`;
  - `kind`;
  - `fields`, the report's keys and values as JSON.
- **Host-only rows.** `silent` and `resumed` rows leave `sequence` and `teensy_us` empty.
- **Like the command log.** The file is written only while recording, holds only the header when the session has no `SyncProcess`, and is drained at `stop_recording`.

### Unchanged

- **ADR-022.** The Teensy never strobes a code of its own. A `strobe` report echoes a code the host sent.
- **Existing commands.** Every existing downlink command and its timing, and ADR-014's strobe sequence.

## Rationale

**Timestamps at the source.** The Teensy drives the strobes and sync edges that the recording systems capture, so its clock maps onto theirs exactly, through edges both sides saw. A host receipt time carries USB and `loop()` latency, up to milliseconds. A Teensy timestamp taken where the event happens carries none.

**Echo what the Teensy times.** Strobe and sync echoes are the bridge to the neural clock. Reward and camera reports turn implied timing into recorded timing, and the reward reports close the gap that the firmware's `TODO(uplink)` names.

**One stream, one log.** Every report goes into one file with one clock and one mapping, and a new input only adds a `name`. This mirrors the command log: `teensy_commands.tsv` records what the host sent, and `teensy_reports.tsv` records what the Teensy saw and did.

**ASCII lines.** They match the downlink, they're readable in a serial monitor during bringup, and key=value fields extend without breaking older hosts. At under 100 lines a second, bandwidth doesn't matter.

**Reports start at `V`.** Every session starts with a clean, numbered stream and a checked firmware identity, and tools that never send `V` see nothing new. Without the interlock, a Teensy flashed with older firmware would run a session with no handle input and no reports. That would be a silent safety failure, not a loud one.

**Never block.** A stalled `loop()` would delay event codes and rewards. Dropping a report shows up as a sequence gap and in `dropped`; a stall would show up nowhere.

**Handle state, not handle level.** The firmware owns the fail-safe polarity (ADR-019). Reporting `held` or `released` means a host-side setting can never invert it. The photodiode's polarity only matters for analysis, so it lives in rig config.

### Alternatives considered and rejected

- **Binary framing with a checksum** (for example, COBS with a CRC). USB already checks integrity, the rates are tiny, and binary frames are harder to read during bringup.
- **A second serial port or device for reports.** More hardware for no gain.
- **Unsolicited reports from boot.** The host would read stale reports on connect, and tools that never read would see output they don't expect.
- **Per-pulse camera echoes.** Hardware reload already keeps the edges one period apart, so start and rate reports reconstruct every edge.
- **Sync edges inferred from `S1` and the period, without echoes.** That would save two reports a second. Per-edge reports cost almost nothing, carry an absolute edge index, and catch any timer misbehavior.
- **Host receipt times only.** USB and `loop()` latency would make them millisecond-level, against microseconds for the Teensy's timestamps.
- **Reconnecting within a session after a lost port.** The Teensy's clock restarts on reset, so a session that continued would need two mappings. Starting a new session is simpler and honest.
- **Sampling the photodiode's analog output with the Teensy's ADC.** This would need DMA and a timer other than the full PIT. The module's comparator already gives a digital edge, and the Scout records the analog trace.

## Consequences

- **ADR-019 and ADR-022 get what they require.**
  - ADR-019's handle reports come from `input` and `hb`, and its silence rule from `uplink_silence_s` and the `silent` rows.
  - Both ADRs' Teensy-to-neural mapping comes from `strobe` and `sync` reports.
  - ADR-019's report log is `teensy_reports.tsv`.
- **Firmware before host.** Once the host reader merges, `SyncProcess` won't start against firmware without the uplink, and that includes part 3's end-to-end test of `SyncProcess`. The firmware core therefore merges first, and every Teensy, bench and rig, is reflashed before the host reader merges. Otherwise part 3 of the hardware suite doesn't depend on this ADR.
- **The serial protocol gains one piece of state:** reporting starts at `V`. A spare pre-flashed Teensy still drops in, because the host sends `V` on connect.
- **The PIT callbacks do slightly more.** The sync and camera ISRs now read the clock and push a record. That's sub-microsecond work, but they share one priority, so other timer edges may shift by less than a microsecond.
- **Reports lag events by a few milliseconds** when `loop()` is blocked by a strobe burst. Timestamps don't lag. ADR-019 already allows for the lag.
- **Analysis.**
  - The loader fits Teensy time to neural time from `strobe` reports matched to NEV codes, or from `sync` reports matched to recorded sync edges. #213's bench soak measured the Teensy and Ripple clocks about 1.6 ppm apart, roughly 6 ms an hour, so the fit needs a slope as well as an offset.
  - It fits Teensy time to host time from `strobe` reports matched to `E` lines in `teensy_commands.tsv`.
  - Photodiode edges pair one to one with `display.tsv` rows, so missed or extra edges are detectable in every session.
  - Fitting methods belong to the io package.
- **Configs.**
  - `SyncConfig` gains `uplink_silence_s`.
  - Rig config gains the photodiode's white level.
  - The Scout input map planned for receipts also declares the photodiode's analog input, and digital input 4 if it's used.
- **Docs.**
  - `docs/architecture.md` gets the uplink grammar in § Serial protocol, and `*_teensy_reports.tsv` in § Data directory structure.
  - `docs/rig-setup.md` gets the photodiode module's wiring, power, and threshold setup.
  - ADR-016's "More files" bullet gains `teensy_reports.tsv`.
  - AGENTS.md gains two firmware rules:
    - ISRs push to the report queue and never call `Serial`; only `loop()` writes reports, and only when there's room.
    - Report timestamps come from the 64-bit clock function, never from `micros()` directly.
- **Implementation order.**
  1. **Firmware reporting core:** the clock, the queue, `V` and `id`, `hb`, `strobe`, `sync`, `reward`, and `camera`. Native tests cover the queue and line formatting. It needs a bench check before merging. It can land first, because no report is sent until a host sends `V`.
  2. **Host reader:** `SyncProcess` reading and parsing, the handshake and version check, `TeensyReport`, the report log, the `silent` and `resumed` rows, and identity in receipts. CI can verify this against a scripted fake Teensy on a pseudo-terminal, as RC.1's process test does.
  3. **Inputs:** pin-change capture and confirmation; the handle with `SafetyState` (ADR-019's step 5); and the photodiode. These need bench checks.
  4. **Uplink checks in the hardware suite.** These pair reports with what the Scout captured: strobes with codes, sync reports with recorded sync edges, and reward starts and ends with the reward pulse. They also check photodiode edges against `display.tsv`. They reuse the suite's markers, `DiginRecorder`, `sma_pulses()`, and strict decoding.
- **SpikeGLX (planned).** `sync` reports anchor SpikeGLX's recorded sync edges the same way. If its analyses ever need the photodiode trace directly, a spare OneBox channel could carry AO. Nothing here depends on that.
