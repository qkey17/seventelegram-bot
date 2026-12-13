"""Run the public Stage 2 interface for a single regression trial."""

from dataclasses import asdict
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from converter.core import ConversionError, convert


if __name__ == "__main__":
    source, output = map(Path, sys.argv[1:3])
    try:
        result = convert(source, output.parent)
        result.path.replace(output)
        meta = asdict(result)
        del meta["path"]
        print(json.dumps({"conversion": meta, "work_ms": result.elapsed_ms}))
    except ConversionError as exc:
        print(json.dumps({"error": str(exc), "code": exc.code}))
