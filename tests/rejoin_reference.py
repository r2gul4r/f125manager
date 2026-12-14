"""Reproduce the shadow's control price with the archived pre-change Rust core."""

import argparse
import json
import sys
from hashlib import sha256
from pathlib import Path

LIB = Path(__file__).resolve().parents[1] / "data/recordings"


def verify(folder, control):
    package = (control / "frozen-code/f125manager").resolve()
    lock = json.loads((control / "frozen.json").read_bytes())
    sys.path.insert(0, str(package))
    import f125_core
    import strategy_validation

    if (
        not Path(f125_core.__file__).is_relative_to(package)
        or strategy_validation.model_id() != lock["model"]
    ):
        raise ValueError("Archived model identity mismatch")
    files = sorted(folder.glob("[0-9]*-*.json"))
    report = json.loads((folder / "rejoin/summary.json").read_bytes())
    if len(files) != report["files"] or report["base"] != lock["model"]:
        raise ValueError("Inconsistent baseline")
    count = recordings = 0
    for path in files:
        run = json.loads(path.read_bytes())
        quotes = run["rejoinShadow"]
        if not quotes:
            continue
        src = LIB / path.stem
        if sha256((src / "manifest.json").read_bytes()).hexdigest() != run["manifest"]:
            raise ValueError("Input changed: " + path.stem)
        reader = f125_core.Replay.for_validation(src)
        recordings += 1
        for p in quotes:
            raw = reader.advance(p["t"])
            if (
                p["base"] != raw.get("boxNowPosition")
                or p["tick"] != raw.get("timingFrame")
                or p["epoch"] != raw.get("epoch")
                or p["safety"] != raw.get("safety")
                or str(raw["uid"]) != run["uid"]
                or p["slot"] != raw.get("player")
            ):
                raise ValueError(f"Unpaired control at {path.stem} {p['t']}ms")
            count += 1
    if not count or count != report["totalQuotes"]:
        raise ValueError("Incomplete shadow coverage")
    result = {
        "model": lock["model"],
        "core": f125_core.__version__,
        "files": len(files),
        "recordingsWithQuotes": recordings,
        "identicalQuotes": count,
    }
    (folder / "rejoin/reference.json").write_text(
        json.dumps(result, indent=2), encoding="utf8"
    )
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trial", type=Path)
    parser.add_argument("archive", type=Path)
    args = parser.parse_args()
    print(verify(args.trial, args.archive))
