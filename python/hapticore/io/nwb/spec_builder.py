"""Generate the ``ndx-hapticore`` extension spec.

Run as ``python -m hapticore.io.nwb.spec_builder [OUTPUT_DIR]`` (the pixi task
``generate-ndx-hapticore`` does). The generated YAML in ``spec/`` is committed,
and a test checks that it matches what this module produces now.
"""

from __future__ import annotations

import sys
from pathlib import Path

from pynwb.spec import (
    NWBAttributeSpec,
    NWBDatasetSpec,
    NWBGroupSpec,
    NWBNamespaceBuilder,
)

NAMESPACE = "ndx-hapticore"
VERSION = "0.1.0"
SPEC_DIR = Path(__file__).parent / "spec"
NAMESPACE_FILE = f"{NAMESPACE}.namespace.yaml"
EXTENSIONS_FILE = f"{NAMESPACE}.extensions.yaml"


def build(output_dir: str | Path = SPEC_DIR) -> None:
    """Write the namespace and extensions YAML into ``output_dir``."""
    from pynwb.spec import export_spec

    builder = NWBNamespaceBuilder(
        doc="Hapticore session metadata: receipts and the software that wrote them",
        name=NAMESPACE,
        version=VERSION,
        author="Hapticore developers",
        contact="https://github.com/raeedcho/hapticore",
    )
    builder.include_namespace("core")

    hapticore_metadata = NWBGroupSpec(
        neurodata_type_def="HapticoreMetadata",
        neurodata_type_inc="LabMetaData",
        name="hapticore",
        doc=(
            "The receipts Hapticore wrote with a session, as JSON text, with the "
            "versions of the data format and of the exporter."
        ),
        attributes=[
            NWBAttributeSpec(
                name="data_format_version",
                doc="Version of the on-disk session format that was exported.",
                dtype="int",
            ),
            NWBAttributeSpec(
                name="exporter_version",
                doc="Version of Hapticore that wrote this file.",
                dtype="text",
            ),
            NWBAttributeSpec(
                name="exporter_commit",
                doc="Git commit of the exporter; empty when it was unavailable.",
                dtype="text",
            ),
        ],
        datasets=[
            NWBDatasetSpec(
                name="session_receipt",
                doc="The session receipt (session_receipt.json), as JSON text.",
                dtype="text",
            ),
            NWBDatasetSpec(
                name="segment_receipts",
                doc="The segment receipts (segment_receipt.json), as JSON text, one per "
                    "segment, in segment order.",
                dtype="text",
                shape=(None,),
                dims=("segment",),
            ),
        ],
    )

    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    export_spec(builder, [hapticore_metadata], str(out))


def main() -> None:
    build(sys.argv[1] if len(sys.argv) > 1 else SPEC_DIR)


if __name__ == "__main__":
    main()
