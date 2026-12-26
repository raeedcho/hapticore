# ADR-025: Analysis I/O: NWB export on a host-time anchor

**Status:** Accepted
**Date:** 2026-12-26
**Amends:** ADR-009, by adding a lab layer to the config layers

## Context

The recording contract (RC.1–RC.7) is complete. Format version 1, snapshotted in `tests/fixtures/data_format/v1.json`, guarantees:
- **Per session:** `notes.tsv` and `session_receipt.json`.
- **Per segment:**
  - `segment_receipt.json`;
  - seven behavior TSVs under `behavior/`: events, trials, params, display, fields, audio, and Teensy commands;
  - `behavior/haptic.msgpack`;
  - Trellis files under `neural/ripple/`, when Ripple is configured.
- **Receipts:** they are written at start, and they carry the config snapshot, the event codes, the software version, and clock pairs that tie the host clock to UTC.

The data spans several clocks:
- **The host's `CLOCK_MONOTONIC`** stamps every behavior file. On Linux, Python and the haptic server read the same clock; macOS is unverified.
- **Ripple's 30 kHz clock** stamps the NEV and NSx files.
- **The Teensy's clock** arrives with the uplink (ADR-023), which isn't built yet.
- **Each SpikeGLX stream** brings its own clock once Neuropixels recording is built.

An earlier plan, from March, read native files directly into trialframe DataFrames and treated NWB as an export for sharing only. Three things changed since then:
- **The format is stable,** now that the recording contract is complete.
- **Sharing on DANDI is a goal,** as long as adopting its conventions loses nothing.
- **NWB covers events in core.** Schema 2.10.0 (June 2026) added `EventsTable` and `MeaningsTable`, and deprecated `BehavioralEvents` and `AnnotationSeries`. Most of Hapticore's behavior data now has a standard home.

trialframe is a pandas library built around a `(trial_id, time, state)` index. It's a way to manipulate data in memory, not a storage format.

## Decision

### NWB is the analysis product

1. **One file per session.** `hapticore.io` exports each session to one NWB file, and analyses read the NWB file, never the raw session directory.
2. **Raw data stays the source of truth.** The NWB file is derived and reproducible. It records the data format version, the software that recorded the session, and the software that exported it.
3. **trialframe reads NWB.** A generic NWB-to-trialframe adapter replaces a Hapticore-specific trialframe loader. Its conventions are settled in its own issue, against trialframe's.

### Layers

4. **Four layers, each depending only on earlier ones:**
   1. readers, one per file, aware of the format version;
   2. `Segment` and `Session` objects, which load a directory lazily together with its receipt;
   3. clock alignment;
   4. NWB export.
5. **Paths in, objects out.** io functions take paths and return objects, with no hidden global state. A Snakemake rule, a DataJoint `make()` method, or a notebook can call them equally well.

### Placement and dependencies

6. **In the monorepo.** io lives in the monorepo as `hapticore.io`, next to the writer whose format it reads.
7. **No rig modules.** `hapticore.io` never imports rig-only modules: PyQt6, sounddevice, PsychoPy, or zmq. A test enforces this.
8. **An `io` extra.** Analysis dependencies arrive through an `io` extra and a matching pixi environment: pandas, pynwb 4.0 or later (for schema 2.10), NeuroConv, and NWB Inspector. If that install proves too heavy for analysis machines, io moves into a second distribution in the same repo.

### Raw data and versions

9. **Session directories are never modified.** io writes nothing into them, and derived products go wherever the pipeline puts its outputs. Each segment's empty `sync/` directory no longer has a use. The next change that bumps the format version for its own reasons also stops the writer creating it, so the removal doesn't need a bump of its own.
10. **Strict versioning.**
    - **Version dispatch:** readers dispatch on `data_format_version` and refuse versions they don't know.
    - **Header checks:** `DATA_FORMAT_VERSION` and the format snapshots move into a leaf package that imports nothing from the rig, as `hapticore/data_format/v{N}.json`. `hapticore.datalog` can't hold them, because its package init imports the logger, and with it zmq. Readers check each file's header against its version's snapshot.
    - **Incomplete segments:** a segment with `complete: false` loads with a warning and is marked incomplete.
    - **Missing decoding fields:** a receipt that lacks one is an error, as ADR-020 says.

### The clock model

11. **Host time is the anchor.**
    - Every timestamp in the NWB file is seconds from session start on the host clock.
    - `session_start_time` comes from the session receipt's start clock pair.
    - Each recording clock is mapped onto host time, one map per segment, with its diagnostics recorded. Maps are invertible, so a clock's native times stay recoverable.
12. **Methods by link:**
    - **Host ↔ Ripple, and later host ↔ SpikeGLX:** a robust linear fit per segment. It matches the `E` lines in `teensy_commands.tsv` to the codes in the recording, in order; NEV codes are decoded per ADR-020.
      - The fit subtracts the firmware's 500 µs settle between setting the data lines and raising the strobe.
      - It leaves out any code written within 2.5 ms of the previous `E` line, since that code may have waited behind an earlier strobe.
      - It fails loudly when residuals exceed a bound, or when unmatched codes appear away from a segment's edges. The bounds are set in the alignment issue.
    - **Ripple ↔ SpikeGLX (planned):** the codes, which both systems record, give a coarse offset and settle which sync edges match. TPrime's nearest-edge method on the 1 Hz sync edges then does the fine mapping.
    - **Within SpikeGLX (planned):** CatGT and TPrime map every probe and the OneBox onto one reference stream. They run in the sorting pipeline, outside io, and io reads their output tables.
    - **Teensy ↔ Ripple (planned, with ADR-023):** the nearest-edge method on the uplink's sync echoes, with strobe echoes matched to NEV codes. Version 1 sessions have no Teensy-stamped data, so they need no Teensy map.
13. **Precision.** Host-stamped events keep a transport bias of a few tenths of a millisecond after the settle is removed. Anything that has to be precise, such as stimulus onsets, handle edges, and spikes, comes from a hardware clock and is aligned hardware to hardware. One map moves all of those streams onto host time, so their timing relative to each other stays exact.

### Reading the NEV

14. **Digital events: our own parser.** A small parser reads only digital-event packets: timestamp, reason, parallel word, and SMA levels.
    - **Shared interpretation:** it owns the interpretation of those packets as edges and codes, and the bench suite imports it instead of keeping its own copy in `tests/hardware/ripple_digin.py`.
    - **Decoding facts:** codes are decoded strictly with the receipt's `event_code_byte`. SMA edges are named with `sma_inputs`.
15. **Spikes and continuous data: an existing library.** These come through NeuroConv or neo, whichever reads our Ripple files correctly, checked against a real recording before the neural export is built. pyns isn't usable, because it can't be installed from PyPI.

### The NWB mapping

16. **Standard types, NWB 2.10 or later:**
    - **Trials:** the `trials` table.
      - A trial runs from its first transition to its `INITIAL_STATE` entry.
      - Outcome, block, condition, per-trial parameters, and extra data become columns.
    - **Segments:** the `epochs` table.
    - **Events:** one `EventsTable` each in `/events`, with `source_description` saying where each came from:
      - **state transitions,** with a `MeaningsTable` from codes to state names;
      - **NEV codes and sync edges;**
      - **Teensy commands;**
      - **display flips,** one row per changed stimulus;
      - **audio cues;**
      - **rewards,** with a duration column;
      - **parameter changes;**
      - **notes,** in an `annotation` column;
      - **force-field commands.**
    - **Hand kinematics:** a `Position` `SpatialSeries` for hand position, and `TimeSeries` for velocity and force, all with explicit timestamps.
    - **Field state:** intervals for each period a field was active, and cart-pendulum state as one `TimeSeries` per variable.
    - **Ripple data:** `ElectricalSeries` and `Units`. Raw 30 kHz data is linked, not embedded, and the electrode table is built from the subject's array map.
17. **What needs custom handling:**
    - **Receipts and the config snapshot:** a small extension, `ndx-hapticore`. It defines one `LabMetaData` type that holds the receipts as JSON text, together with the data format version and the exporter's version. Its spec is cached in every file, so readers don't need to install it.
    - **Force-field specs:** a JSON column in the force-field commands table, because the parameters differ by field type and composites nest.
    - **Clock maps:** a `DynamicTable` in a `sync` processing module, one row per map. It records:
      - the segment and the source clock;
      - slope and intercept;
      - the number of pairs;
      - residual statistics;
      - unmatched codes.
    - **Field state that changes shape,** such as a physics field's list of bodies: a convention is deferred until a physics task ships.
18. **ndx-structured-behavior isn't adopted yet.** Version 0.2.0 is marked unstable, and integrating it with the new core event types is expected to change its layout. It gets revisited when it settles.
19. **Validation and layout.**
    - CI exports a mock session and validates it with NWB Inspector.
    - `dandi organize` renames files for upload.

### Metadata for DANDI

20. **Subject config** gains:
    - species as a binomial, such as *Macaca mulatta*;
    - sex;
    - date of birth;
    - a structured array map, replacing the free-form `implant_info`, from which the exporter builds the electrode table.
21. **A new lab layer.** `configs/lab.yaml` owns a `lab:` block with institution and lab. It loads first: lab, rig, subject, experiment, then overrides.
22. **Experiment config** gains `experimenter`, a list as NWB expects, and `description`, for NWB's required `session_description`.
23. **Receipts carry all of it** through `config_snapshot`. A session directory alone is therefore enough to export.

### Out of scope

24. **DataJoint.** Like a Snakemake rule, a DataJoint pipeline would consume NWB files or io's API. It gets decided when spike sorting or lab-wide use arrives, and nothing in io depends on it.

## Rationale

**NWB as the product.** Analyses depend on pynwb and trialframe, not on Hapticore. Alignment happens once, at export, and the files and the analysis code can be shared together on DANDI. The hard part of any analysis path is reading the raw files and aligning clocks: layers 1–3, which would have to exist either way. The exporter adds the mapping design and little else.

**Host time as the anchor.** It's the one clock present in every session, behavior-only sessions included, and it spans segments, which each have their own Trellis files. RC.6's clock pairs give it a UTC origin for `session_start_time`. A linear map changes spike intervals by parts per million, so nothing is lost by moving neural data onto it.

**Codes for the host, edges between hardware.** The host records no sync edges; nothing on it sees the sync line. The host knows only when it wrote each code, and each code carries a value, so codes match unambiguously. Between hardware clocks, the sync edges are dense and identical. Matching codes settles which edge is which, and the nearest-edge method then corrects drift that isn't linear.

**Our own fit, alongside CatGT and TPrime.**
- **What they can't do:** CatGT reads only SpikeGLX files, and TPrime needs edge tables from clocks that start aligned. The host has no edges, and Ripple starts independently of SpikeGLX. Both tools are Windows and Linux binaries, so depending on them would break macOS development and macOS CI.
- **Where they fit:** they're the standard, validated route inside SpikeGLX. That's where they run.

**Our own NEV parser for digital events.** The alignment rests on these packets. Parsing them takes a few dozen lines, needs no dependency, and can be tested against a committed recording. The packet interpretation was already written once for the bench suite, so io takes it over and the suite imports it.

**Standard types first.** NWB 2.10 gives events a core home, so almost everything maps without an extension. The extension is kept to one metadata type, because receipts have no standard home and a JSON blob in a free-text field would hide them from validators.

### Alternatives considered and rejected

- **Read native files straight into trialframe (the March plan).** Every analysis would depend on `hapticore.io` and repeat the alignment, and nothing would be ready to share.
- **Ripple time as the anchor.** It's absent from behavior-only sessions, and it has to be stitched across segments. It gains nothing, because a linear map preserves spike timing.
- **CatGT and TPrime for every link.** They can't reach the host, can't read Ripple files, and don't run on macOS.
- **pyns for the NEV.** It isn't installable from PyPI, so CI couldn't depend on it.
- **ndx-structured-behavior now.** It's unstable, and a layout change is expected.
- **Writing derived products into the session directory.** That would mix derived products with the raw data that has to stay unchanged, and pipelines already have a place for outputs.
- **DataJoint as part of io.** A database server and schema migrations would cost more than they return before spike sorting or lab-wide use.

## Consequences

- **The old io placeholder is superseded.** Its plan to write `sync/*_sync_edges.tsv` is retired, and its trialframe loader becomes the NWB-to-trialframe adapter.
- **ADR-009** gains the lab layer, and its status line records the amendment.
- **AGENTS.md** gains: "`hapticore.io` never imports rig-only modules (PyQt6, sounddevice, PsychoPy, zmq); a test enforces it." The format-snapshot line moves to the new snapshot path.
- **Format version.** The config additions need no bump, because the snapshot guard skips the config's interior. `sync/` goes with the next bump, as decision 9 says.
- **The exporter grows with later work:**
  - the uplink adds Teensy maps and `EventsTable`s for its reports;
  - ADR-019 adds `SessionPhase` events;
  - SpikeGLX adds maps built from CatGT's and TPrime's output.

  Each of those format changes bumps the version, and the readers keep reading v1.
- **Unverified:**
  - whether NeuroConv or neo reads our Ripple NEV and NSx files correctly;
  - whether NEV timestamps restart in each file (the parser handles either case);
  - whether the haptic server's clock matches Python's on macOS, which matters only for data recorded on a Mac.

  The first two are checked against the rig smoke-test recording.
- **A real recording is needed** before the NEV reader and alignment: the smoke-test session, with Trellis saving only the NEV so the fixture stays small.
