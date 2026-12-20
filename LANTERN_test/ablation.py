"""Component switches for LANTERN ablations; inactive in ordinary runs."""

import json
import os
from pathlib import Path


MODES = {"without_doc_constraints", "without_path_guidance", "without_code",
         "independent_regeneration"}


def mode():
    value = os.environ.get("LANTERN_ABLATION", "")
    if value and value not in MODES:
        raise ValueError("unknown LANTERN ablation: " + value)
    return value


def signature_conditions(api_names):
    from config import root_path, lib_name
    from stage_1_function import extract_signature_parameters
    root = Path(root_path) / "documentation"
    definitions = (root / "lib_api" / (lib_name + "_APIdef.txt")).read_text().splitlines()
    result = {}
    for api_name, definition in zip(api_names, definitions):
        names, required = extract_signature_parameters(definition)
        result[api_name] = {"Parameter type": {name: "unknown" for name in names},
                            "Mandatory Parameters": required,
                            "Mutually Exclusive Parameter Pairs": [],
                            "Mandatory Coexistence Parameters": [],
                            "Conditional Mutual Exclusion Parameters": []}
    path = root / "conditions" / (lib_name + "_conditions.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")


def replace_combinations(api_name, path_id, candidates, invalid, selected):
    if mode() != "without_path_guidance":
        return selected
    errors = {tuple(c) for c in invalid or []}
    legal = [list(c) for c in candidates if tuple(c) not in errors]
    from stage_1_function import select_representative_combinations
    return select_representative_combinations(legal)


def generic_generation_prompt(api_name, signature, doc, source, conditions, bug_context, sample_index, python):
    return """Generate an independent executable differential test for this Python API.
API: {api}
Signature: {signature}
Required Python: {python}
Original API documentation: {doc}
Original API source: {source}
Document parameter constraints: {conditions}
Benchmark bug context: {context}
Independent sample number: {sample}
Define run_test_case() with no arguments. Prepare all objects, files, receivers and
event loops inside it. Invoke the requested API exactly once using
lantern_call(target_callable, *args, **kwargs). For methods pass the bound target method.
For async APIs invoke the requested async callable through lantern_call, then await or
drive the returned awaitable. Never replace or mock the target implementation.
Do not catch target exceptions or use assertions as the oracle. Return a deterministic
JSON-serializable observation, including relevant side effects when the target returns None.
Do not compare the buggy/fixed versions inside generated code.
Output JSON only with keys code and summary. code must contain the complete function.
""".format(api=api_name, signature=signature, python=python, doc=doc, source=source,
           conditions=conditions, context=bug_context, sample=sample_index + 1)


def generic_review_prompt(case, observation, issues):
    visible = {key: value for key, value in observation.items()
               if key not in {"target_trace", "path_id", "path_constraints", "path_type"}}
    return """Validate and, if needed, repair an executable Python differential test.
Check a genuine single invocation of the requested target, correct receiver/setup,
required Python compatibility and a useful deterministic oracle. An exception raised
inside the real target may be valid; harness/setup exceptions are invalid.
API: {api}
Signature: {signature}
Python: {python}
Original documentation: {doc}
Original source: {source}
Document constraints: {conditions}
Benchmark context: {context}
Current code: {code}
Execution observation: {observation}
Automatic validation issues: {issues}
Output JSON with valid (boolean), reason, repaired_code (complete code or null), summary.
""".format(api=case.get("api_name"), signature=case.get("api_signature"),
           python=case.get("required_python"), doc=case.get("api_documentation"),
           source=case.get("api_source"), conditions=case.get("parameter_conditions"),
           context=case.get("bug_context"), code=case.get("code"),
           observation=json.dumps(visible, ensure_ascii=False), issues=issues)


def regenerate_case(case, round_number):
    if case.get("ablation_case_calls", 1) >= case.get("ablation_call_limit", 9):
        return None
    from config import MODEL, make_client
    from generate_prompt import generate_prompt_9
    from stage_1_function import call_llm_with_retry, extract_clean_json
    prompt = generate_prompt_9(
        api_name=case["api_name"], api_signature=case["api_signature"],
        api_doc=case.get("api_documentation"), api_code=case.get("api_source"),
        conditions=case.get("parameter_conditions"), api_boundaries=case.get("boundary_context"),
        bug_context=case.get("bug_context"),
        path_data={"id": case["path_id"], "path_type": case["path_type"],
                   "conjuncts": case.get("path_constraints", []), "src": case.get("path_source", [])},
        sample_index=round_number, required_python=case["required_python"],
    )
    case["ablation_case_calls"] = case.get("ablation_case_calls", 1) + 1
    text = call_llm_with_retry(make_client(), MODEL,
                              messages=[{"role": "user", "content": prompt}],
                              seed=42 + round_number)
    payload = extract_clean_json(text)
    return payload.get("code") if isinstance(payload, dict) else None
