"""Tests for the haptic part of the NWB export, on synthetic sessions.

Streams are written the way the server packs them (see ``test_io_haptic.py``).
"""

from __future__ import annotations

import datetime
import json
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import msgpack
import numpy as np
import pytest
from nwbinspector import Importance, inspect_nwbfile
from pynwb import NWBHDF5IO, NWBFile

from hapticore.data_format import DATA_FORMAT_VERSION, snapshot
from hapticore.io import export_nwb
from hapticore.io.nwb import MissingMetadataWarning, descriptions
from hapticore.io.nwb.haptic_export import HapticClockWarning, HapticExportWarning

SESSION_ID = "ses-20260101_001"
T0 = 100.0
CONFIG = {
    "experiment_name": "exp", "experimenter": ["Doe, Jane"], "description": "A test",
    "lab": {"institution": "Uni", "lab": "Lab"},
    "subject": {"subject_id": "m1", "species": "Macaca mulatta", "sex": "F",
                "date_of_birth": "2014-01-02"},
}
# The dict check flags every JSON-text column; IO.6 skips it too (ADR-025 §17).
EXCLUDED_CHECKS = ("check_table_values_for_dict",)

CHANNEL = {"type": "channel", "params": {"axes": [1, 2]}}
SPRING = {"type": "spring_damper", "params": {"stiffness": 100.0}}
CART = {"type": "cart_pendulum", "params": {"pendulum_length": 0.3}}
PREVIEW = {"type": "composite", "params": {"fields": [CHANNEL, SPRING]}}
CUP = {"type": "composite", "params": {"fields": [CHANNEL, CART]}}
LIMIT = {"type": "workspace_limit", "params": {}}
PHYSICS = {"type": "physics", "params": {}}


def cart_state(i: int, spilled: bool = False) -> dict[str, Any]:
    return {
        "phi": 0.1 * i, "phi_dot": 0.2, "spilled": spilled, "cup_x": 0.01 * i,
        "ball_x": 0.02, "ball_y": 0.03, "coupling_stretch": 0.001,
    }


def sample(t: float, seq: int, active: str, state: dict[str, Any]) -> dict[str, Any]:
    # A little jitter, as the server's timer has; perfectly regular timestamps make the
    # inspector ask for a rate instead.
    t += 1e-4 * ((seq * 7) % 11) / 11
    return {
        "timestamp": t, "sequence": seq, "position": [0.01 * seq, 0.0, -0.02],
        "velocity": [0.0, 0.1, 0.0], "force": [0.0, 0.5, 1.0],
        "active_field": active, "field_state": state,
    }


def preview(t: float, seq: int) -> dict[str, Any]:
    return sample(t, seq, "composite", {"children": [{}, {}]})


def cup(t: float, seq: int, spilled: bool = False) -> dict[str, Any]:
    return sample(t, seq, "composite", {"children": [{}, cart_state(seq, spilled)]})


def command(t: float, spec: dict[str, Any], success: bool = True) -> list[str]:
    return [str(t), "0", "1" if success else "0", "0", "", json.dumps(spec)]


def _tsv(path: Path, name: str, rows: list[list[str]]) -> None:
    header = snapshot(DATA_FORMAT_VERSION)["tsv_headers"][f"{name}.tsv"]
    path.write_text("\n".join(["\t".join(header)] + ["\t".join(r) for r in rows]) + "\n")


def _pair(t: float, t0: float = T0) -> dict[str, object]:
    moment = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC) + datetime.timedelta(seconds=t - t0)
    return {"monotonic_s": t, "utc": moment.isoformat()}


def make_session(
    root: Path,
    segments: list[tuple[str, float, float, list[dict[str, Any]] | bytes, list[list[str]]]],
    t0: float = T0,
) -> Path:
    """Segments are ``(label, start, stop, haptic samples, fields.tsv rows)``.

    The samples may be the raw bytes of a ``haptic.msgpack``. ``t0`` is the session's
    start on the monotonic clock.
    """
    d = root / SESSION_ID
    d.mkdir()
    _tsv(d / "notes.tsv", "notes", [])
    stop = max(s[2] for s in segments) + 1
    events = [{"code": 1, "kind": "state", "name": "iti"}]
    (d / "session_receipt.json").write_text(json.dumps({
        "data_format_version": DATA_FORMAT_VERSION, "complete": True, "session_id": SESSION_ID,
        "experiment_name": "exp", "clocks": {"start": _pair(t0, t0), "stop": _pair(stop, t0)},
        "event_codes": events, "config_snapshot": CONFIG, "param_specs": [],
    }))
    for label, start, seg_stop, samples, fields in segments:
        behavior = d / label / "behavior"
        behavior.mkdir(parents=True)
        for name in ("events", "trials", "params", "display", "audio", "teensy_commands"):
            _tsv(behavior / f"{SESSION_ID}_{label}_{name}.tsv", name, [])
        _tsv(behavior / f"{SESSION_ID}_{label}_fields.tsv", "fields", fields)
        (behavior / f"{SESSION_ID}_{label}_haptic.msgpack").write_bytes(
            samples if isinstance(samples, bytes) else b"".join(msgpack.packb(s) for s in samples),
        )
        (d / label / "segment_receipt.json").write_text(json.dumps({
            "data_format_version": DATA_FORMAT_VERSION, "label": label, "complete": True,
            "clocks": {"start": _pair(start, t0), "stop": _pair(seg_stop, t0)},
            "recording": {"trellis_file_name_base": None, "data_logger_complete": True},
            "event_codes": events, "param_specs": [], "config_snapshot": CONFIG,
        }))
    return d


@contextmanager
def exported(session: Path, out: Path) -> Iterator[NWBFile]:
    export_nwb(session, out)
    with NWBHDF5IO(str(out), "r") as io:
        yield io.read()


def quiet_export(session: Path, out: Path) -> Path:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return export_nwb(session, out)


def seg1_samples() -> list[dict[str, Any]]:
    # Preview from 101.0 to 102.99, a swap sample whose time precedes the new command
    # (103.0), then the cup field. The first preview sample precedes its command too.
    out = [preview(101.0 + 0.01 * i, i) for i in range(200)]
    out.append(cup(102.995, 200))
    out += [cup(103.0 + 0.01 * i, 201 + i) for i in range(100)]
    return out


def seg2_samples() -> list[dict[str, Any]]:
    # The cup field carries over from seg-001 with no new command; then a workspace limit.
    out = [cup(111.0 + 0.01 * i, 400 + i, spilled=i > 10) for i in range(50)]
    out += [
        sample(112.0 + 0.01 * i, 450 + i, "workspace_limit", {"in_bounds": i % 2 == 0})
        for i in range(50)
    ]
    return out


@pytest.fixture
def session_dir(tmp_path: Path) -> Path:
    return make_session(tmp_path, [
        ("seg-001", 100.5, 110.0, seg1_samples(),
         [command(101.005, PREVIEW), command(103.0, CUP)]),
        ("seg-002", 111.0, 120.0, seg2_samples(), [command(112.0, LIMIT)]),
    ])


@pytest.fixture
def nwb(session_dir: Path, tmp_path: Path) -> Iterator[NWBFile]:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        out = export_nwb(session_dir, tmp_path / "out.nwb")
    with NWBHDF5IO(str(out), "r") as io:
        yield io.read()


def test_hand_kinematics(nwb: NWBFile) -> None:
    behavior = nwb.processing["behavior"]
    position = behavior["Position"]["hand_position"]
    n = 200 + 1 + 100 + 100
    assert position.data.shape == (n, 3)
    assert position.unit == "meters"
    assert position.reference_frame == descriptions.HAND_REFERENCE_FRAME
    assert position.description == descriptions.HAND_POSITION_DESCRIPTION
    # Timestamps count from the session start; segments are joined end to end.
    times = position.timestamps[:]
    assert times[0] == pytest.approx(1.0, abs=1e-3)
    assert times[200] == pytest.approx(2.995, abs=1e-3)
    assert times[301] == pytest.approx(11.0, abs=1e-3)
    assert np.all(np.diff(times) > 0)
    assert position.data[5, 0] == pytest.approx(0.05, abs=1e-3)

    hand = behavior["hand"]
    assert set(hand.time_series) == {"hand_velocity", "commanded_force", "haptic_sequence"}
    assert hand["hand_velocity"].unit == "m/s"
    assert hand["commanded_force"].unit == "N"
    assert hand["haptic_sequence"].unit == "n.a."
    assert hand["haptic_sequence"].data[:3].tolist() == [0, 1, 2]
    assert hand["commanded_force"].data[0].tolist() == [0.0, 0.5, 1.0]
    # The three series link to hand_position's timestamps rather than storing their own.
    assert {s.name for s in position.timestamp_link} == set(hand.time_series)
    for series in hand.time_series.values():
        assert np.array_equal(series.timestamps[:], times)
    assert "+Y upward" in hand["hand_velocity"].description
    assert "+Z toward the operator" in hand["commanded_force"].description


def test_field_state_is_named_by_type(nwb: NWBFile) -> None:
    module = nwb.processing["haptic_fields"]
    assert set(module.data_interfaces) == {"cart_pendulum", "workspace_limit"}
    cart = module["cart_pendulum"]
    assert set(cart.time_series) == set(descriptions.FIELD_VARIABLES["cart_pendulum"])
    for variable, (unit, text) in descriptions.FIELD_VARIABLES["cart_pendulum"].items():
        series = cart[variable]
        assert series.description == text
        assert series.unit == unit
    # The swap sample (index 0) belongs to cart_pendulum, though its time precedes the
    # command; the preview samples before it have no state, so cart_pendulum starts at it.
    times = cart["phi"].timestamps[:]
    assert times[0] == pytest.approx(2.995, abs=1e-3)
    assert len(times) == 1 + 100 + 50
    assert cart["phi"].data[0] == pytest.approx(0.1 * 200)
    for series in cart.time_series.values():
        assert series.data.dtype in (np.float64, np.uint8)
    # One series owns the timestamps; the others link to them.
    owners = [s for s in cart.time_series.values() if s.timestamp_link]
    assert len(owners) == 1
    assert {s.name for s in owners[0].timestamp_link} == set(cart.time_series) - {owners[0].name}
    # seg-002 inherited the cup field from seg-001.
    assert times[-1] == pytest.approx(11.49, abs=1e-3)


def test_booleans_are_uint8(nwb: NWBFile) -> None:
    spilled = nwb.processing["haptic_fields"]["cart_pendulum"]["spilled"]
    assert spilled.data.dtype == np.uint8
    assert spilled.unit == "n.a."
    assert set(np.unique(spilled.data[:])) == {0, 1}
    in_bounds = nwb.processing["haptic_fields"]["workspace_limit"]["in_bounds"]
    assert in_bounds.data.dtype == np.uint8
    assert in_bounds.data[:4].tolist() == [1, 0, 1, 0]
    assert in_bounds.unit == "n.a."
    assert in_bounds.timestamps[0] == pytest.approx(12.0, abs=1e-3)


def test_active_fields_table(nwb: NWBFile) -> None:
    table = nwb.intervals["active_fields"]
    frame = table.to_dataframe()
    assert frame["field_type"].tolist() == [
        "composite", "composite", "composite", "workspace_limit",
    ]
    specs = [json.loads(s) for s in frame["spec"]]
    assert specs == [PREVIEW, CUP, CUP, LIMIT]
    # The swap sample is the cup period's first sample; the preview period stops there.
    assert frame["start_time"].tolist() == pytest.approx([1.0, 2.995, 11.0, 12.0], abs=1e-3)
    assert frame["stop_time"].tolist() == pytest.approx([2.995, 3.99, 12.0, 12.49], abs=1e-3)
    assert table["spec"].description == descriptions.ACTIVE_FIELDS_COLUMNS["spec"]


def test_storage_is_compressed_and_chunked(session_dir: Path, tmp_path: Path) -> None:
    import h5py  # type: ignore[import-untyped]

    out = quiet_export(session_dir, tmp_path / "s.nwb")
    with h5py.File(out, "r") as f:
        for path in (
            "processing/behavior/Position/hand_position/data",
            "processing/behavior/Position/hand_position/timestamps",
            "processing/haptic_fields/cart_pendulum/phi/data",
            "processing/haptic_fields/cart_pendulum/phi/timestamps",
        ):
            dataset = f[path]
            assert dataset.compression == "gzip", path
            assert dataset.compression_opts == 4, path
            assert dataset.chunks is not None, path
        assert f["processing/behavior/Position/hand_position/data"].dtype == np.float64
        # Linked series store no timestamps of their own.
        assert isinstance(
            f["processing/behavior/hand/hand_velocity"].get("timestamps", getlink=True),
            h5py.SoftLink | h5py.HardLink,
        )


def test_inspector_finds_nothing_serious(session_dir: Path, tmp_path: Path) -> None:
    out = quiet_export(session_dir, tmp_path / "i.nwb")
    serious = [
        m for m in inspect_nwbfile(nwbfile_path=str(out))
        if m.importance.value >= Importance.BEST_PRACTICE_VIOLATION.value
        and m.check_function_name not in EXCLUDED_CHECKS
    ]
    assert serious == []


def test_twin_children_are_indexed(tmp_path: Path) -> None:
    twin = {"type": "composite", "params": {"fields": [CART, CART]}}
    samples = [
        sample(101.0 + 0.01 * i, i, "composite",
               {"children": [cart_state(i), cart_state(i + 1)]})
        for i in range(10)
    ]
    session = make_session(tmp_path, [("seg-001", 100.5, 110.0, samples, [command(100.9, twin)])])
    with exported(session, tmp_path / "t.nwb") as nwb:
        assert set(nwb.processing["haptic_fields"].data_interfaces) == {
            "cart_pendulum_0", "cart_pendulum_1",
        }
        assert nwb.processing["haptic_fields"]["cart_pendulum_1"]["phi"].data[0] == (
            pytest.approx(0.1, abs=1e-3)
        )


def test_stateful_field_long_before_first_command_keeps_positional_names(
    tmp_path: Path,
) -> None:
    # The cup state fits the command, but comes seconds before it was logged: a field set
    # before recording, not a swap.
    samples = [cup(101.0 + 0.01 * i, i) for i in range(10)]
    session = make_session(
        tmp_path, [("seg-001", 100.5, 120.0, samples, [command(110.0, CUP)])],
    )
    out = tmp_path / "p.nwb"
    with pytest.warns(HapticExportWarning, match="positional") as record:
        export_nwb(session, out)
    assert sum("positional" in str(w.message) for w in record) == 1
    with NWBHDF5IO(str(out), "r") as io:
        nwb = io.read()
        assert set(nwb.processing["haptic_fields"].data_interfaces) == {"composite"}
        assert "children.1.phi" in nwb.processing["haptic_fields"]["composite"].time_series
        frame = nwb.intervals["active_fields"].to_dataframe()
        assert frame["field_type"].tolist() == ["composite"]
        assert frame["spec"].tolist() == [""]


def test_stateful_field_before_any_command_has_an_ungoverned_row(tmp_path: Path) -> None:
    samples = [cup(101.0 + 0.01 * i, i) for i in range(10)]
    samples += [
        sample(102.0 + 0.01 * i, 10 + i, "workspace_limit", {"in_bounds": True})
        for i in range(10)
    ]
    session = make_session(tmp_path, [("seg-001", 100.5, 110.0, samples, [])])
    out = tmp_path / "p.nwb"
    with pytest.warns(HapticExportWarning, match="positional"):
        export_nwb(session, out)
    with NWBHDF5IO(str(out), "r") as io:
        frame = io.read().intervals["active_fields"].to_dataframe()
        assert frame["field_type"].tolist() == ["composite", "workspace_limit"]
        assert frame["spec"].tolist() == ["", ""]
        assert frame["start_time"].tolist() == pytest.approx([1.0, 2.0], abs=1e-3)
        assert frame["stop_time"].tolist() == pytest.approx([2.0, 2.09], abs=1e-3)


def test_swap_sample_before_the_first_command_is_governed_by_it(tmp_path: Path) -> None:
    # Five cup samples precede the command's log time, by less than the command timeout.
    samples = [cup(101.0 + 0.01 * i, i) for i in range(10)]
    session = make_session(
        tmp_path, [("seg-001", 100.5, 110.0, samples, [command(101.05, CUP)])],
    )
    out = tmp_path / "s.nwb"
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        export_nwb(session, out)
    with NWBHDF5IO(str(out), "r") as io:
        nwb = io.read()
        assert set(nwb.processing["haptic_fields"].data_interfaces) == {"cart_pendulum"}
        assert len(nwb.processing["haptic_fields"]["cart_pendulum"]["phi"].data) == 10
        frame = nwb.intervals["active_fields"].to_dataframe()
        assert [json.loads(x) for x in frame["spec"]] == [CUP]


def test_command_timeout_comes_from_the_config_snapshot(tmp_path: Path) -> None:
    # 0.5 s is within the default timeout, but not within a 100 ms one.
    samples = [cup(101.0 + 0.01 * i, i) for i in range(10)]
    session = make_session(
        tmp_path, [("seg-001", 100.5, 110.0, samples, [command(101.5, CUP)])],
    )
    receipt = session / "session_receipt.json"
    data = json.loads(receipt.read_text())
    data["config_snapshot"] = {**CONFIG, "haptic": {"dhd": {"command_timeout_ms": 100}}}
    receipt.write_text(json.dumps(data))
    with pytest.warns(HapticExportWarning, match="positional"):
        export_nwb(session, tmp_path / "t.nwb")


def test_non_numeric_field_state_warns_once(tmp_path: Path) -> None:
    samples = [
        sample(101.0 + 0.01 * i, i, "workspace_limit", {"in_bounds": True, "mode": "soft"})
        for i in range(5)
    ]
    session = make_session(tmp_path, [("seg-001", 100.5, 110.0, samples, [command(100.9, LIMIT)])])
    with pytest.warns(HapticExportWarning, match="mode") as record:
        export_nwb(session, tmp_path / "n.nwb")
    assert sum("neither numbers" in str(w.message) for w in record) == 1


def test_physics_field_is_skipped_with_one_warning(tmp_path: Path) -> None:
    body = {"position": [0.1, 0.2], "angle": 0.3, "linear_velocity": [0.0, 0.1]}
    samples = [
        sample(101.0 + 0.01 * i, i, "physics", {"bodies": {"ball": body}}) for i in range(10)
    ]
    session = make_session(
        tmp_path, [("seg-001", 100.5, 110.0, samples, [command(100.9, PHYSICS)])],
    )
    out = tmp_path / "ph.nwb"
    with pytest.warns(HapticExportWarning, match="Physics") as record:
        export_nwb(session, out)
    assert sum("Physics" in str(w.message) for w in record) == 1
    with NWBHDF5IO(str(out), "r") as io:
        nwb = io.read()
        assert "haptic_fields" not in nwb.processing
        assert "hand_position" in nwb.processing["behavior"]["Position"].spatial_series
        assert nwb.intervals["active_fields"]["field_type"][:].tolist() == ["physics"]


def test_clock_mismatch_warns_once_per_segment(tmp_path: Path) -> None:
    late = [preview(101.0 + 3600.0 + 0.01 * i, i) for i in range(10)]
    fine = [preview(111.0 + 0.01 * i, 100 + i) for i in range(10)]
    session = make_session(tmp_path, [
        ("seg-001", 100.5, 110.0, late, [command(100.9, PREVIEW)]),
        ("seg-002", 111.0, 120.0, fine, []),
    ])
    with pytest.warns(HapticClockWarning) as record:
        export_nwb(session, tmp_path / "c.nwb")
    clock = [w for w in record if issubclass(w.category, HapticClockWarning)]
    assert len(clock) == 1
    assert "seg-001" in str(clock[0].message)


def test_unknown_variable_warns_and_is_marked(tmp_path: Path) -> None:
    samples = [sample(101.0 + 0.01 * i, i, "workspace_limit", {"in_bounds": True, "margin": 0.1})
               for i in range(5)]
    session = make_session(tmp_path, [("seg-001", 100.5, 110.0, samples, [command(100.9, LIMIT)])])
    out = tmp_path / "u.nwb"
    with pytest.warns(HapticExportWarning, match="margin"):
        export_nwb(session, out)
    with NWBHDF5IO(str(out), "r") as io:
        series = io.read().processing["haptic_fields"]["workspace_limit"]["margin"]
        assert series.unit == "unknown"


def test_failed_commands_do_not_govern(tmp_path: Path) -> None:
    samples = [cup(101.0 + 0.01 * i, i) for i in range(10)]
    session = make_session(tmp_path, [
        ("seg-001", 100.5, 110.0, samples, [command(100.9, CUP), command(101.02, LIMIT, False)]),
    ])
    with exported(session, tmp_path / "f.nwb") as nwb:
        assert nwb.intervals["active_fields"]["field_type"][:].tolist() == ["composite"]
        assert "cart_pendulum" in nwb.processing["haptic_fields"].data_interfaces


def test_empty_stream_adds_nothing(tmp_path: Path) -> None:
    session = make_session(tmp_path, [("seg-001", 100.5, 110.0, [], [])])
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", MissingMetadataWarning)
        with exported(session, tmp_path / "e.nwb") as nwb:
            assert "behavior" not in nwb.processing
            assert "active_fields" not in nwb.intervals
