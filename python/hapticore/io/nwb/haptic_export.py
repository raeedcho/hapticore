"""Hand kinematics and force-field state for the NWB export (ADR-025, fourth layer).

``read_haptic`` names field state by position (``field_state.children.1.phi``). Here each
sample is matched to the force-field command that governed it, using ``fields.tsv``, and
named by field type (``cart_pendulum/phi``).
"""

from __future__ import annotations

import json
import re
import warnings
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import numpy.typing as npt
from hdmf.backends.hdf5.h5_utils import H5DataIO
from pynwb import NWBFile, TimeSeries
from pynwb.behavior import BehavioralTimeSeries, Position, SpatialSeries
from pynwb.epoch import TimeIntervals

from hapticore.io.nwb import descriptions
from hapticore.io.session import Segment

_PREFIX = "field_state."
_CHILD = re.compile(r"children\.(\d+)\.(.+)")
_CHUNK = 2**16
_CLOCK_TOLERANCE_S = 1.0
_PHYSICS = "physics"

FloatArray = npt.NDArray[np.float64]


class HapticExportWarning(UserWarning):
    """Haptic data was exported with less meaning than usual (unnamed state, skipped field)."""


class HapticClockWarning(UserWarning):
    """A segment's haptic timestamps lie outside its receipt's span: a clock mismatch."""


@dataclass
class SegmentTimes:
    """A segment's span on the session timeline; ``stop`` is ``None`` without a stop clock."""

    start: float
    stop: float | None


@dataclass
class _Command:
    time: float
    spec: dict[str, Any]
    key: str


@dataclass
class _Series:
    unit: str
    description: str
    is_bool: bool = True
    chunks: dict[int, FloatArray] = field(default_factory=dict)


@dataclass
class _Container:
    # Keyed by segment index, so a series' chunks line up with them.
    times: dict[int, FloatArray] = field(default_factory=dict)
    series: dict[str, _Series] = field(default_factory=dict)


@dataclass
class _Period:
    start: float
    stop: float
    field_type: str
    spec: dict[str, Any] | None  # None when no command governs the period


class _Names:
    """Maps a field-state column to ``(container, variable, field_type)`` under one spec."""

    def __init__(self, spec: dict[str, Any]) -> None:
        self.spec = spec
        self.type = str(spec.get("type", ""))
        self.children: list[str] = []
        if self.type == "composite":
            entries = (spec.get("params") or {}).get("fields") or []
            self.children = [str(e.get("type", "")) for e in entries if isinstance(e, dict)]
            self.containers = []
            for i, kind in enumerate(self.children):
                if self.children.count(kind) > 1:
                    self.containers.append(f"{kind}_{self.children[:i].count(kind)}")
                else:
                    self.containers.append(kind)

    def name(self, column: str) -> tuple[str, str, str] | None:
        """The names of ``column``, or ``None`` when it does not belong to this spec."""
        rest = column[len(_PREFIX):]
        if self.type != "composite":
            return self.type, rest.replace(".", "_"), self.type
        match = _CHILD.fullmatch(rest)
        if match is None or int(match.group(1)) >= len(self.children):
            return None
        i = int(match.group(1))
        return self.containers[i], match.group(2).replace(".", "_"), self.children[i]

    def fits(self, active_field: str, columns: Sequence[str]) -> bool:
        """Whether a sample with this ``active_field`` and these state columns fits the spec."""
        if active_field != self.type:
            return False
        if self.type != "composite":
            return True
        for column in columns:
            named = self.name(column)
            if named is None:
                return False
            known = descriptions.FIELD_VARIABLES.get(named[2])
            if known is not None and named[1] not in known:
                return False
        return True


def _stamp(array: npt.NDArray[Any]) -> H5DataIO:
    chunk = (min(max(len(array), 1), _CHUNK), *array.shape[1:])
    return H5DataIO(array, compression="gzip", compression_opts=4, chunks=chunk)


class HapticExporter:
    """Collects every segment's haptic stream, then writes it into an ``NWBFile``."""

    def __init__(
        self, t0: float, commands: list[tuple[float, dict[str, Any]]],
        command_timeout_s: float,
    ) -> None:
        self.t0 = t0
        # A successful command's reply arrives within this long, and the server swaps the
        # field before it replies, so a swap sample precedes its logged command by at most it.
        self.command_timeout_s = command_timeout_s
        ordered = sorted(commands, key=lambda item: item[0])
        self.commands = [
            _Command(t, spec, json.dumps(spec, sort_keys=True)) for t, spec in ordered
        ]
        self.command_times = np.array([c.time for c in self.commands], dtype=np.float64)
        self._names: dict[str, _Names] = {}
        self.hand: dict[str, list[FloatArray]] = {
            k: [] for k in ("t", "position", "velocity", "force", "sequence")
        }
        self.containers: dict[str, _Container] = {}
        self.periods: list[_Period] = []
        self._segments = 0
        self._warned_unnamed = False
        self._warned_physics = False
        self._warned_skipped = False
        self._warned_variables: set[tuple[str, str]] = set()

    # ------------------------------------------------------------ collecting

    def add_segment(self, segment: Segment, span: SegmentTimes) -> None:
        frame = segment.haptic
        # The frame can be large and is not needed again.
        segment.__dict__.pop("haptic", None)
        index = self._segments
        self._segments += 1
        if len(frame) == 0:
            return
        times = frame["timestamp"].to_numpy(dtype=np.float64) - self.t0
        self._check_clock(segment, span, times)
        self.hand["t"].append(times)
        self.hand["sequence"].append(frame["sequence"].to_numpy(dtype=np.int64))
        for name in ("position", "velocity", "force"):
            self.hand[name].append(
                frame[[f"{name}_{axis}" for axis in "xyz"]].to_numpy(dtype=np.float64),
            )

        columns = [
            c for c in frame.columns
            if c.startswith(_PREFIX) and str(frame[c].dtype) in ("boolean", "float64")
        ]
        self._warn_skipped([
            c for c in frame.columns
            if c.startswith(_PREFIX) and frame[c].dtype == object and frame[c].notna().any()
        ])
        active = frame["active_field"].astype(str).to_numpy()
        governing = self._govern(frame, columns, active, times)
        self._collect_periods(times, active, governing)
        self._collect_state(index, frame, columns, active, times, governing)

    def _check_clock(self, segment: Segment, span: SegmentTimes, times: FloatArray) -> None:
        late = span.stop is not None and bool(np.any(times > span.stop + _CLOCK_TOLERANCE_S))
        early = bool(np.any(times < span.start - _CLOCK_TOLERANCE_S))
        if late or early:
            warnings.warn(
                f"Segment {segment.label!r}: haptic timestamps fall more than "
                f"{_CLOCK_TOLERANCE_S:g} s outside the segment's receipt span "
                f"({span.start:.3f} to {span.stop if span.stop is not None else 'open'} s); "
                "the server's clock may not match the host's",
                HapticClockWarning, stacklevel=4,
            )

    def _warn_skipped(self, skipped: list[str]) -> None:
        if skipped and not self._warned_skipped:
            self._warned_skipped = True
            warnings.warn(
                f"Field-state columns that are neither numbers nor booleans are not exported "
                f"(first seen: {skipped[0]!r}); the raw haptic.msgpack keeps them",
                HapticExportWarning, stacklevel=4,
            )

    def _spec_names(self, command: _Command) -> _Names:
        if command.key not in self._names:
            self._names[command.key] = _Names(command.spec)
        return self._names[command.key]

    def _govern(
        self, frame: Any, columns: list[str], active: npt.NDArray[Any], times: FloatArray,
    ) -> npt.NDArray[np.intp]:
        """The index of the command governing each sample (-1 for none); see the issue's #7."""
        n = len(times)
        if not self.commands:
            return np.full(n, -1, dtype=np.intp)
        present = (
            frame[columns].notna().to_numpy(dtype=np.bool_) if columns
            else np.zeros((n, 0), dtype=np.bool_)
        )
        codes, kinds = _factorize(active)
        key = np.ascontiguousarray(np.hstack([
            np.packbits(present, axis=1), codes.astype("<i4").view(np.uint8).reshape(n, 4),
        ]))
        _, first, signature = np.unique(
            key.view(np.dtype((np.void, key.shape[1]))).ravel(),
            return_index=True, return_inverse=True,
        )
        signature = signature.ravel()
        fit = np.zeros((len(first), len(self.commands)), dtype=np.bool_)
        by_key: dict[str, list[int]] = {}
        for i, command in enumerate(self.commands):
            by_key.setdefault(command.key, []).append(i)
        for s, row in enumerate(first):
            present_columns = [c for c, p in zip(columns, present[row], strict=True) if p]
            for indices in by_key.values():
                names = self._spec_names(self.commands[indices[0]])
                fit[s, indices] = names.fits(kinds[codes[row]], present_columns)

        candidate = np.searchsorted(self.command_times, times, side="right") - 1
        n_commands = len(self.commands)
        has = candidate >= 0
        fits_now = np.zeros(n, dtype=np.bool_)
        fits_now[has] = fit[signature[has], candidate[has]]
        following = candidate + 1
        # The next command may claim a sample only when it was logged within the command
        # timeout after it; an earlier sample that fits (a stateful field set before
        # recording) stays ungoverned.
        in_time = np.zeros(n, dtype=np.bool_)
        exists = following < n_commands
        in_time[exists] = (
            self.command_times[following[exists]] - times[exists] <= self.command_timeout_s
        )
        can_follow = ~fits_now & exists & in_time
        fits_next = np.zeros(n, dtype=np.bool_)
        fits_next[can_follow] = fit[signature[can_follow], following[can_follow]]
        result = np.full(n, -1, dtype=np.intp)
        result[fits_now] = candidate[fits_now]
        result[fits_next] = following[fits_next]
        return result

    def _collect_periods(
        self, times: FloatArray, active: npt.NDArray[Any], governing: npt.NDArray[np.intp],
    ) -> None:
        """One period per run of samples with the same governing command.

        Ungoverned samples are split by active field instead, as they have no command.
        """
        n = len(times)
        codes, kinds = _factorize(active)
        run = np.where(governing >= 0, governing, -1 - codes)
        starts = np.concatenate([[0], np.flatnonzero(np.diff(run)) + 1])
        for j, start in enumerate(starts):
            command = int(governing[start])
            stop = times[starts[j + 1]] if j + 1 < len(starts) else times[n - 1]
            spec: dict[str, Any] | None = None
            field_type = kinds[codes[start]]
            if command >= 0:
                spec = self.commands[command].spec
                field_type = str(spec.get("type", ""))
            self.periods.append(_Period(float(times[start]), float(stop), field_type, spec))

    def _collect_state(
        self, segment: int, frame: Any, columns: list[str], active: npt.NDArray[Any],
        times: FloatArray, governing: npt.NDArray[np.intp],
    ) -> None:
        groups: list[tuple[npt.NDArray[np.bool_], _Names | None, str]] = []
        for command in np.unique(governing):
            mask = governing == command
            if command >= 0:
                groups.append((mask, self._spec_names(self.commands[command]), ""))
            else:
                for kind in np.unique(active[mask]):
                    groups.append((mask & (active == kind), None, str(kind)))

        # (container, variable) -> [(rows, values)], with the variable's meta
        found: dict[tuple[str, str], list[tuple[npt.NDArray[np.intp], FloatArray]]] = {}
        meta: dict[tuple[str, str], tuple[str, bool, bool]] = {}
        unnamed = False
        for mask, names, kind in groups:
            for column in columns:
                rows = np.flatnonzero(mask & frame[column].notna().to_numpy(dtype=np.bool_))
                if len(rows) == 0:
                    continue
                if names is not None:
                    named = names.name(column)
                    if named is None:
                        continue
                    container, variable, kind_of = named
                    positional = False
                else:
                    container, variable = kind.replace(".", "_"), column[len(_PREFIX):]
                    kind_of, positional = kind, True
                if kind_of == _PHYSICS or container == _PHYSICS:
                    self._warn_physics()
                    continue
                unnamed = unnamed or positional
                key = (container, variable)
                is_bool = frame[column].dtype == "boolean"
                found.setdefault(key, []).append(
                    (rows, frame[column].to_numpy(dtype=np.float64, na_value=np.nan)[rows]),
                )
                old = meta.get(key)
                meta[key] = (kind_of, positional and (old is None or old[1]),
                             is_bool and (old is None or old[2]))
        if unnamed and not self._warned_unnamed:
            self._warned_unnamed = True
            warnings.warn(
                "Some haptic samples have field state but no force-field command governs "
                "them (a stateful field set before recording?); their state keeps its "
                "positional names under a container named for the active field",
                HapticExportWarning, stacklevel=4,
            )

        n = len(times)
        used: dict[str, npt.NDArray[np.bool_]] = {}
        for (container, _), parts in found.items():
            mask = used.setdefault(container, np.zeros(n, dtype=np.bool_))
            for rows, _values in parts:
                mask[rows] = True
        slot = {c: np.cumsum(m) - 1 for c, m in used.items()}
        for container, mask in used.items():
            self.containers.setdefault(container, _Container()).times[segment] = times[mask]
        for (container, variable), parts in found.items():
            kind_of, positional, is_bool = meta[(container, variable)]
            holder = self.containers[container]
            series = holder.series.get(variable)
            if series is None:
                unit, text = self._describe(kind_of, variable, positional)
                series = holder.series[variable] = _Series(unit, text)
            series.is_bool = series.is_bool and is_bool
            chunk = np.full(int(used[container].sum()), np.nan)
            for rows, values in parts:
                chunk[slot[container][rows]] = values
            series.chunks[segment] = chunk

    def _describe(self, kind: str, variable: str, positional: bool) -> tuple[str, str]:
        known = descriptions.FIELD_VARIABLES.get(kind, {}).get(variable)
        if known is not None:
            return known
        if not positional and (kind, variable) not in self._warned_variables:
            self._warned_variables.add((kind, variable))
            warnings.warn(
                f"No description for variable {variable!r} of force field {kind!r}; add it "
                "to FIELD_VARIABLES in hapticore/io/nwb/descriptions.py",
                HapticExportWarning, stacklevel=4,
            )
        return descriptions.UNKNOWN_UNIT, descriptions.GENERIC_VARIABLE_DESCRIPTION.format(
            variable=variable, field_type=kind,
        )

    def _warn_physics(self) -> None:
        if not self._warned_physics:
            self._warned_physics = True
            warnings.warn(
                "Physics field state is not exported (ADR-025 defers its convention); "
                "the raw haptic.msgpack keeps it",
                HapticExportWarning, stacklevel=5,
            )

    # ------------------------------------------------------------ writing

    def write(self, nwbfile: NWBFile) -> None:
        if self.hand["t"]:
            self._write_hand(nwbfile)
            self._write_fields(nwbfile)
        self._write_periods(nwbfile)

    def _write_hand(self, nwbfile: NWBFile) -> None:
        times = np.concatenate(self.hand["t"])
        position = SpatialSeries(
            name="hand_position", data=_stamp(np.concatenate(self.hand["position"])),
            timestamps=_stamp(times), unit="meters",
            reference_frame=descriptions.HAND_REFERENCE_FRAME,
            description=descriptions.HAND_POSITION_DESCRIPTION,
        )
        module = nwbfile.create_processing_module(
            "behavior", descriptions.BEHAVIOR_MODULE_DESCRIPTION,
        )
        module.add(Position(spatial_series=position))
        rest = BehavioralTimeSeries(name="hand")
        for name, data, unit, text in (
            ("hand_velocity", np.concatenate(self.hand["velocity"]), "m/s",
             descriptions.HAND_VELOCITY_DESCRIPTION),
            ("commanded_force", np.concatenate(self.hand["force"]), "N",
             descriptions.COMMANDED_FORCE_DESCRIPTION),
            ("haptic_sequence", np.concatenate(self.hand["sequence"]), descriptions.NO_UNIT,
             descriptions.HAPTIC_SEQUENCE_DESCRIPTION),
        ):
            rest.add_timeseries(TimeSeries(
                name=name, data=_stamp(data), timestamps=position, unit=unit, description=text,
            ))
        module.add(rest)

    def _write_fields(self, nwbfile: NWBFile) -> None:
        if not self.containers:
            return
        module = nwbfile.create_processing_module(
            "haptic_fields", descriptions.HAPTIC_FIELDS_MODULE_DESCRIPTION,
        )
        for name in sorted(self.containers):
            holder = self.containers[name]
            times = np.concatenate(list(holder.times.values()))
            container = BehavioralTimeSeries(name=name)
            first: TimeSeries | None = None
            for variable in sorted(holder.series):
                series = holder.series[variable]
                data = np.concatenate(self._aligned(holder, series))
                unit = series.unit
                if series.is_bool and not np.isnan(data).any():
                    data = data.astype(np.uint8)
                    unit = descriptions.NO_UNIT
                made = TimeSeries(
                    name=variable, data=_stamp(data),
                    timestamps=first if first is not None else _stamp(times),
                    unit=unit, description=series.description,
                )
                first = first or made
                container.add_timeseries(made)
            module.add(container)

    @staticmethod
    def _aligned(holder: _Container, series: _Series) -> list[FloatArray]:
        """The series' chunk for every chunk of the container's timestamps."""
        return [
            series.chunks.get(i, np.full(len(t), np.nan)) for i, t in holder.times.items()
        ]

    def _write_periods(self, nwbfile: NWBFile) -> None:
        if not self.periods:
            return
        table = TimeIntervals(
            name="active_fields", description=descriptions.ACTIVE_FIELDS_DESCRIPTION,
        )
        for name, text in descriptions.ACTIVE_FIELDS_COLUMNS.items():
            table.add_column(name=name, description=text)
        for period in self.periods:
            table.add_interval(
                start_time=period.start, stop_time=period.stop,
                field_type=period.field_type,
                spec="" if period.spec is None else json.dumps(period.spec, separators=(",", ":")),
            )
        table["start_time"].fields["description"] = descriptions.ACTIVE_FIELDS_START_TIME
        table["stop_time"].fields["description"] = descriptions.ACTIVE_FIELDS_STOP_TIME
        nwbfile.add_time_intervals(table)


def _factorize(values: npt.NDArray[Any]) -> tuple[npt.NDArray[np.int64], list[str]]:
    unique, codes = np.unique(values.astype(str), return_inverse=True)
    return codes.ravel().astype(np.int64), [str(k) for k in unique]
