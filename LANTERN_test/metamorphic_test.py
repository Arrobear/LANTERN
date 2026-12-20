'Module helpers.'

import collections.abc
import copy
import json
import os
import re
import sys
import time
import traceback
from abc import ABC, abstractmethod
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable, Optional, List, Dict


from config import root_path, lib_name, API_KEY, BASE_URL, make_client
from stage_1_function import read_json_api, read_file, get_doc, call_llm_with_retry
from stage_1_approch import _load_run_api, _eval_param_by_type


# ============================================================

# ============================================================

@dataclass
class Verdict:
    relation: str
    result: str       # "PASS" | "VIOLATION" | "SKIP" | "ERROR"
    reason: str = ""
    details: dict = field(default_factory=dict)

    def is_violation(self) -> bool:
        return self.result == "VIOLATION"


# ============================================================

# ============================================================

class MetamorphicRelation(ABC):
    'Metamorphicrelation.'

    name: str = ""
    description: str = ""
    tier: int = 1

    @abstractmethod
    def applies_to(
        self,
        api_name: str,
        conditions: dict | None,
        api_boundary: list | None,
    ) -> tuple[bool, str]:
        'Applies to.'
        ...

    @abstractmethod
    def check(
        self,
        api_name: str,
        run_api: Callable,
        param_names: List[str],
        param_values: List[Any],
        param_types: List[str],
    ) -> Verdict:
        'Check.'
        ...


# ============================================================

# ============================================================

class NonMutation(MetamorphicRelation):
    'Nonmutation.'

    name = "non_mutation"
    description = 'An API should not silently mutate mutable input arguments'
    tier = 1

    _MUTATOR_PATTERNS = re.compile(
        r"\b(update|set|modify|mutate|append|extend|pop|remove|"
        r"delete|clear|insert|sort|reverse|write|save|dump|store|"
        r"register|assign|replace)\b",
        re.IGNORECASE,
    )

    _MUTABLE_INDICATORS = (
        "dict", "list", "set", "bytearray", "object",
        "instance", "module", "tensor", "ndarray", "array",
        "mutable", "sequence", "mapping",
    )

    def applies_to(self, api_name, conditions, api_boundary):
        if self._MUTATOR_PATTERNS.search(api_name):
            return False, f"API name indicates mutation: {api_name}"

        if not conditions or "Parameter type" not in conditions:
            return False, 'No conditions data'

        param_types = conditions["Parameter type"]
        has_mutable = False
        for pname, pdesc in param_types.items():
            desc_lower = str(pdesc).lower()
            if any(ind in desc_lower for ind in self._MUTABLE_INDICATORS):
                has_mutable = True
                break

        if not has_mutable:
            return False, 'No mutable argument types'

        return True, 'Mutable argument type present'

    def check(self, api_name, run_api, param_names, param_values, param_types):
        
        params_before = dict(zip(param_names, param_values))
        try:
            params_copy = copy.deepcopy(params_before)
        except Exception:
            return Verdict(
                self.name, "SKIP",
                reason='Cannot deepcopy argument; skipping mutation check',
            )

        try:
            run_api(**params_before)
            status = "success"
        except Exception:
            status = "error"

        
        mutations = []
        for key in param_names:
            before = params_copy.get(key)
            after = params_before.get(key)
            if not self._deep_equal(before, after):
                mutations.append({
                    "param": key,
                    "before": self._safe_repr(before),
                    "after": self._safe_repr(after),
                })

        if mutations:
            if status == "error":
                return Verdict(
                    self.name, "SKIP",
                    reason='API raised an error; argument mutation may be caused by the exception, so no judgment is made',
                    details={
                        "api_status": status,
                        "mutations": mutations,
                    },
                )
            
            if all(m["param"] == "self" for m in mutations):
                return Verdict(
                    self.name, "SKIP",
                    reason='Only self changed; expected builder/fluent behavior',
                    details={
                        "api_status": status,
                        "mutations": mutations,
                    },
                )
            return Verdict(
                self.name, "VIOLATION",
                reason=f"API silently mutated {len(mutations)} arguments: "
                       f"{[m['param'] for m in mutations]}",
                details={
                    "api_status": status,
                    "mutations": mutations,
                },
            )

        return Verdict(self.name, "PASS")

    @staticmethod
    def _deep_equal(a, b) -> bool:
        'Deep equal.'
        if a is b:
            return True
        if type(a) is not type(b):
            return False
        
        try:
            eq = a == b
            if isinstance(eq, bool) and eq:
                return True
        except Exception:
            pass
        
        if hasattr(a, "shape") and hasattr(b, "shape"):
            try:
                if a.shape != b.shape:
                    return False
                
                if hasattr(a, "allclose"):
                    return bool(a.allclose(b))
            except Exception:
                pass
        
        if "numpy" in str(type(a)) and "ndarray" in str(type(a)):
            try:
                import numpy as np
                return bool(np.array_equal(a, b))
            except Exception:
                pass
        
        if isinstance(a, dict) and isinstance(b, dict):
            if a.keys() != b.keys():
                return False
            return all(NonMutation._deep_equal(a[k], b[k]) for k in a)
        
        if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
            if len(a) != len(b):
                return False
            return all(NonMutation._deep_equal(x, y) for x, y in zip(a, b))
        
        if type(a) is object and type(b) is object:
            return True
        
        try:
            if repr(a) == repr(b):
                return True
        except Exception:
            pass
        return False

    @staticmethod
    def _safe_repr(obj, max_len=200):
        try:
            s = repr(obj)
            return s[:max_len] + ("..." if len(s) > max_len else "")
        except Exception:
            return f"<{type(obj).__name__}>"


# ============================================================

# ============================================================

class Repeatable(MetamorphicRelation):
    'Repeatable.'

    name = "repeatable"
    description = 'Two consecutive calls with identical input should return identical results'
    tier = 1

    _RANDOM_PATTERNS = re.compile(
        r"\b(random|shuffle|sample|permute|seed|generator|"
        r"stochastic|noise|dropout|bernoulli|poisson)\b",
        re.IGNORECASE,
    )

    def applies_to(self, api_name, conditions, api_boundary):
        if self._RANDOM_PATTERNS.search(api_name):
            return False, f"API name indicates randomness: {api_name}"
        
        if conditions:
            for key in conditions:
                val_str = str(conditions[key]).lower()
                if self._RANDOM_PATTERNS.search(val_str):
                    return False, 'Documentation describes randomness'
        return True, 'API has no randomness indicator'

    def check(self, api_name, run_api, param_names, param_values, param_types):
        params = dict(zip(param_names, param_values))

        
        try:
            output1 = run_api(**params)
            status1 = "success"
        except Exception as e:
            status1 = "error"
            output1 = f"{type(e).__name__}: {str(e)}"

        
        try:
            output2 = run_api(**params)
            status2 = "success"
        except Exception as e:
            status2 = "error"
            output2 = f"{type(e).__name__}: {str(e)}"

        
        if status1 != status2:
            return Verdict(
                self.name, "VIOLATION",
                reason=f"Call statuses differ: first={status1}, second={status2}",
                details={"output1": str(output1)[:500], "output2": str(output2)[:500]},
            )

        
        if status1 == "error":
            return Verdict(self.name, "SKIP", reason='Both calls crashed; cannot assess determinism')

        
        if not self._outputs_equal(output1, output2):
            return Verdict(
                self.name, "VIOLATION",
                reason='Identical inputs produced different outputs',
                details={
                    "output1": self._safe_repr(output1),
                    "output2": self._safe_repr(output2),
                },
            )

        return Verdict(self.name, "PASS")

    @staticmethod
    def _outputs_equal(a, b) -> bool:
        'Outputs equal.'
        
        if a is b:
            return True
        if type(a) is not type(b):
            
            if isinstance(a, (int, float)) and isinstance(b, (int, float)):
                return abs(a - b) < 1e-10
            return False
        try:
            eq = a == b
            if isinstance(eq, bool) and eq:
                return True
        except Exception:
            pass
        
        if isinstance(a, dict) and isinstance(b, dict):
            if a.keys() != b.keys():
                return False
            return all(
                Repeatable._outputs_equal(a[k], b[k]) for k in a
            )
        # list/tuple
        if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
            if len(a) != len(b):
                return False
            return all(
                Repeatable._outputs_equal(x, y) for x, y in zip(a, b)
            )
        
        if isinstance(a, float) and isinstance(b, float):
            return abs(a - b) < 1e-10
        
        if isinstance(a, collections.abc.Iterator) and isinstance(b, collections.abc.Iterator):
            return True
        
        try:
            if repr(a) == repr(b):
                return True
        except Exception:
            pass
        return False

    @staticmethod
    def _safe_repr(obj, max_len=300):
        try:
            s = repr(obj)
            return s[:max_len]
        except Exception:
            return f"<{type(obj).__name__}>"


# ============================================================

# ============================================================

class Idempotent(MetamorphicRelation):
    'Idempotent.'

    name = "idempotent"
    description = 'Repeating a read operation should preserve the result (f(f(x)) approximately equals f(x))'
    tier = 2

    _READER_PATTERNS = re.compile(
        r"(\bget\b|^get_|\bfind\b|^find_|\bquery\b|^query_|"
        r"\bread\b|^read_|\bload\b|^load_|"
        r"\bis_\b|^is_|\bhas_\b|^has_|\bcheck\b|^check_|"
        r"\btest\b|^test_|\bcontains\b|^contains_|"
        r"\bequals\b|^equals_|\bview\b|^view_|"
        r"\bsearch\b|^search_|\blookup\b|^lookup_)",
        re.IGNORECASE,
    )

    def applies_to(self, api_name, conditions, api_boundary):
        if self._READER_PATTERNS.search(api_name):
            return True, f"API name matches a read operation"
        return False, 'API name does not match a read operation'

    def check(self, api_name, run_api, param_names, param_values, param_types):
        params = dict(zip(param_names, param_values))

        
        try:
            output1 = run_api(**params)
            status1 = "success"
        except Exception as e:
            return Verdict(self.name, "SKIP",
                           reason=f"First call crashed: {type(e).__name__}")


        second_params = dict(params)
        fed_back = False
        for pname, pval in params.items():
            
            if self._type_compatible(output1, pval):
                second_params[pname] = output1
                fed_back = True
                break

        if not fed_back:
            
            return Verdict(
                self.name, "SKIP",
                reason='Output type does not match any input parameter',
                details={"output_type": str(type(output1).__name__)},
            )

        
        try:
            output2 = run_api(**second_params)
            status2 = "success"
        except Exception as e:
            return Verdict(
                self.name, "SKIP",
                reason=f"Second call with the first output crashed: {type(e).__name__}",
            )

        
        if not Repeatable._outputs_equal(output1, output2):
            return Verdict(
                self.name, "VIOLATION",
                reason='Idempotence violation: f(x) differs from f(f(x))',
                details={
                    "first_output": Repeatable._safe_repr(output1),
                    "second_output": Repeatable._safe_repr(output2),
                    "fed_back_param": f"{pname}={Repeatable._safe_repr(output1)}",
                },
            )

        return Verdict(self.name, "PASS")

    @staticmethod
    def _type_compatible(value, reference) -> bool:
        'Type compatible.'
        if value is None:
            return False
        if isinstance(reference, type(value)):
            return True
        if isinstance(reference, (list, tuple)) and isinstance(value, (list, tuple)):
            return True
        if isinstance(reference, dict) and isinstance(value, dict):
            return True
        if isinstance(reference, str) and isinstance(value, str):
            return True
        return False


# ============================================================

# ============================================================

class Decompose(MetamorphicRelation):
    'Decompose.'

    name = "decompose"
    description = 'A composite operation should decompose into atomic steps'
    tier = 2

    _COMPOSITE_INDICATORS = (
        "dict", "spec", "path", "query", "pattern",
        "tuple of", "list of", "sequence",
    )

    def __init__(self, decompose_plans: dict | None = None):
        self._plans = decompose_plans or {}

    def applies_to(self, api_name, conditions, api_boundary):
        
        if api_name in self._plans:
            plan = self._plans[api_name]
            if plan.get("applies"):
                return True, f"Existing decomposition plans: {len(plan.get('patterns', []))} variants"
            return False, f"LLM judged decomposition inapplicable: {plan.get('reason', '')}"

        
        if not conditions or "Parameter type" not in conditions:
            return False, 'No conditions data'

        param_types = conditions["Parameter type"]
        for pname, pdesc in param_types.items():
            desc_lower = str(pdesc).lower()
            if any(ind in desc_lower for ind in self._COMPOSITE_INDICATORS):
                return True, f"Parameter \'{pname}\' contains a composite structure ({pdesc})"
            
            if api_boundary:
                for b in api_boundary:
                    params = b.get("api_input", {}).get("params", {})
                    if pname in params:
                        ptype = params[pname].get("type", "")
                        if ptype in ("dict", "object", "complex"):
                            return True, f"Parameter \'{pname}\' boundary type={ptype}"

        return False, 'No composite-structure parameters'

    def check(self, api_name, run_api, param_names, param_values, param_types):
        params = dict(zip(param_names, param_values))

        
        if api_name in self._plans and self._plans[api_name].get("applies"):
            return self._check_with_llm_plan(
                api_name, run_api, params, self._plans[api_name]
            )

        
        return self._check_heuristic(api_name, run_api, params)

    def _check_with_llm_plan(
        self, api_name, run_api, params, plan
    ) -> Verdict:
        'Check with llm plan.'
        violations = []
        for pattern in plan.get("patterns", []):
            condition = pattern.get("condition", "")
            composite_code = pattern.get("composite_code", "")
            decomposed_code = pattern.get("decomposed_code", "")
            pattern_name = pattern.get("name", "unnamed")

            if not composite_code or not decomposed_code:
                continue

            
            local_env = dict(params)
            local_env["run_api"] = run_api

            
            if condition:
                try:
                    if not eval(condition, {}, local_env):
                        continue
                except Exception:
                    continue

            
            try:
                composite_result = eval(composite_code, {}, local_env)
            except Exception as e:
                continue  

            
            try:
                decomposed_result = eval(decomposed_code, {}, local_env)
            except Exception as e:
                violations.append({
                    "pattern": pattern_name,
                    "issue": 'Decomposed call failed',
                    "composite_result": Repeatable._safe_repr(composite_result),
                    "error": str(e),
                })
                continue

            
            if not Repeatable._outputs_equal(composite_result, decomposed_result):
                violations.append({
                    "pattern": pattern_name,
                    "issue": 'Composite and decomposed results differ',
                    "composite": Repeatable._safe_repr(composite_result),
                    "decomposed": Repeatable._safe_repr(decomposed_result),
                })

        if violations:
            return Verdict(
                self.name, "VIOLATION",
                reason=f"{len(violations)} decomposition variants differ",
                details={"violations": violations},
            )
        return Verdict(self.name, "PASS")

    
    _CONTEXT_PARAM_NAMES = {
        "scope", "context", "env", "environment",
        "config", "settings", "options", "kwargs",
    }

    @staticmethod
    def _is_extra_nesting(dict_val: dict, composite, decomposed: dict) -> bool:
        'Is extra nesting.'
        
        if isinstance(composite, dict):
            for k in dict_val:
                dv = decomposed.get(k)
                if not (isinstance(dv, dict) and k in dv):
                    return False
                if k in composite and not Repeatable._outputs_equal(dv[k], composite[k]):
                    return False
            return True
        
        
        if isinstance(decomposed, dict) and not isinstance(composite, dict):
            return True
        return False

    def _check_heuristic(self, api_name, run_api, params) -> Verdict:
        'Check heuristic.'
        
        dict_params = {k: v for k, v in params.items()
                       if isinstance(v, dict) and v
                       and k not in self._CONTEXT_PARAM_NAMES}

        for pname, pval in dict_params.items():
            verdict = self._try_dict_decompose(
                api_name, run_api, params, pname, pval
            )
            if verdict.is_violation():
                return verdict

        return Verdict(self.name, "SKIP",
                       reason='No LLM plan and no dictionary parameter to decompose')

    def _try_dict_decompose(
        self, api_name, run_api, params, dict_key, dict_val
    ) -> Verdict:
        'Try dict decompose.'
        
        try:
            composite = run_api(**params)
        except Exception:
            return Verdict(self.name, "SKIP",
                           reason='Composite call crashed')

        
        decomposed = {}
        success = True
        for k, v in dict_val.items():
            
            sub_params = dict(params)
            sub_params[dict_key] = {k: v}
            try:
                decomposed[k] = run_api(**sub_params)
            except Exception as e:
                decomposed[k] = f"ERROR: {type(e).__name__}: {e}"
                success = False

        if not success:
            return Verdict(self.name, "SKIP",
                           reason='Some decomposed calls crashed')

        
        if not Repeatable._outputs_equal(composite, decomposed):
            
            
            if all(Repeatable._outputs_equal(composite, v)
                   for v in decomposed.values()
                   if not isinstance(v, str) or not v.startswith("ERROR:")):
                return Verdict(
                    self.name, "SKIP",
                    reason=f"Dictionary parameter \'{dict_key}\' behaves as an atomic unit; decomposition is inapplicable",
                    details={
                        "composite": Repeatable._safe_repr(composite),
                        "decomposed": Repeatable._safe_repr(decomposed),
                    },
                )
            
            if Decompose._is_extra_nesting(dict_val, composite, decomposed):
                return Verdict(
                    self.name, "SKIP",
                    reason=f"Dictionary parameter \'{dict_key}\' decomposition introduced extra nesting; decomposition assumption does not hold",
                    details={
                        "composite": Repeatable._safe_repr(composite),
                        "decomposed": Repeatable._safe_repr(decomposed),
                    },
                )
            return Verdict(
                self.name, "VIOLATION",
                reason=f"Dictionary parameter \'{dict_key}\' decomposition results differ",
                details={
                    "composite": Repeatable._safe_repr(composite),
                    "decomposed": Repeatable._safe_repr(decomposed),
                },
            )

        return Verdict(self.name, "PASS")


# ============================================================

# ============================================================

def generate_decompose_plans(
    api_names: List[str],
    conditions: dict,
    cache_path: str | None = None,
    client: Any = None,
) -> dict:
    'Generate decompose plans.'
    if cache_path is None:
        cache_path = (
            f"{root_path}/documentation/arg_boundary/"
            f"{lib_name}_decompose_plans.json"
        )

    
    cached = {}
    if os.path.exists(cache_path):
        try:
            with open(cache_path, "r", encoding="utf-8") as f:
                cached = json.load(f)
        except Exception:
            cached = {}

    
    to_generate = []
    for name in api_names:
        if name not in cached and name in conditions:
            param_types = conditions[name].get("Parameter type", {})
            
            has_composite = any(
                ind in str(v).lower()
                for v in param_types.values()
                for ind in ("dict", "spec", "path", "query", "tuple", "list of")
            )
            if has_composite:
                to_generate.append(name)

    if not to_generate or client is None:
        return cached

    print(f"[Decompose] Generating plans for {len(to_generate)} APIs...")

    for i, api_name in enumerate(to_generate):
        if api_name in cached:
            continue

        api_doc = get_doc(api_name)
        if not api_doc:
            api_doc = 'No documentation'

        param_types = conditions[api_name].get("Parameter type", {})

        prompt = f"""You are analyzing a Python API for metamorphic testing.

API: {api_name}
Library: {lib_name}
Documentation: {api_doc}
Parameters: {json.dumps(param_types, ensure_ascii=False)}

Determine if this API supports DECOMPOSITION testing:
Can a call with compound parameters be correctly broken down into simpler sub-calls?

Examples of decomposition:
- api(x, {{'k1': v1, 'k2': v2}}) == {{'k1': api(x, v1), 'k2': api(x, v2)}}
- api(x, 'a.b.c') == api(api(api(x, 'a'), 'b'), 'c')
- api(x, (step1, step2)) == step2(step1(x))

Output a JSON object:
If decomposition applies:
{{"applies": true, "patterns": [
  {{"name": "<pattern_name>",
   "condition": "<Python expression that must be True for this pattern, or empty string>",
   "composite_code": "<Python expression for composite call using run_api(...)>",
   "decomposed_code": "<Python expression for decomposed calls using run_api(...)>"}}
]}}
If NOT applicable:
{{"applies": false, "reason": "<one sentence why>"}}

Rules:
- Use `run_api` as the function name (it's already defined)
- Use the exact parameter names from the Parameters list
- composite_code and decomposed_code must be valid Python
- Output ONLY the JSON object, no markdown, no explanation."""

        try:
            text = call_llm_with_retry(
                client, "gpt-5.5",
                messages=[
                    {"role": "system", "content": "You generate metamorphic test decomposition plans. Output JSON only."},
                    {"role": "user", "content": prompt},
                ],
                temperature=0.0
            )

            
            json_start = text.find("{")
            json_end = text.rfind("}")
            if json_start >= 0 and json_end > json_start:
                plan = json.loads(text[json_start:json_end + 1])
                cached[api_name] = plan
                print(f"  [{i+1}/{len(to_generate)}] {api_name}: "
                      f"applies={plan.get('applies')}")
            else:
                cached[api_name] = {"applies": False,
                                    "reason": 'Cannot parse LLM output'}
        except Exception as e:
            print(f"  [{i+1}/{len(to_generate)}] {api_name}: failed - {e}")
            cached[api_name] = {"applies": False, "reason": str(e)}

        time.sleep(0.1)  

    
    os.makedirs(os.path.dirname(cache_path), exist_ok=True)
    with open(cache_path, "w", encoding="utf-8") as f:
        json.dump(cached, f, indent=2, ensure_ascii=False)
    print(f"[Decompose] Plans cached to {cache_path}")

    return cached


# ============================================================

# ============================================================

class InputSampler:
    'Inputsampler.'

    def __init__(self, inputs_dict: dict, seed: int = 42):
        import random
        self._rng = random.Random(seed)
        self._inputs = inputs_dict  # {param: {type, values: [...]}}

    def sample_one(self) -> tuple[list[str], list[Any], list[str]]:
        'Sample one.'
        names = []
        values = []
        types = []
        for pname, pinfo in self._inputs.items():
            if isinstance(pinfo, dict):
                candidates = pinfo.get("values", [])
                ptype = pinfo.get("type", "literal")
            else:
                candidates = pinfo
                ptype = "literal"

            if not candidates:
                continue

            val = self._rng.choice(candidates)
            names.append(pname)
            values.append(val)
            types.append(ptype)

        return names, values, types

    def sample_many(self, n: int) -> list[tuple[list[str], list[Any], list[str]]]:
        return [self.sample_one() for _ in range(n)]


# ============================================================

# ============================================================

class MetamorphicRunner:
    'Metamorphicrunner.'

    def __init__(
        self,
        lib: str | None = None,
        num_samples_per_api: int = 15,
        decompose_plans: dict | None = None,
    ):
        self.lib = lib or lib_name
        self.num_samples = num_samples_per_api
        self._decompose_plans = decompose_plans or {}

        
        self._relations: List[MetamorphicRelation] = [
            NonMutation(),
            Repeatable(),
            Idempotent(),
            Decompose(decompose_plans=self._decompose_plans),
        ]

        
        self._violations: List[dict] = []     
        self._passes: List[dict] = []         
        self._skips: List[dict] = []          
        self._errors: List[dict] = []         

        
        self._stats = Counter()

    @staticmethod
    def _safe_repr(obj: Any) -> str:
        'Safe repr.'
        try:
            s = repr(obj)
            return s[:200]
        except Exception:
            return f"<{type(obj).__name__}: repr failed>"


    def run(
        self,
        api_names: List[str] | None = None,
        verbose: bool = True,
    ) -> dict:
        'Run.'
        if api_names is None:
            api_names = self._load_api_list()

        total = len(api_names)
        for i, api_name in enumerate(api_names):
            if verbose:
                print(f"\n{'='*60}")
                print(f"[{i+1}/{total}] {api_name}")
                print(f"{'='*60}")

            result = self.run_one(api_name, verbose=verbose)
            self._stats["apis_tested"] += 1

            if verbose:
                counts = Counter(v.get("relation") for v in result["violations"] if result.get("violations"))
                stats_str = f"  PASS={result['passes']} VIOLATION={result['violations_len']} SKIP={result['skips']}"
                if result["violations_len"] > 0:
                    stats_str += "  ⚠️"
                print(stats_str)

        return self._build_report(total)

    def run_one(self, api_name: str, verbose: bool = False) -> dict:
        'Run one.'
        
        run_api = _load_run_api(api_name)
        if not run_api:
            self._stats["no_run_api"] += 1
            if verbose:
                print(f"  [Skip] No run_api")
            return {"api_name": api_name, "passes": 0, "violations_len": 0,
                    "skips": 0, "violations": []}

        
        inputs_dict = read_json_api(
            api_name=api_name,
            file_path=f"../documentation/api_input/",
            read_mode="inputs",
        )
        if not inputs_dict:
            self._stats["no_inputs"] += 1
            if verbose:
                print(f"  [Skip] No test inputs")
            return {"api_name": api_name, "passes": 0, "violations_len": 0,
                    "skips": 0, "violations": []}

        
        conditions = read_json_api(
            api_name=api_name,
            file_path=f"../documentation/conditions/",
            read_mode="conditions",
        )
        api_boundary = read_json_api(
            api_name=api_name,
            file_path=f"../documentation/arg_boundary/",
            read_mode="boundary",
        )

        
        applicable = []
        for rel in self._relations:
            ok, reason = rel.applies_to(api_name, conditions, api_boundary)
            if ok:
                applicable.append(rel)
                self._stats[f"relation_{rel.name}"] += 1
                if verbose:
                    print(f"  ✓ {rel.name}: {reason}")
            else:
                if verbose:
                    print(f"  - {rel.name}: {reason}")

        if not applicable:
            self._stats["no_applicable_relations"] += 1
            return {"api_name": api_name, "passes": 0, "violations_len": 0,
                    "skips": 0, "violations": []}

        
        sampler = InputSampler(inputs_dict)
        violations = []
        local_passes = 0
        local_skips = 0

        for sample_idx in range(self.num_samples):
            names, raw_values, types = sampler.sample_one()

            
            try:
                eval_results = [
                    _eval_param_by_type(v, t)
                    for v, t in zip(raw_values, types)
                ]
                
                if any(not ok for _, ok in eval_results):
                    self._stats["eval_error"] += 1
                    continue
                values = [v for v, _ in eval_results]
            except Exception as e:
                self._stats["eval_error"] += 1
                continue

            
            for rel in applicable:
                try:
                    verdict = rel.check(api_name, run_api, names, values, types)
                except Exception as e:
                    verdict = Verdict(
                        rel.name, "ERROR",
                        reason=f"Check execution exception: {traceback.format_exc()[:500]}",
                    )

                self._stats[f"check_{verdict.result}"] += 1

                entry = {
                    "api_name": api_name,
                    "relation": rel.name,
                    "sample_index": sample_idx,
                    "verdict": verdict.result,
                    "reason": verdict.reason,
                    "details": verdict.details,
                    "inputs": dict(zip(names, [self._safe_repr(v) for v in values])),
                }

                if verdict.is_violation():
                    violations.append(entry)
                    if verbose:
                        print(f"    ⚠️ [{rel.name}] VIOLATION: {verdict.reason[:100]}")
                elif verdict.result == "PASS":
                    local_passes += 1
                elif verdict.result == "SKIP":
                    local_skips += 1
                    if verbose and sample_idx < 2:
                        print(f"    ⊘ [{rel.name}] SKIP: {verdict.reason[:80]}")

        self._violations.extend(violations)

        return {
            "api_name": api_name,
            "passes": local_passes,
            "violations_len": len(violations),
            "skips": local_skips,
            "violations": violations,
        }


    def _build_report(self, total_apis: int) -> dict:
        'Build report.'
        
        high_severity = []
        medium_severity = []
        low_severity = []

        for v in self._violations:
            if v["relation"] == "non_mutation":
                high_severity.append(v)
            elif v["relation"] in ("decompose",):
                medium_severity.append(v)
            else:
                low_severity.append(v)

        return {
            "library": self.lib,
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "summary": {
                "total_apis": total_apis,
                "apis_tested": self._stats["apis_tested"],
                "apis_no_run_api": self._stats.get("no_run_api", 0),
                "apis_no_inputs": self._stats.get("no_inputs", 0),
                "total_checks": self._stats.get("check_PASS", 0)
                + self._stats.get("check_VIOLATION", 0)
                + self._stats.get("check_SKIP", 0),
                "passes": self._stats.get("check_PASS", 0),
                "violations": len(self._violations),
                "skips": self._stats.get("check_SKIP", 0),
                "errors": self._stats.get("check_ERROR", 0),
            },
            "violations_by_severity": {
                "high": len(high_severity),
                "medium": len(medium_severity),
                "low": len(low_severity),
            },
            "relation_stats": {
                "non_mutation": self._stats.get("relation_non_mutation", 0),
                "repeatable": self._stats.get("relation_repeatable", 0),
                "idempotent": self._stats.get("relation_idempotent", 0),
                "decompose": self._stats.get("relation_decompose", 0),
            },
            "high_severity_violations": high_severity[:30],
            "medium_severity_violations": medium_severity[:30],
            "low_severity_violations": low_severity[:10],
        }

    def print_report(self, report: dict | None = None):
        'Print report.'
        if report is None:
            report = self._build_report(0)

        s = report["summary"]
        print("\n" + "=" * 60)
        print('  Metamorphic testing report')
        print("=" * 60)
        print(f"  Library:       {report['library']}")
        print(f"  Time:          {report['timestamp']}")
        print(f"  Total APIs:    {s['total_apis']}")
        print(f"  Tested:        {s['apis_tested']}")
        print(f"  Skipped (no run_api): {s['apis_no_run_api']}")
        print(f"  Skipped (no input):   {s['apis_no_inputs']}")
        print(f"  ─────────────────────────────")
        print(f"  Total checks:  {s['total_checks']}")
        print(f"  Passed:        {s['passes']}")
        print(f"  Violations:    {s['violations']}  ⚠️")
        print(f"  Skipped:       {s['skips']}")
        print(f"  Errors:        {s['errors']}")
        print(f"  ─────────────────────────────")
        print(f"  Severity counts:")
        sev = report["violations_by_severity"]
        print(f"    HIGH:   {sev['high']}")
        print(f"    MEDIUM: {sev['medium']}")
        print(f"    LOW:    {sev['low']}")
        print(f"  ─────────────────────────────")
        print(f"  Relation coverage:")
        for rel, count in report["relation_stats"].items():
            print(f"    {rel}: {count} APIs")
        print("=" * 60)

        if sev["high"] > 0:
            print(f"\n  HIGH severity violations (first 10):")
            for v in report.get("high_severity_violations", [])[:10]:
                print(f"    [{v['api_name']}] {v['relation']}: {v['reason'][:120]}")

        if sev["medium"] > 0:
            print(f"\n  MEDIUM severity violations (first 10):")
            for v in report.get("medium_severity_violations", [])[:10]:
                print(f"    [{v['api_name']}] {v['relation']}: {v['reason'][:120]}")

    def save_report(self, report: dict, path: str | None = None):
        'Save report.'
        if path is None:
            path = (
                f"{root_path}/documentation/results/"
                f"{self.lib}_metamorphic_report.json"
            )
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2, ensure_ascii=False)
        print(f"\nReport saved to: {path}")


    def _load_api_list(self) -> list[str]:
        api_path = f"../documentation/lib_api/{self.lib}_APIdef.txt"
        return read_file(api_path)


# ============================================================

# ============================================================

def run_metamorphic_tests(
    lib: str | None = None,
    num_samples: int = 15,
    use_llm_decompose: bool = False,
    verbose: bool = True,
) -> dict:
    'Run metamorphic tests.'
    lib = lib or lib_name

    decompose_plans = {}
    if use_llm_decompose:
        client = make_client()
        api_names = read_file(f"../documentation/lib_api/{lib}_APIdef.txt")
        conditions_path = (
            f"{root_path}/documentation/conditions/"
            f"{lib}_conditions.json"
        )
        conditions = {}
        if os.path.exists(conditions_path):
            with open(conditions_path, "r", encoding="utf-8") as f:
                conditions = json.load(f)
        decompose_plans = generate_decompose_plans(
            api_names=api_names,
            conditions=conditions,
            client=client,
        )

    runner = MetamorphicRunner(
        lib=lib,
        num_samples_per_api=num_samples,
        decompose_plans=decompose_plans,
    )

    report = runner.run(verbose=verbose)
    runner.print_report(report)
    runner.save_report(report)

    return report


# ============================================================

# ============================================================

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description='Metamorphic testing')
    parser.add_argument("--lib", type=str, default=None,
                        help='Library name (default: config.lib_name)')
    parser.add_argument("--samples", type=int, default=15,
                        help='Samples per API (default: 15)')
    parser.add_argument("--llm-decompose", action="store_true",
                        help='Generate decomposition plans with the LLM')
    parser.add_argument("--quiet", action="store_true",
                        help='Quiet mode')
    args = parser.parse_args()

    run_metamorphic_tests(
        lib=args.lib,
        num_samples=args.samples,
        use_llm_decompose=args.llm_decompose,
        verbose=not args.quiet,
    )
