"""Exercise installed generators on a local module; model replies are fixtures."""

import argparse
import json
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from baselines import campaign


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", type=Path, required=True)
    args = parser.parse_args()
    runtime = args.runtime.resolve()
    with tempfile.TemporaryDirectory(prefix="rq1 generator spaces ") as temp:
        root = Path(temp)
        fixed = root / "fixed"
        fixed.mkdir()
        (fixed / "target.py").write_text("def value(x: int) -> int:\n    if x > 0:\n        return 1\n    return 0\n")
        target_env = runtime / "tools/target"
        modules = [("target.py", "target")]
        pynguin = campaign.generate_pynguin(runtime, fixed, target_env, modules, root / "pynguin", 3, root / "pynguin-logs")
        if pynguin["status"] != "done":
            raise AssertionError(json.dumps(pynguin, indent=2))
        with patch.object(campaign, "call_model", return_value="from target import value\ndef test_value():\n    assert value(1) == 1\n    assert value(0) == 0\n"):
            mutap = campaign.generate_mutap(fixed, target_env, modules, root / "mutap", 60, root / "mutap-logs")
        if mutap["status"] != "done":
            raise AssertionError(json.dumps(mutap, indent=2))
        original_run = campaign.run

        def fixture_run(command, *args, **kwargs):
            if command[1:3] == ["-m", "coverup"]:
                command = [command[0], str(Path(__file__).with_name("coverup_fixture.py")), *command[3:]]
            return original_run(command, *args, **kwargs)

        with patch.dict(campaign.os.environ, {"RQ1_COVERUP_MODEL": "responses/fixture"}):
            with patch.object(campaign, "run", side_effect=fixture_run):
                coverup = campaign.generate_coverup(runtime, fixed, target_env, modules, root / "coverup", 30, 1, root / "coverup-logs")
        if coverup["status"] != "done":
            for log in (root / "coverup-logs").glob("*.jsonl"):
                print(log.read_text()[-5000:])
            raise AssertionError(json.dumps(coverup, indent=2))
        print(json.dumps({"pynguin_test_files": pynguin["test_files"], "mutap_test_files": mutap["test_files"],
                          "coverup_test_files": coverup["test_files"], "model_source": "fixture",
                          "mutants_attempted": mutap["mutants_attempted"]}))


if __name__ == "__main__":
    main()
