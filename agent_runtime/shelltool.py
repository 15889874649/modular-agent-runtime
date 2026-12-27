"""Linux shell 工具(sol 设计落地): 服务器部署时 Agent 操作工作区域与本机工具。

安全模型(白名单 != 沙盒,须知边界):
- cwd 限定在 work_root 内(realpath 解析,符号链接逃逸拦截);批准(approved=True)
  才可越界 cwd / 跑白名单外命令 / 用 shell=True 管道 / 注入危险 env。
- 默认不走 shell: command 为 argv 列表直接 exec;字符串按 shlex 拆分。
  shell=True 时以 /bin/sh -c 执行,必须批准。
- 超时杀整个进程组(start_new_session + killpg SIGTERM->宽限->SIGKILL),
  子进程派生的孙进程一并清理。
- stdout/stderr 边读边截断(超限继续排空防阻塞),不把大输出全塞内存。
- env 从最小基线(PATH/HOME/LANG/TERM)起,调用方 env 合并;
  LD_PRELOAD 等注入型变量未批准拦截。
- 灾难命令硬拦截(rm -rf /、mkfs、dd 写块设备、关机重启、fork 炸弹),
  批准也不放行。
- 进程管理: background=True 返回 job_id,poll/kill/list_jobs 管理;
  同步运行也登记在册,运行中可 kill。
"""
import os, re, shlex, signal, subprocess, threading, time, uuid

DEFAULT_ALLOWED = ["ls", "pwd", "echo", "printf", "cat", "head", "tail", "wc",
                   "grep", "rg", "git", "date", "whoami", "hostname", "df",
                   "du", "ps", "env", "which", "file", "stat", "mkdir",
                   "touch", "cp", "mv", "ln", "chmod", "tar", "zip", "unzip",
                   "curl", "wget", "python3", "node", "npm", "pip3",
                   # 系统级只读巡查免批准(主机状态类任务直接执行,不反复问)
                   "uname", "uptime", "free", "vmstat", "iostat", "mpstat",
                   "lscpu", "lsblk", "lsusb", "lspci", "ip", "ss", "netstat",
                   "id", "groups", "mount", "lsmod", "dmesg", "journalctl",
                   "systemctl", "service", "timedatectl", "hostnamectl",
                   "lsattr", "readlink", "realpath", "basename", "dirname",
                   "sort", "uniq", "cut", "awk", "sed", "tr", "xargs", "find",
                   "diff", "md5sum", "sha256sum", "nproc", "arch", "tty"]
# python3/node/curl 等本身可执行任意代码/联网:白名单只作"常用工具免批准"清单,
# 真正的闸是 service 层 admin/批准 + cwd 限定 + 审计;部署方可在配置里收紧。
_DANGEROUS_ENV = {"LD_PRELOAD", "LD_LIBRARY_PATH", "LD_AUDIT", "DYLD_INSERT_LIBRARIES",
                  "DYLD_LIBRARY_PATH", "PYTHONSTARTUP", "BASH_ENV", "ENV",
                  "SHELLOPTS", "BASHOPTS", "IFS", "PATH"}
_CATASTROPHIC = [
    re.compile(r"\brm\s+(?:-\w*[rf]\w*\s+)+(?:--no-preserve-root\s+)?/(?:\s|$|\*)"),
    re.compile(r"\bmkfs(?:\.\w+)?\b"),
    re.compile(r"\bdd\b[^|;&]*\bof=/dev/(?:sd|nvme|hd|vd|mmcblk)"),
    re.compile(r"(?:^|[|;&\s])(?:shutdown|reboot|poweroff|halt|init\s+[06])\b"),
    re.compile(r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:"),
    re.compile(r">\s*/dev/(?:sd|nvme|hd|vd|mmcblk)"),
]


class ShellError(Exception):
    def __init__(self, message, status=400, kind="invalid", needs_approval=False):
        super().__init__(message)
        self.message, self.status, self.kind = message, status, kind
        self.needs_approval = needs_approval


class _Job:
    __slots__ = ("id", "proc", "command", "cwd", "started", "timeout", "cap",
                 "out", "err", "out_total", "err_total", "done", "timed_out",
                 "killed", "lock", "threads")

    def __init__(self, jid, proc, command, cwd, timeout, cap):
        self.id, self.proc, self.command, self.cwd = jid, proc, command, cwd
        self.started, self.timeout, self.cap = time.time(), timeout, cap
        self.out, self.err = bytearray(), bytearray()
        self.out_total = self.err_total = 0
        self.done = threading.Event(); self.timed_out = self.killed = False
        self.lock = threading.Lock(); self.threads = []


class ShellTool:
    def __init__(self, config=None):
        cfg = dict(config or {})
        root = cfg.get("work_root") or os.path.join(
            os.path.dirname(__file__), "..", "sandbox")
        self.work_root = os.path.realpath(root)
        os.makedirs(self.work_root, exist_ok=True)
        self.enabled = cfg.get("enabled", True)
        self.allowed = set(cfg.get("allowed_commands") or DEFAULT_ALLOWED)
        self.default_timeout = float(cfg.get("timeout", 30))
        self.max_timeout = float(cfg.get("max_timeout", 300))
        self.max_output = int(cfg.get("max_output_bytes", 65536))
        self.max_stdin = int(cfg.get("max_stdin_bytes", 65536))
        self._jobs = {}; self._lock = threading.Lock()

    # ---------- 校验 ----------
    def _resolve_cwd(self, cwd, approved, root=None, allow_outside=False):
        root = os.path.realpath(root) if root else self.work_root
        if cwd:
            p = cwd if os.path.isabs(cwd) else os.path.join(root, cwd)
        else:
            p = root
        p = os.path.realpath(p)
        inside = p == root or p.startswith(root + os.sep)
        if not inside and not approved and not allow_outside:
            raise ShellError(f"cwd 在工作区域外({root}),未批准已拦截",
                             403, "cwd_outside", needs_approval=True)
        if not os.path.isdir(p):
            raise ShellError(f"cwd 不存在或不是目录: {p}", 400, "cwd_missing")
        return p

    def _argv(self, command, shell, approved):
        if shell:
            if not isinstance(command, str) or not command.strip():
                raise ShellError("shell 模式 command 须为非空字符串")
            if not approved:
                raise ShellError("shell 管道/重定向须批准", 403, "needs_approval",
                                 needs_approval=True)
            return ["/bin/sh", "-c", command], command
        if isinstance(command, str):
            try: argv = shlex.split(command)
            except ValueError as e: raise ShellError(f"command 解析失败: {e}")
        elif isinstance(command, (list, tuple)):
            argv = [str(a) for a in command]
        else:
            raise ShellError("command 须为字符串或 argv 列表")
        if not argv or not argv[0].strip():
            raise ShellError("command 为空")
        return argv, " ".join(shlex.quote(a) for a in argv)

    def _check(self, argv, display, approved):
        for pat in _CATASTROPHIC:
            if pat.search(display):
                raise ShellError("灾难性命令硬拦截(批准也不放行)", 403, "blocked")
        prog = os.path.basename(argv[0])
        if prog not in self.allowed and not approved:
            raise ShellError(f"命令 {prog} 不在白名单,未批准已拦截",
                             403, "needs_approval", needs_approval=True)

    def _env(self, extra, approved):
        env = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
               "HOME": self.work_root, "LANG": os.environ.get("LANG", "C.UTF-8"),
               "TERM": "dumb", "AGENT_WORK_ROOT": self.work_root,
               "PYTHONDONTWRITEBYTECODE": "1"}
        if extra:
            if not isinstance(extra, dict):
                raise ShellError("env 须为对象")
            for k, v in extra.items():
                k = str(k)
                if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k):
                    raise ShellError(f"env 变量名非法: {k}")
                if k in _DANGEROUS_ENV and not approved:
                    raise ShellError(f"env {k} 为注入型变量,未批准已拦截",
                                     403, "needs_approval", needs_approval=True)
                v = str(v)
                if len(v) > 8192:
                    raise ShellError(f"env {k} 过长")
                env[k] = v
        return env

    # ---------- 执行 ----------
    def _drain(self, stream, job, which):
        try:
            while True:
                chunk = stream.read(8192)
                if not chunk: break
                with job.lock:
                    buf = job.out if which == "out" else job.err
                    if which == "out": job.out_total += len(chunk)
                    else: job.err_total += len(chunk)
                    room = job.cap - len(buf)
                    if room > 0: buf += chunk[:room]
        except Exception:
            pass
        finally:
            try: stream.close()
            except Exception: pass

    def _kill_group(self, job, grace=2.0):
        proc = job.proc
        if proc.poll() is not None: return
        job.killed = True
        try: os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError): pass
        try: proc.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            try: os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError): pass
            try: proc.wait(timeout=grace)
            except subprocess.TimeoutExpired: pass

    def _finish(self, job):
        job.proc.wait()
        for t in job.threads: t.join(timeout=2)
        job.done.set()

    def _watchdog(self, job):
        if not job.done.wait(timeout=job.timeout):
            job.timed_out = True
            self._kill_group(job)

    def run(self, command, cwd=None, timeout=None, env=None, approved=False,
            shell=False, stdin=None, background=False, max_output=None,
            work_root=None, allow_outside_cwd=False):
        # work_root: 调用方(工作区域配置)指定的区域根,cwd 越界按此根判定;
        # 不放宽命令白名单/shell 管道/env 的批准要求(与 approved 分开)。
        if not self.enabled:
            raise ShellError("shell 工具已禁用(config shell.enabled=false)",
                             501, "disabled")
        argv, display = self._argv(command, shell, approved)
        self._check(argv, display, approved)
        workdir = self._resolve_cwd(cwd, approved, root=work_root,
                                    allow_outside=allow_outside_cwd)
        try: timeout = float(timeout) if timeout is not None else self.default_timeout
        except (TypeError, ValueError): raise ShellError("timeout 须为数字")
        timeout = min(max(timeout, 0.1), self.max_timeout)
        cap = self.max_output
        if max_output is not None:
            try: cap = min(max(int(max_output), 256), 1048576)
            except (TypeError, ValueError): raise ShellError("max_output 须为整数")
        data = None
        if stdin is not None:
            data = str(stdin).encode()
            if len(data) > self.max_stdin:
                raise ShellError(f"stdin 超上限 {self.max_stdin}B", 413, "too_large")
        try:
            proc = subprocess.Popen(
                argv, cwd=workdir, env=self._env(env, approved),
                stdin=subprocess.PIPE if data is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                start_new_session=True)
        except FileNotFoundError:
            raise ShellError(f"命令不存在: {argv[0]}", 404, "not_found")
        except PermissionError:
            raise ShellError(f"命令不可执行: {argv[0]}", 403, "not_executable")
        job = _Job(uuid.uuid4().hex[:12], proc, display, workdir, timeout, cap)
        with self._lock:
            self._jobs[job.id] = job
            # 只保留最近 50 个已结束 job,防无限增长
            done = [j for j in self._jobs.values() if j.done.is_set()]
            for old in done[:-50]: self._jobs.pop(old.id, None)
        for stream, which in ((proc.stdout, "out"), (proc.stderr, "err")):
            t = threading.Thread(target=self._drain, args=(stream, job, which),
                                 daemon=True)
            t.start(); job.threads.append(t)
        threading.Thread(target=self._finish, args=(job,), daemon=True).start()
        threading.Thread(target=self._watchdog, args=(job,), daemon=True).start()
        if data is not None:
            def _feed():
                try: proc.stdin.write(data); proc.stdin.close()
                except Exception: pass
            threading.Thread(target=_feed, daemon=True).start()
        if background:
            return self._job_dict(job, running=True)
        job.done.wait(timeout=timeout + 10)
        return self._job_dict(job)

    def _job_dict(self, job, running=False):
        with job.lock:
            out, err = bytes(job.out), bytes(job.err)
            out_total, err_total = job.out_total, job.err_total
        finished = job.done.is_set()
        code = job.proc.poll() if finished else None
        return {"ok": finished and code == 0 and not job.timed_out,
                "job_id": job.id, "pid": job.proc.pid,
                "command": job.command, "cwd": job.cwd,
                "state": "done" if finished else "running",
                "exit_code": code, "timed_out": job.timed_out,
                "killed": job.killed,
                "stdout": out.decode("utf-8", "replace"),
                "stderr": err.decode("utf-8", "replace"),
                "stdout_truncated": out_total > len(out),
                "stderr_truncated": err_total > len(err),
                "stdout_bytes": out_total, "stderr_bytes": err_total,
                "duration_ms": int((time.time() - job.started) * 1000)}

    # ---------- 进程管理 ----------
    def poll(self, job_id):
        job = self._jobs.get(job_id)
        if not job: raise ShellError("job 不存在", 404, "not_found")
        return self._job_dict(job)

    def kill(self, job_id):
        job = self._jobs.get(job_id)
        if not job: raise ShellError("job 不存在", 404, "not_found")
        if not job.done.is_set():
            self._kill_group(job)
            job.done.wait(timeout=5)
        return self._job_dict(job)

    def list_jobs(self):
        with self._lock: jobs = list(self._jobs.values())
        return [self._job_dict(j) for j in sorted(jobs, key=lambda j: j.started)]

    def status(self):
        with self._lock: jobs = list(self._jobs.values())
        return {"enabled": self.enabled, "work_root": self.work_root,
                "allowed_commands": sorted(self.allowed),
                "default_timeout": self.default_timeout,
                "max_timeout": self.max_timeout,
                "max_output_bytes": self.max_output,
                "running_jobs": sum(1 for j in jobs if not j.done.is_set())}
