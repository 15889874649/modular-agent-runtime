"""调度子系统(大脑#203 明确化): 周期任务的持续下发从 service 里独立出来。

职责边界:
- 本模块只管"什么时候下发": 到期扫描、间隔推进由 WorkspaceStore 记账,
  下发动作回调 service.create_task(任务状态机/预算/批准闸仍归框架)。
- 不执行任务、不碰器官;设备离线时 serve 进程不在,调度自然停(托管语义:
  设备开着才持续跑),重启后 next_run 已过期的周期任务在首个 tick 补发一次,
  不追赶补发多次(mark_schedule_run 直接推进到 now+interval)。
- 状态可观测: status() 给工作台右栏/审计用(running/interval/last_tick/fired_total)。
"""
import threading, time

class Scheduler:
    def __init__(self, hosted, dispatch, interval_s=1.0, on_event=None, on_tick=None):
        """hosted: WorkspaceStore; dispatch(schedule)->task_id; on_event(dict) 可选广播。"""
        self.hosted = hosted; self.dispatch = dispatch; self.on_tick = on_tick
        self.interval_s = float(interval_s); self.on_event = on_event
        self._stop = threading.Event(); self._thread = None
        self.last_tick = None; self.fired_total = 0; self.last_error = None

    def tick(self, now=None):
        """扫描到期周期任务并逐个下发;返回本次下发的 task_id 列表。单条失败不阻断其余。"""
        now = now or time.time(); self.last_tick = now
        if self.on_tick:
            try: self.on_tick(now)
            except Exception as e: self.last_error = f"watchdog: {str(e)[:200]}"
        if not self.hosted: return []
        fired = []
        for sch in self.hosted.due_schedules(now):
            # P0-03 原子认领:并发/重复 tick 只有一个能认领同一到期点,防重复执行
            if hasattr(self.hosted,"claim_schedule") and not self.hosted.claim_schedule(sch["id"], sch["next_run"], now):
                continue
            try:
                task_id = self.dispatch(sch)
            except Exception as e:
                self.last_error = f"schedule {sch['id']}: {str(e)[:200]}"
                if hasattr(self.hosted,"release_schedule_claim"):
                    self.hosted.release_schedule_claim(sch["id"], now+60)
                continue
            self.hosted.mark_schedule_run(sch["id"], task_id, now)
            self.fired_total += 1; fired.append(task_id)
            if self.on_event:
                self.on_event({"type": "schedule_fired", "schedule_id": sch["id"],
                               "task_id": task_id, "workspace_id": sch["workspace_id"]})
        return fired

    def start(self):
        if self._thread and self._thread.is_alive(): return self._thread
        self._stop.clear()
        def loop():
            while not self._stop.wait(self.interval_s):
                try: self.tick()
                except Exception as e: self.last_error = str(e)[:200]
        self._thread = threading.Thread(target=loop, daemon=True, name="agent-scheduler")
        self._thread.start(); return self._thread

    def stop(self):
        self._stop.set()
        if self._thread: self._thread.join(timeout=2)
        self._thread = None

    def status(self):
        nxt = None
        if self.hosted:
            enabled = [s for s in self.hosted.list_schedules() if s["enabled"]]
            nxt = min((s["next_run"] for s in enabled), default=None)
            total, en = len(self.hosted.list_schedules()), len(enabled)
        else:
            total = en = 0
        return {"running": bool(self._thread and self._thread.is_alive()),
                "interval_s": self.interval_s, "last_tick": self.last_tick,
                "fired_total": self.fired_total, "last_error": self.last_error,
                "schedules_total": total, "schedules_enabled": en, "next_due": nxt}
