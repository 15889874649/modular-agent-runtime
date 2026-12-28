import time, uuid, json, threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutTimeout
from .organs import Registry, Organ, Message
STATES=["created","planning","awaiting_approval","running","checking","done","partial","failed","stopped"]
TRANSITIONS={"created":["planning","stopped"],"planning":["awaiting_approval","running","failed","stopped"],
 "awaiting_approval":["running","stopped"],"running":["checking","failed","stopped"],
 "checking":["done","partial","running","failed","stopped"],"done":[],"partial":[],"failed":[],"stopped":[]}
class BudgetExceeded(Exception): pass
class Task:
    def __init__(self,goal,budget_calls=0,budget_cost=0.0,task_id=None,workspace_id="default"):
        self.id=task_id or uuid.uuid4().hex[:12]; self.on_change=None; self.goal=goal; self.state="created"
        self.workspace_id=workspace_id
        self.budget_calls=budget_calls; self.budget_cost=budget_cost
        self.used_calls=0; self.used_cost=0.0; self.log=[]; self.result_payload=None
        self.stop_requested=False; self.stop_reason=""
        self.decision_sheets=[]; self.execution_reports=[]; self.escalations=0; self.supervision=[]
        self.decision_model=""; self.executor_model=""; self.permission="ask"; self.completion_status=""; self.verification=None
        self._run_lock=threading.Lock()  # 执行认领:同一任务只许一条执行线程,防双跑 done->running
    def transition(self,to):
        if to not in TRANSITIONS[self.state]: raise ValueError(f"非法状态流转 {self.state}->{to}")
        self.log.append({"from":self.state,"to":to,"ts":time.time()}); self.state=to
        if self.on_change: self.on_change(self)
    def spend(self,calls=1,cost=0.0):
        # 预算默认不设上限:budget_calls/budget_cost 为 0/None 表示不限,显式设正数才拦截
        if (self.budget_calls and self.used_calls+calls>self.budget_calls) or \
           (self.budget_cost and self.used_cost+cost>self.budget_cost):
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
        """重启恢复: 全部任务载回内存(终态保持原状态+结果,重启后仍可查);
        中断在 planning/running/checking 的转 awaiting_approval 等人确认,
        不自动续跑。返回值只含未完成任务(旧口径)。"""
        if not self.store: return []
        out=[]
        for row in self.store.load_tasks():
            t=Task(row["goal"],row["budget_calls"],row["budget_cost"],task_id=row["id"],
                   workspace_id=row["workspace_id"] if "workspace_id" in row.keys() and row["workspace_id"] else "default")
            t.used_calls=row["used_calls"]; t.used_cost=row["used_cost"]
            _keys=row.keys()
            t.decision_model=(row["decision_model"] or "") if "decision_model" in _keys else ""
            t.executor_model=(row["executor_model"] or "") if "executor_model" in _keys else ""
            t.permission=(row["permission"] or "ask") if "permission" in _keys else "ask"
            t.escalations=int(row["escalations"] or 0) if "escalations" in _keys else 0
            if "log_json" in _keys and row["log_json"]:
                try: t.log=json.loads(row["log_json"]) or []
                except Exception: t.log=[]
            t.on_change=lambda task: self.store.save_task(task)
            self.tasks[t.id]=t
            if row["state"] in ("done","partial","failed","stopped"):
                t.state=row["state"]
                if row.get("result"):
                    try: t.result_payload=json.loads(row["result"])
                    except Exception: t.result_payload=None
                continue
            t.state="awaiting_approval" if row["state"] in ("planning","running","checking") else row["state"]
            if row["state"] in ("planning","running","checking"):
                # P0-03:中断操作结果不确定,不自动重放,待用户确认后批准续跑
                t.completion_status="needs_confirmation"
                t.result_payload={"task":t.id,"state":t.state,"needs_confirmation":True,
                  "note":"服务重启时任务中断,已产生副作用不确定;确认后批准续跑,不会自动重放"}
            self.store.save_task(t)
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
    def _sheet(self,task,decision,kind="initial",failure=None):
        from .layered import make_decision_sheet
        sheet=make_decision_sheet(task,decision,len(task.decision_sheets)+1,kind=kind,
            decision_model=getattr(task,"decision_model",""),
            executor_model=getattr(task,"executor_model",""),failure=failure)
        task.decision_sheets.append(sheet); return sheet
    def _claim(self,task):
        """原子认领执行权;已终态返回既有结果,已被另一线程执行返回 duplicate 标记,
        两者都不再碰状态机(根因:双线程一先 done、另一再 transition running 抛
        非法状态流转 done->running,异常还覆盖了真实结果)。"""
        if task.state in ("done","partial","failed","stopped"):
            return task.result_payload or {"task":task.id,"state":task.state,"duplicate":True}
        lock=getattr(task,"_run_lock",None)
        if lock is None:
            lock=task._run_lock=threading.Lock()
        if not lock.acquire(blocking=False):
            return {"task":task.id,"state":task.state,"duplicate":True,
                    "note":"任务已在执行中,重复执行已忽略"}
        return None
    def run_plan(self,task,brain,executor=None,context=None,timeout_s=None,max_escalations=2):
        dup=self._claim(task)
        if dup is not None: return dup
        try:
            return self._run_plan(task,brain,executor,context,timeout_s,max_escalations)
        finally:
            task._run_lock.release()
    def _run_plan(self,task,brain,executor=None,context=None,timeout_s=None,max_escalations=2):
        """最小闭环: planning(大脑决策)->running(执行)->checking->done;预算/批准拦截。"""
        task.transition("planning"); task.spend(calls=1)
        decision=brain.decide(task.goal,context)
        if task.stop_requested or task.state=="stopped":
            return task.result_payload or {"task":task.id,"state":"stopped"}
        self.send("brain","framework","decision",decision,task.id)
        sheet=self._sheet(task,decision)
        if getattr(task, "permission", "ask") == "full":
            decision["required_approval"] = []  # 完全访问:不反复问,直接执行
        if decision.get("required_approval"):
            task.result_payload={"task":task.id,"state":"awaiting_approval","decision":decision,
                                 "decision_sheet":sheet,"decision_sheets":task.decision_sheets}
            task.transition("awaiting_approval"); return task.result_payload
        return self._execute(task,decision,executor,timeout_s,brain=brain,
                             max_escalations=max_escalations)
    def approve_and_run(self,task,brain,executor=None,max_escalations=2):
        dup=self._claim(task)
        if dup is not None: return dup
        try:
            return self._approve_and_run(task,brain,executor,max_escalations)
        finally:
            task._run_lock.release()
    def _approve_and_run(self,task,brain,executor=None,max_escalations=2):
        """批准闸恢复: awaiting_approval -> running -> checking -> done/failed。
        服务层批准时已同步转 running(点批准立刻有反馈、防重复批准),
        此处兼容已认领的 running;决策模型思考期间状态不再停在待批准。"""
        if task.state not in ("awaiting_approval","running"):
            raise ValueError(f"任务不在待批准状态: {task.state}")
        if task.state=="awaiting_approval": task.transition("running")
        task.spend(calls=1)
        decision=brain.decide(task.goal)
        if task.stop_requested or task.state=="stopped":
            return task.result_payload or {"task":task.id,"state":"stopped"}
        decision["required_approval"]=[]
        self._sheet(task,decision,kind="approved")
        return self._execute(task,decision,executor,brain=brain,
                             max_escalations=max_escalations)
    def stop(self,task,reason="用户停止"):
        """协作式停止:立即转 stopped;执行线程返回后凭 stop_requested 丢弃结果,
        不覆盖终态、不再产出。已终态拒绝(409 口径)。"""
        if task.state in ("done","partial","failed","stopped"):
            raise ValueError(f"任务已终态,不能停止: {task.state}")
        task.stop_requested=True; task.stop_reason=str(reason or "用户停止")[:200]
        task.result_payload={"task":task.id,"state":"stopped","reason":task.stop_reason}
        task.transition("stopped")
        if self.store: self.store.log_event(task.id,"stopped",{"reason":task.stop_reason},workspace_id=task.workspace_id)
        return task.result_payload
    def reject(self,task):
        """批准拒绝: awaiting_approval -> stopped,留事件。"""
        if task.state!="awaiting_approval": raise ValueError(f"任务不在待批准状态: {task.state}")
        task.result_payload={"task":task.id,"state":"stopped"}
        task.transition("stopped")
        if self.store: self.store.log_event(task.id,"rejected",{},workspace_id=task.workspace_id)
        return task.result_payload
    def _execute(self,task,decision,executor,timeout_s=None,brain=None,max_escalations=2):
        """决策/执行分层执行环: 执行模型按决策单干活->回传->失败升级决策模型
        裁决 retry(换方案再执行)/stop(停止);升级次数与预算双上限,框架停损。"""
        if task.stop_requested or task.state=="stopped":
            return task.result_payload or {"task":task.id,"state":"stopped"}
        from .layered import make_execution_report
        attempt=0; result={"ok":False,"error":"未执行"}; escalation=None
        while True:
            attempt+=1
            if task.state in ("done","partial","failed"):
                return task.result_payload or {"task":task.id,"state":task.state,"duplicate":True}
            if task.state!="running": task.transition("running")
            if not executor: result={"ok":True,"note":"无执行器,空跑"}
            elif timeout_s:
                with ThreadPoolExecutor(max_workers=1) as ex:
                    try: result=ex.submit(executor,task,decision).result(timeout=timeout_s)
                    except FutTimeout: result={"ok":False,"error":f"执行器超时>{timeout_s}s,已停损"}
                    except BudgetExceeded as e: result={"ok":False,"error":str(e)}
                    except Exception as e: result={"ok":False,"error":f"执行异常: {str(e)[:200]}"}
            else:
                try: result=executor(task,decision)
                except BudgetExceeded as e: result={"ok":False,"error":str(e)}
                except Exception as e: result={"ok":False,"error":f"执行异常: {str(e)[:200]}"}
            if not isinstance(result,dict): result={"ok":bool(result),"note":str(result)[:200]}
            if task.state in ("done","partial","failed"):
                return task.result_payload or {"task":task.id,"state":task.state,"duplicate":True}
            if task.stop_requested or task.state=="stopped":
                task.result_payload={"task":task.id,"state":"stopped","reason":task.stop_reason,
                                     "decision":decision,"discarded_result":True,
                                     "decision_sheets":task.decision_sheets,
                                     "execution_reports":task.execution_reports}
                return task.result_payload
            sheet_id=task.decision_sheets[-1]["id"] if task.decision_sheets else ""
            task.execution_reports.append(make_execution_report(
                task,attempt,result,sheet_id=sheet_id,
                executor_model=getattr(task,"executor_model","")))
            task.transition("checking")
            if result.get("ok"):
                # 监督闭环:执行回传反馈大脑验收(对照目标/决策单/证据),
                # revise 打回执行模型修正(至多2轮),accept 大脑给完成结论,
                # partial 如实部分完成;无 review 能力/验收失败如实 skipped 不冒充
                _rev_fn=getattr(brain,"review",None) if brain else None
                if _rev_fn and len(task.supervision)<2 and not result.get("partial"):
                    try: task.spend(calls=1)
                    except BudgetExceeded: _rev_fn=None
                if _rev_fn and len(task.supervision)<2 and not result.get("partial"):
                    _report={"ok":True,"attempt":attempt,
                        "note":str(result.get("note") or "")[:500],
                        "output_excerpt":str(result.get("output_excerpt") or result.get("output") or "")[:3000],
                        "written_files":result.get("written_files") or [],
                        "path":result.get("path") or "",
                        "tool_steps":result.get("tool_steps"),
                        "verification":result.get("verification")}
                    try: _rev=_rev_fn(task.goal,decision,_report) or {}
                    except Exception as e:
                        _rev={"verdict":"skipped","gaps":[f"验收异常:{str(e)[:200]}"]}
                    _verdict=str(_rev.get("verdict") or "skipped").lower()
                    task.supervision.append({"round":len(task.supervision)+1,
                        "attempt":attempt,"verdict":_verdict,
                        "conclusion":str(_rev.get("conclusion") or "")[:800],
                        "gaps":_rev.get("gaps") or [],"plan":_rev.get("plan") or [],
                        "decision_model":getattr(task,"decision_model",""),
                        "executor_model":getattr(task,"executor_model",""),
                        "created":time.time()})
                    self._sheet(task,{"decision":_verdict,"plan":_rev.get("plan") or [],
                        "verdict":_verdict,"conclusion":_rev.get("conclusion") or "",
                        "gaps":_rev.get("gaps") or [],
                        "confidence":_rev.get("confidence",0)},kind="supervision")
                    self.send("brain","framework","supervision_review",_rev,task.id)
                    if _verdict=="revise":
                        decision={**decision,"plan":_rev.get("plan") or decision.get("plan") or [],
                            "supervision_feedback":{"gaps":_rev.get("gaps") or [],
                                "instruction":"大脑验收未通过:按 gaps 与修正 plan 补做并拿出证据,"
                                              "已完成部分不要重做,完成后重新回传验收"}}
                        continue
                    if _verdict=="partial":
                        result={**result,"partial":True,
                            "note":str(_rev.get("conclusion") or result.get("note") or "")}
                    elif _verdict=="accept" and _rev.get("conclusion"):
                        result={**result,"brain_conclusion":str(_rev["conclusion"])[:800]}
                break
            # 执行失败 -> 升级决策模型裁决(次数/预算内)
            if not brain or task.escalations>=max_escalations: break
            try: task.spend(calls=1)
            except BudgetExceeded: break
            task.escalations+=1
            failure={"attempt":attempt,"error":result.get("error",""),
                     "note":result.get("note","")}
            esc=brain.decide(task.goal,{"escalation":{
                "attempt":attempt,"failure":failure,"previous_decision":decision,
                "instruction":"执行失败升级:decision=retry 给出换方案的plan重试;"
                              "decision=stop 停止并说明原因"}})
            if task.stop_requested or task.state=="stopped":
                task.result_payload={"task":task.id,"state":"stopped","reason":task.stop_reason,
                                     "decision_sheets":task.decision_sheets,
                                     "execution_reports":task.execution_reports}
                return task.result_payload
            escalation=esc
            self._sheet(task,esc,kind="escalation",failure=failure)
            self.send("brain","framework","escalation_decision",esc,task.id)
            if str(esc.get("decision","")).lower() in ("retry","proceed") \
                    and not esc.get("required_approval"):
                decision=esc; continue
            break  # 决策模型裁决停止/待批准 -> failed 如实收尾,不冒充完成
        # P0-04 真完成判定:执行 ok != 已验证完成。verification.checks 全过=verified;
        # partial=部分完成(终态 partial);checks 有失败=failed;无验证=unverified 如实标注
        ver=result.get("verification") if isinstance(result.get("verification"),dict) else None
        checks=(ver or {}).get("checks") or []
        if not result.get("ok"):
            final_state, comp = "failed", "failed"
        elif (ver or {}).get("status")=="partial" or result.get("partial"):
            final_state, comp = "partial", "partial"
        elif checks and all(c.get("ok") for c in checks if isinstance(c,dict)):
            final_state, comp = "done", "verified"
        elif checks:
            final_state, comp = "failed", "verification_failed"
            result={**result,"ok":False,"error":result.get("error") or "结果验证未通过"}
        else:
            final_state, comp = "done", "unverified"
        # 完成结论必返回:note 缺失/泛化时用产出摘录/文件/步骤合成人话结论,
        # 不许只回状态或内部错误让用户猜是否完成
        _note=str(result.get("note") or "").strip()
        _excerpt=str(result.get("output_excerpt") or result.get("output") or "").strip()
        _files=result.get("written_files") or ([result["path"]] if result.get("path") else [])
        if final_state in ("done","partial"):
            if str(result.get("brain_conclusion") or "").strip():
                _concl=str(result["brain_conclusion"]).strip()
            elif _note and _note not in ("执行产出","执行产出(纯文本)"):
                _concl=_note
            elif _excerpt:
                _concl=_excerpt[:800]
            elif _files:
                _concl="已完成,产出文件:"+"、".join(str(f) for f in _files[:10])
            else:
                _concl="已完成,详细过程见任务详情。"
            if comp=="partial" and not _concl.startswith("部分完成"):
                _concl="部分完成:"+_concl
        else:
            _concl=str(result.get("error") or _note or "任务未完成,详细过程见任务详情。")[:800]
        result={**result,"conclusion":_concl}
        if not _note or _note in ("执行产出","执行产出(纯文本)"):
            result["note"]=_concl[:500]
        task.completion_status=comp
        task.verification=ver or {"status":comp,"checks":checks,
            "note":"无独立验证证据" if comp=="unverified" else ""}
        task.result_payload={"task":task.id,"state":final_state,"conclusion":_concl,"decision":decision,
                             "result":result,"used_calls":task.used_calls,
                             "used_cost":task.used_cost,"attempts":attempt,
                             "escalations":task.escalations,"supervision":task.supervision,
                             "decision_sheets":task.decision_sheets,
                             "completion_status":comp,"verification":task.verification,
                             "execution_reports":task.execution_reports}
        if escalation is not None and not result.get("ok"):
            task.result_payload["escalation_decision"]=escalation
        task.transition(final_state)
        if self.store:
            self.store.save_task(task,result=result)
            self.store.log_event(task.id,"finished",{"state":task.state,"ok":bool(result.get("ok"))},workspace_id=task.workspace_id)
        return task.result_payload
