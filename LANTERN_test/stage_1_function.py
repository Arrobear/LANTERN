from config import *
from generate_prompt import *
from generate_input import *
import os
import time

'API analysis and test generation helpers.'


def call_llm_with_retry(client, model, messages, **kwargs):
    def extract_content(response):
        if isinstance(response, str):
            try:
                parsed = json.loads(response)
            except (TypeError, json.JSONDecodeError):
                return response
            response = parsed

        if isinstance(response, dict):
            choices = response.get("choices") or []
            if choices:
                message = choices[0].get("message") or {}
                return message.get("content")
            return response.get("content")

        choices = getattr(response, "choices", None) or []
        if choices:
            message = getattr(choices[0], "message", None)
            return getattr(message, "content", None)
        return getattr(response, "content", None)

    kwargs.setdefault("timeout", 300)
    if os.environ.get("LANTERN_ABLATION"):
        kwargs.setdefault("temperature", 0.0)
        kwargs.setdefault("top_p", 1.0)
        kwargs.setdefault("seed", 42)
    max_retries = int(os.environ.get("LANTERN_LLM_MAX_RETRIES", "5"))
    if max_retries < 1:
        max_retries = 1
    last_error = None
    from strict_ablation import cached_request, save
    cache_path, cached = cached_request(model, messages, kwargs)
    if cached is not None:
        return cached
    for attempt in range(1, max_retries + 1):
        try:
            response = client.chat.completions.create(
                model=model,
                messages=messages,
                stream=False,
                **kwargs
            )
            content = extract_content(response)
            if content is None:
                raise ValueError("API returned None content, retrying...")
            if isinstance(content, str):
                normalized = content.lstrip().lower()
                if normalized.startswith("<!doctype html") or normalized.startswith("<html"):
                    raise ValueError(
                        "LLM endpoint returned an HTML page instead of model output"
                    )
            if cache_path is not None:
                save(cache_path, {"content": content})
            return content
        except Exception as e:
            last_error = e
            if attempt >= max_retries:
                break
            print(f"[API error] {e}, retrying in 3 seconds ({attempt}/{max_retries})...")
            time.sleep(3)
    raise RuntimeError(f"LLM API failed after {max_retries} attempts: {last_error}")


def get_llm_worker_count(default=4):
    raw_value = os.environ.get("LANTERN_LLM_WORKERS", str(default)).strip()
    try:
        workers = int(raw_value)
    except ValueError:
        workers = default
    return max(1, workers)


def get_llm_combination_batch_size(default=64):
    raw_value = os.environ.get(
        "LANTERN_LLM_COMBINATION_BATCH_SIZE",
        str(default),
    ).strip()
    try:
        batch_size = int(raw_value)
    except ValueError:
        batch_size = default
    return max(1, batch_size)


def get_max_param_combinations(default=256):
    raw_value = os.environ.get("LANTERN_MAX_PARAM_COMBINATIONS", str(default)).strip()
    try:
        limit = int(raw_value)
    except ValueError:
        limit = default
    return max(1, limit)


def get_max_boundary_combinations_per_path(default=4):
    raw_value = os.environ.get(
        "LANTERN_MAX_BOUNDARY_COMBINATIONS_PER_PATH",
        str(default),
    ).strip()
    try:
        limit = int(raw_value)
    except ValueError:
        limit = default
    return max(1, limit)


def _dedupe_combinations(combinations):
    result = []
    seen = set()
    for combination in combinations:
        key = tuple(combination)
        if key in seen:
            continue
        seen.add(key)
        result.append(combination)
    return result


def generate_bounded_parameter_combinations(args, conditions, max_combinations=None):
    args = list(args or [])
    conditions = conditions or {}
    max_combinations = max_combinations or get_max_param_combinations()
    mandatory = [
        parameter
        for parameter in conditions.get("Mandatory Parameters", [])
        if parameter in args
    ]
    optional = [parameter for parameter in args if parameter not in mandatory]

    full_count = 2 ** len(optional)
    if full_count <= max_combinations:
        combinations = []
        for r in range(0, len(optional) + 1):
            for selected in itertools.combinations(optional, r):
                combinations.append(mandatory + list(selected))
        return _dedupe_combinations(combinations)

    combinations = [mandatory]
    for parameter in optional:
        combinations.append(mandatory + [parameter])
    for left, right in itertools.combinations(optional, 2):
        combinations.append(mandatory + [left, right])

    for group in conditions.get("Mandatory Coexistence Parameters", []):
        group_params = [parameter for parameter in group if parameter in args]
        if group_params:
            combinations.append(
                mandatory
                + [parameter for parameter in group_params if parameter not in mandatory]
            )
    combinations.append(mandatory + optional)

    return _dedupe_combinations(combinations)[:max_combinations]


def select_representative_combinations(combinations, max_combinations=None):
    max_combinations = (
        max_combinations or get_max_boundary_combinations_per_path()
    )
    deduped = _dedupe_combinations(combinations or [])
    if len(deduped) <= max_combinations:
        return deduped

    selected = []
    seen = set()

    def add_combination(combination):
        key = tuple(combination)
        if key in seen:
            return
        if len(selected) >= max_combinations:
            return
        seen.add(key)
        selected.append(combination)

    ordered = sorted(deduped, key=lambda item: (len(item), tuple(item)))
    add_combination(ordered[0])
    add_combination(ordered[-1])

    for combination in deduped:
        add_combination(combination)
        if len(selected) >= max_combinations:
            break

    return selected


def filter_apidocument(api_doc):
    
    if lib_name == "torch":
        pattern_0 = r':class:`~(.*?)` for more'
        match_0 = re.search(pattern_0, api_doc)

        pattern_1 = r'See :class:`~(.*?)`'
        match_1 = re.search(pattern_1, api_doc)

        pattern_2 = r'See :class:`(.*?)` for details'
        match_2 = re.search(pattern_2, api_doc)

        pattern_3 = r'Alias of :func:`(.*?)`'
        match_3 = re.search(pattern_3, api_doc)

        pattern_4 = r'of :meth:`(.*?)`'
        match_4 = re.search(pattern_4, api_doc)

        pattern_5 = r'Alias for :func:`(.*?)`'
        match_5 = re.search(pattern_5, api_doc)

        if match_0:
            return match_0.group(1)  
        elif match_1:
            return match_1.group(1)
        elif match_2:
            return match_2.group(1)
        elif match_3:
            return match_3.group(1)
        elif match_4:
            return match_4.group(1)
        elif match_5:
            return match_5.group(1)
        return None  
    elif lib_name == "tf":
        pattern_0 = r':class:`~(.*?)` for more'
        match_0 = re.search(pattern_0, api_doc)


def get_doc(function_name: str) -> str:
    'Get doc.'
    if not function_name or not isinstance(function_name, str):
        return 'Error: input must be a non-empty string.'

    if USE_SOURCE_RESOLVER:
        from source_resolver import get_docstring_from_source
        doc = get_docstring_from_source(function_name, lib_gitname)
        if doc:
            return doc
        return None

    parts = function_name.split('.')
    
    
    for i in range(len(parts), 0, -1):
        module_name = '.'.join(parts[:i])
        try:
            
            obj = importlib.import_module(module_name)
            
            
            parent_obj = None
            
            
            for attr in parts[i:]:
                parent_obj = obj
                obj = getattr(obj, attr)
            
            
            doc = inspect.getdoc(obj)
            if not doc and hasattr(obj, '__doc__'):
                doc = obj.__doc__
            
            
            if not doc and parent_obj is not None and inspect.isclass(parent_obj):
                doc = inspect.getdoc(parent_obj)
                if not doc and hasattr(parent_obj, '__doc__'):
                    doc = parent_obj.__doc__
                # if doc:
                

            if doc:
                return doc
            else:
                
                return None
            
        except (ImportError, AttributeError):
            
            continue
        except Exception as e:
            
            print(f"Error while extracting \'{function_name}\': exception: {str(e)}")
            return None
            
    print(f"Error: API not found: \'{function_name}\'. Check the API name and install the target library in the environment.")        
    return None


def clean_undocumented_apis_from_file(file_path):
    'Clean undocumented apis from file.'
    if not os.path.exists(file_path):
        print(f"[-] Error: file not found: {file_path}")
        return


    api_names = read_file(file_path)
    
    valid_api_names = set()
    removed_count = 0

    print(f"[*] Validating {lib_name} API documentation; entries: {len(api_names)}...")

    
    for api_name in api_names:
        doc = get_doc(api_name)
        if doc is None:
            print(f"[-] API '{api_name}\': no documentation found; removing API.")
            removed_count += 1
        else:
            valid_api_names.add(api_name)

    
    if removed_count > 0:
        with open(file_path, 'r', encoding='utf-8') as f:
            original_lines = f.readlines()
            
        valid_lines_to_write = []
        for line in original_lines:
            original_str = line.strip()
            if not original_str:
                continue
            
            
            current_clean_name = original_str.split('(')[0]
            
            
            if current_clean_name in valid_api_names:
                valid_lines_to_write.append(original_str)

        
        with open(file_path, 'w', encoding='utf-8') as f:
            for valid_line in valid_lines_to_write:
                f.write(f"{valid_line}\n")
                
        print(f"[*] Cleanup complete; removed {removed_count} undocumented APIs. Remaining valid APIs: {len(valid_lines_to_write)}.")
    else:
        print(f"[*] Validation complete: all APIs have documentation; source file unchanged.")


def extract_parameters_torch(api_doc, api_def):
    
    if len(api_doc) > len(api_def):
        new_api_doc = api_doc[:len(api_def)+100]
    else:
        new_api_doc = api_doc
    
    match = re.search(r'\((.*?)\)', new_api_doc)
    
    if not match:
        match_1 = re.search(r'\((.*?)\)', api_def)
        param_str = match_1.group(1)
        
        parameters = [p.strip().split('=')[0] for p in param_str.split(',')]
        for i in parameters:
            if i == '*':
                parameters.remove(i)
        return parameters
    else:
        param_str = match.group(1)
        
        parameters = [p.strip().split('=')[0] for p in param_str.split(',')]
        for i in parameters:
            if i == '*':
                parameters.remove(i)
        return parameters


def extract_parameters_tf(api_doc, api_def):
    
    #tf↓
    #pattern = r'Args:\n(.*?)(?=\n\n|\n\w+:|$)'
    #torch↓
    if "Args:" in api_doc:
        pattern = r'Args:\n(.*?)(?=\n\w+:|Returns:|$)'
        args_section = re.search(pattern, api_doc, re.DOTALL)
        
        if not args_section:
            return []
        
        
        param_lines = args_section.group(1).split('\n')
        #for i in param_lines:
            #print(i)

        parameters = []
        
        for line in param_lines:
            
            param_match = re.match(r'^\s*(\w+)\s*:', line.strip())
            if param_match:
                parameters.append(param_match.group(1))
        
        return parameters
    else:
        
        param_str = api_def.split('(')[1].split(')')[0]
        parameters = [p.strip().split('=')[0] for p in param_str.split(',')]
        for i in parameters:
            if i == '*':
                parameters.remove(i)
        return parameters


def get_all_parameters(api_name: str):
    json_filename = path = root_path + f'/documentation/conditions/{lib_name}_conditions.json'

    current_dir = os.path.dirname(os.path.abspath(__file__))
    json_path = os.path.join(current_dir, "conditions", json_filename)
    
    with open(json_path, 'r', encoding='utf-8') as file:
        data = json.load(file)
    
    if api_name not in data:
        print(f"[Info] API \'{api_name}\' not found in conditions; skipping")
        return []
    
    if "Parameter type" not in data[api_name]:
        return []
    
    
    return list(data[api_name]["Parameter type"].keys())
    
    
    # return [p for p in params if p != "self"]
    # api_doc = get_doc(fun_string)


    # if lib_name == "torch":
    #     return extract_parameters_torch(api_doc, api_def)
    # elif lib_name == "tf":
    #     return extract_parameters_tf(api_doc, api_def)


def extract_signature_parameters(api_def):
    """Extract parameter names and required parameters from an API definition."""
    start = api_def.find("(")
    end = api_def.rfind(")")
    if start == -1 or end <= start:
        return [], []

    parameter_text = api_def[start + 1:end]
    try:
        tree = ast.parse(f"def _lantern_signature({parameter_text}):\n    pass\n")
        arguments = tree.body[0].args
        positional = list(getattr(arguments, "posonlyargs", [])) + list(arguments.args)
        names = [arg.arg for arg in positional]
        positional_required_count = len(positional) - len(arguments.defaults)
        required = [arg.arg for arg in positional[:positional_required_count]]

        if arguments.vararg is not None:
            names.append(arguments.vararg.arg)
        for arg, default in zip(arguments.kwonlyargs, arguments.kw_defaults):
            names.append(arg.arg)
            if default is None:
                required.append(arg.arg)
        if arguments.kwarg is not None:
            names.append(arguments.kwarg.arg)
        return names, required
    except SyntaxError:
        names = []
        for fragment in parameter_text.split(","):
            candidate = fragment.strip().lstrip("*")
            if not candidate or candidate == "/":
                continue
            candidate = candidate.split("=", 1)[0].split(":", 1)[0].strip()
            if candidate.isidentifier():
                names.append(candidate)
        return names, []


def generate_all_combinations(args):
    if not args:
        return [[]]
    all_combinations = []
    for r in range(1, len(args) + 1):
        combinations = itertools.combinations(args, r)
        all_combinations.extend([list(comb) for comb in combinations])
    return all_combinations


def filter_combinations(combinations, conditions):
 
    
    mandatory_params = conditions.get('Mandatory Parameters', [])
    exclusive_groups = conditions.get('Mutually Exclusive Parameter Pairs', [])
    coexistence_groups = conditions.get('Mandatory Coexistence Parameters', [])

    filtered = []
    
    for combo in combinations:
        
        if mandatory_params:
            if mandatory_params and not all(param in combo for param in mandatory_params):
                continue


        def filter_exclusive_combinations(param_combinations, exclusive_pairs):
            param_set = set(param_combinations)
            for pair in exclusive_pairs:
                if all(p in param_set for p in pair):
                    return False
            return True
        if not filter_exclusive_combinations(combo, exclusive_groups):
            continue


        meets_coexistence = all(
            all(param in combo for param in group)
            for group in coexistence_groups
            )
        
        if not meets_coexistence:
            continue
        
        filtered.append(combo)
    
    return filtered


def read_file(file_path):
    api_names = []

    with open(file_path, 'r', encoding='utf-8') as file:
        lines = [line.strip() for line in file]
    for i in lines:
        pattern = r"^[^(]*"
        match = re.match(pattern, i)
        api_names.append(match.group() if match else None)

    return api_names


def append_api_condition_to_json(path, fun_string, new_data):
    
    if not new_data:
        condition_dict = {}
    elif isinstance(new_data, dict):
        condition_dict = new_data
    else:
        try:
            
            condition_dict = json.loads(new_data)
        except (json.JSONDecodeError, TypeError):
            print(f"[Error] Cannot parse {fun_string} data format")
            return

    
    directory = os.path.dirname(path)
    if directory and not os.path.exists(directory):
        os.makedirs(directory, exist_ok=True)

    
    data = {}
    if os.path.exists(path):
        try:
            
            if os.path.getsize(path) > 0:
                with open(path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
        except json.JSONDecodeError:
            
            print(f"[Warning] {path} file is invalid; initialized an empty dictionary")
            data = {}

    
    data[fun_string] = condition_dict

    
    try:
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=4, ensure_ascii=False)
    except Exception as e:
        print(f"[Error] Failed to write file: {e}")


def get_api_conditions(fun_string, file_path):
    try:
        with open(file_path, 'r', encoding='utf-8') as f:
            data = json.load(f)

        
        return data.get(fun_string, None)

    except (FileNotFoundError, json.JSONDecodeError) as e:
        # add_log(f"Error reading file: {e}")
        print(f"Error reading file: {e}")
        return None


def add_log(path, log):
    
    file_path = path
    
    
    os.makedirs(os.path.dirname(file_path), exist_ok=True)
    
    
    with open(file_path, "a", encoding="utf-8") as f:
        print(log)  
        print(log, file=f)  


def local_add_log(log):
    with open(os.path.join(root_path, 'documentation', f'local_{lib_name}_filter_log.txt'), "a", encoding="utf-8") as f:
        print(log)  
        print(log, file=f)  


def append_filtered_combinations_to_json(path, fun_string, new_data):
    
    
    if os.path.exists(path):
        with open(path, 'r', encoding='utf-8') as f:
            try:
                data = json.load(f)
            except json.JSONDecodeError:
                data = {}
    else:
        data = {}

    
    data[fun_string] = new_data

    
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(data, f, indent=4, ensure_ascii=False)


def is_file_too_large(file_path, max_size_mb=10):
    'Is file too large.'
    try:
        if not os.path.exists(file_path):
            return False
            
        file_size = os.path.getsize(file_path)  
        file_size_mb = file_size / (1024 * 1024)  
        
        return file_size_mb > max_size_mb
        
    except Exception as e:
        print(f"Error checking file size: {e}")
        return False


def handle_output(text: str, model_path: str):
    if model_path == "meta-llama/Meta-Llama-3-70B-Instruct":
        target = "  6.Notions:\n    Only output the json content of the example in the output format, do not add explanations.assistant\n"
        start_index = text.find(target) + len(target)
        json_content = text[start_index:].strip()
        try:
            return json_content
        except json.JSONDecodeError as e:
            return None
    if "DeepSeek-R1-Distill-Qwen-32B" in model_path:
        end_tag = "</think>"
        if end_tag not in text:
            print("[-] Error: missing '</think>' tag; cannot extract JSON content.")
            return None

        
        after_think = text.split(end_tag, 1)[1].strip()
        for i in range(len(after_think)-1, -1, -1):
            if after_think[i] == '}':
                
                return after_think[:i+1]

        try:
            return after_think
        except json.JSONDecodeError as e:
            return None


def extract_clean_list(outputs_text: str) -> list:
    'Extract clean list.'
    text = outputs_text.strip()
    if not text:
        return []

    try:
        
        tree = ast.parse(text, mode='eval')
    except SyntaxError as e:
        
        return [f"SyntaxError_during_parsing: {e}"]

    
    if not isinstance(tree.body, ast.List):
        return [f"TypeError: Expected list, got {type(tree.body).__name__}"]

    def to_json_safe(node):
        'To json safe.'
        
        if isinstance(node, ast.Constant):
            val = node.value
            
            if isinstance(val, (str, int, float, bool, type(None))):
                
                if isinstance(val, float) and (math.isinf(val) or math.isnan(val)):
                    return str(val)
                return val
            
            return repr(val)
        
        
        elif isinstance(node, (ast.List, ast.Tuple)):
            return [to_json_safe(elt) for elt in node.elts]
        
        
        elif isinstance(node, ast.Dict):
            safe_dict = {}
            for k, v in zip(node.keys, node.values):
                
                safe_key = str(to_json_safe(k)) if k is not None else "null"
                safe_dict[safe_key] = to_json_safe(v)
            return safe_dict


        else:
            try:
                return ast.unparse(node)
            except Exception:
                return "<Unparseable_AST_Node>"

    
    return [to_json_safe(elt) for elt in tree.body.elts]


def extract_clean_json(text: str):
    
    end_tag = "</think>"
    if end_tag in text:
        after = text.split(end_tag, 1)[1].strip()
    else:
        after = text.strip()

    
    start = after.find("{")
    if start == -1:
        return None
    
    
    end = after.rfind("}")
    if end == -1 or end < start:
        return None
    
    json_str = after[start:end+1]

    
    def replace_keep_quotes(m):
        s = m.group(0)
        if s.startswith('"') or s.startswith("'"):
            return s
        s = re.sub(r'\bNone\b', 'null', s)
        s = re.sub(r'\bTrue\b', 'true', s)
        s = re.sub(r'\bFalse\b', 'false', s)
        return s

    
    json_str = re.sub(r'("[^"\\]*(?:\\.[^"\\]*)*"|\'[^\'\\]*(?:\\.[^\'\\]*)*\'|[^"\']+)', replace_keep_quotes, json_str)

    
    try:
        data = json.loads(json_str)
    except json.JSONDecodeError:
        
        try:
            from json_repair import repair_json
            json_str = repair_json(json_str)
            data = json.loads(json_str)
        except Exception:
            
            try:
                
                open_braces = json_str.count('{')
                close_braces = json_str.count('}')
                if open_braces > close_braces:
                    json_str += '}' * (open_braces - close_braces)
                data = json.loads(json_str)
            except:
                return None

    
    if isinstance(data, dict) and "constraints" in data:
        if isinstance(data["constraints"], list):
            data["constraints"] = list(dict.fromkeys(data["constraints"]))

    return data

def balance_json_braces(fragment: str) -> str:
    'Balance json braces.'
    balance = 0
    end_index = -1

    for i, ch in enumerate(fragment):
        if ch == "{":
            balance += 1
        elif ch == "}":
            balance -= 1

        
        if balance == 0 and i > 0:
            end_index = i
            break

    
    if end_index == -1:
        return fragment + "}" * balance
    else:
        return fragment[:end_index + 1]


def trim_after_last_brace(s: str) -> str:
    'Trim after last brace.'
    last = s.rfind("}")
    if last != -1:
        return s[:last + 1]
    return s


def force_fix_json(s: str) -> str:
    'Force fix json.'
    s = trim_after_last_brace(s)

    
    open_count = s.count("{")
    close_count = s.count("}")

    if close_count < open_count:
        s += "}" * (open_count - close_count)

    return s


def generate_input(prompt, tokenizer, model):
    inputs = tokenizer.apply_chat_template(
        prompt,
        return_tensors="pt",
        truncation=True,
        max_length=4096,
        #padding = "max_length"
        padding=True
    )
    return inputs

def generate_output(inputs, model, tokenizer):
    outputs = model.generate(
        inputs,
        max_new_tokens=2048,  
        do_sample=False,      
        temperature=1.0,     
        top_p=1.0,
        eos_token_id=tokenizer.eos_token_id,
        pad_token_id=tokenizer.pad_token_id
    )
    return outputs


def filter_samenames(i ,fun_string, api_names):
    if lib_name == "torch":
        if fun_string in torch_samename_list:
            if api_names[i+3] == fun_string:
                function_name = fun_string + "_" + str(4)
            elif api_names[i+2] == fun_string:
                function_name = fun_string + "_" + str(3)
            elif api_names[i+1] == fun_string:
                function_name = fun_string + "_" + str(1)
            else:
                function_name = fun_string+ "_" + str(2)
        else:
            function_name = fun_string
    else:
        function_name = fun_string
    return function_name

def get_all_combinations_from_json(api_name, j):
    
    k = j
    while True:
        try:
        
            with open(root_path + f'/documentation/arg_combinations/{lib_name}_combinations_{k}.json', 'r', encoding='utf-8') as f:
                data = json.load(f)


            args_combinations = data.get(api_name)

        except (KeyError, FileNotFoundError):
            return False

        if args_combinations == None:
            k += 1
            continue
        else:
            return args_combinations, k


def extract_invalid_parameter_combinations():
    
    file_path = os.path.join(root_path, 'documentation', 'error_combinations', f'{lib_name}_log.txt')
    pattern = 'tf\\.keras\\.optimizers\\.Ftrl parameter combination (.*?) may be invalid'

    result = []
    
    try:
        with open(file_path, 'r', encoding='utf-8') as file:
            content = file.read()
            
            
            for match in re.finditer(pattern, content, re.DOTALL):
                
                params_str = match.group(1)
                array = eval(params_str)
                result.append(array)

    except FileNotFoundError:
        print(f"Error: file {file_path} not found")
    except Exception as e:
        print(f"Error reading file: {e}")
    
    return result


#-------------------------------------

#-------------------------------------
def read_json_api(api_name, file_path, read_mode):
    patterns_by_mode = {
        "combination": [f"{lib_name}_combinations_*.json"],
        "error_combinations": [f"error_{lib_name}_combinations.json"],
        "arg_space": [f"{lib_name}_arg_space_*.json"],
        "src_code": [f"{lib_name}_api_sources.json"],
        "conditions": [f"{lib_name}_conditions.json"],
        "boundary": [
            f"cut_{lib_name}_boundary_*.json",
            f"{lib_name}_boundary_*.json",
        ],
        "default_input": [f"{lib_name}_default_inputs_*.json"],
        "inputs": [f"{lib_name}_inputs_*.json"],
        "case": [f"{lib_name}_case_*.json"],
        "cut_combination": [f"{lib_name}_cut_combinations_*.json"],
    }
    patterns = patterns_by_mode.get(read_mode)
    if patterns is None:
        return None

    source_path = Path(file_path)
    if source_path.suffix == ".json":
        candidates = [source_path]
    else:
        candidates = []
        for pattern in patterns:
            candidates.extend(source_path.glob(pattern))

    def page_number(path):
        match = re.search(r"_(\d+)\.json$", path.name)
        return int(match.group(1)) if match else -1

    for path in sorted(set(candidates), key=lambda item: (page_number(item), item.name)):
        try:
            with open(path, "r", encoding="utf-8") as file:
                data = json.load(file)
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            continue
        if isinstance(data, dict) and api_name in data:
            return data[api_name]
    return None

# =========================================

# =========================================
def _deep_merge(existing, new):
    'Deep merge.'
    if isinstance(existing, dict) and isinstance(new, dict):
        for k, v in new.items():
            if k in existing:
                existing[k] = _deep_merge(existing[k], v)
            else:
                existing[k] = v
        return existing
    elif isinstance(existing, list) and isinstance(new, list):
        for item in new:
            if item not in existing:
                existing.append(item)
        return existing
    else:
        return new


def save_api_inputs(api_name, api_inputs, save_path):
    'Save api inputs.'
    
    if not os.path.exists(save_path):
        dir_path = os.path.dirname(save_path)
        if dir_path and not os.path.exists(dir_path):
            os.makedirs(dir_path, exist_ok=True)
        with open(save_path, "w", encoding="utf-8") as f:
            json.dump({}, f, indent=4, ensure_ascii=False)
        print(f"[Created] New file: {save_path}")

    
    with open(save_path, "r", encoding="utf-8") as f:
        try:
            all_data = json.load(f)
        except json.JSONDecodeError:
            all_data = {}

    
    if api_name in all_data:
        all_data[api_name] = _deep_merge(all_data[api_name], api_inputs)
    else:
        all_data[api_name] = api_inputs

    
    all_data = _clean_surrogates(all_data)
    with open(save_path, "w", encoding="utf-8") as f:
        json.dump(all_data, f, indent=4, ensure_ascii=False)


def _clean_surrogates(obj):
    'Clean surrogates.'
    if isinstance(obj, str):
        return ''.join(
            c if ord(c) < 0xD800 or ord(c) > 0xDFFF else '�'
            for c in obj
        )
    elif isinstance(obj, dict):
        return {k: _clean_surrogates(v) for k, v in obj.items()}
    elif isinstance(obj, list):
        return [_clean_surrogates(v) for v in obj]
    return obj


# =========================================

# =========================================


def generate_complex_param(api_name, param_name, param_info, constraints, model, tokenizer):
    'Generate complex param.'
    api_doc = get_doc(api_name)
    prompt = generate_prompt_5(api_name, param_name, param_info, constraints, api_doc)
    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token  
    inputs = generate_input(prompt, tokenizer, model)

    
    inputs = inputs.to(next(model.parameters()).device)

    outputs = generate_output(inputs, model, tokenizer)
    
    outputs_text = tokenizer.decode(outputs[0], skip_special_tokens=True)
    
    complex_input = extract_clean_json(outputs_text, model_path)
    complex_input = json.loads(complex_input)
    complex_input_list = complex_input["test_values"]
    samples = [f"{param_name}={v}" for v in complex_input_list]
    return samples


# -------------------------------------------------------

# -------------------------------------------------------
# -------------------------------------------------------
#check_constraints()
# -------------------------------------------------------
def check_constraints(combo_dict, constraints, default_inputs):
    'Check constraints.'
    if not constraints:
        return True
        
    merged_inputs = {**default_inputs, **combo_dict}
    
    env = {}
    for k, v in merged_inputs.items():
        if isinstance(v, str):
            if v == "null" or v == "None":
                env[k] = None
            elif v == "True":
                env[k] = True
            elif v == "False":
                env[k] = False
            else:
                try:
                    _eval_ns = {"torch": torch} if "torch" in sys.modules else {}
                    env[k] = eval(v, _eval_ns)
                except Exception:
                    env[k] = v
        else:
            env[k] = v
            
    
    for constraint in constraints:
        try:
            
            _eval_ns = {"torch": torch} if "torch" in sys.modules else {}
            result = eval(constraint, _eval_ns, env)
            
            if not result:
                return False
        except Exception as e:


            continue
            
    return True


def convert_list_to_dict_list(data_list):
    'Convert list to dict list.'
    import ast

    def parse_assignment(expr: str):
        'Parse assignment.'
        if "=" not in expr:
            raise ValueError("Expression must contain '='")

        key, value = expr.split("=", 1)
        key = key.strip()
        value = value.strip()

        return {key: value}

    result = []
    for tup in data_list:
        item_dict = {}
        for expr in tup:
            
            parsed = parse_assignment(expr)
            item_dict.update(parsed)
        result.append(item_dict)
    
    return result


def generate_test_inputs_from_api_boundaries(api_name, api_boundaries, model=None, tokenizer=None, default_inputs=None):
    'Generate test inputs from api boundaries.'
    params = api_boundaries.get("params", {})
    constraints = api_boundaries.get("constraints", [])
    if default_inputs is None:
        default_inputs = {}

    
    candidate_dict = {}
    for param_name, param_info in params.items():
        param_input = generate_sample_param(api_name, param_name, param_info)
        if param_input == "complex":
            
            candidate_dict[param_name] = generate_complex_param(api_name, param_name, param_info, constraints, model, tokenizer)
        else:
            candidate_dict[param_name] = param_input

    
    keys = list(candidate_dict.keys())
    all_combos_tuples = list(itertools.product(*[candidate_dict[k] for k in keys]))

    
    valid_inputs = []
    i = 1
    length = len(all_combos_tuples)
    for combo_tuple in all_combos_tuples:
        print(f"Case {i}/{length}")
        i += 1
        
        
        combo_dict = dict(zip(keys, combo_tuple))
        
        if check_constraints(combo_dict, constraints, default_inputs):
            
            valid_inputs.append(combo_dict)

    
    return valid_inputs


def convert_input_to_string(params):
    """Convert all Tensors in params to torch.randn string expressions."""
    stringified = {}
    for k, v in params.items():
        if "torch" in sys.modules and isinstance(v, torch.Tensor):
            shape = tuple(v.shape)
            dtype = str(v.dtype)
            
            if dtype == "torch.float32":
                stringified[k] = f"torch.randn{shape}"
            else:
                stringified[k] = f"torch.randn{shape}, dtype={dtype}"
        else:
            stringified[k] = v
    return stringified

def execute_api_template(run_api_func, test_inputs, log_path="error_log.json",
                         timeout_s=30, perf_time_threshold=5.0, mem_threshold_gb=8):
    'Execute api template.'

    results = {
        "crash": [],
        "numerical": [],
        "performance": []
    }

    def record_issue(issue_type, input_data, err_msg):
        
        safe_input = convert_input_to_string(input_data)
        results[issue_type].append({
            "input": safe_input,
            "error": err_msg
        })

    def get_memory_usage_gb():
        process = psutil.Process(os.getpid())
        return process.memory_info().rss / (1024 ** 3)

    for i, params in enumerate(test_inputs):
        if "torch" in sys.modules:
            torch.cuda.empty_cache()
        gc.collect()
        start_mem = get_memory_usage_gb()
        start_time = time.time()

        try:
            
            result = run_api_func(**params)
            elapsed = time.time() - start_time
            end_mem = get_memory_usage_gb()

            
            if elapsed > perf_time_threshold or (end_mem - start_mem) > mem_threshold_gb:
                record_issue("performance", params,
                             f"Runtime {elapsed:.2f}s, MemDelta {end_mem - start_mem:.2f} GB")

            
            def has_nan_or_inf(t):
                if "torch" in sys.modules:
                    return isinstance(t, torch.Tensor) and (torch.isnan(t).any() or torch.isinf(t).any())
                return False

            if "torch" in sys.modules and isinstance(result, torch.Tensor):
                if has_nan_or_inf(result):
                    record_issue("numerical", params, "NaN or Inf in output")
            elif isinstance(result, (tuple, list)):
                for r in result:
                    if has_nan_or_inf(r):
                        record_issue("numerical", params, "NaN or Inf in tuple output")
                        break

        except RuntimeError as e:
            err_msg = str(e)
            if "CUDA" in err_msg or "device-side assert" in err_msg or "out of memory" in err_msg:
                record_issue("crash", params, f"CUDA-related crash: {err_msg}")
            else:
                record_issue("crash", params, f"RuntimeError: {err_msg}")

        except KeyboardInterrupt:
            print("⛔️ Interrupted by user.")
            break

        except Exception:
            record_issue("crash", params, traceback.format_exc())

        
        elapsed = time.time() - start_time
        if elapsed > timeout_s:
            record_issue("performance", params, f"Timeout: exceeded {timeout_s}s")

    
    with open(log_path, "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2, ensure_ascii=False)

    print(f"\n⚠️  Error log written to {log_path}")
    for k, v in results.items():
        print(f"  {k.upper():12s}: {len(v)} cases")

    return results


def keep_min_max_per_pattern(arg_combinations, error_combinations, filter_params):
    'Keep min max per pattern.'
    filter_params = list(filter_params)  
    error_set = {tuple(c) for c in error_combinations or []}

    
    valid = [c for c in arg_combinations if tuple(c) not in error_set]

    # pattern(tuple[bool]) -> (min_size, min_comb), (max_size, max_comb)
    best = {}

    def pattern_of(cset):
        return tuple(p in cset for p in filter_params)

    for comb in valid:
        cset = set(comb)
        pat = pattern_of(cset)
        size = len(cset)

        if pat not in best:
            best[pat] = {
                "min": (size, comb),
                "max": (size, comb)
            }
        else:
            if size < best[pat]["min"][0]:
                best[pat]["min"] = (size, comb)
            if size > best[pat]["max"][0]:
                best[pat]["max"] = (size, comb)

    
    result = []
    seen = set()

    for pat in product([False, True], repeat=len(filter_params)):
        if pat not in best:
            continue

        min_comb = best[pat]["min"][1]
        max_comb = best[pat]["max"][1]

        for c in (min_comb, max_comb):
            t = tuple(c)
            if t not in seen:
                seen.add(t)
                result.append(c)

    return result


def cut_combinations(api_names):

    
    def extract_filter_params(conjuncts, all_param):
        filter_params = set()
        for conjunct in conjuncts:
            for param in all_param:
                if param in conjunct:
                    filter_params.add(param)
        return filter_params

    if lib_name != "torch":
        
        
        j = 0
        path = root_path + f"/documentation/arg_combinations/{lib_name}_cut_combinations_{j}.json"
        length_api_names = len(api_names)
        for i in range(0, length_api_names):
            api_name = filter_samenames(i, api_names[i], api_names)
            condition = read_json_api(api_name=api_name, file_path=f"../documentation/conditions/", read_mode="conditions")
            # print(condition)
            if not condition:
                # print(11111111111111111111)
                continue
            all_param = []
            for key in condition["Parameter type"]:
                all_param.append(key)
            arg_combinations = read_json_api(api_name=api_name, file_path=f"../documentation/arg_combinations/", read_mode="combination")
            error_combinations = read_json_api(
                api_name=api_name,
                file_path="../documentation/error_combinations/",
                read_mode="error_combinations",
            )
            arg_spaces = read_json_api(api_name=api_names[i], file_path=f"../documentation/arg_space/", read_mode="arg_space")
            if arg_combinations is None or arg_spaces is None:
                continue
            if error_combinations is None:
                error_combinations = []
        
            cut_combination = []

            for arg_space in arg_spaces:
                space_id = arg_space.get("id")
                conjuncts = arg_space.get("conjuncts", [])

                
                filter_params = extract_filter_params(conjuncts, all_param)

                space_combinations = keep_min_max_per_pattern(
                    arg_combinations=arg_combinations,
                    error_combinations=error_combinations,
                    filter_params=filter_params
                )
                original_count = len(space_combinations)
                space_combinations = select_representative_combinations(
                    space_combinations
                )
                if original_count > len(space_combinations):
                    print(
                        f"[Combination pruning] {api_name} {space_id}: "
                        f"{original_count} -> {len(space_combinations)}"
                    )

                from ablation import replace_combinations
                space_combinations = replace_combinations(
                    api_name, space_id, arg_combinations, error_combinations,
                    space_combinations,
                )

                if space_combinations:
                    cut_combination.append({
                        "id": space_id,
                        "combinations": space_combinations
                    })
                
            if is_file_too_large(path, max_size_mb=1000):
                j+=1
                path = root_path + f"/documentation/arg_combinations/{lib_name}_cut_combinations_{j}.json"
                save_api_inputs(api_name, cut_combination, path)
            else:
                save_api_inputs(api_name, cut_combination, path)

            print(f"Progress"+str(i+1)+"/"+str(len(api_names)))
            # if i == 0:
            # break


    elif lib_name == "tf":
        pass
        
        
        # prompt = generate_prompt_3(api_names)


    else:
        pass

    return


def save_and_paginate(api_name, api_run_results, path, root_path, lib_name, j, page_pattern=None):
    if is_file_too_large(path, max_size_mb=1000):
        j += 1
        if page_pattern:
            path = page_pattern.format(root_path=root_path, lib_name=lib_name, j=j)
        else:
            path = root_path + f'/documentation/results/{lib_name}_result_{j}.json'
    
    save_api_inputs(api_name, api_run_results, path)
    return j, path


def safe_serialize(obj):
    'Safe serialize.'
    if isinstance(obj, (int, float, str, bool, type(None))):
        return obj
    try:
        return repr(obj)
    except RecursionError:
        return f"[RECURSION_BUG] {type(obj).__name__}: repr() exceeded recursion depth; possible cyclic or self-referential object"

def generate_bug_report(result_path=None, output_path=None):
    'Generate bug report.'
    if result_path is None:
        result_path = root_path + f'/documentation/results/{lib_name}_v1_baseline.json'
    if output_path is None:
        output_path = root_path + f'/documentation/results/{lib_name}_recursion_bugs.json'

    if not os.path.exists(result_path):
        print(f"[bug_report] Baseline file not found: {result_path}")
        return {}

    with open(result_path, "r", encoding="utf-8") as f:
        try:
            all_data = json.load(f)
        except json.JSONDecodeError:
            print(f"[bug_report] Baseline JSON parsing failed: {result_path}")
            return {}

    bug_manifest = {}
    for api_name, cases in all_data.items():
        bug_cases = []
        for idx, case in enumerate(cases):
            result_str = str(case.get('function_result', ""))
            if case.get('execution_status') == "recursion_bug" or case.get("bug_category") == "recursion" or result_str.startswith("[RECURSION_BUG]"):
                location = case.get("bug_location")
                if not location:
                    location = "result_repr" if result_str.startswith("[RECURSION_BUG]") else "unknown"
                bug_cases.append({
                    "case_index": idx,
                    "inputs": case.get('test_input', {}),
                    "bug_location": location,
                    "detail": result_str
                })
        if bug_cases:
            bug_manifest[api_name] = bug_cases

    
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(bug_manifest, f, indent=4, ensure_ascii=False)

    
    total_bugs = sum(len(v) for v in bug_manifest.values())
    print("\n" + "=" * 60)
    print(f"  Recursion report: {total_bugs} cases across {len(bug_manifest)} APIs")
    print("=" * 60)
    for api_name, bugs in sorted(bug_manifest.items()):
        locations = set(b["bug_location"] for b in bugs)
        print(f"  {api_name}: {len(bugs)} cases; trigger locations: {', '.join(sorted(locations))}")
    print(f"\nDetailed report saved to: {output_path}")

    return bug_manifest


def generate_timeout_bug_report(result_path=None, output_path=None):
    'Generate timeout bug report.'
    if result_path is None:
        result_path = root_path + f'/documentation/results/{lib_name}_v1_baseline.json'
    if output_path is None:
        output_path = root_path + f'/documentation/results/{lib_name}_timeout_bugs.json'

    if not os.path.exists(result_path):
        print(f"[timeout_bug_report] Baseline file not found: {result_path}")
        return {}

    
    bug_manifest = {}
    base_no_ext = result_path.replace('.json', '')
    for j in range(20):
        if j == 0:
            page_path = result_path
        else:
            page_path = f"{base_no_ext}_{j}.json"
        if not os.path.exists(page_path):
            break
        with open(page_path, "r", encoding="utf-8") as f:
            try:
                all_data = json.load(f)
            except json.JSONDecodeError:
                continue

        for api_name, cases in all_data.items():
            bug_cases = []
            for idx, case in enumerate(cases):
                result_str = str(case.get('function_result', ""))
                if case.get('execution_status') == "timeout" or case.get("bug_category") == "timeout" or result_str.startswith("[TIMEOUT]"):
                    location = case.get("bug_location", "api_execution")
                    bug_cases.append({
                        "case_index": idx,
                        "inputs": case.get('test_input', {}),
                        "bug_location": location,
                        "detail": result_str
                    })
            if bug_cases:
                if api_name not in bug_manifest:
                    bug_manifest[api_name] = []
                bug_manifest[api_name].extend(bug_cases)

    
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(bug_manifest, f, indent=4, ensure_ascii=False)

    
    total_bugs = sum(len(v) for v in bug_manifest.values())
    print("\n" + "=" * 60)
    print(f"  Timeout report: {total_bugs} cases across {len(bug_manifest)} APIs")
    print("=" * 60)
    for api_name, bugs in sorted(bug_manifest.items()):
        locations = set(b["bug_location"] for b in bugs)
        print(f"  {api_name}: {len(bugs)} cases; trigger locations: {', '.join(sorted(locations))}")
    print(f"\nDetailed report saved to: {output_path}")

    return bug_manifest

def _normalize_address(s):
    'Normalize address.'
    import re
    return re.sub(r'0x[0-9a-fA-F]+', '0xXXXX', s)


def compare_results(v1_result, v2_result, status_v1, status_v2):
    'Compare results.'
    if status_v1 != status_v2:
        return False, f"Status differs: V1 [{status_v1}] vs V2 [{status_v2}]"

    
    s1 = _normalize_address(str(v1_result))
    s2 = _normalize_address(str(v2_result))
    if s1 != s2:
        return False, f"Output differs:\n  V1: {v1_result}\n  V2: {v2_result}"

    return True, 'consistent'


def get_function_signature_str(function_name: str) -> str:
    'Get function signature str.'
    if not function_name or '.' not in function_name:
        return function_name

    parts = function_name.split('.')
    for i in range(len(parts), 0, -1):
        module_name = '.'.join(parts[:i])
        try:
            obj = importlib.import_module(module_name)
            for attr in parts[i:]:
                obj = getattr(obj, attr)

            if not callable(obj):
                continue

            sig = inspect.signature(obj)
            params = []
            for name, param in sig.parameters.items():
                if name == 'self':
                    continue
                type_str = ''
                if param.annotation is not inspect.Parameter.empty:
                    ann = param.annotation
                    if isinstance(ann, str):
                        type_str = f": {ann}"
                    elif hasattr(ann, '__name__'):
                        type_str = f": {ann.__name__}"
                    else:
                        type_str = f": {str(ann)}"
                default_str = ''
                if param.default is not inspect.Parameter.empty:
                    default_str = f" = {repr(param.default)}"
                params.append(f"{name}{type_str}{default_str}")

            return_str = ''
            if sig.return_annotation is not inspect.Parameter.empty:
                ann = sig.return_annotation
                if isinstance(ann, str):
                    return_str = f" -> {ann}"
                elif hasattr(ann, '__name__'):
                    return_str = f" -> {ann.__name__}"
                else:
                    return_str = f" -> {str(ann)}"

            return f"{function_name}({', '.join(params)}){return_str}"

        except (ImportError, AttributeError):
            continue
        except Exception:
            continue

    return function_name
