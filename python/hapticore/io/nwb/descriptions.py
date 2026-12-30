"""Descriptions of every NWB table and column the exporter writes.

The one place where the meaning of a raw column is written out (ADR-025). A
change to a writer that alters what a column means updates this file in the
same PR. A column's unit, where one applies, is part of its description,
because NWB's ``VectorData`` has no unit field.
"""

from __future__ import annotations

TIMESTAMP = (
    "Time of the event in seconds on the host's monotonic clock, counted from the "
    "session start (the monotonic reading of the session receipt's start clock pair)."
)

EVENTS_TABLES: dict[str, tuple[str, str]] = {
    "task_states": (
        "Every task state the controller entered, one row per entry. The timestamp is "
        "when the controller made the transition, on the host clock.",
        "state rows of events.tsv, written by the data logger from the controller's "
        "state-change events",
    ),
    "trial_events": (
        "Named events a task published during a trial, such as its outcome, one per row.",
        "event rows of events.tsv, written by the data logger",
    ),
    "teensy_commands": (
        "Every line the host wrote to the Teensy sync board, one per row. The timestamp "
        "is when the host wrote the line, not when the Teensy acted on it.",
        "teensy_commands.tsv, written by the sync process",
    ),
    "rewards": (
        "Reward pulses requested from the Teensy, one per row. The timestamp is when the "
        "host wrote the command.",
        "the R lines of teensy_commands.tsv",
    ),
    "display_flips": (
        "Display flips, one row per stimulus change. A flip that changed no stimulus has "
        "one row with empty action and stim_id. The timestamp is the flip time on the host clock.",
        "display.tsv, written by the data logger from the display process's flip reports",
    ),
    "audio_cues": (
        "Audio cues played to the subject, one per row. The timestamp is read in the main "
        "process right after the audio library accepted the cue (sd.play() returned), on "
        "the host clock.",
        "audio.tsv, written by the data logger",
    ),
    "parameter_changes": (
        "Changes to configured task parameters made during the session, applied at the "
        "start of a trial.",
        "params.tsv, written by the data logger",
    ),
    "notes": (
        "Experimenter notes typed during the session.",
        "notes.tsv, written by the session manager",
    ),
    "force_field_commands": (
        "Force-field commands the host sent to the haptic server, one per row, with the "
        "server's reply. The timestamp is read when the server's reply returns, so it is "
        "after the server swapped the field, if it accepted the command; it is not when "
        "the command was sent.",
        "fields.tsv, written by the data logger",
    ),
}

EVENT_CODE_MEANINGS = (
    "Name of the task state, or other event, that each numeric event code stands for, "
    "from the event_codes of the session receipt."
)

COLUMNS: dict[str, dict[str, str]] = {
    "task_states": {
        "state": "Name of the state that was entered.",
        "event_code": (
            "Event code the controller sent to the recording systems on entering the state "
            "(-1 when the row has none). See event_code_meanings."
        ),
        "trigger": "Name of the transition trigger that caused the state change.",
        "trial_number": "Number of the trial the state belongs to (-1 when none).",
    },
    "trial_events": {
        "event": "Name of the event.",
        "trial_number": "Number of the trial the event belongs to (-1 when none).",
        "data": "The event's payload, as JSON text (empty when there is none).",
    },
    "teensy_commands": {
        "sequence": (
            "Number of the TeensyCommand record, counted from 0 since the sync process "
            "started; a gap means dropped records."
        ),
        "command": "The line written to the Teensy, without its line ending.",
    },
    "rewards": {
        "duration": "Length of the reward pulse in seconds.",
        "sequence": "Sequence number of the write to the Teensy, as in teensy_commands.",
    },
    "display_flips": {
        "command_time": (
            "Time the display command was issued, in seconds on the host clock, counted "
            "from the session start."
        ),
        "sequence": "Sequence number of the display command.",
        "photodiode": "State of the photodiode patch for this flip (NaN when it was disabled).",
        "action": "What the flip did to the stimulus: show, hide, update, or clear.",
        "stim_id": "Identifier of the stimulus that changed (empty for a clear).",
    },
    "audio_cues": {"cue": "Name of the audio cue."},
    "parameter_changes": {
        "trial_number": "Number of the trial at whose start the change took effect (-1 when none).",
        "param": "Name of the task parameter.",
        "old_value": "Value before the change, as JSON text.",
        "new_value": "Value after the change, as JSON text.",
    },
    "notes": {
        "annotation": "Text of the note.",
        "time_utc": "Wall-clock time the note was written, as an ISO 8601 UTC string.",
        "trial_number": "Number of the trial being run when the note was written (-1 when none).",
        "segment": "Label of the segment that was recording (empty when none was).",
    },
    "force_field_commands": {
        "trial_number": "Number of the trial the command belongs to (-1 when none).",
        "field_type": "Type of the force field that was commanded, such as channel or composite.",
        "success": "Whether the haptic server accepted the command.",
        "no_reply": "Whether the server did not reply in time.",
        "error": "The server's error message (empty on success).",
        "spec": "The full force-field specification that was sent, as JSON text.",
    },
}

TRIAL_START_TIME = (
    "Start of the trial: its trial_begin transition, in host seconds from the session "
    "start (the segment's start when the trial began before the segment)."
)
TRIAL_STOP_TIME = (
    "End of the trial: its trial_end or _force_abort transition, in host seconds from "
    "the session start (the segment's stop when the trial did not end within the segment)."
)
EPOCH_START_TIME = (
    "Start of the segment, from its receipt's start clock, in host seconds from the "
    "session start."
)
EPOCH_STOP_TIME = (
    "End of the segment, from its receipt's stop clock (its latest row when the segment "
    "is incomplete), in host seconds from the session start."
)

TRIALS_COLUMNS: dict[str, str] = {
    "trial_number": "Trial number, counted over the whole session.",
    "block_number": "Number of the block the trial belongs to.",
    "outcome": "How the trial ended, as the task named it.",
    "truncated": (
        "True when the trial began before or ended after its recording segment, so its "
        "start or stop time is the segment's."
    ),
}
CONDITION_COLUMN = "Value of the trial condition '{key}'; NaN or empty when the trial lacks it."
PARAM_COLUMN_GENERIC = (
    "Value of task parameter '{name}' on this trial; NaN or empty when the trial lacks it."
)
PARAM_COLUMN_SPEC = (
    "Task parameter '{name}': {description}. Unit: {unit}. NaN or empty when the trial "
    "lacks it."
)
EXTRA_COLUMN = "Extra data '{key}' the task recorded for the trial; NaN or empty when absent."

EPOCHS_DESCRIPTION = "Recording segments: the spans during which behavior was recorded."
EPOCHS_COLUMNS: dict[str, str] = {
    "label": "Label of the segment, such as seg-001.",
    "complete": "Whether the segment was stopped cleanly and its receipt finished.",
    "data_logger_complete": (
        "Whether the data logger was still alive when the segment stopped "
        "(false also when data logging was off or the receipt is unfinished)."
    ),
    "trellis_file_name_base": (
        "File name base given to Trellis for this segment (empty when there is no Ripple)."
    ),
}

TRIALS_DESCRIPTION = "Trials that logged an outcome, one per row of trials.tsv."

# ---------------------------------------------------------------- haptic stream

HAND_POSITION_DESCRIPTION = (
    "Position of the haptic device's handle (the hand), columns x, y, z, in meters. One "
    "sample per HapticState the server published, stamped by the server and counted in "
    "host seconds from the session start; segments are joined end to end."
)
HAND_REFERENCE_FRAME = (
    "Lab frame, as the haptic server publishes it: +X rightward, +Y upward, +Z toward the "
    "operator, with the origin where the device puts it."
)
_LAB_AXES = (
    "+X rightward, +Y upward, +Z toward the operator (lab frame, as the server publishes it)"
)
HAND_VELOCITY_DESCRIPTION = (
    f"Velocity of the haptic device's handle, columns x, y, z, in m/s, with axes {_LAB_AXES}."
)
COMMANDED_FORCE_DESCRIPTION = (
    "Force the active force field commanded, columns x, y, z, in newtons, before the "
    f"device's gravity compensation, with axes {_LAB_AXES}. It is not the force the device "
    "applied."
)
HAPTIC_SEQUENCE_DESCRIPTION = (
    "Sequence number of each haptic state sample, counted by the server; a gap means "
    "dropped samples."
)
BEHAVIOR_MODULE_DESCRIPTION = "Behavioral data: the hand's kinematics and the commanded force."
HAPTIC_FIELDS_MODULE_DESCRIPTION = (
    "State of the force fields on the haptic server, one container per field type, one "
    "series per state variable. Each type's series share one timestamps dataset covering "
    "the samples where that type was active."
)

ACTIVE_FIELDS_DESCRIPTION = (
    "Periods during which one force-field command governed the haptic server, one per "
    "row. A period starts at its first haptic sample and stops at the next period's first "
    "sample, or at its segment's last sample. A run of samples that no command governs (a "
    "field set before recording) gets one row per active field, with an empty spec."
)
ACTIVE_FIELDS_COLUMNS: dict[str, str] = {
    "field_type": (
        "Type of the force field of the governing command, such as composite; the active "
        "field's name when no command governs the period."
    ),
    "spec": (
        "The governing command's full force-field specification, as JSON text; empty when "
        "no command governs the period."
    ),
}
ACTIVE_FIELDS_START_TIME = (
    "First haptic sample governed by the command, in host seconds from the session start."
)
ACTIVE_FIELDS_STOP_TIME = (
    "First sample of the next period, or the segment's last sample, in host seconds from "
    "the session start."
)

UNKNOWN_UNIT = "unknown"
NO_UNIT = "n.a."
GENERIC_VARIABLE_DESCRIPTION = (
    "State variable '{variable}' of the '{field_type}' force field, as the haptic server "
    "published it. Its meaning and unit are not recorded in descriptions.py."
)

# Force-field state variables by field type: variable -> (unit, description). Variables are
# the keys of the C++ ``pack_state()``, nested keys joined with underscores. A type with an
# empty entry has no state; a type without an entry (composite, physics) fits any keys.
FIELD_VARIABLES: dict[str, dict[str, tuple[str, str]]] = {
    "null": {},
    "channel": {},
    "constant": {},
    "spring_damper": {},
    "cart_pendulum": {
        "phi": ("rad", "Pendulum angle, 0 when it hangs straight down."),
        "phi_dot": ("rad/s", "Angular velocity of the pendulum."),
        "cup_x": ("m", "Position of the simulated cup (cart) along X."),
        "ball_x": ("m", "Position of the ball along X."),
        "ball_y": ("m", "Height of the ball above its lowest point."),
        "coupling_stretch": (
            "m", "How far the device leads the simulated cup along X (device minus cup).",
        ),
        "spilled": (NO_UNIT, "1 once the ball has spilled out of the cup, else 0."),
    },
    "workspace_limit": {
        "in_bounds": (NO_UNIT, "1 while the hand is inside the workspace limits, else 0."),
    },
}
