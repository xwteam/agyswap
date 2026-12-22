"""把 tools/mutations.py 按序号取模分组，给几台机器分着跑：MUT_MOD=3 MUT_SEL=0,1 取序号除以 3 余 0 或 1 的那些。"""
import importlib.util, os
_p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mutations.py")
_s = importlib.util.spec_from_file_location("_all_mutations", _p)
_m = importlib.util.module_from_spec(_s)
_s.loader.exec_module(_m)
_mod = int(os.environ.get("MUT_MOD", "1"))
_sel = {int(x) for x in os.environ.get("MUT_SEL", "0").split(",")}
MUTATIONS = [m for i, m in enumerate(_m.MUTATIONS) if i % _mod in _sel]
