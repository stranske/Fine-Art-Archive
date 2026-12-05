#!/usr/bin/env python3
"""Cut a new display aspect from a sidecar's recorded parent and crop_region.

Example (synthetic layout under /tmp/fixture):

    python3 scripts/cut_parent_derivative.py \\
        --sidecar /tmp/fixture/works/demo/meta.json \\
        --parent /tmp/fixture/Photos/parent.png \\
        --aspect 9:16 \\
        --output /tmp/fixture/out/portrait.jpeg

The sidecar is validated through ``fine_art_archive.sidecar``. Parent,
master, and sidecar bytes are never modified; only ``--output`` is written.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "src"))

from fine_art_archive import sidecar  # noqa: E402
from fine_art_archive.lineage.parent_derivative import (  # noqa: E402
    ParentDerivativeError,
    cut_from_sidecar,
    parse_aspect,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sidecar", type=Path, required=True, help="meta.json path")
    parser.add_argument(
        "--dropbox-root",
        type=Path,
        default=None,
        help="Dropbox account root when resolving source_image.path",
    )
    parser.add_argument(
        "--parent",
        type=Path,
        default=None,
        help="Explicit parent image (overrides source_image.path resolution)",
    )
    parser.add_argument(
        "--aspect",
        required=True,
        help="Target display aspect: 16:9, 9:16, or a width/height ratio",
    )
    parser.add_argument("--output", type=Path, required=True, help="Derivative output path")
    args = parser.parse_args(argv)

    import jsonschema
    from PIL import Image

    try:
        meta = sidecar.load_validated(args.sidecar)
        aspect = parse_aspect(args.aspect)
        box = cut_from_sidecar(
            meta,
            aspect=aspect,
            output_path=args.output,
            dropbox_root=args.dropbox_root,
            parent_override=args.parent,
        )
    except (
        ParentDerivativeError,
        sidecar.SchemaNotFound,
        OSError,
        Image.DecompressionBombError,
    ) as exc:
        message = str(exc)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        message = f"invalid sidecar JSON: {exc}"
    except jsonschema.ValidationError as exc:
        message = f"sidecar failed schema validation: {exc.message}"
    else:
        print(f"wrote {args.output} (parent crop {box[0]},{box[1]},{box[2]},{box[3]})")
        return 0

    detail = "".join(char if char.isprintable() else " " for char in message[:240])
    print(f"error: {detail}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
