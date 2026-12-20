"""Strict information-source ablations, enabled only for revision v2.

The implementation under test is never changed. Interface names/signatures and
the test's own code are available to both variants. Implementation docstrings
and comments are documentation; benchmark patches are excluded from both.
"""

import ast
import hashlib
import io
import json
import os
import tempfile
import threading
import tokenize
from pathlib import Path


REVISION = "source-isolation-v2"
GROUPS = ("without_doc_constraints", "without_code")
_AUDIT_LOCK = threading.Lock()


def active():
    return (os.environ.get("LANTERN_ABLATION_REVISION") == REVISION
            and os.environ.get("LANTERN_ABLATION") in GROUPS)


def code_only():
    return active() and os.environ["LANTERN_ABLATION"] == "without_doc_constraints"


def doc_only():
    return active() and os.environ["LANTERN_ABLATION"] == "without_code"


def save(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=str(path.parent),
                                     delete=False, suffix=".tmp") as stream:
        temporary = Path(stream.name)
        json.dump(value, stream, ensure_ascii=False, indent=2)
    temporary.replace(path)


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def clean_python(source):
    """Remove comments and all nested docstrings; incomplete snippets fail closed."""
    if not isinstance(source, str) or not source.strip():
        return ""
    import textwrap
    source = textwrap.dedent(source)
    try:
        tokens = tokenize.generate_tokens(io.StringIO(source).readline)
        source = tokenize.untokenize(t for t in tokens if t.type != tokenize.COMMENT)
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                body = node.body
                if (body and isinstance(body[0], ast.Expr)
                        and isinstance(body[0].value, (ast.Str, ast.Constant))
                        and isinstance(getattr(body[0].value, "value", getattr(body[0].value, "s", None)), str)):
                    body[0] = ast.copy_location(ast.Pass(), body[0])
        return ast.unparse(tree)
    except (SyntaxError, tokenize.TokenError, IndentationError):
        return ""


def clean_source(value):
    if isinstance(value, str):
        return clean_python(value)
    if not isinstance(value, dict):
        return {}
    # Source resolver records contain a python/cpp mapping. These experiments
    # target Python APIs; never forward unrelated metadata or opaque C++ text.
    python = value.get("python") or {}
    code = python.get("code", "") if isinstance(python, dict) else ""
    if not code:
        code = value.get("source_code", value.get("code", ""))
    return {"python": {"code": clean_python(code)}}


def clean_path(value):
    value = value or {}
    source = value.get("src", [])
    if isinstance(source, str):
        source = [source]
    return {"id": value.get("id"), "path_type": value.get("path_type", "return"),
            "conjuncts": [clean_python(s) for s in value.get("conjuncts", []) if isinstance(s, str)],
            "src": [clean_python(s) for s in source if isinstance(s, str)]}


def neutral_paths(api_name):
    # Only integer budgets cross this boundary, never archived code or paths.
    counts = json.loads(os.environ["LANTERN_ABLATION_API_SLOTS"])
    return [{"id": "%s_slot_%s" % (api_name, index + 1),
             "path_type": "any", "conjuncts": [], "src": []}
            for index in range(int(counts[api_name]))]


def write_neutral_paths(api_names):
    from config import root_path, lib_name
    save(Path(root_path) / "documentation/arg_space" / (lib_name + "_arg_space_0.json"),
         {name: neutral_paths(name) for name in api_names})


def document_boundaries(api_names):
    from config import root_path, lib_name, MODEL, make_client
    from stage_1_function import get_doc, read_json_api, call_llm_with_retry, extract_clean_json
    root = Path(root_path) / "documentation"
    definitions = (root / "lib_api" / (lib_name + "_APIdef.txt")).read_text().splitlines()
    results = {}
    for api, signature in zip(api_names, definitions):
        doc = get_doc(api)
        conditions = read_json_api(api_name=api, file_path=root / "conditions", read_mode="conditions") or {}
        prompt = """Derive useful boundary inputs from this API's documentation and interface.
Use only documented types, ranges, defaults, interactions and examples.
Do not infer implementation branches. Return a JSON object with key boundaries
(a list of parameter names, candidate values and their documented reasons).
API: %s
Signature: %s
Documentation: %s
Document constraints: %s
""" % (api, signature, doc, json.dumps(conditions, ensure_ascii=False))
        payload = extract_clean_json(call_llm_with_retry(make_client(), MODEL,
                                   messages=[{"role": "user", "content": prompt}]))
        results[api] = payload.get("boundaries", []) if isinstance(payload, dict) else []
    save(root / "arg_boundary" / ("cut_" + lib_name + "_boundary_0.json"), results)


def visible_context(api, signature, python, doc=None, source=None, conditions=None,
                    boundaries=None, path=None):
    common = {"api": api, "signature": signature, "python": python}
    if code_only():
        common.update({"implementation_without_documentation": clean_source(source),
                       "static_path": clean_path(path)})
    elif doc_only():
        common.update({"documentation": doc, "document_constraints": conditions or {},
                       "document_boundaries": boundaries or []})
    else:
        raise RuntimeError("strict prompt requested outside v2 ablations")
    return common


TEST_RULES = """Define run_test_case() with no arguments. Prepare receivers, files,
objects and event loops inside it. Invoke the requested API exactly once using
lantern_call(target_callable, *args, **kwargs); use the bound method for methods.
For async APIs pass the original async callable to lantern_call and then drive its
returned awaitable. Do not wrap, replace or mock the requested implementation.
Do not inspect source, __doc__, bytecode, or benchmark patches from the test.
Do not catch target exceptions or use assertions as the oracle. Return a useful
deterministic JSON-serializable observation, including side effects when the
target returns None. Do not compare the benchmark versions within the test.
Respect the required Python version. Setup errors and calls to another API are
invalid; an exception raised inside the actual requested target may be valid.
"""


def generation_prompt(api, signature, doc, source, conditions, boundaries, path, index, python):
    context = visible_context(api, signature, python, doc, source, conditions, boundaries, path)
    if code_only():
        instruction = "Generate a differential test for the supplied implementation and static path."
        path_type = (path or {}).get("path_type", "return")
        instruction += " Expected target status: " + ("error" if path_type == "raise" else "success") + "."
    else:
        instruction = "Generate a differential test using only the supplied API documentation and interface."
    return (instruction + "\n" + json.dumps(context, ensure_ascii=False, indent=2)
            + "\nSample number: %s\n" % (index + 1) + TEST_RULES
            + '\nOutput JSON only with keys code (complete function) and summary.')


def feedback(observation):
    # No traceback, file/line, executed_source, path, output strings or arbitrary
    # exception messages enter the documentation-only repair model. The same
    # narrow execution-status feedback also prevents docstrings leaking back to
    # the code-only model through target outputs or exception messages.
    result = {}
    for key in ("target_invoked", "target_matches_api", "target_completed"):
        result[key] = observation.get(key) is True
    count = observation.get("target_call_count")
    result["target_call_count"] = count if isinstance(count, int) else 0
    for key, allowed in (('execution_status', {"success", "error", "harness_error", "eval_failed", "timeout", "recursion_bug"}),
                         ("execution_phase", {"target", "target_error", "target_timeout", "setup", "after_target", "harness"})):
        result[key] = observation.get(key) if observation.get(key) in allowed else "unknown"
    result["target_body_entered"] = bool((observation.get("target_trace") or {}).get("executed_line_count"))
    return result


def review_prompt(case, observation, issues):
    context = visible_context(case.get("api_name"), case.get("api_signature"), case.get("required_python"),
                              case.get("api_documentation"), case.get("api_source"),
                              case.get("parameter_conditions"), case.get("boundary_context"),
                              {"id": case.get("path_id"), "path_type": case.get("path_type"),
                               "conjuncts": case.get("path_constraints", []), "src": case.get("path_source", [])})
    context["expected_status"] = case.get("expected_status")
    return ("Validate and if needed repair this differential test.\n"
            + json.dumps(context, ensure_ascii=False, indent=2) + "\n" + TEST_RULES
            + "\nCurrent test code:\n" + str(case.get("code", ""))
            + "\nExecution status feedback:\n" + json.dumps(feedback(observation), ensure_ascii=False)
            + "\nAutomatic validation issues:\n" + json.dumps(issues, ensure_ascii=False)
            + '\nOutput JSON with valid (boolean), reason, repaired_code (complete code or null), summary.')


def introspection_issues(code):
    if not active() or not isinstance(code, str):
        return []
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []  # The executor already reports syntax/setup errors.
    forbidden = {"__doc__", "__code__", "__file__", "__globals__", "getsource", "getsourcelines",
                 "getsourcefile", "getdoc", "getcomments", "get_instructions"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in forbidden:
            return ["test must not inspect the implementation or documentation at runtime"]
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in forbidden:
            return ["test must not inspect the implementation or documentation at runtime"]
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            modules = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""]
            if any(name.split(".")[0] in {"inspect", "dis", "linecache"} for name in modules):
                return ["test must not inspect the implementation or documentation at runtime"]
    return []


def cached_request(model, messages, kwargs):
    if not active():
        return None, None
    root = Path(os.environ["LANTERN_ABLATION_STATE_DIR"])
    # Authentication and client settings never appear in the audit or cache.
    request = {"revision": REVISION, "variant": os.environ["LANTERN_ABLATION"],
               "model": model, "messages": messages,
               "sampling": {k: kwargs[k] for k in ("seed", "temperature", "top_p") if k in kwargs}}
    digest = hashlib.sha256(json.dumps(request, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    path = root / "llm_cache" / (digest + ".json")
    cached = load(path).get("content") if path.exists() else None
    request.update({"request_id": digest, "cached": cached is not None})
    root.mkdir(parents=True, exist_ok=True)
    with _AUDIT_LOCK:
        with (root / "llm_inputs.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(request, ensure_ascii=False) + "\n")
    return path, cached


def checkpoint_run(run_dir, **values):
    path = Path(run_dir) / "strict_checkpoint.json"
    state = load(path) if path.exists() else {}
    state.update(values)
    state["revision"] = REVISION
    save(path, state)
