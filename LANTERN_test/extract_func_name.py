import importlib
import inspect
import warnings
from config import lib_name

def extract_logic_methods(package_name):
    'Extract logic methods.'
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            root_module = importlib.import_module(package_name)
    except ImportError as e:
        print(f"[-] Cannot import library: {e}")
        return []

    apis = {}
    visited = set()

    
    STRUCTURAL_DUNDERS = {
        '__class__', '__base__', '__bases__', '__mro__', '__subclasses__',
        '__dict__', '__doc__', '__annotations__', '__name__', '__qualname__',
        '__globals__', '__closure__', '__code__', '__dir__', '__weakref__',
        '__init__', '__new__'
    }

    def is_in_target_package(obj):
        'Is in target package.'
        mod = getattr(obj, '__module__', None)
        if not mod and hasattr(obj, '__objclass__'):
            mod = getattr(obj.__objclass__, '__module__', None)
        return bool(mod and mod.startswith(package_name))

    def walk(obj, current_path):
        obj_id = id(obj)
        if obj_id in visited:
            return
        visited.add(obj_id)

        try:
            members = inspect.getmembers(obj)
        except Exception:
            return

        for name, member in members:
            
            if name.startswith('_') and not name.startswith('__'):
                continue

            
            if name in STRUCTURAL_DUNDERS:
                continue

            path = f"{current_path}.{name}" if current_path else name

            
            if inspect.ismodule(member):
                if getattr(member, '__name__', '').startswith(package_name):
                    walk(member, path)
            
            
            elif inspect.isclass(member):
                if not is_in_target_package(member) or issubclass(member, BaseException):
                    continue
                
                walk(member, path)

            
            elif callable(member):
                if not is_in_target_package(member):
                    continue
                
                try:
                    sig = inspect.signature(member)
                    apis[path] = f"{path}{sig}"
                except (ValueError, TypeError):
                    pass

    print(f"[*] Scanning library: {package_name} ...")
    walk(root_module, package_name)
    
    return sorted(list(apis.items()), key=lambda x: x[0])

if __name__ == "__main__":
    target_lib = lib_name 
    
    apis = extract_logic_methods(target_lib)
    
    print(f"[*] Extracted {len(apis)} methods/functions for logic testing.\n")
    
    import os
    os.makedirs("../documentation/lib_api", exist_ok=True)
    output_file = f"../documentation/lib_api/{target_lib}_APIdef.txt"
    
    try:
        with open(output_file, 'w', encoding='utf-8') as f:
            for api_name, api_def in apis:
                f.write(f"{api_def}\n")
        print(f"[*] Extraction complete. Saved to {output_file}")
    except IOError as e:
        print(f"[-] Failed to save file: {e}")