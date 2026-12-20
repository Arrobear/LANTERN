"""Persist run settings and reject incompatible resume attempts."""

import json
import os


def save_config(root, settings):
    root.mkdir(parents=True, exist_ok=True)
    path = root / "run_config.json"
    previous = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    settings = {key: value for key, value in settings.items() if value is not None}
    for key in previous.keys() & settings.keys():
        if previous[key] != settings[key]:
            raise ValueError(f"run configuration changed: {key}; use a new --root")
    previous.update(settings)
    temporary = path.with_suffix(f".tmp.{os.getpid()}")
    temporary.write_text(json.dumps(previous, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)
