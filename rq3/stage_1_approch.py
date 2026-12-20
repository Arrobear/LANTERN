from config import *
from stage_1_function import *
from generate_prompt import *
import inspect
import sys
import threading

from rq3.seed_integration import decode_input_seed, merge_input_seeds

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
        all_combinations = generate_all_combinations(args)

        json_path = root_path + f'/documentation/conditions/{lib_name}_conditions.json'
        conditions = get_api_conditions(function_name, json_path)
        filtered_combinations = filter_combinations(all_combinations, conditions)

        # ==========================================
        
        # ==========================================
        if not filtered_combinations:
            print(f"[-] API '{function_name}\' has no combinations after filtering; marking for removal.")
            apis_to_remove.add(function_name)
        else:
            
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
    
    client = make_client()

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

        n = 0  
        for arg_combination in arg_combinations:
            prompt_2 = generate_prompt_2(fun_string, arg_combination, api_def, api_doc)
            # prompt_2 = "".join(char for char in str(prompt_2) if char.isprintable() or char in "\n\t")
            
            outputs_text = call_llm_with_retry(
                client, MODEL,
                messages=[
                    {"role": "system", "content": "You are a professional software testing assistant."},
                    {"role": "user", "content": prompt_2},
                ]
            )
            # print(outputs_text)


            #error_tag = handle_output(outputs_text, model_path)
            # print(error_tag)
            if 'False' in outputs_text:
                error_combinations.append(arg_combination)
            
            n += 1
            print(f"API: {function_name} | Progress: {n}/{len(arg_combinations)}")
        # --------------------------------
        path = root_path + f'/documentation/error_combinations/error_{lib_name}_combinations.json'
        append_filtered_combinations_to_json(path, function_name, error_combinations)

        if i >= len(api_names):
            break


def generate_api_boundary(api_names):
    
    client = make_client()

    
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

        if arg_combinations is None or arg_spaces is None:
            add_log(root_path + f"/LANTERN_test/{lib_name}_log.txt", api_name)
            i += 1
            continue

        length_arg_spaces = len(arg_combinations)

        for arg_combination in arg_combinations:
            combinations = arg_combination["combinations"]
            length_combinations = len(combinations)

            
            arg_space = None
            for arg_sp in arg_spaces:
                if arg_sp["id"] == arg_combination["id"]:
                    arg_space = arg_sp
                    break

            if not arg_space:
                continue

            for comb_idx, comb in enumerate(combinations):


                path_type = arg_space["path_type"]
                prompt = generate_prompt_3(api_name, comb, arg_space, conditions["Parameter type"])

                
                outputs_text = call_llm_with_retry(
                    client, MODEL,
                    messages=[
                        {"role": "system", "content": "You are a specialized AI for API boundary analysis and software testing."},
                        {"role": "user", "content": prompt},
                    ]
                )

                
                api_boundary = extract_clean_json(outputs_text)

                new_api_input_boundary = {"path_type": path_type, "api_input": api_boundary}
                api_inputs.append(new_api_input_boundary)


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

        merge_input_seeds(api_name, api_inputs_candidate, arg_dict)

        
        if is_file_too_large(path, max_size_mb=1000):
            j += 1
            path = root_path + f'/documentation/api_input/{lib_name}_inputs_{j}.json'
        save_api_inputs(api_name, api_inputs_candidate, path)
        print(f"Completed{api_name} API input generation, progress {i+1}/{length_api_names}")
        i += 1
    return

#------------------------------------

#------------------------------------
def generate_test_cases(api_names):

    client = make_client()

    
    with open(f"../documentation/lib_api/{lib_name}_APIdef.txt", 'r', encoding='utf-8') as file:
        api_defs = [line.strip() for line in file]

    api_names = read_file(f"../documentation/lib_api/{lib_name}_APIdef.txt")

    j = 0
    path = f"{root_path}/documentation/test_cases/{lib_name}_case_{j}.json"

    for i in range(len(api_names)):
        api_name = api_names[i]
        function_name = filter_samenames(i, api_name, api_names)
        api_def = api_defs[i]

        api_doc = get_doc(function_name)
        prompt_6 = generate_prompt_6(api_name, api_def, api_doc)

        outputs_text = call_llm_with_retry(
            client, MODEL,
            messages=[
                {"role": "system", "content": "You are a specialized AI assistant for generating API test inputs and test cases."},
                {"role": "user", "content": prompt_6},
            ],
            temperature=0.0,
            top_p=1.0,
            seed=42
        )

        case = outputs_text

        if is_file_too_large(path, max_size_mb=1000):
            j += 1
            path = f"{root_path}/documentation/test_cases/{lib_name}_case_{j}.json"

        save_api_inputs(api_name, case, path)
        print(f"Completed {api_name} API test generation, progress {i + 1}/{len(api_names)}")

# api_names = read_file(f"../documentation/{lib_name}_APIdef.txt")
# generate_test_cases(api_names)
#------------------------------------

#------------------------------------
def _extract_run_api_code(case_text):
    'Extract run api code.'
    if case_text is None:
        return None
    
    code_match = re.search(r'```python\n(.*?)\n```', case_text, re.DOTALL)
    if code_match:
        return code_match.group(1)
    
    code_match = re.search(r'```\n(.*?)\n```', case_text, re.DOTALL)
    if code_match:
        return code_match.group(1)
    
    stripped = case_text.strip()
    if stripped.startswith("def "):
        return stripped
    return None


def _load_run_api(api_name):
    'Load run api.'
    case = read_json_api(api_name=api_name, file_path=f"../documentation/test_cases/", read_mode="case")
    if case is None:
        return None
    code_str = _extract_run_api_code(case)
    if code_str is None:
        return None
    local_namespace = {}
    try:
        exec_globals = dict(globals())
        try:
            importlib.import_module(lib_name)
            root_name = lib_name.split(".", 1)[0]
            exec_globals[root_name] = importlib.import_module(root_name)
        except ImportError:
            print(f"[Warning] Cannot import library {lib_name}; run_api may not execute correctly")
        exec(code_str, exec_globals, local_namespace)
        return local_namespace.get("run_api")
    except Exception as e:
        print(f"Parsing {api_name} case code failed: {e}")
        return None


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
            root_name = lib_name.split(".", 1)[0]
            _eval_globals_cache[root_name] = importlib.import_module(root_name)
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
    is_seed, seed_value = decode_input_seed(param_value)
    if is_seed:
        return seed_value, True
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
        print(f"Error: baseline is empty or missing. Record V1 first.")
        return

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
    if diff_report:
        print(f"Testing complete.{len(diff_report)}/{total_cases} cases have different version behavior.")
        os.makedirs(os.path.dirname(report_path), exist_ok=True)
        with open(report_path, "w", encoding="utf-8") as f:
            json.dump(diff_report, f, ensure_ascii=False, indent=4)
        print(f"Difference report saved to: {report_path}")
    else:
        print(f"Tests passed: {total_cases} cases had no observed version behavior differences.")


# ------------------------------------

# ------------------------------------
def run_test_cases(K=100):
    'Run test cases.'
    baseline_path = root_path + f'/documentation/results/{lib_name}_v1_baseline.json'
    report_path = root_path + f'/documentation/results/{lib_name}_diff_report.json'

    if os.path.exists(baseline_path):
        print("=" * 50)
        print('[V2 mode] Found V1 baseline; running differential tests...')
        print("=" * 50)
        run_test_cases_v2(baseline_path=baseline_path, report_path=report_path)
    else:
        print("=" * 50)
        print('[V1 mode] No baseline found; recording V1 baseline...')
        print("=" * 50)
        run_test_cases_v1(K=K, output_path=baseline_path)
        
        generate_bug_report(result_path=baseline_path)
