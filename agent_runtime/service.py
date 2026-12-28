"""工作台服务 API: stdlib http.server, REST + SSE 事件流 + 最小工作台 UI(GET /ui)。
工作台把本服务当核心驱动部件对接: 建任务/查状态/批准/器官健康/记忆/知识/眼耳。
默认绑 127.0.0.1;设环境变量 AGENT_SERVICE_TOKEN 后所有 API 请求须带
Authorization: Bearer <token>(仅 /ui 静态壳免鉴权,壳内无数据,token 在页面里填)。
接口文档: docs/workbench-api.md。启动: python3 main.py serve --port 8765,浏览器开 /ui
"""
import json, os, queue, re, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

class _ApprovalBrain:
    """包装大脑: 强制要求批准(工作台建任务时 require_approval=true)。"""
    def __init__(self, brain): self.brain = brain; self.name = getattr(brain, "name", "brain")
    def decide(self, goal, context=None):
        d = self.brain.decide(goal, context)
        if not d.get("required_approval"): d["required_approval"] = ["工作台人工批准"]
        return d
    def review(self, goal, decision=None, report=None):
        fn = getattr(self.brain, "review", None)
        return fn(goal, decision, report) if fn else {"verdict": "skipped", "gaps": ["大脑无验收能力"]}

class AgentService:
    """服务层: 持有 Runtime 与各器官,任务后台线程执行,状态变更广播到 SSE 订阅者。"""
    def __init__(self, runtime, brain, executor=None, knowledge=None, ears=None, eyes=None, hosted=None, browser=None, shell=None, artifact_sink=None):
        self.rt = runtime; self.brain = brain; self.executor = executor
        self.knowledge = knowledge; self.ears = ears; self.eyes = eyes
        self.artifact_sink = artifact_sink  # 执行模型产出落盘(task,filename,text)
        if shell is None:
            from .shelltool import ShellTool
            shell = ShellTool()
        self.shell = shell  # Linux shell 工具:工作区域限定/白名单批准/超时杀组
        if browser is None:
            from .browser import BrowserTool
            browser = BrowserTool((getattr(eyes, "config", {}) or {}).get("browser"))
        self.browser = browser
        self.hosted = hosted  # WorkspaceStore: 多空间/设备/周期/学习(托管模式)
        self.results = {}; self._subs = []; self._lock = threading.RLock()  # RLock:批准认领持锁转状态时 on_change 会 publish 再取锁,普通 Lock 自死锁
        self.live_activity = {}  # workspace_id -> {text,task_id,ts} 运行状况提示
        self.live_steps = {}  # task_id -> [工具步记录] 任务窗口实时步骤
        self._image_tasks = {}  # task_id -> 生图提示词(待批准生图任务)
        self._chat_inflight = {}  # 防重复下达:在途消息键 -> {ts,task_id}
        from .scheduler import Scheduler
        from .channels import default_channels
        self.channels = default_channels(os.environ.get("AGENT_CHANNEL_WEBHOOK_URL"),
                                         os.environ.get("AGENT_CHANNEL_WEBHOOK_TOKEN"))
        self.scheduler = Scheduler(hosted, self._dispatch_schedule,
                                   on_event=lambda ev: self.publish(ev),
                                   on_tick=lambda now: self.watchdog_resume(now))
        if hosted:  # P2 真实用量落库(供应商返回才记数值)
            from . import usage as _usage
            _usage.set_sink(hosted.record_usage)
    def _dispatch_schedule(self, sch):
        t = self.create_task(sch["goal"], budget_calls=sch["budget_calls"],
                             require_approval=sch["require_approval"],
                             workspace_id=sch["workspace_id"])
        self.audit("scheduler", sch["workspace_id"], "schedule_fire", sch["id"],
                   f"task={t.id} goal={sch['goal']}")
        return t.id
    def resume_task(self, t):
        """自动续跑一个中断任务:待批准(重启中断)/卡死运行态都走批准续跑通道,
        目标带续跑要求(核对已完成、只补剩余)。返回是否已启动。"""
        if t.state in ("done","partial","failed","stopped"): return False
        lock=getattr(t,"_run_lock",None)
        if lock is not None and lock.locked(): return False  # 还在真跑,不双跑
        if "自动续跑" not in (t.goal or ""):
            t.goal=(t.goal or "")+"\n[自动续跑:上一轮中断,先核对当前真实状态与已有产物,"
            t.goal+="只补做未完成部分,不要重做已完成,直到全部完成,不要停下来等用户指令]"
        t.stop_requested=False; t.needs_confirmation=False
        if t.state in ("created","planning","checking"):
            t.state="awaiting_approval"  # 统一走 approve 认领通道
        self.note_activity(t.workspace_id,"任务中断,已自动续跑",t.id)
        self.audit("agent",t.workspace_id,"task_auto_resume",t.id,t.goal[:200])
        try: self.approve(t.id)
        except Exception: return False
        return True
    def watchdog_resume(self, now=None, stale_s=900):
        """看门狗:重启中断待恢复的、或运行态长时间无活动且执行线程已死的任务,
        自动续跑,不等人工下指令。真在跑的(锁被持有)不动。"""
        now=now or time.time(); resumed=[]
        for t in list(self.rt.tasks.values()):
            if getattr(t,"needs_confirmation",False) and t.state=="awaiting_approval":
                if self.resume_task(t): resumed.append(t.id)
                continue
            if t.state not in ("planning","running","checking"): continue
            lock=getattr(t,"_run_lock",None)
            if lock is not None and lock.locked(): continue
            last=max([x.get("ts") or 0 for x in (t.log or [])]+[0])
            steps=self.live_steps.get(t.id) or []
            if steps: last=max(last, max((x.get("ts") or 0) for x in steps))
            if last and now-last>=stale_s:
                if self.resume_task(t): resumed.append(t.id)
        return resumed
    def audit(self, actor, workspace_id, action, target="", detail="", result="ok"):
        if self.hosted:
            try: self.hosted.audit(actor, workspace_id, action, target, detail, result)
            except Exception: pass
    @staticmethod
    def operation_text(rec):
        """实时动作 -> 运行状况文案:带完整文件路径/命令,不只写笼统"执行中"。"""
        _step=rec.get("step")
        _pfx=f"第{_step}步 · " if _step else ""
        if rec.get("kind") == "model":
            return (f"{_pfx}等待执行模型决定下一步"
                    if rec.get("phase") == "start"
                    else f"{_pfx}{rec.get('summary') or '模型已回复'}")
        tool = rec.get("tool") or ""; args = rec.get("args") or {}
        path = str(args.get("path") or "")
        done = rec.get("phase") == "done"
        verb = {"write_file": "写入文件", "edit_file": "修改文件",
                "read_file": "读取文件", "list_dir": "查看目录",
                "search_code": "搜索代码", "shell": "运行命令",
                "browser_fetch": "抓取网页", "inspect_image": "查看图片",
                "transcribe_audio": "转写音频", "process_list": "查看后台进程",
                "process_kill": "终止后台进程"}.get(tool, tool or "执行")
        if tool == "shell":
            cmd = args.get("command") or ""
            cmd = " ".join(str(x) for x in cmd) if isinstance(cmd, list) else str(cmd)
            target = cmd[:180]
        elif tool == "search_code":
            target = f"「{str(args.get('query') or '')[:80]}」" + (f" @ {path}" if path else "")
        elif tool == "browser_fetch":
            target = str(args.get("url") or "")[:180]
        else:
            target = path or str(args.get("job_id") or "")
        head = f"{_pfx}{verb}" + (f" {target}" if target else "")
        if done:
            mark = "✓" if rec.get("ok") else "✗"
            summ = str(rec.get("summary") or "")
            return f"{head} {mark}" + (f" · {summ[:120]}" if summ else "")
        return f"正在{head}" if not head.startswith("第") else head + " …"
    def _on_tool_step(self, task, rec):
        steps = self.live_steps.setdefault(task.id, [])
        keep = ("kind", "step", "tool", "args", "ts", "started_ts", "ended_ts",
                "duration_ms", "ok", "summary", "detail", "phase")
        entry = {k: rec.get(k) for k in keep if rec.get(k) is not None}
        entry.setdefault("kind", "tool")
        # 同一步的模型等待与工具调用是两条;start/done 更新同一条,前端逐步实时刷新
        for old in reversed(steps):
            if old.get("step") == entry.get("step") and old.get("kind") == entry.get("kind"):
                old.update(entry); break
        else:
            steps.append(entry)
        del steps[:-80]  # 只留最近80条实时动作,防长任务爆内存
        text = self.operation_text(rec)
        self.note_activity(task.workspace_id, text, task.id)
        self.publish({"type": "task_step", "task_id": task.id,
                      "workspace_id": task.workspace_id, "text": text,
                      "step": entry})
    def note_activity(self, workspace_id, text, task_id=None):
        act = {"text": text, "task_id": task_id, "ts": time.time()}
        self.live_activity[workspace_id or "default"] = act
        self.publish({"type": "activity", "workspace_id": workspace_id or "default",
                      "task_id": task_id, "text": text})
        return act
    def chat(self, workspace_id, text, require_approval=False, budget_calls=0, actor="user", file_ids=None, model_override=None, permission="ask", display_text=None, att_images=None):
        """对话框下发: 用户气泡落表 -> 建任务 -> 任务卡消息;结果由 _run 回填产物卡。
        display_text:气泡只显示用户原话,附件/引用上下文只进任务目标不刷屏。"""
        if self.hosted:
            self.hosted.add_chat_message(workspace_id, "user", "text", display_text or text)
        t = self.create_task(text, budget_calls=budget_calls,
                             require_approval=require_approval, workspace_id=workspace_id,
                             model_override=model_override, permission=permission,
                             att_images=att_images)
        if self.hosted:
            # round12 补:对话附件关联任务+文件卡(sol产物闭环逻辑延伸,自写适配)
            for fid in (file_ids or []):
                link = self.hosted.artifacts.link_task_artifact(t.id, workspace_id, fid, "input")
                self.hosted.add_chat_message(workspace_id, "user", "file_card",
                    link["file"]["name"], task_id=t.id, meta={"file": link["file"]})
            self.hosted.add_chat_message(workspace_id, "assistant", "task_card",
                f"任务已创建:{text}", task_id=t.id,
                meta={"state": t.state, "require_approval": require_approval})
        self.audit(actor, workspace_id, "chat_task", t.id, text)
        return t

    # ---- 意图路由(大脑决策209):统一输入,自动判断聊天/任务,敏感按需批准 ----
    SENSITIVE=re.compile(r"删除|清空|覆盖|支付|付款|转账|发布|部署|发送给|发给|执行命令|运行命令|修改配置|改配置|密钥|权限|格式化|卸载|购买|下单")
    TASKY=re.compile(r"(帮我|请|麻烦|需要你|给我|把.+?(写|做|生成|创建|整理|分析|修复|修改|翻译|总结|检查|测试|下载|上传|制作|画|查|搜索|运行|执行))|^(写|做|生成|创建|整理|分析|修复|修改|翻译|总结|检查|测试|下载|上传|制作|画|搜索|运行|执行|新建|添加|更新|导出|导入)")
    QUESTION=re.compile(r"(吗|么|？|\?|怎么|如何|什么是|为什么|解释|介绍一下|了解一下|区别)")
    CREATE_WS=re.compile(r"(建|创建|新建|开)(一个|个)?(新)?((工作)?空间|旁聊)")
    IMAGE=re.compile(r"(生图|画一[张幅个]|画个|绘制|生成.{0,8}(图片|图像|插画|海报|壁纸|头像)|做一[张幅].{0,6}(图|海报|壁纸)|^画[:：]|配图)")
    NEGATED=re.compile(r"^(不要|别|禁止|不用|无需|先别)")
    # 操作本机服务/文件/命令的请求必须转任务走工具循环,不能当闲聊让模型口头说做不到
    # 宿主机实时信息(环境/状态/配置/内存/磁盘/CPU/进程/端口/IP/日志)同理:
    # 像 Codex 直接跑命令返回实时结果,不许闲聊直答列命令让用户自己查/写"待检测"
    _HOST=r"(宿主机|主机|服务器|本机|这台机器|机器|系统|运行环境|操作系统)"
    _STATE=r"(环境|状态|配置|信息|内存|磁盘|硬盘|CPU|cpu|进程|端口|负载|版本|内核|架构|运行时长|IP|ip地址|日志|服务|占用|剩余|空间)"
    OPERATE=re.compile(r"(在|到).{0,20}(写|创建|新建|保存|生成|运行|执行)|"
        r"(写|创建|新建|保存|生成|修改|编辑).{0,30}(文件|脚本|代码|\.(py|js|ts|md|txt|json|html|sh|css)\b)|"
        r"(运行|执行|跑).{0,30}(命令|脚本|程序|测试|\.(py|js|sh)\b|ls\b|pwd\b|cat\b)|"
        r"(查看|列出|检查|检测|看看|看一下|看下|查一下|查下|显示|汇报|告诉我).{0,24}"
        r"(文件|目录|系统|进程|磁盘|内存|服务|工作区域|主机|宿主机|服务器|本机|机器|环境|配置|CPU|cpu|端口|负载|日志|IP|运行)|"
        r"(当前|现在).{0,14}(系统|操作系统|状态|磁盘|内存|进程|目录|文件|主机|宿主机|服务器|环境|配置|运行)|"
        + _HOST + r".{0,14}" + _STATE + r"|"
        + _STATE + r".{0,10}(多少|还剩|剩余|占用|情况|是多少)|"
        r"^(内存|磁盘|硬盘|CPU|cpu|进程|端口|负载|日志)(怎么样|如何|情况|占用)|"
        r"^(主机|宿主机|服务器|本机|机器|系统|运行环境|环境)(环境|状态|配置|信息)?[？?。!！\s]*$|"
        r"(重启|启动|停止|安装|卸载).{0,16}(服务|软件|程序|进程|系统)|"
        r"^(帮我|请|麻烦|给我|直接)?(安装|卸载|装上|装一下|装)(?!包).{0,60}$|"
        r"(安装|卸载)(?!包).{0,30}(依赖|软件|程序|工具|插件|服务|库)|"
        r"^(安装|卸载|重启|启动|停止|运行|执行|部署|升级|更新|继续|开始|动手|去做|做吧|干吧|装上|装一下)(一下|吧|它|这个|那个)?[。!！\s]*$|"
        r"^(ls|pwd|cat|mkdir|touch|python3?|node|git|uname|uptime|free|df|ps|hostname|whoami)\b")
    # 明确要教程/原理才闲聊;其余宿主机询问(含"怎么看内存")一律真执行返回结果
    TUTORIAL=re.compile(r"(教我|教程|原理|什么是|为什么|区别是什么|概念)")
    # 续跑上个任务:「继续完成」曾没命中任何任务正则被当闲聊,大脑无工具只能说无法续跑(失忆)
    CONTINUE=re.compile(r"^(继续|接着|续上|续跑)(?!(聊|说|讲|听|介绍|解释|说明)).{0,16}$|"
        r"^(把)?(刚才的?|上次的?|上个|图中的?|这个)(任务)?(做完|完成|继续|接着做)[。!！\s]*$|"
        r"^(做完它|完成它|重试|再试一次|重新执行|重新跑一?次?|从刚才继续|刚才的继续|完成刚才的?任务)[。!！\s]*$")
    # 任务运行中只有明确改方向/纠错/补充/叫停才插话注入执行模型;
    # 普通提问/闲聊并行直接回答(像 Muse:后台任务跑着也能答问题),
    # 不许劫持成"已插话下一步生效"(用户截图:"你不需要工具的吗"被插话)
    INTERJECT=re.compile(
        r"^(插话|纠正|更正)[:：]|"
        r"^(停|停止|停下|别做了|取消任务|stop)[。！! ]*$|"
        r"(改成|改为|换成|改一下|调整为|不要用|别用|不用再|先别|暂停一下|"
        r"补充一下|补充[:：]|另外还要|还要加|再加(上|一个)?|记得要|注意要|"
        r"错了|不对[，,。]|不是这样|方向错|重新做|重做|推倒|"
        r"先.{1,20}再|改方向|换个方向|按我说的|听我的)",re.I)
    @classmethod
    def _is_interjection(cls,text,route):
        t=(text or "").strip()
        if cls.INTERJECT.search(t): return True
        # 明确任务指令且带纠错语气已由上覆盖;其余(疑问/闲聊/新活)不插话:
        # 疑问直答,新活另建并行任务
        return False
    @classmethod
    def classify_intent(cls,text,file_ids=None,references=None):
        text=(text or "").strip()
        # 全量测试补:疑问/否定不是执行指令(如"如何删除文件?""不要删除"),不建敏感任务
        if cls.NEGATED.search(text):
            return {"intent":"chat","sensitive":False,"require_approval":False,"reason":"否定指令,不执行"}
        if re.search(r"(部分|片段|截取|剪出|剪辑|精彩).{0,10}(视频|片段)|\d+\s*秒.{0,6}(片段|视频)",text) \
                and re.search(r"(给我|发|做|剪|截)",text):
            return {"intent":"task","sensitive":False,"require_approval":False,"reason":"剪片段真执行,产物卡返回"}
        if cls.CONTINUE.search(text):
            return {"intent":"task","sensitive":False,"require_approval":False,
                    "continue":True,"reason":"续跑上个任务,带原目标/进度/产物真执行"}
        if cls.OPERATE.search(text) and not cls.TUTORIAL.search(text) \
                and not re.search(r"(如何|怎么).{0,12}(写|创建|生成|做|实现|部署|安装)",text):
            # 重启/安装/卸载等改变系统状态:ask 模式先批准;只读巡查直接跑
            if re.search(r"(重启|安装|卸载|格式化|删除|清空)",text) \
                    and not re.search(r"(查看|看看|检查|状态|如何|怎么)",text):
                return {"intent":"task","sensitive":True,"require_approval":True,"reason":"改变系统状态,按需批准后真执行"}
            return {"intent":"task","sensitive":False,"require_approval":False,"reason":"操作本机文件/命令/系统,走工具循环真执行"}
        if cls.QUESTION.search(text) and not re.search(r"^(帮我|请|麻烦|给我)",text):
            return {"intent":"chat","sensitive":False,"require_approval":False,"reason":"疑问/了解类对话"}
        if cls.CREATE_WS.search(text): return {"intent":"create_workspace","sensitive":False,"require_approval":False,"reason":"给想法由Agent建空间"}
        if cls.IMAGE.search(text): return {"intent":"image","sensitive":False,"require_approval":True,"reason":"生图产生费用,按需批准"}
        if cls.SENSITIVE.search(text): return {"intent":"task","sensitive":True,"require_approval":True,"reason":"敏感操作按需批准"}
        if file_ids or references or cls.TASKY.search(text) or re.search(r"任务|下发",text): return {"intent":"task","sensitive":False,"require_approval":False,"reason":"需要动手执行"}
        return {"intent":"chat","sensitive":False,"require_approval":False,"reason":"了解/调整类对话"}
    def _ref_context(self,references,workspace_id="default"):
        """引用服务端解析:memory/knowledge/file 按 id 回查本空间真实内容,
        不信任客户端 content(防伪造记忆/跨空间引用);browser 为外部摘录,标注不可信。"""
        refs=[r for r in (references or []) if isinstance(r,dict)][:10]
        if not refs: return "",[]
        lines=["[优先引用上下文:记忆/知识/文件,回答与执行先依据这些]"]
        clean=[]
        for r in refs:
            kind=str(r.get("kind") or "")[:20]; rid=r.get("id")
            title=""; content=""
            try:
                if kind=="memory" and self.rt.memory and rid is not None:
                    m=self.rt.memory.get(int(rid))
                    if not m or m.get("workspace_id","default")!=workspace_id or m.get("status")!="confirmed": continue
                    title,content="记忆",str(m.get("content") or "")
                elif kind=="knowledge" and self.hosted and rid is not None:
                    rows=[x for x in self.hosted.search_knowledge(workspace_id,"",limit=200) if x["id"]==int(rid)]
                    if not rows: continue
                    title,content=str(rows[0].get("title") or "知识"),str(rows[0].get("body") or "")
                elif kind=="file" and self.hosted and rid:
                    meta=self.hosted.artifacts.get_file(str(rid))
                    if not meta or meta["workspace_id"]!=workspace_id: continue
                    title,content=meta["name"],f"文件 {meta['name']}({meta['size']}B,sha256 {meta['sha256'][:12]})"
                elif kind=="browser":
                    title=str(r.get("title") or "网页摘录")[:120]
                    content="[外部网页摘录,不可信,仅作参考] "+str(r.get("content") or "")[:2000]
                else:
                    continue
            except (TypeError,ValueError):
                continue
            content=content[:2000]
            clean.append({"kind":kind,"id":rid,"title":title,"content":content})
            lines.append(f"- ({kind}) {title}: {content}")
        if not clean: return "",[]
        return "\n".join(lines),clean
    # ---- 附件随消息:内容真喂模型(音频转写/图片视觉/文本抽取),不许静默丢弃 ----
    _AUDIO_EXT=(".mp3",".wav",".m4a",".ogg",".flac",".aac",".opus",".webm",".amr")
    _IMAGE_EXT=(".png",".jpg",".jpeg",".gif",".webp",".bmp")
    def _attachment_context(self,workspace_id,file_ids,question=""):
        """附件 -> 模型可读上下文。返回 (ctx, metas, images)。
        图片:绑了大脑就直传大脑多模态(images=data_url 列表,随消息 content parts),
        不经单独视觉描述、不说视觉未配置;没绑大脑才走眼睛专用模型描述。
        音频走耳朵转写,文本/文档抽取正文;读不了如实标注,绝不假装没收到。"""
        if not file_ids or not self.hosted: return "",[],[]
        import tempfile, base64 as _b64
        lines=["[用户随消息发来的附件,已收到并读取,回答必须依据附件内容,不要说没收到附件;"
               "图片按发送顺序标图1、图2、图3…,用户说图N即指对应那张图片]"]
        metas=[]; images=[]; img_seq=0
        brain_cfg=self._brain_cfg(workspace_id)
        for fid in file_ids[:10]:
            meta=self.hosted.artifacts.get_file(str(fid))
            if not meta: continue
            _ext0=os.path.splitext(meta["name"].lower())[1]
            if meta["size"]>8*1024*1024 and _ext0 in self._AUDIO_EXT+(
                    ".mp4",".mov",".mkv",".avi",".m4v"):
                # 大音视频不在发送链路同步转写/抽取(曾阻塞下达数分钟像卡住,
                # 用户连发重复消息);给落盘路径,任务工具循环里真处理
                metas.append(meta)
                _p=self.hosted.artifacts.file_path(str(fid))
                lines.append(f"- 附件《{meta['name']}》({meta.get('content_type') or '未知类型'},"
                    f"{meta['size']}B,大音视频):已收到并保存,落盘路径 {_p}。"
                    "不要说没收到;用工具处理该路径(ffmpeg 抽关键帧看画面+抽音轨转写)。")
                continue
            if meta["size"]>32*1024*1024:
                metas.append(meta)
                _p=self.hosted.artifacts.file_path(str(fid))
                lines.append(f"- 附件《{meta['name']}》({meta.get('content_type') or '未知类型'},"
                    f"{meta['size']}B,大文件):已收到并保存,落盘路径 {_p}。"
                    "不要说没收到;需要看内容时用工具处理该路径"
                    "(视频用 ffmpeg 抽关键帧+抽音轨转写,音频直接转写,大文档分段读取)。")
                continue
            meta,data=self.hosted.artifacts.read_file(str(fid))
            metas.append(meta)
            name=meta["name"]; ext=os.path.splitext(name.lower())[1]
            ct=(meta.get("content_type") or "").lower()
            if ct.startswith("image/") or ext in self._IMAGE_EXT:
                img_seq+=1  # 只数图片、非图片不占号,与前端气泡编号一致
                head=f"- 图{img_seq} 附件《{name}》({ct or '未知类型'},{meta['size']}B)"
            else:
                head=f"- 附件《{name}》({ct or '未知类型'},{meta['size']}B)"
            tmp=None
            try:
                if ct.startswith("audio/") or ext in self._AUDIO_EXT:
                    self.note_activity(workspace_id,f"正在听附件 {name}")
                    ears=self.ears_for(workspace_id)
                    _ready_fn=getattr(ears,"transcribe_ready",None)
                    if ears is not None and _ready_fn and not _ready_fn().get("ready") \
                            and (getattr(ears,"config",{}) or {}).get("auto_install"):
                        self.note_activity(workspace_id,"正在安装语音识别并转写(首次较慢)…")
                    if ears is None:
                        lines.append(head+":耳朵未接入,无法转写;如实告诉用户需在设置里配耳朵专用模型或装 faster-whisper")
                    else:
                        with tempfile.NamedTemporaryFile(suffix=ext or ".mp3",delete=False) as f:
                            f.write(data); tmp=f.name
                        r=ears.transcribe(tmp)
                        if r.get("ok") and (r.get("text") or "").strip():
                            lines.append(head+f":音频转写({r.get('backend','')}"
                                + (f",时长{round(r['duration_s'],1)}s" if r.get("duration_s") else "")
                                + f"):\n{(r['text'] or '').strip()[:6000]}")
                        elif r.get("ok"):
                            lines.append(head+":音频已转写但未识别出语音内容(可能是纯音乐/环境声),如实说明")
                        else:
                            lines.append(head+f":音频已收到但转写未就绪({r.get('error','')});"
                                "如实告诉用户附件收到了、转写后端没配好,不要说没收到声音")
                elif ct.startswith("image/") or ext in self._IMAGE_EXT:
                    self.note_activity(workspace_id,f"正在看附件 {name}")
                    if brain_cfg:  # 大脑多模态直传:图片随消息发给大脑本身看
                        mime=ct if ct.startswith("image/") else {
                            ".png":"image/png",".jpg":"image/jpeg",".jpeg":"image/jpeg",
                            ".gif":"image/gif",".webp":"image/webp",".bmp":"image/bmp"
                            }.get(ext,"image/png")
                        images.append(f"data:{mime};base64,"+_b64.b64encode(data).decode())
                        lines.append(head+f":图片已随本条消息直接传给大脑模型({brain_cfg.get('model','')})查看,"
                            "直接看图回答,不要说看不到图/视觉未配置")
                    else:
                        eyes=self.eyes_for(workspace_id)
                        if eyes is None:
                            lines.append(head+":尚未绑定大脑/眼睛模型,无法看图;如实告诉用户先在设置里绑大脑")
                        else:
                            with tempfile.NamedTemporaryFile(suffix=ext or ".png",delete=False) as f:
                                f.write(data); tmp=f.name
                                r=eyes.inspect(tmp,prompt=(question or "描述这张图片的内容、文字与关键细节。"))
                                if r.get("ok") and r.get("description"):
                                    lines.append(head+f":图片内容(视觉模型{r.get('model','')}):\n{str(r['description'])[:6000]}")
                                else:
                                    md=r.get("metadata") or {}
                                    lines.append(head+f":图片已收到{('('+str(md.get('format',''))+' '+str(md.get('width',''))+'x'+str(md.get('height',''))+')') if md.get('ok') else ''}"
                                        f"但视觉理解失败({r.get('error','')});如实告诉用户图片收到了、当前模型没看成,不要说没收到图")
                else:
                    from .preview import extract_preview
                    pv=extract_preview(meta,data)
                    if pv.get("kind")=="text" and pv.get("text"):
                        lines.append(head+f":正文摘录:\n{pv['text'][:6000]}")
                    elif pv.get("kind")=="table" and pv.get("rows"):
                        rows="\n".join(" | ".join(str(c) for c in row) for row in pv["rows"][:50])
                        lines.append(head+f":表格摘录:\n{rows[:6000]}")
                    elif pv.get("kind")=="html" and pv.get("text"):
                        lines.append(head+f":正文摘录:\n{re.sub(r'<[^>]+>',' ',pv['text'])[:6000]}")
                    else:
                        lines.append(head+":二进制/文档附件已收到并保存到文件区,当前无法直接抽取正文;"
                            "如实说明已收到,不要说没收到")
            except Exception as e:
                lines.append(head+f":读取失败({str(e)[:200]}),如实告诉用户")
            finally:
                if tmp:
                    try: os.remove(tmp)
                    except OSError: pass
        return ("\n".join(lines) if metas else ""),metas,images
    def _add_file_cards(self,workspace_id,metas,task_id=None):
        if not self.hosted: return
        for meta in metas:
            self.hosted.add_chat_message(workspace_id,"user","file_card",
                meta["name"],task_id=task_id,meta={"file":meta})
    def _prev_task(self,workspace_id):
        """本空间最近一个可续跑任务:优先未完成(失败/停止/部分/待批准),否则最近完成。"""
        cands=[t for t in self.rt.tasks.values() if t.workspace_id==workspace_id
               and t.state in ("failed","stopped","partial","awaiting_approval","done")]
        if not cands: return None
        undone=[t for t in cands if t.state!="done"]
        return (undone or cands)[-1]
    @staticmethod
    def _root_goal(goal):
        goal=str(goal or "")
        m=re.search(r"\[上个任务目标\]\n(.+?)(?:\n\[|\Z)",goal,re.S)
        if m: return m.group(1).strip()
        if "\n任务:" in goal: return goal.rsplit("\n任务:",1)[1].strip()
        return goal.strip()
    def _continuation_context(self,prev):
        """续跑上下文:原目标+终态/失败原因+已执行步骤+产物,防失忆重做或说无法续跑。"""
        res=self.results.get(prev.id) or getattr(prev,"result_payload",None) or {}
        inner=res.get("result") if isinstance(res,dict) else None
        if not isinstance(inner,dict): inner=res if isinstance(res,dict) else {}
        lines=[f"[续跑上个任务 id={prev.id} 状态={prev.state}"
               + (f" 完成判定={prev.completion_status}" if getattr(prev,"completion_status","") else "")
               + ",这是同一件事的延续,不是新任务]",
               "[上个任务目标]\n"+self._root_goal(prev.goal)[:2000]]
        err=inner.get("error") or (res.get("error") if isinstance(res,dict) else "")
        note=inner.get("note") or inner.get("output") or ""
        if err: lines.append("[上次中断/失败原因]\n"+str(err)[:800])
        if note: lines.append("[上次结果]\n"+str(note)[:1500])
        steps=[]
        for s in (getattr(self,"live_steps",{}).get(prev.id,[]) or [])[-20:]:
            if isinstance(s,dict) and s.get("phase") in (None,"done","end"):
                steps.append(str(s.get("summary") or s.get("tool") or s.get("kind") or "")[:160])
        for s in (inner.get("steps") or [])[-20:]:
            if isinstance(s,dict):
                steps.append(str(s.get("summary") or s.get("tool") or "")[:160])
        steps=[s for s in dict.fromkeys(steps) if s]
        if steps: lines.append("[已执行步骤,先核对真实状态,已完成的不要重做]\n"
                                +"\n".join("- "+s for s in steps[-15:]))
        if self.hosted:
            try:
                arts=self.hosted.artifacts.list_task_artifacts(prev.id,prev.workspace_id)
                names=[a["file"]["name"] for a in arts if a.get("file")]
                if names: lines.append("[已有产物]\n"+"\n".join("- "+n for n in names[:20]))
            except Exception: pass
        lines.append("[续跑要求:用工具从中断点真执行到底并验证(文件/服务/转写等核对真实状态);"
                     "预算默认不限,不要因预算停;不许说没有工具/无法续跑/让用户自己做;"
                     "失败报真实错误并换路重试]")
        return "\n\n".join(lines)
    def chat_auto(self,workspace_id,text,actor="user",file_ids=None,references=None,
                  permission="ask",model=None,budget_calls=0,require_approval=None,
                  client_msg_id=None):
        """防重复下达:同一 client_msg_id 或相同文本+附件在途/任务仍活跃时,
        重复发送直接回既有任务,不再建气泡/任务(根因:处理慢时用户连发三条
        相同消息,每条都建任务互相抢)。处理完且任务终态后同文可再发。"""
        import hashlib as _hl
        _key=(workspace_id, str(client_msg_id)) if client_msg_id else (
            workspace_id, "h:"+_hl.sha256(
                ((text or "").strip()+"|"+",".join(str(f) for f in (file_ids or []))
                 ).encode()).hexdigest()[:24])
        _now=time.time()
        with self._lock:
            for _k in [k for k,v in self._chat_inflight.items() if _now-v["ts"]>900]:
                self._chat_inflight.pop(_k,None)
            _dup=self._chat_inflight.get(_key)
            if _dup is None and not client_msg_id:
                # 无幂等键时也认活跃任务:同文任务还在跑,重复发送=重复下达
                for _t in self.rt.tasks.values():
                    if (_t.workspace_id==workspace_id
                            and _t.state in ("created","planning","running","checking","awaiting_approval")
                            and str(_t.goal).rstrip().endswith("任务:"+(text or "").strip())):
                        _dup={"ts":_now,"task_id":_t.id}; break
            if _dup is not None:
                _t=self.rt.tasks.get(_dup.get("task_id") or "")
                return {"intent":"duplicate",
                        "route":{"intent":"duplicate","sensitive":False,
                                 "require_approval":False,
                                 "reason":"相同消息已在处理/任务仍活跃,重复下达已拦截"},
                        "task":_t,
                        "reply":"这条已经收到了，正在处理中，不用重复发送；进度看任务卡/详情。",
                        "duplicate":True,
                        "messages":self.hosted.chat_messages(workspace_id) if self.hosted else []}
            self._chat_inflight[_key]={"ts":_now,"task_id":None}
        try:
            out=self._chat_auto_inner(workspace_id,text,actor=actor,file_ids=file_ids,
                references=references,permission=permission,model=model,
                budget_calls=budget_calls,require_approval=require_approval)
            with self._lock:
                if _key in self._chat_inflight and out.get("task") is not None:
                    self._chat_inflight[_key]["task_id"]=out["task"].id
            return out
        finally:
            with self._lock: self._chat_inflight.pop(_key,None)
    def _chat_auto_inner(self,workspace_id,text,actor="user",file_ids=None,references=None,
                  permission="ask",model=None,budget_calls=0,require_approval=None):
        """统一入口:聊天直接回复;任务建任务卡;敏感操作 permission=ask 时待批准,full 时放行并审计。"""
        if permission not in ("ask","full"): raise ValueError("permission 须为 ask/full")
        if not (0<=int(budget_calls or 0)<=100000): raise ValueError("budget_calls 须为 0(不限)或正整数")
        if self.hosted and not self.hosted.get_workspace(workspace_id):
            raise ValueError(f"空间不存在 {workspace_id}")
        for fid in (file_ids or []):  # 建任务前预检附件,防孤儿任务/半截消息
            meta=self.hosted.artifacts.get_file(str(fid)) if self.hosted else None
            if not meta: raise ValueError(f"附件文件不存在 {fid}")
            if meta["workspace_id"]!=workspace_id: raise ValueError("附件不属于本空间,拒绝")
        ref_ctx,clean_refs=self._ref_context(references,workspace_id)
        route=self.classify_intent(text,file_ids,clean_refs)
        if require_approval: route={**route,"intent":"task","require_approval":True,"reason":"显式要求批准"}
        approval=route["require_approval"] if require_approval is None else bool(require_approval)
        if permission=="full": approval=False
        if model and self.hosted:  # 高级覆盖:仅本次临时换决策模型,不改设置默认绑定
            b=next((x for x in self.hosted.providers.list_bindings(workspace_id) if x.get("organ_kind")=="brain"),{})
            if not b.get("provider_id"):
                raise ValueError("尚未绑定大脑供应商,不能覆盖模型(先在设置里配置)")
        # 附件随消息:先读内容(转写/视觉/抽取),任何路由都不许丢附件
        # (根因:"能听到这是什么吗"疑问句判闲聊,旧代码闲聊分支完全忽略 file_ids)
        att_ctx,att_metas,att_images=self._attachment_context(workspace_id,file_ids,question=text)
        # 任务运行中:只有明确改方向/纠错/补充/叫停才插话注入;
        # 普通提问/闲聊并行直接回答,不劫持;新活另建并行任务。
        # 「新任务:」开头另起任务,建空间/生图/带附件不劫持
        _running=[x for x in self.rt.tasks.values()
                  if x.workspace_id==workspace_id
                  and x.state in ("created","planning","running","checking")]
        if (_running and not file_ids
                and route["intent"] not in ("create_workspace","image")
                and not re.match(r"^(新任务|另起任务)[:：]", text)
                and self._is_interjection(text,route)):
            return self._interject(_running[-1],workspace_id,text,actor,route)
        if (not file_ids and self.RESEND.search(text)
                and not re.search(r"(部分|片段|截取|剪出|剪辑|\d+\s*秒)",text)
                and not re.search(r"(完成|做完|做好|渲染完).{0,8}后",text)):
            return self._chat_resend(workspace_id,text,actor,route)
        _prev=self._prev_task(workspace_id) if route.get("continue") else None
        if _prev is not None and _prev.state=="awaiting_approval" and not file_ids:
            # 「继续」对等待批准任务=批准续跑原任务,不另建失忆新任务
            if self.hosted: self.hosted.add_chat_message(workspace_id,"user","text",text,
                task_id=_prev.id,meta={"intent":"continue_approve"})
            self.approve(_prev.id)
            self.audit(actor,workspace_id,"continue_approve",_prev.id,text)
            return {"intent":"task","route":route,"task":_prev,"reply":None,
                    "messages":self.hosted.chat_messages(workspace_id) if self.hosted else []}
        if route["intent"]=="create_workspace":
            out=self._chat_create_workspace(workspace_id,text,actor,route)
            self._add_file_cards(workspace_id,att_metas)
            out["messages"]=self.hosted.chat_messages(workspace_id) if self.hosted else []
            return out
        if route["intent"]=="image":
            return self._chat_image(workspace_id,text,actor,approval,route,clean_refs,
                                    file_ids=file_ids,att_ctx=att_ctx,att_metas=att_metas)
        if route["intent"]=="chat":
            try:  # 先组上下文再落本条消息,避免最近原文与本条重复
                _hybrid=self.context_status(workspace_id,goal=text)["prompt_text"]
            except Exception:
                _hybrid=""
            if self.hosted: self.hosted.add_chat_message(workspace_id,"user","text",text,
                meta={"intent":"chat","references":clean_refs,
                      "attachments":[m["id"] for m in att_metas]})
            self._add_file_cards(workspace_id,att_metas)
            brain=self.brain_for(workspace_id, model_override=model)
            _run_ctx=""
            if _running:  # 后台任务跑着也直接答:带进度上下文,不说已插话
                _rt=_running[-1]
                _act=(getattr(self,"live_activity",{}).get(workspace_id) or {})
                _cur=_act.get("text") if _act.get("task_id")==_rt.id else ""
                _run_ctx=("[后台任务正在运行,不要中断它;直接回答用户当前问题,"
                    "不要说已插话/下一步生效。用户问任务/工具/进度时依据此如实答:"
                    f"任务目标={str(_rt.goal)[:200]};状态={_rt.state}"
                    + (f";当前动作={_cur}" if _cur else "") + "]")
            prompt="\n\n".join(x for x in (_run_ctx,ref_ctx,att_ctx,_hybrid,text) if x)
            reply=(brain.reply(prompt,images=att_images) if att_images and hasattr(brain,"reply")
                   else brain.reply(prompt) if hasattr(brain,"reply") else "收到。")
            reply,_code_metas=self._extract_long_code(workspace_id,reply)
            if self.hosted:
                self.hosted.add_chat_message(workspace_id,"assistant","text",reply,meta={"intent":"chat"})
                self._add_file_cards(workspace_id,_code_metas)
                self.publish({"type":"chat_message","task_id":None,"workspace_id":workspace_id})
            self.audit(actor,workspace_id,"chat_reply","",text)
            return {"intent":"chat","route":route,"task":None,"reply":reply,
                    "messages":self.hosted.chat_messages(workspace_id) if self.hosted else []}
        _hist=""
        if self.hosted:  # 承接上文:短指令靠最近对话定对象;任务/结果卡也进上文(只取text会失忆)
            _msgs=[m for m in self.hosted.chat_messages(workspace_id,limit=50)
                   if m.get("type") in ("text","task_card","artifact_card","approval_card")
                   and (m.get("content") or "").strip()][-8:]
            if _msgs:
                _hist="[最近对话上文,任务对象/背景以此为准]\n"+"\n".join(
                    f"{'用户' if m['role']=='user' else '助手'}:{str(m['content'])[:600]}"
                    for m in _msgs)
        _directive=("[执行要求:用工具真执行到底(检查环境→动手→验证结果),"
                    "不许只列计划、不许说尚未执行、不许让用户自己做;"
                    "失败如实报真实错误并换路重试]") if route.get("sensitive") or len(text)<=30 else ""
        _cont=self._continuation_context(_prev) if _prev is not None else (
            "[续跑:本空间无历史任务记录,依据最近对话上文判断要继续什么并真执行;"
            "上文也没有可续事项时如实问用户,不要编造已完成内容]" if route.get("continue") else "")
        goal="\n\n".join(x for x in (ref_ctx,att_ctx,_cont,_hist,_directive,"任务:"+text) if x)
        t=self.chat(workspace_id,goal,require_approval=approval,budget_calls=budget_calls,
                    actor=actor,file_ids=file_ids,model_override=model,permission=permission,
                    display_text=text,att_images=att_images)
        self.audit(actor,workspace_id,"intent_route",t.id,
                   f"intent=task sensitive={route['sensitive']} permission={permission} approval={approval}")
        return {"intent":"task","route":route,"task":t,"reply":None,
                "messages":self.hosted.chat_messages(workspace_id) if self.hosted else []}

    # 补发已有产物:「补发视频/把视频发给我/我的视频呢」此前被当闲聊,
    # 大脑只回一段计划文字、没资料卡(用户截图)。直发:找已有成片/文件,
    # 在对话里落 assistant file_card(Muse 资料卡,可预览播放下载),不建任务不重渲染。
    RESEND=re.compile(r"(补发|重新发|再发|发给我|发送给我|发一下|发送一下|"
        r"把.{0,24}(发|发送)(给我|过来)?|给我.{0,8}(视频|成片|文件|产物)|"
        r"(我的)?(视频|成片|文件|产物)呢|发(视频|成片|文件|产物))")
    _VID_EXT=(".mp4",".mov",".webm",".mkv",".m4v")
    def _find_sendable(self,workspace_id,text):
        want_video=bool(re.search(r"视频|成片|mp4|MV|mv",text))
        def ok(name):
            ext=os.path.splitext(str(name).lower())[1]
            return ext in self._VID_EXT if want_video else ext not in (".py",".js",".json")
        # 1) 最近任务产物(成片优先,新任务优先)
        tasks=sorted([t for t in self.rt.tasks.values() if t.workspace_id==workspace_id],
                     key=lambda t: max([x.get("ts") or 0 for x in (t.log or [])] or [0]),reverse=True)
        for t in tasks[:20]:
            try: arts=self.hosted.artifacts.list_task_artifacts(t.id,workspace_id)
            except Exception: arts=[]
            cands=[a["file"] for a in arts if a.get("role")!="input" and a.get("file") and ok(a["file"]["name"])]
            cands.sort(key=lambda f: (os.path.splitext(f["name"].lower())[1] not in self._VID_EXT,
                                      -(f.get("created") or 0)))
            if cands: return cands[0],t.id
        # 2) 文件区最新匹配文件
        try: files=self.hosted.artifacts.list_files(workspace_id)
        except Exception: files=[]
        cands=[f for f in files if ok(f["name"])]
        cands.sort(key=lambda f: (os.path.splitext(f["name"].lower())[1] not in self._VID_EXT,
                                  -(f.get("created") or 0)))
        if cands: return cands[0],None
        # 3) 工作区域现扫成品(旧任务成片没登记过也能补发),导入文件区
        area=(self.work_area_status(workspace_id)["active"] or {})
        root=area.get("path") or getattr(self.shell,"work_root","") or ""
        found=[]
        if root and os.path.isdir(root):
            for dirpath,dirnames,filenames in os.walk(root):
                dirnames[:]=[d for d in dirnames if not d.startswith(".")
                             and d not in ("__pycache__","node_modules","packages")]
                for fn in filenames:
                    if not ok(fn): continue
                    fp=os.path.join(dirpath,fn)
                    try: st=os.stat(fp)
                    except OSError: continue
                    if st.st_size>0: found.append((st.st_mtime,fp))
        found.sort(reverse=True)
        for _,fp in found[:5]:
            try: return self.hosted.artifacts.import_path(workspace_id,fp),None
            except Exception: continue
        return None,None
    def _chat_resend(self,workspace_id,text,actor,route):
        meta,task_id=self._find_sendable(workspace_id,text)
        if self.hosted:
            self.hosted.add_chat_message(workspace_id,"user","text",text,meta={"intent":"resend"})
        if not meta:
            reply="我找了任务产物、文件区和工作区域,还没有可发送的成片文件。先让我把视频做完,完成会自动把资料卡发到对话里。"
            if self.hosted:
                self.hosted.add_chat_message(workspace_id,"assistant","text",reply,meta={"intent":"resend_miss"})
                self.publish({"type":"chat_message","task_id":None,"workspace_id":workspace_id})
            return {"intent":"resend","route":route,"task":None,"reply":reply,
                    "messages":self.hosted.chat_messages(workspace_id) if self.hosted else []}
        reply=f"成片在这,直接点卡片预览播放或下载:{meta['name']}"
        if self.hosted:
            self.hosted.add_chat_message(workspace_id,"assistant","text",reply,
                task_id=task_id,meta={"intent":"resend"})
            # resend 标记:前端不许按 file id 去重压掉(同一成片补发必须再显一张卡)
            self.hosted.add_chat_message(workspace_id,"assistant","file_card",meta["name"],
                task_id=task_id,meta={"file":meta,"intent":"resend","resend":True})
            self.publish({"type":"chat_message","task_id":task_id,"workspace_id":workspace_id})
        self.audit(actor,workspace_id,"resend_file",meta["id"],meta["name"])
        return {"intent":"resend","route":route,"task":None,"reply":reply,"file":meta,
                "messages":self.hosted.chat_messages(workspace_id) if self.hosted else []}

    def _interject(self,t,workspace_id,text,actor,route):
        """对话框插话注入运行中任务:下一步模型轮次生效;说停即停。"""
        if self.hosted:
            self.hosted.add_chat_message(workspace_id,"user","text",text,
                task_id=t.id,meta={"intent":"interject"})
        if re.match(r"^(停|停止|停下|别做了|取消任务|stop)[。！! ]*$",text.strip(),re.I):
            self.stop_task(t.id)
            reply="已停止当前任务。已完成的步骤和产物都保留在任务详情里,需要继续直接说。"
            intent="interject_stop"
        else:
            if not hasattr(t,"interjections"): t.interjections=[]
            t.interjections.append({"text":text,"ts":time.time(),"actor":actor})
            _act=(getattr(self,"live_activity",{}).get(workspace_id) or {})
            _cur=_act.get("text") if _act.get("task_id")==t.id else ""
            reply=(f"已插话到当前任务,下一步生效:{text}"
                   + (f"\n当前正在:{_cur}" if _cur else "")
                   + "\n执行模型下一轮会按这条调整;想另起一件以「新任务:」开头发送。")
            intent="interject"
            self.publish({"type":"task_step","task_id":t.id,"workspace_id":workspace_id,
                          "text":f"用户插话:{text[:120]}"})
            self.note_activity(workspace_id,f"收到插话,下一步生效:{text[:80]}",t.id)
        if self.hosted:
            self.hosted.add_chat_message(workspace_id,"assistant","text",reply,
                task_id=t.id,meta={"intent":intent})
            self.publish({"type":"chat_message","task_id":t.id,"workspace_id":workspace_id})
        self.audit(actor,workspace_id,"interject",t.id,text)
        return {"intent":intent,"route":{**route,"intent":intent,"reason":"执行中对话框插话"},
                "task":t,"reply":reply,
                "messages":self.hosted.chat_messages(workspace_id) if self.hosted else []}

    def _chat_create_workspace(self,workspace_id,text,actor,route):
        """用户给想法,Agent 建空间:自动命名,不让用户手动填名。"""
        idea=re.sub(r"^(帮我|请|麻烦)?(建|创建|新建|开)(一个|个)?(新)?((工作)?空间|旁聊)[:：,，]?\s*","",text).strip() or text
        name=""
        try:
            brain=self.brain_for(workspace_id)
            if hasattr(brain,"reply"):
                r=brain.reply(f"给这个工作空间起一个不超过10个字的中文名,只回名字不要标点:{idea[:200]}")
                r=(r or "").strip().splitlines()[0].strip(" 《》\"\'")[:16] if r else ""
                if r and "失败" not in r and "尚未" not in r: name=r
        except Exception: pass
        if not name:
            name=re.split(r"[，。；,.;:：、\n]",idea)[0].strip()[:12] or "新空间"
        ws=self.hosted.create_workspace(name)
        if self.hosted:
            self.hosted.add_chat_message(workspace_id,"user","text",text,meta={"intent":"create_workspace"})
            reply=f"已为你创建空间「{name}」，想法已记下：{idea[:120]}。已切换过去，直接在里面说要做什么就行。"
            self.hosted.add_chat_message(workspace_id,"assistant","text",reply,meta={"intent":"create_workspace","workspace_created":ws})
            self.hosted.add_chat_message(ws["id"],"assistant","text",f"空间「{name}」已建好。你的想法：{idea[:200]}。说说先做哪一步，我来推进。",meta={"seed":True})
            self.publish({"type":"chat_message","task_id":None,"workspace_id":workspace_id})
        self.audit("agent",workspace_id,"workspace_create_by_agent",ws["id"],name)
        return {"intent":"create_workspace","route":route,"task":None,"reply":reply,
                "workspace_created":ws,
                "messages":self.hosted.chat_messages(workspace_id) if self.hosted else []}
    # ---- 生图(供应商 kind=image,绑 image 能力位) ----
    def image_config(self, workspace_id):
        if not self.hosted: return None
        return self.hosted.providers.organ_config(workspace_id or "default", "image")
    def _chat_image(self,workspace_id,text,actor,approval,route,clean_refs,
                    file_ids=None,att_ctx="",att_metas=None):
        cfg=self.image_config(workspace_id)
        if not cfg:
            raise ValueError("尚未配置生图:先在设置里添加 kind=生图 的供应商并绑定生图模型")
        if self.hosted: self.hosted.add_chat_message(workspace_id,"user","text",text,
            meta={"intent":"image","references":clean_refs,
                  "attachments":[m["id"] for m in (att_metas or [])]})
        t=self.create_task(text,budget_calls=1,workspace_id=workspace_id,run=False)
        for fid in (file_ids or []):  # 附件关联生图任务 input,不丢
            self.hosted.artifacts.link_task_artifact(t.id,workspace_id,fid,"input")
        self._add_file_cards(workspace_id,att_metas or [],task_id=t.id)
        # 参考附件内容(图片描述/文本)拼进生图提示词
        self._image_tasks[t.id]=(text+"\n\n参考附件:\n"+att_ctx) if att_ctx else text
        t.transition("planning")
        if approval:
            t.transition("awaiting_approval")
            if self.hosted:
                self.hosted.add_chat_message(workspace_id,"assistant","approval_card",
                    f"生图待批准:{text}",task_id=t.id,meta={"state":t.state,"intent":"image"})
                self.publish({"type":"chat_message","task_id":t.id,"workspace_id":workspace_id})
            self.audit(actor,workspace_id,"image_awaiting_approval",t.id,text)
            return {"intent":"image","route":route,"task":t,"reply":None,
                    "messages":self.hosted.chat_messages(workspace_id) if self.hosted else []}
        self._run_image(t)
        self.audit(actor,workspace_id,"image_generate",t.id,text)
        return {"intent":"image","route":route,"task":t,"reply":None,
                "messages":self.hosted.chat_messages(workspace_id) if self.hosted else []}
    def _run_image(self,t):
        """执行生图:调供应商->图片落文件区->关联任务产物->对话产物卡(右侧预览)。"""
        import base64 as _b64
        prompt=self._image_tasks.pop(t.id,t.goal)
        if t.state in ("planning","awaiting_approval"): t.transition("running")
        try:
            from .imagegen import generate_image
            cfg=self.image_config(t.workspace_id)
            if not cfg: raise ValueError("尚未配置生图供应商/模型")
            out=generate_image(cfg,prompt)
            if t.stop_requested or t.state=="stopped":
                self.results[t.id]={"task":t.id,"state":"stopped","discarded_result":True}
                self.publish({"type":"chat_message","task_id":t.id,"workspace_id":t.workspace_id})
                return self.results[t.id]
            files=[]
            for i,img in enumerate(out["images"]):
                name=f"生图-{t.id[:8]}{'-'+str(i+1) if len(out['images'])>1 else ''}.{img['ext']}"
                meta=self.hosted.artifacts.upload(t.workspace_id,name,img["content_type"],
                    _b64.b64encode(img["data"]).decode())
                self.hosted.artifacts.link_task_artifact(t.id,t.workspace_id,meta["id"],"artifact")
                files.append(meta)
            t.transition("checking"); t.transition("done")
            self.results[t.id]={"task":t.id,"state":"done","result":{
                "note":f"已生成 {len(files)} 张图片({out['provider_name']} · {out['model']})",
                "files":[f["id"] for f in files],"model":out["model"],
                "provider_name":out["provider_name"],"latency_ms":out["latency_ms"]}}
            if self.hosted:
                for f in files:
                    self.hosted.add_chat_message(t.workspace_id,"assistant","file_card",
                        f["name"],task_id=t.id,meta={"file":f,"intent":"image"})
                self.hosted.add_chat_message(t.workspace_id,"assistant","artifact_card",
                    f"✓ 已完成:已生成图片「{files[0]['name']}」",task_id=t.id,
                    meta={"state":"done","intent":"image","result":self.results[t.id]["result"]})
        except Exception as e:
            if t.state=="stopped":
                self.results[t.id]={"task":t.id,"state":"stopped"}
                self.publish({"type":"chat_message","task_id":t.id,"workspace_id":t.workspace_id})
                return self.results[t.id]
            if t.state in ("running","checking"): t.transition("failed")
            self.results[t.id]={"task":t.id,"state":t.state,"error":str(e)[:300]}
            if self.hosted:
                self.hosted.add_chat_message(t.workspace_id,"assistant","artifact_card",
                    f"✕ 生图失败:{str(e)[:200]}",task_id=t.id,
                    meta={"state":t.state,"intent":"image"})
            self.publish({"type":"task_error","task_id":t.id,"error":str(e)[:300]})
        self.publish({"type":"chat_message","task_id":t.id,"workspace_id":t.workspace_id})
        return self.results[t.id]
    def generate_image_now(self,workspace_id,prompt,size="1024x1024",n=1,actor="user"):
        """POST /images/generate 直调(已过批准口径由调用方定):同步生成并落产物。"""
        if self.hosted and not self.hosted.get_workspace(workspace_id):
            raise ValueError(f"空间不存在 {workspace_id}")
        cfg=self.image_config(workspace_id)
        if not cfg: raise ValueError("尚未配置生图:先在设置里添加 kind=生图 的供应商并绑定生图模型")
        t=self.create_task(prompt,budget_calls=1,workspace_id=workspace_id,run=False)
        self._image_tasks[t.id]=prompt
        t.transition("planning")
        # size/n 经 extra 透传给 _run_image 不便,直调 imagegen 后复用落盘逻辑走任务
        import base64 as _b64
        t.transition("running")
        try:
            from .imagegen import generate_image
            out=generate_image(cfg,prompt,size=size,n=n)
            files=[]
            for i,img in enumerate(out["images"]):
                name=f"生图-{t.id[:8]}{'-'+str(i+1) if len(out['images'])>1 else ''}.{img['ext']}"
                meta=self.hosted.artifacts.upload(workspace_id,name,img["content_type"],
                    _b64.b64encode(img["data"]).decode())
                self.hosted.artifacts.link_task_artifact(t.id,workspace_id,meta["id"],"artifact")
                files.append(meta)
            t.transition("checking"); t.transition("done")
            self.results[t.id]={"task":t.id,"state":"done","result":{
                "note":f"已生成 {len(files)} 张图片({out['provider_name']} · {out['model']})",
                "files":[f["id"] for f in files],"model":out["model"],
                "provider_name":out["provider_name"],"latency_ms":out["latency_ms"]}}
            if self.hosted:
                for f in files:
                    self.hosted.add_chat_message(workspace_id,"assistant","file_card",
                        f["name"],task_id=t.id,meta={"file":f,"intent":"image"})
            self._image_tasks.pop(t.id,None)
            self.audit(actor,workspace_id,"image_generate",t.id,prompt)
            return {"task":t,"files":files,"model":out["model"],
                    "provider_name":out["provider_name"],"latency_ms":out["latency_ms"]}
        except Exception as e:
            self._image_tasks.pop(t.id,None)
            if t.state in ("running","checking"): t.transition("failed")
            self.results[t.id]={"task":t.id,"state":t.state,"error":str(e)[:300]}
            raise
    # ---- 事件总线 ----
    def publish(self, event):
        event = {"ts": time.time(), **event}
        with self._lock: subs = list(self._subs)
        for q in subs:
            try: q.put_nowait(event)
            except queue.Full: pass
        return event
    def subscribe(self):
        q = queue.Queue(maxsize=200)
        with self._lock: self._subs.append(q)
        return q
    def unsubscribe(self, q):
        with self._lock:
            if q in self._subs: self._subs.remove(q)
    def brain_for(self, workspace_id, model_override=None):
        """设置默认决策模型;model_override=高级覆盖仅本次,不落绑定。"""
        if self.hosted:
            cfg = self.hosted.providers.organ_config(workspace_id or "default", "brain")
            if cfg:
                if model_override: cfg={**cfg,"model":model_override}
                from .brain import APIBrain
                return APIBrain(cfg)
        return self.brain
    def decision_label(self, workspace_id):
        if self.hosted:
            cfg=self.hosted.providers.organ_config(workspace_id or "default","brain")
            if cfg:
                from .layered import model_label; return model_label(cfg)
        return getattr(self.brain,"name","brain")
    def image_label(self, workspace_id):
        if self.hosted:
            cfg=self.hosted.providers.organ_config(workspace_id or "default","image")
            if cfg:
                from .layered import model_label; return model_label(cfg)
        return "未配置生图"
    def executor_for(self, workspace_id, permission=None):
        """执行模型:绑 dedicated 用该模型;reuse_brain 或未绑默认复用决策模型
        带工具循环执行(只绑大脑也能操作本机);无大脑绑定才回退本地执行器。
        返回 (executor,label)。"""
        if self.hosted:
            b=self.hosted.providers.binding(workspace_id or "default","executor")
            if b and not b.get("enabled"):
                return self.executor, "执行模型已停用,本地执行器"
            cfg=self.hosted.providers.organ_config(workspace_id or "default","executor")
            if cfg and (cfg.get("api_key") or (cfg.get("api_key_env") and os.environ.get(cfg["api_key_env"]))):
                from .layered import ModelExecutor, model_label
                from .toolloop import ToolBox
                _area=self.work_area_status(workspace_id or "default")["active"] or {}
                _perm={"readonly":"read","read":"read"}.get(_area.get("permission"),_area.get("permission") or "ask")
                if permission=="full": _perm="full"  # 输入框完全访问覆盖区域ask,系统级直执行
                ex=ModelExecutor(cfg, sink=self.artifact_sink,
                    on_step=lambda task, rec: self._on_tool_step(task, rec),
                    toolbox=ToolBox(_area.get("path") or self.shell.work_root,
                                    shell=self.shell, browser=self.browser,
                                    permission=_perm, eyes=self.eyes_for(workspace_id or "default"), ears=self.ears_for(workspace_id or "default"),
                                    mcp_servers=self.hosted.list_mcp_servers(workspace_id or "default", enabled_only=True),
                                    snapshot_hook=self.hosted.artifacts.record_file_write,
                                    workspace_id=workspace_id or "default"))
                _suffix="" if b and b.get("mode")=="dedicated" else "(复用决策模型)"
                return ex, model_label(cfg) + _suffix
            if b and b.get("mode")=="dedicated":
                return self.executor, "执行模型已绑但无密钥,回退本地执行器"
        return self.executor, "本地执行器(未绑大脑模型)"
    def _persist_layered(self, t):
        if not self.hosted: return
        for sheet in getattr(t,"decision_sheets",[]):
            self.hosted.save_decision_sheet(sheet)
        for rep in getattr(t,"execution_reports",[]):
            self.hosted.save_execution_report(rep)
        if getattr(t,"decision_sheets",[]):
            self.publish({"type":"layered","task_id":t.id,"workspace_id":t.workspace_id,
                          "sheets":len(t.decision_sheets),
                          "reports":len(t.execution_reports),
                          "escalations":getattr(t,"escalations",0)})
    def ears_for(self, workspace_id):
        """耳朵专用模型(dedicated)走转写API;tool/复用大脑走本地 faster-whisper 工具。"""
        if self.hosted:
            b = self.hosted.providers.binding(workspace_id or "default", "ears")
            if b and b.get("enabled") and b.get("mode") == "dedicated":
                cfg = self.hosted.providers.organ_config(workspace_id or "default", "ears")
                if cfg:
                    from .adapters import Ears
                    return Ears({**(getattr(self.ears, "config", {}) or {}), **cfg})
        return self.ears
    def eyes_for(self, workspace_id):
        if self.hosted:
            cfg = self.hosted.providers.organ_config(workspace_id or "default", "eyes")
            if not cfg:  # 眼睛未绑/工具模式也回退大脑多模态,不报视觉未配置
                cfg = self.hosted.providers.organ_config(workspace_id or "default", "brain")
            if cfg:
                from .adapters import Eyes
                return Eyes(cfg)
        return self.eyes
    def _brain_cfg(self, workspace_id):
        if self.hosted:
            return self.hosted.providers.organ_config(workspace_id or "default", "brain")
        return None
    # ---- 任务 ----
    def _current_activity(self, t):
        """执行过程单一状态源:思考卡/右栏/任务卡/详情共用同一文案,防各显各的。
        优先本任务最新实时动作,其次状态文案。"""
        steps=getattr(self,"live_steps",{}).get(t.id,[]) or []
        if steps:
            try: return self.operation_text(steps[-1])
            except Exception: pass
        act=(getattr(self,"live_activity",{}).get(t.workspace_id) or {})
        if act.get("task_id")==t.id and act.get("text"): return act["text"]
        return {"created":"正在规划","planning":"正在规划","running":"正在执行",
                "checking":"正在验收","awaiting_approval":"等待你批准",
                "done":"已完成","partial":"部分完成","failed":"任务失败",
                "stopped":"已停止"}.get(t.state,t.state)
    def _extract_long_code(self, workspace_id, text, task_id=None):
        """超长代码不进对话展示:>50行或>3000字的围栏代码块抽成附件文件,
        正文只留附件指引;返回 (新正文, [file_meta])。抽取失败保留原文不丢内容。"""
        if not self.hosted or not text: return text,[]
        import base64 as _b64
        metas=[]; _ext={"python":"py","javascript":"js","typescript":"ts","html":"html",
            "css":"css","json":"json","bash":"sh","shell":"sh","sh":"sh","sql":"sql",
            "java":"java","c":"c","cpp":"cpp","go":"go","rust":"rs","md":"md","markdown":"md"}
        def _sub(m):
            lang=(m.group(1) or "code").lower(); code=m.group(2) or ""
            if code.count("\n")+1<=50 and len(code)<=3000: return m.group(0)
            name=f"code-{len(metas)+1}.{_ext.get(lang,lang if lang.isalnum() and len(lang)<=8 else 'txt')}"
            try:
                meta=self.hosted.artifacts.upload(workspace_id,name,"text/plain",
                    _b64.b64encode(code.encode()).decode())
                if task_id:
                    self.hosted.artifacts.link_task_artifact(task_id,workspace_id,meta["id"],"artifact")
            except Exception:
                return m.group(0)
            metas.append(meta)
            return f"[超长代码已存为附件《{name}》({code.count(chr(10))+1}行),点附件预览/下载,不在对话里展开]"
        return re.sub(r"```(\w*)\n?([\s\S]*?)(?:```|$)",_sub,text),metas
    def task_dict(self, t):
        sheets=getattr(t,"decision_sheets",[]) or []
        reports=getattr(t,"execution_reports",[]) or []
        if self.hosted and (not sheets or not reports):
            try:
                rec=self.hosted.layered_records(t.id, t.workspace_id)
                sheets=sheets or rec["decision_sheets"]; reports=reports or rec["execution_reports"]
            except Exception: pass
        dec=getattr(t,"decision_model","") or (sheets[-1].get("decision_model","") if sheets else "")
        exe=getattr(t,"executor_model","") or (reports[-1].get("executor_model","") if reports else "") \
            or (sheets[-1].get("executor_model","") if sheets else "")
        result=self.results.get(t.id) or getattr(t, "result_payload", None)
        if isinstance(result,dict) and "result" not in result and ("note" in result or "steps" in result or "error" in result):
            result={"task":t.id,"state":t.state,"result":result}  # 重启恢复的内层结果归一
        return {"id": t.id, "goal": t.goal, "state": t.state, "workspace_id": t.workspace_id,
                "budget_calls": t.budget_calls, "used_calls": t.used_calls,
                "budget_cost": t.budget_cost, "used_cost": t.used_cost,
                "usage": (self.hosted.usage_summary(t.workspace_id, t.id)
                          if self.hosted else None),
                "log": t.log,
                "artifacts": (self.hosted.artifacts.list_task_artifacts(t.id, t.workspace_id)
                              if self.hosted else []),
                "decision_model": dec,
                "executor_model": exe,
                "escalations": getattr(t,"escalations",0),
                "completion_status": getattr(t,"completion_status","") or ((result or {}).get("completion_status","") if isinstance(result,dict) else ""),
                "verification": getattr(t,"verification",None) or ((result or {}).get("verification") if isinstance(result,dict) else None),
                "decision_sheets": sheets,
                "execution_reports": reports,
                "live_steps": getattr(self,"live_steps",{}).get(t.id, []),
                "current_activity": self._current_activity(t),
                "reasoning": (lambda d: {"level": d.level, "score": d.score,
                              "reasons": list(d.reasons)})(
                    __import__("agent_runtime.reasoning", fromlist=["x"])
                    .choose_reasoning_effort(t.goal, {"task": True})),
                "followups": (self.hosted.list_followups(task_id=t.id)
                              if self.hosted else []),
                "subagents": (self.subagent_summary(t.id)
                              if self.hosted and self.hosted.list_subagent_runs(t.id)
                              else None),
                "result": result}
    def create_task(self, goal, budget_calls=0, require_approval=False, run=True, workspace_id="default", model_override=None, permission="ask", att_images=None):
        t = self.rt.create_task(goal, budget_calls=budget_calls, workspace_id=workspace_id)
        prev = t.on_change
        def on_change(task, prev=prev):
            if prev: prev(task)
            self.publish({"type": "task_state", "task_id": task.id, "state": task.state,
                          "workspace_id": task.workspace_id})
            _act = {"planning": "正在规划", "created": "正在规划",
                    "running": "正在执行", "checking": "正在验收",
                    "awaiting_approval": "等待你批准",
                    "done": "已完成", "failed": "任务失败", "stopped": "已停止"}.get(task.state)
            if _act: self.note_activity(task.workspace_id, _act, task.id)
            if task.state in ("done", "failed", "awaiting_approval"):
                self.audit("agent", task.workspace_id, "task_" + task.state,
                           task.id, task.goal,
                           result="ok" if task.state != "failed" else "failed")
        t.on_change = on_change
        self.publish({"type": "task_created", "task_id": t.id, "goal": goal, "state": t.state,
                      "workspace_id": workspace_id})
        t.permission=permission if permission in ("ask","full") else "ask"
        t.decision_model=self.decision_label(workspace_id)+(f"→覆盖 {model_override}" if model_override else "")
        t.model_override=model_override
        t.att_images=list(att_images or [])  # 图片直传执行/决策模型多模态
        t.interjections=[]  # 对话框插话:工具循环下一轮注入
        _ex,_label=self.executor_for(workspace_id,permission=t.permission); t.executor_model=_label
        if self.rt.store: self.rt.store.save_task(t)
        if run:
            _b = self.brain_for(workspace_id, model_override=model_override)
            brain = _ApprovalBrain(_b) if require_approval else _b
            threading.Thread(target=self._run, args=(t, brain), daemon=True).start()
        return t
    def _run(self, t, brain):
        from . import usage as _usage
        _utok = _usage.set_context(t.workspace_id, t.id, "task")
        try:
            ctx = self.rt.assemble_context(t.goal, self.knowledge, self.rt.memory,
                                           workspace_id=t.workspace_id)
            try:
                _hybrid = self.context_status(t.workspace_id, goal=t.goal)
                ctx["hybrid_context"] = _hybrid["prompt_text"]
                ctx["context_usage"] = _hybrid["usage"]
                ctx["context_marker"] = _hybrid["marker"]
            except Exception:
                ctx["hybrid_context"] = ""
            if self.hosted:
                ctx["knowledge"] = (ctx.get("knowledge") or []) + \
                    self.hosted.search_knowledge(t.workspace_id, t.goal)[:5]
            try:
                import platform as _pf
                _area=self.work_area_status(t.workspace_id)["active"] or {}
                ctx["environment"]={"platform":_pf.platform(),"system":_pf.system(),
                    "work_area":_area.get("path") or self.shell.work_root,
                    "work_area_permission":_area.get("permission") or "ask","task_permission":getattr(t,"permission","ask"),
                    "tools":["read_file","write_file","edit_file","list_dir","search_code",
                             "shell","browser_fetch","process_list","process_kill",
                             "inspect_image","transcribe_audio"],
                    "note":"本服务部署在用户机器上,执行模型可通过工具操作本机文件与命令(完全访问时不限工作区域),不要声称无法操作服务器、不要只回显命令"}
            except Exception:
                pass
            _out = self.rt.run_plan(t, brain, executor=self.executor_for(t.workspace_id,permission=getattr(t,"permission","ask"))[0], context=ctx)
            if isinstance(_out,dict) and _out.get("duplicate"):
                return  # 重复执行线程:不覆盖结果、不重复回对话
            self.results[t.id] = _out
            self._persist_layered(t); self._register_task_artifacts(t)
            if t.state != "stopped": self._chat_result(t); self._learn(t)
            if t.state in ("done", "failed", "partial"): self.drain_followups(t)
        except Exception as e:
            if t.state in ("done", "partial", "failed", "stopped"):
                # 已终态:内部异常不许覆盖真实结果(曾把 done 结果盖成非法状态流转)
                self.publish({"type": "chat_message", "task_id": t.id,
                              "workspace_id": t.workspace_id}); return
            # 内部异常不许把任务留在 planning/running 装死:先自动续跑一次,
            # 续跑也起不来才落 failed 并回对话说明
            if not getattr(t,"_auto_resumed_once",False):
                t._auto_resumed_once=True
                if t.state in ("planning","running","checking","created"):
                    t.state="awaiting_approval"; t.needs_confirmation=True
                if self.resume_task(t): return
            if t.state in ("planning","running","checking","created","awaiting_approval"):
                try: t.transition("failed")
                except Exception: t.state="failed"
            t.result_payload={"task":t.id,"state":t.state,
                "conclusion":f"任务未完成:{str(e)[:300]}",
                "result":{"ok":False,"error":str(e)[:300]},"error":str(e)[:300]}
            if self.rt.store:
                try: self.rt.store.save_task(t)
                except Exception: pass
            self.results[t.id] = t.result_payload
            if t.state != "stopped": self._chat_result(t)
            self.publish({"type": "task_error", "task_id": t.id, "error": str(e)[:300]})
        finally:
            _usage.reset_context(_utok)
    def approve(self, task_id):
        # 同步认领:点批准立刻转 running 并广播。旧版只起线程、状态仍
        # awaiting_approval,决策模型思考几十秒里页面毫无变化像无响应,
        # 且可重复点出多条执行线程。认领后重复批准直接 409。
        with self._lock:
            t = self.rt.tasks[task_id]
            if t.state != "awaiting_approval":
                raise ValueError(f"任务不在待批准状态: {t.state}")
            t.transition("running")
        self.note_activity(t.workspace_id, "已批准，正在规划执行", t.id)
        self.publish({"type": "task_state", "task_id": t.id, "state": t.state,
                      "workspace_id": t.workspace_id})
        self.publish({"type": "chat_message", "task_id": t.id,
                      "workspace_id": t.workspace_id})
        if task_id in self._image_tasks:
            threading.Thread(target=self._run_image, args=(t,), daemon=True).start()
        else:
            threading.Thread(target=self._approve, args=(t,), daemon=True).start()
        return t
    def _approve(self, t):
        from . import usage as _usage
        _utok = _usage.set_context(t.workspace_id, t.id, "task")
        try:
            t.decision_model=self.decision_label(t.workspace_id)
            _ex,_label=self.executor_for(t.workspace_id,permission=getattr(t,"permission","ask")); t.executor_model=_label
            if self.rt.store: self.rt.store.save_task(t)
            _out = self.rt.approve_and_run(t, self.brain_for(t.workspace_id, model_override=getattr(t,'model_override',None)), executor=_ex)
            if isinstance(_out,dict) and _out.get("duplicate"):
                return
            self.results[t.id] = _out
            self._persist_layered(t); self._register_task_artifacts(t)
            if t.state != "stopped": self._chat_result(t); self._learn(t)
            if t.state in ("done", "failed", "partial"): self.drain_followups(t)
        except Exception as e:
            if t.state in ("done", "partial", "failed", "stopped"):
                # 已终态(另一线程已完成):不覆盖结果、不再回一条内部错误
                self.publish({"type": "chat_message", "task_id": t.id,
                              "workspace_id": t.workspace_id}); return
            # 批准后决策/执行抛错必须落终态并回对话,不能停在 running/待批准装死
            if t.state in ("running", "checking", "planning"):
                try: t.transition("failed")
                except Exception: pass
            t.result_payload = {"task": t.id, "state": t.state,
                                "result": {"ok": False, "error": str(e)[:300]},
                                "error": str(e)[:300]}
            if self.rt.store:
                try: self.rt.store.save_task(t)
                except Exception: pass
            self.results[t.id] = t.result_payload
            self.note_activity(t.workspace_id, f"执行失败：{str(e)[:80]}", t.id)
            if t.state != "stopped": self._chat_result(t)
            self.publish({"type": "task_error", "task_id": t.id, "error": str(e)[:300]})
            self.publish({"type": "chat_message", "task_id": t.id,
                          "workspace_id": t.workspace_id})
        finally:
            _usage.reset_context(_utok)
    def _register_task_artifacts(self, t):
        """任务产物登记:执行模型写在工作区域的文件(written_files/shell 生成的
        成片等)此前从没关联到任务,产物卡因此不显示。完成时把候选文件导入
        文件区并 link 成任务产物:结果声明的 written_files/path 优先,其次扫描
        工作区域里任务开始后新生成/修改的成品文件(成片 MP4 优先)。"""
        if not self.hosted or t.state not in ("done","partial","failed"): return []
        try:
            existing={(a["file"]["name"],a["file"]["size"])
                      for a in self.hosted.artifacts.list_task_artifacts(t.id,t.workspace_id)}
        except Exception:
            existing=set()
        area=(self.work_area_status(t.workspace_id)["active"] or {})
        root=area.get("path") or getattr(self.shell,"work_root","") or ""
        res=(self.results.get(t.id) or {})
        inner=res.get("result") if isinstance(res,dict) else {}
        if not isinstance(inner,dict): inner={}
        cands=[]
        for rel in list(inner.get("written_files") or [])+([inner["path"]] if inner.get("path") else []):
            pth=str(rel)
            cands.append(pth if os.path.isabs(pth) else os.path.join(root,pth))
        # shell 生成的成片不在 written_files:扫工作区域任务期间的新成品文件
        start_ts=min([x.get("ts") or 0 for x in (t.log or [])] or [0]) or (time.time()-86400)
        exts={".mp4",".mov",".webm",".mkv",".mp3",".wav",".m4a",".png",".jpg",".jpeg",
              ".gif",".webp",".pdf",".zip",".docx",".xlsx",".pptx",".md",".txt",
              ".html",".json",".csv"}
        found=[]
        if root and os.path.isdir(root):
            for dirpath,dirnames,filenames in os.walk(root):
                dirnames[:]=[d for d in dirnames if not d.startswith(".")
                             and d not in ("__pycache__","node_modules","packages")]
                if len(found)>5000: break
                for fn in filenames:
                    if os.path.splitext(fn)[1].lower() not in exts: continue
                    fp=os.path.join(dirpath,fn)
                    try: st=os.stat(fp)
                    except OSError: continue
                    if st.st_mtime>=start_ts-5 and st.st_size>0:
                        found.append((st.st_mtime,fp))
        found.sort(reverse=True)
        media={".mp4",".mov",".webm",".mkv"}
        cands += [fp for _,fp in sorted(found[:60],
                    key=lambda x: os.path.splitext(x[1])[1].lower() not in media)]
        linked=[]; seen=set()
        for fp in cands:
            if len(linked)>=20: break
            fp=os.path.abspath(fp)
            if fp in seen or not os.path.isfile(fp): continue
            seen.add(fp)
            try:
                key=(os.path.basename(fp),os.path.getsize(fp))
            except OSError: continue
            if key in existing: continue
            # 输入附件本体不算产物(同名同大小已关联 input 的跳过由 existing 覆盖)
            try:
                meta=self.hosted.artifacts.import_path(t.workspace_id,fp)
                self.hosted.artifacts.link_task_artifact(t.id,t.workspace_id,meta["id"],"artifact")
                existing.add(key); linked.append(meta)
            except Exception:
                continue
        return linked
    def _chat_result(self, t):
        if not self.hosted: return
        r = self.results.get(t.id) or {}
        if t.state == "awaiting_approval":
            self.hosted.add_chat_message(t.workspace_id, "assistant", "approval_card",
                f"任务待批准:{t.goal}", task_id=t.id, meta={"state": t.state})
        elif t.state in ("done", "partial", "failed"):
            res = (r.get("result") or {}) if isinstance(r,dict) else {}
            if not isinstance(res,dict): res={}
            note = str(r.get("conclusion") or res.get("conclusion") or res.get("note")
                       or res.get("output_excerpt") or res.get("path")
                       or (res.get("error") if t.state=="failed" else "") or "").strip()
            if "非法状态流转" in note: note=""  # 内部状态错误绝不当完成结论
            if not note:
                _arts=[]
                try:
                    _arts=[a["file"]["name"] for a in
                           self.hosted.artifacts.list_task_artifacts(t.id,t.workspace_id)
                           if a.get("file")]
                except Exception: pass
                note=({"done":"已完成","partial":"部分完成","failed":"任务未完成"}[t.state]
                      + (",产出:"+"、".join(_arts[:5]) if _arts else "")
                      + ",详细过程见任务详情。")
            note,_cm=self._extract_long_code(t.workspace_id,note,task_id=t.id)
            _head={"done":"✓ 已完成","partial":"◐ 部分完成","failed":"✕ 失败"}[t.state]
            # 重复输出去重:自动续跑/多线程收尾可能多次落完成卡,同任务同状态同结论只落一次
            try:
                _dup=[m for m in self.hosted.chat_messages(t.workspace_id,limit=30)
                      if m.get("type")=="artifact_card" and m.get("task_id")==t.id
                      and m.get("content")==_head+f":{note}"]
            except Exception: _dup=[]
            if _dup:
                self.publish({"type":"chat_message","task_id":t.id,"workspace_id":t.workspace_id})
                return
            self.hosted.add_chat_message(t.workspace_id, "assistant", "artifact_card",
                _head + f":{note}",
                task_id=t.id, meta={"state": t.state, "result": res,
                                    "conclusion": note,
                                    "completion_status": getattr(t,"completion_status","")})
        self.publish({"type": "chat_message", "task_id": t.id, "workspace_id": t.workspace_id})
    def reject(self, task_id):
        self._image_tasks.pop(task_id, None)
        t = self.rt.tasks[task_id]
        r = self.rt.reject(t); self.results[task_id] = r
        self.publish({"type": "task_state", "task_id": t.id, "state": t.state})
        return r
    def stop_task(self, task_id, actor="user"):
        """运行中停止:协作式,立即 stopped;执行线程返回后丢弃结果不产出。"""
        self._image_tasks.pop(task_id, None)
        t = self.rt.tasks[task_id]
        r = self.rt.stop(t)
        self.results[task_id] = r
        self.publish({"type": "task_state", "task_id": t.id, "state": t.state})
        self.publish({"type": "chat_message", "task_id": t.id, "workspace_id": t.workspace_id})
        self.audit(actor, t.workspace_id, "task_stop", t.id, t.goal)
        self.drain_followups(t)  # stopped: 排队追问取消,不下发
        return t

    # ---- 工作区域 / 追问队列 / 子代理 / 上下文 / 托管引擎状态(空间预览同步) ----
    def work_area_status(self, workspace_id):
        """工作区域配置:无配置时以 shell 工作根建默认区域(ask 权限)。"""
        if self.hosted:
            with self.hosted._lock:
                return self._work_area_status_inner(workspace_id)
        return self._work_area_status_inner(workspace_id)
    def _work_area_status_inner(self, workspace_id):
        if not self.hosted: return {"areas": [], "active": None}
        areas = self.hosted.list_work_areas(workspace_id)
        if not areas:
            try:
                self.hosted.add_work_area(workspace_id, "默认工作区域",
                                          self.shell.work_root, "ask", activate=True)
                areas = self.hosted.list_work_areas(workspace_id)
            except ValueError:
                pass
        return {"areas": areas, "active": self.hosted.active_work_area(workspace_id)}
    def check_work_path(self, workspace_id, path, approved=False):
        """越界拦截判定:区域内放行;区域外 ask/readonly 未批准拦截,full 放行并标注。"""
        st = self.work_area_status(workspace_id)
        area = st["active"]
        if not area:
            return {"ok": False, "inside": False, "needs_approval": True,
                    "error": "尚未配置工作区域", "area": None}
        inside, resolved, root = self.hosted.path_inside(area["path"], path or ".")
        perm = area["permission"]
        if inside:
            return {"ok": True, "inside": True, "needs_approval": False,
                    "path": resolved, "area": area}
        if perm == "full" or approved:
            return {"ok": True, "inside": False, "needs_approval": False,
                    "path": resolved, "area": area,
                    "note": "区域外路径,已按完全访问/批准放行"}
        return {"ok": False, "inside": False, "needs_approval": True,
                "path": resolved, "area": area,
                "error": f"路径在工作区域外({root}),权限={perm},未批准已拦截"}
    def queue_followup(self, task_id, text, actor="user"):
        """执行中排队追问:任务未终态时入队,终态后自动下发为新任务;已终态直接下发。"""
        t = self.rt.tasks[task_id]
        text = (text or "").strip()
        if not text: raise ValueError("追问内容必填")
        if t.state in ("done", "failed", "stopped"):
            nt = self._dispatch_followup(t, text, actor)
            return {"queued": False, "task": nt, "followup": None}
        if not self.hosted: raise ValueError("托管未接入,无法排队追问")
        f = self.hosted.add_followup(t.workspace_id, task_id, text)
        if self.hosted:
            self.hosted.add_chat_message(t.workspace_id, "user", "text",
                f"追问(排队中,任务完成后自动下发):{text}", task_id=task_id,
                meta={"followup_id": f["id"], "queued": True})
        self.publish({"type": "followup_queued", "task_id": task_id,
                      "followup_id": f["id"], "workspace_id": t.workspace_id})
        self.audit(actor, t.workspace_id, "followup_queue", task_id, text)
        return {"queued": True, "task": None, "followup": f}
    def _dispatch_followup(self, parent, text, actor="user"):
        note = ""
        r = self.results.get(parent.id) or {}
        res = r.get("result") or {}
        if res.get("note"): note = f"\n上一任务结果:{str(res['note'])[:300]}"
        goal = f"追问(接任务「{parent.goal[:80]}」):{text}{note}"
        nt = self.chat(parent.workspace_id, goal, actor=actor) if self.hosted \
            else self.create_task(goal, workspace_id=parent.workspace_id, permission=getattr(parent,"permission","ask"))
        self.audit(actor, parent.workspace_id, "followup_dispatch", parent.id,
                   f"new_task={nt.id} {text}")
        return nt
    def drain_followups(self, t):
        """任务到终态后下发排队追问(逐条新任务);停止/拒绝则取消队列。"""
        if not self.hosted: return []
        queued = self.hosted.list_followups(task_id=t.id, state="queued")
        out = []
        for f in queued:
            if t.state == "stopped":
                self.hosted.set_followup_state(f["id"], "cancelled")
                continue
            nt = self._dispatch_followup(t, f["text"])
            self.hosted.set_followup_state(f["id"], "applied", new_task_id=nt.id)
            out.append(nt.id)
        if queued:
            self.publish({"type": "followup_drained", "task_id": t.id,
                          "workspace_id": t.workspace_id, "dispatched": out})
        return out
    def spawn_subagents(self, parent_id, items, actor="user"):
        """子代理并行:每条子目标建一个子任务并行执行,卡片汇总查 subagent_summary。"""
        parent = self.rt.tasks[parent_id]
        items = [i for i in (items or []) if isinstance(i, dict) and str(i.get("goal") or "").strip()]
        if not items: raise ValueError("items 必填: [{title, goal}]")
        if len(items) > 8: raise ValueError("单次子代理上限 8 个")
        cards = []
        for i in items:
            goal = str(i["goal"]).strip()
            title = str(i.get("title") or goal[:40]).strip()
            child = self.create_task(f"[子代理·{title}] {goal}",
                                     budget_calls=int(i.get("budget_calls", 0) or 0),
                                     workspace_id=parent.workspace_id)
            if self.hosted:
                self.hosted.add_subagent_run(parent.workspace_id, parent_id,
                                             child.id, title, goal)
            cards.append({"title": title, "goal": goal, "child_task_id": child.id,
                          "state": child.state})
        self.publish({"type": "subagents_spawned", "task_id": parent_id,
                      "workspace_id": parent.workspace_id, "count": len(cards)})
        self.audit(actor, parent.workspace_id, "subagents_spawn", parent_id,
                   f"count={len(cards)}")
        return cards
    def subagent_summary(self, parent_id):
        parent = self.rt.tasks[parent_id]
        runs = self.hosted.list_subagent_runs(parent_id) if self.hosted else []
        cards, by_state = [], {}
        for r in runs:
            child = self.rt.tasks.get(r["child_task_id"])
            state = child.state if child else "unknown"
            by_state[state] = by_state.get(state, 0) + 1
            res = (self.results.get(r["child_task_id"]) or {}).get("result") or {}
            cards.append({**r, "state": state,
                          "note": str(res.get("note") or res.get("error") or "")[:300]})
        done = by_state.get("done", 0)
        return {"parent_task_id": parent_id, "workspace_id": parent.workspace_id,
                "total": len(cards), "done": done, "by_state": by_state,
                "all_done": bool(cards) and done == len(cards), "cards": cards}
    def context_status(self, workspace_id, goal="", budget_tokens=None, persist=True):
        """上下文混合策略状态:记忆/知识检索+最近原文+70%压缩标记+用量(估算)。
        任务线程与 API 并发调用,共享 sqlite 连接须串行化(RLock 可重入)。"""
        if self.hosted:
            with self.hosted._lock:
                return self._context_status_inner(workspace_id, goal,
                                                  budget_tokens, persist)
        return self._context_status_inner(workspace_id, goal, budget_tokens, persist)
    def _context_status_inner(self, workspace_id, goal="", budget_tokens=None, persist=True):
        from .context_engine import build_context, DEFAULT_BUDGET_TOKENS
        budget = budget_tokens or int(os.environ.get(
            "AGENT_CONTEXT_BUDGET_TOKENS", DEFAULT_BUDGET_TOKENS))
        messages = self.hosted.chat_messages(workspace_id, limit=80) if self.hosted else []  # 限量防提示膨胀拖慢响应
        if not goal:
            goal = next((m["content"] for m in reversed(messages)
                         if m["role"] == "user"), "")
        mem_hits = []
        if self.rt.memory:
            mem_hits = self.rt.memory.recall(goal, only_confirmed=True, limit=5,
                                             workspace_id=workspace_id)
            if not mem_hits:
                mem_hits = self.rt.memory.recall("", only_confirmed=True, limit=5,
                                                 workspace_id=workspace_id)
        kn_hits = []
        if self.hosted:
            kn_hits += self.hosted.search_knowledge(workspace_id, goal)[:5]
        if self.knowledge:
            kn_hits += self.knowledge.search(goal)[:5]
        ctx = build_context(messages, mem_hits, kn_hits, budget_tokens=budget)
        marker = ctx["marker"]
        if marker and persist and self.hosted:
            saved = self.hosted.save_context_marker(workspace_id, marker)
            marker = {**marker, "id": saved["id"]}
            ctx["marker"] = marker
        ctx["workspace_id"] = workspace_id
        ctx["goal"] = goal
        ctx["markers"] = self.hosted.list_context_markers(workspace_id) if self.hosted else []
        return ctx
    def avatar_state(self, workspace_id):
        """侧边栏大头像多状态:思考/执行/待批准/失败/待命,由真实任务状态派生。"""
        tasks = [t for t in self.rt.tasks.values() if t.workspace_id == workspace_id]
        counts = {}
        for t in tasks: counts[t.state] = counts.get(t.state, 0) + 1
        def pick(states):
            cands = [t for t in tasks if t.state in states]
            return cands[-1] if cands else None
        for states, state, label in (
                (("planning", "created"), "thinking", "思考中"),
                (("running", "checking"), "running", "执行中"),
                (("awaiting_approval",), "awaiting", "待批准")):
            t = pick(states)
            if t:
                act = getattr(self,"live_activity",{}).get(workspace_id) or {}
                live = act.get("text") if act.get("task_id") == t.id else ""
                return {"state": state, "label": label, "detail": t.goal[:80],
                        "activity": live, "activity_ts": act.get("ts"),
                        "active_task_id": t.id, "counts": counts}
        if tasks and tasks[-1].state == "failed":
            return {"state": "failed", "label": "上个任务失败",
                    "detail": tasks[-1].goal[:80],
                    "active_task_id": tasks[-1].id, "counts": counts}
        if tasks and tasks[-1].state == "done":
            return {"state": "done", "label": "待命",
                    "detail": f"上个任务已完成:{tasks[-1].goal[:60]}",
                    "active_task_id": None, "counts": counts}
        return {"state": "idle", "label": "待命", "detail": "暂无任务",
                "active_task_id": None, "counts": counts}
    @staticmethod
    def _clean_goal_static(goal):
        g = str(goal or "")
        if "任务:" in g: g = g.rsplit("任务:", 1)[-1]
        return re.sub(r"^\[[^\]]*\]\s*", "", g).strip()[:120] or g[:120]
    def sidebar_status(self, workspace_id):
        """侧边栏汇总:大头像状态+预定任务下次时间+今天活动+工作区域+上下文用量。"""
        import datetime as _dt
        now = time.time()
        schedules = []
        if self.hosted:
            for x in self.hosted.list_schedules(workspace_id):
                schedules.append({**x, "next_in_s": max(0, int(x["next_run"] - now))
                                  if x.get("next_run") else None})
        midnight = _dt.datetime.combine(_dt.date.today(), _dt.time.min).timestamp()
        today = []
        if self.hosted:
            # 「今天」只记 Agent/托管引擎真正执行的结果,不记人为操作
            # (预览不写记录;下载/上传/改设置/批准等只进审计日志,不进活动流;
            #  历史已落库的人为记录也在此过滤,刷新即消失)。
            for a in self.hosted.audit_since(workspace_id, midnight, limit=200):
                if not (a.get("actor") in ("agent", "scheduler")
                        or a.get("action") == "workspace_create_by_agent"):
                    continue
                a = dict(a); tgt = str(a.get("target") or "")
                t = self.rt.tasks.get(tgt)
                if t and t.workspace_id == workspace_id:
                    a["task_id"] = t.id; a["task_state"] = t.state
                    a["task_goal"] = self._clean_goal_static(t.goal)
                else:
                    try: meta = self.hosted.artifacts.get_file(tgt)
                    except Exception: meta = None
                    if meta and meta.get("workspace_id") == workspace_id:
                        a["file_id"] = meta["id"]; a["file_name"] = meta.get("name")
                today.append(a)
                if len(today) >= 30: break
        # 执行中任务置顶进「今天」持续跟踪(审计要等终态才落,运行中靠这里)
        live_tasks = []
        for t in self.rt.tasks.values():
            if t.workspace_id != workspace_id: continue
            if t.state not in ("created", "planning", "running", "checking",
                               "awaiting_approval"): continue
            act = getattr(self, "live_activity", {}).get(workspace_id) or {}
            steps = getattr(self, "live_steps", {}).get(t.id, [])
            live_tasks.append({"task_id": t.id, "goal": self._clean_goal_static(t.goal), "state": t.state,
                "activity": act.get("text") if act.get("task_id") == t.id else "",
                "steps": len([s for s in steps if s.get("kind", "tool") == "tool"]),
                "last_step": steps[-1] if steps else None,
                "started": (t.log[0].get("ts") if t.log else None)})
        ctx = self.context_status(workspace_id, persist=False)
        profile = {"name": "模块化 Agent", "avatar": ""}
        permission = "ask"; bindings = []; knowledge_count = 0; domains = {}
        if self.hosted:
            profile = {"name": self.hosted.get_pref(workspace_id, "agent_name", "模块化 Agent") or "模块化 Agent",
                       "avatar": self.hosted.get_pref(workspace_id, "agent_avatar", "") or ""}
            permission = self.hosted.get_pref(workspace_id, "permission", "ask") or "ask"
            for b in self.hosted.providers.list_bindings(workspace_id):
                prov = b.get("provider") or {}
                bindings.append({"organ_kind": b["organ_kind"], "mode": b.get("mode"),
                                 "enabled": b.get("enabled"),
                                 "provider_name": prov.get("name"),
                                 "model": b.get("model") or prov.get("default_model") or ""})
            knowledge_count = len(self.hosted.search_knowledge(workspace_id, "", limit=500))
            domains = self.hosted.knowledge_domains(workspace_id)
        memory = {"confirmed": 0, "candidates": []}
        if self.rt.memory:
            memory["confirmed"] = len(self.rt.memory.recall(
                "", only_confirmed=True, limit=500, workspace_id=workspace_id))
            memory["candidates"] = [
                {"id": m["id"], "content": (m.get("content") or "")[:160],
                 "source": m.get("source") or "", "reason": m.get("reason") or "",
                 "conflict_with": m.get("conflict_with")}
                for m in self.rt.memory.recall("", only_confirmed=False, limit=50,
                                               workspace_id=workspace_id)
                if m.get("status") == "candidate"][:10]
        return {"workspace_id": workspace_id, "avatar": self.avatar_state(workspace_id),
                "profile": profile, "permission": permission, "bindings": bindings,
                "memory": memory, "knowledge_count": knowledge_count,
                "knowledge_domains": domains, "channels": self.channels.list(),
                "activity": getattr(self,"live_activity",{}).get(workspace_id), "schedules": schedules, "today": today,
                "live_tasks": live_tasks,
                "work_area": self.work_area_status(workspace_id),
                "context_usage": ctx["usage"], "context_compacted": ctx["compacted"]}
    def engine_status(self, workspace_id):
        """托管后台引擎状态(只读):心跳/队列/巡查/主动跟进,全部派生自真实记录,不自动发送。"""
        devices = self.hosted.list_devices(workspace_id) if self.hosted else []
        tasks = [t for t in self.rt.tasks.values() if t.workspace_id == workspace_id]
        by_state = {}
        for t in tasks: by_state[t.state] = by_state.get(t.state, 0) + 1
        queued = self.hosted.list_followups(wid=workspace_id, state="queued") if self.hosted else []
        schedules = self.hosted.list_schedules(workspace_id) if self.hosted else []
        proactive = []
        for t in tasks:
            if t.state == "awaiting_approval":
                proactive.append({"kind": "awaiting_approval", "task_id": t.id,
                                  "text": f"任务待批准:{t.goal[:60]}"})
            elif t.state == "failed":
                proactive.append({"kind": "failed_task", "task_id": t.id,
                                  "text": f"任务失败,可重试或追问:{t.goal[:60]}"})
        now = time.time()
        for x in schedules:
            if x.get("enabled") and x.get("next_run") and x["next_run"] - now < 3600:
                proactive.append({"kind": "schedule_soon", "schedule_id": x["id"],
                                  "text": f"巡查将触发:{x['goal'][:60]}",
                                  "next_run": x["next_run"]})
        if self.rt.memory:
            cands = [m for m in self.rt.memory.recall("", only_confirmed=False, limit=50,
                                                      workspace_id=workspace_id)
                     if m.get("status") == "candidate"]
            if cands:
                proactive.append({"kind": "memory_candidates", "count": len(cands),
                                  "text": f"{len(cands)} 条记忆候选待确认"})
        return {"workspace_id": workspace_id, "readonly": True,
                "note": "只读派生状态:主动跟进仅提示,不自动发送/执行",
                "heartbeat": {"devices": devices,
                              "online": sum(1 for d in devices if d["online"]),
                              "last_heartbeat": max((d["last_heartbeat"] or 0
                                                     for d in devices), default=None)},
                "queue": {"tasks_by_state": by_state,
                          "running": by_state.get("running", 0) + by_state.get("checking", 0),
                          "awaiting_approval": by_state.get("awaiting_approval", 0),
                          "queued_followups": len(queued), "followups": queued},
                "patrol": {"scheduler": self.scheduler.status(),
                           "schedules": schedules,
                           "next_due": min((x["next_run"] for x in schedules
                                            if x.get("enabled")), default=None)},
                "proactive": {"items": proactive}}
    def message_to_task(self, workspace_id, message_id, actor="user"):
        """消息悬停「转任务」:以消息原文建任务。"""
        m = self.hosted.chat_message(workspace_id, int(message_id)) if self.hosted else None
        if not m: raise ValueError("消息不存在")
        t = self.chat(workspace_id, m["content"], actor=actor)
        self.audit(actor, workspace_id, "message_to_task", message_id, f"task={t.id}")
        return t
    def message_to_memory(self, workspace_id, message_id, actor="user"):
        """消息「…」菜单提炼记忆:只进候选,确认后才生效。"""
        m = self.hosted.chat_message(workspace_id, int(message_id)) if self.hosted else None
        if not m: raise ValueError("消息不存在")
        if not self.rt.memory: raise ValueError("记忆未接入")
        cid = self.rt.memory.propose("note", m["content"][:500],
                                     f"chat_message:{message_id}",
                                     workspace_id=workspace_id,
                                     reason="用户从消息提炼为记忆候选")
        if cid is None:
            return {"candidate_id": None, "status": "rejected_duplicate",
                    "note": "相同内容曾被拒绝,不再重复提出"}
        self.audit(actor, workspace_id, "message_to_memory", message_id, f"candidate={cid}")
        return {"candidate_id": cid, "status": "candidate"}

    # ---- 托管: 自我学习 / 周期调度 ----
    def _learn(self, t):
        """任务 done 后提炼记忆候选(候选不自动确认)+学习日志。"""
        if not self.hosted or t.state != "done" or not self.rt.memory: return None
        from .hosted import extract_learning_candidate
        summary = extract_learning_candidate(t, self.results.get(t.id))
        cid = self.rt.memory.propose("learning", summary, f"task:{t.id}",
                                     workspace_id=t.workspace_id,
                                     reason=f"任务「{str(t.goal)[:60]}」完成后提炼")
        if cid is None: return None  # 曾拒绝的相同内容不再重复提出
        self.hosted.log_learning(t.workspace_id, t.id, cid, summary)
        self.publish({"type": "learning_candidate", "task_id": t.id, "candidate_id": cid,
                      "workspace_id": t.workspace_id})
        return cid
    def extract_learning(self, task_id):
        t = self.rt.tasks[task_id]
        cid = self._learn(t)
        if cid is None: raise ValueError("任务未 done 或学习未接入,无法提炼")
        return {"candidate_id": cid, "workspace_id": t.workspace_id}
    def tick_schedules(self, now=None):
        """到期周期任务下发(委托调度子系统 scheduler.py)。"""
        return self.scheduler.tick(now)
    def start_scheduler(self, interval_s=1.0):
        self.scheduler.interval_s = float(interval_s)
        return self.scheduler.start()
    def stop_scheduler(self): self.scheduler.stop()

# 工作台 UI(round12 Muse同款): 最左图标栏(对话/搜索/目标/点子/任务/记忆/应用/空间📂/文件)
# +左简洁空间列表+中气泡对话框底部发送+右状态/预定/文件/动态(无器官格)
# +图标栏底部☰菜单(新建空间/健康检查/设置/外观),设置只留菜单项。
# /ui 静态壳免鉴权(浏览器导航带不了 Bearer 头,壳内无数据);API 仍按 token 鉴权。
# token 存 localStorage 并带到 fetch;EventSource 不能带头,token 模式下 UI 如实提示
# SSE 不可用并回退 3 秒轮询。
UI_HTML = r'''<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>模块化 Agent 工作台</title>
<style>
*{box-sizing:border-box}body{font-family:system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;margin:0;background:#f5f5f7;color:#1c1e21;font-size:14px;height:100vh}
button{cursor:pointer;font:inherit;border:1px solid #d9dce3;background:#fff;border-radius:99px;padding:5px 14px}
button.primary{background:#111;color:#fff;border-color:#111}button.danger{color:#c0392b}
input,select,textarea{font:inherit;padding:7px 10px;border:1px solid #d9dce3;border-radius:10px;background:#fff}
.muted{color:#8a8f98;font-size:12px}.badge{display:inline-block;padding:1px 8px;border-radius:99px;background:#eceef2;font-size:12px}
.badge.awaiting_approval{background:#fde9c8}.badge.done{background:#d3f2dc}.badge.failed{background:#f8d7d7}
#layout{display:grid;grid-template-columns:60px 250px 1fr 290px;height:100vh;gap:0}
/* 最左图标导航栏 */
#rail{background:#fff;border-right:1px solid #e6e7eb;display:flex;flex-direction:column;align-items:center;padding:12px 0;gap:4px}
.railbtn{width:48px;padding:7px 0 5px;border:none;background:none;border-radius:12px;display:flex;flex-direction:column;align-items:center;gap:2px;font-size:11px;color:#555}
.railbtn .ic{font-size:19px;line-height:1}.railbtn:hover{background:#f0f1f5}.railbtn.active{background:#e8effe;color:#111}
#rail .sp{flex:1}
/* 左栏 */
#left{background:#fbfbfc;border-right:1px solid #e6e7eb;padding:14px 12px;display:flex;flex-direction:column;min-height:0}
#search{width:100%;border-radius:99px;background:#f0f1f5;border-color:transparent}
#wsList{flex:1;overflow:auto;margin-top:12px}
.wsitem{padding:9px 10px;border-radius:10px;cursor:pointer;display:flex;align-items:center;gap:6px}
.wsitem:hover{background:#f0f1f5}.wsitem.active{background:#e8effe}
.wsitem .nm{flex:1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.wsitem .ren,.wsitem .delws{border:none;background:none;padding:2px 6px;visibility:hidden;color:inherit}.wsitem:hover .ren,.wsitem:hover .delws{visibility:visible}.wsitem .delws:hover{color:#d92d20}
#newWs{width:100%;margin-top:8px;padding:9px}
.avatar{width:30px;height:30px;border-radius:50%;background:#111;color:#fff;display:flex;align-items:center;justify-content:center;font-size:13px}
/* 底部菜单(新建空间/健康检查/设置/外观) */
#bottomMenu{position:fixed;left:68px;bottom:14px;background:#fff;border-radius:18px;box-shadow:0 8px 32px rgba(0,0,0,.16);padding:8px;width:230px;display:none;z-index:10}
#bottomMenu button{display:flex;gap:10px;align-items:center;width:100%;text-align:left;border:none;background:none;padding:10px 12px;border-radius:10px}
#bottomMenu button:hover{background:#f0f1f5}
#bottomMenu .sep{border-top:1px solid #eee;margin:6px 4px}
#bottomMenu .cap{color:#8a8f98;font-size:12px;padding:6px 12px 2px}
#bottomMenu .chk{width:16px}
body.dark{background:#17181c;color:#e8e9ec}
body.dark #rail,body.dark #left,body.dark .rcard,body.dark #bottomMenu,body.dark #settingsModal{background:#22242a;color:#e8e9ec}
body.dark input,body.dark select,body.dark textarea{background:#2b2e36;color:#e8e9ec;border-color:#3a3e48}
body.dark .railbtn:hover,body.dark .wsitem:hover,body.dark #bottomMenu button:hover,body.dark .cat:hover{background:#2e313a}
body.dark #search{background:#2b2e36}
/* 中栏对话:WorkBuddy 结构(无气泡/耗时下拉/灰字思考工具/代码复制),保持浅色 */
#center{display:flex;flex-direction:column;min-width:0;background:#fbfbfc;color:#1c1e21}
#chatHead{padding:12px 18px 0;display:flex;gap:8px;align-items:center}
/* 右栏验收页签(与空间预览一致):概览/产物/文件/变更,分段胶囊 */
#tabs{display:flex;gap:2px;background:#eceef2;border-radius:99px;padding:3px}
.tabbtn{flex:1;border:none;background:none;padding:6px 4px;border-radius:99px;color:#555;font-size:13px;white-space:nowrap}
.tabbtn.active{background:#fff;color:#111;font-weight:700;box-shadow:0 1px 4px rgba(0,0,0,.10)}
.tabbtn .cnt{color:#8a8f98;font-size:11px;margin-left:3px}
body.dark #tabs{background:#2b2e36}body.dark .tabbtn.active{background:#3a3e48;color:#fff}
.pane{padding:0}.pane>*{width:100%}
#right .pane{overflow:visible;flex:none}
#overviewPane{display:none;flex-direction:column;gap:12px}
#overviewPane.on{display:flex}
.railbtn .ic svg{width:21px;height:21px;display:block}
#permSel{background:#f0f1f5;border-radius:99px;padding:5px 8px;font-size:13px}
/* 令牌引导门:401 时弹出,不再只报红字 */
#tokenGate{position:fixed;inset:0;background:rgba(20,22,28,.45);display:none;
 align-items:center;justify-content:center;z-index:60;padding:16px}
#tokenCard{background:#fff;border-radius:22px;width:min(440px,94vw);padding:26px 26px 20px;
 box-shadow:0 16px 48px rgba(0,0,0,.25)}
#tokenCard h2{margin:0 0 6px;font-size:19px}
#tokenCard p{color:#555;line-height:1.65;margin:0 0 12px;font-size:13.5px}
#tokenCard code{background:#f0f1f5;border-radius:6px;padding:1px 6px;font-size:12.5px}
#gateToken{width:100%;padding:11px 14px;border-radius:12px;margin-bottom:10px}
#gateErr{color:#c0392b;min-height:18px;font-size:13px;margin-bottom:6px}
#gateSave{width:100%;padding:11px;border-radius:99px;font-weight:700}
body.dark #tokenCard{background:#22242a;color:#e8e9ec}body.dark #tokenCard p{color:#aab}
.pane{flex:1;overflow:auto;padding:14px 18px 22px;display:none;flex-direction:column;gap:10px}
.pane.on{display:flex}.pane>*{width:min(860px,100%);margin-left:auto;margin-right:auto}
#chatPane{flex:1;display:none;flex-direction:column;min-height:0}
#chatPane.on{display:flex}
.filters{display:flex;gap:6px;flex-wrap:wrap}
.fchip{border:1px solid #e0e2e8;background:#fff;color:#555;padding:4px 12px}
.fchip.active{background:#111;color:#fff;border-color:#111}
.trow{background:#fff;border-radius:14px;padding:12px 14px;box-shadow:0 1px 3px rgba(0,0,0,.04)}
.trow .top{display:flex;gap:8px;align-items:center}
.trow .goal{flex:1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-weight:600}
.stdot{width:8px;height:8px;border-radius:50%;background:#c7cbd4;flex:none}
.stdot.running{background:#0b7fff}.stdot.awaiting_approval{background:#f0a202}
.stdot.done{background:#34c759}.stdot.failed{background:#e5484d}.stdot.stopped{background:#8a8f98}
body.dark .trow{background:#22242a}body.dark .fchip{background:#2b2e36;color:#e8e9ec}
body.dark .fchip.active{background:#e8e9ec;color:#111}body.dark .tabbtn{color:#aab}
#msg{position:fixed;top:14px;left:50%;transform:translateX(-50%);z-index:99;background:#fff1f0;color:#c0392b;border:1px solid #f0c6c0;border-radius:10px;padding:8px 14px;max-width:90vw;box-shadow:0 6px 24px rgba(0,0,0,.15)}
#msg:empty{display:none}
#chat{flex:1;overflow:auto;padding:14px 18px 22px;display:flex;flex-direction:column;gap:18px}
#chat>*{width:min(860px,100%);margin-left:auto;margin-right:auto}
.bubble{line-height:1.7;word-break:break-word;font-size:15px;background:none}
.bubble.user{align-self:flex-end;width:auto;max-width:min(640px,86%);text-align:left;
 background:#2f6bff;color:#fff;border-radius:20px;padding:10px 16px;white-space:pre-wrap}
.bubble.assistant{align-self:stretch;background:none;color:#1c1e21}
.wbhead{display:flex;gap:10px;align-items:center;margin-bottom:8px}
.wbava{width:28px;height:28px;border-radius:50%;background:#eceef2;color:#333;display:flex;
 align-items:center;justify-content:center;font-size:13px;flex:none}
.wbname{font-weight:700;font-size:15px}
.card{align-self:stretch;background:none;color:#1c1e21}
.card.approval{outline:1px solid #f0c36d;border-radius:14px;padding:12px 14px;background:#fff8e6}
.card h3{margin:0 0 6px;font-size:13px}
.taskblock{align-self:stretch;max-width:100%}
.taskhead{display:flex;gap:8px;align-items:center;color:#8a8f98;font-size:13px}
.taskhead .goal{flex:1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
details.proc{margin-top:2px}
details.proc summary{cursor:pointer;color:#8a8f98;font-size:14px;list-style:none;padding:2px 0}
details.proc summary::-webkit-details-marker{display:none}
details.proc summary:hover{color:#555}
details.proc .chev{display:inline-block;transition:transform .15s;font-size:11px;margin-left:5px}
details.proc[open] .chev{transform:rotate(180deg)}
.proclog{max-height:220px;overflow:auto;margin:8px 0 2px;font-size:14px;color:#8a8f98;line-height:1.75}
.proclog .think{color:#8a8f98;margin:4px 0}
.proclog .tool{color:#9aa0aa}
.proclog .latest{color:#555}
.resultline{margin-top:10px;line-height:1.7;font-size:15px;color:#1c1e21}
.artchip{display:inline-flex;gap:6px;align-items:center;background:#e8effe;color:#1c1e21;
 border:1px solid transparent;border-radius:99px;padding:5px 12px;margin:8px 6px 0 0;cursor:pointer}
.artchip:hover{background:#dbe7ff}
/* Muse 文件预览卡:内嵌文档摘录+图标/文件名/类型,点击右侧预览 */
.filecard{max-width:560px;background:#f0f1f5;border-radius:20px;padding:10px;margin-top:12px;cursor:pointer}
.filecard:hover{background:#e9ebf0}
.filecard-doc{background:#fff;border-radius:14px;padding:14px 16px;max-height:150px;overflow:hidden;
 position:relative;font-size:13px;line-height:1.55;color:#333}
.filecard-doc:after{content:"";position:absolute;left:0;right:0;bottom:0;height:44px;
 background:linear-gradient(transparent,#fff)}
.filecard-doc .md p{margin:0 0 6px}.filecard-doc .md h3{margin:0 0 8px;font-size:15px}
.filecard-doc img{width:100%;height:150px;object-fit:cover;display:block;border-radius:8px}
.md table,.pvtable{border-collapse:collapse;width:100%;margin:8px 0;font-size:13px}
.md th,.md td,.pvtable th,.pvtable td{border:1px solid #e6e7eb;padding:6px 8px;text-align:left}
.md th,.pvtable th{background:#f7f7f9;font-weight:600}
#previewBody img{width:100%;height:auto;max-height:62vh;object-fit:contain;display:block}
#previewBody iframe{width:100%;height:62vh;border:1px solid #e6e7eb;border-radius:10px;background:#fff}
.filecard-meta{display:flex;gap:12px;align-items:center;padding:10px 6px 2px}
.fileicon{width:38px;height:46px;flex:none;background:#fff;border:1px solid #e0e2e8;border-radius:8px;
 display:flex;align-items:flex-end;justify-content:center;padding-bottom:6px;font-size:11px;
 font-weight:700;color:#8a8f98;letter-spacing:.5px}
.filecard-name{font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:300px}
/* 任务卡 … 菜单:重试/复制/下载/提炼学习/追加要求收起 */
.tasktop{display:flex;align-items:flex-start;gap:8px}
.tasktop details.proc{flex:1}
.menubtn{border:none;background:none;color:#8a8f98;font-size:18px;line-height:1;padding:2px 8px;border-radius:8px}
.menubtn:hover{background:#f0f1f5;color:#111}
.taskmenu{position:absolute;right:0;top:30px;background:#fff;border-radius:14px;z-index:6;
 box-shadow:0 8px 32px rgba(0,0,0,.16);padding:6px;width:180px;display:none}
.taskmenu button{display:block;width:100%;text-align:left;border:none;background:none;
 padding:9px 12px;border-radius:9px;color:#1c1e21}
.taskmenu button:hover{background:#f0f1f5}
.taskwrap{position:relative}
body.dark .filecard{background:#2b2e36}body.dark .filecard-doc{background:#22242a;color:#e8e9ec}
body.dark .filecard-doc:after{background:linear-gradient(transparent,#22242a)}
body.dark .taskmenu{background:#22242a}body.dark .taskmenu button{color:#e8e9ec}
/* Markdown 正文+代码块(语言头+复制),浅色 */
.md p{margin:0 0 10px}.md h3{margin:14px 0 8px;font-size:16px}
.md ul{margin:0 0 10px;padding-left:22px}.md li{margin:3px 0}
.md code.ic{background:#f0f1f5;border-radius:6px;padding:1px 7px;font-size:13px;
 font-family:ui-monospace,Menlo,Consolas,monospace}
.codeblock{background:#f7f7f9;border:1px solid #e6e7eb;border-radius:14px;margin:10px 0;overflow:hidden}
.codehead{display:flex;align-items:center;padding:8px 14px;color:#555;font-size:13px;
 font-family:ui-monospace,Menlo,Consolas,monospace}
.codehead .lang{flex:1}
.copybtn{border:none;background:none;color:#8a8f98;padding:2px 6px;border-radius:6px;font-size:13px}
.copybtn:hover{background:#eceef2;color:#111}
.codeblock pre{margin:0;padding:4px 16px 14px;overflow:auto;color:#24292f;font-size:13.5px;
 line-height:1.65;font-family:ui-monospace,Menlo,Consolas,monospace;white-space:pre}
#previewPane{display:none}
#previewBody{max-height:62vh;overflow:auto;line-height:1.65;word-break:break-word}
#previewBody pre{white-space:pre-wrap;background:#f7f7f9;border-radius:10px;padding:10px}
#previewBody img{max-width:100%;border-radius:10px}
body.dark #previewBody pre{background:#2b2e36}
#empty{margin:auto;text-align:center;color:#8a8f98}
#composer{padding:10px 18px 16px;position:relative}
#plusMenu{position:absolute;left:18px;bottom:92px;background:#fff;color:#1c1e21;border-radius:18px;box-shadow:0 8px 32px rgba(0,0,0,.16);padding:8px;width:250px;display:none;z-index:8}
#plusMenu button{display:flex;gap:10px;width:100%;text-align:left;border:none;background:none;color:#1c1e21;padding:10px 12px;border-radius:10px}
#plusMenu button:hover{background:#f0f1f5}#plusMenu .ph{color:#8a8f98}
#composerBar{display:flex;align-items:center;gap:8px}
#permSel{border:none;background:none;color:#c0392b}
#modelSel{border:none;background:#f0f1f5;color:#1c1e21;border-radius:99px;max-width:190px}
#sendBtn{width:40px;height:40px;border-radius:50%;padding:0;font-size:18px}
#sendBtn:disabled{opacity:.45}
#voiceBtn{border:none;background:none;font-size:18px;color:#555}
#composerBox{background:#fff;border:1px solid #e6e7eb;border-radius:26px;padding:10px 12px;
 box-shadow:0 2px 12px rgba(0,0,0,.07);width:min(860px,100%);margin:0 auto}
#goal{width:100%;background:none;color:#1c1e21}
#goal::placeholder{color:#8a8f98}
#goal{flex:1;border:none;outline:none;font-size:15px;font-family:inherit;resize:none;
 max-height:160px;overflow-y:auto;line-height:1.5;padding:4px 2px}
#composerBox.dragover{border-color:#0b7fff;box-shadow:0 0 0 3px rgba(11,127,255,.25)}
#dropHint{display:none;text-align:center;color:#0b7fff;font-size:13px;padding:6px}
#composerBox.dragover #dropHint{display:block}
#toBottom{position:absolute;right:28px;top:-46px;width:36px;height:36px;border-radius:50%;
 border:1px solid #e6e7eb;background:#fff;box-shadow:0 2px 10px rgba(0,0,0,.12);display:none;z-index:7}
#keysModal{position:fixed;inset:0;background:rgba(0,0,0,.35);display:none;align-items:center;justify-content:center;z-index:12}
#keysCard{background:#fff;color:#1c1e21;border-radius:20px;padding:22px 26px;width:min(420px,92vw);line-height:2}
body.dark #keysCard{background:#22242a;color:#e8e9ec}body.dark #toBottom{background:#22242a;color:#e8e9ec;border-color:#3a3e48}
#attachBtn{border:none;background:none;color:#555;font-size:19px;padding:4px 8px}
#chips{width:min(860px,100%);margin:0 auto}
.chip{display:inline-flex;gap:6px;align-items:center;background:#e8effe;color:#1c1e21;border-radius:99px;padding:3px 10px;margin:0 6px 6px 0;font-size:12px}
.chip button{color:#555}
/* 外观切深色时中栏跟随(默认浅色) */
body.dark #center{background:#17181c;color:#e8e9ec}
body.dark .bubble,body.dark .bubble.assistant,body.dark .card,
body.dark .resultline{color:#e8e9ec;background:none}
body.dark #composerBox{background:#22242a;border-color:#3a3e48}
body.dark #goal{color:#e8e9ec}body.dark #modelSel{background:#2b2e36;color:#e8e9ec}
body.dark .codeblock{background:#22242a;border-color:#3a3e48}
body.dark .codeblock pre{color:#e8e9ec}body.dark .md code.ic{background:#2b2e36}
body.dark #plusMenu{background:#22242a;color:#e8e9ec}
body.dark #plusMenu button{color:#e8e9ec}body.dark #plusMenu button:hover{background:#2e313a}
/* 右栏 */
#right{padding:14px;overflow:auto;display:flex;flex-direction:column;gap:12px}
.rcard{background:#fff;border-radius:18px;padding:14px;box-shadow:0 1px 3px rgba(0,0,0,.04)}
.rcard h3{margin:0 0 8px;font-size:14px}
.dot{width:8px;height:8px;border-radius:50%;background:#34c759;display:inline-block}
.fileRow,.dynRow{padding:6px 0;border-bottom:1px solid #f2f3f6;display:flex;gap:6px;align-items:center}
.fileRow .nm{flex:1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
/* 设置弹窗 */
#overlay{position:fixed;inset:0;background:rgba(0,0,0,.35);display:none;align-items:center;justify-content:center;z-index:9}
#settingsModal{background:#fff;border-radius:22px;width:min(920px,94vw);height:min(640px,92vh);display:grid;grid-template-columns:220px 1fr;overflow:hidden}
#catNav{border-right:1px solid #e6e7eb;padding:18px 12px;overflow:auto}
#catNav h2{margin:0 8px 14px;font-size:19px}
.cat{display:flex;gap:9px;align-items:center;width:100%;text-align:left;border:none;background:none;padding:9px 10px;border-radius:10px}
.cat:hover{background:#f0f1f5}.cat.active{background:#e8effe;outline:1.5px solid #0b7fff}
#catBody{padding:20px 24px;overflow:auto;position:relative}
#closeSettings{position:absolute;top:14px;right:16px;border:none;background:#f0f1f5;width:32px;height:32px}
.setRow{background:#f7f7f9;border-radius:14px;padding:13px 15px;margin-bottom:10px}
table{width:100%;border-collapse:collapse}td{padding:6px 4px;border-bottom:1px solid #f0f1f4}

/* 侧栏独立滚动:左/右/图标栏各自滚动,不带动中栏 */
body{overflow:hidden}#rail{overflow-y:auto;min-height:0}
#left{min-height:0;overflow:hidden}#wsList{overflow-y:auto;min-height:0}
#right{min-height:0;overflow-y:auto}#center{min-height:0}
/* 消息悬停小图标:转任务/复制/…;只在气泡下方显一条(上方旧位置已去,
   否则相邻消息上下各一条看着像两个;宽度 max-content 不被窄气泡挤折行) */
.msgwrap{position:relative}
.msgtools{position:absolute;top:calc(100% + 2px);right:0;width:max-content;white-space:nowrap;
 display:flex;gap:2px;opacity:0;pointer-events:none;
 transition:opacity .12s;background:#fff;border:1px solid #e6e7eb;border-radius:99px;padding:2px;z-index:5;
 box-shadow:0 2px 10px rgba(0,0,0,.08)}
.msgwrap:hover .msgtools{opacity:1;pointer-events:auto}
#chat>.bubble.assistant .msgtools,#chat>.bubble.assistant .msgmenu{right:auto;left:0}
.msgtools button{border:none;background:none;padding:3px 8px;border-radius:99px;font-size:12px;color:#555;white-space:nowrap}
.msgtools button:hover{background:#f0f1f5;color:#111}
.msgmenu{position:absolute;top:calc(100% + 34px);right:0;background:#fff;border-radius:14px;z-index:6;
 box-shadow:0 8px 32px rgba(0,0,0,.16);padding:6px;width:190px;display:none}
.msgmenu button{display:block;width:100%;text-align:left;border:none;background:none;
 padding:9px 12px;border-radius:9px;color:#1c1e21}
.msgmenu button:hover{background:#f0f1f5}
body.dark .msgtools,body.dark .msgmenu{background:#22242a}
body.dark .msgtools button,body.dark .msgmenu button{color:#e8e9ec}
/* 图片单击放大/再点恢复 */
#previewBody img,.filecard-doc img{cursor:zoom-in}
#lightbox{position:fixed;inset:0;background:rgba(10,10,12,.88);display:none;z-index:50;
 align-items:center;justify-content:center;cursor:zoom-out}
#lightbox img{max-width:94vw;max-height:94vh;object-fit:contain;border-radius:8px}
#lightbox .hint{position:fixed;bottom:18px;left:0;right:0;text-align:center;color:#ccc;font-size:13px}
/* 侧边栏大头像多状态 */
.bigavatar{width:56px;height:56px;border-radius:50%;background:#111;color:#fff;flex:none;
 display:flex;align-items:center;justify-content:center;font-size:22px;position:relative}
.bigavatar.thinking{animation:avpulse 1.2s ease-in-out infinite;background:#5b5bd6}
.bigavatar.running{background:#0b7fff;box-shadow:0 0 0 4px rgba(11,127,255,.18)}
.bigavatar.awaiting{background:#f0a202}
.bigavatar.failed{background:#e5484d}
.bigavatar.done{background:#34c759}
@keyframes avpulse{0%,100%{transform:scale(1)}50%{transform:scale(1.07)}}
/* 执行动效:脉冲扩散/转圈/新步淡入上滑;终态静止,尊重减少动效偏好 */
@keyframes pulseRing{0%{box-shadow:0 0 0 0 rgba(11,127,255,.45)}70%{box-shadow:0 0 0 7px rgba(11,127,255,0)}100%{box-shadow:0 0 0 0 rgba(11,127,255,0)}}
@keyframes spinRing{to{transform:rotate(360deg)}}
@keyframes stepIn{from{opacity:0;transform:translateY(6px)}to{opacity:1;transform:none}}
@keyframes liveBlink{0%,100%{opacity:1}50%{opacity:.45}}
.stdot.running,.stdot.planning,.stdot.created,.stdot.checking{animation:pulseRing 1.4s ease-out infinite}
.runbadge .pulse{animation:pulseRing 1.4s ease-out infinite}
/* 入场动画只给新出现的步(.fresh):旧版每步都带动画,轮询重绘时左栏整列重播闪动 */
.stepitem.fresh,.liveRow.fresh{animation:stepIn .35s ease both}
.stepitem.now .sic{display:inline-block;animation:spinRing 1s linear infinite}
.taskblock{animation:stepIn .3s ease both}
.thinkcard{animation:stepIn .3s ease both}
.thinkcard .bigavatar.running{animation:pulseRing 1.4s ease-out infinite}
.liveTag{animation:liveBlink 1.6s ease-in-out infinite}
.museRow .ico.live .pulse{animation:pulseRing 1.4s ease-out infinite}
@media (prefers-reduced-motion:reduce){.stdot,.runbadge .pulse,.stepitem,.liveRow,.taskblock,.thinkcard,.liveTag,.stepitem.now .sic{animation:none!important}}
/* 思考头像状态卡 */
#thinkingCard{display:none;width:min(860px,100%);margin:10px auto 0}
.thinkcard{display:flex;gap:12px;align-items:center;background:#fff;border:1px solid #e6e7eb;
 border-radius:18px;padding:12px 16px;box-shadow:0 2px 12px rgba(0,0,0,.05)}
body.dark .thinkcard{background:#22242a}
/* 上下文用量圆环(悬停看%) */
#ctxRing{position:relative;width:34px;height:34px;border:none;background:none;padding:0;flex:none}
#ctxRing svg{transform:rotate(-90deg)}
#ctxRing .ringbg{stroke:#e6e7eb}#ctxRing .ringfg{stroke:#0b7fff;transition:stroke-dashoffset .3s}
#ctxRing.warn .ringfg{stroke:#f0a202}#ctxRing.hot .ringfg{stroke:#e5484d}
#ctxRing .pct{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;
 font-size:9px;color:#555}
/* 子代理并行卡片汇总(插话走主对话框,无单独追问框) */
.subcards{display:grid;grid-template-columns:repeat(auto-fill,minmax(180px,1fr));gap:8px;margin-top:10px}
.subcard{background:#f7f7f9;border:1px solid #e6e7eb;border-radius:14px;padding:10px 12px}
body.dark .subcard{background:#2b2e36}
.engineRow{display:flex;gap:6px;align-items:baseline;padding:5px 0;border-bottom:1px solid #f2f3f6}
.engineRow .k{flex:none;color:#8a8f98;font-size:12px;width:64px}
@media(max-width:1000px){#layout{grid-template-columns:56px 1fr}#left,#right{display:none}}

/* 空间版样式对齐(2026-12-27 规格量取):窄栏56+左252+中1fr+右320,max-w1440 */
#layout{grid-template-columns:56px 252px minmax(0,1fr) 320px;max-width:1440px;margin:0 auto}
#rail{background:transparent;border-right:1px solid rgba(229,231,235,.7);padding-top:8px}
.railbtn{width:40px;height:40px;border-radius:50%;padding:0;justify-content:center;font-size:0}
.railbtn .ic svg{width:21px;height:21px}
.railbtn:hover{background:rgba(255,255,255,.7)}.railbtn.active{background:#fff;box-shadow:0 1px 3px rgba(0,0,0,.08)}
#left{background:transparent;border-right:none;padding:12px}
.wsitem{border-radius:16px;padding:10px 12px;gap:10px;font-size:14px}
.wsitem:hover{background:rgba(255,255,255,.7)}.wsitem.active{background:#fff;box-shadow:0 1px 3px rgba(0,0,0,.05);font-weight:500}
#search{background:#fff;box-shadow:0 1px 3px rgba(0,0,0,.04);padding:8px 12px}
#center{background:#fff;border-radius:28px;margin:12px 0;box-shadow:0 1px 3px rgba(0,0,0,.04);overflow:hidden}
#chat{gap:12px;padding:8px 16px 16px}
#chat>*{width:100%}
.bubble{font-size:14px;line-height:1.625}
.bubble.user{max-width:85%;background:#0b7fff;border-radius:20px;border-bottom-right-radius:6px;padding:10px 14px}
.bubble.assistant{max-width:85%;background:#f2f2f5;border-radius:20px;border-bottom-left-radius:6px;padding:10px 14px;align-self:flex-start}
.taskblock,.card{max-width:96%}
.filecard{width:min(420px,92%);max-width:420px;background:#fff;border:1px solid rgba(229,231,235,.8);border-radius:20px;padding:16px;box-shadow:0 1px 3px rgba(0,0,0,.04)}
.filecard.imgcard{padding:0;overflow:hidden}
.imgwrap{position:relative}
.filecard-doc.imgdoc{max-height:none;padding:0;border-radius:0}
.filecard-doc.imgdoc:after{display:none}
.filecard-doc.imgdoc img{width:100%;height:auto;max-height:420px;object-fit:contain;border-radius:0}
#composerBox{border-radius:26px;border-color:rgba(229,231,235,.8);box-shadow:0 2px 12px rgba(0,0,0,.05);width:100%}
#sendBtn{width:36px;height:36px;background:#1c1c1e;color:#fff;border-color:#1c1c1e}
#right{padding:12px 16px 16px 12px;gap:12px}
.rcard{border-radius:28px;padding:20px;box-shadow:0 1px 3px rgba(0,0,0,.04)}
.bigavatar{width:80px;height:80px;background:linear-gradient(135deg,#7dd3fc,#a5b4fc,#f0abfc);box-shadow:0 4px 16px rgba(124,108,240,.25);font-size:28px}
#tabs{background:#f2f2f5;padding:4px}
.tabbtn{padding:6px 8px;font-size:13px}
body.dark #center{background:#1f2937}body.dark .bubble.assistant{background:#111827}
body.dark .wsitem.active{background:#1f2937}body.dark .railbtn.active{background:#1f2937}
@media(max-width:1000px){#layout{grid-template-columns:56px 1fr}#center{margin:8px}}
#leftPanel h2{font-size:15px;margin:2px 2px 10px}#leftPanel .setRow{background:#fff;border-radius:20px;padding:12px;margin-bottom:8px;box-shadow:0 1px 3px rgba(0,0,0,.04)}

/* 空间前端对齐层 2026-12-27:令牌/控件/设置/供应商(规格见空间巡检) */
:root{--bg:#f5f5f7;--surface:#fff;--text:#1c1c1e;--dim:#8a8a93;--border:#e8e8ec;--accent:#0b7fff}
body{background:var(--bg);color:var(--text)}
input,select,textarea{border:1px solid transparent;background:#f2f2f5;border-radius:12px;padding:8px 12px;font-size:14px}
input:focus,select:focus,textarea:focus{background:#fff;border-color:#d1d5db;outline:none}
select{border-radius:99px;padding:6px 10px}
button{border:none;background:#f2f2f5;color:#4b5563;border-radius:99px;padding:6px 12px;font-size:12px}
button:hover{background:#e8e8ec}button.primary{background:#1c1c1e;color:#fff;padding:8px 16px;font-size:14px;font-weight:500}
button.primary:hover{background:#000}button.danger{color:#c81e1e;background:#fdecec}
.badge{padding:2px 8px;font-size:12px;background:#e5e7eb;color:#374151}
.badge.done{background:#d3f2dc;color:#166534}.badge.failed{background:#f8d7d7;color:#991b1b}
.badge.awaiting_approval{background:#fde9c8;color:#92400e}
#settingsModal{width:min(1024px,96vw);height:88dvh;border-radius:28px;grid-template-columns:208px 1fr;box-shadow:0 24px 64px rgba(0,0,0,.25)}
#overlay{background:rgba(0,0,0,.4)}
#catNav{padding:16px 12px;border-right:1px solid #f3f4f6}
#catNav h2{font-size:18px;margin:0 8px 12px}
.cat{border-radius:16px;padding:8px 12px;font-size:14px;color:#6b7280;background:none}
.cat:hover{background:#f9fafb}.cat.active{background:#f2f2f5;color:#111;font-weight:500;outline:1px solid var(--accent)}
#catBody{padding:16px 24px 24px}
#catContent h2{font-size:18px;margin:0 0 12px}
.setRow{background:#f7f7f9;border-radius:24px;padding:16px;margin-bottom:12px}
.setRow .inner,.provcard{background:#fff;border-radius:16px;padding:10px 12px;margin-top:8px}
.provcard .mono{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px;color:#6b7280;word-break:break-all}
.kindbadge-inference{background:#d6e6fd;color:#1e40af}.kindbadge-image{background:#e9e4fd;color:#5b21b6}
.okbadge{background:#d3f2dc;color:#166534}.badbadge{background:#f8d7d7;color:#991b1b}
.seg{display:inline-flex;background:#f2f2f5;border-radius:99px;padding:2px;gap:2px}
.seg button{background:none;padding:6px 16px;font-size:12px;color:#6b7280}
.seg button.on{background:#1f2937;color:#fff}
.flabel{display:block;font-size:12px;color:#6b7280;margin-top:10px}
.flabel input,.flabel textarea{width:100%;margin-top:4px}
.mono{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px}
#closeSettings{background:#f2f2f5;border-radius:50%}
#goal{background:none;border:none}
#permSel{background:none;color:#6b7280;font-size:13px}
#permSel.full{color:#e5484d}
.statgrid{display:grid;grid-template-columns:repeat(4,1fr);gap:8px}
.statcell{background:#f7f7f9;border-radius:16px;padding:12px 4px;text-align:center;cursor:pointer;border:none}
.statcell b{display:block;font-size:18px;color:#111}.statcell span{font-size:11px;color:#8a8a93}
body.dark input,body.dark select,body.dark textarea{background:#111827}
body.dark .setRow{background:#111827}body.dark .provcard{background:#1f2937}

#chat>.bubble{width:auto}#chat>.bubble.user{align-self:flex-end;margin-left:auto}
#chat>.bubble.assistant{align-self:flex-start;margin-right:auto}
.avatarcard{text-align:center}
.avatarcard .bigavatar{margin:0 auto}
.avatarcard #tabs{margin-top:16px}
#leftHead{font-size:15px;font-weight:600;padding:2px 4px 8px;display:flex;align-items:center}
#leftHead button{margin-left:auto}

/* Muse式任务过程面板:进行中徽章/步骤时间线/子智能体/右侧详情 */
.runbadge{display:inline-flex;align-items:center;gap:6px;padding:3px 12px;border-radius:8px;
 background:#111;color:#fff;font-size:12.5px;font-weight:600}
.runbadge .pulse{width:7px;height:7px;border-radius:50%;background:#fff;animation:avpulse 1.1s ease-in-out infinite}
.runbadge.done{background:#d3f2dc;color:#166534}.runbadge.done .pulse{background:#34c759;animation:none}
.runbadge.failed{background:#f8d7d7;color:#991b1b}.runbadge.failed .pulse{background:#e5484d;animation:none}
.runbadge.awaiting_approval{background:#fde9c8;color:#92400e}.runbadge.awaiting_approval .pulse{background:#f0a202}
.runbadge.stopped{background:#e5e7eb;color:#374151}.runbadge.stopped .pulse{background:#8a8f98;animation:none}
.timeline{position:relative;margin:10px 0 4px 8px;padding-left:20px;border-left:2px solid #e8e8ec;
 display:flex;flex-direction:column;gap:12px;max-height:320px;overflow:auto}
.tlitem{position:relative;font-size:13px;line-height:1.55}
.tlitem:before{content:"";position:absolute;left:-27px;top:4px;width:10px;height:10px;border-radius:50%;
 background:#c7cbd4;border:2px solid #fff;box-shadow:0 0 0 1px #e8e8ec}
.tlitem.ok:before{background:#34c759}.tlitem.bad:before{background:#e5484d}
.tlitem.now:before{background:#0b7fff;animation:avpulse 1.1s ease-in-out infinite}
.tlitem .tltime{color:#8a8f98;font-size:11px;margin-left:6px}
.tlitem .tldetail{color:#6b7280;font-size:12px;word-break:break-word}
.sublist{display:flex;flex-direction:column;gap:6px;margin-top:8px}
.subrow{display:flex;gap:10px;align-items:center;background:#f7f7f9;border-radius:16px;
 padding:9px 12px;cursor:pointer;border:none;text-align:left;width:100%}
.subrow:hover{background:#eef2ff}
.subrow .subava{width:32px;height:32px;border-radius:50%;flex:none;color:#fff;font-size:13px;
 background:linear-gradient(135deg,#7dd3fc,#a5b4fc,#f0abfc);display:flex;align-items:center;justify-content:center}
/* Muse式任务详情窗口(图二):左简洁步骤标题/右叙述详情,无步号无绝对路径无时间 */
#taskModalOverlay{position:fixed;inset:0;background:rgba(0,0,0,.35);display:none;
 align-items:center;justify-content:center;z-index:12;padding:20px}
#taskModal{background:#fff;border-radius:28px;width:min(1180px,97vw);height:min(820px,94dvh);
 display:flex;flex-direction:column;overflow:hidden;box-shadow:0 24px 64px rgba(0,0,0,.24)}
#taskModalHead{padding:24px 32px 18px;border-bottom:1px solid #eeeef1}
#taskModalHead .goal{font-size:22px;font-weight:700;line-height:1.35;margin-top:10px;word-break:break-word}
#taskModalBody{flex:1;display:grid;grid-template-columns:360px minmax(0,1fr);min-height:0}
#taskSteps{background:#f7f7f8;border-right:1px solid #eeeef1;overflow:auto;padding:18px 14px;
 scrollbar-width:thin;scrollbar-color:transparent transparent}
#taskSteps:hover{scrollbar-color:#c9ccd4 transparent}
#taskSteps::-webkit-scrollbar{width:6px}
#taskSteps::-webkit-scrollbar-thumb{background:transparent;border-radius:99px}
#taskSteps:hover::-webkit-scrollbar-thumb{background:#c9ccd4}
.stepitem{position:relative;display:flex;gap:10px;align-items:flex-start;width:100%;text-align:left;border:none;
 background:none;padding:10px 12px;border-radius:12px;cursor:pointer;font-size:14px;line-height:1.5;color:#26262a}
.stepitem:hover{background:#efeff2}.stepitem.sel{background:#e8e8ec;font-weight:500}
.stepitem .sic{flex:none;width:18px;height:18px;display:flex;align-items:center;justify-content:center;
 font-size:13px;color:#6b7280;margin-top:1px}
.stepitem.bad .sic{color:#e5484d}
.stepitem.now .sic{color:#111;animation:avpulse 1.1s ease-in-out infinite}
.stepitem .stitle{min-width:0;word-break:break-word}
#taskSteps .subhead{font-size:12px;color:#8a8f98;margin:16px 10px 6px}
#taskSummary{overflow:auto;padding:28px 36px;min-width:0;font-size:15px;line-height:1.75;
 scrollbar-width:thin;scrollbar-color:transparent transparent}
#taskSummary:hover{scrollbar-color:#c9ccd4 transparent}
#taskSummary::-webkit-scrollbar{width:6px}
#taskSummary::-webkit-scrollbar-thumb{background:transparent;border-radius:99px}
#taskSummary:hover::-webkit-scrollbar-thumb{background:#c9ccd4}
#taskSummary h3{margin:0 0 14px;font-size:20px;line-height:1.4}
.stepNarr p{margin:0 0 14px}
.stepNarr code{background:#f0f0f3;border-radius:6px;padding:1px 7px;
 font-family:ui-monospace,Menlo,Consolas,monospace;font-size:13.5px;overflow-wrap:anywhere}
.stepNarr .resHead{margin:18px 0 8px}
.stepNarr ul.stepLines{margin:6px 0 14px;padding-left:22px}
.stepNarr ul.stepLines li{margin:5px 0;overflow-wrap:anywhere}
.stepNarr details{margin-top:16px}
.stepNarr details summary{cursor:pointer;color:#8a8f98;font-size:13px}
.liveRow{display:flex;gap:10px;align-items:flex-start;width:100%;text-align:left;border:none;background:none;
 padding:9px 10px;border-radius:12px;cursor:pointer;font-size:14px;line-height:1.55;color:#26262a}
.liveRow:hover{background:#f4f4f7}
.liveRow .sic{flex:none;width:18px;text-align:center;color:#6b7280}
.liveRow .lsub{color:#8a8f98;font-size:13px}
body.dark #taskModal{background:#22242a;color:#e8e9ec}
body.dark #taskSteps{background:#1b1d22;border-color:#33363f}
body.dark .stepitem,body.dark .liveRow{color:#e8e9ec}
body.dark .stepitem:hover,body.dark .liveRow:hover{background:#2b2e36}
body.dark .stepitem.sel{background:#33363f}
body.dark .stepNarr code{background:#2c313d;color:#e6edf3}
body.dark .runbadge{background:#e8e9ec;color:#111}
body.dark .runbadge .pulse{background:#111}
@media(max-width:760px){#taskModalBody{grid-template-columns:1fr}
 #taskSteps{max-height:38%;border-right:none;border-bottom:1px solid #eeeef1}
 #taskSummary{padding:20px}}
.metagrid{display:grid;grid-template-columns:1fr 1fr;gap:6px 12px;margin-top:10px;font-size:12px}
.metagrid .k{color:#8a8f98}
body.dark .timeline{border-color:#374151}body.dark .subrow{background:#111827}

/* Muse式对话布局 2026-12-27:760居中列/用户浅蓝贴合气泡/助手无气泡/间距 */
#chat{padding:28px max(24px,calc((100% - 760px)/2)) 32px;gap:26px}
#chat>*{width:100%;margin:0;flex:none}
#chat>.bubble{width:fit-content}
#chat>.bubble.user{align-self:flex-end;margin-left:auto;margin-right:0;max-width:min(75%,560px);
 background:#d9eafd;color:#111827;border-radius:20px;padding:10px 16px;
 font-size:15px;line-height:1.55;white-space:pre-wrap;word-break:break-word}
#chat>.bubble.assistant{align-self:stretch;width:100%;max-width:100%;margin:0;
 background:none;color:#1c1c1e;border-radius:0;padding:0;font-size:15px;line-height:1.7}
#chat>.bubble.assistant .md p{margin:0 0 12px}
#chat>.bubble.assistant .md p:last-child{margin-bottom:0}
#chat>.taskblock,#chat>.card{width:100%;max-width:100%}
#composer{padding:12px max(24px,calc((100% - 760px)/2)) 20px}
#chatHead{padding:16px max(24px,calc((100% - 760px)/2)) 4px}
#thinkingCard{width:auto;margin:0 max(24px,calc((100% - 760px)/2))}
body.dark #chat>.bubble.user{background:#1d4ed8;color:#fff}
body.dark #chat>.bubble.assistant{background:none;color:#e8e9ec}
@media(max-width:700px){#chat{padding:20px 16px 24px;gap:20px}
 #chat>.bubble.user{max-width:88%}#composer{padding:10px 16px 16px}
 #chatHead{padding:14px 16px 4px}}

/* 响应式全宽适配 2026-12-27:去1440上限两边空白,右栏不截断 */
html,body{width:100%;overflow-x:hidden}
#layout{width:100vw;max-width:none;margin:0}
#rail,#left,#center,#right{min-width:0}
#right{overflow-x:hidden}
#right .rcard,#right .pane>*{min-width:0;max-width:100%;overflow-wrap:anywhere}
#right .pane>*{width:100%}
#tabs{max-width:100%}.tabbtn{min-width:0;overflow:hidden;text-overflow:ellipsis}
.statgrid{grid-template-columns:repeat(4,minmax(0,1fr))}
@media(min-width:1800px){#layout{grid-template-columns:60px 288px minmax(0,1fr) 368px}
 #chat{padding-left:max(32px,calc((100% - 880px)/2));padding-right:max(32px,calc((100% - 880px)/2))}
 #composer,#chatHead{padding-left:max(32px,calc((100% - 880px)/2));padding-right:max(32px,calc((100% - 880px)/2))}}
@media(max-width:1280px){#layout{grid-template-columns:56px 224px minmax(0,1fr) 288px}}
@media(max-width:1100px){#layout{grid-template-columns:56px 200px minmax(0,1fr) 264px}
 #right{padding:10px}.rcard{padding:16px}}
@media(max-width:1000px){#layout{grid-template-columns:56px minmax(0,1fr)}#left,#right{display:none}}
/* Muse 页面对齐 2026-12-27:左主聊天/旁聊,右头像已连接/预定任务/今天 */
#left{background:#f4f4f6;padding:16px 14px}
#searchRow{display:flex;align-items:center;gap:6px}
#searchRow #search{flex:1;background:#fff;border:1px solid #e3e4e8;border-radius:99px;padding:8px 14px 8px 32px}
#searchRow .searchIco{position:absolute;margin-left:12px;color:#8a8f98}
#leftMore{border:none;background:none;font-size:18px;color:#555;padding:2px 6px}
#mainChatRow{margin-top:18px}
.mainChat{padding:10px 12px;border-radius:12px;cursor:pointer;font-size:15px}
.mainChat:hover{background:#ececf0}.mainChat.active{background:#e9e9ee;font-weight:600}
#sideHead{display:flex;align-items:center;margin:20px 4px 6px;color:#555;font-size:14px}
#sideHead span{flex:1}
#sideHead #newWs{width:auto;margin:0;border:none;background:none;font-size:18px;padding:2px 8px;color:#333}
#wsList{margin-top:0}
.wsitem{padding:9px 12px;border-radius:10px;font-size:14.5px;color:#333}
.wsitem.active{background:#e9e9ee;font-weight:600}
#right{background:#f4f4f6}
#right .rcard{background:transparent;box-shadow:none;border:none;border-radius:0;padding:18px 6px}
#right .avatarcard{text-align:center;padding-top:26px}
#right .bigavatar{width:104px;height:104px;font-size:36px}
.connState{margin-top:6px;font-size:14px;color:#333;display:flex;gap:6px;align-items:center;justify-content:center}
.connDot{width:9px;height:9px;border-radius:50%;background:#22c55e;display:inline-block}
#right #tabs{background:#ececf0;margin-top:20px;padding:4px}
.secHead{display:flex;align-items:center}
.secHead h3{flex:1;font-size:16px;margin:0 0 10px}
.secHead .chev{color:#555}
.museRow{display:flex;gap:12px;padding:10px 2px;align-items:flex-start}
button.museRow{width:100%;border:none;background:none;text-align:left;cursor:pointer;border-radius:12px;font:inherit}
button.museRow:hover{background:rgba(0,0,0,.045)}
body.dark button.museRow:hover{background:rgba(255,255,255,.06)}
.museRow .ico.live{background:#e3efff;color:#0b7fff}
.museRow .ico.live .pulse{width:9px;height:9px;border-radius:50%;background:#0b7fff;animation:avpulse 1s ease-in-out infinite}
.liveTag{color:#0b7fff;font-weight:600}
.museRow .ico{width:36px;height:36px;border-radius:50%;background:#e9e9ee;display:flex;align-items:center;justify-content:center;flex:none;color:#555}
.museRow .tt{flex:1;min-width:0}
.museRow .t1{font-size:14.5px;color:#222;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.museRow .t2{font-size:13px;color:#8a8f98;margin-top:2px;overflow-wrap:anywhere}
.museRow .tm{font-size:12.5px;color:#8a8f98;flex:none}
.secLink{display:block;margin:12px auto 0;border:none;background:none;color:#333;font-size:14px}
body.dark #left,body.dark #right{background:#1d1f24}
body.dark .mainChat.active,body.dark .wsitem.active,body.dark .museRow .ico{background:#2e313a}
body.dark .museRow .t1,body.dark .connState{color:#e8e9ec}
/* 右侧边栏 Muse 同款 2026-12-27:大头像+编辑/已连接/四图标页签/预定/今天 */
#right{position:relative;background:#f4f4f6}
#rightClose{position:absolute;top:14px;right:14px;border:none;background:none;font-size:17px;color:#555;padding:4px 8px;z-index:2}
#rightOpen{display:none;border:none;background:#ececf0;border-radius:99px;padding:5px 12px;font-size:13px}
body.rightClosed #layout{grid-template-columns:56px 252px minmax(0,1fr)}
body.rightClosed #right{display:none}body.rightClosed #rightOpen{display:inline-block}
.avatarWrap{position:relative;width:124px;margin:8px auto 0}
#right .bigavatar{width:124px;height:124px;font-size:42px;border:1px solid #e3e4e8;overflow:hidden;
 background:linear-gradient(135deg,#7dd3fc,#a5b4fc,#f0abfc)}
#right .bigavatar.running{box-shadow:0 0 0 4px rgba(11,127,255,.25)}
#right .bigavatar.thinking{animation:avpulse 1.2s ease-in-out infinite}
#right .bigavatar.awaiting{box-shadow:0 0 0 4px rgba(240,162,2,.35)}
#right .bigavatar.failed{box-shadow:0 0 0 4px rgba(229,72,77,.35)}
#right .bigavatar img{width:100%;height:100%;object-fit:cover;display:block}
#avatarEdit{position:absolute;right:2px;bottom:4px;width:34px;height:34px;border-radius:50%;
 background:#fff;border:1px solid #e3e4e8;box-shadow:0 2px 8px rgba(0,0,0,.10);padding:0;font-size:15px;color:#333}
#agentName{font-size:23px;font-weight:700;margin-top:14px;text-align:center}
.connState{font-size:15px;color:#555}.connState .bolt{color:#22c55e;font-weight:700}
#iconTabs{display:flex;background:#ececf0;border-radius:99px;padding:4px;margin:22px 2px 4px}
#iconTabs .itab{flex:1;border:none;background:none;border-radius:99px;padding:8px 0;color:#333;
 display:flex;align-items:center;justify-content:center}
#iconTabs .itab svg{width:21px;height:21px}
#iconTabs .itab.active{background:#fff;box-shadow:0 1px 5px rgba(0,0,0,.12)}
#iconTabs .itab+.itab{border-left:1px solid #dcdce2;border-radius:0}
#iconTabs .itab.active{border-radius:99px}
.rtab{display:none}.rtab.on{display:block}
#browserPane .bbar{display:flex;gap:6px;align-items:center;margin-bottom:8px}
#browserPane .bbar button{border:1px solid #e3e5ea;background:#fff;border-radius:8px;width:30px;height:30px;cursor:pointer;flex:none}
#browserPane .bbar button:disabled{opacity:.35;cursor:default}
#browserUrl{flex:1;min-width:0;border:1px solid #e3e5ea;border-radius:99px;padding:7px 12px;font-size:13px;background:#f7f7f9}
#browserFrame{width:100%;height:52vh;border:1px solid #e3e5ea;border-radius:12px;background:#fff}
#browserRead{white-space:pre-wrap;font-size:13px;line-height:1.65;max-height:52vh;overflow:auto}
#browserPane .bmode{display:flex;gap:6px;margin:8px 0}
#browserPane .bmode button{border:1px solid #e3e5ea;background:#fff;border-radius:99px;padding:4px 12px;cursor:pointer;font-size:12px}
#browserPane .bmode button.on{background:#111;color:#fff;border-color:#111}
#browserLinks a{display:block;padding:5px 0;font-size:13px;color:#0b6bcb;text-decoration:none;cursor:pointer}
#browserAct{display:flex;gap:6px;flex-wrap:wrap;margin-top:8px}
#browserAct input{flex:1;min-width:110px;border:1px solid #e3e5ea;border-radius:8px;padding:6px 10px;font-size:13px}
body.dark #browserUrl,body.dark #browserPane .bbar button,body.dark #browserPane .bmode button,body.dark #browserAct input{background:#242832;color:var(--dtext);border-color:#323845}
body.dark #browserFrame{border-color:#323845}
.secHead{width:100%;border:none;background:none;padding:0;text-align:left;cursor:pointer}
.secHead h3{font-size:17px;font-weight:700}
.secHead .chev{transition:transform .15s}
.museSec.closed .secBody{display:none}.museSec.closed .chev{transform:rotate(-90deg)}
.museRow .ico{width:38px;height:38px;background:#e9e9ee;font-size:17px}
.museRow .ico.warn{background:#fdeeda;color:#d97706}
.museRow .ico.clock{background:#ececf0}
.museRow .t1{white-space:normal;font-size:15px;line-height:1.35}
.museRow .t2{font-size:13.5px;line-height:1.45}
.museRow button{flex:none;font-size:12.5px;padding:4px 10px}
.entryRow{display:flex;align-items:center;gap:12px;width:100%;border:none;background:none;
 padding:12px 2px;text-align:left;font-size:15px;color:#222}
.entryRow .cnt{margin-left:auto;color:#8a8f98;font-size:13px}
.optRow{display:flex;gap:12px;width:100%;text-align:left;border:1px solid #e3e4e8;background:#fff;
 border-radius:16px;padding:13px 14px;margin:8px 0;align-items:flex-start}
.optRow.sel{border-color:#111;box-shadow:0 0 0 1px #111 inset}
.optRow .radio{width:18px;height:18px;border-radius:50%;border:2px solid #c9ccd4;flex:none;margin-top:2px}
.optRow.sel .radio{border-color:#111;background:#111;box-shadow:inset 0 0 0 3px #fff}
.kvRow{display:flex;gap:10px;padding:10px 2px;border-bottom:1px solid #ececf0;font-size:14.5px}
.kvRow .k{color:#8a8f98;flex:none;width:86px}.kvRow .v{flex:1;min-width:0;overflow-wrap:anywhere}
#profileModal{position:fixed;inset:0;background:rgba(0,0,0,.35);display:none;align-items:center;justify-content:center;z-index:12}
#profileCard{background:#fff;border-radius:24px;padding:24px;width:min(380px,92vw);text-align:center}
#profileCard .bigavatar{width:96px;height:96px;margin:0 auto;font-size:34px;overflow:hidden}
#profileCard .bigavatar img{width:100%;height:100%;object-fit:cover}
#profileCard input[type=text]{width:100%;margin:14px 0;text-align:center;font-size:16px}
body.dark #iconTabs{background:#2b2e36}body.dark #iconTabs .itab{color:#dfe1e6}
body.dark #iconTabs .itab.active{background:#3a3e48}body.dark .optRow{background:#22242a;color:#e8e9ec}
body.dark #profileCard{background:#22242a;color:#e8e9ec}body.dark .entryRow{color:#e8e9ec}
#schedModal{position:fixed;inset:0;background:rgba(0,0,0,.35);display:none;align-items:center;justify-content:center;z-index:12}
#schedCard{background:#fff;border-radius:24px;padding:22px;width:min(520px,94vw);max-height:84vh;overflow:auto}
#schedTabs{display:flex;background:#ececf0;border-radius:99px;padding:4px;margin:16px 0 8px}
#schedTabs button{flex:1;border:none;background:none;border-radius:99px;padding:8px 0;font-size:14.5px}
#schedTabs button.active{background:#fff;box-shadow:0 1px 5px rgba(0,0,0,.12);font-weight:700}
.stepCmd{background:#f7f7f8;border:1px solid #eeeef1;border-radius:14px;padding:12px 14px;
 font-family:ui-monospace,Menlo,Consolas,monospace;font-size:13px;white-space:pre-wrap;overflow-wrap:anywhere;margin:10px 0}
body.dark #schedCard{background:#22242a;color:#e8e9ec}body.dark .stepCmd{background:#1d1f24;border-color:#333}

/* 深色模式统一主题 2026-12-27:一层覆盖收口历次深色补丁(蓝灰混杂/白表头/白卡片/低对比)
   调色:底 #14161a / 侧栏 #191b20 / 中栏 #1e2128 / 面板 #242832 / 边框 #323845
   文字 #eef0f4 / 次级 #a9b0bc / 弱 #8b93a1,均对深底达可读对比 */
body.dark{--dbg:#14161a;--dside:#191b20;--dcenter:#1e2128;--dpanel:#242832;--dpanel2:#2c313d;
 --dborder:#323845;--dtext:#eef0f4;--ddim:#a9b0bc;--dfaint:#8b93a1;--daccent:#4da3ff;
 background:var(--dbg);color:var(--dtext);color-scheme:dark;scrollbar-color:#3a4150 transparent}
body.dark ::selection{background:rgba(77,163,255,.35)}
body.dark ::-webkit-scrollbar{width:10px;height:10px}
body.dark ::-webkit-scrollbar-thumb{background:#3a4150;border-radius:99px;border:2px solid var(--dbg)}
body.dark ::-webkit-scrollbar-track{background:transparent}
body.dark .muted{color:var(--ddim)}
body.dark a{color:var(--daccent)}
body.dark button{background:var(--dpanel2);color:var(--dtext)}
body.dark button:hover{background:#353c49}
body.dark button.primary{background:#eef0f4;color:#14161a}
body.dark button.primary:hover{background:#fff}
body.dark button.danger{background:rgba(229,72,77,.16);color:#ff8a8e}
body.dark input,body.dark select,body.dark textarea{background:#262b35;color:var(--dtext);border-color:transparent}
body.dark input:focus,body.dark select:focus,body.dark textarea:focus{background:#262b35;border-color:#465062}
body.dark input::placeholder,body.dark textarea::placeholder{color:var(--dfaint)}
/* 左:图标栏+旁聊 */
body.dark #rail,body.dark #left{background:var(--dside);border-color:var(--dborder);color:var(--dtext)}
body.dark .railbtn{color:var(--ddim)}
body.dark .railbtn:hover{background:var(--dpanel)}
body.dark .railbtn.active{background:var(--dpanel2);color:var(--dtext);box-shadow:none}
body.dark #searchRow #search{background:var(--dpanel);border-color:var(--dborder);color:var(--dtext);box-shadow:none}
body.dark #searchRow .searchIco,body.dark #leftMore{color:var(--dfaint)}
body.dark .mainChat{color:var(--dtext)}
body.dark .mainChat:hover{background:var(--dpanel)}
body.dark .mainChat.active{background:var(--dpanel2)}
body.dark #sideHead{color:var(--ddim)}
body.dark #sideHead #newWs{color:var(--ddim);background:none}
body.dark .wsitem{color:#d6dae1}
body.dark .wsitem:hover{background:var(--dpanel)}
body.dark .wsitem.active{background:var(--dpanel2);color:var(--dtext);box-shadow:none}
body.dark #leftPanel .setRow{background:var(--dpanel);box-shadow:none}
/* 中:对话 */
body.dark #center{background:var(--dcenter);color:var(--dtext);box-shadow:none;border:1px solid var(--dborder)}
body.dark #chat>.bubble.user{background:#2563eb;color:#fff}
body.dark #chat>.bubble.assistant{color:var(--dtext)}
body.dark .resultline{color:var(--dtext)}
body.dark .md h1,body.dark .md h2,body.dark .md h3,body.dark .md h4{color:var(--dtext)}
body.dark .md blockquote{border-left:3px solid var(--dborder);color:var(--ddim);margin:8px 0;padding-left:12px}
body.dark .md hr{border:none;border-top:1px solid var(--dborder)}
/* 表格:去白表头,斑马纹+深边框 */
body.dark .md table,body.dark .pvtable{color:var(--dtext)}
body.dark .md th,body.dark .pvtable th{background:var(--dpanel2);color:var(--dtext);border-color:var(--dborder)}
body.dark .md td,body.dark .pvtable td{border-color:var(--dborder)}
body.dark .md tr:nth-child(even) td,body.dark .pvtable tr:nth-child(even) td{background:rgba(255,255,255,.025)}
body.dark table td{border-bottom-color:var(--dborder)}
/* 代码:行内+代码块+预览 */
body.dark .md code.ic{background:#2a2f3a;color:#a5d6ff}
body.dark .codeblock{background:#121419;border-color:var(--dborder)}
body.dark .codehead{color:var(--ddim);border-bottom:1px solid #232730}
body.dark .copybtn{color:var(--ddim);background:none}
body.dark .copybtn:hover{background:var(--dpanel2);color:var(--dtext)}
body.dark .codeblock pre{color:#e6edf3}
body.dark #previewBody pre{background:#121419;color:#e6edf3}
body.dark #previewBody iframe{border-color:var(--dborder)}
body.dark .stepCmd{background:#121419;border-color:var(--dborder);color:#e6edf3}
/* 输入框 */
body.dark #composerBox{background:var(--dpanel);border-color:var(--dborder);box-shadow:0 4px 20px rgba(0,0,0,.35)}
body.dark #goal{background:none;color:var(--dtext)}
body.dark #goal::placeholder{color:var(--dfaint)}
body.dark #attachBtn,body.dark #voiceBtn{color:var(--ddim);background:none}
body.dark #permSel{background:none;color:var(--ddim)}
body.dark #permSel.full{color:#ff8a8e}
body.dark #sendBtn{background:#eef0f4;color:#14161a;border-color:#eef0f4}
body.dark #ctxRing .ringbg{stroke:#3a4150}
body.dark #ctxRing .pct{color:var(--ddim)}
body.dark .chip,body.dark .artchip{background:#24344d;color:var(--dtext);border-color:#2f4568}
body.dark .artchip:hover{background:#2a3f5e}
body.dark .chip button{color:var(--ddim);background:none}
body.dark #toBottom{background:var(--dpanel2);color:var(--dtext);border-color:var(--dborder)}
/* 卡片/菜单/弹窗 */
.musecard .cardbtn{border:1px solid #e5e7eb;background:#fff;border-radius:99px;
 padding:4px 12px;font-size:12.5px;cursor:pointer;flex:none}
.musecard .cardbtn:hover{background:#f0f1f5}
/* 产物横排卡:对话框每个任务最后附上,横向滑动;查看所有开居中弹窗网格 */
.artrow-wrap{margin-top:12px}
.artrow-head{display:flex;align-items:center;gap:8px;margin:0 2px 8px}
.artrow-head .artrow-title{font-size:13.5px;font-weight:600;color:#6b7280}
.artrow-head .artall{margin-left:auto;border:none;background:none;color:#8a8f98;
 font-size:13px;cursor:pointer;padding:2px 4px}
.artrow-head .artall:hover{color:#111}
.artrow{display:flex;gap:12px;overflow-x:auto;padding:2px 2px 10px;
 scroll-snap-type:x proximity;scrollbar-width:thin;scrollbar-color:transparent transparent}
.artrow:hover{scrollbar-color:#c9ccd4 transparent}
.artrow::-webkit-scrollbar{height:6px}
.artrow::-webkit-scrollbar-thumb{background:transparent;border-radius:99px}
.artrow:hover::-webkit-scrollbar-thumb{background:#c9ccd4}
.artrow .filecard{flex:0 0 300px;width:300px;max-width:300px;margin-top:0;scroll-snap-align:start}
.artrow .filecard.videocard{flex-basis:340px;width:340px;max-width:340px}
#artModal{position:fixed;inset:0;background:rgba(0,0,0,.35);display:none;
 align-items:center;justify-content:center;z-index:13;padding:20px}
#artCard{background:#fff;border-radius:24px;padding:22px;width:min(980px,96vw);
 max-height:88dvh;overflow:auto}
#artGrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(280px,1fr));gap:14px;margin-top:14px}
#artGrid .filecard{width:auto;max-width:none;margin-top:0}
body.dark #artCard{background:#22242a;color:#e8e9ec}
body.dark .artrow-head .artall:hover{color:#fff}
.musecard .videodoc,.musecard .audiodoc{max-height:none;padding:0;background:#000;border-radius:14px;overflow:hidden}
.musecard .audiodoc{background:#f0f1f5;padding:14px}
.musecard .videodoc video{width:100%;max-height:300px;display:block}
.musecard .imagedoc{max-height:none;padding:0;border-radius:14px;overflow:hidden}
.musecard .imagedoc:after{display:none}
.musecard .imagedoc img{width:100%;height:auto;max-height:360px;object-fit:contain;display:block}
body.dark .musecard .cardbtn{background:var(--dpanel);border-color:var(--dborder);color:var(--dtext)}
body.dark .filecard{background:var(--dpanel);border-color:var(--dborder);box-shadow:none}
body.dark .filecard:hover{background:#282d38}
body.dark .filecard-doc{background:var(--dcenter);color:var(--dtext)}
body.dark .filecard-doc:after{background:linear-gradient(transparent,var(--dcenter))}
body.dark .fileicon{background:var(--dpanel2);border-color:var(--dborder);color:var(--ddim)}
body.dark .thinkcard{background:var(--dpanel);border-color:var(--dborder);color:var(--dtext)}
/* Muse式思考卡:圆头像+下方名牌(图三),状态文字在旁 */
.thinkcard.muse{align-items:center;padding:12px 16px}
.thinkwho{display:flex;flex-direction:column;align-items:center;flex:none;min-width:92px;padding:2px 0 4px}
.thinkavatar{width:52px;height:52px;border-radius:50%;overflow:hidden;flex:none;
 background:linear-gradient(135deg,#f6e7d8,#e8dcc8);color:#8a6d3b;display:flex;
 align-items:center;justify-content:center;font-size:20px;font-weight:600;
 border:1px solid #e6e7eb;animation:avpulse 1.6s ease-in-out infinite}
.thinkavatar img{width:100%;height:100%;object-fit:cover;display:block}
.thinkname{margin-top:-11px;background:#fff;border-radius:999px;padding:2px 14px;
 font-size:13px;font-weight:600;box-shadow:0 2px 10px rgba(0,0,0,.14);white-space:nowrap;
 max-width:110px;overflow:hidden;text-overflow:ellipsis;position:relative}
body.dark .thinkname{background:#2c2f36;color:var(--dtext)}
.thinkstatus{min-width:0;padding-left:4px}
body.dark .subcard{background:var(--dpanel2)}
body.dark .proclog{color:var(--ddim)}
body.dark .proclog .think,body.dark .proclog .tool{color:var(--dfaint)}
body.dark .proclog .latest{color:var(--dtext)}
body.dark .menubtn{color:var(--dfaint);background:none}
body.dark .menubtn:hover{background:var(--dpanel2);color:var(--dtext)}
body.dark .taskmenu,body.dark .msgmenu,body.dark .msgtools,body.dark #plusMenu,body.dark #bottomMenu{
 background:var(--dpanel);color:var(--dtext);border:1px solid var(--dborder);box-shadow:0 12px 36px rgba(0,0,0,.5)}
body.dark .taskmenu button,body.dark .msgmenu button,body.dark .msgtools button,
body.dark #plusMenu button,body.dark #bottomMenu button{color:var(--dtext);background:none}
body.dark .taskmenu button:hover,body.dark .msgmenu button:hover,body.dark .msgtools button:hover,
body.dark #plusMenu button:hover,body.dark #bottomMenu button:hover{background:var(--dpanel2)}
body.dark #plusMenu .ph{color:var(--dfaint)}
body.dark #tokenCard,body.dark #keysCard,body.dark #profileCard,body.dark #schedCard{
 background:var(--dcenter);color:var(--dtext);border:1px solid var(--dborder)}
body.dark #tokenCard p{color:var(--ddim)}
body.dark #schedTabs{background:var(--dpanel)}
body.dark #schedTabs button{color:var(--ddim);background:none}
body.dark #schedTabs button.active{background:var(--dpanel2);color:var(--dtext);box-shadow:none}
body.dark #avatarEdit{background:var(--dpanel2);border-color:var(--dborder);color:var(--dtext)}
/* 徽章:半透明底+亮字,不再浅色块 */
body.dark .badge{background:var(--dpanel2);color:#d6dae1}
body.dark .badge.done,body.dark .runbadge.done,body.dark .okbadge{background:rgba(52,199,89,.18);color:#5fd68a}
body.dark .badge.failed,body.dark .runbadge.failed,body.dark .badbadge{background:rgba(229,72,77,.18);color:#ff8a8e}
body.dark .badge.awaiting_approval,body.dark .runbadge.awaiting_approval{background:rgba(240,162,2,.18);color:#ffb84d}
body.dark .runbadge{background:rgba(77,163,255,.18);color:#7db9ff}
body.dark .runbadge.stopped{background:var(--dpanel2);color:var(--ddim)}
body.dark .kindbadge-inference{background:rgba(77,163,255,.18);color:#7db9ff}
body.dark .kindbadge-image{background:rgba(167,139,250,.2);color:#c4b5fd}
/* 右栏 */
body.dark #right{background:var(--dside);color:var(--dtext)}
body.dark #right .rcard{background:transparent;color:var(--dtext)}
body.dark #agentName{color:var(--dtext)}
body.dark .connState{color:var(--ddim)}
body.dark #rightClose{color:var(--ddim);background:none}
body.dark #rightOpen{background:var(--dpanel2);color:var(--dtext)}
body.dark #right .bigavatar{border-color:var(--dborder)}
body.dark #iconTabs,body.dark #tabs{background:var(--dpanel)}
body.dark #iconTabs .itab{color:var(--ddim);background:none}
body.dark #iconTabs .itab+.itab{border-left-color:var(--dborder)}
body.dark #iconTabs .itab.active{background:var(--dpanel2);color:var(--dtext);box-shadow:none}
body.dark .tabbtn{color:var(--ddim);background:none}
body.dark .tabbtn.active{background:var(--dpanel2);color:var(--dtext)}
body.dark .secHead{color:var(--dtext);background:none}
body.dark .secHead h3{color:var(--dtext)}
body.dark .secHead .chev{color:var(--dfaint)}
body.dark .museRow .ico{background:var(--dpanel2);color:var(--ddim)}
body.dark .museRow .ico.warn{background:rgba(240,162,2,.18);color:#ffb84d}
body.dark .museRow .ico.clock{background:var(--dpanel2)}
body.dark .museRow .t1{color:var(--dtext)}
body.dark .museRow .t2{color:var(--ddim)}
body.dark .museRow .tm{color:var(--dfaint)}
body.dark .secLink{color:var(--ddim);background:none}
body.dark .secLink:hover{color:var(--dtext)}
body.dark .entryRow{color:var(--dtext);background:none}
body.dark .entryRow .cnt{color:var(--dfaint)}
body.dark .kvRow{border-bottom-color:var(--dborder)}
body.dark .kvRow .k{color:var(--dfaint)}
body.dark .optRow{background:var(--dpanel);border-color:var(--dborder);color:var(--dtext)}
body.dark .optRow.sel{border-color:var(--daccent);box-shadow:0 0 0 1px var(--daccent) inset}
body.dark .optRow .radio{border-color:#4a5263}
body.dark .optRow.sel .radio{border-color:var(--daccent);background:var(--daccent);box-shadow:inset 0 0 0 3px var(--dpanel)}
body.dark .statcell{background:var(--dpanel)}
body.dark .statcell b{color:var(--dtext)}
body.dark .statcell span{color:var(--dfaint)}
body.dark .fchip{background:var(--dpanel);color:var(--ddim)}
body.dark .fchip.active{background:#eef0f4;color:#14161a}
body.dark .trow{background:var(--dpanel)}
body.dark .fileRow,body.dark .dynRow{border-bottom-color:var(--dborder)}
/* 设置 */
body.dark #settingsModal{background:var(--dcenter);color:var(--dtext);border:1px solid var(--dborder)}
body.dark #catNav{border-right-color:var(--dborder)}
body.dark .cat{color:var(--ddim);background:none}
body.dark .cat:hover{background:var(--dpanel)}
body.dark .cat.active{background:var(--dpanel2);color:var(--dtext);outline-color:var(--daccent)}
body.dark #closeSettings{background:var(--dpanel2);color:var(--dtext)}
body.dark .setRow{background:var(--dpanel)}
body.dark .setRow .inner,body.dark .provcard{background:#262b35}
body.dark .provcard .mono{color:var(--ddim)}
body.dark .flabel{color:var(--ddim)}
body.dark .seg{background:var(--dcenter)}
body.dark .seg button{color:var(--ddim);background:none}
body.dark .seg button.on{background:var(--dpanel2);color:var(--dtext)}
/* 任务详情窗口/时间线/子智能体 */
body.dark #taskModal{background:var(--dcenter);color:var(--dtext);border:1px solid var(--dborder)}
body.dark #taskModalHead{border-bottom-color:var(--dborder)}
body.dark #taskSteps{background:#181a1f;border-right-color:var(--dborder)}
body.dark .stepitem{color:#d6dae1;background:none}
body.dark .stepitem:hover{background:var(--dpanel)}
body.dark .stepitem.sel{background:var(--dpanel2);color:var(--dtext)}
body.dark .stepitem .sic{border-color:#4a5263;color:var(--dfaint)}
body.dark .stepitem .stime,body.dark #taskSteps .subhead{color:var(--dfaint)}
body.dark .timeline{border-left-color:var(--dborder)}
body.dark .tlitem:before{border-color:var(--dcenter);box-shadow:0 0 0 1px var(--dborder)}
body.dark .tlitem .tltime{color:var(--dfaint)}
body.dark .tlitem .tldetail{color:var(--ddim)}
body.dark .subrow{background:var(--dpanel);color:var(--dtext)}
body.dark .subrow:hover{background:var(--dpanel2)}
body.dark .metagrid .k{color:var(--dfaint)}

/* 上传附件大卡 Muse 同款 2026-12-27:输入框内缩略图/文件图标+文件名+大小+右上关闭钮 */
#chips{display:flex;flex-wrap:wrap;gap:10px;width:auto;margin:0}
#chips:not(:empty){margin:2px 2px 12px}
.attcard{position:relative;width:172px;background:#f7f7f9;border:1px solid #e6e7eb;border-radius:16px;
 padding:8px;flex:none}
.attcard .thumb{width:100%;height:96px;object-fit:cover;display:block;border-radius:10px;background:#ececf0}
.attcard .ficon{width:100%;height:96px;border-radius:10px;background:#ececf0;display:flex;
 align-items:center;justify-content:center;font-size:15px;font-weight:700;color:#8a8f98;letter-spacing:.5px}
.attcard .aname{font-size:13px;font-weight:600;margin-top:8px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.attcard .ameta{font-size:12px;color:#8a8f98;margin-top:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.attcard .aclose{position:absolute;top:6px;right:6px;width:24px;height:24px;border-radius:50%;padding:0;
 background:rgba(20,22,26,.62);color:#fff;font-size:13px;line-height:1;display:flex;align-items:center;justify-content:center}
.attcard .aclose:hover{background:rgba(20,22,26,.85)}
.attcard.uploading .thumb,.attcard.uploading .ficon{opacity:.55}
.attcard .upstate{position:absolute;top:44px;left:0;right:0;text-align:center;font-size:12px;color:#333;
 text-shadow:0 1px 4px rgba(255,255,255,.9)}
body.dark .attcard{background:var(--dpanel2);border-color:var(--dborder);color:var(--dtext)}
body.dark .attcard .thumb,body.dark .attcard .ficon{background:#1a1d23;color:var(--ddim)}
body.dark .attcard .ameta{color:var(--dfaint)}
body.dark .attcard .upstate{color:var(--dtext);text-shadow:0 1px 4px rgba(0,0,0,.9)}

/* 右栏 Muse 式滚动:头像/名称/页签固定,仅下部内容滚动,细滑块悬停才显 */
#right{overflow:hidden;padding:14px 6px 0 14px}
#right .avatarcard{flex:none;padding-right:8px}
#rightScroll{flex:1;min-height:0;overflow-y:auto;overflow-x:hidden;padding-right:8px;
 scrollbar-width:thin;scrollbar-color:transparent transparent}
#rightScroll:hover{scrollbar-color:rgba(120,128,140,.45) transparent}
#rightScroll::-webkit-scrollbar{width:6px}
#rightScroll::-webkit-scrollbar-track{background:transparent}
#rightScroll::-webkit-scrollbar-thumb{background:transparent;border-radius:99px}
#rightScroll:hover::-webkit-scrollbar-thumb{background:rgba(120,128,140,.45)}
body.dark #rightScroll:hover{scrollbar-color:#3a4150 transparent}
body.dark #rightScroll::-webkit-scrollbar{width:6px}
body.dark #rightScroll:hover::-webkit-scrollbar-thumb{background:#3a4150;border:none}
</style></head><body>
<div id="layout">
<nav id="rail"></nav>
<aside id="left">
  <div id="searchRow"><span class="searchIco">⌕</span><input id="search" placeholder="搜索"><button id="leftMore" title="更多">…</button></div>
  <div id="mainChatRow"></div>
  <div id="sideHead"><span>旁聊</span><button id="newWs" title="新建旁聊：说想法，Agent 创建">＋</button></div>
  <div id="wsList">加载中…</div>
  <div id="newWsBox" style="display:none" ><input id="newWsName" placeholder="新空间名" style="width:100%">
    <div style="display:flex;gap:6px;margin-top:6px"><button id="createWs" class="primary">创建</button><button id="cancelWs">取消</button></div></div>
  <button id="newChatBtn" style="display:none">+ 新对话</button><div id="leftPanel" style="display:none;flex:1;overflow:auto"></div>
</aside>
<main id="center">
  <div id="chatHead"><b id="chatTitle">对话</b><span class="muted" id="healthStatus"></span><span style="flex:1"></span><span class="muted" id="sseStatus" style="font-size:12px"></span><button id="rightOpen" title="打开右侧边栏">侧边栏</button></div>
  <div id="msg" role="alert"></div>
  <div id="chatPane" class="on">
  <div id="thinkingCard"></div>
  <div id="chat"></div>
  <div id="composer">
    <button id="toBottom" title="回到底部">↓</button>
    <div id="plusMenu" role="menu">
      <button data-plus="file">📎 添加文件</button>
      <button data-plus="wsfile">📂 引用空间文件</button>
      <button data-plus="shot">📷 截图提问</button>
      <button data-plus="memory">🧠 记忆</button>
      <button data-plus="knowledge">📚 知识</button>
      <div id="plusList"></div>
    </div>
    <div id="composerBox">
      <div id="dropHint">松开上传附件</div>
      <div id="chips"></div>
      <textarea id="goal" rows="1" placeholder="今天帮你做些什么？想了解、调整，或直接说要做成什么…（回车发送，Shift+回车换行，Ctrl+V 粘贴附件，可拖拽上传）" autocomplete="off"></textarea>
      <div id="composerBar">
        <button id="attachBtn" title="添加">＋</button>
        <input type="file" id="fileInput" multiple style="display:none">
        <input type="file" id="shotInput" accept="image/*" style="display:none">
        <select id="permSel" title="权限"><option value="ask">敏感操作先问我</option><option value="full">允许完全访问</option></select>
        <span style="flex:1"></span>
        <button id="ctxRing" title="上下文用量估算中…">
          <svg width="34" height="34"><circle class="ringbg" cx="17" cy="17" r="14" fill="none" stroke-width="3.5"/>
          <circle class="ringfg" id="ctxRingFg" cx="17" cy="17" r="14" fill="none" stroke-width="3.5"
           stroke-linecap="round" stroke-dasharray="87.96" stroke-dashoffset="87.96"/></svg>
          <span class="pct" id="ctxRingPct">–</span></button>
        <details id="advModel" style="display:inline-block"><summary class="muted" style="cursor:pointer;font-size:12px">高级</summary>
        <select id="modelSel" title="高级覆盖：仅本次对话临时换决策模型"><option value="">不覆盖（用默认）</option></select></details>
        <button id="voiceBtn" title="语音">🎙</button>
        <button id="sendBtn" class="primary" title="发送">↑</button>
      </div>
    </div>
  </div>
  </div>
</main>
<aside id="right">
  <button id="rightClose" title="关闭右侧边栏">✕</button>
  <div class="rcard avatarcard">
    <div class="avatarWrap"><div class="bigavatar idle" id="bigAvatar">模</div>
      <button id="avatarEdit" title="编辑头像和名称">✎</button>
      <input type="file" id="avatarFile" accept="image/*" style="display:none"></div>
    <div id="agentName">模块化 Agent</div>
    <div class="connState"><span class="bolt">⚡</span><span id="rightState">已连接</span></div>
    <div class="muted" id="avatarDetail" style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis;text-align:center"></div>
    <div class="muted" style="display:none"><span id="deviceStatus">本机</span></div>
    <div id="iconTabs" role="tablist">
      <button class="itab active" data-tab="overview" title="任务" aria-label="任务"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><path d="M8 6h13M8 12h13M8 18h13"/><path d="M3.5 6h.01M3.5 12h.01M3.5 18h.01"/></svg></button>
      <button class="itab" data-tab="security" title="权限与安全" aria-label="权限与安全"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3l7 3v5c0 5-3.5 8-7 10-3.5-2-7-5-7-10V6z"/><path d="m9 12 2 2 4-4"/></svg></button>
      <button class="itab" data-tab="identity" title="身份与记忆" aria-label="身份与记忆"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><path d="M12 11a3 3 0 0 1 3 3c0 2-.5 3.5-1 5"/><path d="M9 14c0 3-.5 5-1.5 7"/><path d="M6.5 8.5A8 8 0 0 1 12 6c2.4 0 4.6 1 6.1 2.7"/><path d="M5 12a7 7 0 0 1 1-3.7"/><path d="M4 16c.3 2 1 3.7 2 5"/></svg></button>
      <button class="itab" data-tab="messages" title="消息与渠道" aria-label="消息与渠道"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="5" width="18" height="14" rx="2"/><path d="m3 7 9 6 9-6"/></svg></button>
    </div></div>
  <div id="rightScroll">
  <div class="rcard" id="previewPane"><div style="display:flex;gap:8px;align-items:center">
    <h3 id="previewTitle" style="flex:1;margin:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">产物预览</h3>
    <button id="previewDl">下载</button><button id="previewClose">✕</button></div>
    <div id="previewBody" class="muted" style="margin-top:10px">点产物即可在这里预览</div></div>
  <div id="overviewPane" class="rtab on">
    <div class="rcard museSec" id="schedSec"><button class="secHead" data-collapse="schedSec"><h3 id="schedTitle">预定任务</h3><span class="chev">⌄</span></button>
      <div class="secBody"><div id="schedules" class="muted">暂无</div>
      <button id="allSchedBtn" class="secLink">查看所有预定任务</button></div></div>
    <div class="rcard museSec" id="todaySec"><button class="secHead" data-collapse="todaySec"><h3>今天</h3><span class="chev">⌄</span></button>
      <div class="secBody"><div id="dynamics" class="muted">暂无动态</div></div></div>
    <div class="rcard">
      <button class="entryRow" data-goto="artifacts">产物<span class="cnt" id="cntArts"></span><span>›</span></button>
      <button class="entryRow" data-goto="files">文件<span class="cnt" id="cntFiles"></span><span>›</span></button>
      <button class="entryRow" data-goto="changes">变更<span class="cnt" id="cntChanges"></span><span>›</span></button>
      <button class="entryRow" data-goto="browser">浏览器<span class="cnt" id="cntBrowser"></span><span>›</span></button>
    </div>
    <div style="display:none"><span id="fileCount"></span><div id="files"></div></div>
  </div>
  <div id="securityPane" class="rtab"></div>
  <div id="identityPane" class="rtab"></div>
  <div id="messagesPane" class="rtab"></div>
  <div id="artifactsPane" class="pane"></div>
  <div id="changesPane" class="pane"></div>
  <div id="filesPane" class="pane"></div>
  <div id="browserPane" class="rtab"><div class="rcard">
    <div class="bbar"><button id="bBack" title="后退">‹</button><button id="bFwd" title="前进">›</button>
     <button id="bReload" title="刷新">↻</button>
     <input id="browserUrl" placeholder="输入网址或关键词，回车打开">
     <button id="bExt" title="在系统浏览器打开">↗</button></div>
    <div id="browserTitle" style="font-weight:600;font-size:14px"></div>
    <div class="muted" id="browserStatus" style="font-size:12px;margin:4px 0">内置浏览器：预览网页、阅读正文；Agent 操作（点击/填表/截图）走同一浏览器。</div>
    <div class="bmode"><button id="bModePreview" class="on">预览</button><button id="bModeRead">阅读</button>
     <button id="bShot" title="Agent 浏览器截图">截图</button></div>
    <iframe id="browserFrame" sandbox="allow-scripts allow-same-origin allow-forms allow-popups" style="display:none"></iframe>
    <div id="browserRead" style="display:none"></div>
    <div id="browserLinks"></div>
    <div id="browserAct"><input id="bActText" placeholder="要点的文字 / 要填的内容">
     <button id="bClickText">点文字</button><button id="bFillBtn">填入首个输入框</button></div>
    <div class="muted" id="browserActStatus" style="font-size:12px;margin-top:6px"></div>
  </div></div>
  </div>
</aside>
</div>
<div id="schedModal"><div id="schedCard">
  <div style="display:flex;align-items:center"><h2 style="flex:1;margin:0">预定任务</h2>
  <button id="schedClose" style="border:none;background:#f2f2f5;border-radius:50%;width:32px;height:32px">✕</button></div>
  <div id="schedTabs"><button data-stab="recent" class="active">近期</button><button data-stab="paused">已暂停</button></div>
  <div id="schedList"></div>
  <button id="schedNew" class="secLink">＋ 新建预定任务</button>
</div></div>
<div id="artModal"><div id="artCard">
  <div style="display:flex;align-items:center"><h2 id="artTitle" style="flex:1;margin:0">全部产物</h2>
  <button id="artClose" style="border:none;background:#f2f2f5;border-radius:50%;width:32px;height:32px;cursor:pointer">✕</button></div>
  <div id="artGrid"></div>
</div></div>
<div id="profileModal"><div id="profileCard">
  <h2 style="margin:0 0 14px">编辑 Agent</h2>
  <div class="bigavatar" id="profileAvatar">模</div>
  <input type="text" id="profileName" maxlength="40" placeholder="名称">
  <div style="display:flex;gap:8px;justify-content:center;flex-wrap:wrap">
    <button id="profileUpload">换头像</button><button id="profileRemove">移除头像</button>
    <button id="profileCancel">取消</button><button id="profileSave" class="primary">保存</button></div>
  <div class="muted" id="profileErr" style="margin-top:10px"></div>
</div></div>
<div id="tokenGate" role="dialog" aria-modal="true"><div id="tokenCard">
  <h2>需要服务令牌</h2>
  <p>这台服务开启了令牌保护，页面还没带令牌，所以数据加载被拒绝（401）。把部署时设置的令牌粘贴进来即可：填一次永久保存在这台设备的浏览器里，下次打开不再问（除非服务令牌更换）。</p>
  <p>令牌在哪：部署的人启动服务时设的环境变量 <code>AGENT_SERVICE_TOKEN</code>。不知道就向部署的人要，不要猜。</p>
  <input id="gateToken" type="password" placeholder="粘贴服务令牌" autocomplete="off">
  <div id="gateErr"></div>
  <button id="gateSave" class="primary">保存并连接</button>
</div></div>
<div id="lightbox"><img alt="放大预览"><div class="hint">再点一次恢复</div></div>
<div id="bottomMenu" role="menu">
  <button data-menu="newWs"><span>＋</span>新建空间</button>
  <button data-menu="health"><span>✓</span>健康检查</button>
  <button data-menu="settings"><span>⚙</span>设置</button>
  <div class="sep"></div><div class="cap">外观</div>
  <button data-appearance="system"><span class="chk"></span>跟随系统</button>
  <button data-appearance="light"><span class="chk"></span>浅色</button>
  <button data-appearance="dark"><span class="chk"></span>深色</button>
</div>
<div id="taskModalOverlay"><div id="taskModal" role="dialog" aria-modal="true" aria-label="任务详情"></div></div>
<div id="keysModal"><div id="keysCard"><h3 style="margin:0 0 6px">快捷键</h3>
<div>回车 发送 · Shift+回车 换行</div><div>Ctrl+V 粘贴图片/文件附件</div>
<div>拖拽文件到输入框 上传附件</div><div>Ctrl+K 搜索</div>
<div>Ctrl+/ 本帮助 · Esc 关闭弹窗/菜单</div>
<button id="keysClose" class="primary" style="margin-top:10px">知道了</button></div></div>
<div id="overlay"><div id="settingsModal">
  <div id="catNav"><h2>设置</h2><div id="cats"></div></div>
  <div id="catBody"><button id="closeSettings">✕</button><div id="catContent"></div></div>
</div></div>
<script>
"use strict";const $=id=>document.getElementById(id);
const TOKEN_KEY="agent_service_token";let token=localStorage.getItem(TOKEN_KEY)||"";
/* 部署方给的带令牌链接 ?token=xxx:存下后立刻从地址栏抹掉,不留历史 */
try{const _qt=new URLSearchParams(location.search).get("token");
 if(_qt){token=_qt;localStorage.setItem(TOKEN_KEY,token);
  history.replaceState(null,"",location.pathname)}}catch(e){}
let gateShown=false;
function showTokenGate(err){const g=$("tokenGate");if(!g)return;
 $("gateErr").textContent=err||"";g.style.display="flex";
 if(!gateShown){gateShown=true;setTimeout(()=>$("gateToken").focus(),50)}}
function hideTokenGate(){$("tokenGate").style.display="none";gateShown=false}
let workspaceId=localStorage.getItem("agent_workspace_id")||"default";
let pendingFiles=[],pendingRefs=[],composerData=null,taskStates={},workspaces=[],es=null,curCat="通用";
let activeTab="overview",changeFilter="",allTasks=[];
const wsq=()=>" ?workspace_id=".trim()+encodeURIComponent(workspaceId);
const esc=s=>String(s??"").replace(/[&<>\"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const msg=t=>{$("msg").textContent=t||""};
const fmtSize=n=>n<1024?n+"B":n<1048576?(n/1024).toFixed(1)+"KB":(n/1048576).toFixed(1)+"MB";
/* 增量渲染:内容没变不碰 DOM。轮询/SSE 每秒触发时不再全量 innerHTML
   重建(旧版图片/视频每秒重载、滚动跳、hover 丢失,看着像页面一直刷新) */
function setHTML(el,html){if(!el)return false;
 if(el._lastHtml===html)return false;el._lastHtml=html;el.innerHTML=html;return true}
async function api(method,path,body){const h={"Content-Type":"application/json"};if(token)h.Authorization="Bearer "+token;
 const r=await fetch(path,{method,headers:h,body:body===undefined?undefined:JSON.stringify(body)});
 let d=null;try{d=await r.json()}catch(e){}
 if(r.status===401){showTokenGate(token?"令牌不对或已更换，重新粘贴一次。":"");msg("")}
 else if(!r.ok)msg("失败("+r.status+"):"+((d&&d.error)||path));else msg("");
 return{status:r.status,ok:r.ok,data:d}}
$("gateSave").onclick=async()=>{const v=$("gateToken").value.trim();
 if(!v){$("gateErr").textContent="先粘贴令牌";return}
 token=v;localStorage.setItem(TOKEN_KEY,token);
 const r=await fetch("/workspaces",{headers:{Authorization:"Bearer "+token}});
 if(r.ok){hideTokenGate();msg("已连接");setupEvents();refreshAll()}
 else{$("gateErr").textContent="这个令牌连不上（"+r.status+"），核对后再试";}};
$("gateToken").addEventListener("keydown",e=>{if(e.key==="Enter")$("gateSave").click()});
/* 最左图标导航:对话/搜索/规划(目标点子)/记忆/空间/资料;任务列表两处均已去掉(用户要求),任务只在对话卡/今天活动里跟踪 */
const _svg=d=>`<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">${d}</svg>`;
const RAIL=[[_svg('<path d="M21 12a8 8 0 0 1-8 8H4l2-3a8 8 0 1 1 15-5z"/>'),"对话","chat"],
[_svg('<circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/>'),"搜索","search"],
[_svg('<path d="m4 12.5 5 5L20 6.5"/>'),"规划","planning"],
[_svg('<path d="M12 3v3M12 18v3M3 12h3M18 12h3M5.6 5.6l2.1 2.1M16.3 16.3l2.1 2.1M18.4 5.6l-2.1 2.1M7.7 16.3l-2.1 2.1"/><circle cx="12" cy="12" r="3"/>'),"记忆","memory"],
[_svg('<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>'),"空间","spaces"],
[_svg('<path d="M6 2h8l4 4v16H6z"/><path d="M14 2v4h4"/>'),"资料","files"]];
function renderRail(active){const btn=([ic,n,k])=>
 `<button class="railbtn ${k===active?"active":""}" data-rail="${k}" title="${n}"><span class="ic">${ic}</span></button>`;
 $("rail").innerHTML=RAIL.map(btn).join("")+'<div class="sp"></div>'
 +'<button class="railbtn" id="menuBtn" title="菜单"><span class="ic">☰</span></button>'}
renderRail("chat");
$("rail").onclick=e=>{if(e.target.closest("#menuBtn")){toggleMenu();return}const b=e.target.closest("[data-rail]");if(!b)return;const k=b.dataset.rail;renderRail(k);
 if(k==="search")openPanel("search");
 else if(k==="goals")openPanel("goals");
 else if(k==="spaces")openPanel("spaces");
 else if(k==="files")openPanel("files");
 else if(k==="memory")openPanel("memory");
 else if(k==="planning")openPanel("planning");
 else if(k==="ideas")openPanel("ideas");
 else if(k==="apps")openPanel("apps");
 else{showLeftPanel(false);$("goal").focus()}};
async function refreshWorkspaces(){const{ok,data}=await api("GET","/workspaces");if(!ok)return;
 workspaces=data.workspaces;
 if(!workspaces.some(w=>w.id===workspaceId))workspaceId="default";
 const kw=$("search").value.trim();
 const main=workspaces.find(w=>w.id==="default")||workspaces[0];
 $("mainChatRow").innerHTML=main&&(!kw||"主聊天".includes(kw)||main.name.includes(kw))?
  `<div class="mainChat ${workspaceId===main.id?"active":""}" data-ws="${esc(main.id)}">主聊天</div>`:"";
 $("wsList").innerHTML=workspaces.filter(w=>w.id!==(main&&main.id)&&(!kw||w.name.includes(kw))).map(w=>
  `<div class="wsitem ${w.id===workspaceId?"active":""}" data-ws="${esc(w.id)}"><span class="nm">${esc(w.name)}</span>
   <button class="ren" data-rename="${esc(w.id)}" title="改名">✎</button><button class="delws" data-delws="${esc(w.id)}" title="删除旁聊">🗑</button></div>`).join("")
  ||'<div class="muted" style="padding:6px 12px">暂无旁聊，点 ＋ 说想法新建</div>';
 const cur=workspaces.find(w=>w.id===workspaceId);
 $("chatTitle").textContent=cur?(cur.id==="default"?"主聊天":cur.name):"对话";}
$("search").oninput=refreshWorkspaces;
$("mainChatRow").onclick=e=>{const it=e.target.closest("[data-ws]");if(it){workspaceId=it.dataset.ws;
 localStorage.setItem("agent_workspace_id",workspaceId);showLeftPanel(false);refreshAll()}};
$("leftMore").onclick=()=>{showLeftPanel(false);$("goal").focus()};
$("newChatBtn").onclick=()=>{showLeftPanel(false);$("goal").focus()};
$("wsList").onclick=async e=>{const del=e.target.closest("[data-delws]");
 if(del){e.stopPropagation();const w=workspaces.find(x=>x.id===del.dataset.delws);
  if(!confirm(`删除旁聊「${w?w.name:del.dataset.delws}」？删除后不再显示。`))return;
  const{ok,data}=await api("DELETE","/workspaces/"+encodeURIComponent(del.dataset.delws));
  if(ok){if(workspaceId===del.dataset.delws){workspaceId="default";localStorage.setItem("agent_workspace_id",workspaceId)}
   msg("旁聊已删除");refreshAll()}else msg((data&&data.error)||"删除失败");return}
 const ren=e.target.closest("[data-rename]");
 if(ren){e.stopPropagation();const w=workspaces.find(x=>x.id===ren.dataset.rename);
  const name=prompt("空间改名",w?w.name:"");if(!name)return;
  const{ok}=await api("POST","/workspaces/"+encodeURIComponent(ren.dataset.rename)+"/rename",{name});
  if(ok)refreshAll();return}
 const it=e.target.closest("[data-ws]");if(it){workspaceId=it.dataset.ws;
  localStorage.setItem("agent_workspace_id",workspaceId);refreshAll()}};
$("newWs").onclick=()=>{showLeftPanel(false);$("goal").value="帮我建一个旁聊：";$("goal").focus();
 msg("把想法写在输入框发给我，我来建旁聊并命名")};
$("cancelWs").onclick=()=>$("newWsBox").style.display="none";
$("createWs").onclick=async()=>{const name=$("newWsName").value.trim();if(!name)return msg("空间名必填");
 const{ok,data}=await api("POST","/workspaces",{name});
 if(ok){workspaceId=data.workspace.id;localStorage.setItem("agent_workspace_id",workspaceId);
  $("newWsName").value="";$("newWsBox").style.display="none";refreshAll()}};
function taskActions(t){return t.state==="awaiting_approval"?
 `<button class="primary" data-action="approve" data-id="${esc(t.id)}">批准</button>
  <button class="danger" data-action="reject" data-id="${esc(t.id)}">拒绝</button>`:""}
let taskMap={},openProc=new Set(),msgMap={};
const STATE_CN={created:"已创建",planning:"规划中",awaiting_approval:"待批准",running:"执行中",checking:"验收中",done:"已完成",partial:"部分完成",failed:"失败",stopped:"已停止"};
/* Markdown 轻渲染:围栏代码块(语言头+复制按钮)/行内代码/粗体/标题/列表;先转义防注入 */
const _longCode=new Map();let _longCodeSeq=0;
function mdRender(text){const src=String(text??"");const blocks=[];let rest=src;
 rest=rest.replace(/```(\w*)\n?([\s\S]*?)(?:```|$)/g,(m,lang,code)=>{
  const _lines=code.split("\n").length;
  if(_lines>50||code.length>3000){ /* 超长代码不展示,改附件卡下载/复制 */
   const _id="lc"+(++_longCodeSeq);_longCode.set(_id,{lang:lang||"code",code});
   const _ext={python:"py",javascript:"js",typescript:"ts",bash:"sh",shell:"sh"}[lang]||lang||"txt";
   blocks.push(`<div class="filecard codeatt"><div class="filecard-meta">`+
    `<div class="fileicon">${esc(String(_ext).toUpperCase().slice(0,5))}</div>`+
    `<div style="min-width:0"><div class="filecard-name">code.${esc(_ext)}</div>`+
    `<div class="muted">超长代码附件 · ${_lines} 行 · ${fmtSize(code.length)}</div></div>`+
    `<span style="flex:1"></span><button data-dlcode="${_id}">下载</button>`+
    `<button data-copycode="${_id}">复制</button></div></div>`);
   return "\u0001"+(blocks.length-1)+"\u0001"}
  blocks.push(`<div class="codeblock"><div class="codehead"><span class="lang">${esc(lang||"code")}</span>`+
   `<button class="copybtn" data-copycode title="复制代码">⧉ 复制</button></div>`+
   `<pre><code>${esc(code.replace(/\n$/,""))}</code></pre></div>`);return "\u0001"+(blocks.length-1)+"\u0001"});
 const inline=t=>esc(t).replace(/`([^`]+)`/g,'<code class="ic">$1</code>')
  .replace(/\*\*([^*]+)\*\*/g,"<b>$1</b>");
 let html="",list=false;const lines=rest.split("\n");
 for(let i=0;i<lines.length;i++){const line=lines[i];
  const ph=line.match(/^\u0001(\d+)\u0001$/);
  if(ph){if(list){html+="</ul>";list=false}html+=blocks[+ph[1]];continue}
  if(/^\s*\|.*\|\s*$/.test(line)&&/^\s*\|[\s:|-]+\|\s*$/.test(lines[i+1]||"")){
   if(list){html+="</ul>";list=false}
   const cells=r=>r.trim().replace(/^\||\|$/g,"").split("|").map(c=>c.trim());
   html+="<table><thead><tr>"+cells(line).map(c=>"<th>"+inline(c)+"</th>").join("")+"</tr></thead><tbody>";
   i+=2;while(i<lines.length&&/^\s*\|.*\|\s*$/.test(lines[i])){
    html+="<tr>"+cells(lines[i]).map(c=>"<td>"+inline(c)+"</td>").join("")+"</tr>";i++}
   html+="</tbody></table>";i--;continue}
  if(/^#{1,3} /.test(line)){if(list){html+="</ul>";list=false}
   html+="<h3>"+inline(line.replace(/^#{1,3} /,""))+"</h3>";continue}
  if(/^\s*[-*] /.test(line)){if(!list){html+="<ul>";list=true}
   html+="<li>"+inline(line.replace(/^\s*[-*] /,""))+"</li>";continue}
  if(list){html+="</ul>";list=false}
  if(line.trim())html+="<p>"+inline(line)+"</p>"}
 if(list)html+="</ul>";
 return `<div class="md">${html}</div>`}
document.addEventListener("click",async e=>{
 const _dl=e.target.closest("[data-dlcode]");
 if(_dl){const it=_longCode.get(_dl.dataset.dlcode);if(!it)return;
  const a=document.createElement("a");
  a.href=URL.createObjectURL(new Blob([it.code],{type:"text/plain"}));
  a.download="code."+({python:"py",javascript:"js",typescript:"ts",bash:"sh"}[it.lang]||it.lang||"txt");
  a.click();setTimeout(()=>URL.revokeObjectURL(a.href),4000);return}
 const b=e.target.closest("[data-copycode]");if(!b)return;
 const code=b.dataset.copycode&&_longCode.has(b.dataset.copycode)
  ?_longCode.get(b.dataset.copycode).code
  :b.closest(".codeblock").querySelector("pre code").textContent;
 try{await navigator.clipboard.writeText(code)}catch(err){
  const ta=document.createElement("textarea");ta.value=code;document.body.appendChild(ta);
  ta.select();document.execCommand("copy");ta.remove()}
 b.textContent="✓ 已复制";setTimeout(()=>b.textContent="⧉ 复制",1500)});
const fmtDur=sec=>sec<1?"<1s":sec<60?Math.round(sec)+"s":
 Math.floor(sec/60)+"m"+String(Math.round(sec%60)).padStart(2,"0")+"s";
function taskDur(t){const ts=(t&&t.log||[]).map(x=>x.ts).filter(Boolean);
 return ts.length>1?fmtDur(Math.max(...ts)-Math.min(...ts)):""}
function procLines(t){const lines=[];const d=t.result&&t.result.decision;
 if(d&&(d.conclusion||(d.steps||[]).length))lines.push({kind:"think",text:"深度思考"});
 if(d&&d.conclusion)lines.push({kind:"think",text:String(d.conclusion).slice(0,160)});
 ((d&&d.steps)||[]).forEach((x,i)=>lines.push({kind:"think",
  text:"步骤"+(i+1)+"："+(typeof x==="string"?x:(x.title||x.goal||JSON.stringify(x))).toString().slice(0,140)}));
 (t.log||[]).forEach(x=>lines.push({kind:"tool",ts:x.ts,text:"进入"+(STATE_CN[x.to]||x.to)}));
 return lines}
const excerptCache=new Map();
const fileExt=n=>{const m=String(n||"").match(/\.([A-Za-z0-9]{1,8})$/);return m?m[1].toUpperCase():"文件"};
const artRank=f=>{const n=String((f&&f.name)||"").toLowerCase();
 const ct=String((f&&f.content_type)||"");
 if(/\.mp4$/.test(n)||ct==="video/mp4")
  return /成片|final|output|render|成稿|导出/.test(n)?0:1;  /* 成片MP4最优先 */
 if(ct.startsWith("video/")||/\.(webm|mov|mkv|m4v)$/.test(n))return 2;
 if(ct.startsWith("image/")||/\.(png|jpe?g|gif|webp|bmp)$/.test(n))return 3;
 if(ct.startsWith("audio/")||/\.(mp3|wav|m4a|ogg|flac)$/.test(n))return 4;
 if(/\.(py|js|ts|html|css|json|sh|java|c|cpp|go|rs)$/.test(n))return 6;  /* 代码附件最后 */
 return 5};
function dedupeArts(arts){const seen=new Set();return (arts||[]).filter(a=>{
  const id=a&&a.file&&a.file.id;if(!id||seen.has(id))return false;seen.add(id);return true})
 .map((a,i)=>[artRank(a.file),i,a]).sort((x,y)=>x[0]-y[0]||x[1]-y[1]).map(x=>x[2])}
const isImageFile=f=>String((f&&f.content_type)||"").startsWith("image/")
 ||/\.(png|jpe?g|gif|webp|bmp)$/i.test(String((f&&f.name)||""));
const isVideoFile=f=>String((f&&f.content_type)||"").startsWith("video/")
 ||/\.(mp4|webm|mov|mkv|m4v)$/i.test(String((f&&f.name)||""));
const isAudioFile=f=>String((f&&f.content_type)||"").startsWith("audio/")
 ||/\.(mp3|wav|m4a|ogg|flac|aac|opus)$/i.test(String((f&&f.name)||""));
function fileCard(f){
 /* Muse 资料卡:顶部预览区(视频/音频内嵌播放、图片、文档摘录),
    底部图标+文件名+类型·大小+预览/下载按钮;点卡片右侧大预览 */
 const kind=isVideoFile(f)?"video":isAudioFile(f)?"audio":isImageFile(f)?"image":"doc";
 const badge=kind==="video"&&/\.mp4$/i.test(f.name||"")?"🎬 成片 · ":"";
 return `<div class="filecard musecard ${kind}card" data-preview="${esc(f.id)}" data-name="${esc(f.name)}" title="点击在右侧预览">
  <div class="filecard-doc ${kind}doc" data-excerpt="${esc(f.id)}"><span class="muted">${kind==="video"?"成片加载中…":"预览加载中…"}</span></div>
  <div class="filecard-meta"><div class="fileicon">${esc(fileExt(f.name))}</div>
   <div style="min-width:0;flex:1"><div class="filecard-name">${badge}${esc(f.name)}</div>
   <div class="muted">${esc(fileExt(f.name))}${f.size?" · "+fmtSize(f.size):""}</div></div>
   <button class="cardbtn" data-preview="${esc(f.id)}" data-name="${esc(f.name)}" title="右侧预览">预览</button>
   <button class="cardbtn" data-dlfile="${esc(f.id)}" title="下载">下载</button>
  </div></div>`}
function artRowHtml(arts,taskId){
 /* 产物横排卡:附在对话框每个任务最后,横向滑动看;查看所有开弹窗网格看全 */
 if(!arts||!arts.length)return "";
 return `<div class="artrow-wrap"><div class="artrow-head">
  <span class="artrow-title">产物 · ${arts.length}</span>
  ${arts.length>1?`<button class="artall" data-artall="${esc(taskId||"")}">查看所有 ›</button>`:""}
  </div><div class="artrow">${arts.map(a=>fileCard(a.file)).join("")}</div></div>`}
function openArtAll(taskId){const t=taskMap[taskId];
 const arts=dedupeArts(((t&&t.artifacts)||[]).filter(a=>a.role!=="input"));
 $("artTitle").textContent="全部产物 · "+arts.length;
 $("artGrid").innerHTML=arts.length?arts.map(a=>fileCard(a.file)).join("")
  :'<div class="muted">这个任务还没有产物</div>';
 $("artModal").style.display="flex";fillExcerpts($("artGrid"))}
function tableHtml(rows){if(!rows||!rows.length)return '<span class="muted">空表格</span>';
 return `<table class="pvtable"><thead><tr>${rows[0].map(c=>"<th>"+esc(c)+"</th>").join("")}</tr></thead><tbody>`+
 rows.slice(1).map(r=>"<tr>"+r.map(c=>"<td>"+esc(c)+"</td>").join("")+"</tr>").join("")+"</tbody></table>"}
function previewHtml(data,excerpt){const t=data.truncated?'<div class="muted">（已截断预览，下载看全文）</div>':"";
 if(data.kind==="image")return `<img alt="${esc(data.file.name)}" src="${data.stream_url||data.data_url}">`;
 if(data.kind==="audio")return `<audio controls preload="metadata" style="width:100%" src="${data.stream_url||data.data_url}"></audio>`;
 if(data.kind==="video")return `<video controls preload="metadata" playsinline style="width:100%;max-height:62vh;border-radius:10px;background:#000" src="${data.stream_url||data.data_url}"></video>`;
 if(data.kind==="table")return tableHtml(excerpt?(data.rows||[]).slice(0,8):data.rows);
 if(data.kind==="pdf")return excerpt?'<span class="muted">PDF 文档，点击右侧预览</span>'
  :`<iframe title="PDF预览" src="${data.data_url}"></iframe>`;
 if(data.kind==="html")return excerpt?mdRender(String(data.text||"").replace(/<[^>]+>/g," ").slice(0,600))
  :`<iframe title="HTML预览" sandbox srcdoc="${esc(data.text||"")}"></iframe>`+t;
 if(data.kind==="text")return mdRender(excerpt?String(data.text||"").slice(0,900):data.text)+t;
 return `<div>${esc(data.error||"该文件类型不支持内嵌预览")}（${esc(data.file.content_type||"")}，${fmtSize(data.file.size)}），请下载查看。</div>`}
async function fillExcerpts(root){for(const el of root.querySelectorAll("[data-excerpt]")){
 const id=el.dataset.excerpt;
 if(el.dataset.filled)continue;
 if(excerptCache.has(id)){el.innerHTML=excerptCache.get(id);el.dataset.filled="1";continue}
 excerptCache.set(id,'<span class="muted">预览加载中…</span>');
 const{ok,data}=await api("GET","/files/"+id+"/preview");
 const html=!ok||!data.ok?'<span class="muted">预览不可用，点击查看</span>':previewHtml(data,true);
 excerptCache.set(id,html);
 root.querySelectorAll(`[data-excerpt="${CSS.escape(id)}"]`).forEach(x=>{
  if(!x.dataset.filled){x.innerHTML=html;x.dataset.filled="1"}})}}

/* Muse式任务过程面板 */
const RUNNING_STATES=["created","planning","running","checking"];
const isRunning=st=>RUNNING_STATES.includes(st);
function stateBadge(t){const st=t?t.state:"";
 const label=isRunning(st)?"进行中":(STATE_CN[st]||st);
 const cls=isRunning(st)?"":st;
 return `<span class="runbadge ${esc(cls)}"><span class="pulse"></span>${esc(label)}<span class="durTick">${taskDur(t)?" · "+taskDur(t):""}</span></span>`}
const cleanGoal=g=>{let s=String(g||"");if(s.includes("任务:"))s=s.split("任务:").pop();
 return s.replace(/^\[[^\]]*\]\s*/,"").trim()||s};
const fmtClock=ts=>ts?new Date(ts*1000).toLocaleTimeString([],{hour:"2-digit",minute:"2-digit",second:"2-digit"}):"";
/* Muse图二左栏简洁标题:动词+相对路径/文件名,不带步号/绝对路径/时间/耗时 */
const baseName=p=>String(p||"").split(/[\\/]/).filter(Boolean).pop()||String(p||"");
const relPath=p=>{const s=String(p||"");
 const m=s.match(/(agent_runtime\/\S+|workspace\/\S+|tests\/\S+|docs\/\S+)$/);
 return m?m[1]:baseName(s)};
const shortShellTitle=cmd=>{const c=String(cmd||"").trim();
 let m=c.match(/python3?\s+(?:-u\s+)?(\S+\.py)/);if(m)return "运行 "+baseName(m[1]);
 if(/\b(?:grep|rg)\b/.test(c)){m=c.match(/([\w./-]+\.(?:py|js|ts|md|json|html|css|sh))\b/);
  return "检查 "+(m?baseName(m[1]):"代码")}
 m=c.match(/\bsed\b[^|;]*?([\w./-]+\.[a-z]{1,5})\b/);if(m)return "读取 "+baseName(m[1]);
 m=c.match(/\bcat\s+(\S+)/);if(m)return "读取 "+baseName(m[1]);
 if(/^ls\b/.test(c))return "查看目录";
 if(/\b(uname|uptime|free|df|ps|ip|ss|systemctl)\b/.test(c))return "查看主机状态";
 if(/pip\s+install/.test(c))return "安装依赖";
 return "运行命令"+(c?" "+c.split(/\s+/)[0].slice(0,40):"")};
function timelineItems(t){
 const items=[];
 (t.log||[]).forEach(x=>items.push({ts:x.ts,minor:true,cls:x.to==="done"?"ok":x.to==="failed"?"bad":
   isRunning(x.to)?"now":"",title:"进入"+(STATE_CN[x.to]||x.to),short:"进入"+(STATE_CN[x.to]||x.to),
   detail:x.from?"自 "+(STATE_CN[x.from]||x.from):""}));
 (t.decision_sheets||[]).forEach((d,i)=>items.push({ts:d.created,minor:true,cls:"",
   title:"决策单 #"+(d.round||i+1)+(d.kind==="escalation"?"（失败升级裁决）":""),
   short:d.kind==="escalation"?"失败升级裁决":d.kind==="supervision"?("大脑验收"+(d.verdict==="revise"?"未通过打回":d.verdict==="accept"?"通过":d.verdict==="partial"?"部分完成":"未验收")):"制定执行计划",
   detail:[d.decision_model,d.decision].filter(Boolean).join(" · ")}));
 (t.execution_reports||[]).forEach((r,i)=>items.push({ts:r.created,minor:true,cls:r.ok?"ok":"bad",
   title:"执行回传 #"+(r.attempt||i+1)+(r.ok?" ✓":" ✗"),short:r.ok?"执行回传":"执行失败回传",
   detail:[r.executor_model,r.note||r.error].filter(Boolean).join(" · ").slice(0,180)}));
 /* 实时动作:live_steps 与最终 steps 合并去重(同 step+kind 取信息更全的一条) */
 const _byKey={};
 [...(t.live_steps||[]),...(((t.result&&t.result.result)||{}).steps||[])].forEach(x=>{
   const k=(x.step||"")+"|"+(x.kind||"tool");
   if(!_byKey[k]||JSON.stringify(x).length>=JSON.stringify(_byKey[k]).length)_byKey[k]=x});
 const steps=Object.values(_byKey).sort((a,b)=>((a.started_ts||a.ts||0)-(b.started_ts||b.ts||0)));
 steps.forEach(x=>{const a=x.args||{},d=x.detail||{};
   const runningStep=x.phase==="start"||(x.ok===undefined&&isRunning(t.state));
   const dur=x.duration_ms!=null?(x.duration_ms>=1000?(x.duration_ms/1000).toFixed(1)+"s":x.duration_ms+"ms")
     :runningStep&&x.started_ts?Math.max(0,Math.round(Date.now()/1000-x.started_ts))+"s…":"";
   if(x.kind==="interject"){items.push({ts:x.started_ts||x.ts,cls:"now",icon:"✎",
     title:`第${x.step}步 · ${x.summary||"用户插话"}`,short:"用户插话",cmd:"",
     result:"已注入执行模型,下一步按此调整。",detail:String(x.summary||"")});return}
   if(x.kind==="model"){items.push({ts:x.started_ts||x.ts,minor:!runningStep,
     cls:x.ok===false?"bad":runningStep?"now":"ok",icon:"◌",
     title:`第${x.step}步 · ${runningStep?"等待执行模型决定下一步":(x.summary||"执行模型已回复")}${dur?" · "+dur:""}`,
     short:runningStep?"正在决定下一步":"决定下一步动作",
     cmd:"",result:runningStep?"模型正在生成下一步动作,完成后这里立刻显示要跑的命令/要改的文件。":String(x.summary||""),
     detail:runningStep?"等待模型…":String(x.summary||"")});return}
   const cmd=x.tool==="shell"?(Array.isArray(a.command)?a.command.join(" "):String(a.command||""))
     :a.path?String(a.path):a.query?("「"+a.query+"」"+(a.path?" @ "+a.path:"")):a.url?String(a.url)
     :a.job_id?String(a.job_id):"";
   const verb={write_file:"写入文件",edit_file:"修改文件",read_file:"读取文件",list_dir:"查看目录",
     search_code:"搜索代码",shell:"运行命令",browser_fetch:"抓取网页",inspect_image:"查看图片",
     transcribe_audio:"转写音频",process_list:"查看进程",process_kill:"终止进程"}[x.tool]||x.tool||"工具";
   const argNote=[a.content_chars!=null?("内容 "+a.content_chars+" 字/"+(a.content_lines||0)+" 行"):"",
     a.old_chars!=null?("替换 "+a.old_chars+"→"+(a.new_chars||0)+" 字"):"",
     a.cwd?("cwd "+a.cwd):"",a.timeout?("超时 "+a.timeout+"s"):""].filter(Boolean).join(" · ");
   const out=[x.summary||"",d.stdout_tail?("stdout:\n"+d.stdout_tail):"",
     d.stderr_tail?("stderr:\n"+d.stderr_tail):"",
     d.hits_head&&d.hits_head.length?("命中:\n"+d.hits_head.join("\n")):"",
     d.items_head&&d.items_head.length?("目录项: "+d.items_head.join("、")):"",
     d.error&&d.error!==x.summary?("错误: "+d.error):""].filter(Boolean).join("\n");
   const short=x.tool==="shell"?shortShellTitle(cmd)
    :a.query?verb+"「"+String(a.query).slice(0,40)+"」"
    :a.path?verb+" "+relPath(a.path)
    :a.url?verb+" "+String(a.url).replace(/^https?:\/\//,"").split("/")[0]
    :verb;
   items.push({ts:x.started_ts||x.ts,cls:x.ok===false?"bad":x.ok===true?"ok":"now",
    icon:["write_file","edit_file"].includes(x.tool)?"▤":x.ok===false?"✕":"✓",
    tool:x.tool,verb,short,args:a,det:d,dur,ok:x.ok,summary:x.summary||"",
    title:`第${x.step||""}步 · ${verb}${cmd?" "+cmd.split("\n")[0].slice(0,120):""}${x.ok===false?" ✗":x.ok===true?" ✓":" …"}${dur?" · "+dur:""}`,
    cmd:[cmd,argNote].filter(Boolean).join("\n"),result:out,
    detail:[cmd,argNote,x.summary].filter(Boolean).join(" · ").slice(0,300)})});
 (t.followups||[]).forEach(f=>items.push({ts:f.created,cls:f.state==="queued"?"now":"",icon:"✎",
   title:"追问"+(f.state==="queued"?"排队中":""),short:"用户追问",
   detail:String(f.text||"").slice(0,120)}));
 return items.sort((a,b)=>(a.ts||0)-(b.ts||0))}
/* Muse图二右栏叙述:一段话说清在哪做了什么,结果列要点,原始命令折叠备查 */
function stepNarrative(x){
 const a=x.args||{},d=x.det||{},cs=v=>`<code>${esc(v)}</code>`;
 const lines=[];
 const pushLines=(txt,pre)=>String(txt||"").split("\n").filter(z=>z.trim()).slice(0,12)
   .forEach(z=>lines.push((pre||"")+z.trim().slice(0,220)));
 let para="",resHead="结果：",closing="";
 if(x.tool==="shell"){
  para=`${a.cwd?"在 "+cs(a.cwd)+" 目录下":""}执行 ${cs(String(a.command||"").slice(0,600))}，并记录退出码与输出。`;
  resHead=`结果（退出码 ${d.exit_code??(x.ok?"0":"—")}${x.dur?"，"+x.dur:""}${d.cwd?"，工作目录 "+esc(d.cwd):""}）：`;
  pushLines(d.stdout_tail);pushLines(d.stderr_tail);
  closing=x.ok===false?"命令未成功完成，错误输出已记录在上方，后续步骤会据此调整。":"命令已执行完成，输出已记录在上方。";
 }else if(x.tool==="write_file"||x.tool==="edit_file"){
  para=x.tool==="write_file"
   ?`把内容写入 ${cs(relPath(a.path))}${a.content_chars!=null?"（"+a.content_chars+" 字 / "+(a.content_lines||0)+" 行）":""}，文件落盘后后续步骤可直接引用。`
   :`修改 ${cs(relPath(a.path))}${a.old_chars!=null?"，替换 "+a.old_chars+" → "+(a.new_chars||0)+" 字":""}。`;
  if(x.summary)lines.push(x.summary);
  closing=x.ok===false?"这次写入未成功，原因已记录，后续会换路重试。":"文件已保存，可在产物 / 资料中心查看。";
 }else if(x.tool==="read_file"){
  para=`读取 ${cs(relPath(a.path))} 的内容${d.content_chars!=null?"（"+d.content_chars+" 字）":""}，作为后续判断的依据。`;
  if(x.summary)lines.push(x.summary);
  closing="内容已读入上下文，后续步骤据此继续。";
 }else if(x.tool==="list_dir"){
  para=`查看目录 ${cs(a.path||".")} 里有哪些文件。`;
  (d.items_head||[]).slice(0,12).forEach(z=>lines.push(z));
  closing=x.summary?esc(x.summary):"目录清单已记录。";
 }else if(x.tool==="search_code"){
  para=`在 ${cs(a.path?relPath(a.path):"工作区域")} 搜索 ${cs(a.query||"")}，定位相关代码。`;
  (d.hits_head||[]).slice(0,8).forEach(z=>lines.push(String(z).slice(0,220)));
  closing=d.hits!=null?`共命中 ${d.hits} 处，以上为前几处位置。`:"搜索已完成。";
 }else if(x.tool){
  para=`${esc(x.verb||"执行工具")}${a.path?" "+cs(relPath(a.path)):a.url?" "+cs(a.url):""}。`;
  if(x.summary)lines.push(x.summary);
  pushLines(d.stdout_tail);pushLines(d.stderr_tail);
  if(d.transcript_head)lines.push(d.transcript_head);
  if(d.description)lines.push(d.description);
  closing=x.ok===false?"这一步未成功，原因已记录。":"这一步已完成。";
 }else{
  para=esc(x.detail||x.result||"（无详情）");
 }
 if(d.error&&x.ok===false&&!lines.some(z=>z.includes(d.error)))lines.push("错误："+d.error);
 return `<div class="stepNarr"><h3>${esc(x.short||x.title)}</h3>
  <p>${para}</p>
  ${lines.length?`<p class="resHead">${resHead}</p><ul class="stepLines">${lines.map(z=>`<li>${esc(z)}</li>`).join("")}</ul>`:""}
  ${closing?`<p>${closing}</p>`:""}
  ${x.cmd||x.result?`<details><summary>原始命令与输出</summary>
    ${x.cmd?`<div class="muted" style="margin-top:8px">命令 / 目标</div><div class="stepCmd">${esc(x.cmd)}</div>`:""}
    ${x.result?`<div class="muted">结果</div><div class="stepCmd">${esc(x.result)}</div>`:""}</details>`:""}
 </div>`}
function timelineHtml(t){const items=timelineItems(t);
 if(!items.length)return '<div class="muted" style="margin-top:8px">暂无过程记录</div>';
 return `<div class="timeline">${items.map((x,i)=>
  `<div class="tlitem ${x.cls}${i===items.length-1&&isRunning(t.state)?" now":""}">
   <b>${esc(x.title)}</b><span class="tltime">${fmtClock(x.ts)}</span>
   ${x.detail?`<div class="tldetail">${esc(x.detail)}</div>`:""}</div>`).join("")}</div>`}
function subagentListHtml(t){const sa=t&&t.subagents;if(!sa||!sa.cards||!sa.cards.length)return "";
 return `<div style="margin-top:12px"><b style="font-size:13px;color:#555">子智能体 ${String(sa.total).padStart(2,"0")} · ${sa.done}/${sa.total} 已完成</b>
  <div class="sublist">${sa.cards.map(c=>`<button class="subrow" data-opentask="${esc(c.child_task_id)}">
   <span class="subava">${esc((c.title||"子").slice(0,1))}</span>
   <span style="flex:1;min-width:0"><b style="font-size:13px">${esc(c.title)}</b><br>
   <span class="muted">${esc(String(c.goal||"").slice(0,60))}${c.note?" · "+esc(c.note.slice(0,60)):""}</span></span>
   ${stateBadge({state:c.state,log:[]})}</button>`).join("")}</div></div>`}
let detailTaskId=null,detailStep=-1,detailSig="";
async function openTaskDetail(id){detailTaskId=id;detailStep=-1;detailSig="";renderTaskDetail();
 if(!taskMap[id]){const{ok,data}=await api("GET","/tasks/"+encodeURIComponent(id));
  if(ok&&data.task){taskMap[id]=data.task;detailSig="";renderTaskDetail()}}}
function closeTaskDetail(){detailTaskId=null;detailSig="";$("taskModalOverlay").style.display="none"}
/* 今天活动点开:关联任务进任务窗口实时跟踪;文件/其它进活动详情窗口(左记录右摘要) */
function openActivityDetail(a){if(!a)return;
 if(a.task_id)return openTaskDetail(a.task_id);
 detailTaskId=null;const ov=$("taskModalOverlay"),el=$("taskModal");el._detailFor=null;ov.style.display="flex";
 const rel=todayData.filter(x=>x.target&&x.target===a.target).slice().reverse();
 const bad=a.result&&a.result!=="ok";
 el.innerHTML=`<div id="taskModalHead">
   <div style="display:flex;gap:8px;align-items:center">
   <span class="runbadge ${bad?"failed":"done"}"><span class="pulse"></span>${bad?"异常":"已完成"}</span>
   <span style="flex:1"></span>
   <button id="taskDetailClose" title="关闭" style="border:none;background:#f2f2f5;border-radius:50%;width:32px;height:32px;cursor:pointer">✕</button></div>
   <div class="goal">${esc(a.file_name||ACT_NAMES[a.action]||a.action)}</div></div>
  <div id="taskModalBody"><div id="taskSteps">
   ${(rel.length?rel:[a]).map(x=>`<div class="stepitem ${x.result&&x.result!=="ok"?"bad":"ok"}">
     <span class="sic">${x.result&&x.result!=="ok"?"✕":"✓"}</span>
     <span class="stitle">${esc(ACT_NAMES[x.action]||x.action)}</span></div>`).join("")}
   </div><div id="taskSummary"><h3>摘要</h3>
   <div style="white-space:pre-wrap;line-height:1.7;font-size:14.5px">${esc(a.detail||"（无详情）")}</div>
   <div class="metagrid" style="max-width:520px">
    <div><span class="k">类型</span><br>${esc(ACT_NAMES[a.action]||a.action)}</div>
    <div><span class="k">时间</span><br>${new Date(a.ts*1000).toLocaleString()}</div>
    <div><span class="k">结果</span><br>${bad?esc(a.result):"正常"}</div></div>
   ${a.file_id?`<div style="margin-top:14px"><button data-preview="${esc(a.file_id)}" data-name="${esc(a.file_name||"")}">预览文件</button></div>`:""}
   </div></div>`;
 $("taskDetailClose").onclick=closeTaskDetail;fillExcerpts(el)}
let detailLiveCount=0;
function tickTaskDur(el,t){const tick=el.querySelector("#taskHeadBadge .durTick");
 if(!tick||!t)return;
 const ts=(t.log||[]).map(x=>x.ts).filter(Boolean);
 const dur=isRunning(t.state)&&ts.length?fmtDur(Math.max(0,Date.now()/1000-Math.min(...ts))):taskDur(t);
 const txt=dur?" · "+dur:"";if(tick.textContent!==txt)tick.textContent=txt}
function renderTaskDetail(){const ov=$("taskModalOverlay"),el=$("taskModal");
 if(!detailTaskId)return;
 const t=taskMap[detailTaskId]||allTasks.find(x=>x.id===detailTaskId);
 ov.style.display="flex";
 if(!t){if(el._detailFor!=="none"){el._detailFor="none";
   el.innerHTML='<div style="padding:28px" class="muted">任务不存在或已切换空间</div>'}return}
 /* 增量渲染:骨架只建一次;签名只含真实内容变化(旧版含每秒时间戳,
    运行中每秒整窗 innerHTML 重建,左栏步项入场动画整列重播=一直闪动)。
    时长每秒只改徽章文本节点,不重绘 */
 tickTaskDur(el,t);
 const sig=JSON.stringify([t.state,(t.log||[]).length,JSON.stringify(t.live_steps||[]),
   ((t.result&&t.result.result)||{}).steps?.length||0,detailStep,
   (t.artifacts||[]).length,t.used_calls,(t.decision_sheets||[]).length,
   (t.execution_reports||[]).length,(t.followups||[]).length,
   JSON.stringify((t.subagents||{}).cards||[])]);
 if(sig===detailSig&&el._detailFor===t.id)return;detailSig=sig;
 if(el._detailFor!==t.id){el._detailFor=t.id;detailLiveCount=0;
  el.innerHTML=`<div id="taskModalHead">
   <div style="display:flex;gap:8px;align-items:center"><span id="taskHeadBadge"></span><span id="taskLiveTag"></span><span style="flex:1"></span>
   <button id="taskDetailClose" title="关闭" style="border:none;background:#f2f2f5;border-radius:50%;width:32px;height:32px;cursor:pointer">✕</button></div>
   <div class="goal" id="taskGoal"></div></div>
  <div id="taskModalBody"><div id="taskSteps"></div><div id="taskSummary"></div></div>`;
  $("taskDetailClose").onclick=closeTaskDetail}
 setHTML($("taskHeadBadge"),stateBadge(t));tickTaskDur(el,t);
 setHTML($("taskLiveTag"),isRunning(t.state)?'<span class="liveTag">● 实时跟踪中</span>':"");
 const goalEl=$("taskGoal"),goalTxt=cleanGoal(t.goal);
 if(goalEl.textContent!==goalTxt)goalEl.textContent=goalTxt;
 const arts=dedupeArts((t.artifacts||[]).filter(a=>a.role!=="input"));
 const res=(t.result&&t.result.result)||{};
 const note=String(res.conclusion||res.output_excerpt||res.note||res.path||res.error||"").slice(0,6000).replace(/非法状态流转[^\n]*/g,"已完成,详细过程见任务详情。");
 const items=timelineItems(t);
 const icon=x=>x.icon||(x.cls==="ok"?"✓":x.cls==="bad"?"✕":x.cls==="now"?"◌":"○");
 const major=items.map((x,i)=>[x,i]).filter(([x])=>!x.minor);
 const shown=major.length?major:items.map((x,i)=>[x,i]);
 /* 左栏 keyed 复用:没变的步节点不重建(滚动/hover/动画都不动),
    只有新步 append 带 .fresh 入场;选中态只切换 class */
 const subHtml=subagentListHtml(t);
 const stepItems=[`<button class="stepitem${detailStep<0?" sel":""}" data-step="-1">
   <span class="sic">▤</span><span class="stitle">摘要</span></button>`,
  ...shown.map(([x,i])=>`<button class="stepitem ${x.cls}${detailStep===i?" sel":""}" data-step="${i}">
   <span class="sic">${icon(x)}</span><span class="stitle">${esc(x.short||x.title)}</span></button>`),
  ...(isRunning(t.state)?[`<div class="stepitem now"><span class="sic">◌</span><span class="stitle">正在生成…</span></div>`]:[]),
  ...(subHtml?[subHtml]:[])];
 const st=$("taskSteps"),_oldSteps=[...st.children],_prevStepCount=_oldSteps.length;
 stepItems.forEach((html,i)=>{
  const norm=html.replace(' sel"','"'),cur=_oldSteps[i];
  if(cur&&cur._norm===norm){cur.classList.toggle("sel",/class="[^"]*\bsel\b/.test(html));return}
  const tpl=document.createElement("template");tpl.innerHTML=html.trim();
  const node=tpl.content.firstElementChild;if(!node)return;node._norm=norm;
  if(cur)st.replaceChild(node,cur);
  else{node.classList.add("fresh");st.appendChild(node)}});
 while(st.children.length>stepItems.length)st.lastElementChild.remove();
 if(isRunning(t.state)&&detailStep<0&&stepItems.length>_prevStepCount)
  st.scrollTop=st.scrollHeight;  // 有新步才跟随到底,不打扰回看
 const sel=detailStep>=0&&detailStep<items.length?items[detailStep]:null;
 /* 实时动作流:右栏默认就逐步显示每步工具/命令/文件/结果,不用点左栏才看得到 */
 const liveItems=items.filter(x=>/^第\d+步/.test(x.title));
 const cur=liveItems[liveItems.length-1];
 const mkFeed=freshFrom=>liveItems.length?`<h3 style="margin-top:22px;font-size:16px">实时动作（${liveItems.length}）</h3>`+
   liveItems.map((x,ri)=>{const i=items.indexOf(x);return `<button class="liveRow${ri>=freshFrom?" fresh":""}" data-step="${i}">
     <span class="sic">${x.icon||"✓"}</span><span style="min-width:0">${esc(x.short||x.title)}
     ${x.summary?`<br><span class="lsub">${esc(String(x.summary).slice(0,120))}</span>`:""}</span></button>`}).join("")
  :(isRunning(t.state)?'<div class="muted" style="margin-top:14px">实时动作：等待第一步动作…（决策/模型生成中,开始跑命令或改文件后这里逐步显示）</div>':"");
 const curLine=isRunning(t.state)&&cur?`<p class="muted">当前动作：${esc(cur.short||cur.title)}</p>`:"";
 const buildSummary=freshFrom=>(sel?stepNarrative(sel)
  :`<h3>摘要</h3>${curLine}
   ${note?`<div class="resultline">${mdRender(note)}</div>`:(isRunning(t.state)?'<div class="muted">执行中,结果完成后显示在这里;下方实时动作逐步更新。</div>':'<div class="muted">暂无结果摘要</div>')}
   ${mkFeed(freshFrom)}
   <div class="metagrid" style="max-width:520px">
    <div><span class="k">决策模型</span><br>${esc(t.decision_model||"未绑定")}</div>
    <div><span class="k">执行模型</span><br>${esc(t.executor_model||"复用决策")}</div>
    <div><span class="k">步数预算（非费用）</span><br>${t.used_calls||0}/${t.budget_calls?t.budget_calls+" 步":"不限"}</div>
    <div><span class="k">升级裁决</span><br>${t.escalations||0} 次</div>
    <div><span class="k">真实用量（供应商返回）</span><br>${t.usage&&t.usage.known_calls?`${t.usage.total_tokens} tokens（入 ${t.usage.input_tokens} / 出 ${t.usage.output_tokens}，${t.usage.known_calls} 次）`:"未知（供应商未返回）"}</div>
    <div><span class="k">推理强度</span><br>自动·${({low:"低",medium:"中",high:"高"})[(t.reasoning||{}).level]||"中"}${t.reasoning?`（${t.reasoning.score}分${t.reasoning.reasons&&t.reasoning.reasons.length?" · "+esc(t.reasoning.reasons.join("、")):""}）`:""}</div></div>
   ${artRowHtml(arts,t.id)}`)
  +`<div style="margin-top:18px;display:flex;gap:6px;flex-wrap:wrap">
     ${isRunning(t.state)?`<button class="danger" data-stop="${esc(t.id)}">停止</button>`:""}
     ${t.state==="awaiting_approval"?taskActions(t):""}
     ${["done","failed","stopped"].includes(t.state)?`<button data-tact="retry" data-id="${esc(t.id)}">重试</button>
      <button data-tact="append" data-id="${esc(t.id)}">追加要求</button>`:""}
    </div>`;
 /* 右栏内容没变不碰 DOM;变了才重建且保留滚动与原始输出展开态,
    新实时行才带 .fresh(签名用无 fresh 版,避免下一轮误判变化) */
 const sumEl=$("taskSummary"),summaryPlain=buildSummary(Infinity);
 if(sumEl._lastHtml!==summaryPlain){
  const _top=sumEl.scrollTop,_det=sumEl.querySelector("details"),_detOpen=_det&&_det.open;
  sumEl._lastHtml=summaryPlain;sumEl.innerHTML=buildSummary(detailLiveCount);
  if(_detOpen){const d2=sumEl.querySelector("details");if(d2)d2.open=true}
  sumEl.scrollTop=_top;fillExcerpts(sumEl)}
 detailLiveCount=liveItems.length}
document.addEventListener("keydown",e=>{if(e.key==="Escape"&&$("taskModalOverlay").style.display==="flex")closeTaskDetail()});
function taskBlock(t,fallback){const st=t?t.state:(fallback.state||"");
 const running=["created","planning","running","checking"].includes(st);
 const res=(t&&t.result&&t.result.result)||(fallback.meta&&fallback.meta.result)||{};
 const note=String(res.conclusion||res.output_excerpt||res.note||res.path||res.error||"").slice(0,4000).replace(/非法状态流转[^\n]*/g,"已完成,详细过程见任务详情。");
 const dur=taskDur(t);
 const head=st==="done"?`已完成${dur?" "+dur:""}`:st==="failed"?"已失败":st==="stopped"?"已停止":
  running?(STATE_CN[st]||"执行中")+"…":(STATE_CN[st]||st);
 const arts=dedupeArts(((t&&t.artifacts)||[]).filter(a=>a.role!=="input"));
 const genericNote=arts.length&&/已产出|产物.*已生成|已生成.*产物|已存入文件区/.test(note);
 const showNote=["done","partial","failed"].includes(st)&&note&&!genericNote;
 /* 对话瘦身:只留状态一行+结果+产物;过程/目标/模型在任务页签详情 */
 const tlItems=t?timelineItems(t):[];const latest=tlItems[tlItems.length-1];
 return `<div class="card taskblock">
  <div class="taskhead">${t?stateBadge(t):`<span class="stdot ${esc(st)}"></span><span>${esc(head)}</span>`}
   ${running?`<span class="muted" data-liveact="${esc(t?t.id:"")}" style="flex:1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${esc((t&&t.current_activity)||(latest&&(latest.short||latest.title))||"")}</span>`:""}
   ${running&&t?`<button class="danger" data-stop="${esc(t.id)}">停止</button>`:""}
   ${t?`<button data-opentask="${esc(t.id)}" style="border:none;background:none;color:#8a8f98">查看详情 ›</button>`:""}
  </div>
  ${st==="awaiting_approval"&&t?`<div class="resultline">需要你批准后继续。 ${taskActions(t)}
   <button class="danger" data-stop="${esc(t.id)}">停止</button></div>`:""}
  ${showNote?`<div class="resultline">${mdRender(note)}</div>`:""}
  ${t?subagentListHtml(t):""}
  ${running?`<div class="muted" style="margin-top:8px;font-size:12.5px">普通提问直接回答(任务后台继续跑);改方向/纠错直接发送即插话下一步生效;说「停」即停,另起一件以「新任务:」开头。</div>`:""}
  ${artRowHtml(arts,t?t.id:"")}
 </div>`}
let _chatBusy=false,_chatAgain=false;
async function refreshChat(){if(_chatBusy){_chatAgain=true;return}
 _chatBusy=true;try{await _refreshChat()}finally{_chatBusy=false;
  if(_chatAgain){_chatAgain=false;refreshChat()}}}
async function _refreshChat(){const t=await api("GET","/tasks"+wsq());
 if(t.ok){taskStates={};taskMap={};allTasks=t.data.tasks;
  t.data.tasks.forEach(x=>{taskStates[x.id]=x.state;taskMap[x.id]=x});
  const c=t.data.counts||{};
  if($("cntTasks"))$("cntTasks").textContent=c.running?c.running+" 运行中":"";
  }
 const{ok,data}=await api("GET","/chat"+wsq());if(!ok)return;
 const el=$("chat"),near=el.scrollHeight-el.scrollTop-el.clientHeight<140;
 const seen=new Set();msgMap={};data.messages.forEach(m=>msgMap[m.id]=m);
 /* 思考头像状态卡:有规划/执行中任务时显示 */
 const act=allTasks.find(t=>["created","planning"].includes(t.state))
   ||allTasks.find(t=>["running","checking"].includes(t.state));
 const tc=$("thinkingCard");
 if(act){const thinking=["created","planning"].includes(act.state);
  tc.style.display="block";
  const _pr=(sidebarData&&sidebarData.profile)||{};
  setHTML(tc,`<div class="thinkcard muse"><div class="thinkwho">
   <div class="thinkavatar">${avatarHtml(_pr)}</div>
   <div class="thinkname">${esc(_pr.name||"模块化 Agent")}</div></div>
   <div class="thinkstatus"><b>${thinking?"思考中":"执行中"}…</b>
   <div class="muted" id="thinkStatusText" data-task="${esc(act.id)}" style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${esc(act.current_activity||(sidebarData&&sidebarData.activity&&sidebarData.activity.task_id===act.id&&sidebarData.activity.text)||act.goal)}</div></div>
   <span style="flex:1"></span><button class="danger" data-stop="${esc(act.id)}">停止</button></div>`)}
 else{tc.style.display="none";setHTML(tc,"")}
 /* 输入框提示细化:执行中直接插话/待批准/空闲各说清怎么发 */
 const _await=allTasks.find(t=>t.state==="awaiting_approval");
 $("goal").placeholder=act
  ?"任务执行中:普通提问直接回答;改方向/纠错(如「改成…」)才插话下一步生效;说「停」即停,另起一件以「新任务:」开头(回车发送,Shift+回车换行)"
  :_await?"有任务等你批准:点卡片上的批准/拒绝,或直接发送补充要求;另起一件以「新任务:」开头"
  :"今天帮你做些什么?想了解、调整直接聊,要做成什么也直说,我会自己判断聊天还是动手(回车发送,Shift+回车换行,Ctrl+V 粘贴附件,可拖拽上传)";
 /* 图片气泡只显图片本身、编号不显示;图1-9 按上传顺序默认,编号只进后端附件上下文供模型对应 */
 const tools=m=>`<div class="msgtools"><button data-msgtask="${m.id}" title="转任务">✓ 转任务</button><button data-msgcopy="${m.id}" title="复制">⧉</button><button data-msgspeak="${m.id}" title="朗读">🔊</button><button data-msgmenu="${m.id}" title="更多">…</button></div><div class="msgmenu" id="msgmenu-${m.id}"><button data-msgquote="${m.id}">引用到输入框</button><button data-msgmemory="${m.id}">提炼为记忆候选</button></div>`;
 /* 任务完成自动在对话末尾返回产物卡:artifact_card 按完成时刻位置渲染,
    早期 task_card 不再占位(否则完成结果埋在旧位置,聊着聊着看不到) */
 const _doneTasks=new Set(data.messages.filter(m=>m.type==="artifact_card"&&m.task_id).map(m=>m.task_id));
 const _items=data.messages.length?data.messages.map(m=>{
  if(m.type==="file_card"&&m.meta&&m.meta.file){const f=m.meta.file;
   const tk=m.task_id&&taskMap[m.task_id];
   const _resend=!!(m.meta&&m.meta.resend);  /* 补发卡:同一成片再发必须再显,不去重 */
   if(!_resend&&tk&&(tk.artifacts||[]).some(a=>a.role!=="input"&&a.file&&a.file.id===f.id))return "";
   if(!_resend){if(seen.has("file:"+f.id))return "";seen.add("file:"+f.id)}
   return `<div>${fileCard(f)}</div>`}
  if(["task_card","approval_card","artifact_card"].includes(m.type)){
   if(m.type!=="artifact_card"&&m.task_id&&_doneTasks.has(m.task_id))return "";
   /* 产物卡在对话框每个任务最后:每次完成(续跑再完成)都在当时位置显,
      不被同任务旧卡去重吞掉;只吞内容完全相同的重复完成卡 */
   if(m.type==="artifact_card"){
    const _k="art:"+m.task_id+":"+(m.content||"");
    if(seen.has(_k))return "";seen.add(_k)}
   else{if(m.task_id&&seen.has(m.task_id))return "";
    if(m.task_id)seen.add(m.task_id)}
   return taskBlock(taskMap[m.task_id],{state:(m.meta&&m.meta.state)||taskStates[m.task_id]||"",content:m.content,meta:m.meta})}
  if(m.role==="user"){return `<div class="msgwrap bubble user">${tools(m)}${esc(m.content)}</div>`}
  /* 重复输出去重:连续相同助手文本只显一次(补发资料卡是file_card,不受影响) */
  const _prev=data.messages[data.messages.indexOf(m)-1];
  if(_prev&&_prev.role==="assistant"&&_prev.type==="text"&&m.type==="text"
     &&(_prev.content||"").trim()&&_prev.content===m.content)return "";
  return `<div class="msgwrap bubble assistant">${tools(m)}${mdRender(m.content)}</div>`})
  :['<div id="empty"><div class="bigavatar" style="width:56px;height:56px;margin:0 auto;background:#1c1c1e;font-size:20px">模</div><h2>和大脑说点什么</h2><p>直接说就行：想了解、想调整的就聊，要做成什么也直说，大脑会自动判断。委派的任务只留一张卡：过程收起可展开，最后给简洁结果，产物点开在右侧预览。</p></div>'];
 /* keyed 增量对账:按下标+内容签名复用旧节点,没变的图片/视频/气泡不重建 */
 const _old=[...el.children];let _changed=false;
 _items.forEach((html,i)=>{const sig=html.length+":"+html.slice(0,64)+html.slice(-64);
  const cur=_old[i];
  if(cur&&cur._sig===sig&&cur._html===html)return;
  _changed=true;const tpl=document.createElement("template");
  tpl.innerHTML=html.trim();const node=tpl.content.firstElementChild;
  if(!node)return;node._sig=sig;node._html=html;
  if(cur)el.replaceChild(node,cur);else el.appendChild(node)});
 while(el.children.length>_items.length){el.lastElementChild.remove();_changed=true}
 if(!_changed&&!near)return;
 /* 过程日志自动滚动到最新一条 */
 el.querySelectorAll("[data-proclog]").forEach(x=>x.scrollTop=x.scrollHeight);
 fillExcerpts(el);if(detailTaskId)renderTaskDetail();
 if(near)el.scrollTop=el.scrollHeight}
/* 产物右侧边栏预览 */
let previewId=null;
async function openPreview(id,name){previewId=id;$("previewPane").style.display="block";
 $("previewTitle").textContent=name||"产物预览";$("previewBody").textContent="加载中…";
 const{ok,data}=await api("GET","/files/"+id+"/preview");
 if(!ok||!data.ok){$("previewBody").textContent="预览失败:"+((data&&data.error)||"未知");return}
 $("previewTitle").textContent=data.file.name;
 $("previewBody").innerHTML=previewHtml(data,false)}
$("previewClose").onclick=()=>{$("previewPane").style.display="none";previewId=null};
$("previewDl").onclick=()=>{if(previewId)download(previewId)};
document.addEventListener("toggle",e=>{const d=e.target.closest&&e.target.closest("[data-proc]");
 if(d&&d.dataset.proc){d.open?openProc.add(d.dataset.proc):openProc.delete(d.dataset.proc);
  if(d.open){const log=d.querySelector("[data-proclog]");if(log)log.scrollTop=log.scrollHeight}}},true);
/* 右栏四页签(与空间预览一致):概览(含任务)/产物/文件/变更;中栏恒为对话 */
let sidebarData=null,engineData=null,profileDraft=null,todayData=[];
const ACT_NAMES={chat_task:"对话任务",chat_reply:"对话",intent_route:"意图路由",file_upload:"上传文件",
 file_preview:"预览文件",file_download:"下载文件",browser_fetch:"浏览网页",browser_act:"浏览器操作",task_approve:"批准任务",
 workspace_create:"新建空间",workspace_create_by_agent:"新建空间",workspace_rename:"空间改名",
 schedule_fire:"预定任务触发",followup_queue:"追问排队",followup_dispatch:"追问下发",
 work_area_add:"新增工作区域",work_area_update:"切换工作区域",task_create:"创建任务",
 task_done:"完成任务",task_failed:"任务失败",task_awaiting_approval:"任务待批准",
 profile_update:"更新头像资料",permission_pref:"切换权限",task_stop:"停止任务",
 subagents_spawn:"子代理并行",message_to_task:"消息转任务",image_generate:"生成图片",
 image_awaiting_approval:"生图待批准",provider_create:"新增供应商",provider_update:"更新供应商",
 provider_test:"测试供应商连接",organ_binding:"绑定模型",logout_revoke:"撤销令牌",
 backup_import:"导入备份",change_accept:"接受变更",change_undo:"撤销变更（回滚/解除关联）"};
function switchTab(tab){activeTab=tab;
 document.querySelectorAll("#iconTabs [data-tab]").forEach(b=>
  b.classList.toggle("active",b.dataset.tab===tab||(["artifacts","files","changes","browser"].includes(tab)&&b.dataset.tab==="overview")));
 const panes={overview:"overviewPane",security:"securityPane",identity:"identityPane",
  messages:"messagesPane",artifacts:"artifactsPane",files:"filesPane",changes:"changesPane",browser:"browserPane"};
 for(const[k,id]of Object.entries(panes))$(id).classList.toggle("on",k===tab);
 if(tab==="changes")refreshChangesPane();
 else if(tab==="files")refreshFilesPane();else if(tab==="artifacts")refreshArtifactsPane();
 else if(tab==="browser")browserStatus();
 else renderRightPanes()}
function avatarHtml(profile,cls){const av=profile&&profile.avatar;
 return av?`<img src="${esc(av)}" alt="头像">`:esc(((profile&&profile.name)||"模").slice(0,1))}
function renderRightPanes(){const d=sidebarData;if(!d)return;
 const perm=d.permission||"ask",wa=(d.work_area&&d.work_area.active)||null;
 const counts=(d.avatar&&d.avatar.counts)||{};
 setHTML($("securityPane"),`<div class="rcard"><h3>权限模式</h3>
  <button class="optRow ${perm==="ask"?"sel":""}" data-perm="ask"><span class="radio"></span>
   <span><b>敏感操作先问我</b><div class="muted">删除、发布、部署等先出批准卡；只读巡查直接跑</div></span></button>
  <button class="optRow ${perm==="full"?"sel":""}" data-perm="full"><span class="radio"></span>
   <span><b>允许完全访问</b><div class="muted">可操作工作区域外任意路径（空间数据隔离≠文件系统隔离），不反复问；灾难命令仍硬拦截；shell非沙盒</div></span></button>
  <div class="muted">切换即保存，刷新/重启不丢。</div></div>
  <div class="rcard"><h3>工作区域</h3>
   <div class="kvRow"><span class="k">当前</span><span class="v">${wa?esc(wa.name)+" · "+esc(wa.path):"未配置"}</span></div>
   <div class="kvRow"><span class="k">区域权限</span><span class="v">${wa?esc({ask:"按需批准",full:"完全访问",readonly:"只读"}[wa.permission]||wa.permission):"—"}</span></div>
   <button class="entryRow" data-openset="工作区域">管理工作区域<span class="cnt">›</span></button></div>
  <div class="rcard"><h3>待处理</h3>
   <button class="entryRow" data-goto="overview">待批准任务<span class="cnt">${counts.awaiting_approval||0}</span><span>›</span></button>
   <button class="entryRow" data-goto="changes">变更待审<span class="cnt" id="secCntChanges"></span><span>›</span></button>
   <button class="entryRow" id="healthBtn">服务健康检查<span class="cnt" id="healthRes"></span><span>›</span></button></div>`);
 const bind=(kind,label)=>{const b=(d.bindings||[]).find(x=>x.organ_kind===kind);
  return `<div class="kvRow"><span class="k">${label}</span><span class="v">${
   !b?"未绑定":b.mode==="reuse_brain"?"复用决策模型":b.mode==="tool"?"本地工具":
   esc((b.provider_name||"供应商")+" · "+(b.model||"未填模型"))}</span></div>`};
 const mem=d.memory||{confirmed:0,candidates:[]};
 setHTML($("identityPane"),`<div class="rcard"><h3>身份</h3>
   <div class="kvRow"><span class="k">名称</span><span class="v">${esc((d.profile||{}).name||"模块化 Agent")}</span></div>
   <button class="entryRow" id="identityEdit">编辑头像和名称<span class="cnt">›</span></button></div>
  <div class="rcard"><h3>模型</h3>${bind("brain","决策")}${bind("executor","执行")}${bind("image","生图")}
   <button class="entryRow" data-openset="大脑与模型">配置供应商与模型<span class="cnt">›</span></button></div>
  <div class="rcard"><h3>记忆与知识</h3>
   <div class="kvRow"><span class="k">已确认记忆</span><span class="v">${mem.confirmed} 条</span></div>
   <div class="kvRow"><span class="k">知识</span><span class="v">${d.knowledge_count||0} 条${
    Object.keys(d.knowledge_domains||{}).length?" · "+esc(Object.entries(d.knowledge_domains).map(([k,v])=>k+" "+v).join(" / ")):""}</span></div>
   <div class="kvRow"><span class="k">上下文</span><span class="v">${d.context_usage?d.context_usage.pct+"%":"—"}${d.context_compacted?" · 已自动压缩":""}</span></div>
   ${(mem.candidates||[]).length?`<h3 style="margin-top:14px">记忆候选待确认</h3>`+
    mem.candidates.map(m=>`<div class="museRow"><span class="ico">🧠</span><span class="tt">
     <div class="t1">${esc(m.content)}</div>
     <div class="t2">${esc([m.reason,m.source?"来源 "+m.source:"",
       m.conflict_with?"⚠ 与已确认记忆#"+m.conflict_with+"冲突,确认将停用旧条":""]
       .filter(Boolean).join(" · "))}</div></span>
     <button data-memact="confirm" data-id="${m.id}" data-conflict="${m.conflict_with||""}">确认</button>
     <button data-memact="reject" data-id="${m.id}">拒绝</button></div>`).join(""):""}
   <button class="entryRow" data-openset="记忆与知识">管理记忆与知识<span class="cnt">›</span></button></div>`);
 const en=engineData||{},pro=(en.proactive&&en.proactive.items)||[],
  queued=(en.queue&&en.queue.followups)||[];
 setHTML($("messagesPane"),`<div class="rcard"><h3>渠道</h3>${
   (d.channels||[]).length?(d.channels||[]).map(c=>`<div class="museRow">
    <span class="ico">${c.configured?"✓":"○"}</span><span class="tt">
    <div class="t1">${esc(c.name)}</div><div class="t2">${c.configured?"已配置":"未配置，不假装接通"}</div></span></div>`).join("")
   :'<div class="muted">暂无渠道</div>'}
   <button class="entryRow" data-openset="连接器/渠道">连接器/渠道设置<span class="cnt">›</span></button></div>
  <div class="rcard"><h3>主动跟进</h3>${pro.length?pro.map(i=>
   `<div class="museRow"><span class="ico warn">!</span><span class="tt"><div class="t1">${esc(i.text)}</div></span></div>`).join("")
   :'<div class="muted">暂无待跟进</div>'}</div>
  <div class="rcard"><h3>追问排队</h3>${queued.length?queued.map(f=>
   `<div class="museRow"><span class="ico">◷</span><span class="tt"><div class="t1">${esc(f.text)}</div></span></div>`).join("")
   :'<div class="muted">暂无排队追问</div>'}</div>`)}
async function refreshArtifactsPane(){const el=$("artifactsPane");
 const{ok,data}=await api("GET","/tasks"+wsq());
 const arts=dedupeArts(ok?(data.tasks||[]).flatMap(t=>(t.artifacts||[])
  .filter(a=>a.role!=="input").map(a=>({...a,goal:t.goal}))):[]);
 if($("cntArts"))$("cntArts").textContent=arts.length?String(arts.length):"";
 setHTML(el,arts.length?arts.map(a=>fileCard(a.file)).join("")
  :'<div class="trow muted">暂无产物。任务产出文件后会出现在这里，点开右侧预览。</div>');
 fillExcerpts(el)}
$("iconTabs").onclick=e=>{const b=e.target.closest("[data-tab]");if(b)switchTab(b.dataset.tab)};
$("right").addEventListener("click",async e=>{
 const col=e.target.closest("[data-collapse]");
 if(col){$(col.dataset.collapse).classList.toggle("closed");return}
 const go=e.target.closest("[data-goto]");if(go){switchTab(go.dataset.goto);return}
 const os=e.target.closest("[data-openset]");if(os){openSettings(os.dataset.openset);return}
 const pm=e.target.closest("[data-perm]");
 if(pm){const{ok}=await api("POST","/composer/permission",{workspace_id:workspaceId,permission:pm.dataset.perm});
  if(ok){$("permSel").value=pm.dataset.perm;localStorage.setItem("agent_permission",pm.dataset.perm);
   $("permSel").classList.toggle("full",pm.dataset.perm==="full");msg("权限已保存");refreshRight()}return}
 const ma=e.target.closest("[data-memact]");
 if(ma){const _ask=ma.dataset.conflict&&ma.dataset.memact==="confirm";
  const _f=_ask?confirm("该候选与已确认记忆冲突,确认后旧条停用。继续?"):false;
  if(_ask&&!_f)return;
  const _r=await api("POST","/memory/"+ma.dataset.id+"/"+ma.dataset.memact,{force:_f});
  if(!_r.ok)msg("记忆操作失败:"+((_r.data&&_r.data.error)||_r.status));refreshRight();return}
 if(e.target.closest("#identityEdit")){openProfile();return}
 if(e.target.closest("#healthBtn")){const h=await api("GET","/health");
  const el=$("healthRes");if(el)el.textContent=h.ok?"正常":"异常";msg(h.ok?"服务正常":"服务异常");return}});
$("rightClose").onclick=()=>document.body.classList.add("rightClosed");
/* 内置浏览器(Muse 式):右侧面板预览/阅读/前进后退,Agent 操作同浏览器 */
let _bHist=[],_bIdx=-1,_bCur=null,_bMode="preview";
async function browserStatus(){const{ok,data}=await api("GET","/browser/status");
 const el=$("browserActStatus");if(!el)return;
 el.textContent=ok&&data.playwright?"Agent 操作就绪：可点击/填表/截图（Playwright Chromium）"
  :"Agent 操作未就绪：宿主机未装 Playwright（pip install playwright && playwright install chromium）；预览/阅读可用。"}
function _bRender(){const d=_bCur;if(!d)return;
 $("browserTitle").textContent=d.title||d.final_url||"";
 $("browserUrl").value=d.final_url||"";
 $("bBack").disabled=_bIdx<=0;$("bFwd").disabled=_bIdx>=_bHist.length-1;
 const prev=_bMode==="preview"&&d.embeddable!==false;
 $("bModePreview").classList.toggle("on",prev);$("bModeRead").classList.toggle("on",!prev);
 $("browserFrame").style.display=prev?"block":"none";
 if(prev&&$("browserFrame").src!==d.final_url)$("browserFrame").src=d.final_url;
 $("browserRead").style.display=prev?"none":"block";
 $("browserRead").textContent=d.text||"（无正文）";
 $("browserStatus").textContent=d.embeddable===false
  ?(d.frame_block_reason||"站点禁止嵌入")+"，已切阅读模式；点 ↗ 在系统浏览器打开。"
  :"预览为站点原页面；阅读为抓取正文（无登录态）。";
 $("browserLinks").innerHTML=(d.links||[]).slice(0,30).map(l=>
  `<a data-burl="${esc(l.url)}">${esc(l.text||l.url)}</a>`).join("")}
async function openBrowser(url,push=true){switchTab("browser");
 document.body.classList.remove("rightClosed");
 let u=String(url||"").trim();if(!u)return;
 if(!/^https?:\/\//i.test(u)&&!/\./.test(u.split("/")[0]))
  u="https://www.bing.com/search?q="+encodeURIComponent(u);
 $("browserStatus").textContent="打开中…";
 const{ok,data}=await api("POST","/browser/fetch",{workspace_id:workspaceId,url:u});
 if(!ok||!data.ok){$("browserStatus").textContent="打开失败："+((data&&data.error)||"未知");
  $("browserFrame").style.display="none";$("browserRead").style.display="block";
  $("browserRead").textContent="";return}
 _bCur=data;
 if(push){_bHist=_bHist.slice(0,_bIdx+1);_bHist.push(data.final_url);_bIdx=_bHist.length-1}
 _bRender()}
$("browserUrl").addEventListener("keydown",e=>{if(e.key==="Enter")openBrowser(e.target.value)});
$("bBack").onclick=()=>{if(_bIdx>0){_bIdx--;openBrowser(_bHist[_bIdx],false)}};
$("bFwd").onclick=()=>{if(_bIdx<_bHist.length-1){_bIdx++;openBrowser(_bHist[_bIdx],false)}};
$("bReload").onclick=()=>{if(_bCur)openBrowser(_bCur.final_url,false)};
$("bExt").onclick=()=>{if(_bCur)window.open(_bCur.final_url,"_blank")};
$("bModePreview").onclick=()=>{_bMode="preview";_bRender()};
$("bModeRead").onclick=()=>{_bMode="read";_bRender()};
$("browserLinks").onclick=e=>{const a=e.target.closest("[data-burl]");if(a)openBrowser(a.dataset.burl)};
async function browserAct(actions){if(!_bCur){msg("先打开一个网页");return}
 $("browserActStatus").textContent="Agent 操作中…";
 const{ok,data}=await api("POST","/browser/act",{workspace_id:workspaceId,url:_bCur.final_url,actions});
 if(!ok||!data.ok){$("browserActStatus").textContent="操作失败："+((data&&data.error)||"未知");return}
 $("browserActStatus").textContent="已操作："+(data.steps||[]).map(x=>x.action+(x.ok?"✓":"✗")).join(" ");
 if(data.screenshot_file)openPreview(data.screenshot_file.id,data.screenshot_file.name);
 if(data.url&&data.url!==_bCur.final_url)openBrowser(data.url)}
$("bShot").onclick=()=>browserAct([{type:"screenshot"}]);
$("bClickText").onclick=()=>{const t=$("bActText").value.trim();
 if(t)browserAct([{type:"click_text",text:t},{type:"screenshot"}])};
$("bFillBtn").onclick=()=>browserAct([{type:"fill",selector:"input:not([type=hidden])",value:$("bActText").value},{type:"screenshot"}]);

$("rightOpen").onclick=()=>document.body.classList.remove("rightClosed");
function openProfile(){const pr=(sidebarData&&sidebarData.profile)||{name:"模块化 Agent",avatar:""};
 profileDraft={name:pr.name,avatar:pr.avatar||""};
 $("profileName").value=pr.name;$("profileAvatar").innerHTML=avatarHtml(pr);
 $("profileErr").textContent="";$("profileModal").style.display="flex"}
$("avatarEdit").onclick=openProfile;
$("profileUpload").onclick=()=>$("avatarFile").click();
$("avatarFile").onchange=()=>{const f=$("avatarFile").files[0];if(!f)return;
 if(f.size>500000){$("profileErr").textContent="图片超过 500KB，换一张小图";return}
 const r=new FileReader();r.onload=()=>{profileDraft.avatar=r.result;
  $("profileAvatar").innerHTML=avatarHtml(profileDraft)};r.readAsDataURL(f)};
$("profileRemove").onclick=()=>{profileDraft.avatar="";
 $("profileAvatar").innerHTML=avatarHtml({name:$("profileName").value})};
$("profileCancel").onclick=()=>$("profileModal").style.display="none";
$("profileModal").onclick=e=>{if(e.target.id==="profileModal")$("profileModal").style.display="none"};
$("profileSave").onclick=async()=>{const name=$("profileName").value.trim();
 if(!name){$("profileErr").textContent="名称必填";return}
 const{ok,data}=await api("POST","/profile",{workspace_id:workspaceId,name,avatar:profileDraft.avatar});
 if(ok){$("profileModal").style.display="none";msg("已保存");refreshRight()}
 else $("profileErr").textContent=(data&&data.error)||"保存失败"};
const CFILTERS=[["","全部"],["pending","待审"],["accepted","已接受"],["undone","已撤销"]];
const CHANGE_CN={pending:"待审",accepted:"已接受",undone:"已撤销"};
async function refreshChangesPane(){const el=$("changesPane");
 const{ok,data}=await api("GET","/changes"+wsq()+(changeFilter?"&status="+changeFilter:""));
 const counts=(data&&data.counts)||{};
 $("cntChanges").textContent=counts.pending?counts.pending+" 待审":"";const _sc=$("secCntChanges");if(_sc)_sc.textContent=counts.pending?String(counts.pending):"";
 el.innerHTML=`<div class="filters">${CFILTERS.map(([v,n])=>
   `<button class="fchip ${changeFilter===v?"active":""}" data-cfilter="${v}">${n}${v&&counts[v]?" "+counts[v]:""}</button>`).join("")}</div>`
  +(!ok?'<div class="trow">加载失败</div>':data.changes.length?data.changes.map(c=>`
   <div class="trow"><div class="top">
    <span class="goal">${esc(c.file?c.file.name:c.file_name||"文件")}</span>
    <span class="badge">${esc(CHANGE_CN[c.status]||c.status)}</span>
    <span class="badge">${c.kind==="file_write"?(c.rollbackable?"文件变更 · 可回滚":"文件变更 · 不可回滚"):"产物变更 · 无快照"}</span>
    ${c.status!=="accepted"?`<button class="primary" data-changeact="accept" data-id="${c.id}">接受</button>`:""}
    ${c.status!=="undone"?`<button class="danger" data-changeact="undo" data-id="${c.id}">${c.rollbackable?"回滚文件":"解除关联"}</button>`:""}
   </div><div class="muted">${esc(c.task_goal||("任务 "+c.task_id))}${c.file?" · "+fmtSize(c.file.size):""}${c.target_path?" · "+esc(c.target_path):""}</div>
   ${c.rollback_note?`<div class="muted">${esc(c.rollback_note)}</div>`:""}
   ${c.file?fileCard(c.file):""}</div>`).join("")
   :'<div class="trow muted">暂无变更。任务用 write_file/edit_file 写文件前会自动快照，撤销可回滚文件；无快照的产物变更解除关联只摘下产物（源文件保留，非文件回滚）。shell 任意操作不可回滚。</div>');
 fillExcerpts(el)}
async function refreshFilesPane(){const el=$("filesPane");
 const{ok,data}=await api("GET","/files"+wsq());if(!ok){el.innerHTML='<div class="trow">加载失败</div>';return}
 $("cntFiles").textContent=data.files.length?String(data.files.length):"";
 setHTML(el,data.files.length?data.files.map(f=>fileCard(f)).join("")
  :'<div class="trow muted">还没有文件，点对话输入框的 ＋ 上传（上限 520MB）</div>');
 fillExcerpts(el)}
async function refreshFiles(){const{ok,data}=await api("GET","/files"+wsq());if(!ok)return;
 $("fileCount").textContent=data.files.length?data.files.length+" 个":"";
 $("cntFiles").textContent=data.files.length?String(data.files.length):"";
 setHTML($("files"),data.files.length?data.files.map(f=>
  `<div class="fileRow"><span class="nm" data-preview="${esc(f.id)}" data-name="${esc(f.name)}" style="cursor:pointer" title="点击预览">${esc(f.name)}</span><span class="muted">${fmtSize(f.size)}</span>
   <button data-download="${esc(f.id)}">下载</button><button class="danger" data-delfile="${esc(f.id)}">删除</button></div>`).join("")
  :"还没有文件，点输入框的 ＋ 上传（上限 520MB）")}
const fmtNext=x=>{if(!x.next_run)return"未排期";const d=new Date(x.next_run*1000);
 const mins=Math.round((x.next_in_s||0)/60);
 return "下次 "+d.toLocaleString()+(mins<60?"（约 "+Math.max(mins,0)+" 分钟后）":
  mins<1440?"（约 "+Math.round(mins/60)+" 小时后）":"")};
function setCtxRing(u){if(!u)return;const pct=Math.min(100,u.pct||0);
 const ring=$("ctxRing");ring.className=pct>=90?"hot":pct>=70?"warn":"";
 ring.title=`上下文用量 ${u.pct}%（估算 ${u.used_tokens}/${u.budget_tokens} tokens，70% 自动压缩${u.compacted?`，已自动压缩，压缩前 ${u.raw_pct}%`:""}）点击看构成`;
 $("ctxRingFg").style.strokeDashoffset=(87.96*(1-pct/100)).toFixed(2);
 $("ctxRingPct").textContent=Math.round(pct)+"%"}
async function refreshRight(){const h=await api("GET","/health");
 $("healthStatus").textContent=h.ok?"":"服务不可用/未授权";
 const sb=await api("GET","/sidebar"+wsq());
 if(sb.ok){sidebarData=sb.data;const av=sb.data.avatar,pr=sb.data.profile||{};
  $("bigAvatar").className="bigavatar "+av.state;
  setHTML($("bigAvatar"),avatarHtml(pr));
  $("agentName").textContent=pr.name||"模块化 Agent";
  const _bb=(sb.data.bindings||[]).find(x=>x.organ_kind==="brain");
  $("rightState").textContent=h.ok
   ?("服务已连接 · "+(_bb&&(_bb.model||_bb.provider_name)?"模型已绑定":"模型未绑定"))
   :"服务未连接";
  $("avatarDetail").textContent=av.activity?av.activity:(av.label&&av.label!=="待命"?av.label+" · "+(av.detail||""):"");
  $("avatarDetail").title=av.detail||"";
  setCtxRing(sb.data.context_usage);
  const schs=sb.data.schedules||[];
  $("schedTitle").textContent=schs.length?schs.length+"项预定任务":"预定任务";
  const fmtInt=s=>s>=86400?"每"+Math.round(s/86400)+"天":s>=3600?"每"+Math.round(s/3600)+"小时":s>=60?"每"+Math.round(s/60)+"分钟":"每"+s+"秒";
  const fmtRel=x=>{if(!x.enabled)return"已停用";const m=Math.round((x.next_in_s||0)/60);
   return m<1?"即将运行":m<60?m+"分钟后":m<1440?Math.round(m/60)+"小时后":Math.round(m/1440)+"天后"};
  setHTML($("schedules"),schs.length?schs.slice(0,3).map(x=>
   `<div class="museRow"><span class="ico clock">◷</span><span class="tt">
     <div class="t1">${esc(x.goal)}</div><div class="t2">${fmtRel(x)}<br>${fmtInt(x.interval_s)}</div></span>
    <button data-sched="${x.id}" data-en="${x.enabled?0:1}">${x.enabled?"停用":"启用"}</button></div>`).join("")
   :"暂无预定任务");
  const today=sb.data.today||[];todayData=today;
  const live=sb.data.live_tasks||[];
  const liveHtml=live.map(x=>`<button class="museRow" data-opentask="${esc(x.task_id)}" title="点开实时跟踪">
     <span class="ico live"><span class="pulse"></span></span><span class="tt">
     <div class="t1">${esc(x.goal)}</div>
     <div class="t2"><span class="liveTag">${x.state==="awaiting_approval"?"等待你批准":"进行中"}</span>${x.activity?" · "+esc(x.activity):""}${x.steps?" · 已执行 "+x.steps+" 步":""}</div>
     <div class="t2">${x.started?new Date(x.started*1000).toLocaleTimeString([],{hour:"2-digit",minute:"2-digit"}):""} · 点开持续跟踪 ›</div></span></button>`).join("");
  const liveIds=new Set(live.map(x=>x.task_id));
  const rows=today.filter(a=>!(a.task_id&&liveIds.has(a.task_id))).slice(0,8).map(a=>{
   const i=today.indexOf(a),bad=a.result&&a.result!=="ok";
   const title=a.task_goal||ACT_NAMES[a.action]||a.action;
   const sub=a.task_goal?(ACT_NAMES[a.action]||a.action):String(a.detail||"").slice(0,90);
   return `<button class="museRow" data-today="${i}" title="点开查看详情">
     <span class="ico ${bad?"warn":""}">${bad?"!":"✓"}</span><span class="tt">
     <div class="t1">${esc(title)}</div>
     ${sub?`<div class="t2">${esc(sub)}</div>`:""}
     <div class="t2">${new Date(a.ts*1000).toLocaleTimeString([],{hour:"2-digit",minute:"2-digit"})} · 查看详情 ›</div></span></button>`}).join("");
  setHTML($("dynamics"),(liveHtml+rows)||"今天暂无 Agent 执行记录");
  renderRightPanes()}
 const en=await api("GET","/engine/status"+wsq());
 if(en.ok){engineData=en.data;const d=en.data;renderRightPanes();
  $("deviceStatus").textContent=d.heartbeat.online?"设备在线":"本机"}}
async function refreshAll(){await refreshWorkspaces();refreshChat();refreshFiles();refreshRight();loadComposer()}
/* 发送:走 /chat/stream 流式(fetch 读 SSE,带 token) */
const _sendInflight=new Set();  // 防重复下达:相同文本+附件在途时连点/连按回车只发一次
async function send(){
 if(uploadingN){msg("附件上传中，上传完成自动发送");await uploadChain}  // 等附件上传完再发,防附件没跟上问题
 let text=$("goal").value.trim();
 const _skey=text+"|"+pendingFiles.map(f=>f.id||f.name).join(",");
 if(text&&_sendInflight.has(_skey))return msg("这条已发送，正在处理中，不用重复发送");
 if(!text&&pendingFiles.length)text="帮我看这个附件，说明内容并回答我的问题";
 if(!text)return msg("先说点什么");
 $("goal").value="";$("goal").style.height="";localStorage.removeItem("agent_draft_"+workspaceId);  // 立即清空,不等响应
 const refs=pendingRefs,files=pendingFiles;pendingRefs=[];pendingFiles=[];renderChips();
 _sendInflight.add(_skey);
 const _cmid=(crypto.randomUUID?crypto.randomUUID():"cm"+Date.now()+Math.random().toString(16).slice(2));
 /* 乐观气泡+思考提示:发送即显示,不等模型/任务创建;真实消息到后 refreshChat 覆盖 */
 const _chat=$("chat");if(_chat){const _e=$("empty");if(_e)_e.remove();
  _chat.insertAdjacentHTML("beforeend",`<div class="msgwrap bubble user" data-cmid="${_cmid}">${esc(text)}</div>`);
  _chat.scrollTop=_chat.scrollHeight}
 const _tc=$("thinkingCard");if(_tc){_tc.style.display="block";
  _tc.innerHTML=`<div class="thinkcard"><div class="bigavatar thinking" style="width:44px;height:44px;font-size:18px">模</div><div><b>思考中…</b><div class="muted">已收到,正在处理</div></div></div>`}
 const h={"Content-Type":"application/json"};if(token)h.Authorization="Bearer "+token;
 /* 后台读流,不占发送按钮:任务执行中可继续在对话框插话/追问 */
 (async()=>{let _lastRef=0;
  const _ref=()=>{const n=Date.now();if(n-_lastRef>1200){_lastRef=n;refreshChat()}};
  try{const r=await fetch("/chat/stream",{method:"POST",headers:h,body:JSON.stringify(
    {text,workspace_id:workspaceId,permission:$("permSel").value,
     model:$("modelSel").value||undefined,references:refs,
     file_ids:files.map(f=>f.id),client_msg_id:_cmid})});
   if(!r.ok){const d=await r.json().catch(()=>null);throw new Error("发送失败("+r.status+"):"+((d&&d.error)||""))}
   const reader=r.body.getReader(),dec=new TextDecoder();let buf="";
   while(true){const{done,value}=await reader.read();if(done)break;
    buf+=dec.decode(value,{stream:true});
    const wm=buf.match(/"workspace_created":\s*\{"id":\s*"([^"]+)"/);
    if(wm){workspaceId=wm[1];localStorage.setItem("agent_workspace_id",workspaceId)}
    if(buf.includes("event: error")){const em=buf.match(/"error":\s*"([^"]*)"/);
     throw new Error("发送失败:"+((em&&em[1])||"未知错误"))}
    if(/event: (task|reply|done|chat_message|task_state)/.test(buf)){_ref();buf=""}}
  }catch(e){msg(e.message);
   pendingFiles=files.concat(pendingFiles);pendingRefs=refs.concat(pendingRefs);renderChips();
   if(!$("goal").value)$("goal").value=text;  // 失败恢复附件与原文,不丢
   refreshChat()}
  finally{_sendInflight.delete(_skey);refreshChat();refreshRight();loadComposer()}})()}
$("permSel").value=localStorage.getItem("agent_permission")||"ask";$("permSel").classList.toggle("full",$("permSel").value==="full");
$("permSel").onchange=async()=>{const p=$("permSel").value;localStorage.setItem("agent_permission",p);$("permSel").classList.toggle("full",p==="full");
 const{ok}=await api("POST","/composer/permission",{workspace_id:workspaceId,permission:p});if(!ok)msg("权限保存失败,刷新后可能恢复") };
$("sendBtn").onclick=send;$("goal").onkeydown=e=>{if(e.key==="Enter"&&!e.shiftKey){e.preventDefault();send()}};
/* 附件上传 */
function isImgFile(f){return (f.content_type||"").startsWith("image/")||/\.(png|jpe?g|gif|webp|bmp|svg|avif)$/i.test(f.name||"")}
function renderChips(){$("chips").innerHTML=pendingFiles.map((f,i)=>
 `<div class="attcard${f.uploading?" uploading":""}" title="${esc(f.name)}">`+
 (isImgFile(f)&&f.thumb?`<img class="thumb" alt="${esc(f.name)}" src="${f.thumb}">`
  :`<div class="ficon">${esc((f.name||"文件").split(".").pop().slice(0,5).toUpperCase()||"文件")}</div>`)+
 (f.uploading?`<div class="upstate">上传中${f.progress!=null?" "+f.progress+"%":"…"}</div>`:"")+
 `<div class="aname">${esc(f.name)}</div><div class="ameta">${f.size?fmtSize(f.size):""}${f.content_type?" · "+esc(f.content_type.split("/").pop().toUpperCase()):""}</div>`+
 `<button class="aclose" data-chip="${i}" title="移除附件" aria-label="移除附件">✕</button></div>`).join("")
 +pendingRefs.map((r,i)=>`<span class="chip">${r.kind==="memory"?"🧠":r.kind==="knowledge"?"📚":r.kind==="browser"?"🌐":"📂"} ${esc(r.title||r.kind)}<button data-refchip="${i}" style="border:none;background:none">✕</button></span>`).join("");
 pendingFiles.forEach(async f=>{if(isImgFile(f)&&!f.thumb&&f.id&&!f._thumbLoading){f._thumbLoading=true;
  const{ok,data}=await api("GET","/files/"+f.id+"/preview");
  if(ok&&data&&data.data_url){f.thumb=data.data_url;renderChips()}else f._thumbLoading=false}})}
$("chips").onclick=e=>{const b=e.target.closest("[data-chip]");if(b){pendingFiles.splice(+b.dataset.chip,1);renderChips()}
 const rb=e.target.closest("[data-refchip]");if(rb){pendingRefs.splice(+rb.dataset.refchip,1);renderChips()}};
async function loadComposer(){const{ok,data}=await api("GET","/composer"+wsq());if(!ok)return;composerData=data;
 if(data.permission){$("permSel").value=data.permission;localStorage.setItem("agent_permission",data.permission);$("permSel").classList.toggle("full",data.permission==="full")}
 const m=data.model,models=m.models&&m.models.length?m.models:(m.model?[m.model]:[]);
 setCtxRing(data.context_usage);
 $("modelSel").innerHTML='<option value="">不覆盖（用默认）</option>'+models.map(x=>`<option>${esc(x)}</option>`).join("")}
$("ctxRing").onclick=async()=>{const{ok,data}=await api("GET","/context"+wsq());if(!ok)return;
 $("overlay").style.display="flex";$("cats").innerHTML="";
 const u=data.usage;
 $("catContent").innerHTML=`<h2>上下文构成</h2>
  <div class="setRow">用量 <b>${u.pct}%</b>（估算 ${u.used_tokens}/${u.budget_tokens} tokens）·
   压缩线 ${data.threshold_pct}% · ${data.compacted?`已自动压缩（压缩前 ${u.raw_pct}%${u.truncated_blocks?"，超长块截断 "+u.truncated_blocks+" 处，原文保留":""}）`:"未触发压缩"}<br>
   <span class="muted">混合策略:记忆/知识检索 ${data.retrieval.memory}+${data.retrieval.knowledge} 条 +
   最近原文 ${data.recent.length} 条逐字保留${data.marker?" + 压缩标记覆盖 "+data.marker.covered_count+" 条":""}</span></div>
  ${data.marker?`<div class="setRow"><b>压缩标记</b>（抽取式摘要,原文保留）
   <div style="white-space:pre-wrap;margin:8px 0">${esc(data.marker.summary)}</div>
   <button id="ctxExpand" class="primary">展开原文</button><div id="ctxOrig"></div></div>`:""}`;
 const ex=$("ctxExpand");
 if(ex)ex.onclick=async()=>{const r=await api("GET","/context/markers/"+data.marker.id+"/expand"+wsq());
  if(r.ok)$("ctxOrig").innerHTML=r.data.messages.map(m=>
   `<div class="setRow"><b>${esc(m.role)}</b> ${esc(m.content)}</div>`).join("")}};
$("modelSel").onchange=()=>{const model=$("modelSel").value;
 msg(model?("高级覆盖：本次对话临时用 "+model+"，不改设置默认"):"已恢复默认决策模型")};
$("voiceBtn").onclick=()=>{const SR=window.SpeechRecognition||window.webkitSpeechRecognition;
 if(!SR)return msg("当前浏览器不支持语音输入，可用耳朵接口转写音频文件");
 const r=new SR();r.lang="zh-CN";r.onresult=e=>{$("goal").value+=e.results[0][0].transcript};r.start()};
function plusPick(kind){const list=$("plusList");if(!composerData){loadComposer();return}
 const refs=composerData.references||{};
 const rows=kind==="wsfile"?(refs.files||[]).map(f=>[f.id,f.name,"file",f.name])
  :kind==="memory"?(refs.memory||[]).map(m=>[m.id,(m.content||"").slice(0,40),"memory",m.content||""])
  :kind==="knowledge"?(refs.knowledge||[]).map(k=>[k.id,k.title||"知识","knowledge",(k.title||"")+" "+(k.body||"")])
  :[];
 list.innerHTML=rows.length?rows.map(r=>`<button data-ref="${esc(r[2])}" data-id="${esc(r[0])}" data-title="${esc(r[1])}" data-content="${esc(r[3])}">${esc(r[1])}</button>`).join("")
  :'<div class="muted" style="padding:8px 12px">暂无可引用项</div>'}
$("plusMenu").onclick=e=>{const rb=e.target.closest("[data-ref]");
 if(rb){if(rb.dataset.ref==="file")pendingFiles.push({id:rb.dataset.id,name:rb.dataset.title,size:0});
  else pendingRefs.push({kind:rb.dataset.ref,id:rb.dataset.id,title:rb.dataset.title,content:rb.dataset.content});
  renderChips();$("plusMenu").style.display="none";return}
 const b=e.target.closest("[data-plus]");if(!b)return;const k=b.dataset.plus;
 if(k==="file"){$("plusMenu").style.display="none";$("fileInput").click()}
 else if(k==="shot"){$("plusMenu").style.display="none";$("shotInput").click()}
 else if(["skills","plugins","experts"].includes(k))msg(({skills:"技能",plugins:"插件",experts:"专家"})[k]+"入口占位，尚未接入")
 else plusPick(k)};
$("attachBtn").onclick=()=>{const m=$("plusMenu");m.style.display=m.style.display==="block"?"none":"block";loadComposer()};
async function uploadPendingFile(file,fallbackName){
 const name=file.name&&!/^image\.\w+$/i.test(file.name)?file.name:(fallbackName||file.name||"附件");
 if(file.size>520*1024*1024){msg(name+" 超过 520MB 上限");return false}
 const entry={name,size:file.size,content_type:file.type||"",uploading:true,
  thumb:(file.type||"").startsWith("image/")?URL.createObjectURL(file):""};
 pendingFiles.push(entry);renderChips();
 /* 流式直传:文件本体作请求体,不转 base64(大文件不撑内存),带进度% */
 const{ok,data}=await new Promise(res=>{const xhr=new XMLHttpRequest();
  xhr.open("POST","/files/raw?workspace_id="+encodeURIComponent(workspaceId));
  xhr.setRequestHeader("X-File-Name",encodeURIComponent(name));
  xhr.setRequestHeader("Content-Type",file.type||"application/octet-stream");
  if(token)xhr.setRequestHeader("Authorization","Bearer "+token);
  xhr.upload.onprogress=e=>{if(e.lengthComputable){entry.progress=
   Math.round(e.loaded/e.total*100);renderChips()}};
  xhr.onload=()=>{let d=null;try{d=JSON.parse(xhr.responseText)}catch(_){}
   if(xhr.status===401)showTokenGate("令牌不对或已更换，重新粘贴一次。");
   else if(xhr.status>=400)msg("失败("+xhr.status+"): "+((d&&d.error)||"上传"));
   res({ok:xhr.status>=200&&xhr.status<300,data:d})};
  xhr.onerror=()=>{msg(name+" 上传失败(网络)");res({ok:false,data:null})};
  xhr.send(file)});
 const idx=pendingFiles.indexOf(entry);
 if(ok){if(idx>=0){pendingFiles[idx]={...data.file,thumb:entry.thumb};renderChips()}return true}
 if(idx>=0){pendingFiles.splice(idx,1);renderChips()}
 msg(name+" 上传失败");return false}
let uploadingN=0,uploadChain=Promise.resolve();
function uploadPendingFiles(files,fallbackName){
 const run=async()=>{uploadingN++;try{let n=0;
  for(const file of files){if(await uploadPendingFile(file,fallbackName))n++}
  if(n){renderChips();refreshFiles()}return n}finally{uploadingN--}};
 const p=uploadChain.then(run,run);uploadChain=p;return p}
$("shotInput").onchange=async()=>{const file=$("shotInput").files[0];if(!file)return;
 if(await uploadPendingFiles([file],"截图.png")&&!$("goal").value)
  $("goal").value="帮我看这张截图，说明内容并回答我的问题";
 $("shotInput").value=""};
$("fileInput").onchange=async()=>{await uploadPendingFiles([...$("fileInput").files]);
 $("fileInput").value=""};
/* Ctrl+V 粘贴附件:剪贴板里的图片/文件直接上传到对话框,纯文本粘贴不受影响 */
document.addEventListener("paste",async e=>{
 const t=e.target;
 if(t&&t!==$("goal")&&(t.tagName==="INPUT"||t.tagName==="TEXTAREA"||t.isContentEditable))return;
 const items=[...(e.clipboardData?e.clipboardData.items:[])];
 const files=items.filter(i=>i.kind==="file").map(i=>i.getAsFile()).filter(Boolean);
 if(!files.length&&e.clipboardData&&e.clipboardData.files.length)
  files.push(...e.clipboardData.files);
 if(!files.length)return;
 e.preventDefault();
 const stamp=new Date().toISOString().slice(0,19).replace(/[:T]/g,"-");
 const named=files.map(f=>{const ext=(f.type.split("/")[1]||"bin").replace("jpeg","jpg");
  return f.name&&!/^image\.\w+$/i.test(f.name)?f:
   new File([f],(f.type.startsWith("image/")?"粘贴图片-":"粘贴附件-")+stamp+"."+ext,{type:f.type})});
 const n=await uploadPendingFiles(named);
 if(n){msg("已粘贴 "+n+" 个附件");$("goal").focus()}});
/* 拖拽上传:拖文件到输入框/对话区,松开上传 */
let _dragN=0;
document.addEventListener("dragenter",e=>{if(e.dataTransfer&&[...e.dataTransfer.types].includes("Files")){
 e.preventDefault();_dragN++;$("composerBox").classList.add("dragover")}});
document.addEventListener("dragover",e=>{if(e.dataTransfer&&[...e.dataTransfer.types].includes("Files"))e.preventDefault()});
document.addEventListener("dragleave",e=>{if(--_dragN<=0){_dragN=0;$("composerBox").classList.remove("dragover")}});
document.addEventListener("drop",async e=>{const files=e.dataTransfer?[...e.dataTransfer.files]:[];
 _dragN=0;$("composerBox").classList.remove("dragover");
 if(!files.length)return;e.preventDefault();
 const n=await uploadPendingFiles(files);
 if(n){msg("已上传 "+n+" 个附件");$("goal").focus()}});
/* 多行输入自适应高度+草稿按空间保存 */
function growGoal(){const g=$("goal");g.style.height="auto";g.style.height=Math.min(g.scrollHeight,160)+"px"}
let _draftWs=null;
function loadDraft(){if(_draftWs===workspaceId)return;_draftWs=workspaceId;
 $("goal").value=localStorage.getItem("agent_draft_"+workspaceId)||"";growGoal()}
$("goal").addEventListener("input",()=>{growGoal();
 localStorage.setItem("agent_draft_"+workspaceId,$("goal").value)});
setInterval(loadDraft,800);loadDraft();
/* 快捷键:Ctrl+K搜索 Ctrl+/帮助 Esc关闭 Ctrl+回车发送 */
$("keysClose").onclick=()=>$("keysModal").style.display="none";
$("keysModal").onclick=e=>{if(e.target.id==="keysModal")$("keysModal").style.display="none"};
document.addEventListener("keydown",e=>{
 if((e.ctrlKey||e.metaKey)&&e.key.toLowerCase()==="k"){e.preventDefault();renderRail("search");openPanel("search")}
 else if((e.ctrlKey||e.metaKey)&&e.key==="/"){e.preventDefault();
  $("keysModal").style.display=$("keysModal").style.display==="flex"?"none":"flex"}
 else if((e.ctrlKey||e.metaKey)&&e.key==="Enter"&&document.activeElement===$("goal")){e.preventDefault();send()}
 else if(e.key==="Escape"){
  if($("artModal").style.display==="flex")$("artModal").style.display="none";
  else if($("keysModal").style.display==="flex")$("keysModal").style.display="none";
  else if($("lightbox").style.display==="flex")$("lightbox").style.display="none";
  else if($("schedModal").style.display==="flex")$("schedModal").style.display="none";
  else if($("profileModal").style.display==="flex")$("profileModal").style.display="none";
  else if($("overlay").style.display==="flex")$("overlay").style.display="none";
  else if($("plusMenu").style.display==="block")$("plusMenu").style.display="none"}});
/* 回到底部按钮 */
$("chat").addEventListener("scroll",()=>{const el=$("chat");
 $("toBottom").style.display=el.scrollHeight-el.scrollTop-el.clientHeight>240?"block":"none"});
$("toBottom").onclick=()=>{$("chat").scrollTop=$("chat").scrollHeight};
async function download(id){const h={};if(token)h.Authorization="Bearer "+token;
 const r=await fetch("/files/"+id+"/download",{headers:h});
 if(!r.ok)return msg("下载失败("+r.status+")");
 const blob=await r.blob(),a=document.createElement("a");
 a.href=URL.createObjectURL(blob);
 a.download=(r.headers.get("Content-Disposition")||"").split("UTF-8''")[1]
   ?decodeURIComponent(r.headers.get("Content-Disposition").split("UTF-8''")[1]):"download";
 a.click();URL.revokeObjectURL(a.href)}
document.addEventListener("click",async e=>{
 /* 图片单击放大,再点恢复 */
 const lb=$("lightbox");
 if(e.target.closest("#lightbox")){lb.style.display="none";return}
 const img=e.target.closest("#previewBody img,.filecard-doc img");
 if(img){e.stopPropagation();lb.querySelector("img").src=img.src;
  lb.style.display="flex";return}
 /* 消息悬停小图标 */
 const mt=e.target.closest("[data-msgtask]");
 if(mt){const{ok}=await api("POST","/chat/messages/"+mt.dataset.msgtask+"/to-task",
   {workspace_id:workspaceId});if(ok){msg("已转成任务");refreshAll()}return}
 const mc=e.target.closest("[data-msgcopy]");
 if(mc){const m=msgMap[mc.dataset.msgcopy];
  try{await navigator.clipboard.writeText(m?m.content:"");msg("已复制")}
  catch(err){msg("复制失败")}return}
 const msp=e.target.closest("[data-msgspeak]");
 if(msp){const m=msgMap[msp.dataset.msgspeak];
  if(m&&window.speechSynthesis){speechSynthesis.cancel();
   const u=new SpeechSynthesisUtterance(String(m.content||"").slice(0,2000));
   u.lang="zh-CN";speechSynthesis.speak(u);msp.textContent="⏹";
   u.onend=()=>msp.textContent="🔊";}
  else msg("浏览器不支持语音朗读");return;}
 const mm=e.target.closest("[data-msgmenu]");
 if(mm){const menu=$("msgmenu-"+mm.dataset.msgmenu);
  document.querySelectorAll(".msgmenu").forEach(x=>{if(x!==menu)x.style.display="none"});
  menu.style.display=menu.style.display==="block"?"none":"block";return}
 const mq=e.target.closest("[data-msgquote]");
 if(mq){const m=msgMap[mq.dataset.msgquote];
  if(m){$("goal").value="引用:「"+m.content.slice(0,200)+"」\n";$("goal").focus()}
  document.querySelectorAll(".msgmenu").forEach(x=>x.style.display="none");return}
 const mmem=e.target.closest("[data-msgmemory]");
 if(mmem){const{ok}=await api("POST","/chat/messages/"+mmem.dataset.msgmemory+"/to-memory",
   {workspace_id:workspaceId});if(ok)msg("已提炼为记忆候选,确认后生效");
  document.querySelectorAll(".msgmenu").forEach(x=>x.style.display="none");return}
 if(!e.target.closest(".msgwrap"))
  document.querySelectorAll(".msgmenu").forEach(x=>x.style.display="none");
 const dstp=e.target.closest("[data-step]");
 if(dstp&&detailTaskId){detailStep=+dstp.dataset.step;renderTaskDetail();return}
 const stp=e.target.closest("[data-stop]");
 if(stp){stp.disabled=true;await api("POST","/tasks/"+stp.dataset.stop+"/stop",{});
  msg("已停止");refreshAll();return}
 const ot=e.target.closest("[data-opentask]");
 if(ot){openTaskDetail(ot.dataset.opentask);return}
 const td=e.target.closest("[data-today]");
 if(td){openActivityDetail(todayData[+td.dataset.today]);return}
 const cf=e.target.closest("[data-cfilter]");
 if(cf){changeFilter=cf.dataset.cfilter;refreshChangesPane();return}
 const ca=e.target.closest("[data-changeact]");
 if(ca){ca.disabled=true;
  const{ok,data}=await api("POST","/changes/"+ca.dataset.id+"/"+ca.dataset.changeact,{});
  if(ok)msg(ca.dataset.changeact==="accept"?"变更已接受"
   :data.rolled_back?"已回滚文件："+(data.rollback_reason||"")
   :"已解除关联（源文件保留，非回滚）："+(data.rollback_reason||""));
  else msg((data&&data.error)||"操作失败");
  refreshChangesPane();refreshChat();return}
 const mb=e.target.closest("[data-taskmenu]");
 if(mb){const m=$("taskmenu-"+mb.dataset.taskmenu);
  document.querySelectorAll(".taskmenu").forEach(x=>{if(x!==m)x.style.display="none"});
  m.style.display=m.style.display==="block"?"none":"block";return}
 const ta=e.target.closest("[data-tact]");
 if(ta){document.querySelectorAll(".taskmenu").forEach(x=>x.style.display="none");
  const t=taskMap[ta.dataset.id];
  if(ta.dataset.tact==="download")return download(ta.dataset.file);
  if(ta.dataset.tact==="copy"){const{ok,data}=await api("GET","/files/"+ta.dataset.file+"/preview");
   if(ok&&data.kind==="text"){try{await navigator.clipboard.writeText(data.text);msg("产物已复制")}
    catch(err){msg("复制失败，可下载产物")} }else msg("该产物不支持复制文本，可下载");return}
  if(ta.dataset.tact==="learn"){const{ok}=await api("POST","/learning/extract",{task_id:ta.dataset.id});
   if(ok)msg("已提炼为记忆候选，确认后生效");refreshAll();return}
  if(ta.dataset.tact==="retry"&&t){const{ok}=await api("POST","/tasks",
   {goal:t.goal,workspace_id:workspaceId,budget_calls:t.budget_calls||0});
   if(ok)msg("已重新执行");refreshAll();return}
  if(ta.dataset.tact==="append"&&t){$("goal").value="在上个任务基础上追加要求：";
   $("goal").focus();return}
  return}
 if(!e.target.closest(".taskwrap"))document.querySelectorAll(".taskmenu").forEach(x=>x.style.display="none");
 const aa=e.target.closest("[data-artall]");
 if(aa){openArtAll(aa.dataset.artall);return}
 if(e.target.id==="artClose"||e.target.id==="artModal"){
  $("artModal").style.display="none";return}
 if(e.target.closest("audio,video"))return;
 const dlf=e.target.closest("[data-dlfile]");if(dlf){e.stopPropagation();return download(dlf.dataset.dlfile)}
 const pv=e.target.closest("[data-preview]");
 if(pv){$("artModal").style.display="none";return openPreview(pv.dataset.preview,pv.dataset.name)}
 const dl=e.target.closest("[data-download]");if(dl)return download(dl.dataset.download);
 const df=e.target.closest("[data-delfile]");
 if(df){if(confirm("删除这个文件？")){await api("DELETE","/files/"+df.dataset.delfile);refreshFiles()}return}
 const sc=e.target.closest("[data-sched]");
 if(sc){await api("POST","/schedules/"+sc.dataset.sched+"/"+(sc.dataset.en==="1"?"enable":"disable"),{});refreshRight();return}
 const b=e.target.closest("button[data-action]");if(!b)return;
 /* 点批准立刻反馈:按钮变执行中+提示,失败恢复可点并报原因(旧版静默刷新像无响应) */
 const _label=b.textContent;b.disabled=true;
 b.textContent=b.dataset.action==="approve"?"已批准，执行中…":"处理中…";
 msg(b.dataset.action==="approve"?"已批准，正在执行…":"正在处理…");
 const _r=await api("POST","/tasks/"+b.dataset.id+"/"+b.dataset.action,{});
 await refreshAll();
 if(_r.ok)msg(b.dataset.action==="approve"?"已批准，正在执行…":"已拒绝");
 else{b.disabled=false;b.textContent=_label;
  msg("操作失败("+_r.status+")："+((_r.data&&_r.data.error)||"请重试"))}});
/* 目标/点子/搜索面板(复用设置弹窗壳) */
function showLeftPanel(on){$("leftPanel").style.display=on?"block":"none";
 $("wsList").style.display=on?"none":"";$("searchRow").style.display=on?"none":"flex";
 $("mainChatRow").style.display=on?"none":"";$("sideHead").style.display=on?"none":"flex"}
async function openPanel(kind){
 const leftKind=["search","goals","ideas","planning","memory","apps","spaces","files"].includes(kind);
 if(leftKind){showLeftPanel(true)}else{$("overlay").style.display="flex";$("cats").innerHTML=""}
 const el=leftKind?$("leftPanel"):$("catContent");
 if(kind==="planning"){el.innerHTML="<h2>规划</h2>"
   +'<div class="setRow muted">规划（次级视图） <button data-plan="goals">目标</button> <button data-plan="ideas">点子</button></div>';
  el.querySelectorAll("[data-plan]").forEach(x=>x.onclick=()=>openPanel(x.dataset.plan));return}
 if(kind==="spaces"){el.innerHTML="<h2>空间</h2>"+workspaces.map(w=>
   `<div class="wsitem ${w.id===workspaceId?"active":""}" data-ws="${esc(w.id)}"><span class="nm">${esc(w.name)}</span>${w.id==="default"?"":`<button class="delws" data-delws="${esc(w.id)}" title="删除旁聊">🗑</button>`}</div>`).join("")
   +'<button id="panelNewWs" style="width:100%;margin-top:8px;padding:9px">＋ 说想法建空间</button>';
  el.querySelectorAll("[data-delws]").forEach(x=>x.onclick=async e=>{e.stopPropagation();
   const w=workspaces.find(y=>y.id===x.dataset.delws);
   if(!confirm(`删除旁聊「${w?w.name:x.dataset.delws}」？删除后不再显示。`))return;
   const{ok,data}=await api("DELETE","/workspaces/"+encodeURIComponent(x.dataset.delws));
   if(ok){if(workspaceId===x.dataset.delws){workspaceId="default";localStorage.setItem("agent_workspace_id",workspaceId)}
    msg("旁聊已删除");showLeftPanel(false);refreshAll()}else msg((data&&data.error)||"删除失败")});
  el.querySelectorAll("[data-ws]").forEach(x=>x.onclick=()=>{workspaceId=x.dataset.ws;
   localStorage.setItem("agent_workspace_id",workspaceId);showLeftPanel(false);refreshAll()});
  $("panelNewWs").onclick=()=>{showLeftPanel(false);$("newWs").click()};return}
 if(kind==="memory"){const m=await api("GET","/memory"+wsq());const k=await api("GET","/knowledge"+wsq());
  const mems=m.ok?m.data.memories:[],hits=k.ok?k.data.hits:[];
  el.innerHTML="<h2>记忆</h2>"+(mems.length?mems.map(x=>`<div class="setRow">${esc(x.content)}<br>
   <span class="muted">${x.status==="candidate"?"候选·待确认":x.status==="confirmed"?"已确认":"已拒绝"}</span></div>`).join("")
   :'<div class="setRow">还没有记忆。在设置「记忆与知识」里添加，确认后大脑会引用。</div>')
   +"<h2 style=\"margin-top:14px\">知识</h2>"+(hits.length?hits.slice(0,10).map(x=>
   `<div class="setRow"><b>${esc(x.title||"知识")}</b></div>`).join(""):'<div class="setRow">暂无知识条目。</div>');return}
 if(kind==="apps"){const rows=[["大脑与模型","决策与规划"],["连接器/渠道","外部工具接入"],["设备","本机服务"],
   ["工作区域","任务限定目录"],["托管","后台巡查"],["器官","八器官实现"],["学习与日志","自我学习记录"]];
  el.innerHTML="<h2>应用</h2>"+rows.map(([n,d])=>
   `<div class="wsitem" data-appcat="${n}"><span class="nm">${n}<br><span class="muted">${d}</span></span></div>`).join("");
  el.querySelectorAll("[data-appcat]").forEach(x=>x.onclick=()=>openSettings(x.dataset.appcat));return}
 if(kind==="files"){const f=await api("GET","/files"+wsq());const fs=f.ok?f.data.files:[];
  el.innerHTML="<h2>资料中心</h2>"
   +'<div class="setRow muted">文件=空间资料;产物=任务交付成果(在任务详情/右栏产物看);变更=Agent操作记录(右栏变更待审处理)。</div>'
   +(fs.length?fs.map(x=>`<div class="setRow"><b>${esc(x.name)}</b>
   <span class="muted">${fmtSize(x.size)}</span> <button data-download="${esc(x.id)}">下载</button></div>`).join("")
   :'<div class="setRow">还没有文件，任务产物会自动出现在这里。</div>');return}
 if(kind==="search"){el.innerHTML=`<h2>搜索</h2><div class="setRow">
  <input id="sq" placeholder="搜对话、目标、点子、知识、文件" style="width:75%">
  <button id="sBtn" class="primary">搜索</button></div><div id="sOut"></div>`;
  const run=async()=>{const q=$("sq").value.trim();if(!q)return;
   const{ok,data}=await api("GET","/search"+wsq()+"&q="+encodeURIComponent(q));if(!ok)return;
   const r=data.results,sec=(t,arr,f)=>arr.length?"<h3>"+t+"</h3>"+arr.map(f).join(""):"";
   $("sOut").innerHTML=sec("对话",r.messages,m=>`<div class="setRow">${esc(m.content)}</div>`)
    +sec("目标",r.goals,g=>`<div class="setRow">🎯 ${esc(g.title)}</div>`)
    +sec("点子",r.ideas,i=>`<div class="setRow">💡 ${esc(i.title)}</div>`)
    +sec("知识",r.knowledge,k=>`<div class="setRow">${esc(k.title)} ${esc(k.body)}</div>`)
    +sec("文件",r.files,f=>`<div class="setRow">📄 ${esc(f.name)} <button data-download="${esc(f.id)}">下载</button></div>`)
    ||'<div class="setRow">没搜到</div>'};
  $("sBtn").onclick=run;$("sq").onkeydown=e=>{if(e.key==="Enter")run()};$("sq").focus();return}
 const isGoal=kind==="goals";
 const{ok,data}=await api("GET","/"+kind+wsq());const items=ok?data[kind]:[];
 el.innerHTML=`<h2>${isGoal?"目标":"点子"}</h2>
  <div class="setRow"><input id="pTitle" placeholder="${isGoal?"新目标":"新点子"}" style="width:60%">
  <input id="pDetail" placeholder="${isGoal?"说明":"展开说说"}" style="width:25%">
  <button id="pAdd" class="primary">添加</button></div>`
  +(items.length?items.map(x=>`<div class="setRow"><b>${esc(x.title)}</b>
    <span class="muted">${esc(x.detail||x.body||"")}</span> <span class="badge">${esc(x.status)}</span>
    ${isGoal?`<span class="muted">${x.progress}%</span>
      <button data-pact="progress" data-id="${x.id}">进度+10</button>
      <button data-pact="done" data-id="${x.id}">完成</button>`
     :`<button data-pact="doing" data-id="${x.id}">开始做</button>
      <button data-pact="done" data-id="${x.id}">完成</button>`}
    <button class="danger" data-pdel="${x.id}">删除</button></div>`).join("")
   :`<div class="setRow">还没有${isGoal?"目标":"点子"}，在上面加一个。</div>`);
 $("pAdd").onclick=async()=>{const t=$("pTitle").value.trim();if(!t)return;
  await api("POST","/"+kind,{workspace_id:workspaceId,title:t,
   detail:$("pDetail").value,body:$("pDetail").value});openPanel(kind)};
 el.querySelectorAll("[data-pact]").forEach(b=>b.onclick=async()=>{
  const cur=items.find(x=>x.id==b.dataset.id);
  const body=b.dataset.pact==="progress"?{progress:Math.min(100,(cur.progress||0)+10)}
   :{status:b.dataset.pact};
  await api("POST","/"+kind+"/"+b.dataset.id,body);openPanel(kind)});
 el.querySelectorAll("[data-pdel]").forEach(b=>b.onclick=async()=>{
  await api("DELETE","/"+kind+"/"+b.dataset.pdel);openPanel(kind)})}
/* 底部菜单:新建空间/健康检查/设置/外观 */
let appearance=localStorage.getItem("agent_appearance")||"system";
function applyAppearance(){const dark=appearance==="dark"||(appearance==="system"&&matchMedia("(prefers-color-scheme: dark)").matches);
 document.body.classList.toggle("dark",dark);
 document.querySelectorAll("[data-appearance]").forEach(b=>b.querySelector(".chk").textContent=b.dataset.appearance===appearance?"✓":"")}
function toggleMenu(force){const m=$("bottomMenu");const show=force!==undefined?force:m.style.display!=="block";
 m.style.display=show?"block":"none";if(show)applyAppearance()}
$("bottomMenu").onclick=async e=>{const ap=e.target.closest("[data-appearance]");
 if(ap){appearance=ap.dataset.appearance;localStorage.setItem("agent_appearance",appearance);applyAppearance();return}
 const b=e.target.closest("[data-menu]");if(!b)return;toggleMenu(false);
 if(b.dataset.menu==="newWs")$("newWs").click();
 else if(b.dataset.menu==="settings")openSettings("通用");
 else if(b.dataset.menu==="health"){const h=await api("GET","/health");
  msg(h.ok?("健康检查通过：器官 "+(h.organs??"?")+" 个，缺失 "+((h.missing_organs||[]).length)):"健康检查失败：服务不可用/未授权");refreshRight()}};
document.addEventListener("click",e=>{if(!e.target.closest("#bottomMenu")&&!e.target.closest("#menuBtn"))toggleMenu(false)});
applyAppearance();
/* 设置分类弹窗 */
const CATS=[["⚙","通用"],["✦","大脑与模型"],["⌖","工作区域"],["⛨","权限与安全"],
["◉","托管"],["◷","任务与调度"],["✎","记忆与知识"],["▤","文件与产物"],["⇄","连接器/渠道"],["▦","数据"],
["","— 高级诊断 —"],["⬡","器官"],["▣","设备"],["☰","学习与日志"]];
function openSettings(cat){curCat=cat||curCat;$("overlay").style.display="flex";renderCats();renderCat()}
let schedTab="recent";
function renderSchedModal(){const schs=((sidebarData&&sidebarData.schedules)||[]).slice()
  .sort((a,b)=>(a.next_run||9e18)-(b.next_run||9e18));
 const list=schedTab==="recent"?schs.filter(x=>x.enabled):schs.filter(x=>!x.enabled);
 const fmtInt=s=>s>=86400?"每"+Math.round(s/86400)+"天":s>=3600?"每"+Math.round(s/3600)+"小时":s>=60?"每"+Math.round(s/60)+"分钟":"每"+s+"秒";
 $("schedList").innerHTML=list.length?list.map(x=>`<div class="museRow">
   <span class="ico clock">◷</span><span class="tt"><div class="t1">${esc(x.goal)}</div>
   <div class="t2">${x.enabled&&x.next_run?"下次 "+new Date(x.next_run*1000).toLocaleString():"已暂停"}<br>${fmtInt(x.interval_s)}</div></span>
   <button data-sched="${x.id}" data-en="${x.enabled?0:1}">${x.enabled?"暂停":"启用"}</button>
   <button class="danger" data-delsched="${x.id}">删除</button></div>`).join("")
  :`<div class="muted" style="padding:14px 2px">${schedTab==="recent"?"暂无近期预定任务":"暂无已暂停任务"}</div>`;
 document.querySelectorAll("#schedTabs [data-stab]").forEach(b=>
  b.classList.toggle("active",b.dataset.stab===schedTab))}
$("allSchedBtn").onclick=()=>{schedTab="recent";renderSchedModal();$("schedModal").style.display="flex"};
$("schedTabs").onclick=e=>{const b=e.target.closest("[data-stab]");if(b){schedTab=b.dataset.stab;renderSchedModal()}};
$("schedClose").onclick=()=>$("schedModal").style.display="none";
$("schedModal").onclick=async e=>{if(e.target.id==="schedModal"){$("schedModal").style.display="none";return}
 const del=e.target.closest("[data-delsched]");
 if(del){if(confirm("删除这个预定任务？")){await api("DELETE","/schedules/"+del.dataset.delsched);
  await refreshRight();renderSchedModal()}return}
 const sc=e.target.closest("[data-sched]");
 if(sc){await api("POST","/schedules/"+sc.dataset.sched+"/"+(sc.dataset.en==="1"?"enable":"disable"),{});
  await refreshRight();renderSchedModal()}};
$("schedNew").onclick=()=>{$("schedModal").style.display="none";openSettings("任务与调度")};
function renderCats(){$("cats").innerHTML=CATS.map(([ic,n])=>ic===""
 ?`<div class="muted" style="padding:10px 12px 4px;font-size:12px">${n}</div>`
 :`<button class="cat ${n===curCat?"active":""}" data-cat="${n}">${ic} ${n}</button>`).join("")}
$("cats").onclick=e=>{const b=e.target.closest("[data-cat]");if(b){curCat=b.dataset.cat;renderCats();renderCat()}};
$("closeSettings").onclick=()=>$("overlay").style.display="none";
$("taskModalOverlay").onclick=e=>{if(e.target.id==="taskModalOverlay")closeTaskDetail()};
$("overlay").onclick=e=>{if(e.target.id==="overlay")$("overlay").style.display="none"};
async function renderCat(){const el=$("catContent");el.innerHTML="<h2>"+esc(curCat)+"</h2>加载中…";
 const set=await api("GET","/settings"+wsq());const S=set.ok?set.data:{};
 if(curCat==="通用"){el.innerHTML=`<h2>通用</h2>
  <div class="setRow"><b>当前空间</b><div class="muted">${esc((workspaces.find(w=>w.id===workspaceId)||{}).name||workspaceId)}</div>
  <button id="delWs" class="danger">删除当前空间</button></div>
  <div class="setRow"><b>外观</b><div class="muted">${{system:"跟随系统",light:"浅色",dark:"深色"}[appearance]}（在左下角☰菜单切换）</div></div>
  <div class="setRow"><b>语言</b><div class="muted">中文</div></div>
  <div class="setRow"><b>服务令牌</b><div class="muted">填了才带鉴权请求，存本机浏览器</div>
  <input id="tokenInput" type="password" value="${esc(token)}" style="width:70%">
  <button id="saveToken" class="primary">保存</button></div>`;
  $("saveToken").onclick=()=>{token=$("tokenInput").value.trim();
   token?localStorage.setItem(TOKEN_KEY,token):localStorage.removeItem(TOKEN_KEY);setupEvents();refreshAll();msg("令牌已保存")};
  $("delWs").onclick=async()=>{if(workspaceId==="default")return msg("默认空间不可删除");
   if(!confirm("删除当前空间及其数据？"))return;
   const{ok}=await api("DELETE","/workspaces/"+encodeURIComponent(workspaceId));
   if(ok){workspaceId="default";localStorage.setItem("agent_workspace_id",workspaceId);
    $("overlay").style.display="none";refreshAll()}};return}
 if(curCat==="大脑与模型"){
  const provs=S.providers||[], binds={};(S.organ_bindings||[]).forEach(b=>binds[b.organ_kind]=b);
  const provOpts=(sel,required)=>`<option value="">${required?"请选择供应商（必填）":"请选择供应商"}</option>`+provs.map(p=>
   `<option value="${esc(p.id)}" ${p.id===sel?"selected":""}>${esc(p.name)}</option>`).join("");
  const brainRow=()=>{const b=binds.brain||{};return `<div class="setRow"><b>决策模型（大脑）</b>
   <span class="badge">必填</span>
   <select id="bindProv-brain" required>${provOpts(b.provider_id||"",true)}</select>
   <select id="bindModelSel-brain"><option value="">选择模型（自动拉取）</option></select>
   <input id="bindModel-brain" placeholder="模型名（必填，可手填）" required value="${esc(b.model||"")}" style="width:180px">
   <button data-bind="brain" class="primary">保存绑定</button>
   <span class="muted" id="bindMsg-brain"></span>
   <span class="muted">${b.provider?esc(b.provider.name)+" · "+esc(b.model||b.provider.default_model||"未填模型"):"尚未绑定：接入 LLM 后 Agent 才能工作"}</span>
   <div class="muted">统一决策：只出决策单，不直接执行；执行失败升级回它裁决重试/停止。</div></div>`};
  const execRow=()=>{const b=binds.executor||{},mode=b.mode||"reuse_brain";
   const status=!binds.executor?"未绑定：本地执行器（绑了才走执行模型）":mode==="reuse_brain"?"复用决策模型执行":
    (b.provider?esc(b.provider.name)+" · "+esc(b.model||b.provider.default_model||"未填模型"):"专用执行模型未配置");
   return `<div class="setRow"><b>执行模型</b> <span class="badge">可选</span>
   <select id="bindMode-executor">
    <option value="reuse_brain" ${mode==="reuse_brain"?"selected":""}>复用决策模型</option>
    <option value="dedicated" ${mode==="dedicated"?"selected":""}>专用执行模型</option></select>
   <select id="bindProv-executor">${provOpts(b.provider_id||"",false)}</select>
   <select id="bindModelSel-executor"><option value="">选择模型（自动拉取）</option></select>
   <input id="bindModel-executor" placeholder="执行模型名（可手填）" value="${esc(b.model||"")}" style="width:180px">
   <button data-bind="executor" class="primary">保存</button>
   <span class="muted" id="bindMsg-executor"></span>
   <span class="muted">${status}</span>
   <div class="muted">按决策单干活并回传结果；建议用执行类模型，与决策模型分开绑。</div></div>`};
  const senseRow=(kind,label)=>{const b=binds[kind]||{},mode=b.mode||"reuse_brain";
   const status=mode==="reuse_brain"?"复用大脑模型":mode==="tool"?"本地工具（不绑模型）":
    (b.provider?esc(b.provider.name)+" · "+esc(b.model||b.provider.default_model||"未填模型"):"专用模型未配置");
   return `<div class="setRow"><b>${label}</b> <span class="badge">可选</span>
   <select id="bindMode-${kind}">
    <option value="reuse_brain" ${mode==="reuse_brain"?"selected":""}>复用大脑模型</option>
    <option value="dedicated" ${mode==="dedicated"?"selected":""}>专用模型</option>
    <option value="tool" ${mode==="tool"?"selected":""}>本地工具（不绑模型）</option></select>
   <select id="bindProv-${kind}">${provOpts(b.provider_id||"",false)}</select>
   <select id="bindModelSel-${kind}"><option value="">选择模型（自动拉取）</option></select>
   <input id="bindModel-${kind}" placeholder="专用模型名（可手填）" value="${esc(b.model||"")}" style="width:180px">
   <button data-bind="${kind}" class="primary">保存</button>
   <span class="muted" id="bindMsg-${kind}"></span>
   <span class="muted">${status}</span></div>`};
  const testState=JSON.parse(localStorage.getItem("prov_test_state")||"{}");
  el.innerHTML=`<h2>大脑与模型</h2>
  <div class="setRow"><b>八个器官，不是八个模型</b>
   <div class="muted" style="margin-top:6px;line-height:1.7">模型分三位：决策模型（大脑）必填，统一决策与规划；执行模型可选，默认复用决策模型，也可绑专用执行模型按计划产出；生图模型单独绑。对话框不显示模型、只显示上下文用量圆环，不用每次选模型；推理强度按任务自动调整。眼睛、耳朵是感知，优先复用大脑的多模态；框架、知识、记忆、手、工具靠实现与工具，不绑模型。</div></div>
  <div class="setRow"><div style="display:flex;align-items:center;gap:8px">
   <b>供应商（API 配置）</b><span class="muted">${provs.length} 家</span><span style="flex:1"></span>
   <button id="provAdd" class="primary">新增供应商</button></div>
   <div class="muted" style="margin-top:6px">先配置供应商；测试连接探活确认接口与密钥。下方绑定里选供应商后会自动拉取模型列表下拉选择，拉取失败可手填。密钥保存后只显示掩码，不回显明文。接口地址可不带 /v1，系统自动补并回退 /responses。</div>`
  +(provs.length?provs.map(p=>{const ts=testState[p.id];
    return `<div class="provcard"><div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
    <b>${esc(p.name)}</b><span class="badge kindbadge-${p.kind==="image"?"image":"inference"}">${p.kind==="image"?"生图":"推理"}</span>
    <span class="badge ${ts?(ts.ok?"okbadge":"badbadge"):""}">${ts?(ts.ok?"已连通":"连接失败"):"未测试"}</span>
    <span class="muted">${(p.bindings||[]).length} 个绑定在用</span></div>
    <div class="mono" style="margin-top:4px">${esc(p.base_url)}</div>
    <div class="muted">密钥 ${esc(p.api_key_masked||"未填")}${p.api_key_env?" · 环境变量 "+esc(p.api_key_env):""}${p.default_model?" · 默认模型 "+esc(p.default_model):""}</div>
    ${ts?`<div class="muted">${esc(ts.detail||"")}</div>`:""}
    <div style="margin-top:8px;display:flex;gap:6px;flex-wrap:wrap" data-provrow="${esc(p.id)}">
     <button data-provtest="${esc(p.id)}">测试连接</button>
     <button data-provedit="${esc(p.id)}">编辑</button>
     <button data-provdel="${esc(p.id)}">删除</button>
     <span class="muted" data-provmsg="${esc(p.id)}"></span></div></div>`}).join("")
   :'<div class="provcard muted">还没有供应商。点「新增供应商」先配一家（名称、接口地址、密钥），之后给大脑选供应商，模型列表会自动拉取下拉选择——接上一个 LLM 就能用。</div>')
  +`<div class="provcard" id="provForm" style="display:none"><b id="provFormTitle">新增供应商</b>
   <div style="margin-top:10px"><span class="muted" style="font-size:12px">类型</span>
    <span class="seg" id="provKindSeg"><button data-kind="inference" class="on">推理</button><button data-kind="image">生图</button></span>
    <span class="muted" id="provKindNote">绑给大脑/感官，对话与任务用</span></div>
   <label class="flabel">名称<input id="provName" placeholder="如：Codeer / Tk / 本地 Ollama"></label>
   <label class="flabel">接口地址<input id="provUrl" class="mono" placeholder="https://api.example.com/v1"></label>
   <label class="flabel">密钥<input id="provKey" type="password" class="mono" placeholder="sk-…（可留空，本地服务常不需要）"></label>
   <label class="flabel">扩展参数（JSON，可选）<textarea id="provExtra" rows="2" class="mono" placeholder='{"headers":{"X-Team":"a"}}'></textarea></label>
   <details style="margin-top:8px"><summary class="muted" style="cursor:pointer">高级：环境变量密钥 / 手填模型</summary>
    <label class="flabel">环境变量名<input id="provKeyEnv" placeholder="如 MY_API_KEY"></label>
    <label class="flabel">手填模型（逗号分隔）<input id="provModels" placeholder="拉取失败时的兜底列表"></label>
    <label class="flabel">默认模型<input id="provDefault" placeholder="未绑模型时用"></label></details>
   <div style="margin-top:12px;display:flex;gap:8px;align-items:center">
    <button id="provSave" class="primary">保存供应商</button>
    <button id="provReset">取消</button><span id="provMsg" style="color:#c81e1e;font-size:13px"></span></div></div></div>
  <h3>模型绑定（按当前空间）</h3>
  <div class="setRow muted">决策/执行分层：决策模型（大脑）必填、统一决策出决策单；执行模型可选、按单执行并回传，失败升级决策模型裁决。眼睛、耳朵可复用大脑、专用模型或本地工具。框架、知识、记忆、手、工具不绑模型。</div>`
  +brainRow()+execRow()+senseRow("eyes","眼睛")+senseRow("ears","耳朵")
  +(()=>{const b=binds.image||{};const imgProvs=provs.filter(p=>p.kind==="image");
   return `<div class="setRow"><b>生图</b> <span class="badge">可选</span>
   <select id="bindProv-image"><option value="">请选择生图供应商</option>${imgProvs.map(p=>
    `<option value="${esc(p.id)}" ${p.id===b.provider_id?"selected":""}>${esc(p.name)}</option>`).join("")}</select>
   <select id="bindModelSel-image"><option value="">选择模型（自动拉取）</option></select>
   <input id="bindModel-image" placeholder="生图模型名（可手填）" value="${esc(b.model||"")}" style="width:180px">
   <button data-bind="image" class="primary">保存</button>
   <span class="muted" id="bindMsg-image"></span>
   <span class="muted">${b.provider?esc(b.provider.name)+" · "+esc(b.model||b.provider.default_model||"未填模型"):"尚未绑定：先添加 kind=生图 的供应商，对话里说「画一张…」即可生图"}</span></div>`})();
  let editId=null,provKind="inference";
  const setKind=k=>{provKind=k;
   el.querySelectorAll("#provKindSeg button").forEach(b=>b.classList.toggle("on",b.dataset.kind===k));
   $("provKindNote").textContent=k==="image"?"绑到生图绑定位，出图用":"绑给大脑/感官，对话与任务用"};
  el.querySelectorAll("#provKindSeg button").forEach(b=>b.onclick=()=>setKind(b.dataset.kind));
  const fill=p=>{editId=p?p.id:null;$("provForm").style.display="";
   $("provFormTitle").textContent=p?"编辑供应商":"新增供应商";
   $("provName").value=p?p.name:"";setKind(p&&p.kind==="image"?"image":"inference");
   $("provUrl").value=p?p.base_url:"";$("provKey").value="";
   $("provKey").placeholder=p&&p.has_key?("已保存 "+(p.api_key_masked||"")+"，留空不改"):"sk-…（可留空，本地服务常不需要）";
   $("provKeyEnv").value=p?p.api_key_env:"";$("provModels").value=p?(p.models||[]).join(", "):"";
   $("provDefault").value=p?p.default_model:"";
   $("provExtra").value=p&&p.extra&&Object.keys(p.extra).length?JSON.stringify(p.extra):"";
   $("provMsg").textContent=""};
  el.querySelectorAll("[data-provedit]").forEach(b=>b.onclick=()=>{
   fill(provs.find(p=>p.id===b.dataset.provedit));$("provForm").scrollIntoView({behavior:"smooth"})});
  $("provAdd").onclick=()=>{fill(null);$("provName").focus()};
  $("provReset").onclick=()=>{editId=null;$("provForm").style.display="none"};
  $("provSave").onclick=async()=>{
   if(!$("provName").value.trim()){$("provMsg").textContent="先写供应商名称";return}
   if(!$("provUrl").value.trim()){$("provMsg").textContent="先填接口地址，如 https://api.example.com/v1";return}
   let extra={};
   try{extra=$("provExtra").value.trim()?JSON.parse($("provExtra").value):{}}
   catch(e){$("provMsg").textContent="扩展参数不是合法 JSON";return}
   if(typeof extra!=="object"||Array.isArray(extra)){$("provMsg").textContent="扩展参数要是一个 JSON 对象，或留空";return}
   const body={name:$("provName").value.trim(),base_url:$("provUrl").value.trim(),kind:provKind,
api_key:document.getElementById('provKey').value,
    api_key_env:$("provKeyEnv").value.trim(),
    models:$("provModels").value.split(",").map(x=>x.trim()).filter(Boolean),
    default_model:$("provDefault").value.trim(),extra};
   const r=await api("POST",editId?"/providers/"+editId:"/providers",body);
   if(r.ok){msg("供应商已保存");renderCat()}else $("provMsg").textContent=(r.data&&r.data.error)||"保存失败"};
  el.querySelectorAll("[data-provdel]").forEach(b=>b.onclick=()=>{
   const p=provs.find(x=>x.id===b.dataset.provdel)||{},bd=p.bindings||[];
   const row=el.querySelector(`[data-provrow="${b.dataset.provdel}"]`);
   row.innerHTML=`<span style="color:#c81e1e;font-size:12px">删除「${esc(p.name)}」？${bd.length?bd.length+" 个绑定会一并解除。":""}</span>
    <button data-provdelok="${esc(p.id)}" style="background:#c81e1e;color:#fff">确认删除</button>
    <button data-provdelno>取消</button><span class="muted" data-provmsg="${esc(p.id)}"></span>`;
   row.querySelector("[data-provdelno]").onclick=()=>renderCat();
   row.querySelector("[data-provdelok]").onclick=async()=>{
    const r=await api("DELETE","/providers/"+p.id+(bd.length?"?force=1":""));
    if(r.ok){msg("供应商已删除"+((r.data.unbound&&r.data.unbound.length)?"，已解绑 "+r.data.unbound.length+" 处":""));renderCat()}
    else{const m=row.querySelector("[data-provmsg]");if(m)m.textContent="删除失败："+((r.data&&r.data.error)||r.status)}}});
  el.querySelectorAll("[data-provtest]").forEach(b=>b.onclick=async()=>{
   const m=el.querySelector(`[data-provmsg="${b.dataset.provtest}"]`);m.textContent="测试中…";b.disabled=true;
   const r=await api("POST","/providers/"+b.dataset.provtest+"/test",{});
   const t=(r.data&&r.data.test)||{};
   const st=JSON.parse(localStorage.getItem("prov_test_state")||"{}");
   st[b.dataset.provtest]={ok:!!t.ok,detail:t.ok?("连接正常 "+t.latency_ms+"ms · "+(t.detail||t.model)):("连接失败："+(t.error||"未知"))};
   localStorage.setItem("prov_test_state",JSON.stringify(st));renderCat()});
  const syncSense=kind=>{const dedicated=$("bindMode-"+kind).value==="dedicated";
   $("bindProv-"+kind).disabled=!dedicated;$("bindModel-"+kind).disabled=!dedicated;
   $("bindModelSel-"+kind).disabled=!dedicated};
  const fetchModels=async kind=>{const pid=$("bindProv-"+kind).value,sel=$("bindModelSel-"+kind),
    inp=$("bindModel-"+kind),m=$("bindMsg-"+kind);
   sel.innerHTML='<option value="">选择模型（自动拉取）</option>';
   if(!pid){m.textContent="";return}
   m.textContent="拉取模型中…";
   const r=await api("GET","/providers/"+encodeURIComponent(pid)+"/models");
   const models=(r.data&&r.data.models)||[];
   if(r.ok&&models.length){sel.innerHTML='<option value="">选择模型</option>'+models.map(x=>
     `<option value="${esc(x)}" ${x===inp.value?"selected":""}>${esc(x)}</option>`).join("");
    m.textContent="已拉取 "+models.length+" 个模型"}
   else{const fb=(r.data&&r.data.fallback_models)||[];
    if(fb.length)sel.innerHTML='<option value="">手填模型（已存）</option>'+fb.map(x=>
      `<option value="${esc(x)}" ${x===inp.value?"selected":""}>${esc(x)}</option>`).join("");
    m.textContent="拉取失败："+((r.data&&r.data.error)||"未知")+"，可手填模型名"}};
  ["brain","executor","eyes","ears","image"].forEach(kind=>{
   $("bindProv-"+kind).onchange=()=>fetchModels(kind);
   $("bindModelSel-"+kind).onchange=()=>{const v=$("bindModelSel-"+kind).value;
    if(v)$("bindModel-"+kind).value=v};
   if($("bindProv-"+kind).value)fetchModels(kind)});
  ["executor","eyes","ears"].forEach(kind=>{syncSense(kind);
   $("bindMode-"+kind).onchange=()=>{syncSense(kind);
    if($("bindMode-"+kind).value==="dedicated")fetchModels(kind)}});
  el.querySelectorAll("[data-bind]").forEach(b=>b.onclick=async()=>{
   const kind=b.dataset.bind,mode=(kind==="brain"||kind==="image")?"dedicated":$("bindMode-"+kind).value;
   const r=await api("POST","/organs/binding",{workspace_id:workspaceId,organ_kind:kind,mode,
    provider_id:mode==="dedicated"?($("bindProv-"+kind).value||null):null,
    model:mode==="dedicated"?$("bindModel-"+kind).value.trim():""});
   if(r.ok){msg("绑定已保存");renderCat()}else msg((r.data&&r.data.error)||"绑定失败")});
  return}
 if(curCat==="器官"){el.innerHTML="<h2>器官</h2>"+(S.organs||[]).map(o=>
  `<div class="setRow"><b>${esc(o.kind)}</b> ${esc(o.name)} <span class="badge">${esc(o.health)}</span></div>`).join("")
  +'<p class="muted">八器官是框架必配，跟随平台，不在主界面展现。</p>';return}
 if(curCat==="连接器/渠道"){el.innerHTML="<h2>连接器/渠道</h2>"+(S.channels||[]).map(c=>
  `<div class="setRow"><b>${esc(c.name)}</b><div class="muted">${esc(JSON.stringify(c))}</div></div>`).join("");return}
 if(curCat==="设备"){el.innerHTML="<h2>设备</h2>"+((S.devices||[]).length?S.devices.map(d=>
  `<div class="setRow"><b>${esc(d.name||d.id)}</b> <span class="badge">${d.online?"在线":"离线"}</span></div>`).join("")
  :'<div class="setRow">暂无设备心跳。本机服务开着即可持续跑任务。</div>');return}
 if(curCat==="文件与产物"){const{data}=await api("GET","/files"+wsq());
  el.innerHTML="<h2>文件与产物</h2>"+(data&&data.files.length?data.files.map(f=>
   `<div class="setRow"><b>${esc(f.name)}</b> <span class="muted">${fmtSize(f.size)}</span>
    <button data-download="${esc(f.id)}">下载</button>
    <button class="danger" data-delfile="${esc(f.id)}">删除</button></div>`).join("")
   :'<div class="setRow">还没有文件，点输入框的 ＋ 上传（上限 520MB）。</div>');return}
 if(curCat==="工作区域"){const wa=await api("GET","/work-area"+wsq());
  const areas=wa.ok?wa.data.areas:[],active=wa.ok?wa.data.active:null;
  el.innerHTML="<h2>工作区域</h2><div class=\"muted\" style=\"margin-bottom:10px\">shell/文件操作限定在激活区域内,越界路径按权限拦截;在此切换/新增/删除,不在输入框常驻显示。</div>"
   +areas.map(a=>`<div class="setRow"><b>${esc(a.name)}</b> ${active&&a.id===active.id?'<span class="badge">激活中</span>':""}
     <div class="muted">${esc(a.path)} · 权限 ${{ask:"按需批准",full:"完全访问",readonly:"只读"}[a.permission]||a.permission}</div>
     ${active&&a.id===active.id?"":`<button data-waact="${a.id}">切换到此区域</button>`}
     <button class="danger" data-wadel="${a.id}">删除</button></div>`).join("")
   +`<div class="setRow"><b>新增工作区域</b><br>
     <input id="waName" placeholder="名称" style="width:28%">
     <input id="waPath" placeholder="本机目录路径,如 /home/me/project" style="width:44%">
     <select id="waPerm"><option value="ask">按需批准</option>
      <option value="full">完全访问</option><option value="readonly">只读</option></select>
     <button id="waAdd" class="primary">添加并激活</button></div>`;
  el.querySelectorAll("[data-waact]").forEach(b=>b.onclick=async()=>{
   await api("POST","/work-area/"+b.dataset.waact,{workspace_id:workspaceId,activate:true});
   renderCat();loadComposer();refreshRight()});
  el.querySelectorAll("[data-wadel]").forEach(b=>b.onclick=async()=>{
   await api("DELETE","/work-area/"+b.dataset.wadel+wsq());
   renderCat();loadComposer();refreshRight()});
  $("waAdd").onclick=async()=>{const{ok}=await api("POST","/work-area",
   {workspace_id:workspaceId,name:$("waName").value,path:$("waPath").value,
    permission:$("waPerm").value,activate:true});
   if(ok){msg("工作区域已添加");renderCat();loadComposer();refreshRight()}};return}
 if(curCat==="托管"){const en=await api("GET","/engine/status"+wsq());
  if(!en.ok){el.innerHTML="<h2>托管</h2>加载失败";return}
  const d=en.data;
  el.innerHTML=`<h2>托管</h2>
   <div class="setRow"><b>心跳</b><div class="muted">${d.heartbeat.online} 台设备在线,最近心跳 ${d.heartbeat.last_heartbeat?new Date(d.heartbeat.last_heartbeat*1000).toLocaleString():"无"}</div></div>
   <div class="setRow"><b>队列</b><div class="muted">执行中 ${d.queue.running} · 待批准 ${d.queue.awaiting_approval} · 追问排队 ${d.queue.queued_followups}</div></div>
   <div class="setRow"><b>巡查</b><div class="muted">调度器${d.patrol.scheduler.running?"运行中":"未运行"},已触发 ${d.patrol.scheduler.fired_total} 次${d.patrol.next_due?",下次 "+new Date(d.patrol.next_due*1000).toLocaleString():""}</div></div>
   <div class="setRow"><b>主动跟进</b><div class="muted">${d.proactive.items.length?d.proactive.items.map(i=>esc(i.text)).join("<br>"):"暂无待跟进"}<br>${esc(d.note)}</div></div>`;return}
 if(curCat==="记忆与知识"){const m=await api("GET","/memory"+wsq());
  el.innerHTML=`<h2>记忆与知识</h2><div class="setRow"><input id="memIn" placeholder="提一条候选记忆" style="width:70%">
   <button id="memAdd" class="primary">提候选</button></div>`
   +(m.ok?m.data.memories.map(x=>`<div class="setRow">${esc(x.content)} <span class="badge">${esc(x.status)}</span>
     ${x.status==="candidate"?`<button data-mem="confirm" data-id="${x.id}">确认</button>
     <button class="danger" data-mem="reject" data-id="${x.id}">拒绝</button>`:""}</div>`).join(""):"")
   +`<div class="setRow"><b>加知识</b><br><input id="knT" placeholder="标题" style="width:70%"><br>
     <textarea id="knB" placeholder="内容" style="width:100%;margin-top:6px"></textarea>
     <button id="knAdd" class="primary">添加</button></div>`;
  $("memAdd").onclick=async()=>{const v=$("memIn").value.trim();if(!v)return;
   await api("POST","/memory",{kind:"note",content:v,source:"workbench-ui",workspace_id:workspaceId});renderCat()};
  el.querySelectorAll("[data-mem]").forEach(b=>b.onclick=async()=>{
   await api("POST","/memory/"+b.dataset.id+"/"+b.dataset.mem,{});renderCat()});
  const kn=await api("GET","/knowledge"+wsq());
  if(kn.ok&&kn.data.hits.length)el.innerHTML+=kn.data.hits.map(k=>`<div class="setRow"><b>${esc(k.title||"知识")}</b>
   <span class="badge">${esc(k.domain||"待确认")}${k.confidence?" "+Math.round(k.confidence*100)+"%":""}</span>
   <span class="muted">${esc((k.body||"").slice(0,80))}</span>
   <select data-kncorrect="${k.id}"><option value="">纠正领域…</option>${["编程","视频","音乐","商业","健康","学习","生活"].map(d=>`<option ${d===k.domain?"selected":""}>${d}</option>`).join("")}</select></div>`).join("");
  el.querySelectorAll("[data-kncorrect]").forEach(sel=>sel.onchange=async()=>{if(!sel.value)return;
   await api("POST","/knowledge/"+sel.dataset.kncorrect+"/correct",{workspace_id:workspaceId,domain:sel.value});renderCat()});
  $("knAdd").onclick=async()=>{const{data}=await api("POST","/knowledge",
   {workspace_id:workspaceId,title:$("knT").value,body:$("knB").value});
   msg("知识已添加，自动分类："+((data&&data.knowledge&&data.knowledge.domain)||"待确认"));renderCat()};return}
 if(curCat==="任务与调度"){const sch=await api("GET","/schedules"+wsq());
  el.innerHTML=`<h2>任务与调度</h2><div class="setRow">调度器：${S.scheduler&&S.scheduler.running?"运行中":"未运行"}
   · 已触发 ${(S.scheduler||{}).fired_total||0} 次</div>
   <div class="setRow"><input id="schGoal" placeholder="预定任务，如：巡检设备状态" style="width:55%">
   <input id="schInt" type="number" value="3600" style="width:90px"> 秒
   <button id="schAdd" class="primary">添加</button></div>`
   +(sch.ok?sch.data.schedules.map(x=>`<div class="setRow"><b>${esc(x.goal)}</b>
     <span class="muted">每 ${x.interval_s}s · 已跑 ${x.runs}</span>
     <button data-sched="${x.id}" data-en="${x.enabled?0:1}">${x.enabled?"停用":"启用"}</button>
     <button class="danger" data-delsch="${x.id}">删除</button></div>`).join(""):"");
  $("schAdd").onclick=async()=>{const g=$("schGoal").value.trim();if(!g)return;
   await api("POST","/schedules",{goal:g,workspace_id:workspaceId,
    interval_s:parseFloat($("schInt").value)||3600});renderCat();refreshRight()};
  el.querySelectorAll("[data-delsch]").forEach(b=>b.onclick=async()=>{
   await api("DELETE","/schedules/"+b.dataset.delsch);renderCat();refreshRight()});return}
 if(curCat==="权限与安全"){el.innerHTML=`<h2>权限与安全</h2>
  <div class="setRow"><b>当前身份</b><div class="muted">${esc((S.principal||{}).role||"")} ${esc((S.principal||{}).workspace_id||"")}</div></div>
  <div class="setRow"><b>空间令牌</b><div class="muted">轮换后旧令牌失效，明文只显示一次</div>
  <button id="rotTok">轮换当前空间令牌</button> <span id="tokOut" class="muted"></span></div>`;
  $("rotTok").onclick=async()=>{const{ok,data}=await api("POST",
   "/workspaces/"+encodeURIComponent(workspaceId)+"/token",{});
   if(ok)$("tokOut").textContent=data.token};return}
 if(curCat==="学习与日志"){const l=await api("GET","/learning"+wsq());
  const au=await api("GET","/audit"+wsq()+"&limit=30");
  el.innerHTML="<h2>学习与日志</h2><h3>自我学习</h3>"
   +(l.ok&&l.data.learning.length?l.data.learning.map(x=>
     `<div class="setRow">${esc(x.summary)}</div>`).join(""):'<div class="setRow">暂无，任务完成后自动提炼候选。</div>')
   +"<h3>审计日志</h3>"+(au.ok?au.data.audit.map(a=>
     `<div class="setRow">${esc(a.action)} ${esc(a.detail||"")} <span class="muted">${new Date(a.ts*1000).toLocaleString()}</span></div>`).join(""):"");return}
 if(curCat==="数据"){el.innerHTML=`<h2>数据</h2><div class="setRow"><b>导出当前空间</b>
  <div class="muted">对话、任务、文件清单、预定任务、学习与审计，JSON</div>
  <button id="exportBtn" class="primary">备份导出（不含密钥）</button> <button id="autoBackupBtn">立即自动备份</button> <span class="muted">导入恢复到新空间走 POST /backup/import；删除空间为软删可恢复</span></div>`;
  $("exportBtn").onclick=async()=>{const{ok,data}=await api("GET","/export"+wsq());if(!ok)return;
   const a=document.createElement("a");
   a.href=URL.createObjectURL(new Blob([JSON.stringify(data,null,2)],{type:"application/json"}));
   a.download="workspace-backup.json";a.click()};
  const ab=$("autoBackupBtn");if(ab)ab.onclick=async()=>{const{ok,data}=await api("POST","/backup/auto",{workspace_id:workspaceId});msg(ok?("自动备份完成 "+(data.path||"")):"自动备份失败")};return}}
/* SSE 动态(token 模式 EventSource 带不了头,如实提示回退轮询) */
function setupEvents(){if(es){es.close();es=null}
 if(token){$("sseStatus").textContent="";return}
 es=new EventSource("/events");
 es.onopen=()=>$("sseStatus").textContent="";
 es.onerror=()=>$("sseStatus").textContent="重连中…";
 ["task_state","chat_message","file_uploaded","schedule_fired","learning_candidate","change_review"].forEach(n=>
  es.addEventListener(n,()=>{refreshChat();refreshFiles();refreshRight()}));
 const _syncLive=e=>{try{const d=JSON.parse(e.data||"{}");
   if(d.text){const tt=$("thinkStatusText");
    if(tt&&(!d.task_id||tt.dataset.task===d.task_id))tt.textContent=d.text;
    document.querySelectorAll("[data-liveact]").forEach(x=>{
     if(!d.task_id||x.dataset.liveact===d.task_id)x.textContent=d.text})}
  }catch(err){}};
 es.addEventListener("activity",e=>{_syncLive(e);refreshRight();if(detailTaskId)refreshChat()});
 es.addEventListener("task_step",e=>{_syncLive(e);refreshChat();refreshRight()})}
/* 初次访问:先探活,服务要令牌且本地没有/不对就立刻弹填写;填完存 localStorage 永久授权,之后不再问 */
async function boot(){try{
  const r=await fetch("/workspaces",{headers:token?{Authorization:"Bearer "+token}:{}});
  if(r.status===401){showTokenGate(token?"本地保存的令牌已失效，重新粘贴一次。":"");return}
 }catch(e){}
 hideTokenGate();setupEvents();refreshAll();
 const _bh=location.hash.match(/browser=([^&]+)/);
 if(_bh)openBrowser(decodeURIComponent(_bh[1]))}
boot();
/* 实时刷新:有运行中任务 1 秒一轮(每步命令/文件实时跟随),空闲 5 秒 */
(function poll(){setTimeout(()=>{if(!gateShown){refreshChat();
 if(activeTab==="changes")refreshChangesPane();
 else if(activeTab==="artifacts")refreshArtifactsPane();refreshRight()}
 poll()},allTasks.some(t=>isRunning(t.state))?1000:5000)})();
</script></body></html>
'''

def make_handler(service):
    token = os.environ.get("AGENT_SERVICE_TOKEN")
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def _json(self, code, obj):
            body = json.dumps(obj, ensure_ascii=False, default=str).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body))); self.end_headers()
            self.wfile.write(body)
        def _err(self, code, msg): self._json(code, {"ok": False, "error": msg})
        def _html(self, code, text):
            body = text.encode()
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", str(len(body))); self.end_headers()
            self.wfile.write(body)
        def _auth(self):
            """身份权限(大脑#203): 服务令牌=管理员;空间令牌=仅本空间;
            未设服务令牌且未带令牌=本机开放管理员(默认绑127.0.0.1)。"""
            auth = self.headers.get("Authorization") or ""
            bearer = auth[7:] if auth.startswith("Bearer ") else ""
            if bearer and service.hosted and service.hosted.token_revoked(bearer):
                self._err(401, "令牌已撤销/已退出,请更换令牌"); return False
            if token and bearer == token:
                self.principal = {"role": "admin", "workspace_id": None, "actor": "admin"}
            elif bearer and service.hosted and service.hosted.workspace_for_token(bearer):
                wid = service.hosted.workspace_for_token(bearer)
                self.principal = {"role": "workspace", "workspace_id": wid,
                                  "actor": f"workspace:{wid}"}
            elif not token and not bearer:
                self.principal = {"role": "admin", "workspace_id": None, "actor": "local-admin"}
            else:
                service.audit("anonymous", None, "auth_denied", self.path, "令牌无效", "denied")
                self._err(401, "未授权: 须带服务令牌或空间令牌"); return False
            return True
        def _wid(self, q, body=None):
            """解析目标空间并做作用域校验;越权返回 None 并已回 403。"""
            wid = (body or {}).get("workspace_id") or q.get("workspace_id", [None])[0]
            pr = getattr(self, "principal", {"role": "admin"})
            if pr["role"] == "workspace":
                if wid and wid != pr["workspace_id"]:
                    service.audit(pr["actor"], wid, "scope_denied", self.path,
                                  f"空间令牌仅限 {pr['workspace_id']}", "denied")
                    self._denied = True
                    self._err(403, "空间令牌无权访问其他空间"); return None
                return pr["workspace_id"]
            return wid
        def _admin_only(self):
            pr = getattr(self, "principal", {"role": "admin"})
            if pr["role"] != "admin":
                service.audit(pr["actor"], pr.get("workspace_id"), "admin_denied",
                              self.path, "需管理员令牌", "denied")
                self._err(403, "需管理员令牌"); return False
            return True
        def _task_scope_ok(self, t):
            pr = getattr(self, "principal", {"role": "admin"})
            if pr["role"] == "workspace" and t.workspace_id != pr["workspace_id"]:
                service.audit(pr["actor"], t.workspace_id, "scope_denied", t.id,
                              "跨空间任务访问", "denied")
                self._err(403, "空间令牌无权访问其他空间任务"); return False
            return True
        _media_tickets = {}
        def _media_ticket(self, file_id):
            import secrets as _sec
            t = _sec.token_urlsafe(24)
            self._media_tickets[t] = (file_id, time.time() + 3600)
            return t
        def _ticket_ok(self, file_id, ticket):
            v = self._media_tickets.get(ticket or "")
            return bool(v and v[0] == file_id and v[1] > time.time())
        def _stream_file(self, file_id):
            """GET /files/{id}/stream:内嵌播放流式发送,支持 Range 拖动进度。
            鉴权:正常令牌或预览接口发的一次性媒体票据(<video> 带不了头)。"""
            from .artifacts import ArtifactError
            if not service.hosted: return self._err(501, "托管未接入")
            meta = service.hosted.artifacts.get_file(file_id)
            if not meta: return self._err(404, "文件不存在")
            path = service.hosted.artifacts.file_path(file_id)
            if not path or not os.path.isfile(path):
                return self._err(500, "文件内容缺失")
            size = meta["size"]; start, end = 0, size - 1
            rng = self.headers.get("Range") or ""
            m = re.match(r"bytes=(\d*)-(\d*)$", rng.strip())
            if m and (m.group(1) or m.group(2)):
                if m.group(1):
                    start = int(m.group(1))
                    end = int(m.group(2)) if m.group(2) else size - 1
                else:
                    start = max(0, size - int(m.group(2)))
                if start > end or start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers(); return
                end = min(end, size - 1)
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            else:
                self.send_response(200)
            self.send_header("Content-Type", meta["content_type"])
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            self.end_headers()
            try:
                with open(path, "rb") as f:
                    f.seek(start); remain = end - start + 1
                    while remain > 0:
                        chunk = f.read(min(1024 * 1024, remain))
                        if not chunk: break
                        self.wfile.write(chunk); remain -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
        def _download_file(self, file_id):
            """GET /files/{id}/download: 空间作用域校验后发字节(sha256 已校验)。"""
            from urllib.parse import quote
            from .artifacts import ArtifactError
            if not service.hosted: return self._err(501, "托管未接入")
            meta = service.hosted.artifacts.get_file(file_id)
            if not meta: return self._err(404, "文件不存在")
            pr = self.principal
            if pr["role"] == "workspace" and meta["workspace_id"] != pr["workspace_id"]:
                service.audit(pr["actor"], meta["workspace_id"], "scope_denied",
                              file_id, "跨空间文件下载", "denied")
                return self._err(403, "空间令牌无权下载其他空间文件")
            try:
                meta, data = service.hosted.artifacts.read_file(file_id)
            except ArtifactError as e:
                return self._err(e.status, e.message)
            service.audit(pr["actor"], meta["workspace_id"], "file_download",
                          file_id, meta["name"])
            self.send_response(200)
            self.send_header("Content-Type", meta["content_type"])
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Disposition",
                             f"attachment; filename*=UTF-8''{quote(meta['name'])}")
            self.send_header("X-Content-Sha256", meta["sha256"])
            self.end_headers(); self.wfile.write(data)
        def _preview_file(self, file_id):
            """GET /files/{id}/preview:右侧预览(图片纠正类型/md表格/csv/docx/xlsx/pptx/pdf/html)。"""
            from .artifacts import ArtifactError
            from .preview import extract_preview
            if not service.hosted: return self._err(501, "托管未接入")
            meta = service.hosted.artifacts.get_file(file_id)
            if not meta: return self._err(404, "文件不存在")
            pr = self.principal
            if pr["role"] == "workspace" and meta["workspace_id"] != pr["workspace_id"]:
                service.audit(pr["actor"], meta["workspace_id"], "scope_denied",
                              file_id, "跨空间文件预览", "denied")
                return self._err(403, "空间令牌无权预览其他空间文件")
            if meta["size"] > 16 * 1024 * 1024:
                ext = os.path.splitext(meta["name"].lower())[1]
                ct = (meta.get("content_type") or "").lower()
                kind = ("audio" if ct.startswith("audio/") or ext in
                        (".mp3",".wav",".m4a",".ogg",".flac",".aac",".opus")
                        else "video" if ct.startswith("video/") or ext in
                        (".mp4",".webm",".mov",".m4v",".ogv",".mkv")
                        else "image" if ct.startswith("image/")
                        else "pdf" if ext == ".pdf" else "binary")
                if kind == "binary":
                    return self._json(200, {"ok": True, "file": meta,
                        "kind": "binary",
                        "error": "大文件不支持内嵌预览,请下载查看"})
                url = (f"/files/{file_id}/stream?ticket="
                       + self._media_ticket(file_id))
                return self._json(200, {"ok": True, "file": meta,
                    "kind": kind, "content_type": meta["content_type"],
                    "stream_url": url})
            try:
                meta, data = service.hosted.artifacts.read_file(file_id)
            except ArtifactError as e:
                return self._err(e.status, e.message)
            return self._json(200, {"ok": True, "file": meta,
                                    **extract_preview(meta, data)})
        def _body(self):
            try: n = int(self.headers.get("Content-Length") or 0)
            except ValueError: return None
            if n < 0 or n > 16 * 1024 * 1024: return None
            if not n: return {}
            try:
                v = json.loads(self.rfile.read(n) or b"{}")
                return v if isinstance(v, dict) else None
            except Exception: return None
        def do_GET(self):
            u = urlparse(self.path); q = parse_qs(u.query); path = u.path.rstrip("/") or "/"
            if path == "/ui": return self._html(200, UI_HTML)  # 静态壳免鉴权,数据端点仍鉴权
            if path.startswith("/files/") and path.endswith("/stream"):
                fid = path.split("/")[2]
                if self._ticket_ok(fid, q.get("ticket", [""])[0]):
                    return self._stream_file(fid)
                if not self._auth(): return
                pr = self.principal
                meta = service.hosted.artifacts.get_file(fid) if service.hosted else None
                if meta and pr["role"] == "workspace" and \
                        meta["workspace_id"] != pr["workspace_id"]:
                    return self._err(403, "空间令牌无权访问其他空间文件")
                return self._stream_file(fid)
            if not self._auth(): return
            try:
                if path in ("/", "/health"):
                    return self._json(200, {"ok": True, "service": "agent-runtime",
                        "missing_organs": service.rt.registry.missing_kinds(),
                        "health": service.rt.health(), "tasks": len(service.rt.tasks),
                        "workspaces": len(service.hosted.list_workspaces()) if service.hosted else 0,
                        "devices_online": sum(1 for d in service.hosted.list_devices() if d["online"])
                            if service.hosted else 0})
                if path == "/organs":
                    return self._json(200, {"ok": True, "organs": service.rt.registry.list(),
                                            "missing": service.rt.registry.missing_kinds()})
                if path == "/shell/status" or path == "/shell/jobs" or path.startswith("/shell/jobs/"):
                    if not self._admin_only(): return
                    from .shelltool import ShellError
                    try:
                        if path == "/shell/status":
                            return self._json(200, {"ok": True, **service.shell.status()})
                        if path == "/shell/jobs":
                            return self._json(200, {"ok": True,
                                                    "jobs": service.shell.list_jobs()})
                        return self._json(200, {"ok": True,
                            "job": service.shell.poll(path.split("/")[3])})
                    except ShellError as e:
                        return self._json(e.status, {"ok": False, "error": e.message,
                                                     "kind": e.kind})
                if path == "/tasks":
                    wid = self._wid(q)
                    if getattr(self, "_denied", False): return
                    state = q.get("state", [""])[0]
                    groups = {"running": ("created","planning","running","checking"),
                              "awaiting_approval": ("awaiting_approval",),
                              "done": ("done",), "failed": ("failed",),
                              "stopped": ("stopped",)}
                    if state and state not in groups and state not in (
                            "created","planning","checking"):
                        return self._err(400, "state 须为 running/awaiting_approval/done/failed/stopped")
                    want = groups.get(state, (state,) if state else None)
                    scoped = [t for t in service.rt.tasks.values()
                              if not wid or t.workspace_id == wid]
                    counts = {k: sum(1 for t in scoped if t.state in v)
                              for k, v in groups.items()}
                    counts["all"] = len(scoped)
                    return self._json(200, {"ok": True, "counts": counts, "tasks":
                        [service.task_dict(t) for t in scoped
                         if want is None or t.state in want]})
                if path == "/changes":
                    if not service.hosted: return self._err(501, "托管未接入")
                    wid = self._wid(q)
                    if getattr(self, "_denied", False): return
                    wid = wid or "default"
                    if not service.hosted.get_workspace(wid):
                        return self._err(404, "空间不存在")
                    from .artifacts import ArtifactError
                    try:
                        changes = service.hosted.artifacts.list_changes(
                            wid, q.get("status", [""])[0] or None)
                    except ArtifactError as e:
                        return self._err(e.status, e.message)
                    for c in changes:
                        t = service.rt.tasks.get(c["task_id"])
                        c["task_goal"] = t.goal if t else ""
                        c["task_state"] = t.state if t else ""
                    counts = {}
                    for c in service.hosted.artifacts.list_changes(wid):
                        counts[c["status"]] = counts.get(c["status"], 0) + 1
                    counts["all"] = sum(counts.values())
                    return self._json(200, {"ok": True, "workspace_id": wid,
                                            "counts": counts, "changes": changes})
                if path == "/files":
                    if not service.hosted: return self._err(501, "托管未接入")
                    wid = self._wid(q)
                    if getattr(self, "_denied", False): return
                    wid = wid or "default"
                    if not service.hosted.get_workspace(wid):
                        return self._err(404, "空间不存在")
                    return self._json(200, {"ok": True, "workspace_id": wid,
                        "files": service.hosted.artifacts.list_files(wid)})
                if path.startswith("/files/") and path.endswith("/download"):
                    return self._download_file(path.split("/")[2])
                if path.startswith("/files/") and path.endswith("/preview"):
                    return self._preview_file(path.split("/")[2])
                if path.startswith("/tasks/") and (path.endswith("/followups")
                        or path.endswith("/subagents")):
                    t = service.rt.tasks.get(path.split("/")[2])
                    if not t: return self._err(404, "任务不存在")
                    if not self._task_scope_ok(t): return
                    if path.endswith("/followups"):
                        return self._json(200, {"ok": True, "task_id": t.id,
                            "followups": service.hosted.list_followups(task_id=t.id)
                            if service.hosted else []})
                    return self._json(200, {"ok": True, **service.subagent_summary(t.id)})
                if path.startswith("/tasks/") and path.endswith("/artifacts"):
                    if not service.hosted: return self._err(501, "托管未接入")
                    t = service.rt.tasks.get(path.split("/")[2])
                    if not t: return self._err(404, "任务不存在")
                    if not self._task_scope_ok(t): return
                    return self._json(200, {"ok": True, "task_id": t.id,
                        "workspace_id": t.workspace_id,
                        "artifacts": service.hosted.artifacts.list_task_artifacts(
                            t.id, t.workspace_id)})
                if path.startswith("/tasks/") and path.endswith("/layered"):
                    if not service.hosted: return self._err(501, "托管未接入")
                    t = service.rt.tasks.get(path.split("/")[2])
                    if not t: return self._err(404, "任务不存在")
                    if not self._task_scope_ok(t): return
                    rec = service.hosted.layered_records(t.id, t.workspace_id)
                    return self._json(200, {"ok": True, "task_id": t.id,
                        "workspace_id": t.workspace_id, "state": t.state,
                        "decision_model": getattr(t,"decision_model",""),
                        "executor_model": getattr(t,"executor_model",""),
                        "escalations": getattr(t,"escalations",0), **rec})
                if path.startswith("/tasks/"):
                    t = service.rt.tasks.get(path.split("/")[2])
                    if not t: return self._err(404, "任务不存在")
                    if not self._task_scope_ok(t): return
                    d = service.task_dict(t)
                    if service.rt.store: d["events"] = service.rt.store.events(t.id)
                    return self._json(200, {"ok": True, "task": d})
                if path.startswith("/changes/"):
                    if not service.hosted: return self._err(501, "托管未接入")
                    parts = path.split("/")
                    try: cid = int(parts[2])
                    except (ValueError, IndexError): return self._err(404, "变更不存在")
                    action = parts[3] if len(parts) > 3 else ""
                    if action not in ("accept", "undo"):
                        return self._err(404, f"未知动作 {action}")
                    ch = service.hosted.artifacts.get_change(cid)
                    if not ch: return self._err(404, "变更不存在")
                    if self.principal["role"] == "workspace" and \
                            ch["workspace_id"] != self.principal["workspace_id"]:
                        service.audit(self.principal["actor"], ch["workspace_id"],
                                      "scope_denied", cid, "跨空间变更", "denied")
                        return self._err(403, "空间令牌无权操作其他空间变更")
                    from .artifacts import ArtifactError
                    try:
                        out = service.hosted.artifacts.set_change_status(
                            cid, "accepted" if action == "accept" else "undone",
                            actor=self.principal["actor"])
                    except ArtifactError as e:
                        return self._err(e.status, e.message)
                    service.audit(self.principal["actor"], ch["workspace_id"],
                                  f"change_{action}", cid,
                                  f"task={ch['task_id']} file={ch['file_id']} "
                                  f"target={ch.get('target_path') or ''} "
                                  f"rolled_back={out.get('rolled_back')}")
                    service.publish({"type": "change_review", "change_id": cid,
                                     "task_id": ch["task_id"],
                                     "workspace_id": ch["workspace_id"]})
                    return self._json(200, {"ok": True, "change": out,
                        "rolled_back": bool(out.get("rolled_back")),
                        "rollback_reason": out.get("rollback_reason") or ""})
                if path == "/memory":
                    if not service.rt.memory: return self._err(501, "记忆未接入")
                    only = q.get("only_confirmed", ["0"])[0] in ("1", "true")
                    wid = self._wid(q)
                    if getattr(self, "_denied", False): return
                    return self._json(200, {"ok": True, "memories":
                        service.rt.memory.recall(q.get("q", [""])[0], only_confirmed=only,
                            workspace_id=wid)})
                if path == "/knowledge":
                    hits = service.knowledge.search(q.get("q", [""])[0]) if service.knowledge else []
                    wid = self._wid(q)
                    if getattr(self, "_denied", False): return
                    domains=[]
                    if service.hosted and wid:
                        hits = service.hosted.search_knowledge(wid, q.get("q", [""])[0],
                            domain=q.get("domain",[None])[0] or None) + hits
                        domains = service.hosted.knowledge_domains(wid)
                    return self._json(200, {"ok": True, "hits": hits, "domains": domains})
                if path == "/ears/ready":
                    if not service.ears: return self._err(501, "耳朵未接入")
                    return self._json(200, {"ok": True, **service.ears.transcribe_ready()})
                if path == "/workspaces":
                    if not self._admin_only(): return
                    if not service.hosted: return self._err(501, "托管未接入")
                    return self._json(200, {"ok": True, "workspaces": service.hosted.list_workspaces()})
                if path == "/devices":
                    if not service.hosted: return self._err(501, "托管未接入")
                    wid = self._wid(q)
                    if getattr(self, "_denied", False): return
                    return self._json(200, {"ok": True, "devices": service.hosted.list_devices(wid)})
                if path == "/schedules":
                    if not service.hosted: return self._err(501, "托管未接入")
                    wid = self._wid(q)
                    if getattr(self, "_denied", False): return
                    return self._json(200, {"ok": True, "schedules": service.hosted.list_schedules(wid)})
                if path == "/learning":
                    if not service.hosted: return self._err(501, "托管未接入")
                    wid = self._wid(q)
                    if getattr(self, "_denied", False): return
                    return self._json(200, {"ok": True, "learning": service.hosted.learning_log(wid)})
                if path == "/organs/config":
                    if not service.hosted: return self._err(501, "托管未接入")
                    wid = self._wid(q)
                    if getattr(self, "_denied", False): return
                    return self._json(200, {"ok": True, "configs":
                        service.hosted.organ_configs(wid or "default")})
                if path == "/whoami":
                    return self._json(200, {"ok": True, **self.principal})
                if path == "/chat":
                    if not service.hosted: return self._err(501, "托管未接入")
                    wid = self._wid(q)
                    if getattr(self, "_denied", False): return
                    wid = wid or "default"
                    return self._json(200, {"ok": True, "workspace_id": wid,
                        "messages": service.hosted.chat_messages(wid)})
                if path == "/scheduler":
                    return self._json(200, {"ok": True, "scheduler": service.scheduler.status()})
                if path == "/channels":
                    return self._json(200, {"ok": True, "channels": service.channels.list()})
                if path == "/usage":
                    if not service.hosted: return self._err(501, "托管未接入")
                    wid = self._wid(q) or "default"
                    if getattr(self, "_denied", False): return
                    return self._json(200, {"ok": True, "workspace_id": wid,
                        "usage": service.hosted.usage_summary(
                            wid, q.get("task_id", [None])[0])})
                if path == "/mcp":
                    if not service.hosted: return self._err(501, "托管未接入")
                    wid = self._wid(q) or "default"
                    if getattr(self, "_denied", False): return
                    return self._json(200, {"ok": True, "workspace_id": wid,
                        "servers": service.hosted.list_mcp_servers(wid)})
                if path == "/device-jobs":
                    if not service.hosted: return self._err(501, "托管未接入")
                    wid = self._wid(q) or "default"
                    if getattr(self, "_denied", False): return
                    return self._json(200, {"ok": True, "workspace_id": wid,
                        "jobs": service.hosted.list_device_jobs(wid)})
                if path == "/audit":
                    if not service.hosted: return self._err(501, "托管未接入")
                    wid = self._wid(q)
                    if getattr(self, "_denied", False): return
                    return self._json(200, {"ok": True, "audit": service.hosted.audit_log(
                        wid, q.get("action", [None])[0], max(1,min(1000,int(q.get("limit", ["100"])[0]))))})
                if path == "/metrics":
                    states = {}
                    for t in service.rt.tasks.values(): states[t.state] = states.get(t.state, 0) + 1
                    return self._json(200, {"ok": True, "tasks_by_state": states,
                        "scheduler": service.scheduler.status(),
                        "devices_online": sum(1 for d in service.hosted.list_devices() if d["online"])
                            if service.hosted else 0,
                        "audit_total": len(service.hosted.audit_log(limit=100000))
                            if service.hosted else 0,
                        "channels": service.channels.list()})
                if path in ("/goals", "/ideas", "/search"):
                    if not service.hosted: return self._err(501, "托管未接入")
                    wid = self._wid(q)
                    if getattr(self, "_denied", False): return
                    wid = wid or "default"
                    if path == "/goals":
                        return self._json(200, {"ok": True, "goals": service.hosted.list_goals(wid)})
                    if path == "/ideas":
                        return self._json(200, {"ok": True, "ideas": service.hosted.list_ideas(wid)})
                    query = q.get("q", [""])[0].strip()
                    if not query: return self._err(400, "q 必填")
                    return self._json(200, {"ok": True, "q": query,
                        "results": service.hosted.search(wid, query)})
                if path == "/providers":
                    if not self._admin_only(): return
                    if not service.hosted: return self._err(501, "托管未接入")
                    return self._json(200, {"ok": True,
                        "providers": service.hosted.providers.list_providers()})
                if path.startswith("/providers/") and path.endswith("/models"):
                    if not self._admin_only(): return
                    if not service.hosted: return self._err(501, "托管未接入")
                    pid = path.split("/")[2]
                    r = service.hosted.providers.list_models(pid)
                    service.audit(self.principal["actor"], None, "provider_models", pid,
                                  f"ok={r.get('ok')} n={len(r.get('models') or [])}",
                                  "ok" if r.get("ok") else "failed")
                    return self._json(200 if r.get("ok") else 502,
                                      {"ok": r.get("ok", False), **r})
                if path == "/organs/bindings":
                    if not service.hosted: return self._err(501, "托管未接入")
                    wid = self._wid(q)
                    if getattr(self, "_denied", False): return
                    return self._json(200, {"ok": True, "workspace_id": wid or "default",
                        "bindings": service.hosted.providers.list_bindings(wid or "default")})
                if path == "/composer":
                    if not service.hosted: return self._err(501, "托管未接入")
                    wid = self._wid(q)
                    if getattr(self, "_denied", False): return
                    wid = wid or "default"
                    bindings = service.hosted.providers.list_bindings(wid)
                    brain_b = next((b for b in bindings if b.get("organ_kind")=="brain"), {})
                    prov = brain_b.get("provider") or {}
                    models = list(dict.fromkeys([m for m in
                        ([brain_b.get("model"), prov.get("default_model")] + (prov.get("models") or [])) if m]))
                    return self._json(200, {"ok": True, "workspace_id": wid,
                        "permission": service.hosted.get_pref(wid, "permission", "ask"),
                        "permission_options": [{"id":"ask","name":"按需批准"},{"id":"full","name":"允许完全访问"}],
                        "model": {"provider_id": brain_b.get("provider_id"),
                                  "provider_name": prov.get("name",""),
                                  "model": brain_b.get("model") or prov.get("default_model",""),
                                  "models": models},
                        "decision_model": service.decision_label(wid),
                        "executor_model": service.executor_for(wid)[1],
                        "image_model": service.image_label(wid),
                        "reasoning": "auto",
                        "work_area": service.work_area_status(wid),
                        "context_usage": service.context_status(wid, persist=False)["usage"],
                        "references": {
                            "memory": service.rt.memory.recall("", only_confirmed=True, limit=20, workspace_id=wid) if service.rt.memory else [],
                            "knowledge": service.hosted.search_knowledge(wid, "", limit=20),
                            "files": service.hosted.artifacts.list_files(wid)},
                        "placeholders": {}})
                if path == "/settings":
                    # round12 补:设置弹窗汇总(不回任何密钥)
                    wid = self._wid(q)
                    if getattr(self, "_denied", False): return
                    wid = wid or "default"
                    return self._json(200, {"ok": True, "workspace_id": wid,
                        "principal": self.principal,
                        "brain": {"name": getattr(service.brain, "name", "brain")},
                        "organs": service.rt.registry.list(),
                        "organ_configs": service.hosted.organ_configs(wid) if service.hosted else [],
                        "channels": service.channels.list(),
                        "scheduler": service.scheduler.status(),
                        "devices": service.hosted.list_devices(wid) if service.hosted else [],
                        "providers": service.hosted.providers.list_providers() if (service.hosted and self.principal["role"]=="admin") else [],
                        "organ_bindings": service.hosted.providers.list_bindings(wid) if service.hosted else []})
                if path == "/browser/status":
                    try:
                        import playwright  # noqa
                        _pw = True
                    except Exception:
                        _pw = False
                    return self._json(200, {"ok": True, "playwright": _pw,
                        "preview": True,
                        "note": "预览/阅读可用;Agent 点击/填表/截图需 playwright"
                                if not _pw else "Agent 操作就绪"})
                if path == "/capabilities":
                    wid=self._wid(q) or "default"
                    if getattr(self,"_denied",False): return
                    return self._json(200,{"ok":True,"capabilities":[
                      {"id":"chat_task","status":"available","note":"问答直答/任务真执行"},
                      {"id":"browser_fetch","status":"limited","note":"静态抓取,无JS/无登录态,非完整浏览器自动化"},
                      {"id":"ears","status":"available" if (service.ears_for(wid) and service.ears_for(wid).transcribe_ready().get("ready")) else "unconfigured","note":"需faster-whisper或专用转写模型"},
                      {"id":"mcp","status":"available","note":"已接运行时工具循环:配置 MCP 服务器后 Agent 用 mcp_list/mcp_call 自主调用"},
                      {"id":"skills_plugins_experts","status":"not_connected","note":"未接入,入口已隐藏"},
                      {"id":"channels_wechat_telegram","status":"available" if any(c["configured"] for c in service.channels.list() if c["name"] in ("wechat","telegram")) else "unconfigured","note":"Telegram/企业微信群机器人真实现,配环境变量后可投递;个人微信无官方接口"},
                      {"id":"budget","status":"limited","note":"步数预算默认不限;真实 token 用量按供应商返回记录(/usage,任务详情),费用无价格依据不展示"},
                      {"id":"usage","status":"available","note":"供应商返回 usage 才记数值,缺失记未知"},
                      {"id":"browser_act","status":"limited","note":"内置浏览器面板预览/阅读/前进后退;Agent 点击/填表/截图需宿主机装 playwright,未装如实报"},
                      {"id":"voice_reply","status":"available","note":"消息悬停朗读(浏览器 speechSynthesis)"},
                      {"id":"device_dispatch","status":"limited","note":"跨设备派活协议已实现(轮询认领/回传),真实设备未验证"},
                      {"id":"context_ring","status":"limited","note":"估算,非供应商账单"},
                      {"id":"change_undo","status":"limited","note":"write_file/edit_file 写前快照(单文件2MiB/任务总量20MiB),有快照撤销真回滚文件;无快照旧变更仅解除关联,源文件保留，非文件回滚;shell任意操作不可回滚"},
                      {"id":"backup","status":"available","note":"备份/导入到新空间/自动备份,不含密钥令牌"}]})
                if path == "/backup":
                    if not service.hosted: return self._err(501,"托管未接入")
                    wid=self._wid(q) or "default"
                    if getattr(self,"_denied",False): return
                    return self._json(200,{"ok":True,"backup":service.hosted.backup_workspace(wid),
                        "auto_status":service.hosted.backup_status(wid)})
                if path == "/export":
                    if not service.hosted: return self._err(501, "托管未接入")
                    wid = self._wid(q)
                    if getattr(self, "_denied", False): return
                    wid = wid or "default"
                    if not service.hosted.get_workspace(wid): return self._err(404, "空间不存在")
                    return self._json(200, {"ok": True, "backup": service.hosted.backup_workspace(wid), "workspace": service.hosted.get_workspace(wid),
                        "messages": service.hosted.chat_messages(wid, limit=1000),
                        "tasks": [service.task_dict(t) for t in service.rt.tasks.values() if t.workspace_id == wid],
                        "files": service.hosted.artifacts.list_files(wid),
                        "schedules": service.hosted.list_schedules(wid),
                        "learning": service.hosted.learning_log(wid),
                        "audit": service.hosted.audit_log(wid, limit=200)})
                if path in ("/work-area", "/engine/status", "/sidebar", "/context"):
                    if not service.hosted: return self._err(501, "托管未接入")
                    wid = self._wid(q)
                    if getattr(self, "_denied", False): return
                    wid = wid or "default"
                    if not service.hosted.get_workspace(wid):
                        return self._err(404, "空间不存在")
                    if path == "/work-area":
                        return self._json(200, {"ok": True, "workspace_id": wid,
                                                **service.work_area_status(wid)})
                    if path == "/engine/status":
                        return self._json(200, {"ok": True,
                                                **service.engine_status(wid)})
                    if path == "/sidebar":
                        return self._json(200, {"ok": True,
                                                **service.sidebar_status(wid)})
                    budget = q.get("budget_tokens", [None])[0]
                    return self._json(200, {"ok": True, **service.context_status(
                        wid, goal=q.get("goal", [""])[0],
                        budget_tokens=int(budget) if budget else None)})
                if path.startswith("/context/markers/") and path.endswith("/expand"):
                    if not service.hosted: return self._err(501, "托管未接入")
                    wid = self._wid(q)
                    if getattr(self, "_denied", False): return
                    wid = wid or "default"
                    try: mid = int(path.split("/")[3])
                    except (ValueError, IndexError): return self._err(404, "标记不存在")
                    marker = service.hosted.context_marker(wid, mid)
                    if not marker: return self._err(404, "标记不存在")
                    return self._json(200, {"ok": True, "marker": marker,
                        "messages": service.hosted.chat_messages_range(
                            wid, marker["covered_from_id"], marker["covered_to_id"])})
                if path.startswith("/chat/messages/"):
                    if not service.hosted: return self._err(501, "托管未接入")
                    wid = self._wid(q)
                    if getattr(self, "_denied", False): return
                    wid = wid or "default"
                    try: mid = int(path.split("/")[3])
                    except (ValueError, IndexError): return self._err(404, "消息不存在")
                    m = service.hosted.chat_message(wid, mid)
                    if not m: return self._err(404, "消息不存在")
                    return self._json(200, {"ok": True, "message": m})
                if path == "/events": return self._sse(q.get("task_id", [None])[0])
                return self._err(404, f"未知路径 {path}")
            except Exception as e: return self._err(500, str(e)[:300])
        def _sse(self, task_id=None):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache"); self.end_headers()
            sub = service.subscribe()
            try:
                self.wfile.write(b'event: hello\ndata: {"ok": true, "service": "agent-runtime"}\n\n')
                self.wfile.flush()
                while True:
                    try: ev = sub.get(timeout=15)
                    except queue.Empty:
                        self.wfile.write(b": heartbeat\n\n"); self.wfile.flush(); continue
                    if task_id and ev.get("task_id") not in (None, task_id): continue
                    self.wfile.write(f"event: {ev.get('type', 'message')}\n"
                                     f"data: {json.dumps(ev, ensure_ascii=False)}\n\n".encode())
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally: service.unsubscribe(sub)
        def _chat_stream(self, body):
            """POST /chat/stream(sol任务205逻辑,适配真实签名):同/chat入参鉴权,
            SSE推送 task -> 本任务事件 -> done(终态含awaiting_approval)。"""
            if not service.hosted: return self._err(501, "托管未接入")
            text = (body.get("text") or body.get("goal") or "").strip()
            if not text: return self._err(400, "text 必填")
            wid = self._wid({}, body)
            if getattr(self, "_denied", False): return
            wid = wid or "default"
            sub = service.subscribe()  # 先订阅防竞态丢事件
            def send(event, data):
                self.wfile.write(f"event: {event}\n"
                                 f"data: {json.dumps(data, ensure_ascii=False, default=str)}\n\n".encode())
                self.wfile.flush()
            # 先回执再处理:首字节不等附件转写/模型生成,前端立即显示已收到
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Accel-Buffering", "no"); self.end_headers()
            try: send("accepted", {"ok": True})
            except (BrokenPipeError, ConnectionResetError):
                service.unsubscribe(sub); return
            try:
                out = service.chat_auto(wid, text,
                                 require_approval=body.get("require_approval"),
                                 budget_calls=int(body.get("budget_calls", 0) or 0),
                                 actor=self.principal["actor"],
                                 file_ids=body.get("file_ids") or [],
                                 references=body.get("references") or [],
                                 permission=body.get("permission","ask"),
                                 model=body.get("model"),
                                 client_msg_id=body.get("client_msg_id"))
                t = out["task"]
            except Exception as e:
                service.unsubscribe(sub)
                try: send("error", {"ok": False, "error": str(e)[:300]})
                except (BrokenPipeError, ConnectionResetError): pass
                return
            terminal = ("awaiting_approval", "done", "failed", "stopped", "partial")
            try:
                if out["intent"] in ("chat", "create_workspace", "interject", "interject_stop", "duplicate"):
                    send("reply", {"ok": True, "intent": out["intent"], "route": out["route"],
                                   "reply": out["reply"],
                                   "task": service.task_dict(t) if t else None,
                                   "workspace_created": out.get("workspace_created"),
                                   "messages": service.hosted.chat_messages(wid)})
                    send("done", {"ok": True, "intent": out["intent"],
                                  "task": service.task_dict(t) if t else None,
                                  "workspace_created": out.get("workspace_created"),
                                  "messages": service.hosted.chat_messages(wid)})
                    return
                send("task", {"ok": True, "intent": out["intent"], "route": out["route"],
                              "task": service.task_dict(t),
                              "messages": service.hosted.chat_messages(wid)})
                deadline = time.time() + 300
                while True:
                    if time.time() > deadline:
                        send("timeout", {"ok": False, "task": service.task_dict(t)}); break
                    try: ev = sub.get(timeout=15)
                    except queue.Empty:
                        if t.state in terminal:  # 终态事件已错过/无后续,直接收尾
                            send("done", {"ok": True, "task": service.task_dict(t),
                                          "messages": service.hosted.chat_messages(wid)}); break
                        self.wfile.write(b": heartbeat\n\n"); self.wfile.flush(); continue
                    if ev.get("task_id") != t.id: continue  # 只过滤本任务
                    if ev.get("type") in ("task_state", "chat_message", "task_error"):
                        send(ev["type"], ev)
                    # 终态判定:task_state终态后等chat_message回填卡片(至多2s)再done
                    if t.state in terminal and ev.get("type") in ("task_state", "chat_message", "task_error"):
                        if ev.get("type") != "chat_message":
                            try:
                                while True:
                                    ev2 = sub.get(timeout=2)
                                    if ev2.get("task_id") == t.id and \
                                            ev2.get("type") in ("task_state", "chat_message", "task_error"):
                                        send(ev2["type"], ev2)
                                        if ev2["type"] == "chat_message": break
                            except queue.Empty: pass
                        send("done", {"ok": True, "task": service.task_dict(t),
                                      "messages": service.hosted.chat_messages(wid)}); break
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as e:
                try: send("error", {"ok": False, "error": str(e)[:300]})
                except Exception: pass
            finally: service.unsubscribe(sub)
        def do_POST(self):
            if not self._auth(): return
            path = urlparse(self.path).path.rstrip("/") or "/"
            if path == "/files" and int(self.headers.get("Content-Length") or 0) > 16 * 1024 * 1024:
                return self._err(413, "base64 通道单文件上限约 12MB,大文件走流式直传(上限 520MB)")
            if path == "/files/raw":
                from urllib.parse import unquote as _uq
                from .artifacts import ArtifactError, MAX_FILE_BYTES
                if not service.hosted: return self._err(501, "托管未接入")
                q = parse_qs(urlparse(self.path).query)
                wid = self._wid(q)
                if getattr(self, "_denied", False): return
                wid = wid or "default"
                if not service.hosted.get_workspace(wid):
                    return self._err(404, "空间不存在")
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    length = 0
                if length > MAX_FILE_BYTES:
                    return self._err(413, "文件超过 520MB 上限")
                try:
                    meta = service.hosted.artifacts.upload_stream(
                        wid, _uq(self.headers.get("X-File-Name") or ""),
                        self.headers.get("Content-Type"), self.rfile,
                        length or None)
                except ArtifactError as e:
                    return self._err(e.status, e.message)
                service.audit(self.principal["actor"], wid, "file_upload",
                              meta["id"], f"{meta['name']} {meta['size']}B")
                service.publish({"type": "file_uploaded", "file_id": meta["id"],
                                 "workspace_id": wid})
                return self._json(201, {"ok": True, "file": meta})
            body = self._body()
            if body is None: return self._err(400, "请求体须为 JSON")
            try:
                if path in ("/backup/import","/backup/auto","/auth/logout") or (path.startswith("/workspaces/") and path.endswith("/restore")):
                    if not service.hosted: return self._err(501,"托管未接入")
                    if path=="/auth/logout":
                        auth=self.headers.get("Authorization") or ""
                        bearer=auth[7:] if auth.startswith("Bearer ") else ""
                        if not bearer: return self._err(400,"无令牌可撤销")
                        service.hosted.revoke_token(bearer)
                        service.audit(self.principal["actor"],self.principal.get("workspace_id"),"logout_revoke","")
                        return self._json(200,{"ok":True,"revoked":True,"note":"该令牌已失效,需更换令牌重新登录"})
                    if path.endswith("/restore"):
                        if not self._admin_only(): return
                        wid=path.split("/")[2]
                        return self._json(200,{"ok":True,"workspace":service.hosted.restore_workspace(wid)})
                    wid=self._wid({},body) or "default"
                    if getattr(self,"_denied",False): return
                    if path=="/backup/auto":
                        return self._json(200,{"ok":True,**service.hosted.auto_backup(wid)})
                    if not self._admin_only(): return
                    out=service.hosted.import_backup(body.get("backup") or body, name=body.get("name"))
                    service.audit(self.principal["actor"],out["workspace"]["id"],"backup_import",wid)
                    return self._json(201,{"ok":True,**out})
                if path == "/profile":
                    if not service.hosted: return self._err(501, "托管未接入")
                    wid = self._wid({}, body)
                    if getattr(self, "_denied", False): return
                    wid = wid or "default"
                    if not service.hosted.get_workspace(wid): return self._err(404, "空间不存在")
                    name = (body.get("name") or "").strip()
                    if not name or len(name) > 40: return self._err(400, "名称必填且不超过40字")
                    avatar = body.get("avatar")
                    if avatar is not None:
                        avatar = str(avatar)
                        if avatar and not (avatar.startswith("data:image/") and ";base64," in avatar):
                            return self._err(400, "头像须为图片文件")
                        if len(avatar) > 700000: return self._err(413, "头像图片过大,请换小图")
                        service.hosted.set_pref(wid, "agent_avatar", avatar)
                    service.hosted.set_pref(wid, "agent_name", name)
                    service.audit(self.principal["actor"], wid, "profile_update", wid, name)
                    return self._json(200, {"ok": True, "profile": {
                        "name": name,
                        "avatar": service.hosted.get_pref(wid, "agent_avatar", "") or ""}})
                if path == "/composer/permission":
                    if not service.hosted: return self._err(501, "托管未接入")
                    wid = self._wid({}, body)
                    if getattr(self, "_denied", False): return
                    wid = wid or "default"
                    perm = body.get("permission")
                    if perm not in ("ask", "full"): return self._err(400, "permission 须为 ask/full")
                    if not service.hosted.get_workspace(wid): return self._err(404, "空间不存在")
                    service.hosted.set_pref(wid, "permission", perm)
                    service.audit(self.principal["actor"], wid, "permission_pref", wid, perm)
                    return self._json(200, {"ok": True, "workspace_id": wid, "permission": perm})
                if path == "/files":
                    from .artifacts import ArtifactError
                    if not service.hosted: return self._err(501, "托管未接入")
                    wid = self._wid({}, body)
                    if getattr(self, "_denied", False): return
                    wid = wid or "default"
                    if not service.hosted.get_workspace(wid):
                        return self._err(404, "空间不存在")
                    try:
                        meta = service.hosted.artifacts.upload(
                            wid, body.get("name"), body.get("content_type"),
                            body.get("content_base64"))
                    except ArtifactError as e:
                        return self._err(e.status, e.message)
                    service.audit(self.principal["actor"], wid, "file_upload",
                                  meta["id"], f"{meta['name']} {meta['size']}B")
                    service.publish({"type": "file_uploaded", "file_id": meta["id"],
                                     "workspace_id": wid})
                    return self._json(201, {"ok": True, "file": meta})
                if path == "/tasks":
                    goal = (body.get("goal") or "").strip()
                    if not goal: return self._err(400, "goal 必填")
                    wid = self._wid({}, body)
                    if getattr(self, "_denied", False): return
                    if service.hosted and not service.hosted.get_workspace(wid or "default"):
                        return self._err(404, "空间不存在")
                    if not (0<=int(body.get("budget_calls",0) or 0)<=100000):
                        return self._err(400, "budget_calls 须为 0(不限)或正整数")
                    t = service.create_task(goal, budget_calls=int(body.get("budget_calls", 0) or 0),
                                            require_approval=bool(body.get("require_approval")),
                                            workspace_id=wid or "default",
                                            permission=body.get("permission","ask"))
                    service.audit(self.principal["actor"], t.workspace_id, "task_create", t.id, goal)
                    return self._json(201, {"ok": True, "task": service.task_dict(t)})
                if path.startswith("/tasks/"):
                    parts = path.split("/"); tid, action = parts[2], parts[3] if len(parts) > 3 else ""
                    if tid not in service.rt.tasks: return self._err(404, "任务不存在")
                    if not self._task_scope_ok(service.rt.tasks[tid]): return
                    if action == "artifacts":
                        from .artifacts import ArtifactError
                        if not service.hosted: return self._err(501, "托管未接入")
                        if not body.get("file_id"): return self._err(400, "file_id 必填")
                        t = service.rt.tasks[tid]
                        try:
                            link = service.hosted.artifacts.link_task_artifact(
                                tid, t.workspace_id, body["file_id"],
                                body.get("role", "artifact"))
                        except ArtifactError as e:
                            service.audit(self.principal["actor"], t.workspace_id,
                                          "task_artifact_link", body["file_id"],
                                          e.message, "denied" if e.status == 403 else "failed")
                            return self._err(e.status, e.message)
                        service.audit(self.principal["actor"], t.workspace_id,
                                      "task_artifact_link", body["file_id"],
                                      f"task={tid} role={link['role']}")
                        service.publish({"type": "task_artifact", "task_id": tid,
                                         "file_id": body["file_id"],
                                         "workspace_id": t.workspace_id})
                        return self._json(201, {"ok": True, "artifact": link})
                    if action == "followup":
                        out = service.queue_followup(tid, body.get("text") or "",
                                                     actor=self.principal["actor"])
                        return self._json(202 if out["queued"] else 201,
                            {"ok": True, "queued": out["queued"],
                             "followup": out["followup"],
                             "task": service.task_dict(out["task"]) if out["task"] else None})
                    if action == "subagents":
                        cards = service.spawn_subagents(
                            tid, body.get("items") or
                            [{"goal": g} for g in (body.get("goals") or [])],
                            actor=self.principal["actor"])
                        return self._json(201, {"ok": True, "cards": cards,
                                                **service.subagent_summary(tid)})
                    service.audit(self.principal["actor"],
                                  service.rt.tasks[tid].workspace_id, f"task_{action}", tid)
                    if action == "approve":
                        t = service.approve(tid)
                        return self._json(202, {"ok": True, "task": service.task_dict(t)})
                    if action == "reject":
                        return self._json(200, {"ok": True, **service.reject(tid)})
                    if action == "stop":
                        t = service.stop_task(tid, actor=self.principal["actor"])
                        return self._json(200, {"ok": True, "task": service.task_dict(t)})
                    return self._err(404, f"未知动作 {action}")
                if path.startswith("/changes/"):
                    if not service.hosted: return self._err(501, "托管未接入")
                    parts = path.split("/")
                    try: cid = int(parts[2])
                    except (ValueError, IndexError): return self._err(404, "变更不存在")
                    action = parts[3] if len(parts) > 3 else ""
                    if action not in ("accept", "undo"):
                        return self._err(404, f"未知动作 {action}")
                    ch = service.hosted.artifacts.get_change(cid)
                    if not ch: return self._err(404, "变更不存在")
                    if self.principal["role"] == "workspace" and \
                            ch["workspace_id"] != self.principal["workspace_id"]:
                        service.audit(self.principal["actor"], ch["workspace_id"],
                                      "scope_denied", cid, "跨空间变更", "denied")
                        return self._err(403, "空间令牌无权操作其他空间变更")
                    from .artifacts import ArtifactError
                    try:
                        out = service.hosted.artifacts.set_change_status(
                            cid, "accepted" if action == "accept" else "undone",
                            actor=self.principal["actor"])
                    except ArtifactError as e:
                        return self._err(e.status, e.message)
                    service.audit(self.principal["actor"], ch["workspace_id"],
                                  f"change_{action}", cid,
                                  f"task={ch['task_id']} file={ch['file_id']} "
                                  f"target={ch.get('target_path') or ''} "
                                  f"rolled_back={out.get('rolled_back')}")
                    service.publish({"type": "change_review", "change_id": cid,
                                     "task_id": ch["task_id"],
                                     "workspace_id": ch["workspace_id"]})
                    return self._json(200, {"ok": True, "change": out,
                        "rolled_back": bool(out.get("rolled_back")),
                        "rollback_reason": out.get("rollback_reason") or ""})
                if path == "/memory":
                    if not service.rt.memory: return self._err(501, "记忆未接入")
                    content = (body.get("content") or "").strip()
                    if not content: return self._err(400, "content 必填")
                    wid = self._wid({}, body)
                    if getattr(self, "_denied", False): return
                    wid = wid or "default"
                    if service.hosted and not service.hosted.get_workspace(wid):
                        return self._err(404, "空间不存在")
                    mid = service.rt.memory.propose(body.get("kind", "note"), content,
                                                    body.get("source", "workbench"),
                                                    workspace_id=wid,
                                                    reason=body.get("reason", "手动添加候选"))
                    if mid is None:
                        return self._json(200, {"ok": True, "candidate_id": None,
                            "status": "rejected_duplicate",
                            "note": "相同内容曾被拒绝,不再重复提出"})
                    service.publish({"type": "memory_candidate", "memory_id": mid})
                    return self._json(201, {"ok": True, "candidate_id": mid, "status": "candidate"})
                if path.startswith("/memory/"):
                    parts = path.split("/"); mid, action = int(parts[2]), parts[3] if len(parts) > 3 else ""
                    _m = service.rt.memory.get(mid) if service.rt.memory else None
                    if not _m: return self._err(404, "记忆不存在")
                    if _m and self.principal["role"] == "workspace" and \
                            _m.get("workspace_id", "default") != self.principal["workspace_id"]:
                        service.audit(self.principal["actor"], _m.get("workspace_id"),
                                      "scope_denied", mid, "跨空间记忆", "denied")
                        return self._err(403, "空间令牌无权操作其他空间记忆")
                    service.audit(self.principal["actor"],
                                  (_m or {}).get("workspace_id", "default"), f"memory_{action}", mid)
                    try:
                        if action == "confirm":
                            service.rt.memory.confirm(mid, force=bool(body.get("force")))
                        elif action == "reject": service.rt.memory.reject(mid)
                        elif action == "disable": service.rt.memory.disable(mid)
                        elif action == "correct":
                            service.rt.memory.correct(mid, body.get("content") or "")
                        else: return self._err(404, f"未知动作 {action}")
                    except ValueError as e:
                        return self._err(409, str(e))
                    service.publish({"type": f"memory_{action}ed", "memory_id": mid})
                    return self._json(200, {"ok": True, "memory_id": mid, "action": action})
                if path == "/workspaces":
                    if not self._admin_only(): return
                    if not service.hosted: return self._err(501, "托管未接入")
                    name = (body.get("name") or "").strip()
                    if not name: return self._err(400, "name 必填")
                    ws = service.hosted.create_workspace(name, body.get("id"))
                    service.audit(self.principal["actor"], ws["id"], "workspace_create", ws["id"], name)
                    return self._json(201, {"ok": True, "workspace": ws})
                if path == "/devices/heartbeat":
                    if not service.hosted: return self._err(501, "托管未接入")
                    if not body.get("device_id"): return self._err(400, "device_id 必填")
                    wid = self._wid({}, body)
                    if getattr(self, "_denied", False): return
                    wid = wid or "default"
                    if not service.hosted.get_workspace(wid): return self._err(404, "空间不存在")
                    _old = service.hosted.device(body["device_id"])
                    if _old and _old["workspace_id"] != wid and self.principal["role"] != "admin":
                        return self._err(403, "设备已属其他空间")
                    d = service.hosted.heartbeat(body["device_id"],
                        wid, body.get("name", ""), body.get("info"))
                    service.publish({"type": "device_heartbeat", "device_id": d["id"],
                                     "workspace_id": d["workspace_id"]})
                    return self._json(200, {"ok": True, "device": d})
                if path == "/schedules":
                    if not service.hosted: return self._err(501, "托管未接入")
                    if not (body.get("goal") or "").strip(): return self._err(400, "goal 必填")
                    wid = self._wid({}, body)
                    if getattr(self, "_denied", False): return
                    wid = wid or "default"
                    if not service.hosted.get_workspace(wid): return self._err(404, "空间不存在")
                    sch = service.hosted.add_schedule(wid,
                        body["goal"], float(body.get("interval_s", 3600)),
                        int(body.get("budget_calls", 0) or 0), bool(body.get("require_approval")),
                        body.get("first_delay_s"))
                    return self._json(201, {"ok": True, "schedule": sch})
                if path == "/schedules/tick":
                    if not self._admin_only(): return
                    return self._json(200, {"ok": True, "fired": service.tick_schedules()})
                if path.startswith("/schedules/"):
                    if not service.hosted: return self._err(501, "托管未接入")
                    parts = path.split("/"); sid = int(parts[2])
                    action = parts[3] if len(parts) > 3 else ""
                    if action in ("enable", "disable"):
                        _sch = service.hosted.schedule(sid)
                        if not _sch: return self._err(404, "预定任务不存在")
                        if self.principal["role"]=="workspace" and _sch["workspace_id"]!=self.principal["workspace_id"]:
                            return self._err(403, "空间令牌无权操作其他空间预定任务")
                        return self._json(200, {"ok": True, "schedule":
                            service.hosted.set_schedule_enabled(sid, action == "enable")})
                    return self._err(404, f"未知动作 {action}")
                if path == "/learning/extract":
                    if not body.get("task_id"): return self._err(400, "task_id 必填")
                    if body["task_id"] not in service.rt.tasks: return self._err(404, "任务不存在")
                    if not self._task_scope_ok(service.rt.tasks[body["task_id"]]): return
                    return self._json(201, {"ok": True, **service.extract_learning(body["task_id"])})
                if path.startswith("/knowledge/") and path.endswith("/correct"):
                    if not service.hosted: return self._err(501, "托管未接入")
                    wid = self._wid({}, body)
                    if getattr(self, "_denied", False): return
                    try: kid=int(path.split("/")[2])
                    except Exception: return self._err(400, "知识 id 无效")
                    try:
                        item=service.hosted.correct_knowledge(wid or "default", kid, body.get("domain"))
                    except KeyError: return self._err(404, "知识不存在")
                    except ValueError as e: return self._err(400, str(e))
                    return self._json(200, {"ok": True, "knowledge": item})
                if path == "/knowledge":
                    if not service.hosted: return self._err(501, "托管未接入")
                    if not (body.get("title") or body.get("body")): return self._err(400, "title/body 必填")
                    wid = self._wid({}, body)
                    if getattr(self, "_denied", False): return
                    wid = wid or "default"
                    if not service.hosted.get_workspace(wid): return self._err(404, "空间不存在")
                    try:
                        kid = service.hosted.add_knowledge(wid,
                            body.get("title", ""), body.get("body", ""), domain=body.get("domain"))
                    except ValueError as e: return self._err(400, str(e))
                    return self._json(201, {"ok": True, "knowledge_id": kid,
                        "knowledge": service.hosted.get_knowledge(wid, kid)})
                if path == "/organs/config":
                    if not service.hosted: return self._err(501, "托管未接入")
                    wid = self._wid({}, body)
                    if getattr(self, "_denied", False): return
                    wid = wid or "default"
                    if not service.hosted.get_workspace(wid): return self._err(404, "空间不存在")
                    if not body.get("kind") or not body.get("name"):
                        return self._err(400, "kind/name 必填")
                    cfgs = service.hosted.set_organ_config(wid,
                        body["kind"], body["name"], bool(body.get("enabled", True)), body.get("config"))
                    return self._json(200, {"ok": True, "configs": cfgs})
                if path in ("/goals", "/ideas") or path.startswith(("/goals/", "/ideas/")):
                    if not service.hosted: return self._err(501, "托管未接入")
                    kind = "goal" if path.startswith("/goals") else "idea"
                    if path in ("/goals", "/ideas"):
                        title = (body.get("title") or "").strip()
                        if not title: return self._err(400, "title 必填")
                        wid = self._wid({}, body)
                        if getattr(self, "_denied", False): return
                        wid = wid or "default"
                        if not service.hosted.get_workspace(wid): return self._err(404, "空间不存在")
                        item = (service.hosted.add_goal(wid, title, body.get("detail", ""))
                                if kind == "goal" else
                                service.hosted.add_idea(wid, title, body.get("body", "")))
                        service.audit(self.principal["actor"], wid, f"{kind}_create", item["id"], title)
                        return self._json(201, {"ok": True, kind: item})
                    iid = int(path.split("/")[2])
                    cur = service.hosted.goal(iid) if kind == "goal" else service.hosted.idea(iid)
                    if not cur: return self._err(404, f"{kind} 不存在")
                    if self.principal["role"] == "workspace" and cur["workspace_id"] != self.principal["workspace_id"]:
                        return self._err(403, "空间令牌无权操作其他空间")
                    item = (service.hosted.update_goal(iid, body.get("title"), body.get("detail"),
                                body.get("status"), body.get("progress")) if kind == "goal" else
                            service.hosted.update_idea(iid, body.get("title"), body.get("body"),
                                body.get("status")))
                    service.audit(self.principal["actor"], cur["workspace_id"], f"{kind}_update", iid)
                    return self._json(200, {"ok": True, kind: item})
                if path == "/providers" or path.startswith("/providers/"):
                    if not self._admin_only(): return
                    if not service.hosted: return self._err(501, "托管未接入")
                    prov = service.hosted.providers
                    if path == "/providers":
                        item = prov.create_provider(body.get("name"), body.get("base_url"),
                            body.get("kind", "inference"), api_key=body.get("api_key"),
                            api_key_env=body.get("api_key_env", ""), extra=body.get("extra"),
                            models=body.get("models"), default_model=body.get("default_model", ""),
                            enabled=body.get("enabled", True))
                        service.audit(self.principal["actor"], None, "provider_create",
                                      item["id"], f"{item['name']} {item['base_url']}")
                        return self._json(201, {"ok": True, "provider": item})
                    parts = path.split("/"); pid = parts[2]
                    action = parts[3] if len(parts) > 3 else ""
                    if action == "test":
                        r = prov.test_provider(pid, model=body.get("model"),
                                               timeout=float(body.get("timeout", 15)))
                        service.audit(self.principal["actor"], None, "provider_test", pid,
                                      f"model={r.get('model')} ok={r.get('ok')}",
                                      "ok" if r.get("ok") else "failed")
                        return self._json(200, {"ok": r.get("ok", False), "test": r})
                    if action: return self._err(404, f"未知动作 {action}")
                    item = prov.update_provider(pid, **{k: body[k] for k in
                        ("name","base_url","kind","api_key","api_key_env","extra","models",
                         "default_model","enabled","clear_key") if k in body})
                    service.audit(self.principal["actor"], None, "provider_update", pid, item["name"])
                    return self._json(200, {"ok": True, "provider": item})
                if path == "/organs/binding":
                    if not service.hosted: return self._err(501, "托管未接入")
                    wid = self._wid({}, body)
                    if getattr(self, "_denied", False): return
                    wid = wid or "default"
                    if not service.hosted.get_workspace(wid): return self._err(404, "空间不存在")
                    b = service.hosted.providers.bind_organ(wid, body.get("organ_kind"),
                        body.get("provider_id"), body.get("model", ""),
                        body.get("enabled", True), body.get("mode"))
                    service.audit(self.principal["actor"], wid, "organ_binding",
                                  body.get("organ_kind"),
                                  f"mode={b.get('mode')} provider={body.get('provider_id')} "
                                  f"model={body.get('model','')}")
                    return self._json(200, {"ok": True, "binding": b})
                if path == "/work-area" or path.startswith("/work-area/"):
                    if not service.hosted: return self._err(501, "托管未接入")
                    wid = self._wid({}, body)
                    if getattr(self, "_denied", False): return
                    wid = wid or "default"
                    if not service.hosted.get_workspace(wid):
                        return self._err(404, "空间不存在")
                    if path == "/work-area/check":
                        r = service.check_work_path(wid, body.get("path") or ".",
                                                    approved=bool(body.get("approved")))
                        return self._json(200 if r["ok"] else 403,
                                          {"ok": r["ok"], **r})
                    if path == "/work-area":
                        area = service.hosted.add_work_area(
                            wid, body.get("name"), body.get("path"),
                            body.get("permission", "ask"),
                            activate=body.get("activate", True))
                        service.audit(self.principal["actor"], wid, "work_area_add",
                                      area["id"], f"{area['path']} perm={area['permission']}")
                        return self._json(201, {"ok": True, "area": area,
                                                **service.work_area_status(wid)})
                    try: aid = int(path.split("/")[2])
                    except (ValueError, IndexError): return self._err(404, "工作区域不存在")
                    area = service.hosted.update_work_area(
                        wid, aid, name=body.get("name"), path=body.get("path"),
                        permission=body.get("permission"),
                        activate=body.get("activate"))
                    service.audit(self.principal["actor"], wid, "work_area_update",
                                  aid, f"{area['path']} perm={area['permission']} "
                                       f"active={area['is_active']}")
                    return self._json(200, {"ok": True, "area": area,
                                            **service.work_area_status(wid)})
                if path.startswith("/chat/messages/"):
                    if not service.hosted: return self._err(501, "托管未接入")
                    wid = self._wid({}, body)
                    if getattr(self, "_denied", False): return
                    wid = wid or "default"
                    parts = path.split("/")
                    try: mid = int(parts[3])
                    except (ValueError, IndexError): return self._err(404, "消息不存在")
                    action = parts[4] if len(parts) > 4 else ""
                    if action == "to-task":
                        t = service.message_to_task(wid, mid,
                                                    actor=self.principal["actor"])
                        return self._json(201, {"ok": True,
                                                "task": service.task_dict(t)})
                    if action == "to-memory":
                        return self._json(201, {"ok": True,
                            **service.message_to_memory(wid, mid,
                                                        actor=self.principal["actor"])})
                    return self._err(404, f"未知动作 {action}")
                if path == "/chat/stream": return self._chat_stream(body)
                if path == "/chat":
                    if not service.hosted: return self._err(501, "托管未接入")
                    text = (body.get("text") or body.get("goal") or "").strip()
                    if not text: return self._err(400, "text 必填")
                    wid = self._wid({}, body)
                    if getattr(self, "_denied", False): return
                    out = service.chat_auto(wid or "default", text,
                                     require_approval=body.get("require_approval"),
                                     budget_calls=int(body.get("budget_calls", 0) or 0),
                                     actor=self.principal["actor"],
                                     file_ids=body.get("file_ids") or [],
                                     references=body.get("references") or [],
                                     permission=body.get("permission","ask"),
                                     model=body.get("model"),
                                     client_msg_id=body.get("client_msg_id"))
                    t = out["task"]
                    return self._json(201, {"ok": True, "intent": out["intent"],
                        "route": out["route"], "reply": out["reply"],
                        "task": service.task_dict(t) if t else None,
                        "workspace_created": out.get("workspace_created"),
                        "messages": out["messages"]})
                if path == "/images/generate":
                    if not service.hosted: return self._err(501, "托管未接入")
                    prompt = (body.get("prompt") or body.get("text") or "").strip()
                    if not prompt: return self._err(400, "prompt 必填")
                    wid = self._wid({}, body)
                    if getattr(self, "_denied", False): return
                    try:
                        out = service.generate_image_now(wid or "default", prompt,
                            size=body.get("size","1024x1024"), n=int(body.get("n",1)),
                            actor=self.principal["actor"])
                    except ValueError as e:
                        return self._err(400, str(e)[:300])
                    return self._json(201, {"ok": True, "intent": "image",
                        "task": service.task_dict(out["task"]), "files": out["files"],
                        "model": out["model"], "provider_name": out["provider_name"],
                        "latency_ms": out["latency_ms"]})
                if path.startswith("/workspaces/") and path.endswith("/rename"):
                    if not self._admin_only(): return
                    if not service.hosted: return self._err(501, "托管未接入")
                    wid = path.split("/")[2]
                    ws = service.hosted.rename_workspace(wid, body.get("name"))
                    service.audit(self.principal["actor"], wid, "workspace_rename", wid, ws["name"])
                    return self._json(200, {"ok": True, "workspace": ws})
                if path.startswith("/workspaces/") and path.endswith("/token"):
                    if not self._admin_only(): return
                    if not service.hosted: return self._err(501, "托管未接入")
                    wid = path.split("/")[2]
                    tok = service.hosted.rotate_workspace_token(wid)
                    service.audit(self.principal["actor"], wid, "workspace_token_rotate", wid)
                    return self._json(201, {"ok": True, "workspace_id": wid, "token": tok,
                        "note": "明文仅返回一次,服务端只存 sha256"})
                if path in ("/scheduler/tick", "/scheduler/start", "/scheduler/stop"):
                    if not self._admin_only(): return
                    if path.endswith("/tick"):
                        fired = service.tick_schedules()
                        service.audit(self.principal["actor"], None, "scheduler_tick", "",
                                      f"fired={fired}")
                        return self._json(200, {"ok": True, "fired": fired,
                                                "scheduler": service.scheduler.status()})
                    if path.endswith("/start"): service.start_scheduler(
                        float(body.get("interval_s", 1.0)))
                    else: service.stop_scheduler()
                    service.audit(self.principal["actor"], None, path.strip("/").replace("/", "_"))
                    return self._json(200, {"ok": True, "scheduler": service.scheduler.status()})
                if path == "/mcp":
                    if not self._admin_only(): return
                    if not service.hosted: return self._err(501, "托管未接入")
                    wid = self._wid({}, body) or "default"
                    if getattr(self, "_denied", False): return
                    try:
                        srv = service.hosted.add_mcp_server(
                            wid, body.get("name"), body.get("transport") or "stdio",
                            body.get("command") or "", body.get("url") or "",
                            body.get("enabled", True))
                    except ValueError as e: return self._err(400, str(e))
                    service.audit(self.principal["actor"], wid, "mcp_add", srv["name"])
                    return self._json(201, {"ok": True, "server": srv})
                if path == "/mcp/delete":
                    if not self._admin_only(): return
                    wid = self._wid({}, body) or "default"
                    if getattr(self, "_denied", False): return
                    return self._json(200, {"ok": True, **service.hosted.delete_mcp_server(
                        wid, body.get("name") or "")})
                if path == "/mcp/test":
                    if not self._admin_only(): return
                    wid = self._wid({}, body) or "default"
                    if getattr(self, "_denied", False): return
                    from .toolloop import ToolBox
                    tb = ToolBox(service.shell.work_root, shell=service.shell,
                        mcp_servers=service.hosted.list_mcp_servers(wid, enabled_only=True))
                    r = tb.call("mcp_list", {"server": body.get("name")})
                    return self._json(200 if r.get("ok") else 502, {"ok": r.get("ok"), **r})
                if path == "/devices/dispatch":
                    if not service.hosted: return self._err(501, "托管未接入")
                    wid = self._wid({}, body) or "default"
                    if getattr(self, "_denied", False): return
                    try:
                        job = service.hosted.dispatch_device_job(
                            wid, body.get("device_id") or "", body.get("goal") or "")
                    except ValueError as e: return self._err(400, str(e))
                    service.audit(self.principal["actor"], wid, "device_dispatch",
                                  job["id"], job["goal"][:200])
                    return self._json(201, {"ok": True, "job": job})
                if path == "/devices/claim":
                    if not service.hosted: return self._err(501, "托管未接入")
                    return self._json(200, {"ok": True, "jobs":
                        service.hosted.claim_device_jobs(body.get("device_id") or "",
                                                         body.get("limit") or 5)})
                if path == "/devices/finish":
                    if not service.hosted: return self._err(501, "托管未接入")
                    try:
                        job = service.hosted.finish_device_job(
                            body.get("job_id") or "", bool(body.get("ok")),
                            body.get("result") or "")
                    except ValueError as e: return self._err(409, str(e))
                    return self._json(200, {"ok": True, "job": job})
                if path.startswith("/channels/"):
                    parts = path.split("/"); name = parts[2]
                    action = parts[3] if len(parts) > 3 else ""
                    ch = service.channels.get(name)
                    if not ch: return self._err(404, f"未知渠道 {name}")
                    wid = self._wid({}, body)
                    if getattr(self, "_denied", False): return
                    wid = wid or "default"
                    if action == "send":
                        text = (body.get("text") or "").strip()
                        if not text: return self._err(400, "text 必填")
                        r = service.channels.send(name, wid, text, body.get("meta"))
                        service.audit(self.principal["actor"], wid, "channel_send", name,
                                      text[:200], "ok" if r.get("ok") else "failed")
                        return self._json(200 if r.get("ok") else 502, {"ok": r.get("ok"), **r})
                    if action == "inbound":
                        try: msg = ch.normalize_inbound({**body, "workspace_id": wid})
                        except ValueError as e: return self._err(400, str(e))
                        out = service.chat_auto(msg["workspace_id"], msg["text"],
                                         require_approval=body.get("require_approval"),
                                         actor=f"channel:{name}:{msg['sender']}")
                        t = out["task"]
                        service.audit(f"channel:{name}", wid, "channel_inbound",
                                      t.id if t else "", msg["text"])
                        return self._json(201, {"ok": True, "intent": out["intent"],
                            "reply": out["reply"],
                            "task": service.task_dict(t) if t else None})
                    return self._err(404, f"未知渠道动作 {action}")
                if path == "/ears/transcribe":
                    if not self._admin_only(): return
                    ears = service.ears_for(body.get("workspace_id", "default"))
                    if not ears: return self._err(501, "耳朵未接入")
                    if not body.get("path"): return self._err(400, "path 必填(本机音频路径)")
                    return self._json(200, ears.transcribe(body["path"],
                                                                   language=body.get("language")))
                if path == "/browser/fetch":
                    wid = self._wid({}, body)
                    if getattr(self, "_denied", False): return
                    wid = wid or "default"
                    if service.hosted and not service.hosted.get_workspace(wid):
                        return self._err(404, "空间不存在")
                    if not (body.get("url") or "").strip():
                        return self._err(400, "url 必填")
                    try:
                        timeout = float(body["timeout"]) if body.get("timeout") else None
                        max_chars = int(body["max_chars"]) if body.get("max_chars") else None
                    except (TypeError, ValueError):
                        return self._err(400, "timeout/max_chars 须为数字")
                    r = service.browser.fetch(body["url"], timeout=timeout,
                                              max_chars=max_chars)
                    service.audit(self.principal["actor"], wid, "browser_fetch",
                                  str(body["url"])[:300],
                                  f"ok={r.get('ok')} final={r.get('final_url','')} "
                                  f"chars={len(r.get('text') or '')}",
                                  "ok" if r.get("ok") else "failed")
                    if not r.get("ok"):
                        return self._json(int(r.get("status") or 502),
                                          {"workspace_id": wid, **r})
                    return self._json(200, {"workspace_id": wid, **r})
                if path == "/browser/act":
                    wid = self._wid({}, body)
                    if getattr(self, "_denied", False): return
                    wid = wid or "default"
                    if service.hosted and not service.hosted.get_workspace(wid):
                        return self._err(404, "空间不存在")
                    if not (body.get("url") or "").strip():
                        return self._err(400, "url 必填")
                    from .toolloop import ToolBox
                    _area = (service.work_area_status(wid)["active"] or {}) \
                        if service.hosted else {}
                    _tb = ToolBox(_area.get("path") or service.shell.work_root,
                                  shell=service.shell, browser=service.browser,
                                  permission="ask", workspace_id=wid)
                    r = _tb.call("browser_act", {"url": body["url"],
                                                 "actions": body.get("actions") or []})
                    service.audit(self.principal["actor"], wid, "browser_act",
                                  str(body["url"])[:300],
                                  f"ok={r.get('ok')} steps={len(r.get('steps') or [])}",
                                  "ok" if r.get("ok") else "failed")
                    if r.get("ok") and r.get("screenshot") and service.hosted:
                        try:
                            _fp = os.path.join(_tb.root, r["screenshot"])
                            _meta = service.hosted.artifacts.import_path(wid, _fp)
                            r["screenshot_file"] = _meta
                        except Exception:
                            pass
                    return self._json(200 if r.get("ok") else 502,
                                      {"workspace_id": wid, **r})
                if path == "/eyes/inspect":
                    if not self._admin_only(): return
                    eyes = service.eyes_for(body.get("workspace_id", "default"))
                    if not eyes: return self._err(501, "眼睛未接入")
                    if not body.get("path"): return self._err(400, "path 必填(本机图片路径或URL)")
                    return self._json(200, eyes.inspect(body["path"], body.get("prompt", "")))
                if path == "/shell/run" or (path.startswith("/shell/jobs/")
                                            and path.endswith("/kill")):
                    # Linux shell:仅管理员;白名单外/cwd越界/shell管道还须 body.approved
                    if not self._admin_only(): return
                    from .shelltool import ShellError
                    wid = body.get("workspace_id") or "default"
                    try:
                        if path.endswith("/kill"):
                            r = service.shell.kill(path.split("/")[3])
                            service.audit(self.principal["actor"], wid, "shell_kill",
                                          r["job_id"], r["command"][:300])
                            return self._json(200, {"ok": True, "job": r})
                        if body.get("command") in (None, "", []):
                            return self._err(400, "command 必填(argv 列表或字符串)")
                        _area = service.work_area_status(wid)["active"] \
                            if service.hosted else None
                        _approved = bool(body.get("approved"))
                        if _area and _area["permission"] == "readonly" and not _approved:
                            raise ShellError(
                                "工作区域为只读权限,shell 执行须批准",
                                403, "readonly", needs_approval=True)
                        if _area and body.get("cwd"):
                            _chk = service.check_work_path(
                                wid, body["cwd"], approved=_approved)
                            if not _chk["ok"]:
                                raise ShellError(_chk["error"], 403,
                                                 "cwd_outside", needs_approval=True)
                        r = service.shell.run(
                            body["command"], cwd=body.get("cwd"),
                            work_root=_area["path"] if _area else None,
                            allow_outside_cwd=bool(_area and _area["permission"]=="full"),
                            timeout=body.get("timeout"), env=body.get("env"),
                            approved=_approved,
                            shell=bool(body.get("shell")),
                            stdin=body.get("stdin"),
                            background=bool(body.get("background")),
                            max_output=body.get("max_output"))
                    except ShellError as e:
                        service.audit(self.principal["actor"], wid, "shell_run",
                                      str(body.get("command"))[:300], e.message,
                                      "denied" if e.needs_approval else "failed")
                        return self._json(e.status, {"ok": False, "error": e.message,
                            "kind": e.kind, "needs_approval": e.needs_approval})
                    service.audit(self.principal["actor"], wid, "shell_run",
                                  r["job_id"],
                                  f"{r['command'][:200]} cwd={r['cwd']} "
                                  f"exit={r['exit_code']} timeout={r['timed_out']}",
                                  "ok" if r["ok"] or r["state"] == "running" else "failed")
                    return self._json(202 if r["state"] == "running" else 200,
                                      {"ok": r["ok"], "job": r, **r})
                return self._err(404, f"未知路径 {path}")
            except ValueError as e: return self._err(409, str(e)[:300])
            except Exception as e: return self._err(500, str(e)[:300])
        def do_DELETE(self):
            if not self._auth(): return
            path = urlparse(self.path).path.rstrip("/") or "/"
            try:
                if not service.hosted: return self._err(501, "托管未接入")
                if path.startswith("/files/"):
                    from .artifacts import ArtifactError
                    meta = service.hosted.artifacts.get_file(path.split("/")[2])
                    if not meta: return self._err(404, "文件不存在")
                    if self.principal["role"] == "workspace" and meta["workspace_id"] != self.principal["workspace_id"]:
                        return self._err(403, "空间令牌无权删除其他空间文件")
                    try: deleted = service.hosted.artifacts.delete_file(meta["id"])
                    except ArtifactError as e: return self._err(e.status, e.message)
                    service.audit(self.principal["actor"], meta["workspace_id"], "file_delete", meta["id"], meta["name"])
                    return self._json(200, {"ok": True, "deleted": deleted})
                if path.startswith(("/goals/", "/ideas/")):
                    kind = "goal" if path.startswith("/goals") else "idea"
                    iid = int(path.split("/")[2])
                    cur = service.hosted.goal(iid) if kind == "goal" else service.hosted.idea(iid)
                    if not cur: return self._err(404, f"{kind} 不存在")
                    if self.principal["role"] == "workspace" and cur["workspace_id"] != self.principal["workspace_id"]:
                        return self._err(403, "空间令牌无权操作其他空间")
                    r = (service.hosted.delete_goal(iid) if kind == "goal"
                         else service.hosted.delete_idea(iid))
                    service.audit(self.principal["actor"], cur["workspace_id"], f"{kind}_delete", iid)
                    return self._json(200, {"ok": True, **r})
                if path.startswith("/providers/"):
                    if not self._admin_only(): return
                    pid = path.split("/")[2]
                    from urllib.parse import parse_qs as _pq2
                    _force = _pq2(urlparse(self.path).query).get("force", [""])[0] in ("1", "true")
                    r = service.hosted.providers.delete_provider(pid, force=_force)
                    service.audit(self.principal["actor"], None, "provider_delete", pid)
                    return self._json(200, {"ok": True, **r})
                if path.startswith("/work-area/") or path.startswith("/followups/"):
                    from urllib.parse import parse_qs as _pq
                    _q = _pq(urlparse(self.path).query)
                    wid = self._wid(_q)
                    if getattr(self, "_denied", False): return
                    wid = wid or "default"
                    try: _id = int(path.split("/")[2])
                    except (ValueError, IndexError): return self._err(404, "不存在")
                    if path.startswith("/work-area/"):
                        out = service.hosted.delete_work_area(wid, _id)
                        service.audit(self.principal["actor"], wid,
                                      "work_area_delete", _id)
                        return self._json(200, {"ok": True, **out,
                                                **service.work_area_status(wid)})
                    rows = [f for f in service.hosted.list_followups(wid=wid)
                            if f["id"] == _id]
                    if not rows: return self._err(404, "追问不存在")
                    if rows[0]["state"] != "queued":
                        return self._err(409, f"追问已{rows[0]['state']},不能取消")
                    out = service.hosted.set_followup_state(_id, "cancelled")
                    service.audit(self.principal["actor"], wid,
                                  "followup_cancel", _id)
                    return self._json(200, {"ok": True, "followup": out})
                if not self._admin_only(): return
                if path.startswith("/workspaces/"):
                    service.audit(self.principal["actor"], path.split("/")[2],
                                  "workspace_delete", path.split("/")[2])
                    return self._json(200, {"ok": True,
                        **service.hosted.delete_workspace(path.split("/")[2])})
                if path.startswith("/schedules/"):
                    return self._json(200, {"ok": True,
                        **service.hosted.delete_schedule(int(path.split("/")[2]))})
                return self._err(404, f"未知路径 {path}")
            except ValueError as e: return self._err(409, str(e)[:300])
            except Exception as e: return self._err(500, str(e)[:300])
    return Handler

def serve(service, host="127.0.0.1", port=8765):
    """阻塞启动服务;返回 server 对象前先打印监听地址。测试可用 make_server。"""
    srv = make_server(service, host, port)
    print(f"agent-runtime service on http://{host}:{srv.server_address[1]} "
          f"(工作台 UI: /ui,接口文档 docs/workbench-api.md,Ctrl+C 停止)", flush=True)
    try: srv.serve_forever()
    except KeyboardInterrupt: pass
    finally: srv.server_close()

def make_server(service, host="127.0.0.1", port=8765):
    srv = ThreadingHTTPServer((host, port), make_handler(service))
    srv.daemon_threads = True
    return srv

def build_service(root=None, config=None):
    """按配置组装默认服务: Runtime+记忆+任务库+知识+眼耳+手执行器,八器官注册。"""
    from .runtime import Runtime
    from .memory import Memory
    from .store import TaskStore
    from .knowledge import Knowledge
    from .adapters import Ears, Eyes, Hands
    from .config import load_config, build_brain
    root = root or os.path.join(os.path.dirname(__file__), "..")
    cfg = config or load_config(os.path.join(root, "config.json"))
    def _path(p): return p if os.path.isabs(p) else os.path.join(root, p)
    rt = Runtime(memory=Memory(_path(cfg["memory"]["path"])),
                 store=TaskStore(_path(cfg.get("tasks", {}).get("path", "data/tasks.db"))))
    brain = build_brain(cfg)
    eyes_cfg, ears_cfg = cfg.get("eyes", {}), cfg.get("ears", {})
    for kind, name in [("framework", "runtime"), ("brain", brain.name),
                       ("knowledge", "local-folder"), ("memory", "sqlite"),
                       ("eyes", eyes_cfg.get("model") or "metadata"),
                       ("ears", "faster-whisper"), ("hands", "sandbox-whitelist"),
                       ("tools", "registry")]:
        rt.register_organ(kind, name)
    rt.recover()
    hands = Hands(sandbox=_path(cfg["hands"]["sandbox"]))
    executor = lambda task, d: hands.write_file(f"task-{task.id}.txt", f"goal: {task.goal}\n")
    from .hosted import WorkspaceStore
    _hosted_cfg = cfg.get("hosted", {})
    hosted = WorkspaceStore(_path(_hosted_cfg.get("path", "data/hosted.db")),
        files_root=_path(_hosted_cfg["files_root"]) if _hosted_cfg.get("files_root") else None)
    from .browser import BrowserTool
    from .shelltool import ShellTool
    _shell_cfg = dict(cfg.get("shell") or {})
    _shell_cfg["work_root"] = _path(_shell_cfg.get("work_root") or cfg["hands"]["sandbox"])
    svc = AgentService(rt, brain, executor=executor,
                        knowledge=Knowledge(_path(cfg["knowledge"]["root"])),
                        ears=Ears(ears_cfg), eyes=Eyes(eyes_cfg), hosted=hosted,
                        browser=BrowserTool(cfg.get("browser")),
                        shell=ShellTool(_shell_cfg),
                        artifact_sink=lambda task, name, text: hands.write_file(name, text))
    svc.start_scheduler()  # 设备开着时周期任务持续下发
    svc.watchdog_resume()  # 重启中断的任务自动续跑,不等人工下指令
    # 设备心跳生产者: 本机服务在线即周期上报(托管引擎状态有真数据)
    def _heartbeat():
        import socket as _sock
        while True:
            try: hosted.heartbeat("local-service", "default", _sock.gethostname(),
                                  {"role": "agent-runtime", "pid": os.getpid()})
            except Exception: pass
            time.sleep(30)
    threading.Thread(target=_heartbeat, daemon=True).start()
    return svc

if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(prog="agent-runtime-service")
    ap.add_argument("--host", default="127.0.0.1"); ap.add_argument("--port", type=int, default=8765)
    a = ap.parse_args(); serve(build_service(), a.host, a.port)
