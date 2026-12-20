import argparse
import importlib.util
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import report
from baselines import campaign, coverage
from lantern import campaign as lantern_campaign
from reproduce import safe_extract
from runtime_config import save_config

PACKAGE = Path(__file__).resolve().parents[1]


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def sample_run(root, project="custom_library", counts=None, missing_coverage=False):
    sample = project + "__1"
    write_json(root / "results/selection.json", [{"project": project, "bug_id": 1}])
    write_json(root / "results/environment" / (sample + ".json"), {"sample": sample, "status": "eligible"})
    write_json(root / "results/custom_method" / (sample + ".json"),
               {"sample": sample, "case_totals": counts or {"tp": 2, "fn": 0, "fp": 1, "tn": 1}})
    if not missing_coverage:
        write_json(root / "results/coverage/custom_method" / (sample + ".json"),
                   {"sample": sample, "status": "done", "totals": {
                       "covered_lines": 9, "missing_lines": 1, "covered_branches": 1, "missing_branches": 1}})


class PortableTests(unittest.TestCase):
    def test_resume_rejects_model_change(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            save_config(root, {"model": "one"})
            save_config(root, {"model": "one"})
            with self.assertRaises(ValueError):
                save_config(root, {"model": "two"})
            self.assertEqual(json.loads((root / "run_config.json").read_text()), {"model": "one"})

    def test_cli_help_from_other_directory(self):
        with tempfile.TemporaryDirectory(prefix="rq1 path with spaces ") as temp:
            for command in ("setup", "campaign", "coverage", "report", "reproduce", "lantern", "lantern-coverage"):
                with self.subTest(command=command):
                    result = subprocess.run([sys.executable, str(PACKAGE / "rq1.py"), command, "--help"],
                                            cwd=temp, capture_output=True, text=True)
                    self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(list(Path(temp).iterdir()), [])

    def test_four_states_preserved(self):
        for fixed in (0, 1):
            for buggy in (0, 1):
                result = campaign.classify({"status": "done"}, {"returncode": fixed}, {"returncode": buggy})
                self.assertEqual((result["tp"], result["fn"], result["fp"], result["tn"]),
                                 (buggy, 1 - buggy, fixed, 1 - fixed))
                self.assertEqual(result["strict_tp"], int(buggy == 1 and fixed == 0))

    def test_model_is_configurable(self):
        with patch.dict(os.environ, {"RQ1_MODEL": "custom-model", "OPENAI_BASE_URL": "http://localhost/v1",
                                     "OPENAI_API_KEY": "test-key"}, clear=True):
            with patch.object(campaign.requests, "post") as post:
                post.return_value.json.return_value = {"output_text": "test content"}
                self.assertEqual(campaign.call_model("prompt"), "test content")
                self.assertEqual(post.call_args.kwargs["json"]["model"], "custom-model")
                self.assertEqual(post.call_args.args[0], "http://localhost/v1/responses")

    def test_auto_projects_methods_and_weighted_coverage(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            sample_run(root)
            result = report.build_report([root])
            self.assertEqual(result["methods"], ["custom_method"])
            self.assertIn("custom_library", result["projects"])
            metric = result["combined"]["methods"]["custom_method"]
            self.assertEqual(metric["precision"], 0.5)
            self.assertEqual(metric["recall"], 1)
            self.assertAlmostEqual(metric["f1"], 2 / 3)
            self.assertAlmostEqual(result["combined"]["coverage"]["custom_method"]["combined"], 10 / 12)
            self.assertTrue(result["combined"]["complete"])

    def test_duplicate_policy(self):
        with tempfile.TemporaryDirectory() as temp:
            a, b = Path(temp) / "a", Path(temp) / "b"
            sample_run(a)
            sample_run(b, counts={"tp": 0, "fn": 1, "fp": 0, "tn": 1})
            with self.assertRaises(ValueError):
                report.build_report([a, b])
            result = report.build_report([a, b], duplicates="last")
            self.assertEqual(result["combined"]["samples"]["eligible"], 1)
            self.assertEqual(result["combined"]["methods"]["custom_method"]["recall"], 0)

    def test_missing_denominator_is_incomplete(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            sample_run(root, missing_coverage=True)
            self.assertFalse(report.build_report([root])["combined"]["complete"])

    def test_missing_environment_is_pending(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            sample_run(root)
            next((root / "results/environment").glob("*.json")).unlink()
            result = report.build_report([root])
            self.assertFalse(result["combined"]["complete"])
            self.assertEqual(result["combined"]["samples"]["pending"], 1)

    def test_extract_rejects_traversal(self):
        with tempfile.TemporaryDirectory() as temp:
            archive = Path(temp) / "input.tar.gz"
            with tarfile.open(archive, "w:gz") as stream:
                info = tarfile.TarInfo("../outside")
                info.size = 1
                stream.addfile(info, io.BytesIO(b"x"))
            with self.assertRaises(ValueError):
                safe_extract(archive, Path(temp) / "output")

    def test_lantern_configuration_without_server_layout(self):
        with tempfile.TemporaryDirectory(prefix="lantern config ") as temp:
            base = Path(temp)
            dataset = base / "dataset"
            (dataset / "src/tests4py").mkdir(parents=True)
            samples = base / "samples.json"
            write_json(samples, [{"project": "sample", "bug_id": 1}])
            args = argparse.Namespace(root=base / "output", work_root=None, exec_root=None, deps_root=None,
                                      tests4py_root=dataset, test_python=Path(sys.executable), mirror_root=None,
                                      python_map=None, samples=samples, max_done=None, runner_python=Path(sys.executable),
                                      coverup_python=Path(sys.executable), base_url="http://localhost/v1",
                                      model="custom", coverup_model="openai/custom")
            lantern_campaign.configure(args)
            self.assertEqual(lantern_campaign.TARGETS, [("sample", 1)])
            self.assertEqual(lantern_campaign.project_test_python("sample"), Path(sys.executable).resolve())

    @unittest.skipUnless(sys.platform == "linux" and importlib.util.find_spec("slipcover"), "requires Linux and SlipCover")
    def test_linux_paired_replay_and_slipcover(self):
        with tempfile.TemporaryDirectory(prefix="rq1 integration spaces ") as temp:
            root = Path(temp)
            fixed, buggy, suite, logs = (root / name for name in ("fixed", "buggy", "suite", "logs"))
            for path in (fixed, buggy, suite, logs):
                path.mkdir()
            (fixed / "target.py").write_text("def value(x):\n    if x > 0:\n        return 1\n    return 0\n")
            (buggy / "target.py").write_text("def value(x):\n    if x > 0:\n        return 2\n    return 0\n")
            (suite / "test_target.py").write_text("from target import value\ndef test_value():\n    assert value(1) == 1\n")
            cases = campaign.evaluate_test_cases(fixed, buggy, Path(sys.prefix), Path(sys.prefix), suite, 60, logs)
            self.assertEqual(len(cases), 1)
            self.assertEqual(cases[0]["classification"]["strict_tp"], 1)
            result = coverage.run_slipcover(fixed, Path(sys.prefix), ["target.py"], suite, root / "coverage", 60)
            self.assertEqual(result["status"], "done", result)
            self.assertGreater(result["totals"]["covered_lines"], 0)
            self.assertGreater(result["totals"]["covered_branches"], 0)
            left = lantern_campaign.call_api_batch(fixed, "target.value", [[1]], python=sys.executable)
            right = lantern_campaign.call_api_batch(buggy, "target.value", [[1]], python=sys.executable)
            self.assertTrue(lantern_campaign.acceptable_fixed(left[0]))
            self.assertTrue(lantern_campaign.differs(left[0], right[0]))


if __name__ == "__main__":
    unittest.main()
