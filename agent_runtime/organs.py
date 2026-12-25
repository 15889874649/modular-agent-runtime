from dataclasses import dataclass, field, asdict
import time, uuid
ORGAN_KINDS=["framework","brain","knowledge","memory","eyes","ears","hands","tools"]
@dataclass
class Organ:
    kind:str; name:str; version:str="0.1"; capabilities:list=field(default_factory=list)
    status:str="registered"  # registered|trial|active|disabled
    health:str="unknown"  # unknown|ok|degraded|down
    last_check:float=0.0
    health_detail:str=""
    def __post_init__(self):
        if self.kind not in ORGAN_KINDS: raise ValueError(f"unknown organ kind {self.kind}")
@dataclass
class Message:
    """统一协议: 所有器官间通信用此信封"""
    sender:str; recipient:str; type:str; payload:dict=field(default_factory=dict)
    task_id:str=""; id:str=field(default_factory=lambda:uuid.uuid4().hex[:12]); ts:float=field(default_factory=time.time)
    def to_dict(self): return asdict(self)
class Registry:
    def __init__(self): self.organs={}
    def register(self,organ):
        self.organs[(organ.kind,organ.name)]=organ; return organ
    def get(self,kind,name=None):
        if name: return self.organs.get((kind,name))
        for (k,n),o in self.organs.items():
            if k==kind and o.status=="active" and o.health!="down": return o
        for (k,n),o in self.organs.items():
            if k==kind: return o
        return None
    def trial(self,kind,name,check_fn):
        """试跑闸: check_fn() 返回 True 才允许 active,否则保持 trial。"""
        o=self.organs[(kind,name)]; o.status="trial"
        if check_fn(): o.status="active"
        return o
    def activate(self,kind,name):
        o=self.organs[(kind,name)]; o.status="active"; return o
    def list(self): return [asdict(o) for o in self.organs.values()]
    def missing_kinds(self): return [k for k in ORGAN_KINDS if not self.get(k)]

    def health_check(self,kind,name,check_fn):
        """健康检查: check_fn()->True/False 或抛异常。失败降级 degraded,连续语义由调用方定;
        down 的器官 get() 不再优先返回,实现降级切换。"""
        o=self.organs[(kind,name)]
        try:
            ok=bool(check_fn()); o.health="ok" if ok else "degraded"; o.health_detail="" if ok else "check returned False"
        except Exception as e:
            o.health="down"; o.health_detail=str(e)[:200]
        o.last_check=time.time(); return o
