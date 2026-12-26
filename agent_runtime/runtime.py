import time, uuid, json
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutTimeout
from .organs import Registry, Organ, Message, ORGAN_KINDS
STATES=["created","planning","awaiting_approval","running","checking","done","failed","stopped"]
TRANSITIONS={"created":["planning","stopped"],"planning":["awaiting_approval","running","failed","stopped"],
 "awaiting_approval":["running","stopped"],"running":["checking","failed","stopped"],
 "checking":["done","running","failed"],"done":[],"failed":[],"stopped":[]}
class BudgetExceeded(Exception): pass
class Task:
    def __init__(self,goal,budget_calls=20,budget_cost=0.0,task_id=None,workspace_id="default"):
        self.id=task_id or uuid.uuid4().hex[:12]; self.on_change=None; self.goal=goal; self.state="created"
        self.workspace_id=workspace_id
        self.budget_calls=budget_calls; self.budget_cost=budget_cost
        self.used_calls=0; self.used_cost=0.0; self.log=[]
    def transition(self,to):
        if to not in TRANSITIONS[self.state]: raise ValueError(f"非法状态流转 {self.state}->{to}")
        self.log.append({"from":self.state,"to":to,"ts":time.time()}); self.state=to
        if self.on_change: self.on_change(self)
    def spend(self,calls=1,cost=0.0):
        if self.used_calls+calls>self.budget_calls or self.used_cost+cost>self.budget_cost:
            raise BudgetExceeded(f"预算拦截: calls {self.used_calls}+{calls}/{self.budget_calls} cost {self.used_cost}+{cost}/{self.budget_cost}")
        self.used_calls+=calls; self.used_cost+=cost
class Runtime:
    """框架: 掌状态/预算/权限/停损。大脑只决策,不直接执行。"""
    def __init__(self,memory=None,store=None):
        self.registry=Registry(); self.tasks={}; self.memory=memory; self.messages=[]; self.store=store
    def register_organ(self,kind,name,capabilities=None,activate=True):
        o=self.registry.register(Organ(kind,name,capabilities=capabilities or []))
        if activate: o.status="active"
        return o
    def create_task(self,goal,**kw):
        t=Task(goal,**kw); self.tasks[t.id]=t
        if self.store:
            t.on_change=lambda task: self.store.save_task(task)
            self.store.save_task(t); self.store.log_event(t.id,"created",{"goal":goal},workspace_id=t.workspace_id)
        if self.memory: self.memory.audit("task_created",f"{t.id}:{goal}")
        return t
    def recover(self):
        """重启恢复: 未完成任务载回;中断在 planning/running/checking 的转 awaiting_approval 等人确认,不自动续跑。"""
        if not self.store: return []
        out=[]
        for row in self.store.load_tasks(["created","planning","awaiting_approval","running","checking"]):
            t=Task(row["goal"],row["budget_calls"],row["budget_cost"],task_id=row["id"],
                   workspace_id=row["workspace_id"] if "workspace_id" in row.keys() and row["workspace_id"] else "default")
            t.used_calls=row["used_calls"]; t.used_cost=row["used_cost"]
            t.state="awaiting_approval" if row["state"] in ("planning","running","checking") else row["state"]
            t.on_change=lambda task: self.store.save_task(task)
            self.tasks[t.id]=t; self.store.save_task(t)
            self.store.log_event(t.id,"recovered",{"from_state":row["state"],"to_state":t.state},workspace_id=t.workspace_id)
            out.append(t)
        return out
    def health(self,checks=None):
        """器官健康检查与降级: checks={(kind,name):fn};无 fn 的器官标 unknown。"""
        checks=checks or {}; report={}
        for o in self.registry.organs.values():
            fn=checks.get((o.kind,o.name))
            if fn: self.registry.health_check(o.kind,o.name,fn)
            report[f"{o.kind}:{o.name}"]={"status":o.status,"health":o.health,"detail":o.health_detail}
        return report
    def send(self,sender,recipient,type,payload=None,task_id=""):
        m=Message(sender,recipient,type,payload or {},task_id); self.messages.append(m); return m
    def assemble_context(self,goal,knowledge=None,memory=None,workspace_id=None):
        """给大脑组装上下文: 知识命中 + 已确认记忆,只带引用不带全量。"""
        ctx={"knowledge":[],"memory":[]}
        if knowledge: ctx["knowledge"]=knowledge.search(goal)[:5]
        if memory: ctx["memory"]=[m["content"] for m in memory.recall("",limit=10,workspace_id=workspace_id)]
        return ctx
    def run_plan(self,task,brain,executor=None,context=None,timeout_s=None):
        """最小闭环: planning(大脑决策)->running(执行)->checking->done;预算/批准拦截。"""
        task.transition("planning"); task.spend(calls=1)
        decision=brain.decide(task.goal,context)
        self.send("brain","framework","decision",decision,task.id)
        if decision.get("required_approval"):
            task.transition("awaiting_approval"); return {"task":task.id,"state":task.state,"decision":decision}
        return self._execute(task,decision,executor,timeout_s)
    def approve_and_run(self,task,brain,executor=None):
        """批准闸恢复: awaiting_approval -> running -> checking -> done/failed。"""
        if task.state!="awaiting_approval": raise ValueError(f"任务不在待批准状态: {task.state}")
        task.spend(calls=1)
        decision=brain.decide(task.goal)
        decision["required_approval"]=[]
        return self._execute(task,decision,executor)
    def reject(self,task):
        """批准拒绝: awaiting_approval -> stopped,留事件。"""
        if task.state!="awaiting_approval": raise ValueError(f"任务不在待批准状态: {task.state}")
        task.transition("stopped")
        if self.store: self.store.log_event(task.id,"rejected",{},workspace_id=task.workspace_id)
        return {"task":task.id,"state":task.state}
    def _execute(self,task,decision,executor,timeout_s=None):
        task.transition("running")
        if not executor: result={"ok":True,"note":"无执行器,空跑"}
        elif timeout_s:
            with ThreadPoolExecutor(max_workers=1) as ex:
                try: result=ex.submit(executor,task,decision).result(timeout=timeout_s)
                except FutTimeout: result={"ok":False,"error":f"执行器超时>{timeout_s}s,已停损"}
                except BudgetExceeded as e: result={"ok":False,"error":str(e)}
        else:
            try: result=executor(task,decision)
            except BudgetExceeded as e: result={"ok":False,"error":str(e)}
        task.transition("checking")
        task.transition("done" if result.get("ok") else "failed")
        if self.store:
            self.store.save_task(task,result=result)
            self.store.log_event(task.id,"finished",{"state":task.state,"ok":bool(result.get("ok"))},workspace_id=task.workspace_id)
        return {"task":task.id,"state":task.state,"decision":decision,"result":result,
                "used_calls":task.used_calls,"used_cost":task.used_cost}
