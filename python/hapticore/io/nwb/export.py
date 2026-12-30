"""Export a session directory to one NWB file (ADR-025, fourth layer).

Host data only: metadata, trials, epochs, and every host-stamped event. Every
timestamp is host seconds counted from the session receipt's start clock pair.
Nothing is written into the session directory.
"""

from __future__ import annotations

import datetime
import json
import math
import os
import re
import uuid
import warnings
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pandas as pd
from hdmf.common import MeaningsTable
from pynwb import NWBHDF5IO, NWBFile, get_class, load_namespaces
from pynwb.epoch import TimeIntervals
from pynwb.event import EventsTable
from pynwb.file import Subject

from hapticore.io.nwb import descriptions
from hapticore.io.nwb.haptic_export import HapticExporter, SegmentTimes
from hapticore.io.nwb.spec_builder import NAMESPACE, NAMESPACE_FILE, SPEC_DIR
from hapticore.io.session import Segment, Session
from hapticore.software import collect_software_info

# Fixed, so that one session exported by one exporter version gets one identifier.
IDENTIFIER_NAMESPACE = uuid.UUID("5d0f6f0e-3c36-4d0c-9a54-6a0c8c3d1d3e")
SOURCE_URL = "https://github.com/raeedcho/hapticore"
_REWARD = re.compile(r"R(\d+)")
_TRIAL_END_TRIGGERS = ("trial_end", "_force_abort")


load_namespaces(str(SPEC_DIR / NAMESPACE_FILE))
_METADATA_CLASS = get_class("HapticoreMetadata", NAMESPACE)


class MissingMetadataWarning(UserWarning):
    """A DANDI-required metadata item is missing from the session's config."""


def export_nwb(session_dir: str | Path, out_path: str | Path, *, overwrite: bool = False) -> Path:
    """Export the session at ``session_dir`` to an NWB file at ``out_path``.

    Raises:
        FileExistsError: ``out_path`` exists and ``overwrite`` is false.
        FormatMismatchError, UnsupportedFormatError: the session can't be read.
    """
    out = Path(out_path)
    if out.exists() and not overwrite:
        raise FileExistsError(f"{out} exists; pass overwrite=True to replace it")
    session = Session(session_dir)
    nwbfile = _build(session)
    tmp = out.with_name(f".{out.stem}.tmp.nwb")
    try:
        with NWBHDF5IO(str(tmp), "w") as io:
            io.write(nwbfile)
        os.replace(tmp, out)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return out


# ---------------------------------------------------------------- conversions


def _text(value: Any) -> str:
    return "" if value is None or value is pd.NA else str(value)


def _int(value: Any) -> int:
    return -1 if value is None or value is pd.NA or pd.isna(value) else int(value)


def _float(value: Any) -> float:
    return math.nan if value is None or value is pd.NA or pd.isna(value) else float(value)


def _json(value: Any) -> str:
    return "" if value is None else json.dumps(value, separators=(",", ":"))


def _utc(text: str) -> datetime.datetime:
    moment = datetime.datetime.fromisoformat(text)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=datetime.UTC)
    return moment.astimezone(datetime.UTC)


def _clock(receipt: dict[str, Any], which: str) -> tuple[float, datetime.datetime] | None:
    pair = receipt.get("clocks", {}).get(which)
    if pair is None:
        return None
    return float(pair["monotonic_s"]), _utc(pair["utc"])


# ---------------------------------------------------------------- the build


class _Rows:
    """Rows for one events table, sorted by time when written."""

    def __init__(self) -> None:
        self.rows: list[tuple[float, dict[str, Any]]] = []

    def add(self, timestamp: float, **values: Any) -> None:
        self.rows.append((timestamp, values))


def _build(session: Session) -> NWBFile:
    receipt = session.receipt
    start = _clock(receipt, "start")
    if start is None:
        raise ValueError(f"{session.path}: session receipt has no start clock")
    t0, session_start = start
    segments = session.segments
    config = receipt.get("config_snapshot", {})
    software = collect_software_info()
    exporter_version = str(software["hapticore_version"])
    exporter_commit = software["git_commit"] or ""

    events: dict[str, _Rows] = {name: _Rows() for name in descriptions.EVENTS_TABLES}
    trial_rows: list[dict[str, Any]] = []
    epoch_rows: list[dict[str, Any]] = []

    commands = [
        (float(row["timestamp_s"]) - t0, dict(row["field"]))
        for segment in segments
        for _, row in segment.fields.iterrows()
        if bool(row["success"]) and isinstance(row["field"], dict)
    ]
    dhd = (config.get("haptic") or {}).get("dhd") or {}
    haptic = HapticExporter(
        t0, commands, command_timeout_s=float(dhd.get("command_timeout_ms", 1000)) / 1000.0,
    )

    for segment in segments:
        seg_start, seg_stop = _segment_span(segment, t0)
        has_stop = _clock(segment.receipt, "stop") is not None
        haptic.add_segment(segment, SegmentTimes(seg_start, seg_stop if has_stop else None))
        epoch_rows.append(_epoch_row(segment, seg_start, seg_stop))
        trial_rows.extend(_trials(segment, t0, seg_start, seg_stop))
        _collect_events(segment, t0, events)

    notes = session.notes
    for _, row in notes.iterrows():
        events["notes"].add(
            _float(row["timestamp_s"]) - t0,
            annotation=_text(row["text"]), time_utc=_text(row["time_utc"]),
            trial_number=_int(row["trial_number"]), segment=_text(row["segment"]),
        )

    nwbfile = _nwbfile(
        session, config, session_start, exporter_version, exporter_commit,
    )
    _add_trials(nwbfile, trial_rows, session.param_specs)
    _add_epochs(nwbfile, epoch_rows)
    for name, rows in events.items():
        _add_events_table(nwbfile, name, rows, session)
    haptic.write(nwbfile)
    return nwbfile


def _nwbfile(
    session: Session,
    config: dict[str, Any],
    session_start: datetime.datetime,
    exporter_version: str,
    exporter_commit: str,
) -> NWBFile:
    receipt = session.receipt
    subject_config = config.get("subject", {})
    lab_config = config.get("lab") or {}
    description = str(config.get("description") or "")
    experiment_name = str(receipt.get("experiment_name") or config.get("experiment_name", ""))
    experimenters = list(config.get("experimenter") or [])
    sex = str(subject_config.get("sex", "U"))
    birth = subject_config.get("date_of_birth")

    missing: list[str] = []
    if not description:
        missing.append("session description (the experiment's `description` is empty)")
        description = experiment_name
    if sex == "U":
        missing.append("subject sex (unknown)")
    if not birth:
        missing.append("subject date of birth")
    if not experimenters:
        missing.append("experimenters")
    if not lab_config.get("lab") or not lab_config.get("institution"):
        missing.append("lab or institution")
    for item in missing:
        warnings.warn(
            f"Missing DANDI metadata: {item}", MissingMetadataWarning, stacklevel=4,
        )

    subject = Subject(
        subject_id=str(subject_config.get("subject_id", receipt.get("subject_id", ""))),
        species=str(subject_config.get("species", "")),
        sex=sex,
        date_of_birth=(
            datetime.datetime.combine(
                datetime.date.fromisoformat(str(birth)), datetime.time(), datetime.UTC,
            )
            if birth else None
        ),
    )
    metadata = _METADATA_CLASS(
        session_receipt=json.dumps(receipt),
        segment_receipts=[json.dumps(s.receipt) for s in session.segments] or [""],
        data_format_version=session.data_format_version,
        exporter_version=exporter_version,
        exporter_commit=exporter_commit,
    )
    session_id = str(receipt.get("session_id", session.path.name))
    # session_id is numbered per subject directory, so it alone repeats across subjects.
    name = (
        f"sub-{subject.subject_id}/{session_id}/{receipt['clocks']['start']['utc']}"
        f":{exporter_version}"
    )
    return NWBFile(
        session_description=description,
        identifier=str(uuid.uuid5(IDENTIFIER_NAMESPACE, name)),
        session_start_time=session_start,
        file_create_date=datetime.datetime.now(datetime.UTC),
        experimenter=experimenters or None,
        lab=lab_config.get("lab") or None,
        institution=lab_config.get("institution") or None,
        experiment_description=experiment_name,
        session_id=session_id,
        subject=subject,
        source_script=f"{SOURCE_URL}/tree/{exporter_commit}" if exporter_commit else SOURCE_URL,
        source_script_file_name="hapticore.io.nwb.export",
        lab_meta_data=[metadata],
    )


# ---------------------------------------------------------------- segments


def _segment_span(segment: Segment, t0: float) -> tuple[float, float]:
    """The segment's start and stop on the session timeline.

    An incomplete segment has no stop clock, so its stop is its latest row.
    """
    start_clock = _clock(segment.receipt, "start")
    if start_clock is None:
        raise ValueError(f"{segment.path}: segment receipt has no start clock")
    seg_start = start_clock[0] - t0
    latest = seg_start
    for table, column in (
        (segment.events, "timestamp_s"), (segment.trials, "timestamp_s"),
        (segment.params, "timestamp_s"), (segment.display, "flip_time_s"),
        (segment.fields, "timestamp_s"), (segment.audio, "timestamp_s"),
        (segment.teensy_commands, "timestamp_s"),
    ):
        if len(table):
            latest = max(latest, float(table[column].max()) - t0)
    stop_clock = _clock(segment.receipt, "stop")
    seg_stop = stop_clock[0] - t0 if stop_clock is not None else latest
    return seg_start, seg_stop


def _epoch_row(segment: Segment, start: float, stop: float) -> dict[str, Any]:
    recording = segment.receipt.get("recording") or {}
    return {
        "start_time": start, "stop_time": stop, "label": segment.label,
        "complete": segment.complete,
        "data_logger_complete": bool(recording.get("data_logger_complete")),
        "trellis_file_name_base": _text(recording.get("trellis_file_name_base")),
    }


def _trials(
    segment: Segment, t0: float, seg_start: float, seg_stop: float,
) -> list[dict[str, Any]]:
    events = segment.events
    states = events[events["msg_type"] == "state"]
    rows: list[dict[str, Any]] = []
    for _, trial in segment.trials.iterrows():
        number = int(trial["trial_number"])
        begins = states[(states["trigger"] == "trial_begin") & (states["trial_number"] == number)]
        start_raw = float(begins["timestamp_s"].iloc[0]) if len(begins) else None
        # Transitions carry the number of the trial they end, so the end row is found by
        # number, whether or not this segment holds the trial's begin row.
        ends = states[
            states["trigger"].isin(_TRIAL_END_TRIGGERS) & (states["trial_number"] == number)
        ]
        if start_raw is not None:
            ends = ends[ends["timestamp_s"] > start_raw]
        start = None if start_raw is None else start_raw - t0
        stop = float(ends["timestamp_s"].iloc[0]) - t0 if len(ends) else None
        truncated = False
        if start is None or start < seg_start:
            start, truncated = seg_start, True
        if stop is None or stop > seg_stop:
            stop, truncated = seg_stop, True
        row: dict[str, Any] = {
            "start_time": start, "stop_time": max(stop, start),
            "trial_number": number, "block_number": _int(trial["block_number"]),
            "outcome": _text(trial["outcome"]), "truncated": truncated,
        }
        for prefix, source in (
            ("condition", trial["condition"]), ("param", trial["params"]),
            ("extra", trial["extra_data"]),
        ):
            for key, value in (source or {}).items():
                row[f"{prefix}_{key}"] = value
        rows.append(row)
    return rows


def _collect_events(segment: Segment, t0: float, events: dict[str, _Rows]) -> None:
    table = segment.events
    for _, row in table.iterrows():
        timestamp = float(row["timestamp_s"]) - t0
        if row["msg_type"] == "state":
            events["task_states"].add(
                timestamp, state=_text(row["name"]), event_code=_int(row["event_code"]),
                trigger=_text(row["trigger"]), trial_number=_int(row["trial_number"]),
            )
        elif row["msg_type"] == "event":
            events["trial_events"].add(
                timestamp, event=_text(row["name"]), trial_number=_int(row["trial_number"]),
                data=_json(row["data"]),
            )
    for _, row in segment.teensy_commands.iterrows():
        timestamp = float(row["timestamp_s"]) - t0
        command = _text(row["command"]).strip()
        events["teensy_commands"].add(timestamp, sequence=_int(row["sequence"]), command=command)
        reward = _REWARD.fullmatch(command)
        if reward:
            events["rewards"].add(
                timestamp, duration=int(reward.group(1)) / 1000.0,
                sequence=_int(row["sequence"]),
            )
    for _, row in segment.display.iterrows():
        common = {
            "command_time": _float(row["command_time_s"]) - t0,
            "sequence": _int(row["sequence"]), "photodiode": _float(row["photodiode"]),
        }
        changes = row["changes"] or [{"action": "", "stim_id": ""}]
        for change in changes:
            events["display_flips"].add(
                float(row["flip_time_s"]) - t0, **common,
                action=_text(change.get("action")), stim_id=_text(change.get("stim_id")),
            )
    for _, row in segment.audio.iterrows():
        events["audio_cues"].add(float(row["timestamp_s"]) - t0, cue=_text(row["cue"]))
    for _, row in segment.params.iterrows():
        events["parameter_changes"].add(
            float(row["timestamp_s"]) - t0, trial_number=_int(row["trial_number"]),
            param=_text(row["param"]), old_value=_json(row["old_value"]),
            new_value=_json(row["new_value"]),
        )
    for _, row in segment.fields.iterrows():
        spec = row["field"] or {}
        events["force_field_commands"].add(
            float(row["timestamp_s"]) - t0, trial_number=_int(row["trial_number"]),
            field_type=_text(spec.get("type")), success=bool(row["success"]),
            no_reply=bool(row["no_reply"]), error=_text(row["error"]), spec=_json(spec),
        )


# ---------------------------------------------------------------- writing tables


def _column_kind(values: list[Any]) -> tuple[str, Callable[[Any], Any]]:
    """Pick one column type for ``values`` (``None`` marks a missing value)."""
    present = [v for v in values if v is not None]
    missing = len(present) != len(values)
    if present and all(isinstance(v, bool) for v in present) and not missing:
        return "bool", bool
    numeric = all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in present)
    if present and numeric:
        if not missing and all(isinstance(v, int) for v in present):
            return "int", int
        return "float", lambda v: math.nan if v is None else float(v)
    if present and all(isinstance(v, (bool, int, float)) for v in present):
        return "float", lambda v: math.nan if v is None else float(v)

    def as_text(value: Any) -> str:
        if value is None:
            return ""
        return value if isinstance(value, str) else json.dumps(value, separators=(",", ":"))

    return "text", as_text


def _add_trials(
    nwbfile: NWBFile, rows: list[dict[str, Any]],
    param_specs: dict[str, dict[str, Any]] | None,
) -> None:
    if not rows:
        return
    nwbfile.trials = TimeIntervals(
        name="trials", description=descriptions.TRIALS_DESCRIPTION,
    )
    names: list[str] = []
    for row in rows:
        for key in row:
            if key not in names and key not in ("start_time", "stop_time"):
                names.append(key)
    converters: dict[str, Callable[[Any], Any]] = {}
    for name in names:
        _, converters[name] = _column_kind([row.get(name) for row in rows])
        nwbfile.add_trial_column(name=name, description=_trial_description(name, param_specs))
    for row in rows:
        nwbfile.add_trial(
            start_time=row["start_time"], stop_time=row["stop_time"],
            **{name: converters[name](row.get(name)) for name in names},
        )
    nwbfile.trials["start_time"].fields["description"] = descriptions.TRIAL_START_TIME
    nwbfile.trials["stop_time"].fields["description"] = descriptions.TRIAL_STOP_TIME


def _trial_description(name: str, param_specs: dict[str, dict[str, Any]] | None) -> str:
    if name in descriptions.TRIALS_COLUMNS:
        return descriptions.TRIALS_COLUMNS[name]
    if name.startswith("condition_"):
        return descriptions.CONDITION_COLUMN.format(key=name[len("condition_"):])
    if name.startswith("extra_"):
        return descriptions.EXTRA_COLUMN.format(key=name[len("extra_"):])
    param = name[len("param_"):]
    spec = (param_specs or {}).get(param)
    if spec is not None:
        return descriptions.PARAM_COLUMN_SPEC.format(
            name=param, description=str(spec.get("description", "")).rstrip("."),
            unit=spec.get("unit") or "none",
        )
    return descriptions.PARAM_COLUMN_GENERIC.format(name=param)


def _add_epochs(nwbfile: NWBFile, rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    nwbfile.epochs = TimeIntervals(name="epochs", description=descriptions.EPOCHS_DESCRIPTION)
    for name, description in descriptions.EPOCHS_COLUMNS.items():
        nwbfile.add_epoch_column(name=name, description=description)
    for row in rows:
        nwbfile.add_epoch(
            start_time=row["start_time"], stop_time=max(row["stop_time"], row["start_time"]),
            tags=[row["label"]], label=row["label"], complete=row["complete"],
            data_logger_complete=row["data_logger_complete"],
            trellis_file_name_base=row["trellis_file_name_base"],
        )
    nwbfile.epochs["start_time"].fields["description"] = descriptions.EPOCH_START_TIME
    nwbfile.epochs["stop_time"].fields["description"] = descriptions.EPOCH_STOP_TIME


def _add_events_table(nwbfile: NWBFile, name: str, rows: _Rows, session: Session) -> None:
    if not rows.rows:
        return
    description, source = descriptions.EVENTS_TABLES[name]
    table = EventsTable(name=name, description=description, source_description=source)
    ordered = sorted(rows.rows, key=lambda item: item[0])
    table["timestamp"].fields["description"] = descriptions.TIMESTAMP
    for key in ordered[0][1]:
        table.add_column(name=key, description=descriptions.COLUMNS[name][key])
    for timestamp, values in ordered:
        # A row dict, because add_event's keywords would collide with a column named `data`.
        table.add_row(data={"timestamp": timestamp, **values})
    if name == "task_states":
        meanings = MeaningsTable(
            target=table["event_code"], description=descriptions.EVENT_CODE_MEANINGS,
        )
        codes = {int(e["code"]): str(e["name"]) for e in session.receipt.get("event_codes", [])}
        for code, meaning in sorted(codes.items()):
            meanings.add_row(value=code, meaning=meaning)
        table.add_meanings_table(meanings)
    nwbfile.add_events_table(table)
