import importlib.util
from pathlib import Path
import sys
from threading import RLock

lock=RLock()
def module(name):
    key="hermes_kanban_workbench_"+name
    with lock:
        if key not in sys.modules:
            spec=importlib.util.spec_from_file_location(key,Path(__file__).with_name(name+".py"))
            obj=importlib.util.module_from_spec(spec)
            spec.loader.exec_module(obj)
            sys.modules[key]=obj
        return sys.modules[key]
