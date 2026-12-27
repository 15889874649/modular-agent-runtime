import json, os
DEFAULTS={"brain":{"type":"mock","api":{"base_url":"","model":"","api_key_env":"AGENT_BRAIN_API_KEY"}},
 "budget":{"default_calls":20,"default_cost":0},
 "memory":{"path":"data/memory.db","confirm_required":True},
 "knowledge":{"root":"examples/knowledge"},"hands":{"sandbox":"sandbox"},
 "eyes":{"base_url":"","model":"","api_key_env":"AGENT_EYES_API_KEY"},
 "browser":{"timeout":15,"max_bytes":2097152,"max_chars":30000,"allow_private":False},
 "shell":{"enabled":True,"work_root":"sandbox","timeout":30,"max_timeout":300,
          "max_output_bytes":65536,"allowed_commands":None},
 "ears":{"model":"tiny","device":"cpu","compute_type":"int8","language":None,"auto_install":True},
 "service":{"host":"127.0.0.1","port":8765}}
def load_config(path=None):
    cfg=json.loads(json.dumps(DEFAULTS))
    if path and os.path.exists(path):
        user=json.load(open(path,encoding="utf-8"))
        for k,v in user.items():
            if isinstance(v,dict) and isinstance(cfg.get(k),dict): cfg[k].update(v)
            else: cfg[k]=v
    return cfg
def build_brain(cfg):
    from .brain import MockBrain, APIBrain
    return APIBrain(cfg["brain"]["api"]) if cfg["brain"].get("type")=="api" else MockBrain()

def validate_config(cfg):
    """配置校验,返回错误列表(空=合法)。热加载前先校验,非法不生效。"""
    errs=[]
    if cfg.get("brain",{}).get("type") not in ("mock","api"): errs.append("brain.type 须为 mock/api")
    if cfg.get("brain",{}).get("type")=="api":
        api=cfg["brain"].get("api",{})
        if not api.get("base_url"): errs.append("brain.api.base_url 缺失")
        if not api.get("model"): errs.append("brain.api.model 缺失")
    b=cfg.get("budget",{})
    if not isinstance(b.get("default_calls"),int) or b["default_calls"]<0: errs.append("budget.default_calls 须为非负整数")
    if not isinstance(b.get("default_cost"),(int,float)) or b["default_cost"]<0: errs.append("budget.default_cost 须为非负数")
    return errs
class ConfigReloader:
    """配置热加载: 文件 mtime 变化时重读+校验,合法才替换,非法保留旧配置并报错误。"""
    def __init__(self,path):
        self.path=path; self.cfg=load_config(path); self.mtime=self._mtime()
    def _mtime(self):
        return os.path.getmtime(self.path) if self.path and os.path.exists(self.path) else None
    def check(self):
        m=self._mtime()
        if m==self.mtime: return {"changed":False,"cfg":self.cfg,"errors":[]}
        try: new=load_config(self.path)
        except Exception as e: return {"changed":False,"cfg":self.cfg,"errors":[f"解析失败:{str(e)[:200]}"]}
        errs=validate_config(new)
        if errs: return {"changed":False,"cfg":self.cfg,"errors":errs}
        self.cfg=new; self.mtime=m; return {"changed":True,"cfg":self.cfg,"errors":[]}
