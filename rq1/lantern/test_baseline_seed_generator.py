import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from baseline_seed_generator import collect_candidate_sources, normalize_llm_response


class BaselineSeedGeneratorTests(unittest.TestCase):
    def test_collects_source_from_fixed_candidate_commit(self):
        with tempfile.TemporaryDirectory() as raw:
            repo = Path(raw)
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "replication"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
            source = repo / "module.py"
            source.write_text("def api(value):\n    return value\n", encoding="utf-8")
            subprocess.run(["git", "add", "module.py"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-qm", "initial"], cwd=repo, check=True)
            commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

            data = collect_candidate_sources(repo, commit, ["module.py"])

            self.assertEqual(data["candidate_commit"], commit)
            self.assertEqual(data["paths"], ["module.py"])
            self.assertIn("def api(value)", data["text"])

    def test_normalizes_strict_scoped_values(self):
        response = json.dumps(
            {
                "candidates": [
                    {
                        "api": "pkg.api",
                        "parameter": "value",
                        "values": ["", "edge", "edge"],
                        "rationale": "boundaries",
                        "source_evidence": {"file": "pkg.py"},
                    }
                ]
            }
        )

        candidates, seeds = normalize_llm_response(
            response,
            {"pkg.api": ["value"]},
            ["pkg.py"],
            12,
        )

        self.assertEqual(candidates[0]["values"], ["", "edge"])
        self.assertEqual(seeds, {"pkg.api": {"value": ["", "edge"]}})

    def test_rejects_unapproved_source_evidence(self):
        response = json.dumps(
            {
                "candidates": [
                    {
                        "api": "pkg.api",
                        "parameter": "value",
                        "values": ["edge"],
                        "rationale": "boundary",
                        "source_evidence": {"file": "tests/test_pkg.py"},
                    }
                ]
            }
        )

        with self.assertRaisesRegex(ValueError, "outside supplied source"):
            normalize_llm_response(
                response,
                {"pkg.api": ["value"]},
                ["pkg.py"],
                12,
            )

    def test_truncates_repeated_parameter_groups_to_limit(self):
        response = json.dumps(
            {
                "candidates": [
                    {
                        "api": "pkg.api",
                        "parameter": "value",
                        "values": ["a", "b"],
                        "rationale": "first boundaries",
                        "source_evidence": {"file": "pkg.py"},
                    },
                    {
                        "api": "pkg.api",
                        "parameter": "value",
                        "values": ["c", "d"],
                        "rationale": "more boundaries",
                        "source_evidence": {"file": "pkg.py"},
                    },
                ]
            }
        )

        candidates, seeds = normalize_llm_response(
            response,
            {"pkg.api": ["value"]},
            ["pkg.py"],
            3,
        )

        self.assertEqual(seeds["pkg.api"]["value"], ["a", "b", "c"])
        self.assertEqual(candidates[-1]["values"], ["c"])


if __name__ == "__main__":
    unittest.main()
