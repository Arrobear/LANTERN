from config import *
from typing import List, Dict, Optional
from stage_1_function import *
import queue
import threading
import time
'API analysis and test generation helpers.'


_configured_repo = os.environ.get("LANTERN_TARGET_REPO")
TORCH_PATH = (
    Path(_configured_repo)
    if lib_name == "torch" and _configured_repo
    else Path(root_path) / "documentation" / "dl_lib" / lib_gitname
    if lib_name == "torch"
    else None
)
YAML_PATH = TORCH_PATH / "aten" / "src" / "ATen" / "native" / "native_functions.yaml" if TORCH_PATH else None
DEFAULT_MAX_STATIC_PATHS_PER_API = 64


def _get_max_static_paths_per_api(default=DEFAULT_MAX_STATIC_PATHS_PER_API):
    raw_value = os.environ.get("LANTERN_MAX_STATIC_PATHS_PER_API")
    if raw_value is None:
        return default
    try:
        return max(1, int(raw_value))
    except (TypeError, ValueError):
        return default


def _path_signature(path):
    conjuncts = path.get("conjuncts", [])
    return (
        path.get("path_type", "return"),
        tuple(conjuncts if isinstance(conjuncts, list) else []),
    )


def select_representative_paths(paths, api_name, max_paths=None):
    max_paths = max_paths or _get_max_static_paths_per_api()
    if not isinstance(paths, list):
        return []

    deduped = []
    seen = set()
    for path in paths:
        if not isinstance(path, dict):
            continue
        signature = _path_signature(path)
        if signature in seen:
            continue
        seen.add(signature)
        deduped.append(path)

    if len(deduped) <= max_paths:
        return deduped

    buckets = {"raise": [], "return": [], "return_fun": [], "other": []}
    for path in deduped:
        path_type = path.get("path_type", "return")
        bucket = buckets.get(path_type, buckets["other"])
        bucket.append(path)

    selected = []
    selected_signatures = set()

    def add_path(path):
        signature = _path_signature(path)
        if signature in selected_signatures:
            return
        if len(selected) >= max_paths:
            return
        selected_signatures.add(signature)
        selected.append(path)

    for bucket in buckets.values():
        bucket.sort(key=lambda item: (item.get("complexity", 0), len(item.get("conjuncts", []))))
        if bucket:
            add_path(bucket[0])
            add_path(bucket[-1])

    for path in sorted(
        deduped,
        key=lambda item: (item.get("complexity", 0), len(item.get("conjuncts", []))),
    ):
        add_path(path)
        if len(selected) >= max_paths:
            break

    for index, path in enumerate(selected, start=1):
        path["id"] = f"{api_name}_{index}"
    return selected


def _make_local_runtime_env():
    runtime_dir = Path(
        os.environ.get("LANTERN_RUNTIME_DIR", str(Path(root_path) / ".lantern_runtime"))
    )
    cache_dir = runtime_dir / "cache"
    config_dir = runtime_dir / "config"
    joern_home = runtime_dir / "joern"
    for path in (runtime_dir, cache_dir, config_dir, joern_home):
        path.mkdir(parents=True, exist_ok=True)

    return {
        **os.environ,
        "LANTERN_ROOT": str(root_path),
        "JOERN_PATH": str(joern_bat_path),
        "HOME": str(runtime_dir),
        "XDG_CACHE_HOME": str(cache_dir),
        "XDG_CONFIG_HOME": str(config_dir),
        "JOERN_HOME": str(joern_home),
    }


# =====================================================

# =====================================================

class JoernShell:
    def __init__(self, joern_bat_path):
        'Init.'
        self.process = subprocess.Popen(
            [joern_bat_path],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="gbk" if os.name == "nt" else "utf-8",
            errors="replace",
            shell=False,
            cwd=str(Path(os.environ.get(
                "LANTERN_RUNTIME_DIR", str(Path(root_path) / ".lantern_runtime")
            ))),
            env=_make_local_runtime_env(),
        )
        self.output_queue = queue.Queue()
        self.reader = threading.Thread(target=self._read_output, daemon=True)
        self.reader.start()

    def _read_output(self):
        try:
            for line in iter(self.process.stdout.readline, ""):
                self.output_queue.put(line)
        finally:
            self.output_queue.put(None)

    def send_command(self, cmd, timeout=1800):
        'Send command.'
        marker = f"__JOERN_CMD_DONE_{uuid.uuid4().hex}__"

        
        self.process.stdin.write(f"{cmd}\n")
        self.process.stdin.flush()

        
        self.process.stdin.write(f'println("{marker}")\n')
        self.process.stdin.flush()

        
        output_lines = []
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Joern command timed out after {timeout}s: {cmd}")
            try:
                line = self.output_queue.get(timeout=remaining)
            except queue.Empty:
                raise TimeoutError(f"Joern command timed out after {timeout}s: {cmd}")
            if line is None:
                break  
            if marker in line:
                break
            output_lines.append(line)
        return "".join(output_lines)

def parse_joern_multiline(test_str):
    'Parse joern multiline.'
    result = []
    for line in test_str.strip().splitlines():
        
        line = line.strip()
        if line.startswith("joern>"):
            line = line[len("joern>"):].strip()
        if "->" not in line:
            continue
        var, cases_str = line.split("->", 1)
        cases = cases_str.split(",")
        for c in cases:
            if c.strip() == "default":
                result.append(f"{var} other")
            else:
                result.append(f"{var} == {c.strip()}")
    return result

def parse_scala_list(scala_output: str):

    
    items = re.findall(r'"(.*?)"', scala_output)
    return items


# =====================================================

# =====================================================

def generic_api_classify(api_name: str) -> str:
    'Generic api classify.'
    if USE_SOURCE_RESOLVER:
        from source_resolver import get_api_type
        return get_api_type(api_name, lib_gitname)

    try:
        mod_name, attr_name = api_name.rsplit(".", 1)
        mod = importlib.import_module(mod_name)
        obj = getattr(mod, attr_name)
    except Exception:
        obj = None

    
    if obj and inspect.isclass(obj):
        return "class"

    
    if obj and inspect.isfunction(obj):
        return "function"

    
    if obj and inspect.isbuiltin(obj):
        return "builtin"

    
    if obj and inspect.ismethoddescriptor(obj):
        return "method"

    
    if obj and callable(obj):
        return "callable"

    
    return "unknown"


def torch_api_classify(api_name: str) -> str:
    'Torch api classify.'
    
    if not api_name.startswith("torch."):
        return generic_api_classify(api_name)

    try:
        mod_name, attr_name = api_name.rsplit(".", 1)
        mod = importlib.import_module(mod_name)
        obj = getattr(mod, attr_name)
    except Exception:
        obj = None


    if "torch.nn.functional" in api_name:
        return "function"

    
    factory_names = {"ones", "zeros", "empty", "full", "arange", "randn", "rand", "eye", "linspace"}
    if attr_name in factory_names:
        return "factory"

    
    obj_type = str(type(obj))
    if obj and ("OpOverload" in obj_type or "OpOverloadPacket" in obj_type):
        try:
            src = inspect.getsourcefile(obj)
            if src and "torch" in src and not src.endswith(".pyd"):
                return "function"
        except Exception:
            return "builtin"
        return "builtin"

    
    if YAML_PATH and YAML_PATH.exists():
        try:
            import yaml
            func_target = attr_name.split(".")[-1]
            with open(YAML_PATH, "r", encoding="utf-8") as f:
                yaml_docs = yaml.safe_load(f)
            for entry in yaml_docs:
                func = entry.get("func", "")
                if func.startswith(func_target + "("):
                    return "builtin"
        except Exception:
            pass

    
    if "torch._C" in api_name or "torch._ops" in api_name:
        return "builtin"

    
    return generic_api_classify(api_name)

def torch_find_cpp_name(api_name: str) -> str:
    'Torch find cpp name.'
    
    if not api_name.startswith("torch.") or not YAML_PATH or not YAML_PATH.exists():
        return None
    if yaml is None:
        raise RuntimeError("PyYAML is required for PyTorch native_functions.yaml analysis")

    func_target = api_name.split(".")[-1]
    # print(func_target)
    with open(YAML_PATH, "r", encoding="utf-8") as f:
        yaml_docs = yaml.safe_load(f)

    
    def normalize_name(name: str) -> str:
        return name.strip().lower().replace(" ", "").replace(".", "_")

    def find_entry(target):
        target_norm = normalize_name(target)

        matched_entries = []
        started = False  

        for entry in yaml_docs:
            func = entry.get("func")
            if not func:
                
                if not started:
                    continue
                else:
                    
                    break

            func_name_only = func.split("(", 1)[0].strip()
            func_norm = normalize_name(func_name_only)

            if target_norm in func_norm:
                matched_entries.append(entry)
                started = True  
            else:
                
                if started:
                    break
                
                continue

        
        if not matched_entries:
            return None

        
        for entry in matched_entries:
            dispatch = entry.get("dispatch", {})
            if "CPU" in dispatch or "CUDA" in dispatch:
                return entry

        
        return matched_entries[0]


    def extract_dispatch(dispatch):
        if not dispatch:
            return None
        
        for key, val in dispatch.items():
            key_clean = [k.strip().lower() for k in key.split(",")]
            if any(k in ["cpu", "cuda", "compositeexplicitautograd", "compositeimplicitautograd", "defaultbackend"] for k in key_clean):
                return val
        # fallback
        return list(dispatch.values())[0] if dispatch else None

    #cpp_name = None
    
    is_builtin = "torch._C" in api_name or api_name.count(".") == 1

    
    entry = find_entry(func_target)
    if entry:
        dispatch = entry.get("dispatch")
        structured_delegate = entry.get("structured_delegate")
        autogen = entry.get("autogen")

        
        impl = extract_dispatch(dispatch)
        if impl:
           # print(f"[TRACE] {api_name} → {entry.get('func')} → {impl}")
            return impl

        # (2) structured_delegate
        if structured_delegate:
            delegate_entry = find_entry(structured_delegate)
            impl = extract_dispatch(delegate_entry.get("dispatch") if delegate_entry else None)
            if impl:
                # print(f"[TRACE] {api_name} → delegate {structured_delegate} → {impl}")
                return impl

        # (3) autogen
        if autogen:
            autogen_entry = find_entry(autogen)
            impl = extract_dispatch(autogen_entry.get("dispatch") if autogen_entry else None)
            if impl:
                # print(f"[TRACE] {api_name} → autogen {autogen} → {impl}")
                return impl

    
    if is_builtin:
        entry = find_entry(func_target)
        impl = extract_dispatch(entry.get("dispatch") if entry else None)
        if impl:
            # print(f"[TRACE] {api_name} → fuzzy match {entry.get('func')} → {impl}")
            return impl

    
    return None


def torch_extract_cpp_guards(cpp_func_name: str) -> list:
    'Torch extract cpp guards.'
    
    cpp_guards = []

    joern = JoernShell(joern_bat_path)
    joern.send_command(f"open(\"{joern_project}\")")

    
    torch_check_str = joern.send_command(
        f"cpg.method.name(\"{cpp_func_name}\").call.name(\"TORCH_CHECK\").argument.order(1).code.l"
    )
    torch_checks = parse_scala_list(torch_check_str)
    for cond in torch_checks:
        cpp_guards.append(cond)
        cpp_guards.append(f"not ({cond})")

    
    if_str = joern.send_command(
        f"cpg.method.name(\"{cpp_func_name}\").controlStructure.controlStructureType(\"IF\").condition.code.l"
    )
    if_conds = parse_scala_list(if_str)
    for cond in if_conds:
        body_code = joern.send_command(
            f'cpg.method.name(\"{cpp_func_name}\").controlStructure.condition.code(\"{cond}\").astChildren.code.l'
        )
        if any(keyword in body_code for keyword in ["TORCH_CHECK", "throw", "return"]):
            cpp_guards.append(f"not ({cond})")
        else:
            cpp_guards.append(cond)
            cpp_guards.append(f"not ({cond})")

    
    for_str = joern.send_command(
        f"cpg.method.name(\"{cpp_func_name}\").controlStructure.controlStructureType(\"FOR\").condition.code.l"
    )
    for_conds = parse_scala_list(for_str)
    for cond in for_conds:
        cpp_guards.append(cond)
        cpp_guards.append(f"not ({cond})")

    
    while_str = joern.send_command(
        f"cpg.method.name(\"{cpp_func_name}\").controlStructure.controlStructureType(\"WHILE\").condition.code.l"
    )
    while_conds = parse_scala_list(while_str)
    for cond in while_conds:
        cpp_guards.append(cond)
        cpp_guards.append(f"not ({cond})")

    
    query_forhalf = f"cpg.method.name(\"{cpp_func_name}\")"
    query_backhalf = r""".ast.isControlStructure.filter(_.code.startsWith("switch")).foreach { sw => 
        val cond = sw.code.split("\\(")(1).split("\\)")(0).trim
        val cases = sw.astChildren.flatMap(_.astChildren)
            .filter(n => n.code.startsWith("case") || n.code.startsWith("default"))
            .toSeq.map(n => if (n.code.startsWith("case")) 
                n.code.split(":")(0).replace("case","").trim else "default")
        println(cond + "->" + cases.mkString(","))
    }"""
    torch_switch = joern.send_command(query_forhalf + query_backhalf)
    switch_guards = parse_joern_multiline(torch_switch)
    cpp_guards.extend(switch_guards)

    
    def normalize_negation(expr: str) -> str:
        'Normalize negation.'
        expr = expr.strip()
        expr = re.sub(r'!\s*\(', 'not (', expr)
        expr = re.sub(r'not\s*\(\s*not\s*\((.*?)\)\s*\)', r'\1', expr)
        expr = re.sub(r'\s+', ' ', expr.strip())
        return expr

    cpp_guards = [normalize_negation(g) for g in cpp_guards if g.strip()]
    cpp_guards = list({g.strip() for g in cpp_guards if g.strip()})


    joern.send_command("exit")
    # print(f"[CPP GUARDS] Extracted {len(cpp_guards)} guards from {cpp_func_name}")
    return cpp_guards

def generic_extract_python_guards(api_name: str) -> list:
    'Generic extract python guards.'
    python_guards = []

    if USE_SOURCE_RESOLVER:
        from source_resolver import get_source_ast
        tree = get_source_ast(api_name, lib_gitname)
        if tree is None:
            return python_guards
    else:
        
        try:
            mod_name, attr_name = api_name.rsplit(".", 1)
            mod = __import__(mod_name, fromlist=[attr_name])
            py_obj = getattr(mod, attr_name)
        except Exception:
            return python_guards  

        
        try:
            src = inspect.getsource(py_obj)
            tree = ast.parse(src)
        except (OSError, TypeError, SyntaxError):
            return python_guards

    
    class GuardVisitor(ast.NodeVisitor):
        def visit_If(self, node):
            try:
                cond = ast.unparse(node.test)
            except Exception:
                cond = "<complex_expr>"

            
            has_raise = any(isinstance(n, ast.Raise) for n in node.body)
            has_else_raise = any(isinstance(n, ast.Raise) for n in node.orelse)

            if has_raise:
                
                python_guards.append(f"not ({cond})")
            elif has_else_raise:
                
                python_guards.append(cond)
            else:
                
                python_guards.append(cond)
                python_guards.append(f"not ({cond})")

            
            self.generic_visit(node)

        def visit_Assert(self, node):
            try:
                cond = ast.unparse(node.test)
            except Exception:
                cond = "<complex_expr>"
            
            python_guards.append(cond)
            self.generic_visit(node)

        def visit_Call(self, node):
            
            if isinstance(node.func, ast.Name) and node.func.id in {"_assert", "_check", "check", "validate"}:
                try:
                    cond = ast.unparse(node.args[0])
                except Exception:
                    cond = "<complex_expr>"
                python_guards.append(cond)
            self.generic_visit(node)

    GuardVisitor().visit(tree)

    
    python_guards = list({g.strip() for g in python_guards if g.strip()})
    return python_guards


def torch_extract_python_guards(api_name: str) -> list:
    'Torch extract python guards.'
    return generic_extract_python_guards(api_name)

def generic_extract_function_guards(api_name: str):
    'Generic extract function guards.'
    python_guards = generic_extract_python_guards(api_name)

    
    cpp_guards = []

    
    if api_name.startswith("torch."):
        fun_cpp_name = torch_find_cpp_name(api_name)
        if fun_cpp_name:
            try:
                cpp_guards = torch_extract_cpp_guards(fun_cpp_name)
            except Exception as e:
                print(f"[WARN] Failed to extract C++ guards for {api_name}: {e}")

    return {
        "python_guards": python_guards,
        "cpp_guards": cpp_guards
    }

def torch_extract_function_guards(api_name: str):
    'Torch extract function guards.'
    return generic_extract_function_guards(api_name)

def generic_extract_builtin_guards(api_name: str):
    'Generic extract builtin guards.'
    python_guards = []
    cpp_guards = []

    
    try:
        python_guards = generic_extract_python_guards(api_name)
    except Exception as e:
        #print(f"[WARN] Python guard extraction failed for builtin {api_name}: {e}")
        python_guards = []

    
    if api_name.startswith("torch."):
        try:
            fun_cpp_name = torch_find_cpp_name(api_name)
            if fun_cpp_name:
                cpp_guards = torch_extract_cpp_guards(fun_cpp_name)
        except Exception as e:
            # print(f"[WARN] C++ guard extraction failed for builtin {api_name}: {e}")
            cpp_guards = []

    return {
        "python_guards": python_guards,
        "cpp_guards": cpp_guards
    }

def torch_extract_builtin_guards(api_name: str):
    'Torch extract builtin guards.'
    return generic_extract_builtin_guards(api_name)

def generic_extract_factory_guards(api_name: str):
    'Generic extract factory guards.'
    python_guards = generic_extract_python_guards(api_name)

    cpp_guards = []
    
    if api_name.startswith("torch."):
        fun_cpp_name = torch_find_cpp_name(api_name)
        if fun_cpp_name:
            try:
                cpp_guards = torch_extract_cpp_guards(fun_cpp_name)
            except Exception as e:
                print(f"[WARN] Failed to extract C++ guards for factory {api_name}: {e}")

    return {
        "python_guards": python_guards,
        "cpp_guards": cpp_guards
    }

def torch_extract_factory_guards(api_name: str):
    'Torch extract factory guards.'
    return generic_extract_factory_guards(api_name)

def generic_extract_class_guards(api_name: str):
    'Generic extract class guards.'
    python_guards = []
    cpp_guards = []

    if USE_SOURCE_RESOLVER:
        from source_resolver import resolve_api_source
        info = resolve_api_source(api_name, lib_gitname)
        if info is None or info["api_type"] != "class":
            return {"python_guards": python_guards, "cpp_guards": cpp_guards}

        cls_node = info["node"]
        file_path = Path(info["file"])
        file_source = file_path.read_text(encoding="utf-8", errors="replace")
        file_lines = file_source.splitlines(keepends=True)

        def _get_method_source(method_name):
            for child in ast.iter_child_nodes(cls_node):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child.name == method_name:
                    start = child.lineno
                    end = getattr(child, "end_lineno", start)
                    code = "".join(file_lines[start - 1:end])
                    return textwrap.dedent(code)
            return None

        visited = set()

        def _analyze_method(method_name):
            nonlocal python_guards, cpp_guards
            if method_name in visited:
                return
            visited.add(method_name)

            src = _get_method_source(method_name)
            if src is None:
                return

            try:
                src = textwrap.dedent(src)
                tree = ast.parse(src)
            except Exception:
                return

            for node in ast.walk(tree):
                if isinstance(node, ast.If):
                    try:
                        cond = ast.unparse(node.test)
                    except Exception:
                        cond = ast.dump(node.test)
                    python_guards.append(cond)

        for entry_method in ["forward", "__call__", "__init__"]:
            _analyze_method(entry_method)

        python_guards = list({g.strip() for g in python_guards if g.strip()})
        cpp_guards = list({g.strip() for g in cpp_guards if g.strip()})
        return {"python_guards": python_guards, "cpp_guards": cpp_guards}

    
    try:
        mod_name, cls_name = api_name.rsplit(".", 1)
        mod = importlib.import_module(mod_name)
        cls_obj = getattr(mod, cls_name, None)
    except Exception:
        cls_obj = None

    if cls_obj is None or not inspect.isclass(cls_obj):
        return {"python_guards": python_guards, "cpp_guards": cpp_guards}

    visited = set()

    
    def _analyze_method(method_name):
        nonlocal python_guards, cpp_guards

        if method_name in visited:
            return
        visited.add(method_name)

        py_func = getattr(cls_obj, method_name, None)
        if py_func is None:
            return

        try:
            src = inspect.getsource(py_func)
            src = textwrap.dedent(src)
            tree = ast.parse(src)
        except Exception:
            return

        
        for node in ast.walk(tree):
            if isinstance(node, ast.If):
                try:
                    cond = ast.unparse(node.test)
                except Exception:
                    cond = ast.dump(node.test)
                python_guards.append(cond)

        
        class CallVisitor(ast.NodeVisitor):
            def __init__(self):
                self.calls = []

            def visit_Call(self, node):
                if isinstance(node.func, ast.Attribute):
                    if isinstance(node.func.value, ast.Name) and node.func.value.id == "self":
                        self.calls.append(node.func.attr)
                elif isinstance(node.func, ast.Name):
                    func_name = node.func.id
                    
                    if api_name.startswith("torch."):
                        try:
                            cpp_name = torch_find_cpp_name(f"{api_name}.{func_name}")
                            if cpp_name:
                                cpp_guards.extend(torch_extract_cpp_guards(cpp_name))
                        except Exception:
                            pass
                self.generic_visit(node)

        visitor = CallVisitor()
        visitor.visit(tree)

        
        for call in visitor.calls:
            _analyze_method(call)

    
    for entry_method in ["forward", "__call__", "__init__"]:
        if hasattr(cls_obj, entry_method):
            _analyze_method(entry_method)

    
    python_guards = list({g.strip() for g in python_guards if g.strip()})
    cpp_guards = list({g.strip() for g in cpp_guards if g.strip()})

    return {"python_guards": python_guards, "cpp_guards": cpp_guards}

def torch_extract_class_guards(api_name: str):
    'Torch extract class guards.'
    return generic_extract_class_guards(api_name)

def generic_extract_unknown_guards(api_name: str):
    'Generic extract unknown guards.'
    python_guards = []
    cpp_guards = []

    
    try:
        python_guards = generic_extract_python_guards(api_name) or []
    except Exception:
        python_guards = []

    
    if api_name.startswith("torch."):
        try:
            fun_cpp_name = torch_find_cpp_name(api_name)
            if fun_cpp_name:
                try:
                    cpp_guards = torch_extract_cpp_guards(fun_cpp_name) or []
                except Exception as e:
                    print(f"[WARN] C++ guard extraction failed for unknown {api_name}: {e}")
        except Exception as e:
            print(f"[WARN] torch_find_cpp_name failed for unknown {api_name}: {e}")

    return {"python_guards": python_guards, "cpp_guards": cpp_guards}

def torch_extract_unknown_guards(api_name: str):
    'Torch extract unknown guards.'
    return generic_extract_unknown_guards(api_name)

def torch_extract_guards(api_name: str):
    'Torch extract guards.'
    api_type = torch_api_classify(api_name)
    #print(f"[INFO] Extracting guards for {api_name} (type: {api_type})")


    if api_type == "function":
        return torch_extract_function_guards(api_name)
    elif api_type == "builtin":
        return torch_extract_builtin_guards(api_name)
    elif api_type == "factory":
        return torch_extract_factory_guards(api_name)
    elif api_type == "class":
        return torch_extract_class_guards(api_name)
    else:
    
        return torch_extract_unknown_guards(api_name)

# print(torch_extract_cpp_guards("conv1d_symint"))
# print(torch_api_classify("torch.nn.functional.embedding"))

# =====================================================

# =====================================================

def filter_guards_by_args(guards: List[str], api_name: str, keep_self: bool = False) -> List[str]:
    'Filter guards by args.'
    try:
        arg_names = list(get_all_parameters(api_name) or [])
    except Exception:
        arg_names = []

    if not keep_self and "self" in arg_names:
        arg_names.remove("self")

    if not arg_names:
        return guards  

    filtered = []
    for g in guards:
        if not isinstance(g, str) or not g.strip():
            continue

        
        keep = any(arg in g for arg in arg_names)

        
        if not keep and any(k in g for k in ["dtype", "device", "scalar_type", "isComplexType", "shape"]):
            keep = True

        if keep:
            filtered.append(g)

    
    return list(dict.fromkeys(filtered))

def clean_expr(expr: str) -> str:
    'Clean expr.'
    if not isinstance(expr, str):
        return expr

    expr = expr.strip()
    expr = re.sub(r"\s+", " ", expr)
    expr = expr.replace(" and ", " && ").replace(" or ", " || ")

    
    while expr.startswith("(") and expr.endswith(")") and expr.count("(") == expr.count(")"):
        expr = expr[1:-1].strip()

    
    expr = re.sub(r"not\s*\(\s*not\s*\((.*?)\)\s*\)", r"\1", expr)

    return expr

def infer_guard_type(expr: str) -> str:
    'Infer guard type.'
    if not expr:
        return "unknown"
    if "dtype" in expr:
        return "dtype_check"
    if "device" in expr:
        return "device_check"
    if any(k in expr for k in ["shape", "size", "ndim", "dim"]):
        return "shape_check"
    if "None" in expr:
        return "existence_check"
    if re.search(r">|<|>=|<=|==|!=", expr):
        return "value_check"
    if re.search(r"in |not in ", expr):
        return "membership_check"
    if "not" in expr or "&&" in expr or "||" in expr:
        return "logical_check"
    return "boolean"

def normalize_guard(expr: str, src: str) -> dict:
    'Normalize guard.'
    expr = clean_expr(expr)
    negated = False

    
    if expr.startswith("not (") and expr.endswith(")"):
        negated = True
        expr = expr[4:-1].strip()

    
    pattern = re.compile(r"(==|!=|>=|<=|>|<| in | not in | is | is not)")
    m = pattern.search(expr)
    if m:
        op = m.group(1).strip()
        lhs = expr[:m.start()].strip()
        rhs = expr[m.end():].strip()
    else:
        lhs, rhs, op = expr, "", ""

    return {
        "lhs": lhs,
        "op": op,
        "rhs": rhs,
        "expr": expr,
        "negated": negated,
        "type": infer_guard_type(expr),
        "src": src
    }

def normalize_guards_stage(raw_guards: dict, api_name: str) -> dict:
    'Normalize guards stage.'
    result = {"python": [], "cpp": []}

    for src in ["python", "cpp"]:
        guards = raw_guards.get(f"{src}_guards", [])
        if not guards:
            continue

        
        guards = list({clean_expr(g) for g in guards if g.strip()})
        guards = filter_guards_by_args(guards, api_name)

        normalized = [normalize_guard(g, src) for g in guards]
        result[src].extend(normalized)

    
    for_path_enum = []
    for src, guards in result.items():
        for g in guards:
            for_path_enum.append({
                "expr": g["expr"],
                "src": src,
                "type": g["type"],
                "negated": g["negated"]
            })

    return {
        "normalized_guards": result,
        "for_path_enumeration": for_path_enum
    }

# =====================================================

# =====================================================

def generate_normalized_guards(api_names: List[str]):
    'Generate normalized guards.'
    output_path = f"../documentation/api_guards/{lib_name}_api_guards.json"
    output_file = Path(output_path)
    output_file.parent.mkdir(parents=True, exist_ok=True)

    
    if output_file.exists():
        try:
            with open(output_file, "r", encoding="utf-8") as f:
                all_results = json.load(f)
        except Exception:
            all_results = {}
    else:
        all_results = {}

    for api in api_names:
        torch_extract_api_source(api)

        if api in all_results:
            #print(f"⏩ Skipping already processed API: {api}")
            continue

        #print(f"\n[+] Processing API: {api}")

        try:
            
            raw_guards = torch_extract_guards(api)

            
            normalized = normalize_guards_stage(raw_guards, api)

            
            all_results[api] = {
                "normalized_guards": normalized["normalized_guards"],
                "for_path_enumeration": normalized["for_path_enumeration"]
            }

            with open(output_file, "w", encoding="utf-8") as f:
                json.dump(all_results, f, indent=2, ensure_ascii=False)

            print(f"    ✅ Saved normalized guards for {api}")

        except Exception as e:
            #print(f"    ❌ Error processing {api}: {e}")
            continue


# =====================================================

# =====================================================


def enumerate_python_paths_core(api_name: str, api_data: dict):
    'Enumerate python paths core.'
    normalized_guards = api_data.get("normalized_guards", {}).get("python", [])

    if USE_SOURCE_RESOLVER:
        from source_resolver import resolve_api_source
        info = resolve_api_source(api_name, lib_gitname)
        if info is None:
            return []
        try:
            tree = ast.parse(info["source_code"])
        except SyntaxError:
            return []
    else:
        try:
            mod_name, attr_name = api_name.rsplit('.', 1)
            mod = __import__(mod_name, fromlist=[attr_name])
            py_obj = getattr(mod, attr_name)
            src = inspect.getsource(py_obj)
            tree = ast.parse(src)
        except Exception as e:
            #f"[WARN] enumerate_python_paths: cannot load source for {api_name}: {e}")
            return []

    func_node = None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            func_node = node
            break
    if func_node is None:
        return []

    def match_guard(expr: str, guards: List[Dict]) -> str:
        for g in guards:
            if g.get("expr") == expr:
                return g["expr"]
        for g in guards:
            lhs = g.get("lhs", "")
            if lhs and lhs in expr:
                return g["expr"]
        return expr

    def unparse_cond(test_node: ast.AST) -> str:
        try:
            return ast.unparse(test_node)
        except Exception:
            return "<complex_expr>"

    paths = []
    max_paths = _get_max_static_paths_per_api()

    def append_path(guards: List[str], path_type: str, ret_value: Optional[ast.AST]):
        if len(paths) >= max_paths:
            return
        calls_cpp = False
        if path_type == "return_fun" and isinstance(ret_value, ast.Call):
            calls_cpp = True
        path_id = f"{api_name}_P{len(paths)+1}"
        paths.append({
            "id": path_id,
            "conjuncts": guards[:],
            "expr": " and ".join(guards) if guards else "",
            "src": ["python"],
            "path_type": path_type,
            "calls_cpp": calls_cpp,
            "complexity": len(guards),
            "sat": True
        })

    def exec_block(stmts: List[ast.stmt], guards_prefix: List[str]):
        if len(paths) >= max_paths:
            return
        guards = guards_prefix[:]
        i = 0
        n = len(stmts)
        while i < n:
            if len(paths) >= max_paths:
                return
            stmt = stmts[i]

            
            if isinstance(stmt, ast.If):
                cond_raw = unparse_cond(stmt.test)
                cond_aligned = match_guard(cond_raw, normalized_guards)
                rest = stmts[i+1:]
                exec_block(list(stmt.body) + rest, guards + [cond_aligned])
                exec_block(list(stmt.orelse or []) + rest, guards + [f"not ({cond_aligned})"])
                return

            
            if isinstance(stmt, ast.Assert):
                cond_raw = unparse_cond(stmt.test)
                cond_aligned = match_guard(cond_raw, normalized_guards)
                rest = stmts[i+1:]
                append_path(guards + [f"not ({cond_aligned})"], "raise", None)
                exec_block(rest, guards + [cond_aligned])
                return

            
            if isinstance(stmt, ast.Raise):
                append_path(guards, "raise", None)
                return

            
            if isinstance(stmt, ast.Return):
                if isinstance(stmt.value, ast.Call):
                    append_path(guards, "return_fun", stmt.value)
                else:
                    append_path(guards, "return", stmt.value)
                return

            i += 1

        append_path(guards, "return", None)

    exec_block(func_node.body, [])
    return select_representative_paths(paths, api_name, max_paths)


def torch_enumerate_python_paths(json_path: str, api_name: str):
    'Torch enumerate python paths.'
    with open(json_path, "r", encoding="utf-8") as f:
        all_results = json.load(f)

    if api_name not in all_results:
        #print(f"[ERROR] API '{api_name}' not found in {json_path}")
        return

    api_data = all_results[api_name]
    paths = enumerate_python_paths_core(api_name, api_data)
    return paths


def _joern_list_switches_with_order(joern: JoernShell, cpp_func_name: str):
    'Joern list switches with order.'
    query_forhalf = f'cpg.method.name("{cpp_func_name}")'
    query_backhalf = r""".ast.isControlStructure.filter(_.code.startsWith("switch")).foreach { sw => 
        val ord = sw.lineNumber.getOrElse(-1)
        val cond = sw.code.split("\\(")(1).split("\\)")(0).trim
        val cases = sw.astChildren.flatMap(_.astChildren)
            .filter(n => n.code.startsWith("case") || n.code.startsWith("default"))
            .toSeq.map(n => if (n.code.startsWith("case"))
                n.code.split(":")(0).replace("case","").trim else "default")
        println(cond + "->" + cases.mkString(",") + "@" + ord)
    }"""
    
    raw = joern.send_command(query_forhalf + query_backhalf)

    
    pattern = re.compile(r"([a-zA-Z0-9_]+)\s*->\s*([a-zA-Z0-9_, ]+)\s*@(\d+)")
    results = []
    for line in raw.splitlines():
        m = pattern.search(line)
        if m:
            cond = m.group(1).strip()
            cases = [c.strip() for c in m.group(2).split(",") if c.strip()]
            order = int(m.group(3))
            results.append({
                "order": order,
                "cond": cond,
                "cases": cases
            })

    results.sort(key=lambda x: x["order"])

    
    #for sw in results:
        #print(f"  ↳ line {sw['order']}: switch({sw['cond']}) -> cases {sw['cases']}")
    return results

def _parse_control_structures(ctrl_raw: str):
    'Parse control structures.'
    ansi_escape = re.compile(r'\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])')
    clean = ansi_escape.sub('', ctrl_raw)
    clean = re.sub(r'joern>.*', '', clean)
    clean = re.sub(r'val res\d+:\s*List\[.*?\]\s*=\s*List\(', 'List(', clean)

    def _std_type(t: str) -> str:
        return re.sub(r'[^A-Z_]', '', t.upper())

    def _first_paren_chunk(s: str) -> str:
        'First paren chunk.'
        m = re.search(r'\((.*)\)', s, flags=re.DOTALL)
        return (m.group(1).strip() if m else s.strip())

    def _first_arg_of_call(arglist: str) -> str:
        'First arg of call.'
        depth = 0
        buf = []
        for ch in arglist:
            if ch == '(':
                depth += 1
            elif ch == ')':
                depth -= 1
            elif ch == ',' and depth == 0:
                break
            buf.append(ch)
        return ''.join(buf).strip()

    nodes = []
    current = {}

    for raw_line in clean.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        if line.startswith("ControlStructure("):
            current = {}
            continue

        if line.startswith("code ="):
            code = line.split("=", 1)[1].strip().rstrip(',').strip()
            current["code"] = code.strip('"')
            continue

        if "controlStructureType" in line:
            t = line.split("=", 1)[1].strip().rstrip(',').strip().strip('"')
            current["type"] = _std_type(t)
            continue

        if line.startswith("lineNumber"):
            try:
                current["order"] = int(re.search(r'\d+', line).group(0))
            except Exception:
                current["order"] = 10**9  # fallback
            continue

        if line.startswith("parserTypeName"):
            if not current:
                continue
            code = current.get("code", "")
            ctype = _std_type(current.get("type", "UNKNOWN"))
            order = current.get("order", 10**9)

            
            if ctype in {"ELSE", "THROW", "BREAK"}:
                current = {}
                continue

            
            cond = ""
            if "TORCH_CHECK" in code:
                inside = _first_paren_chunk(code)
                cond = _first_arg_of_call(inside)
                ctype = "IF_THROW"
            elif ctype == "FOR":
                header = _first_paren_chunk(code)  # init; cond; inc
                parts = [p.strip() for p in header.split(';')]
                cond = (parts[1] if len(parts) >= 2 else header) or header
            elif ctype in {"IF", "WHILE", "SWITCH"}:
                cond = _first_paren_chunk(code)
            else:
                
                cond = code.strip()

            nodes.append({"order": order, "type": ctype, "cond": cond})
            current = {}

    nodes.sort(key=lambda x: x["order"])
    return nodes


def _append_torch_checks(joern, cpp_func_name, nodes):
    torch_check_query = (
        f'cpg.method.name("{cpp_func_name}").call.name("TORCH_CHECK").argument(1).code.l'
    )
    raw = joern.send_command(torch_check_query)
    conds = parse_scala_list(raw)
    order = 0
    for cond in conds:
        order += 1
        nodes.append({
            "order": 5 + order,  
            "type": "IF_THROW",
            "cond": cond.strip()
        })
    return nodes

def build_cpp_paths(nodes, switches):
    'Build cpp paths.'
    
    case_map = {}
    for sw in switches or []:
        if sw.get("cases"):
            case_map[sw["order"]] = sw["cases"]

    active = [[]]     
    finished = []     

    for node in nodes:
        ntype, cond, order = node["type"], node["cond"], node["order"]

        next_active = []

        for path in active:
            
            if path and path[-1] in ("→ raise", "→ return"):
                finished.append(path)
                continue

            if ntype == "IF_THROW":
                
                next_active.append(path + [cond])
                
                finished.append(path + [f"not ({cond})", "→ raise"])

            elif ntype in {"IF", "FOR", "WHILE"}:
                
                next_active.append(path + [cond])
                next_active.append(path + [f"not ({cond})"])

            elif ntype == "SWITCH":
                cases = case_map.get(order, ["default"])
                for c in cases:
                    next_active.append(path + [f"{cond} == {c}"])

            else:
                
                next_active.append(path + [cond])

        
        active = next_active

    
    for p in active:
        if not p or p[-1] not in ("→ raise", "→ return"):
            finished.append(p + ["→ return"])
        else:
            finished.append(p)

    return finished

def torch_enumerate_cpp_paths(api_name: str):
    'Torch enumerate cpp paths.'
    
    cpp_func_name = torch_find_cpp_name(api_name)
    if not cpp_func_name:
        
        return []


    joern = JoernShell(joern_bat_path)
    joern.send_command(f'open("{joern_project}")')

    
    ctrl_raw = joern.send_command(f'cpg.method.name("{cpp_func_name}").controlStructure.l')
    nodes = _parse_control_structures(ctrl_raw)
    nodes = _append_torch_checks(joern, cpp_func_name, nodes)
    nodes.sort(key=lambda x: x["order"])
    
    switches = _joern_list_switches_with_order(joern, cpp_func_name)
    # print(switches)
    joern.send_command("exit")

    paths = build_cpp_paths(nodes, switches)

    return paths


def merge_python_cpp_paths(py_paths: list, cpp_paths: list, api_name: str):
    'Merge python cpp paths.'
    merged = []
    path_id = 1
    if py_paths:
        for py_p in py_paths:
            ptype = py_p.get("path_type", "")
            py_src = py_p.get("src", ["py:unknown"])
            py_conds = py_p.get("conjuncts", [])
            if ptype == "return_fun":
                
                if cpp_paths:
                    for cpp in cpp_paths:
                        cpp_conds = [c for c in cpp if not c.startswith("→")]
                        cpp_exit = "return" if any("→ return" in c for c in cpp) else "raise"
                        merged.append({
                            "id": f"{api_name}_{path_id}",
                            "conjuncts": py_conds + cpp_conds,
                            "src": py_src + ["cpp:testGuards"],
                            "path_type": cpp_exit,
                            "complexity": len(py_conds) + len(cpp_conds)
                        })
                        path_id += 1
                else:
                    merged.append({
                    "id": f"{api_name}_{path_id}",
                    "conjuncts": py_conds,
                    "src": py_src,
                    "path_type": ptype,
                    "complexity": len(py_conds)
                })
                path_id += 1
            else:
                
                merged.append({
                    "id": f"{api_name}_{path_id}",
                    "conjuncts": py_conds,
                    "src": py_src,
                    "path_type": ptype,
                    "complexity": len(py_conds)
                })
                path_id += 1
    else:
        
        if cpp_paths is None:
            return merged
        for cpp in cpp_paths:
            cpp_conds = [c for c in cpp if not c.startswith("→")]
            cpp_exit = "return" if any("→ return" in c for c in cpp) else "raise"
            merged.append({
                "id": f"{api_name}_{path_id}",
                "conjuncts": cpp_conds,
                "src": ["cpp:testGuards"],
                "path_type": cpp_exit,
                "complexity": len(cpp_conds)
            })
            path_id += 1
    if not merged:
        merged.append({
            "id": f"{api_name}_{path_id}",
            "conjuncts": [],
            "src": [],
            "path_type": "return",
            "complexity": 0
        })

    return merged

# =====================================================

# =====================================================
def generic_extract_api_source(api_name: str):
    'Generic extract api source.'
    output_path = f"../documentation/api_src_code/{lib_name}_api_sources.json"

    if USE_SOURCE_RESOLVER:
        from source_resolver import resolve_api_source
        info = resolve_api_source(api_name, lib_gitname)
        if info is None:
            api_data = {
                "python": {
                    "file": None,
                    "start_line": None,
                    "end_line": None,
                    "code": ""
                },
                "cpp": {
                    "function": None,
                    "file": None,
                    "start_line": None,
                    "end_line": None,
                    "code": ""
                }
            }
        else:
            api_data = {
                "python": {
                    "file": info["file"],
                    "start_line": info["start_line"],
                    "end_line": info["end_line"],
                    "code": info["source_code"]
                },
                "cpp": {
                    "function": None,
                    "file": None,
                    "start_line": None,
                    "end_line": None,
                    "code": ""
                }
            }

        output_file = Path(output_path)
        output_file.parent.mkdir(parents=True, exist_ok=True)
        if output_file.exists():
            try:
                with open(output_file, "r", encoding="utf-8") as f:
                    all_sources = json.load(f)
            except Exception:
                all_sources = {}
        else:
            all_sources = {}
        all_sources[api_name] = api_data
        with open(output_file, "w", encoding="utf-8") as f:
            json.dump(all_sources, f, indent=2, ensure_ascii=False)
        return api_data

    
    try:
        lib_root_module = api_name.split(".")[0]
        lib_module = importlib.import_module(lib_root_module)
        lib_root = Path(lib_module.__file__).parent.parent if hasattr(lib_module, '__file__') else None
    except Exception:
        lib_root = None

    
    py_file = None
    py_start, py_end, py_code = None, None, ""

    try:
        target = eval(api_name)  
        src_file = inspect.getsourcefile(target)
        src_lines, start_line = inspect.getsourcelines(target)

        
        if lib_root and src_file:
            try:
                py_file = os.path.relpath(src_file, lib_root)
            except ValueError:
                py_file = src_file
        else:
            py_file = src_file

        
        src_code = "".join(src_lines)
        
        body = textwrap.dedent(src_code)
        
        body = re.sub(r'^[ \t]*[ruRU]*[\'"]{3}[\s\S]*?[\'"]{3}\n?', '', body, count=1, flags=re.MULTILINE)
        
        body = body.lstrip("\n")

        py_start = start_line
        py_end = start_line + len(src_lines) - 1
        py_code = body

        # print(f"[PYTHON] {api_name} -> {py_file}:{py_start}-{py_end}")
    except Exception as e:
        print(f"[WARN] Cannot extract Python source: {api_name}, error={e}")

    
    cpp_func_name = None
    cpp_file, cpp_start, cpp_end, cpp_code = None, None, None, ""

    if api_name.startswith("torch.") and TORCH_PATH:
        cpp_func_name = torch_find_cpp_name(api_name)

        if cpp_func_name:
            joern = JoernShell(joern_bat_path)
            joern.send_command(f'open("{joern_project}")')

            query_meta = f'''
                cpg.method.name("{cpp_func_name}").foreach {{
                m =>
                    val fn  = m.filename
                    val ln1 = m.lineNumber.getOrElse(-1).toString
                    val ln2 = m.lineNumberEnd.getOrElse(-1).toString
                    println("META_BEGIN" + fn + "||" + ln1 + "||" + ln2 + "META_END")
                }}
                '''
            meta_raw = joern.send_command(query_meta)
            m = re.search(r'META_BEGIN(.*?)META_END', meta_raw, re.DOTALL)
            if m:
                file_rel, start_line_s, end_line_s = m.group(1).split("||")
                cpp_file = file_rel.strip().replace("\\", "/")
                cpp_start, cpp_end = int(start_line_s), int(end_line_s)
                abs_cpp = (TORCH_PATH / cpp_file).resolve()
                if abs_cpp.exists():
                    with open(abs_cpp, "r", encoding="utf-8", errors="ignore") as f:
                        lines = f.readlines()
                        cpp_code = "".join(lines[cpp_start-1:cpp_end])
                else:
                    code_raw = joern.send_command(f'cpg.method.name("{cpp_func_name}").code.l')
                    ansi = re.compile(r'\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])')
                    cpp_code = "\n".join([
                        l.strip() for l in ansi.sub('', code_raw).splitlines()
                        if l.strip() and not l.startswith("joern>")
                    ])

            joern.send_command("exit")

    
    api_data = {
        "python": {
            "file": py_file,
            "start_line": py_start,
            "end_line": py_end,
            "code": py_code
        },
        "cpp": {
            "function": cpp_func_name,
            "file": cpp_file,
            "start_line": cpp_start,
            "end_line": cpp_end,
            "code": cpp_code
        }
    }

    
    output_file = Path(output_path)
    output_file.parent.mkdir(parents=True, exist_ok=True)

    if output_file.exists():
        try:
            with open(output_file, "r", encoding="utf-8") as f:
                all_sources = json.load(f)
        except Exception:
            all_sources = {}
    else:
        all_sources = {}

    
    all_sources[api_name] = api_data
    with open(output_file, "w", encoding="utf-8") as f:
        json.dump(all_sources, f, indent=2, ensure_ascii=False)

    
    return api_data

def torch_extract_api_source(api_name: str):
    'Torch extract api source.'
    return generic_extract_api_source(api_name)


if __name__ == "__main__":
    from strict_ablation import doc_only, write_neutral_paths
    if doc_only():
        write_neutral_paths(read_file(f"../documentation/lib_api/{lib_name}_APIdef.txt"))
        raise SystemExit(0)
    api_def_path = f"../documentation/lib_api/{lib_name}_APIdef.txt"


    j = 0
    save_path = f"../documentation/arg_space/{lib_name}_arg_space_{j}.json"

    api_names = read_file(api_def_path)
    
    generate_normalized_guards(api_names)


    # os.makedirs(os.path.dirname(save_path), exist_ok=True)

    if os.path.exists(save_path):
        with open(save_path, "r", encoding="utf-8") as f:
            grouped_results = json.load(f)
    else:
        grouped_results = {}

    for api_name in api_names:
        if api_name in grouped_results:
            print(f"[⏭️ Skip] {api_name} already exists in results; skipping.")
            continue

        ppaths = torch_enumerate_python_paths(f"../documentation/api_guards/{lib_name}_api_guards.json", api_name)
        cpaths = torch_enumerate_cpp_paths(api_name)
        merged_paths = merge_python_cpp_paths(ppaths, cpaths, api_name)
        raw_path_count = len(merged_paths)
        merged_paths = select_representative_paths(merged_paths, api_name)

        grouped_results[api_name] = grouped_results.get(api_name, [])
        grouped_results[api_name].extend(merged_paths)
        if is_file_too_large(save_path, max_size_mb=512):
            j+=1
            save_path = f"../documentation/arg_space/{lib_name}_arg_space_{j}.json"
        try:
            with open(save_path, "w", encoding="utf-8") as f:
                json.dump(grouped_results, f, indent=4, ensure_ascii=False)
            if raw_path_count > len(merged_paths):
                print(
                    f"[Path pruning] {api_name}: "
                    f"{raw_path_count} -> {len(merged_paths)}"
                )
            print(f"[💾 Saved] {api_name}: {len(merged_paths)} paths saved.")
        except Exception as e:
            print(f"[Save Error] Failed to write file ({api_name}): {e}")

    print('\nAll APIs processed. Results saved to: ', save_path)
