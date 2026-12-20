from config import *
from stage_1_function import *
from generate_prompt import *
from concurrent.futures import ThreadPoolExecutor, as_completed
import inspect
import sys
import threading

CRASH_BUG_PATH = root_path + f'/documentation/results/{lib_name}_crash_bugs.json'

def _save_crash_bug(api_name, entry):
    'Save crash bug.'
    bug_entry = {
        "api_name": api_name,
        **entry
    }
    save_api_inputs(api_name, [bug_entry], CRASH_BUG_PATH)
'API analysis and test generation helpers.'
def generate_api_conditions(api_names):
    from ablation import mode, signature_conditions
    if mode() == "without_doc_constraints":
        return signature_conditions(api_names)
    
    client = make_client()

    
    with open(f"../documentation/lib_api/{lib_name}_APIdef.txt", 'r', encoding='utf-8') as file:
        api_defs = [line.strip() for line in file]

    i = 0
    while(True):
        
        fun_string = api_names[i]
        api_def = api_defs[i]

        
        function_name = filter_samenames(i, fun_string, api_names)
        i += 1
        api_doc = get_doc(function_name)

        if api_doc == False:
            print(f"[Error] Failed to retrieve {fun_string} documentation; skipping function")
            continue

        
        if '(' not in api_def:
            sig_str = get_function_signature_str(function_name)
            if sig_str != function_name:
                print(f"[Signature reflection] {function_name} -> {sig_str}")
                api_def = sig_str
            else:
                print(f"[Warning] Cannot retrieve {function_name} signature; using name")

        
        prompt_1 = generate_prompt_1(fun_string, api_def, api_doc)
        # print("_________________________________________________________________________________________________________")
        # print(prompt_1)
        
        outputs_text = call_llm_with_retry(
            client, MODEL,
            messages=[
                {"role": "system", "content": "You are a helpful assistant."},
                {"role": "user", "content": prompt_1},
            ]
        )

        # print("_________________________________________________________________________________________________________")
        # print(outputs_text)


        api_conditions = extract_clean_json(outputs_text)
        parameter_names, required_parameters = extract_signature_parameters(api_def)
        if not isinstance(api_conditions, dict):
            api_conditions = {}
        parameter_types = api_conditions.get("Parameter type")
        used_signature_fallback = not isinstance(parameter_types, dict) or not parameter_types
        if used_signature_fallback:
            print(f"[Condition fallback] {function_name} recovered parameters from function signature")
            api_conditions["Parameter type"] = {
                parameter_name: "unknown"
                for parameter_name in parameter_names
            }
        mandatory_parameters = api_conditions.get("Mandatory Parameters")
        if (
            not isinstance(mandatory_parameters, list)
            or used_signature_fallback and not mandatory_parameters
        ):
            api_conditions["Mandatory Parameters"] = required_parameters
        for condition_key in (
            "Mutually Exclusive Parameter Pairs",
            "Mandatory Coexistence Parameters",
            "Conditional Mutual Exclusion Parameters",
        ):
            if not isinstance(api_conditions.get(condition_key), list):
                api_conditions[condition_key] = []
        
        # print("_________________________________________________________________________________________________________")
        # print(api_conditions)
        
        
        path = root_path + f'/documentation/conditions/{lib_name}_conditions.json'

        
        append_api_condition_to_json(path, function_name, api_conditions)
        
        print(f"Progress: {i}/{len(api_names)}")
        if i >= len(api_names):
            break


def base_condition_filter(api_names):
    i = 0
    j = 0
    
    apis_to_remove = set()
    
    api_def_path = f"../documentation/lib_api/{lib_name}_APIdef.txt"

    while i < len(api_names):
        
        fun_string = api_names[i]
        function_name = filter_samenames(i, fun_string, api_names)

        
        args = get_all_parameters(function_name)
        json_path = root_path + f'/documentation/conditions/{lib_name}_conditions.json'
        conditions = get_api_conditions(function_name, json_path)
        all_combinations = generate_bounded_parameter_combinations(
            args,
            conditions,
        )
        filtered_combinations = filter_combinations(all_combinations, conditions)
        print(
            '[Combination generation] '
            f"{function_name}: params={len(args)}, "
            f"candidates={len(all_combinations)}, "
            f"filtered={len(filtered_combinations)}"
        )

        # ==========================================
        
        # ==========================================
        if not filtered_combinations:
            mandatory = [
                parameter for parameter in conditions.get("Mandatory Parameters", [])
                if parameter in args
            ]
            fallback = mandatory or list(args)
            filtered_combinations = [fallback]
            print(f"[Combination fallback] {function_name} retained signature combination: {fallback}")

        path = root_path + f'/documentation/arg_combinations/{lib_name}_combinations_{j}.json'
        os.makedirs(os.path.dirname(path), exist_ok=True)
        
        if os.path.exists(path):
            if is_file_too_large(path, max_size_mb=10):
                j += 1
                path = root_path + f'/documentation/arg_combinations/{lib_name}_combinations_{j}.json'
        
        
        if not os.path.exists(path):
            with open(path, 'w') as f:
                json.dump({}, f)

        append_filtered_combinations_to_json(path, function_name, filtered_combinations)

        i += 1

    # ==========================================
    
    # ==========================================
    if apis_to_remove:
        print(f"[*] Removing invalid APIs from {api_def_path}...")
        if os.path.exists(api_def_path):
            with open(api_def_path, 'r', encoding='utf-8') as f:
                original_lines = f.readlines()
            
            valid_lines = []
            for line in original_lines:
                original_str = line.strip()
                if not original_str: continue
                
                
                current_clean_name = original_str.split('(')[0]
                if current_clean_name not in apis_to_remove:
                    valid_lines.append(original_str)
            
            
            with open(api_def_path, 'w', encoding='utf-8') as f:
                for v_line in valid_lines:
                    f.write(f"{v_line}\n")
            print(f"[*] Cleanup complete. Removed {len(apis_to_remove)} APIs; remaining: {len(valid_lines)}.")


def check_condition_filter(api_names):
    from ablation import mode
    if mode() == "without_doc_constraints":
        path = Path(root_path) / "documentation" / "error_combinations" / f"error_{lib_name}_combinations.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({name: [] for name in api_names}), encoding="utf-8")
        return
    with open(f"../documentation/lib_api/{lib_name}_APIdef.txt", 'r', encoding='utf-8') as file:
        api_defs = [line.strip() for line in file]

    i = 0   
    j = 0   

    while True:
        error_combinations = []

        
        fun_string = api_names[i]
        api_def = ""
        for def_ in api_defs:
            if fun_string in def_:
                api_def = def_
                break
          
        function_name = fun_string
        i += 1

        result = get_all_combinations_from_json(function_name, j)
        if result == False:
            print(f"[Info] {fun_string} not found in any combination file; skipping")
            if i >= len(api_names): break
            continue
        arg_combinations, j = result
        api_doc = get_doc(function_name)
        
        if api_doc == False:
            print(f"[Error] Failed to retrieve {fun_string} documentation; skipping function")
            if i >= len(api_names): break
            continue

        llm_workers = get_llm_worker_count()
        batch_size = get_llm_combination_batch_size()
        tasks = []
        for batch_index, start in enumerate(
            range(0, len(arg_combinations), batch_size)
        ):
            tasks.append(
                {
                    "batch_index": batch_index,
                    "start_index": start,
                    "fun_string": fun_string,
                    "arg_combinations": arg_combinations[
                        start : start + batch_size
                    ],
                    "api_def": api_def,
                    "api_doc": api_doc,
                }
            )
        completed = []
        if llm_workers == 1 or len(tasks) <= 1:
            for task in tasks:
                completed.extend(_check_condition_combination_batch(task))
                print(
                    f"API: {function_name} | "
                    f"Progress: {len(completed)}/{len(arg_combinations)}"
                )
        else:
            print(
                'Check parameter combinations in parallel: '
                f"{function_name}, combinations={len(arg_combinations)}, "
                f"batches={len(tasks)}, batch_size={batch_size}, "
                f"workers={llm_workers}"
            )
            with ThreadPoolExecutor(max_workers=llm_workers) as executor:
                futures = [
                    executor.submit(_check_condition_combination_batch, task)
                    for task in tasks
                ]
                for future in as_completed(futures):
                    completed.extend(future.result())
                    print(
                        f"API: {function_name} | "
                        f"Progress: {len(completed)}/{len(arg_combinations)}"
                    )

        for _, arg_combination, is_error in sorted(completed, key=lambda item: item[0]):
            if is_error:
                error_combinations.append(arg_combination)
        # --------------------------------
        path = root_path + f'/documentation/error_combinations/error_{lib_name}_combinations.json'
        append_filtered_combinations_to_json(path, function_name, error_combinations)

        if i >= len(api_names):
            break


def _check_condition_combination_batch(task):
    prompt_2 = generate_prompt_2(
        task["fun_string"],
        task["arg_combinations"],
        task["api_def"],
        task["api_doc"],
    )
    outputs_text = call_llm_with_retry(
        _thread_llm_client(),
        MODEL,
        messages=[
            {
                "role": "system",
                "content": "You are a professional software testing assistant.",
            },
            {"role": "user", "content": prompt_2},
        ],
        temperature=0.0,
        top_p=1.0,
        seed=42 + task["batch_index"],
    )
    payload = extract_clean_json(outputs_text)
    results = payload.get("results") if isinstance(payload, dict) else None
    expected_count = len(task["arg_combinations"])
    if not isinstance(results, list) or len(results) != expected_count:
        raise RuntimeError(
            "LLM combination batch returned %s results; expected %s"
            % (len(results) if isinstance(results, list) else "invalid", expected_count)
        )

    completed = []
    for local_index, result in enumerate(results):
        if (
            not isinstance(result, dict)
            or result.get("index") != local_index
            or not isinstance(result.get("valid"), bool)
        ):
            raise RuntimeError(
                "LLM combination batch returned an invalid result at index %s"
                % local_index
            )
        global_index = task["start_index"] + local_index
        completed.append(
            (
                global_index,
                task["arg_combinations"][local_index],
                not result["valid"],
            )
        )
    return completed


def _generate_one_api_boundary(task):
    prompt = generate_prompt_3(
        task["api_name"],
        task["comb"],
        task["arg_space"],
        task["parameter_types"],
    )
    outputs_text = call_llm_with_retry(
        _thread_llm_client(),
        MODEL,
        messages=[
            {
                "role": "system",
                "content": (
                    "You are a specialized AI for API boundary analysis "
                    "and software testing."
                ),
            },
            {"role": "user", "content": prompt},
        ],
    )
    api_boundary = extract_clean_json(outputs_text)
    return task, {
        "path_type": task["path_type"],
        "api_input": api_boundary,
    }


def generate_api_boundary(api_names):
    from ablation import mode
    if mode() == "without_path_guidance":
        return
    
    j = 0
    path = root_path + f'/documentation/arg_boundary/cut_{lib_name}_boundary_{j}.json'
    length_api_names = len(api_names)
    i = 0

    while i < length_api_names:
        api_inputs = []
        api_name = filter_samenames(i, api_names[i], api_names)
        print(f"API progress: {i+1}/{length_api_names} | {api_name}")

        
        arg_combinations = read_json_api(api_name=api_name, file_path=f"../documentation/arg_combinations/", read_mode="cut_combination")
        conditions = read_json_api(api_name=api_name, file_path=f"../documentation/conditions/", read_mode="conditions")
        arg_spaces = read_json_api(api_name=api_names[i], file_path=f"../documentation/arg_space/", read_mode="arg_space")

        if (
            arg_combinations is None
            or arg_spaces is None
            or not isinstance(conditions, dict)
            or "Parameter type" not in conditions
        ):
            add_log(root_path + f"/LANTERN_test/{lib_name}_log.txt", api_name)
            i += 1
            continue

        llm_workers = get_llm_worker_count()
        tasks = []
        for arg_combination in arg_combinations:
            combinations = arg_combination["combinations"]

            
            arg_space = None
            for arg_sp in arg_spaces:
                if arg_sp["id"] == arg_combination["id"]:
                    arg_space = arg_sp
                    break

            if not arg_space:
                continue

            for comb_idx, comb in enumerate(combinations):
                tasks.append(
                    {
                        "arg_group_index": len(tasks),
                        "api_name": api_name,
                        "comb": comb,
                        "arg_space": arg_space,
                        "path_type": arg_space["path_type"],
                        "parameter_types": conditions["Parameter type"],
                    }
                )

        completed = []
        if llm_workers == 1 or len(tasks) <= 1:
            for task in tasks:
                completed.append(_generate_one_api_boundary(task))
                print(
                    "LLM boundary progress: "
                    f"{api_name} {len(completed)}/{len(tasks)}"
                )
        else:
            print(
                'Generate parameter boundaries in parallel: '
                f"{api_name}, {len(tasks)} LLM tasks, workers={llm_workers}"
            )
            with ThreadPoolExecutor(max_workers=llm_workers) as executor:
                futures = [
                    executor.submit(_generate_one_api_boundary, task)
                    for task in tasks
                ]
                for future in as_completed(futures):
                    completed.append(future.result())
                    print(
                        "LLM boundary progress: "
                        f"{api_name} {len(completed)}/{len(tasks)}"
                    )

        for _, boundary in sorted(
            completed,
            key=lambda item: item[0]["arg_group_index"],
        ):
            api_inputs.append(boundary)


        os.makedirs(os.path.dirname(path), exist_ok=True)
        
        if os.path.exists(path) and is_file_too_large(path, max_size_mb=1000):
            j += 1
            path = root_path + f'/documentation/arg_boundary/{lib_name}_boundary_{j}.json'
        
        save_api_inputs(api_name, api_inputs, path)
        
        i += 1

    return


#------------------------------------

#------------------------------------
def generate_default_inputs(api_names):
    
    client = make_client()

    
    api_names = read_file(f"../documentation/lib_api/{lib_name}_APIdef.txt")

    j = 0
    path = root_path + f'/documentation/api_input/{lib_name}_default_inputs_{j}.json'
    length_api_names = len(api_names)
    i = 0

    
    os.makedirs(os.path.dirname(path), exist_ok=True)

    while i < length_api_names:
        api_name = filter_samenames(i, api_names[i], api_names)
        api_doc = get_doc(api_name)
        
        
        conditions = read_json_api(api_name=api_name, file_path=f"../documentation/conditions/", read_mode="conditions")
        if not isinstance(conditions, dict) or "Parameter type" not in conditions:
            print(f"[Skip] {api_name} missing parameter conditions; cannot generate default inputs")
            i += 1
            continue
        
        print(f"Progress: {i+1}/{length_api_names} | Processing API: {api_name}")
        
        
        prompt = generate_prompt_4(api_name, conditions["Parameter type"], api_doc)

        
        outputs_text = call_llm_with_retry(
            client, MODEL,
            messages=[
                {"role": "system", "content": "You are a specialized AI assistant for generating default API inputs and test cases."},
                {"role": "user", "content": prompt},
            ]
        )

        
        api_default_input = extract_clean_json(outputs_text)


        if os.path.exists(path) and is_file_too_large(path, max_size_mb=1000):
            j += 1
            path = root_path + f'/documentation/api_input/{lib_name}_default_inputs_{j}.json'
        
        save_api_inputs(api_name, api_default_input, path)
        
        i += 1

    return


#------------------------------------

#------------------------------------

def generate_api_input_old(api_names):
    # with open(f"../documentation/{lib_name}_APIdef.txt", 'r', encoding='utf-8') as file:
    #     api_defs = [line.strip() for line in file]
    api_names = read_file(f"../documentation/{lib_name}_APIdef.txt")

    
    tokenizer = AutoTokenizer.from_pretrained(model_path)
    model = AutoModelForCausalLM.from_pretrained(model_path, torch_dtype = torch.float16, device_map={"": gpu_ids[0]} )

    if lib_name == "torch":
        
        
        j = 0
        k = 0
        path = root_path + f'/documentation/api_input/{lib_name}_inputs_{j}.json'
        length_api_names = len(api_names)
        for i in range(length_api_names):
            api_inputs = []
            api_name = api_names[i]
            api_boundarys = read_json_api(api_name=api_name, file_path=f"../documentation/arg_boundary/cut_{lib_name}_boundary_{k}.json", read_mode="boundary")
            api_default_inputs = read_json_api(api_name=api_name, file_path=f"../documentation/api_input/{lib_name}_default_inputs_{j}.json", read_mode="default_input")
            
            # api_boundary = json.loads(api_boundary_str)
            n = 0
            for api_boundary in api_boundarys:
                
                api_input = generate_test_inputs_from_api_boundaries(api_name, api_boundary["api_input"], model = model, tokenizer = tokenizer, default_inputs = api_default_inputs)
                new_api_input = {"path_type": api_boundary["path_type"], "api_input": api_input}
                api_inputs.append(new_api_input)
                if n == 0:
                    break
            
            if is_file_too_large(path, max_size_mb=1000):
                j+=1
                path = root_path + f'/documentation/api_input/{lib_name}_input_{j}.json'
                save_api_inputs(api_name, api_inputs, path)
            else:
                save_api_inputs(api_name, api_inputs, path)
            print(f"Completed{api_name} API input generation, progress"+str(i)+"/"+str(len(api_names)))
            if i < 1:
                break


    elif lib_name == "tf":
        pass
        
        
        # prompt = generate_prompt_3(api_names)


    else:
        pass

    return


def _is_code_type(type_desc):
    'Is code type.'
    code_keywords = ["Tensor", "tensor", "ndarray", "object", "callable",
                     "Callable", "module", "Optimizer", "Generator", "nn.Module"]
    return any(kw in type_desc for kw in code_keywords)


def _is_code_value(value):
    'Is code value.'
    if not isinstance(value, str):
        return False
    
    import re
    return bool(re.match(
        r'^[a-zA-Z_][\w]*(?:\.[a-zA-Z_][\w]*)*\(.*\)$',
        value.strip()
    )) and not _looks_like_literal(value)


def _looks_like_literal(value):
    'Looks like literal.'
    builtin_calls = {'dict', 'list', 'tuple', 'set', 'frozenset',
                     'int', 'str', 'float', 'bool', 'bytes', 'bytearray',
                     'complex', 'chr', 'ord', 'hex', 'oct', 'bin', 'repr',
                     'len', 'abs', 'min', 'max', 'sum', 'sorted', 'reversed',
                     'enumerate', 'zip', 'map', 'filter', 'iter', 'next',
                     'object', 'super', 'slice', 'range', 'memoryview'}
    first_paren = value.find('(')
    if first_paren == -1:
        return False
    name = value[:first_paren].strip()
    
    base = name.split('.')[-1] if '.' in name else name
    return base in builtin_calls


def _any_value_is_code(values):
    'Any value is code.'
    if not values:
        return False
    return any(_is_code_value(v) for v in values)


def generate_api_input(api_names):
    
    client = make_client()

    j = 0
    path = root_path + f'/documentation/api_input/{lib_name}_inputs_{j}.json'
    length_api_names = len(api_names)
    i = 0
    os.makedirs(os.path.dirname(path), exist_ok=True)
    while i < length_api_names:
        api_name = api_names[i]
        api_boundarys = read_json_api(api_name=api_name, file_path=f"../documentation/arg_boundary/", read_mode="boundary")
        api_conditions = read_json_api(api_name=api_name, file_path=f"../documentation/conditions/", read_mode="conditions")
        api_code = read_json_api(api_name=api_name, file_path=f"../documentation/api_src_code/", read_mode="src_code")
        api_doc = get_doc(api_name)

        
        if api_conditions is None or "Parameter type" not in api_conditions:
            print(f"[Skip] {api_name} missing conditions; skipping")
            i += 1
            continue
        if not isinstance(api_boundarys, list):
            api_boundarys = []
        if api_code is None:
            api_code = {}

        arg_dict = api_conditions["Parameter type"]
        api_inputs_candidate = {}

        for key, value in arg_dict.items():
            prompt = generate_prompt_8(api_name, key, value, api_boundarys, api_doc, api_code)
            outputs_text = call_llm_with_retry(
                client, MODEL,
                messages=[
                    {"role": "system", "content": "You are a specialized AI assistant for generating API test inputs and test cases."},
                    {"role": "user", "content": prompt},
                ],
                temperature=0.0,
                top_p=1.0,
                seed=42
            )

            if outputs_text is None:
                print(f"[Warning] {api_name} parameter {key} LLM returned no data; skipping")
                continue

            arg_input = extract_clean_list(outputs_text)
            
            
            param_type = "code" if (_is_code_type(value) or _any_value_is_code(arg_input)) else "literal"
            api_inputs_candidate[key] = {"type": param_type, "values": arg_input}

        
        if is_file_too_large(path, max_size_mb=1000):
            j += 1
            path = root_path + f'/documentation/api_input/{lib_name}_inputs_{j}.json'
        save_api_inputs(api_name, api_inputs_candidate, path)
        print(f"Completed{api_name} API input generation, progress {i+1}/{length_api_names}")
        i += 1
    return

#------------------------------------

#------------------------------------
def _extract_path_test_case_payload(outputs_text):
    payload = extract_clean_json(outputs_text) if outputs_text else None
    if isinstance(payload, dict) and isinstance(payload.get("code"), str):
        return {
            "code": payload["code"].strip(),
            "summary": str(payload.get("summary", "")).strip(),
        }

    if isinstance(outputs_text, str):
        code_match = re.search(
            r"```(?:python)?\s*(.*?)```",
            outputs_text,
            re.DOTALL | re.IGNORECASE,
        )
        candidate = (
            code_match.group(1).strip()
            if code_match
            else outputs_text.strip()
        )
        if re.search(r"^\s*def\s+run_test_case\s*\(", candidate, re.MULTILINE):
            return {"code": candidate, "summary": ""}
    return None


def _read_text_if_exists(path, max_chars=12000):
    path = Path(path)
    if not path.exists():
        return ""
    text = path.read_text(encoding="utf-8", errors="replace")
    return text[:max_chars]


def _load_bugsinpy_context(documentation_dir):
    from strict_ablation import active
    if active():
        return {}
    bug_id = os.environ.get("LANTERN_BUG_ID", "").strip()
    bug_dir = os.environ.get("LANTERN_BUG_DIR", "").strip()
    if bug_dir:
        bug_path = Path(bug_dir)
    elif bug_id:
        bug_path = (
            Path(documentation_dir)
            / "database"
            / "BugsInPy"
            / "projects"
            / lib_gitname
            / "bugs"
            / bug_id
        )
    else:
        return {}

    return {
        "bug_id": bug_id,
        "bug_dir": str(bug_path),
        "bug_patch": _read_text_if_exists(bug_path / "bug_patch.txt"),
        "run_test": _read_text_if_exists(bug_path / "run_test.sh"),
        "bug_info": _read_text_if_exists(bug_path / "bug.info"),
    }


_thread_local_llm = threading.local()


def _thread_llm_client():
    client = getattr(_thread_local_llm, "client", None)
    if client is None:
        client = make_client()
        _thread_local_llm.client = client
    return client


def _generate_one_path_case(task):
    prompt = generate_prompt_9(
        api_name=task["api_name"],
        api_signature=task["api_def"],
        api_doc=task["api_doc"],
        api_code=task["api_code"],
        conditions=task["conditions"],
        api_boundaries=task["api_boundaries"],
        bug_context=task["bug_context"],
        path_data=task["path_data"],
        sample_index=task["sample_index"],
        required_python=task["required_python"],
    )
    outputs_text = call_llm_with_retry(
        _thread_llm_client(),
        MODEL,
        messages=[
            {
                "role": "system",
                "content": (
                    "Generate executable path-specific Python tests. "
                    "Output JSON only."
                ),
            },
            {"role": "user", "content": prompt},
        ],
        temperature=0.0,
        top_p=1.0,
        seed=42 + task["sample_index"],
    )
    payload = _extract_path_test_case_payload(outputs_text)
    if payload is None:
        payload = {
            "code": (
                "def run_test_case():\n"
                "    raise RuntimeError("
                "'initial LLM output did not contain a runnable test')"
            ),
            "summary": "Initial generation could not be parsed.",
        }
    return task, payload


def generate_test_cases(api_names, k=1):
    from strict_ablation import active, code_only, doc_only, clean_source, clean_path, neutral_paths

    if k <= 0:
        raise ValueError("k must be greater than zero")

    documentation_dir = Path(root_path) / "documentation"
    api_def_path = documentation_dir / "lib_api" / f"{lib_name}_APIdef.txt"

    
    with open(api_def_path, 'r', encoding='utf-8') as file:
        api_defs = [line.strip() for line in file]

    api_names = read_file(api_def_path)

    j = 0
    path = str(documentation_dir / "test_cases" / f"{lib_name}_case_{j}.json")
    required_python = os.environ.get("LANTERN_REQUIRED_PYTHON", "unknown")
    bug_context = _load_bugsinpy_context(documentation_dir)
    llm_workers = get_llm_worker_count()
    tasks = []
    api_metadata = []

    for i in range(len(api_names)):
        api_name = api_names[i]
        function_name = filter_samenames(i, api_name, api_names)
        api_def = api_defs[i]

        api_doc = None if code_only() else get_doc(function_name)
        api_code = read_json_api(
            api_name=api_name,
            file_path=documentation_dir / "api_src_code",
            read_mode="src_code",
        ) or {} if not doc_only() else {}
        conditions = read_json_api(
            api_name=api_name,
            file_path=documentation_dir / "conditions",
            read_mode="conditions",
        ) or {} if not code_only() else {}
        api_boundaries = read_json_api(
            api_name=api_name,
            file_path=documentation_dir / "arg_boundary",
            read_mode="boundary",
        ) or [] if not code_only() else []
        arg_spaces = read_json_api(
            api_name=api_name,
            file_path=documentation_dir / "arg_space",
            read_mode="arg_space",
        ) if not doc_only() else neutral_paths(api_name)
        if code_only():
            api_code = clean_source(api_code)
            conditions, api_boundaries = {}, []
            arg_spaces = [clean_path(item) for item in arg_spaces or []]
        elif doc_only():
            arg_spaces = neutral_paths(api_name)
        if not isinstance(arg_spaces, list) or not arg_spaces:
            arg_spaces = [{
                "id": f"{api_name}_P1",
                "conjuncts": [],
                "path_type": "return",
                "src": [],
            }]

        api_metadata.append(
            {
                "api_index": i,
                "api_name": api_name,
                "api_def": api_def,
                "api_doc": api_doc,
                "api_code": api_code,
                "conditions": conditions,
                "api_boundaries": api_boundaries,
                "arg_spaces": arg_spaces,
            }
        )
        for path_index, path_data in enumerate(arg_spaces):
            if not isinstance(path_data, dict):
                continue
            from ablation import mode
            if mode() == "without_path_guidance":
                path_data = {"id": f"{api_name}_slot_{path_index + 1}", "path_type": "any", "conjuncts": [], "src": []}
            path_id = str(path_data.get("id") or f"{api_name}_P{path_index + 1}")
            path_type = str(path_data.get("path_type", "return"))
            expected_status = "any" if path_type == "any" else "error" if path_type == "raise" else "success"

            for sample_index in range(k):
                generation_index = path_index * k + sample_index if doc_only() else sample_index
                tasks.append(
                    {
                        "api_index": i,
                        "api_name": api_name,
                        "api_def": api_def,
                        "api_doc": api_doc,
                        "api_code": api_code,
                        "conditions": conditions,
                        "api_boundaries": api_boundaries,
                        "bug_context": bug_context,
                        "path_index": path_index,
                        "path_data": path_data,
                        "path_id": path_id,
                        "path_type": path_type,
                        "expected_status": expected_status,
                        "sample_index": generation_index,
                        "required_python": required_python,
                    }
                )

    print(
        'Generate path test cases in parallel: '
        f"{len(tasks)} LLM tasks, workers={llm_workers}"
    )
    generated = []
    if llm_workers == 1 or len(tasks) <= 1:
        for task in tasks:
            generated.append(_generate_one_path_case(task))
            print(
                "LLM path case progress: "
                f"{len(generated)}/{len(tasks)}"
            )
    else:
        with ThreadPoolExecutor(max_workers=llm_workers) as executor:
            futures = [
                executor.submit(_generate_one_path_case, task)
                for task in tasks
            ]
            for future in as_completed(futures):
                generated.append(future.result())
                print(
                    "LLM path case progress: "
                    f"{len(generated)}/{len(tasks)}"
                )

    path_cases_by_api = {metadata["api_index"]: [] for metadata in api_metadata}
    for task, payload in sorted(
        generated,
        key=lambda item: (
            item[0]["api_index"],
            item[0]["path_index"],
            item[0]["sample_index"],
        ),
    ):
        path_data = task["path_data"]
        path_cases_by_api[task["api_index"]].append({
            "schema_version": 2,
            "case_id": f"{task['path_id']}::case_{task['sample_index'] + 1}",
            "api_name": task["api_name"],
            "api_signature": task["api_def"],
            "required_python": required_python,
            "api_documentation": task["api_doc"],
            "api_source": task["api_code"],
            "parameter_conditions": task["conditions"],
            "boundary_context": task["api_boundaries"],
            "bug_context": bug_context,
            "path_id": task["path_id"],
            "path_type": task["path_type"],
            "path_constraints": path_data.get("conjuncts", []),
            "path_source": path_data.get("src", []),
            "expected_status": task["expected_status"],
            "code": payload["code"],
            "summary": payload["summary"],
            "revision": 0,
            "validated": False,
            "validation_history": [],
            "ablation_case_calls": 1,
            "ablation_call_limit": 1 + int(os.environ.get("LANTERN_ABLATION_REPAIR_ROUNDS", "8")),
        })

    for metadata in api_metadata:
        i = metadata["api_index"]
        api_name = metadata["api_name"]
        path_cases = path_cases_by_api.get(i, [])
        if is_file_too_large(path, max_size_mb=1000):
            j += 1
            path = str(
                documentation_dir
                / "test_cases"
                / f"{lib_name}_case_{j}.json"
            )

        save_api_inputs(api_name, path_cases, path)
        print(
            f"Completed {api_name} path test generation: "
            f"{len(metadata['arg_spaces'])} paths x {k}, "
            f"Progress {i + 1}/{len(api_names)}"
        )

# api_names = read_file(f"../documentation/{lib_name}_APIdef.txt")
# generate_test_cases(api_names)
#------------------------------------

#------------------------------------
def _extract_run_api_code(case_text):
    'Extract run api code.'
    if case_text is None:
        return None
    if isinstance(case_text, dict):
        for value in case_text.values():
            code = _extract_run_api_code(value)
            if code and re.search(r"^\s*def\s+run_api\s*\(", code, re.MULTILINE):
                return code
        return None
    if isinstance(case_text, list):
        for value in case_text:
            code = _extract_run_api_code(value)
            if code:
                return code
        return None
    if not isinstance(case_text, str):
        return None
    
    code_match = re.search(r'```(?:python)?\s*(.*?)```', case_text, re.DOTALL | re.IGNORECASE)
    if code_match:
        candidate = code_match.group(1).strip()
        if re.search(r"^\s*def\s+run_api\s*\(", candidate, re.MULTILINE):
            return candidate
    
    stripped = case_text.strip()
    if re.search(r"^def\s+run_api\s*\(", stripped):
        return stripped
    return None


def _resolve_api_callable(api_name):
    """Resolve an API by importing the longest module prefix."""
    parts = api_name.split(".")
    for module_end in range(len(parts) - 1, 0, -1):
        module_name = ".".join(parts[:module_end])
        try:
            target = importlib.import_module(module_name)
        except ImportError:
            continue
        try:
            for attribute in parts[module_end:]:
                target = getattr(target, attribute)
        except AttributeError:
            continue
        if callable(target):
            return target
    return None


def _load_run_api(api_name):
    'Load run api.'
    case = read_json_api(api_name=api_name, file_path=f"../documentation/test_cases/", read_mode="case")
    code_str = _extract_run_api_code(case)
    if code_str is not None:
        try:
            exec_globals = dict(globals())
            # Dataset API names may include repository-layout prefixes such as
            # "lib.ansible...". Import the longest valid module path and expose
            # its root package so generated code can resolve the exact API name.
            api_parts = api_name.split(".")
            for end in range(len(api_parts) - 1, 0, -1):
                try:
                    importlib.import_module(".".join(api_parts[:end]))
                    exec_globals[api_parts[0]] = importlib.import_module(api_parts[0])
                    break
                except ImportError:
                    continue
            try:
                lib_mod = importlib.import_module(lib_name)
                exec_globals[lib_name] = lib_mod
            except ImportError:
                pass
            exec(code_str, exec_globals)
            generated = exec_globals.get("run_api")
            if callable(generated):
                return generated
        except Exception as e:
            print(f"Parsing {api_name} case code failed: {e}") # ignore_security_alert # ignore_security_alert # ignore_security_alert # ignore_security_alert

    target = _resolve_api_callable(api_name)
    if target is None:
        print(f"[Error] Cannot parse {api_name} generated template or actual callable")
        return None

    print(f"[Template fallback] {api_name} executing actual callable directly")

    def run_api(*args, **kwargs):
        return target(*args, **kwargs)

    return run_api


_valid_params_cache = {}

def _get_function_params(api_name):
    'Get function params.'
    global _valid_params_cache
    if api_name in _valid_params_cache:
        return _valid_params_cache[api_name]
    try:
        parts = api_name.split(".")
        mod = importlib.import_module(".".join(parts[:-1]))
        func = getattr(mod, parts[-1])
        sig = inspect.signature(func)
        params = set(sig.parameters.keys())
        _valid_params_cache[api_name] = params
        return params
    except Exception:
        _valid_params_cache[api_name] = None
        return None


_eval_globals_cache = None


def _get_eval_globals():
    'Get eval globals.'
    global _eval_globals_cache
    if _eval_globals_cache is None:
        _eval_globals_cache = {"__builtins__": __builtins__}
        try:
            lib_mod = importlib.import_module(lib_name)
            _eval_globals_cache[lib_name] = lib_mod
            _eval_globals_cache["_lantern_lib_mod"] = lib_mod
            _eval_globals_cache["_lantern_lib_name"] = lib_name
            
            _collect_lib_symbols(lib_mod, lib_name)
            
            _add_common_aliases()
        except ImportError:
            pass
        for alias in ["torch", "numpy", "np", "asyncio", "concurrent"]:
            try:
                _eval_globals_cache[alias] = importlib.import_module(alias)
            except ImportError:
                pass
    return _eval_globals_cache


def _resolve_name(name, eval_globals):
    'Resolve name.'
    if name in eval_globals:
        return eval_globals[name]

    lib_mod = eval_globals.get("_lantern_lib_mod")
    lib_name_val = eval_globals.get("_lantern_lib_name", "")

    
    if lib_mod is not None and hasattr(lib_mod, name):
        obj = getattr(lib_mod, name)
        eval_globals[name] = obj
        return obj

    
    if lib_mod is not None:
        for key, val in eval_globals.items():
            if key.startswith(f"{lib_name_val}.") and isinstance(val, type(sys)):
                if hasattr(val, name):
                    obj = getattr(val, name)
                    eval_globals[name] = obj
                    return obj

    
    if lib_name_val:
        try:
            lib_mod_fresh = importlib.import_module(lib_name_val)
            if hasattr(lib_mod_fresh, name):
                obj = getattr(lib_mod_fresh, name)
                eval_globals[name] = obj
                return obj
        except ImportError:
            pass

    
    try:
        mod = importlib.import_module(name)
        eval_globals[name] = mod
        return mod
    except ImportError:
        pass

    return None


class _LazyResolveDict(dict):
    'Lazyresolvedict.'
    pass


def _eval_with_lazy_resolve(expr, eval_globals):
    'Eval with lazy resolve.'
    max_retries = 5
    for attempt in range(max_retries):
        try:
            result = eval(expr, eval_globals)
            return result, True, None
        except NameError as e:
            import re
            m = re.search(r"name '(\w+)' is not defined", str(e))
            if not m:
                return None, False, f"NameError without an identifiable symbol: {e}"
            missing = m.group(1)
            resolved = _resolve_name(missing, eval_globals)
            if resolved is None:
                return None, False, f"Cannot resolve symbol \'{missing}\' (neither a target-library symbol nor an importable module)"
            
        except Exception as e:
            return None, False, f"{type(e).__name__}: {str(e)[:300]}"


def _add_common_aliases():
    'Add common aliases.'
    lib_mod = _eval_globals_cache.get(lib_name)
    alias_map = {}
    for name, obj in list(_eval_globals_cache.items()):
        if not isinstance(obj, type):
            continue
        
        for prefix in ["File", "Write", "Read", "Parse", "Input", "Output"]:
            if name.startswith(prefix) and len(name) > len(prefix):
                short = name[len(prefix):]
                
                if short and short[0].isupper() and short.isidentifier():
                    alias_map.setdefault(short, obj)
    for alias, obj in alias_map.items():
        if alias not in _eval_globals_cache:
            _eval_globals_cache[alias] = obj
        
        if lib_mod is not None and not hasattr(lib_mod, alias):
            try:
                setattr(lib_mod, alias, obj)
            except Exception:
                pass


def _collect_lib_symbols(root_mod, root_name):
    'Collect lib symbols.'
    seen = set()
    _collect_recursive(root_mod, root_name, seen)


def _collect_recursive(mod, prefix, seen):
    'Collect recursive.'
    for name in dir(mod):
        if name.startswith("_"):
            continue
        try:
            obj = getattr(mod, name)
        except Exception:
            continue
        key = f"{prefix}.{name}"
        if id(obj) in seen:
            continue
        seen.add(id(obj))

        _eval_globals_cache[name] = obj
        _eval_globals_cache[key] = obj

        if isinstance(obj, type):
            
            for attr_name in dir(obj):
                if attr_name.startswith("_"):
                    continue
                try:
                    attr_obj = getattr(obj, attr_name)
                    if id(attr_obj) not in seen:
                        seen.add(id(attr_obj))
                        _eval_globals_cache[attr_name] = attr_obj
                        _eval_globals_cache[f"{key}.{attr_name}"] = attr_obj
                except Exception:
                    pass
        elif _is_package_or_module(obj, name):
            try:
                _collect_recursive(obj, key, seen)
            except Exception:
                pass


def _is_package_or_module(obj, name):
    'Is package or module.'
    if isinstance(obj, type(sys)):
        return True
    if hasattr(obj, "__path__"):
        return True
    if hasattr(obj, "__file__") and hasattr(obj, "__name__"):
        return True
    return False


def _eval_param_by_type(param_value, param_type):
    'Eval param by type.'
    if not isinstance(param_value, str):
        return param_value, True

    eval_globals = _get_eval_globals()
    _stripped = param_value.strip()

    if param_type == "code":
        return _eval_code_param(param_value, _stripped, eval_globals)

    
    return _eval_literal_param(_stripped, eval_globals), True


def _eval_code_param(original, stripped, eval_globals):
    'Eval code param.'
    
    result, ok = _try_eval_code(stripped, eval_globals)
    if ok:
        return result, True

    
    fixed_expr = _ast_fix_call(stripped, eval_globals)
    if fixed_expr is not None and fixed_expr != stripped:
        result, ok = _try_eval_code(fixed_expr, eval_globals)
        if ok:
            import warnings
            warnings.warn(f"[eval] AST repair succeeded: {stripped[:80]}... -> {fixed_expr[:80]}...")
            return result, True

    import warnings
    warnings.warn(f"[eval] Code parameter evaluation failed and could not be repaired: {original[:120]}...")
    return original, False


def _try_eval_code(expr, eval_globals):
    'Try eval code.'
    result, ok, _err = _eval_with_lazy_resolve(expr, eval_globals)
    if ok:
        if isinstance(result, str) and _looks_like_code_expr(expr.strip()):
            return result, False
        return result, True
    return None, False


def _ast_fix_call(expr, eval_globals):
    'Ast fix call.'
    try:
        tree = ast.parse(expr, mode='eval')
    except SyntaxError:
        return None

    
    calls_to_fix = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            target = _resolve_callable(node.func, eval_globals)
            if target is not None:
                calls_to_fix.append((node, target))

    if not calls_to_fix:
        return None

    changed = False
    for node, target in calls_to_fix:
        changed |= _drop_invalid_kwargs(node, target)

    if not changed:
        return None

    
    try:
        fixed = ast.unparse(tree)
    except AttributeError:
        fixed = _unparse_expr(tree.body)
    return fixed


def _resolve_callable(func_node, eval_globals):
    'Resolve callable.'
    try:
        if isinstance(func_node, ast.Name):
            obj = eval_globals.get(func_node.id)
            return obj if callable(obj) else None
        elif isinstance(func_node, ast.Attribute):
            
            inner = _resolve_callable(func_node.value, eval_globals)
            if inner is not None and hasattr(inner, func_node.attr):
                return getattr(inner, func_node.attr)
            
            code = ast.unparse(func_node) if hasattr(ast, 'unparse') else _unparse_expr(func_node)
            return eval_globals.get(code)
    except Exception:
        pass
    return None


def _drop_invalid_kwargs(call_node, target):
    'Drop invalid kwargs.'
    try:
        sig = inspect.signature(target)
    except (ValueError, TypeError):
        return False

    
    has_varkw = any(
        p.kind == inspect.Parameter.VAR_KEYWORD
        for p in sig.parameters.values()
    )
    if has_varkw:
        return False

    valid_params = set(sig.parameters.keys())
    
    valid_params.discard('self')
    valid_params.discard('cls')

    new_keywords = []
    changed = False
    for kw in call_node.keywords:
        if kw.arg is None:
            
            new_keywords.append(kw)
        elif kw.arg in valid_params:
            new_keywords.append(kw)
        else:
            changed = True

    if changed:
        call_node.keywords = new_keywords
    return changed


def _unparse_expr(node):
    'Unparse expr.'
    
    return _Unparser().visit(node)


class _Unparser:
    'Unparser.'

    def visit(self, node):
        m = getattr(self, f'_un_{type(node).__name__}', None)
        if m is None:
            
            try:
                return ast.unparse(node)
            except AttributeError:
                return str(node)
        return m(node)

    def _un_Name(self, n): return n.id
    def _un_Constant(self, n):
        if isinstance(n.value, str):
            return repr(n.value)
        return str(n.value) if n.value is not ... else '...'
    def _un_Num(self, n): return str(n.n)
    def _un_Str(self, n): return repr(n.s)
    def _un_Bytes(self, n): return repr(n.s)
    def _un_Attribute(self, n): return f'{self.visit(n.value)}.{n.attr}'
    def _un_Subscript(self, n): return f'{self.visit(n.value)}[{self.visit(n.slice)}]'
    def _un_Index(self, n): return self.visit(n.value)
    def _un_Slice(self, n):
        parts = []
        if n.lower: parts.append(self.visit(n.lower))
        parts.append(':')
        if n.upper: parts.append(self.visit(n.upper))
        if n.step: parts.append(f':{self.visit(n.step)}')
        return ''.join(parts)
    def _un_List(self, n): return f'[{", ".join(self.visit(e) for e in n.elts)}]'
    def _un_Tuple(self, n):
        elts = ', '.join(self.visit(e) for e in n.elts)
        if len(n.elts) == 1: elts += ','
        return f'({elts})'
    def _un_Dict(self, n):
        return '{' + ', '.join(f'{self.visit(k)}: {self.visit(v)}' for k, v in zip(n.keys, n.values)) + '}'
    def _un_Set(self, n): return '{' + ', '.join(self.visit(e) for e in n.elts) + '}'
    def _un_Call(self, n):
        args = [self.visit(a) for a in n.args]
        args += [f'{k.arg}={self.visit(k.value)}' if k.arg else f'**{self.visit(k.value)}' for k in n.keywords]
        return f'{self.visit(n.func)}({", ".join(args)})'
    def _un_Lambda(self, n):
        args = self.visit(n.args)
        return f'lambda {args}: {self.visit(n.body)}'
    def _un_arguments(self, n):
        return ', '.join(a.arg for a in n.args)
    def _un_UnaryOp(self, n):
        ops = {ast.USub: '-', ast.UAdd: '+', ast.Not: 'not ', ast.Invert: '~'}
        return f'{ops.get(type(n.op), "?")}{self.visit(n.operand)}'
    def _un_BinOp(self, n):
        ops = {ast.Add: '+', ast.Sub: '-', ast.Mult: '*', ast.Div: '/', ast.FloorDiv: '//',
               ast.Mod: '%', ast.Pow: '**', ast.LShift: '<<', ast.RShift: '>>',
               ast.BitOr: '|', ast.BitAnd: '&', ast.BitXor: '^'}
        op = ops.get(type(n.op), '?')
        return f'({self.visit(n.left)} {op} {self.visit(n.right)})'
    def _un_Compare(self, n):
        ops = {ast.Eq: '==', ast.NotEq: '!=', ast.Lt: '<', ast.LtE: '<=', ast.Gt: '>', ast.GtE: '>=',
               ast.Is: 'is', ast.IsNot: 'is not', ast.In: 'in', ast.NotIn: 'not in'}
        left = self.visit(n.left)
        parts = []
        for op, comp in zip(n.ops, n.comparators):
            parts.append(f'{ops.get(type(op), "?")} {self.visit(comp)}')
        return f'({left} {" ".join(parts)})'
    def _un_BoolOp(self, n):
        op = ' and ' if isinstance(n.op, ast.And) else ' or '
        return f'({op.join(self.visit(v) for v in n.values)})'
    def _un_IfExp(self, n):
        return f'{self.visit(n.body)} if {self.visit(n.test)} else {self.visit(n.orelse)}'
    def _un_JoinedStr(self, n):
        parts = []
        for v in n.values:
            if isinstance(v, ast.Constant):
                parts.append(str(v.value))
            else:
                parts.append('{' + self.visit(v.value) + '}')
        return "f'" + ''.join(parts) + "'"
    def _un_FormattedValue(self, n): return self.visit(n.value)
    def _un_Starred(self, n): return f'*{self.visit(n.value)}'
    def _un_ListComp(self, n):
        gens = ' '.join(self._un_comprehension(g) for g in n.generators)
        return f'[{self.visit(n.elt)} {gens}]'
    def _un_GeneratorExp(self, n):
        gens = ' '.join(self._un_comprehension(g) for g in n.generators)
        return f'({self.visit(n.elt)} {gens})'
    def _un_comprehension(self, n):
        ifs = ''.join(f' if {self.visit(f)}' for f in n.ifs)
        return f'for {self.visit(n.target)} in {self.visit(n.iter)}{ifs}'


def _eval_literal_param(stripped, eval_globals):
    'Eval literal param.'
    
    if stripped and stripped[0] in "{([":
        try:
            return ast.literal_eval(stripped)
        except (ValueError, SyntaxError):
            try:
                return eval(stripped, eval_globals)
            except Exception:
                return stripped


    if stripped and _is_code_value(stripped):
        result, ok, _err = _eval_with_lazy_resolve(stripped, eval_globals)
        if ok and not isinstance(result, str):
            return result

    
    if stripped and "(" in stripped:
        result, ok, _err = _eval_with_lazy_resolve(stripped, eval_globals)
        if ok and not isinstance(result, str):
            return result

    return stripped


def _looks_like_code_expr(s):
    'Looks like code expr.'
    return "(" in s and ")" in s


class _ApiTimeoutError(Exception):
    'Apitimeouterror.'
    pass


def _run_with_timeout(run_api, timeout, **kwargs):
    'Run with timeout.'
    result = None
    exc = None

    def target():
        nonlocal result, exc
        try:
            result = run_api(**kwargs)
        except Exception as e:
            exc = e

    t = threading.Thread(target=target, daemon=True)
    t.start()
    t.join(timeout=timeout)

    if t.is_alive():
        raise _ApiTimeoutError(f"API execution timed out ({timeout}s)")
    if exc is not None:
        raise exc
    return result


def run_test_cases_v1(K=100, output_path=None):
    'Run test cases v1.'
    api_names = read_file(f"../documentation/lib_api/{lib_name}_APIdef.txt")
    if output_path is None:
        output_path = root_path + f'/documentation/results/{lib_name}_v1_baseline.json'
    page_pattern = output_path.replace('.json', '_{j}.json')

    j = 0
    path = output_path
    
    os.makedirs(os.path.dirname(path), exist_ok=True)

    for i, api_name in enumerate(api_names):
        function_name = filter_samenames(i, api_name, api_names)

        inputs_dict = read_json_api(api_name=api_name, file_path=f"../documentation/api_input/", read_mode="inputs")
        if inputs_dict is None:
            print(f"[Skip] {api_name} has no test input data")
            continue

        run_api = _load_run_api(api_name)
        api_run_results = []
        if not run_api:
            api_run_results.append({
                'test_input': {},
                'function_result': 'Failed to load run_api function',
                'execution_status': "error"
            })
            j, path = save_and_paginate(api_name, api_run_results, path, root_path, lib_name, j, page_pattern)
            continue


        selection_counts = {}
        for param_name, param_info in inputs_dict.items():
            candidate_values = param_info.get("values", []) if isinstance(param_info, dict) else param_info
            if candidate_values:
                selection_counts[param_name] = [0] * len(candidate_values)

        
        last_serialized_input = {}
        last_k = 0
        try:
            for k_idx in range(K):
                assembled = {}

                
                for param_name, param_info in inputs_dict.items():
                    if isinstance(param_info, dict):
                        candidate_values = param_info.get("values", [])
                        param_type = param_info.get("type", "literal")
                    else:
                        candidate_values = param_info
                        param_type = "literal"

                    if not candidate_values:
                        continue

                    counts = selection_counts.get(param_name)
                    if counts is None:
                        continue
                    weights = [1.0 / (c + 1) for c in counts]
                    selected_idx = random.choices(range(len(candidate_values)), weights=weights, k=1)[0]
                    selection_counts[param_name][selected_idx] += 1
                    assembled[param_name] = {"value": candidate_values[selected_idx], "type": param_type}

                serialized_input = {k: safe_serialize(v["value"]) for k, v in assembled.items()}
                last_serialized_input = serialized_input
                last_k = k_idx

                result_entry = {
                    'test_input': serialized_input,
                    'function_result': None,
                    'execution_status': "pending"
                }

                
                evaluated_item = {}
                eval_success = True
                for param_name, entry in assembled.items():
                    try:
                        result, ok = _eval_param_by_type(serialized_input[param_name], entry["type"])
                        if not ok:
                            eval_success = False
                            result_entry['execution_status'] = "eval_failed"
                            result_entry['function_result'] = f"[EVAL_FAILED] Parameter {param_name} cannot be deserialized: {str(serialized_input[param_name])[:200]}"
                            break
                        evaluated_item[param_name] = result
                    except RecursionError:
                        eval_success = False
                        result_entry['execution_status'] = "recursion_bug"
                        result_entry['function_result'] = f"[RECURSION_BUG] Parameter {param_name} eval() exceeded recursion depth"
                        result_entry["bug_category"] = "recursion"
                        result_entry["bug_location"] = f"eval_param:{param_name}"
                        break
                    except Exception as e:
                        eval_success = False
                        result_entry['execution_status'] = "error"
                        result_entry['function_result'] = f"Parameter parsing error ({param_name}): {str(e)}"
                        break

                if not eval_success:
                    api_run_results.append(result_entry)
                    continue

                
                valid_params = _get_function_params(api_name)
                if valid_params is not None:
                    filtered_item = {k: v for k, v in evaluated_item.items() if k in valid_params}
                else:
                    filtered_item = evaluated_item

                
                try:
                    output = _run_with_timeout(run_api, 5, **filtered_item)
                    result_entry['execution_status'] = "success"
                    result_entry['function_result'] = safe_serialize(output)
                except _ApiTimeoutError:
                    result_entry['execution_status'] = "timeout"
                    result_entry['function_result'] = f"[TIMEOUT] API execution exceeded 5 seconds; possible infinite loop or deadlock"
                    result_entry["bug_category"] = "timeout"
                    result_entry["bug_location"] = "api_execution"
                    api_run_results.append(result_entry)
                    print(f"[{api_name}] Case {k_idx+1}/{K} timed out; skipping remaining cases and continuing with the next API")
                    break
                except RecursionError:
                    result_entry['execution_status'] = "recursion_bug"
                    result_entry['function_result'] = f"[RECURSION_BUG] API execution or result serialization exceeded recursion depth; possible cyclic or self-referential structure"
                    result_entry["bug_category"] = "recursion"
                    result_entry["bug_location"] = "api_execution"
                    api_run_results.append(result_entry)
                except Exception as e:
                    result_entry['execution_status'] = "error"
                    try:
                        result_entry['function_result'] = f"{type(e).__name__}: {str(e)}"
                    except Exception as str_exc:
                        result_entry['function_result'] = f"{type(e).__name__}: <exception str() failed>"
                        result_entry["bug_category"] = "library_bug"
                        result_entry["bug_location"] = f"{type(e).__name__}.__str__"
                        result_entry['execution_status'] = "library_bug"
                        result_entry["bug_detail"] = f"Library exception __str__() crashed: {type(str_exc).__name__}: {str_exc}"
                        _save_crash_bug(api_name, result_entry.copy())
                    api_run_results.append(result_entry)
                else:
                    api_run_results.append(result_entry)

        except RecursionError:
            api_run_results.append({
                'test_input': last_serialized_input,
                'function_result': f"[RECURSION_BUG] {api_name} at case {last_k + 1}/{K} recursion crashed the case loop; skipping remaining cases",
                'execution_status': "recursion_bug",
                "bug_category": "recursion",
                "bug_location": "api_loop",
                "crashed_at_iteration": last_k
            })

        
        j, path = save_and_paginate(api_name, api_run_results, path, root_path, lib_name, j, page_pattern)
        print(f"Completed {api_name} API testing (executed {K} times), progress {i+1}/{len(api_names)}")

    
    generate_bug_report(result_path=output_path)
    generate_timeout_bug_report(result_path=output_path)


def _load_paginated_baseline(baseline_path, max_pages=20):
    'Load paginated baseline.'
    v1_baseline = {}
    
    if os.path.exists(baseline_path):
        try:
            with open(baseline_path, "r", encoding="utf-8") as f:
                v1_baseline.update(json.load(f))
        except (json.JSONDecodeError, IOError) as e:
            print(f"[Warning] Failed to read baseline file {baseline_path}: {e}")
    
    base_no_ext = baseline_path.replace('.json', '')
    for j in range(1, max_pages):
        page_path = f"{base_no_ext}_{j}.json"
        if not os.path.exists(page_path):
            break
        try:
            with open(page_path, "r", encoding="utf-8") as f:
                v1_baseline.update(json.load(f))
        except (json.JSONDecodeError, IOError) as e:
            print(f"[Warning] Failed to read paginated file {page_path}: {e}")
    return v1_baseline


def run_test_cases_v2(baseline_path=None, report_path=None):
    'Run test cases v2.'
    if baseline_path is None:
        baseline_path = root_path + f'/documentation/results/{lib_name}_v1_baseline.json'
    if report_path is None:
        report_path = root_path + f'/documentation/results/{lib_name}_diff_report.json'

    print(f"Loading V1 baseline: {baseline_path} ...")
    v1_baseline = _load_paginated_baseline(baseline_path)
    if not v1_baseline:
        raise FileNotFoundError(f"Baseline is empty or missing; record V1 first: {baseline_path}")

    diff_report = []
    total_apis = len(v1_baseline)
    api_idx = 0

    for api_name, cases in v1_baseline.items():
        api_idx += 1
        print(f"Testing API: {api_name} ({len(cases)} cases) [{api_idx}/{total_apis}]")

        
        run_api = _load_run_api(api_name)
        if not run_api:
            print(f"[{api_name}] run_api not found; skipping tests.")
            continue

        
        inputs_dict = read_json_api(api_name=api_name, file_path=f"../documentation/api_input/", read_mode="inputs")

        
        try:
            for idx, case in enumerate(cases):
                inputs_str_dict = case.get('test_input', {})
                v1_result = case.get('function_result')
                v1_status = case.get('execution_status')

                
                evaluated_item = {}
                eval_success = True
                for k, v in inputs_str_dict.items():
                    
                    param_type = "literal"
                    if inputs_dict and k in inputs_dict:
                        param_info = inputs_dict[k]
                        if isinstance(param_info, dict):
                            param_type = param_info.get("type", "literal")

                    try:
                        result, ok = _eval_param_by_type(v, param_type)
                        if not ok:
                            eval_success = False
                            v2_eval_error = f"[EVAL_FAILED] Parameter {k} cannot be deserialized: {str(v)[:200]}"
                            break
                        evaluated_item[k] = result
                    except RecursionError:
                        eval_success = False
                        v2_eval_error = f"[RECURSION_BUG] Parameter {k} eval() exceeded recursion depth"
                        break
                    except Exception as e:
                        eval_success = False
                        v2_eval_error = f"[EVAL_FAILED] Parameter {k} parsing exception: {str(e)[:200]}"
                        break

                if not eval_success:
                    
                    
                    if v1_status in ("eval_failed", "recursion_bug"):
                        
                        pass
                    else:
                        
                        diff_report.append({
                            "api_name": api_name,
                            "case_index": idx,
                            "inputs": inputs_str_dict,
                            "v1_status": v1_status,
                            "v2_status": "eval_failed",
                            "v1_output": v1_result,
                            "v2_output": v2_eval_error,
                            "diff_reason": f"V2 cannot parse input; V1 status={v1_status}"
                        })
                    continue

                
                valid_params = _get_function_params(api_name)
                if valid_params is not None:
                    filtered_item = {k: v for k, v in evaluated_item.items() if k in valid_params}
                else:
                    filtered_item = evaluated_item

                
                v2_result = None
                v2_status = "pending"
                try:
                    output = _run_with_timeout(run_api, 5, **filtered_item)
                    v2_result = safe_serialize(output)
                    v2_status = "success"
                except _ApiTimeoutError:
                    v2_result = f"[TIMEOUT] API execution exceeded 5 seconds; possible infinite loop or deadlock"
                    v2_status = "timeout"
                except RecursionError:
                    v2_result = f"[RECURSION_BUG] API execution or result serialization exceeded recursion depth; possible cyclic or self-referential structure"
                    v2_status = "recursion_bug"
                except Exception as e:
                    try:
                        v2_result = f"{type(e).__name__}: {str(e)}"
                    except Exception as str_exc:
                        v2_result = f"{type(e).__name__}: <exception str() failed> [library_bug: {type(str_exc).__name__}]"
                        _save_crash_bug(api_name, {
                            'function_result': v2_result,
                            'execution_status': "library_bug",
                            "bug_category": "library_bug",
                            "bug_location": f"{type(e).__name__}.__str__",
                            "bug_detail": f"Library exception __str__() crashed: {type(str_exc).__name__}: {str_exc}",
                            "version": "v2"
                        })
                    v2_status = "error"

                
                is_identical, reason = compare_results(v1_result, v2_result, v1_status, v2_status)

                if not is_identical:
                    diff_report.append({
                        "api_name": api_name,
                        "case_index": idx,
                        "inputs": inputs_str_dict,
                        "v1_status": v1_status,
                        "v2_status": v2_status,
                        "v1_output": v1_result,
                        "v2_output": v2_result,
                        "diff_reason": reason
                    })

                if v2_status == "timeout":
                    print(f"[{api_name}] Case {idx+1} timed out; skipping remaining cases and continuing with the next API")
                    break

        except RecursionError:
            print(f"[{api_name}] Recursion crashed the case loop; skipping remaining cases and continuing with the next API")

    
    print("\n" + "=" * 50)
    total_cases = sum(len(cases) for cases in v1_baseline.values())
    os.makedirs(os.path.dirname(report_path), exist_ok=True)
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(diff_report, f, ensure_ascii=False, indent=4)

    if diff_report:
        print(f"Testing complete.{len(diff_report)}/{total_cases} cases have different version behavior.")
        print(f"Difference report saved to: {report_path}")
    else:
        print(f"Tests passed: {total_cases} cases had no observed version behavior differences.")
        print(f"Empty difference report saved to: {report_path}")


# ------------------------------------

# ------------------------------------
def run_test_cases(K=100, mode="auto"):
    'Run test cases.'
    baseline_path = root_path + f'/documentation/results/{lib_name}_v1_baseline.json'
    report_path = root_path + f'/documentation/results/{lib_name}_diff_report.json'

    if mode not in ("auto", "v1", "v2"):
        raise ValueError(f"Unknown test mode: {mode}")

    selected_mode = mode
    if selected_mode == "auto":
        selected_mode = "v2" if os.path.exists(baseline_path) else "v1"

    if selected_mode == "v2":
        print("=" * 50)
        print('[V2 mode] Replay V1 baseline and run differential tests...')
        print("=" * 50)
        run_test_cases_v2(baseline_path=baseline_path, report_path=report_path)
    else:
        base_no_ext = baseline_path.replace(".json", "")
        for page_index in range(20):
            old_path = baseline_path if page_index == 0 else f"{base_no_ext}_{page_index}.json"
            if os.path.exists(old_path):
                os.remove(old_path)
        print("=" * 50)
        print('[V1 mode] Record baseline...')
        print("=" * 50)
        run_test_cases_v1(K=K, output_path=baseline_path)
        
        generate_bug_report(result_path=baseline_path)
