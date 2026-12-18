"""Tool implementations: shell, files, python REPL, web, desktop, system."""
import ctypes
import fnmatch
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid

from .config import DATA_DIR
from . import browser, netio, search as search_mod

NO_WINDOW = 0x08000000 if os.name == "nt" else 0
MAX_OUT = 9000
SKIP_DIRS = {".git", "node_modules", "__pycache__", "$RECYCLE.BIN", "AppData", ".venv", "venv", "target", ".gradle"}


def _askpass_path():
    """Пустой askpass-хелпер: ssh берёт из него пустой пароль и сразу падает, вместо того
    чтобы ждать ввода с консоли и висеть до бесконечности."""
    path = os.path.join(DATA_DIR, "askpass.cmd")
    try:
        if not os.path.isfile(path):
            os.makedirs(DATA_DIR, exist_ok=True)
            with open(path, "w", encoding="ascii", newline="") as fh:
                fh.write("@echo off\r\nexit /b 1\r\n")
    except Exception:
        return None
    return path


def child_env():
    """Окружение для дочерних процессов: ssh без пароля + автоподстановка Python/Scripts/Node в PATH."""
    env = dict(os.environ)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    extra_dirs = []
    try:
        py_bin = python_interp()
        if py_bin and os.path.isfile(py_bin):
            py_dir = os.path.dirname(os.path.abspath(py_bin))
            extra_dirs.append(py_dir)
            scripts_dir = os.path.join(py_dir, "Scripts")
            if os.path.isdir(scripts_dir):
                extra_dirs.append(scripts_dir)
    except Exception:
        pass
    if os.name == "nt":
        for cand_dir in (r"C:\nodejs-portable", r"C:\Program Files\nodejs", r"C:\Program Files\Git\cmd"):
            if os.path.isdir(cand_dir):
                extra_dirs.append(cand_dir)
    if extra_dirs:
        cur_path = env.get("PATH") or env.get("Path") or ""
        cur_norm = {os.path.normcase(p.strip()) for p in cur_path.split(os.pathsep) if p.strip()}
        to_prepend = [d for d in extra_dirs if os.path.normcase(d) not in cur_norm]
        if to_prepend:
            env["PATH"] = os.pathsep.join(to_prepend + ([cur_path] if cur_path else []))
    askpass = _askpass_path()
    if askpass:
        env["SSH_ASKPASS"] = askpass
        env["SSH_ASKPASS_REQUIRE"] = "force"
        env.setdefault("DISPLAY", ":0")
    return env


def kill_tree(pid):
    """Убить процесс и его потомков: bash -lc 'ssh ...' оставляет сироту, который живёт после таймаута."""
    if not pid:
        return
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                           capture_output=True, timeout=20, creationflags=NO_WINDOW)
        else:
            os.killpg(os.getpgid(pid), 9)
    except Exception:
        pass


def run_capture(argv, timeout, cwd=None, flags=0, env=None):
    """Запуск без интерактива: stdin закрыт, поэтому ssh/curl не ждут пароль, а падают сразу.
    По таймауту убивается всё дерево процессов."""
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            stdin=subprocess.DEVNULL, cwd=cwd, creationflags=flags, shell=False,
                            env=env or child_env())
    try:
        out, err = proc.communicate(timeout=float(timeout))
        return proc.returncode, out, err, False
    except subprocess.TimeoutExpired:
        kill_tree(proc.pid)
        try:
            out, err = proc.communicate(timeout=10)
        except Exception:
            out, err = b"", b""
        return proc.returncode, out or b"", err or b"", True

WORKER = r'''
import sys, json, io, contextlib, traceback
ns = {"__name__": "__main__"}
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        job = json.loads(line)
    except Exception:
        continue
    buf = io.StringIO()
    res = None
    err = None
    code = job.get("code", "")
    try:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            try:
                res = eval(code, ns)
            except SyntaxError:
                exec(compile(code, "<lh>", "exec"), ns)
        if res is not None:
            buf.write("\n=> " + repr(res)[:4000])
    except BaseException as exc:
        err = "".join(traceback.format_exception_only(type(exc), exc)).strip()
    sys.stdout.write(json.dumps({"id": job.get("id"), "ok": err is None,
                                 "out": buf.getvalue()[:200000], "error": err}, ensure_ascii=False) + "\n")
    sys.stdout.flush()
'''


def decode_bytes(raw):
    if not raw:
        return ""
    for enc in ("utf-8", "cp866", "cp1251", "latin-1"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "replace")


def truncate(text, limit=MAX_OUT, head=None):
    text = text or ""
    if len(text) <= limit:
        return text, 0
    keep = head or int(limit * 0.7)
    return text[:keep] + "\n…[пропущено %d знаков]…\n" % (len(text) - keep - 600) + text[-600:], len(text) - limit


NO_PYTHON = ("нет интерпретатора Python для инструмента python: в собранном .exe sys.executable — сам харнес, "
             "задай LH_PYTHON или поставь Python в PATH")
_PYTHON_CANDIDATES = ("python.exe", "python3.exe", "py.exe")
_interp_cache = {}


def python_interp():
    """The REPL worker needs a real interpreter: inside a frozen build sys.executable is LocalHarness.exe."""
    if not getattr(sys, "frozen", False) and os.path.exists(sys.executable):
        return sys.executable
    if "path" in _interp_cache:
        return _interp_cache["path"]
    found = None
    for candidate in (os.environ.get("LH_PYTHON"), shutil.which("python"), shutil.which("python3"), shutil.which("py")):
        if candidate and os.path.exists(candidate):
            found = candidate
            break
    if not found:
        roots = [os.environ.get("LOCALAPPDATA", ""), os.environ.get("PROGRAMFILES", r"C:\Program Files"),
                 os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")]
        for root in roots:
            if not root:
                continue
            for name in _PYTHON_CANDIDATES:
                hits = sorted(glob.glob(os.path.join(root, "Programs", "Python", "*", name))
                              + glob.glob(os.path.join(root, "Python*", name)))
                if hits:
                    found = hits[-1]
                    break
            if found:
                break
    _interp_cache["path"] = found
    return found


class Repl:
    def __init__(self):
        self.proc = None
        self.lock = threading.Lock()

    def _start(self):
        interp = python_interp()
        if not interp:
            return False
        env = dict(child_env(), PYTHONIOENCODING="utf-8", PYTHONUTF8="1", PYTHONUNBUFFERED="1")
        self.proc = subprocess.Popen(
            [interp, "-c", WORKER], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
            env=env, creationflags=NO_WINDOW, cwd=DATA_DIR, bufsize=1,
        )
        return True

    def run(self, code, timeout=30.0):
        with self.lock:
            if self.proc is None or self.proc.poll() is not None:
                if not self._start():
                    return {"ok": False, "out": "", "error": NO_PYTHON}
            job_id = uuid.uuid4().hex[:8]
            try:
                self.proc.stdin.write(json.dumps({"id": job_id, "code": code}) + "\n")
                self.proc.stdin.flush()
            except Exception:
                if not self._start():
                    return {"ok": False, "out": "", "error": NO_PYTHON}
                self.proc.stdin.write(json.dumps({"id": job_id, "code": code}) + "\n")
                self.proc.stdin.flush()
            deadline = time.time() + timeout
            while time.time() < deadline:
                line = self.proc.stdout.readline()
                if not line:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if msg.get("id") == job_id:
                    return msg
            self.kill()
            return {"ok": False, "out": "", "error": "python REPL завис на %s с — убит, переменные сброшены" % timeout}

    def kill(self):
        try:
            self.proc.kill()
        except Exception:
            pass
        self.proc = None


TOOL_NAME_ALIASES = {
    "bash": "shell",
    "sh": "shell",
    "cmd": "shell",
    "terminal": "shell",
    "run_command": "shell",
    "execute_command": "shell",
    "exec_command": "shell",
    "run": "shell",
    "exec": "shell",
    "cmd_exec": "shell",
    "pwsh": "powershell",
    "powershell_command": "powershell",
    "fs_read": "read_file",
    "view_file": "read_file",
    "open_file": "read_file",
    "read": "read_file",
    "cat": "read_file",
    "fs_write": "write_file",
    "create_file": "write_file",
    "save_file": "write_file",
    "overwrite_file": "write_file",
    "write": "write_file",
    "fs_edit": "edit_file",
    "replace_in_file": "edit_file",
    "str_replace": "edit_file",
    "patch_file": "edit_file",
    "modify_file": "edit_file",
    "update_file": "edit_file",
    "apply_diff": "edit_file",
    "edit": "edit_file",
    "patch_lines": "edit_file",
    "replace_lines": "edit_file",
    "mkdir": "make_dir",
    "create_dir": "make_dir",
    "create_directory": "make_dir",
    "create_folder": "make_dir",
    "make_directory": "make_dir",
    "md": "make_dir",
    "mv": "move_file",
    "move": "move_file",
    "move_path": "move_file",
    "rename": "move_file",
    "rename_file": "move_file",
    "cp": "copy_file",
    "copy": "copy_file",
    "copy_path": "copy_file",
    "rm": "delete_file",
    "del": "delete_file",
    "remove_file": "delete_file",
    "delete_path": "delete_file",
    "unlink": "delete_file",
    "ls": "list_dir",
    "dir": "list_dir",
    "list_files": "list_dir",
    "list_directory": "list_dir",
    "fs_list": "list_dir",
    "find_files": "glob",
    "search_files": "grep",
    "search_code": "grep",
    "ripgrep": "grep",
    "rg": "grep",
    "find_in_files": "grep",
    "search": "web_search",
    "internet_search": "web_search",
    "fetch": "web_fetch",
    "fetch_url": "web_fetch",
    "read_url": "web_fetch",
    "run_python": "python",
    "python_exec": "python",
    "py": "python",
}

PARAM_ALIASES = {
    "shell": {"command": "cmd", "script": "cmd", "code": "cmd", "input": "cmd", "workdir": "cwd"},
    "powershell": {"command": "cmd", "script": "cmd", "code": "cmd", "input": "cmd", "workdir": "cwd"},
    "read_file": {
        "file": "path", "file_path": "path", "filepath": "path", "filename": "path", "target_file": "path",
        "start_line": "offset", "line_start": "offset", "max_lines": "limit", "num_lines": "limit",
    },
    "write_file": {
        "file": "path", "file_path": "path", "filepath": "path", "filename": "path", "target_file": "path",
        "text": "content", "data": "content", "body": "content", "contents": "content", "code": "content", "new_content": "content",
    },
    "edit_file": {
        "file": "path", "file_path": "path", "filepath": "path", "filename": "path", "target_file": "path",
        "old_str": "find", "old_string": "find", "old_text": "find", "old": "find", "search": "find", "target": "find", "original": "find", "before": "find",
        "new_str": "replace", "new_string": "replace", "new_text": "replace", "new": "replace", "replacement": "replace", "updated": "replace", "after": "replace",
        "replace_all": "all", "line_start": "start_line", "from_line": "start_line", "line_end": "end_line", "to_line": "end_line",
    },
    "make_dir": {"dir": "path", "directory": "path", "folder": "path", "dir_path": "path", "target": "path", "name": "path"},
    "move_file": {"source": "src", "from": "src", "from_path": "src", "old_path": "src", "path": "src",
                  "dest": "dst", "destination": "dst", "to": "dst", "to_path": "dst", "new_path": "dst", "target": "dst"},
    "copy_file": {"source": "src", "from": "src", "from_path": "src", "path": "src",
                  "dest": "dst", "destination": "dst", "to": "dst", "to_path": "dst", "target": "dst"},
    "delete_file": {"file": "path", "file_path": "path", "target": "path", "dir": "path", "folder": "path"},
    "list_dir": {"dir": "path", "directory": "path", "folder": "path", "file_path": "path"},
    "glob": {"dir": "path", "directory": "path", "glob": "pattern", "mask": "pattern"},
    "grep": {"regex": "pattern", "query": "pattern", "search": "pattern", "dir": "path", "directory": "path", "file_path": "path"},
    "web_search": {"q": "query", "search_query": "query", "input": "query", "limit": "count", "num_results": "count"},
    "web_fetch": {"link": "url", "href": "url", "uri": "url"},
    "download": {"link": "url", "href": "url", "file": "path", "file_path": "path"},
    "python": {"script": "code", "cmd": "code", "command": "code", "input": "code"},
    "rag_search": {"q": "query", "search_query": "query", "limit": "top_k"},
    "rag_index": {"dir": "path", "folder": "path", "file_path": "path"},
    "ask_user": {"prompt": "question", "text": "question", "message": "question"},
    "check_goal_point": {"point": "index", "step": "index", "number": "index", "proof": "evidence"},
    "finish_goal": {"done": "achieved", "success": "achieved", "ok": "achieved", "result": "summary", "answer": "summary", "proof": "evidence"},
}


def normalize_tool_call(name, args, known_Plugin_or_Mcp=None):
    """Приводит имя инструмента и ключи аргументов к каноническим именам LocalHarness,
    чтобы модели без native tool_use не спотыкались на мелких расхождениях (file_path -> path, command -> cmd)."""
    raw_name = str(name or "").strip()
    norm_args = dict(args) if isinstance(args, dict) else {}
    known_ext = set(known_Plugin_or_Mcp or ())
    canon_name = raw_name
    if raw_name not in known_ext:
        low = raw_name.lower()
        if low in TOOL_NAME_ALIASES:
            canon_name = TOOL_NAME_ALIASES[low]
            if low in ("bash", "sh") and "mode" not in norm_args:
                norm_args["mode"] = "bash"
    pmap = PARAM_ALIASES.get(canon_name)
    if pmap and norm_args:
        remapped = {}
        for k, v in norm_args.items():
            target_k = pmap.get(k)
            if target_k and target_k not in norm_args and target_k not in remapped:
                remapped[target_k] = v
            else:
                remapped[k] = v
        norm_args = remapped
    return canon_name, norm_args


def _default_work_dir():
    return os.path.join(os.path.dirname(os.path.abspath(DATA_DIR)), "work")


_SPECIAL_FOLDER_PREFIXES = (
    ("рабочий стол", "Desktop"),
    ("desktop", "Desktop"),
    ("загрузки", "Downloads"),
    ("downloads", "Downloads"),
    ("документы", "Documents"),
    ("documents", "Documents"),
)


def resolve_path(path, base=None):
    fallback = base or _default_work_dir()
    if not path:
        return os.path.abspath(fallback)
    raw = os.path.expandvars(os.path.expanduser(str(path).strip().strip('"').strip("'")))
    # Исправляем типичную ошибку моделей на Windows: `C:my folder` -> `C:\my folder`
    if os.name == "nt" and re.match(r"^[A-Za-z]:(?![\\/])", raw):
        raw = raw[:2] + "\\" + raw[2:]
    low = raw.replace("\\", "/").lower()
    home = os.path.expanduser("~")
    for prefix, folder in _SPECIAL_FOLDER_PREFIXES:
        if low == prefix or low.startswith(prefix + "/"):
            tail = raw.replace("\\", "/")[len(prefix):].lstrip("/")
            cand_dir = os.path.join(home, folder)
            if os.path.isdir(cand_dir):
                return os.path.normpath(os.path.join(cand_dir, tail) if tail else cand_dir)
    if os.path.isabs(raw):
        return os.path.normpath(raw)
    return os.path.normpath(os.path.join(fallback, raw))


class Toolkit:
    def __init__(self, cfg):
        self.cfg = cfg
        raw_ws = str(cfg.get("workspace") or "").strip()
        ws_on = cfg.get("workspace_enabled", bool(raw_ws))
        self.has_workspace = bool(raw_ws and ws_on)
        self.workspace = raw_ws if self.has_workspace else (raw_ws or _default_work_dir())
        self.repl = Repl()
        self.jobs = {}
        self.tunnels = {}
        os.makedirs(self.workspace, exist_ok=True)
        self.shot_dir = os.path.join(DATA_DIR, "shots")
        os.makedirs(self.shot_dir, exist_ok=True)

    # ---------- shell / remote shell ----------
    def powershell(self, cmd=None, cwd=None, timeout=60, background=False, **kw):
        """Explicit PowerShell entry point for models that need Windows automation."""
        return self.shell(cmd=cmd, cwd=cwd, timeout=timeout, background=background, mode="powershell")

    @staticmethod
    def _available_keys():
        """Реальные приватные ключи этой машины."""
        ssh_dir = os.path.join(os.path.expanduser("~"), ".ssh")
        rows = []
        if os.path.isdir(ssh_dir):
            for name in sorted(os.listdir(ssh_dir)):
                if name.endswith(".pub") or name == "known_hosts" or name.endswith(".config"):
                    continue
                path = os.path.join(ssh_dir, name)
                if os.path.isfile(path):
                    rows.append(path)
        return rows

    @staticmethod
    def _available_pubkeys():
        """Реальные публичные ключи этой машины (.pub)."""
        ssh_dir = os.path.join(os.path.expanduser("~"), ".ssh")
        rows = {}
        if os.path.isdir(ssh_dir):
            for name in sorted(os.listdir(ssh_dir)):
                if name.endswith(".pub"):
                    path = os.path.join(ssh_dir, name)
                    try:
                        with open(path, "r", encoding="utf-8", errors="replace") as fh:
                            content = fh.read().strip()
                        if content and ("ssh-" in content or "ecdsa-" in content):
                            rows[name] = content
                    except Exception:
                        pass
        return rows

    @staticmethod
    def _parse_ssh_config():
        """Читает хосты из системного ~/.ssh/config."""
        ssh_dir = os.path.join(os.path.expanduser("~"), ".ssh")
        cfg_file = os.path.join(ssh_dir, "config")
        if not os.path.isfile(cfg_file):
            return {}
        hosts = {}
        current_hosts = []
        try:
            with open(cfg_file, "r", encoding="utf-8", errors="replace") as fh:
                for raw_line in fh:
                    line = raw_line.strip()
                    if not line or line.startswith("#"):
                        continue
                    parts = line.split(None, 1)
                    if len(parts) < 2:
                        continue
                    key, val = parts[0].lower(), parts[1].strip()
                    if key == "host":
                        current_hosts = [h for h in val.split() if "*" not in h and "?" not in h]
                        for h in current_hosts:
                            if h not in hosts:
                                hosts[h] = {}
                    elif current_hosts:
                        for h in current_hosts:
                            if key in ("hostname", "host"):
                                hosts[h]["host"] = val
                            elif key == "user":
                                hosts[h]["user"] = val
                            elif key == "port" and val.isdigit():
                                hosts[h]["port"] = int(val)
                            elif key == "identityfile":
                                resolved_id = os.path.expanduser(val.strip('"').strip("'"))
                                hosts[h]["key"] = resolved_id
        except Exception:
            pass
        return hosts

    def _resolve_key(self, key):
        """Модель часто придумывает linux-путь к ключу (/home/.../.ssh/id_rsa). Проверяем файл
        и, если его нет, подставляем реальный ключ этой машины — иначе SSH всегда откажет."""
        if key:
            path = os.path.expanduser(str(key))
            if os.path.isfile(path):
                return path, ""
            note = "ключ %s на этой машине не найден. " % path
        else:
            note = ""
        available = self._available_keys()
        if available:
            return available[0], note + "использован ключ по умолчанию: %s (доступные: %s)" \
                % (available[0], ", ".join(available))
        return key, note + ("доступных ключей в %s нет" % os.path.join(os.path.expanduser("~"), ".ssh"))

    def _ssh_params(self, profile=None, host=None, user=None, port=None, key=None):
        profiles = dict(self.cfg.get("ssh_profiles") or {})
        sys_hosts = self._parse_ssh_config()
        for h_name, h_info in sys_hosts.items():
            if h_name not in profiles:
                profiles[h_name] = h_info

        prof_name = profile or self.cfg.get("ssh_profile") or (host if host in profiles else None)
        selected = profiles.get(prof_name) or {}
        host = host or selected.get("host")
        user = user or selected.get("user")
        port = int(port if port is not None else (selected.get("port") or 22))
        key = key or selected.get("key")
        key, note = self._resolve_key(key)
        return host, user, port, key, note

    @staticmethod
    def _ssh_opts(timeout):
        # BatchMode: вместо зависшего password-промпта сразу ошибка; accept-new: первый коннект не спрашивает yes/no
        return ["-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new",
                "-o", "ConnectTimeout=%d" % max(1, min(int(timeout), 300)),
                "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3"]

    def ssh_connect(self, profile=None, host=None, user=None, port=None, key=None, sysinfo=True, **kw):
        diag_cmd = (
            "printf 'LOCALHARNESS_SSH_OK\n'; "
            "uname -sm 2>/dev/null || ver; "
            "echo '---LH_SYS---'; "
            "cat /etc/os-release 2>/dev/null | grep -E '^(PRETTY_NAME|NAME)=' | head -1 | cut -d= -f2 | tr -d '\"'; "
            "echo '---LH_UP---'; uptime -p 2>/dev/null || uptime 2>/dev/null; "
            "echo '---LH_MEM---'; free -h 2>/dev/null | awk '/Mem:/ {print $2 \" total, \" $7 \" avail\"}' || free -m 2>/dev/null | awk '/Mem:/ {print $2 \"MB total, \" $7 \"MB avail\"}'; "
            "echo '---LH_DISK---'; df -h / 2>/dev/null | awk 'NR==2 {print $2 \" total, \" $4 \" free (\" $5 \" used)\"}'; "
            "echo '---LH_DOCKER---'; command -v docker >/dev/null 2>&1 && docker --version 2>/dev/null || echo 'none'"
        ) if sysinfo else "printf LOCALHARNESS_SSH_OK; uname -sm 2>/dev/null || ver"
        result = self.ssh(command=diag_cmd, profile=profile, host=host, user=user, port=port, key=key, timeout=25)
        if result.get("ok"):
            result["connected"] = True
            stdout = result.get("stdout") or ""
            if "LOCALHARNESS_SSH_OK" in stdout:
                rest = stdout.split("LOCALHARNESS_SSH_OK", 1)[1].strip()
                lines = rest.splitlines()
                first_line = lines[0].strip() if lines else ""
                result["remote_os"] = first_line
                if "---LH_SYS---" in rest:
                    sys_info = {}
                    parts = rest.split("---LH_")
                    for p in parts[1:]:
                        marker, _, val = p.partition("---")
                        val = val.strip()
                        if marker == "SYS":
                            sys_info["distro"] = val
                        elif marker == "UP":
                            sys_info["uptime"] = val
                        elif marker == "MEM":
                            sys_info["memory"] = val
                        elif marker == "DISK":
                            sys_info["disk"] = val
                        elif marker == "DOCKER":
                            sys_info["docker"] = val if val != "none" else None
                    result["system"] = sys_info
            else:
                result["remote_os"] = stdout.strip()[:100]
        return result

    def ssh_profile(self, action="list", name=None, host=None, user=None, port=None, key=None, **kw):
        """List saved VPS profiles, save/delete, or show public keys for server setup."""
        from .config import save
        profiles = dict(self.cfg.get("ssh_profiles") or {})
        sys_hosts = self._parse_ssh_config()
        pubkeys = self._available_pubkeys()
        if action == "save":
            if not name or not host:
                return {"ok": False, "error": "для save нужны name и host"}
            entry = {"host": host}
            if user:
                entry["user"] = user
            if port:
                entry["port"] = int(port)
            if key:
                entry["key"] = os.path.expanduser(str(key))
            profiles[str(name)] = entry
            self.cfg["ssh_profiles"] = profiles
            save(self.cfg)
            result = {"ok": True, "saved": str(name), "profile": entry}
            if key and not os.path.isfile(os.path.expanduser(str(key))):
                result["note"] = ("путь к ключу %s на этой машине не найден — SSH его не увидит. "
                                  "Реальные ключи: %s" % (entry["key"], ", ".join(self._available_keys()) or "нет"))
            return result
        if action == "delete":
            if not name:
                return {"ok": False, "error": "для delete нужно указать name профиля"}
            if str(name) in profiles:
                deleted = profiles.pop(str(name))
                self.cfg["ssh_profiles"] = profiles
                save(self.cfg)
                return {"ok": True, "deleted": str(name), "profile": deleted}
            return {"ok": False, "error": "профиль %s не найден в config.json" % name}
        if action == "pubkey":
            if not pubkeys:
                return {"ok": False, "error": "публичные ключи (.pub) в ~/.ssh не найдены"}
            chosen_key = None
            if name and str(name) in profiles:
                k_path = profiles[str(name)].get("key")
                if k_path and os.path.isfile(k_path + ".pub"):
                    try:
                        chosen_key = open(k_path + ".pub", "r", encoding="utf-8").read().strip()
                    except Exception:
                        pass
            if not chosen_key:
                ed = [v for k, v in pubkeys.items() if "ed25519" in k]
                chosen_key = ed[0] if ed else next(iter(pubkeys.values()))
            cmd_instruction = "echo '%s' >> ~/.ssh/authorized_keys" % chosen_key
            return {"ok": True, "pubkey": chosen_key, "pubkeys": pubkeys,
                    "install_command": cmd_instruction,
                    "hint": "Выполните эту команду на удаленном сервере для настройки беспарольного доступа"}
        return {"ok": True, "profiles": profiles, "default": self.cfg.get("ssh_profile") or "",
                "available_keys": self._available_keys(), "system_hosts": sys_hosts,
                "public_keys": list(pubkeys.keys())}

    def _scp(self, argv_tail, host, user, port, key, timeout):
        scp = shutil.which("scp") or shutil.which("scp.exe")
        if not scp:
            return {"ok": False, "error": "OpenSSH scp не найден в PATH"}
        target = "%s@%s" % (user, host) if user else str(host)
        argv = [scp, "-P", str(port)] + self._ssh_opts(timeout)
        if key:
            argv += ["-i", os.path.expanduser(str(key))]
        argv += argv_tail
        try:
            proc = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True,
                                  timeout=float(timeout), creationflags=NO_WINDOW, env=child_env())
            return {"ok": proc.returncode == 0, "exit": proc.returncode, "host": target,
                    "stdout": truncate(decode_bytes(proc.stdout), 3000)[0],
                    "stderr": truncate(decode_bytes(proc.stderr), 3000)[0]}
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": "SCP таймаут %s с" % timeout, "host": target}
        except OSError as exc:
            return {"ok": False, "error": "SCP не запустился: %s" % exc}

    def ssh_upload(self, local_path=None, remote_path=None, profile=None, host=None, user=None,
                   port=None, key=None, timeout=120, recursive=False, **kw):
        host, user, port, key, key_note = self._ssh_params(profile, host, user, port, key)
        if not host:
            return {"ok": False, "error": "не указан host"}
        if not local_path:
            return {"ok": False, "error": "не указан local_path"}
        local = resolve_path(local_path, self.workspace)
        if not os.path.exists(local):
            return {"ok": False, "error": "нет локального пути: %s" % local}
        target = "%s@%s" % (user, host) if user else str(host)
        is_dir = os.path.isdir(local)
        argv_tail = []
        if recursive or is_dir:
            argv_tail.append("-r")
        argv_tail += [local, "%s:%s" % (target, remote_path)]
        result = self._scp(argv_tail, host, user, port, key, timeout)
        return dict(result, local_path=local, remote_path=remote_path, is_dir=is_dir)

    def ssh_download(self, remote_path=None, local_path=None, profile=None, host=None, user=None,
                     port=None, key=None, timeout=120, recursive=False, **kw):
        """Скачать файл с VPS через scp (remote -> local)."""
        host, user, port, key, key_note = self._ssh_params(profile, host, user, port, key)
        if not host:
            return {"ok": False, "error": "не указан host"}
        if not remote_path:
            return {"ok": False, "error": "нужен remote_path"}
        local = resolve_path(local_path or os.path.join(self.workspace, os.path.basename(str(remote_path))),
                             self.workspace)
        os.makedirs(os.path.dirname(local) or ".", exist_ok=True)
        target = "%s@%s" % (user, host) if user else str(host)
        argv_tail = []
        if recursive:
            argv_tail.append("-r")
        argv_tail += ["%s:%s" % (target, remote_path), local]
        result = self._scp(argv_tail, host, user, port, key, timeout)
        if result.get("ok"):
            if os.path.isfile(local):
                result["bytes"] = os.path.getsize(local)
            elif os.path.isdir(local):
                total = sum(os.path.getsize(os.path.join(r, f)) for r, _, fs in os.walk(local) for f in fs)
                result["bytes"] = total
                result["is_dir"] = True
        return dict(result, local_path=local, remote_path=remote_path)

    def ssh(self, command=None, profile=None, host=None, user=None, port=None, key=None,
            timeout=60, background=False, mode="auto", **kw):
        """Run a command on a VPS through the installed OpenSSH client.

        Authentication is intentionally delegated to OpenSSH: use an ssh key,
        ssh-agent, or a configured profile. Passwords are not accepted in JSON
        config and are not logged by LocalHarness.
        """
        host, user, port, key, key_note = self._ssh_params(profile, host, user, port, key)
        if not host:
            return {"ok": False, "error": "не указан host: передай host или настрой ssh_profiles в config.json"}
        if not command or not str(command).strip():
            return {"ok": False, "error": "пустая команда для VPS"}
        ssh_bin = shutil.which("ssh") or shutil.which("ssh.exe")
        if not ssh_bin:
            return {"ok": False, "error": "OpenSSH client не найден в PATH"}
        target = "%s@%s" % (user, host) if user else str(host)
        argv = [ssh_bin, "-p", str(port)] + self._ssh_opts(timeout)
        if key:
            argv += ["-i", os.path.expanduser(str(key))]

        cmd_str = str(command)
        use_stdin = (mode == "script" or (mode == "auto" and "\n" in cmd_str)) and not background
        if use_stdin:
            argv += [target, "bash -s 2>&1 || sh -s 2>&1"]
        else:
            argv += [target, cmd_str]

        try:
            if background:
                log_path = os.path.join(DATA_DIR, "jobs", "%s.log" % uuid.uuid4().hex[:6])
                os.makedirs(os.path.dirname(log_path), exist_ok=True)
                handle = open(log_path, "w", encoding="utf-8", errors="replace")
                proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=handle,
                                        stderr=subprocess.STDOUT, creationflags=NO_WINDOW)
                self.jobs[proc.pid] = {"pid": proc.pid, "log": log_path,
                                       "cmd": "ssh %s" % target, "started": time.time(), "handle": handle}
                return {"ok": True, "background": True, "pid": proc.pid, "log": log_path,
                        "host": target}
            proc = subprocess.run(argv, input=cmd_str.encode("utf-8") if use_stdin else None,
                                  stdin=None if use_stdin else subprocess.DEVNULL,
                                  capture_output=True, timeout=float(timeout), creationflags=NO_WINDOW,
                                  env=child_env())
            out = truncate(decode_bytes(proc.stdout), MAX_OUT)[0]
            err = truncate(decode_bytes(proc.stderr), 3000)[0]
            result = {"ok": proc.returncode == 0, "exit": proc.returncode,
                      "stdout": out, "stderr": err, "host": target, "port": port}
            if key_note:
                result["note"] = key_note
            if not result["ok"] and "Permission denied" in (err or ""):
                result["hint"] = ("сервер не принял ключ. Проверь, что нужный публичный ключ добавлен на VPS "
                                  "(~/.ssh/authorized_keys), или используй ssh_profile(action='pubkey'). "
                                  "Пароль харнес не спрашивает и не подставляет.")
            return result
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": "SSH таймаут %s с для %s" % (timeout, target), "host": target}
        except OSError as exc:
            return {"ok": False, "error": "SSH не запустился: %s" % exc}

    def ssh_tunnel(self, action="open", local_port=None, remote_port=None, remote_host="127.0.0.1",
                   profile=None, host=None, user=None, port=None, key=None, pid=None, **kw):
        """SSH port forwarding tunnel:
        open — пробросить local_port к remote_host:remote_port на VPS в фоне.
        close — остановить туннель по local_port или pid.
        list — показать активные туннели.
        """
        if not hasattr(self, "tunnels"):
            self.tunnels = {}

        if action == "list":
            rows = []
            for lp, meta in list(self.tunnels.items()):
                proc = meta.get("proc")
                alive = (proc.poll() is None) if proc else psutil_alive(meta.get("pid"))
                if not alive:
                    self.tunnels.pop(lp, None)
                    continue
                rows.append({"local_port": lp, "remote": meta["remote"],
                             "target": meta["target"], "pid": meta["pid"],
                             "uptime_sec": int(time.time() - meta["started"])})
            return {"ok": True, "tunnels": rows}

        if action == "close":
            target_port = int(local_port) if local_port is not None else None
            meta = None
            if target_port and target_port in self.tunnels:
                meta = self.tunnels.pop(target_port)
            elif pid is not None:
                p_id = int(pid)
                for lp, m in list(self.tunnels.items()):
                    if m.get("pid") == p_id:
                        meta = self.tunnels.pop(lp)
                        target_port = lp
                        break
            if not meta:
                return {"ok": False, "error": "туннель для %s не найден" % (local_port or pid)}
            proc = meta.get("proc")
            if proc:
                try:
                    proc.terminate()
                except Exception:
                    pass
            return {"ok": True, "closed": target_port, "pid": meta.get("pid")}

        if action == "open":
            if not local_port or not remote_port:
                return {"ok": False, "error": "для open нужны local_port и remote_port"}
            l_port = int(local_port)
            r_port = int(remote_port)
            r_host = str(remote_host or "127.0.0.1").strip()

            if l_port in self.tunnels:
                meta = self.tunnels[l_port]
                if (meta.get("proc") and meta["proc"].poll() is None) or psutil_alive(meta.get("pid")):
                    return {"ok": True, "already_open": True, "local_port": l_port,
                            "remote": meta["remote"], "pid": meta["pid"]}

            host, user, port, key, key_note = self._ssh_params(profile, host, user, port, key)
            if not host:
                return {"ok": False, "error": "не указан host"}
            ssh_bin = shutil.which("ssh") or shutil.which("ssh.exe")
            if not ssh_bin:
                return {"ok": False, "error": "OpenSSH client не найден в PATH"}
            target = "%s@%s" % (user, host) if user else str(host)

            argv = [ssh_bin, "-N", "-L", "%d:%s:%d" % (l_port, r_host, r_port),
                    "-p", str(port)] + self._ssh_opts(60)
            if key:
                argv += ["-i", os.path.expanduser(str(key))]
            argv += [target]

            log_path = os.path.join(DATA_DIR, "jobs", "tunnel_%d.log" % l_port)
            os.makedirs(os.path.dirname(log_path), exist_ok=True)
            handle = open(log_path, "w", encoding="utf-8", errors="replace")
            try:
                proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=handle,
                                        stderr=subprocess.STDOUT, creationflags=NO_WINDOW)
            except Exception as exc:
                return {"ok": False, "error": "не удалось запустить ssh tunnel: %s" % exc}

            time.sleep(1.0)
            if proc.poll() is not None:
                handle.close()
                err = ""
                try:
                    with open(log_path, "r", encoding="utf-8", errors="replace") as fh:
                        err = fh.read().strip()
                except Exception:
                    pass
                return {"ok": False, "error": "SSH tunnel завершился сразу (код %s): %s" % (proc.returncode, err or "ошибка подключения")}

            meta = {"pid": proc.pid, "proc": proc, "local_port": l_port,
                    "remote": "%s:%d" % (r_host, r_port), "target": target,
                    "log": log_path, "started": time.time()}
            self.tunnels[l_port] = meta
            self.jobs[proc.pid] = {"pid": proc.pid, "log": log_path,
                                   "cmd": "ssh -L %d:%s:%d %s" % (l_port, r_host, r_port, target),
                                   "started": time.time(), "handle": handle}
            return {"ok": True, "local_port": l_port, "remote": "%s:%d" % (r_host, r_port),
                    "target": target, "pid": proc.pid}

        return {"ok": False, "error": "действие %s неизвестно (open|close|list)" % action}

    def model_info(self, **kw):
        try:
            from .llm import LLM
            from . import sizing as sizing_mod
            client = LLM(self.cfg)
            hw = sizing_mod.get_hardware_profile()
            return {"ok": True, "provider": client.label, "models": client.models(), "hardware": hw}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def model_estimate(self, model=None, context_length=8192, **kw):
        """Оценивает требования модели к памяти (RAM/VRAM), скорость tok/s и риск лагов UI."""
        from . import sizing as sizing_mod
        from . import lms as lms_mod
        cfg = self.cfg
        from .config import normalize_context
        ctx = normalize_context(context_length or cfg.get("lms_context_length"), 8192)
        disk, _ = lms_mod.disk_models(cfg)
        loaded, _ = lms_mod.loaded_models(cfg)
        target = None
        m_name = str(model or cfg.get("model") or "").strip()
        for item in (loaded or []) + (disk or []):
            if m_name and m_name in (item.get("modelKey"), item.get("path"), item.get("identifier"), item.get("displayName")):
                target = item
                break
        if not target and (disk or loaded):
            target = (loaded or disk)[0]
        if not target:
            target = {"modelKey": m_name or "default-8b", "paramsString": "8B", "sizeBytes": 5000000000}
        hw = sizing_mod.get_hardware_profile()
        estimate = sizing_mod.estimate_model_fit(target, context_length=ctx, hw=hw)
        return {"ok": True, "model": target.get("displayName") or target.get("modelKey") or m_name,
                "estimate": estimate}

    def dataset_append(self, path=None, instruction=None, input="", output=None, **kw):
        target = resolve_path(path, self.workspace)
        if not instruction or output is None:
            return {"ok": False, "error": "нужны instruction и output"}
        os.makedirs(os.path.dirname(target), exist_ok=True)
        row = {"instruction": str(instruction), "input": str(input or ""), "output": str(output)}
        with open(target, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        return {"ok": True, "path": target, "record": row}

    def dataset_validate(self, path=None, **kw):
        target = resolve_path(path, self.workspace)
        if not os.path.isfile(target):
            return {"ok": False, "error": "датасет не найден: %s" % target}
        valid = invalid = 0
        errors = []
        with open(target, "r", encoding="utf-8") as fh:
            for line_no, line in enumerate(fh, 1):
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                    if not isinstance(row, dict) or not row.get("instruction") or "output" not in row:
                        raise ValueError("нужны instruction и output")
                    valid += 1
                except Exception as exc:
                    invalid += 1
                    if len(errors) < 10:
                        errors.append({"line": line_no, "error": str(exc)})
        return {"ok": invalid == 0 and valid > 0, "path": target, "valid": valid, "invalid": invalid, "errors": errors}

    def train_model(self, command=None, cwd=None, timeout=3600, background=True, **kw):
        if not command:
            return {"ok": False, "error": "нужна команда тренера"}
        return self.shell(cmd=command, cwd=cwd or self.workspace, timeout=timeout, background=background, mode="powershell")

    def shell(self, cmd=None, cwd=None, timeout=60, background=False, mode=None, command=None, **kw):
        cmd = cmd or command or ""
        if not cmd.strip():
            return {"ok": False, "error": "пустая команда"}
        cwd = resolve_path(cwd, self.workspace)
        mode = mode or ("bash" if os.environ.get("BASH") else "powershell")
        if mode == "bash":
            argv = ["bash", "-lc", cmd]
        elif mode == "raw":
            argv = cmd
        else:
            # PS 5.1 пишет в OEM-кодировке — кириллица билась; форсируем UTF-8 на вывод
            cmd = ("[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
                   "$OutputEncoding=[System.Text.Encoding]::UTF8; " + cmd)
            argv = ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", cmd]
        flags = NO_WINDOW
        try:
            if background:
                log_path = os.path.join(DATA_DIR, "jobs", "%s.log" % uuid.uuid4().hex[:6])
                os.makedirs(os.path.dirname(log_path), exist_ok=True)
                handle = open(log_path, "w", encoding="utf-8", errors="replace")
                proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=handle,
                                        stderr=subprocess.STDOUT, cwd=cwd, creationflags=flags,
                                        shell=False, env=child_env())
                self.jobs[proc.pid] = {"pid": proc.pid, "log": log_path, "cmd": cmd, "started": time.time(), "handle": handle}
                return {"ok": True, "background": True, "pid": proc.pid, "log": log_path,
                        "note": "запущено в фоне; забери вывод через jobs(action='log', pid=%d)" % proc.pid}
            try:
                code, raw_out, raw_err, timed_out = run_capture(argv, timeout, cwd=cwd, flags=flags)
            except FileNotFoundError as exc:
                return {"ok": False, "error": "не найден интерпретатор: %s" % exc}
            out, dropped = truncate(decode_bytes(raw_out) if isinstance(raw_out, bytes) else (raw_out or ""))
            err, dropped2 = truncate(decode_bytes(raw_err) if isinstance(raw_err, bytes) else (raw_err or ""), 3000)
            if timed_out:
                return {"ok": False, "error": "таймаут %s с — команда убита вместе с дочерними процессами" % timeout,
                        "stdout_so_far": out}
            return {"ok": code == 0, "exit": code, "stdout": out,
                    "stderr": err, "dropped_chars": dropped + dropped2, "cwd": cwd}
        except FileNotFoundError as exc:
            return {"ok": False, "error": "не найден интерпретатор: %s" % exc}

    def jobs_tool(self, action="list", pid=None, lines=60, **kw):
        if action == "list":
            rows = []
            for meta in self.jobs.values():
                rows.append({"pid": meta["pid"], "alive": psutil_alive(meta["pid"]), "cmd": meta["cmd"][:120], "log": meta["log"]})
            return {"ok": True, "jobs": rows}
        if pid is None:
            return {"ok": False, "error": "нужен pid"}
        meta = self.jobs.get(int(pid)) if str(pid).isdigit() else None
        if not meta:
            for root, _dirs, _files in os.walk(os.path.join(DATA_DIR, "jobs")):
                if os.path.exists(os.path.join(root, "%s.log" % pid)):
                    meta = {"log": os.path.join(root, "%s.log" % pid)}
                    break
        if not meta:
            return {"ok": False, "error": "нет задачи с pid=%s" % pid}
        if action == "kill":
            try:
                import psutil
                psutil.Process(int(pid)).terminate()
                return {"ok": True, "killed": int(pid)}
            except Exception as exc:
                return {"ok": False, "error": str(exc)}
        try:
            with open(meta["log"], "r", encoding="utf-8", errors="replace") as fh:
                tail = fh.read()
            return {"ok": True, "alive": psutil_alive(int(pid)), "log": truncate(tail, 4000)[0]}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    # ---------- files ----------
    def read_file(self, path=None, offset=1, limit=400, **kw):
        target = resolve_path(path, self.workspace)
        if not os.path.exists(target):
            return {"ok": False, "error": "нет файла: %s" % target}
        size = os.path.getsize(target)
        if size > 6_000_000 and not os.environ.get("LH_FORCE"):
            return {"ok": False, "error": "файл %d МБ — читай частями через offset/limit" % (size // 1048576)}
        try:
            with open(target, "r", encoding="utf-8", errors="replace") as fh:
                lines = fh.readlines()
        except IsADirectoryError:
            return self.list_dir(path=target)
        start = max(1, int(offset or 1))
        lim = max(1, int(limit or 400))
        chunk = lines[start - 1:start - 1 + lim]
        body = "\n".join("%5d | %s" % (i + start, ln.rstrip("\r\n")) for i, ln in enumerate(chunk))
        text, dropped = truncate(body, MAX_OUT)
        return {"ok": True, "path": target, "lines_total": len(lines), "shown": "%d-%d" % (start, start + len(chunk) - 1),
                "content": text, "truncated_chars": dropped}

    @staticmethod
    def _unwrap_code_fence(text, target_path=""):
        """Убирает случайную внешнюю обёртку ```python ... ``` у слабых моделей (кроме .md файлов)."""
        if not text:
            return text
        ext = os.path.splitext(str(target_path or ""))[1].lower()
        if ext in (".md", ".markdown", ".mdx", ".rst"):
            return text
        s = text.strip()
        m = re.match(r"^```[A-Za-z0-9_+\-]*\r?\n([\s\S]*?)\r?\n```\s*$", s)
        if m and "```" not in m.group(1):
            return m.group(1) + ("\n" if text.endswith("\n") else "")
        return text

    @staticmethod
    def _check_syntax_warning(target_path, text):
        ext = os.path.splitext(str(target_path or ""))[1].lower()
        if ext == ".py":
            import ast
            try:
                ast.parse(text, filename=os.path.basename(target_path))
            except SyntaxError as exc:
                return "ВНИМАНИЕ: синтаксическая ошибка Python на строке %s: %s" % (exc.lineno, exc.msg)
        elif ext == ".json" and text.strip():
            try:
                json.loads(text)
            except ValueError as exc:
                return "ВНИМАНИЕ: невалидный JSON: %s" % exc
        return ""

    @staticmethod
    def _numbered_snippet(text, center_line=1, radius=4):
        lines = (text or "").splitlines()
        if not lines:
            return ""
        s0 = max(0, int(center_line) - 1 - radius)
        s1 = min(len(lines), int(center_line) + radius)
        return "\n".join("%5d | %s" % (i + 1, lines[i]) for i in range(s0, s1))

    def make_dir(self, path=None, **kw):
        if not path and kw:
            for alt_k in ("dir", "directory", "folder", "name", "target"):
                if kw.get(alt_k):
                    path = kw[alt_k]
                    break
        if not path:
            return {"ok": False, "error": "не указан path папки"}
        target = resolve_path(path, self.workspace)
        if os.path.exists(target) and not os.path.isdir(target):
            return {"ok": False, "error": "путь уже занят файлом: %s" % target}
        existed = os.path.isdir(target)
        os.makedirs(target, exist_ok=True)
        return {"ok": True, "path": target, "created": not existed}

    def move_file(self, src=None, dst=None, overwrite=True, **kw):
        if not src or not dst:
            return {"ok": False, "error": "нужны параметры src (откуда) и dst (куда)"}
        src_p = resolve_path(src, self.workspace)
        dst_p = resolve_path(dst, self.workspace)
        if not os.path.exists(src_p):
            return {"ok": False, "error": "исходный путь не найден: %s" % src_p}
        if os.path.isdir(dst_p) and not os.path.isdir(src_p):
            dst_p = os.path.join(dst_p, os.path.basename(src_p))
        if os.path.exists(dst_p) and not overwrite:
            return {"ok": False, "error": "целевой путь уже существует: %s" % dst_p}
        os.makedirs(os.path.dirname(dst_p) or ".", exist_ok=True)
        shutil.move(src_p, dst_p)
        return {"ok": True, "src": src_p, "dst": dst_p, "path": dst_p}

    def copy_file(self, src=None, dst=None, overwrite=True, **kw):
        if not src or not dst:
            return {"ok": False, "error": "нужны параметры src (откуда) и dst (куда)"}
        src_p = resolve_path(src, self.workspace)
        dst_p = resolve_path(dst, self.workspace)
        if not os.path.exists(src_p):
            return {"ok": False, "error": "исходный путь не найден: %s" % src_p}
        if os.path.isdir(dst_p) and not os.path.isdir(src_p):
            dst_p = os.path.join(dst_p, os.path.basename(src_p))
        if os.path.exists(dst_p) and not overwrite:
            return {"ok": False, "error": "целевой путь уже существует: %s" % dst_p}
        os.makedirs(os.path.dirname(dst_p) or ".", exist_ok=True)
        if os.path.isdir(src_p):
            shutil.copytree(src_p, dst_p, dirs_exist_ok=bool(overwrite))
        else:
            shutil.copy2(src_p, dst_p)
        return {"ok": True, "src": src_p, "dst": dst_p, "path": dst_p}

    def delete_file(self, path=None, recursive=False, **kw):
        if not path:
            return {"ok": False, "error": "не указан path для удаления"}
        target = resolve_path(path, self.workspace)
        norm_t = os.path.normcase(os.path.abspath(target))
        # Защита от случайного удаления корня диска или системных папок
        if re.fullmatch(r"[a-z]:\\", norm_t) or norm_t in (
            os.path.normcase(os.path.expanduser("~")),
            os.path.normcase(os.path.abspath(DATA_DIR)),
            os.path.normcase(os.path.dirname(os.path.abspath(DATA_DIR))),
        ):
            return {"ok": False, "error": "удаление корневой/системной директории заблокировано: %s" % target}
        if not os.path.exists(target):
            return {"ok": False, "error": "путь не найден: %s" % target}
        if os.path.isdir(target):
            if os.listdir(target) and not recursive:
                return {"ok": False, "error": "папка не пуста (передай recursive=true, если нужно удалить со всем содержимым): %s" % target}
            shutil.rmtree(target) if recursive else os.rmdir(target)
            return {"ok": True, "deleted": target, "type": "dir"}
        os.remove(target)
        return {"ok": True, "deleted": target, "type": "file"}

    def write_file(self, path=None, content="", mode="overwrite", **kw):
        if not path:
            return {"ok": False, "error": "не указан path файла"}
        if content == "" and kw:
            for alt_k in ("text", "code", "body", "data", "contents", "new_content", "replace"):
                if alt_k in kw and kw[alt_k] is not None:
                    content = str(kw[alt_k])
                    break
        content = "" if content is None else str(content)
        target = resolve_path(path, self.workspace)
        if mode != "append":
            content = self._unwrap_code_fence(content, target)
        if mode == "append":
            os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
            with open(target, "a", encoding="utf-8") as fh:
                fh.write(content)
            final_text = content
            try:
                with open(target, "r", encoding="utf-8", errors="replace") as rfh:
                    final_text = rfh.read()
            except Exception:
                pass
        else:
            os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
            tmp = target + ".lh.tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(content)
            os.replace(tmp, target)
            final_text = content
        out = {"ok": True, "path": target, "bytes": os.path.getsize(target), "lines": len(final_text.splitlines())}
        warn = self._check_syntax_warning(target, final_text)
        if warn:
            out["syntax_warning"] = warn
        return out

    @staticmethod
    def _strip_read_line_numbers(block):
        """Убирает префиксы номеров строк `   12 | `, которые слабые 2B–8B модели часто копируют из read_file."""
        lines = block.splitlines()
        if not lines:
            return block, False
        num_re = re.compile(r"^\s*\d+\s*\|\s?(.*)$")
        non_empty = [ln for ln in lines if ln.strip()]
        if not non_empty or not all(num_re.match(ln) for ln in non_empty):
            return block, False
        cleaned = [num_re.match(ln).group(1) if num_re.match(ln) else ln for ln in lines]
        return "\n".join(cleaned), True

    def edit_file(self, path=None, find=None, replace=None, all=False, start_line=None, end_line=None, edits=None, **kw):
        if not path:
            return {"ok": False, "error": "не указан path файла"}
        target = resolve_path(path, self.workspace)
        if replace is None and kw:
            for alt_r in ("content", "code", "new_text", "new_str", "replacement"):
                if alt_r in kw and kw[alt_r] is not None:
                    replace = str(kw[alt_r])
                    break

        # Пакетный режим: edits=[{"find": "...", "replace": "..."}, ...]
        if isinstance(edits, list) and edits:
            if not os.path.exists(target):
                return {"ok": False, "error": "нет файла: %s" % target}
            applied = 0
            last_res = None
            for idx_e, item in enumerate(edits):
                if not isinstance(item, dict):
                    continue
                sub = self.edit_file(
                    path=target,
                    find=item.get("find", item.get("old_str", item.get("old"))),
                    replace=item.get("replace", item.get("new_str", item.get("new", ""))),
                    all=bool(item.get("all", all)),
                    start_line=item.get("start_line"),
                    end_line=item.get("end_line"),
                )
                if not sub.get("ok"):
                    return {"ok": False, "error": "ошибка на правке #%d (уже применено %d): %s" % (idx_e + 1, applied, sub.get("error")), "applied": applied}
                applied += int(sub.get("replacements") or 1)
                last_res = sub
            return dict(last_res or {"ok": True, "path": target}, replacements=applied)

        # Режим замены по номерам строк (1-based включительно, как в выводе read_file)
        if start_line is not None and replace is not None:
            if not os.path.exists(target):
                return {"ok": False, "error": "нет файла: %s" % target}
            with open(target, "r", encoding="utf-8", errors="replace") as fh:
                src = fh.read()
            eol = "\r\n" if "\r\n" in src else "\n"
            trailing_nl = src.endswith(("\n", "\r\n")) or not src
            src_lines = src.splitlines()
            s_ln = max(1, int(start_line))
            e_ln = max(s_ln - 1, int(end_line if end_line is not None else s_ln))
            if s_ln > len(src_lines) + 1:
                return {"ok": False, "error": "start_line=%d больше длины файла (%d строк)" % (s_ln, len(src_lines))}
            rep_clean = self._unwrap_code_fence(str(replace), target)
            stripped_rep, rep_nums = self._strip_read_line_numbers(rep_clean)
            if rep_nums:
                rep_clean = stripped_rep
            rep_lines = [ln.rstrip("\r\n") for ln in rep_clean.replace("\r\n", "\n").split("\n")] if rep_clean != "" else []
            new_lines = src_lines[:s_ln - 1] + rep_lines + src_lines[e_ln:]
            new_src = eol.join(new_lines) + (eol if trailing_nl and new_lines else "")
            tmp = target + ".lh.tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(new_src)
            os.replace(tmp, target)
            out = {
                "ok": True, "path": target, "replacements": 1,
                "lines_replaced": "%d-%d" % (s_ln, e_ln),
                "bytes": os.path.getsize(target),
                "preview": self._numbered_snippet(new_src, s_ln),
            }
            warn = self._check_syntax_warning(target, new_src)
            if warn:
                out["syntax_warning"] = warn
            return out

        # Если модель вызвала edit_file с пустым find для создания нового/пустого файла — спасаем как write_file
        if (find is None or find == "") and replace is not None and not os.path.exists(target):
            return self.write_file(path=path, content=str(replace))
        if find is None or replace is None:
            return {"ok": False, "error": "нужны параметры path + (find и replace) ЛИБО (start_line, end_line и replace), или используй write_file"}
        find = self._unwrap_code_fence(str(find), target)
        replace = self._unwrap_code_fence(str(replace), target)
        if not os.path.exists(target):
            return {"ok": False, "error": "нет файла: %s (чтобы создать новый файл — используй write_file)" % target}
        with open(target, "r", encoding="utf-8", errors="replace") as fh:
            src = fh.read()
        if find == "" and src == "":
            return self.write_file(path=path, content=replace)
        if find == "":
            return {"ok": False, "error": "параметр find пуст — укажи заменяемый фрагмент текста, start_line/end_line или используй write_file"}

        # Авто-очистка случайно скопированных номеров строк из read_file (`   12 | ...`)
        if src.count(find) == 0 and "|" in find:
            stripped_find, had_nums = self._strip_read_line_numbers(find)
            if had_nums and stripped_find:
                find = stripped_find
                stripped_rep, rep_nums = self._strip_read_line_numbers(replace)
                if rep_nums:
                    replace = stripped_rep

        # Уровень 1 и 2: буквальное совпадение + CRLF <-> LF
        count = src.count(find)
        if count == 0 and ("\r\n" in src or "\r\n" in find):
            if "\r\n" in src and "\r\n" not in find:
                find_alt = find.replace("\n", "\r\n")
                if src.count(find_alt) > 0:
                    find = find_alt
                    replace = replace.replace("\r\n", "\n").replace("\n", "\r\n")
                    count = src.count(find)
            elif "\r\n" not in src and "\r\n" in find:
                find_alt = find.replace("\r\n", "\n")
                if src.count(find_alt) > 0:
                    find = find_alt
                    replace = replace.replace("\r\n", "\n")
                    count = src.count(find)

        if count > 0:
            if count > 1 and not all:
                return {"ok": False, "error": "совпадений %d — уточни find (добавь 1-2 соседние строки), укажи start_line/end_line или поставь all=true" % count}
            first_pos = src.find(find)
            edit_line = src[:max(0, first_pos)].count("\n") + 1
            new = src.replace(find, replace) if all else src.replace(find, replace, 1)
            tmp = target + ".lh.tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(new)
            os.replace(tmp, target)
            out = {
                "ok": True, "path": target, "replacements": count if all else 1,
                "bytes": os.path.getsize(target),
                "preview": self._numbered_snippet(new, edit_line),
            }
            warn = self._check_syntax_warning(target, new)
            if warn:
                out["syntax_warning"] = warn
            return out

        # Уровень 3, 4 и 5: построчное сопоставление (rstrip, indent и нормализация пробелов/пустых строк)
        eol = "\r\n" if "\r\n" in src else "\n"
        trailing_nl = src.endswith(("\n", "\r\n"))
        src_lines = src.splitlines()
        find_lines = [ln.rstrip("\r\n") for ln in find.strip("\r\n").splitlines()] if find.strip() else []
        rep_lines = [ln.rstrip("\r\n") for ln in replace.replace("\r\n", "\n").split("\n")]

        matched_spans = []  # list of (start_idx, end_idx_exclusive)
        mode_used = ""
        m_len = len(find_lines)
        if m_len > 0 and m_len <= len(src_lines):
            # 3. rstrip match (игнор trailing spaces)
            f_rstrip = [ln.rstrip() for ln in find_lines]
            for idx in range(len(src_lines) - m_len + 1):
                if [s.rstrip() for s in src_lines[idx:idx + m_len]] == f_rstrip:
                    matched_spans.append((idx, idx + m_len))
            if matched_spans:
                mode_used = "rstrip"
            else:
                # 4. strip match (гибкий к базовому отступу, когда 2B модель теряет пробелы слева)
                f_strip = [ln.strip() for ln in find_lines]
                if any(f_strip):
                    for idx in range(len(src_lines) - m_len + 1):
                        if [s.strip() for s in src_lines[idx:idx + m_len]] == f_strip:
                            matched_spans.append((idx, idx + m_len))
                    if matched_spans:
                        mode_used = "indent"

        # 5. Нормализация внутренних пробелов и пропуск пустых строк (спасает при мелких опечатках пробелов)
        if not matched_spans and find_lines:
            norm_ws = lambda s: re.sub(r"[ \t]+", " ", s.strip())
            f_nonempty = [norm_ws(ln) for ln in find_lines if ln.strip()]
            if f_nonempty:
                src_nonempty = [(i, norm_ws(ln)) for i, ln in enumerate(src_lines) if ln.strip()]
                k_len = len(f_nonempty)
                for pos in range(len(src_nonempty) - k_len + 1):
                    if [x[1] for x in src_nonempty[pos:pos + k_len]] == f_nonempty:
                        s_i = src_nonempty[pos][0]
                        e_i = src_nonempty[pos + k_len - 1][0] + 1
                        matched_spans.append((s_i, e_i))
                if matched_spans:
                    mode_used = "ws_norm"

        if matched_spans:
            if len(matched_spans) > 1 and not all:
                return {"ok": False, "error": "найдено %d похожих блоков по отступам — уточни find, укажи start_line/end_line или поставь all=true" % len(matched_spans)}
            spans = matched_spans if all else [matched_spans[0]]
            new_lines = list(src_lines)
            first_edit_line = spans[0][0] + 1
            for s_idx, e_idx in reversed(spans):
                adj_rep = list(rep_lines)
                if mode_used in ("indent", "ws_norm"):
                    src_indent = 0
                    find_indent = 0
                    for sl in src_lines[s_idx:e_idx]:
                        if sl.strip():
                            src_indent = len(sl) - len(sl.lstrip(" "))
                            break
                    for fl in find_lines:
                        if fl.strip():
                            find_indent = len(fl) - len(fl.lstrip(" "))
                            break
                    delta_indent = src_indent - find_indent
                    if delta_indent != 0:
                        reindented = []
                        for rl in adj_rep:
                            if not rl.strip():
                                reindented.append("")
                            elif delta_indent > 0:
                                reindented.append((" " * delta_indent) + rl)
                            else:
                                cur_sp = len(rl) - len(rl.lstrip(" "))
                                cut = min(cur_sp, -delta_indent)
                                reindented.append(rl[cut:])
                        adj_rep = reindented
                new_lines[s_idx:e_idx] = adj_rep
            new_src = eol.join(new_lines) + (eol if trailing_nl and new_lines else "")
            tmp = target + ".lh.tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(new_src)
            os.replace(tmp, target)
            out = {
                "ok": True, "path": target, "replacements": len(spans),
                "bytes": os.path.getsize(target), "fuzzy": mode_used,
                "preview": self._numbered_snippet(new_src, first_edit_line),
            }
            warn = self._check_syntax_warning(target, new_src)
            if warn:
                out["syntax_warning"] = warn
            return out

        # Подсказываем модели самый похожий кусок файла с номерами строк, чтобы со следующей попытки она попала точно!
        import difflib
        best_snippet = ""
        if src_lines and find_lines:
            win = max(1, min(len(src_lines), len(find_lines) + 2))
            best_score = 0.0
            best_idx = 0
            needle = "\n".join(ln.strip() for ln in find_lines)
            step = 1 if len(src_lines) <= 400 else max(1, win // 2)
            for idx in range(0, max(1, len(src_lines) - win + 1), step):
                cand = "\n".join(ln.strip() for ln in src_lines[idx:idx + win])
                sc = difflib.SequenceMatcher(None, needle, cand).ratio()
                if sc > best_score:
                    best_score = sc
                    best_idx = idx
            if best_score >= 0.35:
                s0 = max(0, best_idx - 2)
                s1 = min(len(src_lines), best_idx + win + 2)
                best_snippet = "\n".join("%5d | %s" % (i + 1, src_lines[i]) for i in range(s0, s1))
        hint_block = best_snippet or "\n".join("%5d | %s" % (i + 1, src_lines[i]) for i in range(min(18, len(src_lines))))
        return {
            "ok": False,
            "error": (
                "фрагмент find не найден в %s. Используй edit_file со start_line/end_line по номерам строк ниже, "
                "либо скопируй точный текст БЕЗ номеров строк в find, либо перезапиши файл через write_file:\n%s"
                % (os.path.basename(target), hint_block[:1800])
            ),
        }

    def list_dir(self, path=None, limit=200, **kw):
        target = resolve_path(path, self.workspace)
        if not os.path.isdir(target):
            return {"ok": False, "error": "не папка: %s" % target}
        lim = max(1, int(limit or 200))
        rows = []
        for name in sorted(os.listdir(target))[:lim]:
            full = os.path.join(target, name)
            try:
                stat = os.stat(full)
                rows.append({"name": name, "dir": os.path.isdir(full), "bytes": stat.st_size,
                             "mtime": time.strftime("%Y-%m-%d %H:%M", time.localtime(stat.st_mtime))})
            except Exception:
                rows.append({"name": name, "dir": None, "bytes": None})
        return {"ok": True, "path": target, "entries": rows[:lim], "total": len(os.listdir(target))}

    def glob(self, pattern=None, path=None, limit=200, **kw):
        target = resolve_path(path, self.workspace)
        hits = []
        lim = max(1, int(limit or 200))
        for root, dirs, files in os.walk(target):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")]
            for name in files:
                if fnmatch.fnmatch(name, pattern or "*") or fnmatch.fnmatch(os.path.join(root, name).replace("\\", "/"), pattern or "*"):
                    hits.append(os.path.join(root, name))
                    if len(hits) >= lim:
                        return {"ok": True, "matches": hits, "capped": True}
        return {"ok": True, "matches": hits, "count": len(hits)}

    def grep(self, pattern=None, path=None, glob=None, ignore_case=True, context=0, limit=60, **kw):
        target = resolve_path(path, self.workspace)
        flags = re.I if ignore_case else 0
        try:
            rx = re.compile(pattern or "", flags)
        except re.error as exc:
            return {"ok": False, "error": "кривой regex: %s" % exc}
        files = []
        if os.path.isfile(target):
            files = [target]
        else:
            for root, dirs, fnames in os.walk(target):
                dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")]
                for name in fnames:
                    if not glob or any(fnmatch.fnmatch(name, g.strip()) for g in str(glob).split(",")):
                        files.append(os.path.join(root, name))
        hits = []
        lim = max(1, int(limit or 60))
        ctx = max(0, int(context or 0))
        for fpath in files:
            if len(hits) >= lim:
                break
            try:
                if os.path.getsize(fpath) > 3_000_000:
                    continue
                with open(fpath, "r", encoding="utf-8", errors="replace") as fh:
                    lines = fh.readlines()
            except Exception:
                continue
            per_file = 0
            for num, line in enumerate(lines):
                if not rx.search(line):
                    continue
                entry = {"file": fpath, "line": num + 1, "text": line.rstrip()[:300]}
                if ctx:
                    lo = max(0, num - ctx)
                    hi = min(len(lines), num + ctx + 1)
                    entry["around"] = "".join(lines[lo:hi])[:1200]
                hits.append(entry)
                per_file += 1
                if per_file >= 5 or len(hits) >= lim:
                    break
        return {"ok": True, "pattern": pattern, "scanned_files": len(files), "matches": hits}

    # ---------- git ----------
    GIT_ACTIONS = ("status", "diff", "log", "show", "add", "commit", "branch")

    @staticmethod
    def _git_bin():
        found = shutil.which("git")
        if found:
            return found
        for cand in (r"C:\Program Files\Git\cmd\git.exe", r"C:\Program Files (x86)\Git\cmd\git.exe"):
            if os.path.isfile(cand):
                return cand
        return None

    def _git_run(self, argv, cwd, timeout):
        exe = self._git_bin()
        if not exe:
            return {"ok": False, "error": "git не найден — поставь Git for Windows и добавь его в PATH"}
        env = child_env()
        # без TTY: никаких редакторов/пейджеров и висящих запросов учётных данных
        env.update({"GIT_TERMINAL_PROMPT": "0", "GIT_PAGER": "cat", "GIT_EDITOR": "true"})
        full = [exe, "-c", "core.quotepath=false", "-c", "color.ui=false", "-c", "core.pager=cat"] + argv
        try:
            code, raw_out, raw_err, timed_out = run_capture(full, timeout, cwd=cwd, flags=NO_WINDOW, env=env)
        except OSError as exc:
            return {"ok": False, "error": "git не запустился: %s" % exc}
        out = decode_bytes(raw_out)
        err = decode_bytes(raw_err)
        if timed_out:
            return {"ok": False, "error": "git таймаут %s с" % timeout, "stdout": truncate(out, 4000)[0]}
        return {"ok": code == 0, "exit": code, "stdout": truncate(out, 12000)[0], "stderr": truncate(err, 3000)[0]}

    @staticmethod
    def _git_friendly(res, root):
        if res.get("ok"):
            return res
        raw = ((res.get("stderr") or "") + " " + (res.get("stdout") or "") + " "
               + str(res.get("error") or "")).lower()
        if "not a git repository" in raw:
            res["error"] = "не git-репозиторий: %s" % root
            res["hint"] = "перейди в папку с .git или создай репозиторий через shell: git init"
        elif "nothing to commit" in raw:
            res["error"] = "нечего коммитить — индекс пуст"
            res["hint"] = "сначала git action=add (path=... или all=true), затем commit"
        elif "please tell me who you are" in raw or "unable to auto-detect email" in raw:
            res["error"] = "в git не настроены имя и почта автора"
            res["hint"] = 'настрой один раз: git config --global user.name "Имя"; git config --global user.email "mail@example.com"'
        elif not res.get("error"):
            res["error"] = (res.get("stderr") or res.get("stdout") or "git завершился с ошибкой")[:1500].strip()
        return res

    def git(self, action="status", cwd=None, path=None, message=None, all=False,
            staged=False, stat=False, rev=None, limit=15, name=None, timeout=30, **kw):
        """Локальные git-операции: осмотр (status/diff/log/show), индекс (add), коммит, ветки.
        Сеть (push/pull/fetch) сюда не входит: такие действия — только по явной просьбе через shell."""
        action = str(action or "status").lower().strip()
        if action not in self.GIT_ACTIONS:
            return {"ok": False, "error": "action: %s" % "|".join(self.GIT_ACTIONS)}
        root = resolve_path(cwd, self.workspace)
        if os.path.isfile(root):
            root = os.path.dirname(root)
        if not os.path.isdir(root):
            return {"ok": False, "error": "нет папки: %s" % root}
        rel = None
        if path:
            rel = os.path.relpath(resolve_path(path, self.workspace), root)
            if rel.startswith(".."):
                return {"ok": False, "error": "путь вне репозитория: %s" % path}
        timeout = max(5.0, min(float(timeout or 30), 120.0))

        if action == "status":
            res = self._git_run(["status", "--short", "--branch"], root, timeout)
            if res.get("ok"):
                lines = (res.get("stdout") or "").splitlines()
                head = lines[0][3:] if lines and lines[0].startswith("## ") else ""
                if head.startswith("No commits yet on "):
                    branch = head[len("No commits yet on "):].strip()
                else:
                    branch = head.split("...")[0].split(" ")[0] if head else ""
                res["branch"] = branch
                res["clean"] = not any(l.strip() and not l.startswith("## ") for l in lines)
                top = self._git_run(["rev-parse", "--show-toplevel"], root, timeout)
                if top.get("ok"):
                    res["repo"] = (top.get("stdout") or "").strip()
        elif action == "diff":
            argv = ["diff"]
            if staged:
                argv.append("--cached")
            if stat:
                argv.append("--stat")
            if rev:
                argv.append(str(rev))
            if rel:
                argv += ["--", rel]
            res = self._git_run(argv, root, timeout)
        elif action == "log":
            argv = ["log", "--oneline", "--decorate", "-n", str(max(1, min(int(limit or 15), 200)))]
            if rev:
                argv.append(str(rev))
            if rel:
                argv += ["--", rel]
            res = self._git_run(argv, root, timeout)
            if res.get("ok"):
                res["commits"] = len([l for l in (res.get("stdout") or "").splitlines() if l.strip()])
        elif action == "show":
            argv = ["show", "--stat", "--decorate", str(rev or "HEAD")]
            if rel:
                argv += ["--", rel]
            res = self._git_run(argv, root, timeout)
        elif action == "add":
            if all:
                # git add -A из подпапки цепляет весь репозиторий: разрешаем только из его корня
                top = self._git_run(["rev-parse", "--show-toplevel"], root, timeout)
                top_path = (top.get("stdout") or "").strip()
                same = False
                if top_path:
                    try:
                        same = os.path.samefile(top_path, root)
                    except OSError:
                        same = (os.path.normcase(os.path.normpath(top_path))
                                == os.path.normcase(os.path.normpath(root)))
                if top_path and not same:
                    return {"ok": False,
                            "error": "all=true только из корня репозитория: %s" % top_path,
                            "hint": "укажи path=... или cwd=<корень репозитория>"}
                argv = ["add", "-A"]
            elif rel:
                argv = ["add", "--", rel]
            else:
                return {"ok": False, "error": "укажи path или all=true"}
            res = self._git_run(argv, root, timeout)
            if res.get("ok"):
                names = self._git_run(["diff", "--cached", "--name-only"], root, timeout)
                staged_list = [l for l in (names.get("stdout") or "").splitlines() if l.strip()]
                res["staged"] = staged_list[:50]
                res["staged_count"] = len(staged_list)
        elif action == "commit":
            if not (message or "").strip():
                return {"ok": False, "error": "нужен message"}
            res = self._git_run(["commit", "-m", str(message)], root, timeout)
            if res.get("ok"):
                head = self._git_run(["show", "-s", "--oneline", "HEAD"], root, timeout)
                res["commit"] = (head.get("stdout") or "").strip()
        else:  # branch
            if name:
                name = str(name).strip()
                exists = self._git_run(["rev-parse", "--verify", "--quiet", "refs/heads/%s" % name], root, timeout)
                if exists.get("exit") == 0:
                    res = self._git_run(["switch", name], root, timeout)
                else:
                    res = self._git_run(["switch", "-c", name], root, timeout)
            else:
                res = self._git_run(["branch", "--list", "--no-color"], root, timeout)
        res = self._git_friendly(res, root)
        res["root"] = root
        return res

    # ---------- interpreter ----------
    def python(self, code=None, timeout=30, **kw):
        if not code:
            return {"ok": False, "error": "пустой код"}
        return self.repl.run(code, timeout=float(timeout))

    # ---------- web ----------
    def web_search(self, query=None, count=8, engine=None, **kw):
        """Ищет сразу по нескольким источникам: поисковики (DuckDuckGo, Bing, свой SearXNG
        если включён в настройках) и базы (Wikipedia, StackOverflow, GitHub, arXiv, npm,
        PyPI, Hacker News)."""
        try:
            searxng_url = None
            if self.cfg.get("search_searxng"):
                searxng_url = (self.cfg.get("search_searxng_url") or "").strip() or "http://127.0.0.1:8080"
            res = search_mod.search(query or "", count=int(count or 8),
                                    engine=engine or self.cfg.get("search_engine", "auto"),
                                    searxng_url=searxng_url,
                                    obscura_cfg=self.cfg)
            if not res["results"]:
                res["note"] = ("пусто; попробуй другой запрос, другой engine или web_fetch по прямому URL. "
                               "Ошибки источников: %s" % (res.get("errors") or "нет"))
            return {"ok": True, **res}
        except Exception as exc:
            return {"ok": False, "error": "поиск не удался: %s (%s). getaddrinfo сломан, но обход через IP должен работать" % (type(exc).__name__, exc)}

    def web_fetch(self, url=None, limit=12000, **kw):
        try:
            return {"ok": True, **netio.web_fetch(url or "", limit=int(limit))}
        except Exception as exc:
            return {"ok": False, "error": "загрузка не удалась: %s (%s)" % (type(exc).__name__, exc)}

    def download(self, url=None, path=None, **kw):
        try:
            res = netio.request("GET", url or "", timeout=120.0, max_bytes=200_000_000)
            if res["status"] >= 400:
                return {"ok": False, "error": "HTTP %s" % res["status"]}
            name = os.path.basename((url or "").split("?")[0]) or "download.bin"
            target = resolve_path(path or os.path.join(self.workspace, name), self.workspace)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "wb") as fh:
                fh.write(res["body"])
            return {"ok": True, "path": target, "bytes": os.path.getsize(target), "status": res["status"]}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def browser(self, action="tabs", url=None, selector=None, value=None, tab_id=None, engine=None, **kw):
        engine = str(engine or kw.get("engine") or "auto").lower()
        if engine == "obscura":
            return self._obscura_browser(action=action, url=url, selector=selector, value=value, **kw)
        if engine == "camoufox":
            return self._camoufox_browser(action=action, url=url, selector=selector, value=value, **kw)

        cdp = self.cfg.get("chrome_cdp")
        try:
            if action == "tabs":
                return {"ok": True, "tabs": browser.tabs(cdp)}
            if action == "open":
                import requests
                requests.get(cdp.rstrip("/") + "/json/new?" + url, timeout=6)
                return {"ok": True, "opened": url}
            if action == "read":
                page = browser.read_page(url=url, tab_id=tab_id, cdp=cdp)
                page["text"] = truncate(page.get("text", ""), MAX_OUT)[0]
                return {"ok": True, **page}
            if action == "click":
                return {"ok": True, "result": browser.click(selector, tab_id=tab_id, cdp=cdp)}
            if action == "fill":
                return {"ok": True, "result": browser.fill(selector, value or "", tab_id=tab_id, cdp=cdp)}
        except Exception as exc:
            message = str(exc)
            if "9222" in (cdp or "") or "Connection refused" in message or "NewConnectionError" in message or "Failed to establish" in message:
                # Try fallback to Obscura Rust stealth browser first, then Camoufox
                try:
                    from . import obscura_browser
                    if obscura_browser.status(self.cfg).get("available"):
                        res = self._obscura_browser(action=action, url=url, selector=selector, value=value, **kw)
                        if res.get("ok"):
                            res["note"] = "Chrome CDP порт закрыт, действие выполнено через Obscura stealth"
                            return res
                except Exception:
                    pass
                try:
                    res = self._camoufox_browser(action=action, url=url, selector=selector, value=value, **kw)
                    if res.get("ok"):
                        res["note"] = "Chrome CDP порт закрыт, действие выполнено через stealth Camoufox"
                        return res
                except Exception:
                    pass
                return {"ok": False, "error": (
                    "Chrome недоступен: не запущен браузер с отладочным портом %s (или порт закрыт). "
                    "Перезагружать компьютер и сбрасывать сеть НЕЛЬЗЯ — это уронит машину пользователя. "
                    "Дальше: возьми ту же страницу через web_fetch (обычный HTTP), или web_search по её "
                    "теме, или попроси пользователя открыть Chrome с ключом --remote-debugging-port=%s."
                    % ((cdp or "").rsplit(":", 1)[-1], (cdp or "").rsplit(":", 1)[-1]))}
            return {"ok": False, "error": "Chrome/CDP: %s" % message}
        return {"ok": False, "error": "неизвестное действие %s" % action}

    def _camoufox_browser(self, action="read", url=None, selector=None, value=None, **kw):
        from . import camoufox_browser
        session = camoufox_browser.get_session()
        if action == "open":
            return session.open(url or "", cfg=self.cfg)
        if action == "read":
            if url:
                session.open(url, cfg=self.cfg)
            res = session.read(cfg=self.cfg)
            res["text"] = truncate(res.get("text", ""), MAX_OUT)[0]
            return res
        if action == "click":
            return session.click(selector or "", cfg=self.cfg)
        if action == "fill":
            return session.fill(selector or "", value or "", cfg=self.cfg)
        if action == "screenshot":
            return session.screenshot(path=kw.get("path"), full_page=kw.get("full_page", False), cfg=self.cfg)
        if action == "scroll":
            return session.scroll(direction=kw.get("direction", "down"), amount=kw.get("amount", 600), cfg=self.cfg)
        if action == "evaluate":
            return session.evaluate(kw.get("expression") or value or "", cfg=self.cfg)
        if action == "tabs":
            return session.tabs(cfg=self.cfg)
        return {"ok": False, "error": f"Camoufox: неизвестное действие {action}"}

    def _obscura_browser(self, action="read", url=None, selector=None, value=None, **kw):
        from . import obscura_browser
        session = obscura_browser.get_session()
        if action == "open":
            return session.open(url or "", cfg=self.cfg)
        if action == "read":
            if url:
                session.open(url, cfg=self.cfg)
            res = session.read(cfg=self.cfg)
            res["text"] = truncate(res.get("text", ""), MAX_OUT)[0]
            return res
        if action == "click":
            return session.click(selector or "", cfg=self.cfg)
        if action == "fill":
            return session.fill(selector or "", value or "", cfg=self.cfg)
        if action == "screenshot":
            return session.screenshot(path=kw.get("path"), full_page=kw.get("full_page", False), cfg=self.cfg)
        if action == "scroll":
            return session.scroll(amount=kw.get("amount", 600), cfg=self.cfg)
        if action == "evaluate":
            return session.evaluate(kw.get("expression") or value or "", cfg=self.cfg)
        if action == "tabs":
            cdp = session.ensure_started(self.cfg)
            return {"ok": True, "engine": "obscura", "tabs": browser.tabs(cdp)}
        return {"ok": False, "error": f"Obscura: неизвестное действие {action}"}

    # ---------- desktop ----------
    def screenshot(self, region="screen", title=None, hwnd=None, x=None, y=None, w=None, h=None,
                   delay=0, focus=True, **kw):
        """Снимок: screen — весь виртуальный экран, window — окно по title/hwnd,
        active — переднее окно, rect — область x,y,w,h. delay — пауза перед снимком."""
        if delay:
            time.sleep(max(0.0, min(float(delay), 10.0)))
        region = str(region or "screen").lower()
        rect = None
        if region in ("window", "active"):
            if os.name != "nt":
                return {"ok": False, "error": "снимок окна доступен только на Windows"}
            u = _user32()
            handle = u.GetForegroundWindow() if region == "active" else (int(hwnd) if hwnd else None)
            if handle is None and title:
                for item in _win(self, "list").get("windows", []):
                    if str(title).lower() in item["title"].lower():
                        handle = item["hwnd"]
                        break
            if not handle:
                return {"ok": False, "error": "окно не найдено — дай title или hwnd из windows(action='list')"}
            if focus:
                u.ShowWindow(handle, 9)
                u.SetForegroundWindow(handle)
                time.sleep(0.5)
            r = RECT()
            try:
                # DWM-границы без невидимой рамки изменения размера (Win10+)
                fr = RECT()
                if ctypes.windll.dwmapi.DwmGetWindowAttribute(handle, 9, ctypes.byref(fr), ctypes.sizeof(fr)) == 0:
                    r = fr
            except Exception:
                pass
            if not r.right and not u.GetWindowRect(handle, ctypes.byref(r)):
                return {"ok": False, "error": "не удалось получить границы окна"}
            if r.left <= -30000 or r.top <= -30000:
                return {"ok": False, "error": "окно свёрнуто — разверни его (windows action='focus') и повтори"}
            rect = (int(r.left), int(r.top), int(r.right - r.left), int(r.bottom - r.top))
            if rect[2] <= 0 or rect[3] <= 0:
                return {"ok": False, "error": "нулевой размер окна"}
        elif region == "rect":
            if None in (x, y, w, h):
                return {"ok": False, "error": "для region='rect' нужны x, y, w, h"}
            rect = (int(x), int(y), int(w), int(h))
            if rect[2] <= 0 or rect[3] <= 0:
                return {"ok": False, "error": "w и h должны быть положительными"}
        elif region != "screen":
            return {"ok": False, "error": "region: screen|window|active|rect, не %s" % region}
        path = os.path.join(self.shot_dir, "%s_%s.png" % (time.strftime("%Y%m%d_%H%M%S"), uuid.uuid4().hex[:4]))
        if rect:
            rx, ry, rw, rh = rect
            code = (
                "Add-Type -AssemblyName System.Drawing;"
                "$bmp=New-Object System.Drawing.Bitmap(%d,%d);"
                "$g=[System.Drawing.Graphics]::FromImage($bmp);"
                "$g.CopyFromScreen(%d,%d,0,0,$bmp.Size);"
                "$bmp.Save('%s',[System.Drawing.Imaging.ImageFormat]::Png);"
                "Write-Output ('%dx%d')" % (rw, rh, rx, ry, path.replace("'", ""), rw, rh)
            )
        else:
            code = (
                "Add-Type -AssemblyName System.Drawing,System.Windows.Forms;"
                "$b=[System.Windows.Forms.SystemInformation]::VirtualScreen;"
                "$bmp=New-Object System.Drawing.Bitmap($b.Width,$b.Height);"
                "$g=[System.Drawing.Graphics]::FromImage($bmp);"
                "$g.CopyFromScreen($b.X,$b.Y,0,0,$bmp.Size);"
                "$bmp.Save('%s',[System.Drawing.Imaging.ImageFormat]::Png);"
                "Write-Output ('{0}x{1}' -f $b.Width, $b.Height)" % (path.replace("'", ""),)
            )
        res = self.shell(cmd=code, timeout=45)
        if not res.get("ok"):
            return {"ok": False, "error": res.get("stderr") or res.get("error")}
        return {"ok": True, "path": path, "size": res.get("stdout", "").strip(), "region": region, "rect": rect,
                "note": "скриншот сохранён; vision-модель получает его автоматически, текстовой опиши словами, что проверять"}

    def windows(self, action="list", title=None, hwnd=None, combo=None, text=None, x=None, y=None, **kw):
        return _win(self, action=action, title=title, hwnd=hwnd, combo=combo, text=text, x=x, y=y)

    def game_control(self, action="act", window=None, actions=None, key=None, combo=None,
                     button="left", x=None, y=None, x2=None, y2=None, dx=None, dy=None,
                     duration=0.08, relative=False, screenshot=False, amount=120, **kw):
        return _game_control(self, action=action, window=window, actions=actions, key=key,
                             combo=combo, button=button, x=x, y=y, x2=x2, y2=y2, dx=dx, dy=dy,
                             duration=duration, relative=relative, screenshot=screenshot,
                             amount=amount, **kw)

    def clipboard(self, action="get", text=None, **kw):
        if action == "set":
            if text is None:
                return {"ok": False, "error": "нужен text"}
            esc = str(text).replace("'", "''")
            return self.shell(cmd="Set-Clipboard -Value '%s'" % esc, timeout=20)
        res = self.shell(cmd="Get-Clipboard | Out-String", timeout=20)
        return {"ok": res.get("ok"), "text": truncate(res.get("stdout", ""), MAX_OUT)[0]}

    def sysinfo(self, action="overview", **kw):
        try:
            import psutil
        except ImportError:
            return {"ok": False, "error": "psutil не установлен"}
        if action == "processes":
            rows = []
            for p in psutil.process_iter(["pid", "name", "memory_percent", "cpu_percent"]):
                try:
                    rows.append({"pid": p.info["pid"], "name": p.info["name"],
                                 "mem": round(p.info["memory_percent"] or 0, 1), "cpu": round(p.info["cpu_percent"] or 0, 1)})
                except Exception:
                    continue
            rows.sort(key=lambda r: (r["mem"] or 0), reverse=True)
            return {"ok": True, "count": len(rows), "top_by_memory": rows[:25]}
        if action == "ports":
            listeners = {}
            for c in psutil.net_connections(kind="inet"):
                if c.laddr and c.status == "LISTEN":
                    listeners["%s:%d" % (c.laddr.ip, c.laddr.port)] = c.pid
            return {"ok": True, "listeners": [{"addr": k, "pid": v} for k, v in sorted(listeners.items())]}
        if action == "disks":
            return {"ok": True, "disks": [{"mount": part.mountpoint,
                                           "used_pct": psutil.disk_usage(part.mountpoint).percent}
                                          for part in psutil.disk_partitions()]}
        if action == "env":
            return {"ok": True, "computer": os.environ.get("COMPUTERNAME"), "user": os.environ.get("USERNAME"),
                    "python": sys.version.split()[0], "path_sep": os.sep}
        if action == "gpu":
            res = self.shell(cmd="nvidia-smi --query-gpu=name,temperature.gpu,utilization.gpu,memory.used,memory.total --format=csv,noheader", timeout=15)
            try:
                from . import thermal
                th = thermal.get_thermal_status(self.cfg)
            except Exception:
                th = None
            return {"ok": res.get("ok"), "nvidia_smi": res.get("stdout") or res.get("stderr"), "thermal": th}
        vm = psutil.virtual_memory()
        return {"ok": True, "cpu_pct": psutil.cpu_percent(), "cores": psutil.cpu_count(),
                "ram_used_pct": vm.percent, "ram_total_gb": round(vm.total / 1073741824, 1),
                "ram_free_gb": round(vm.available / 1073741824, 1),
                "uptime_min": round((time.time() - psutil.boot_time()) / 60)}

    def kill_process(self, pid=None, name=None, **kw):
        try:
            import psutil
        except ImportError:
            return {"ok": False, "error": "нет psutil"}
        killed = []
        if pid:
            try:
                psutil.Process(int(pid)).terminate()
                killed.append(int(pid))
            except Exception as exc:
                return {"ok": False, "error": str(exc)}
        elif name:
            for proc in psutil.process_iter(["pid", "name"]):
                try:
                    if (proc.info["name"] or "").lower() == name.lower():
                        proc.terminate()
                        killed.append(proc.info["pid"])
                except Exception:
                    continue
            if not killed:
                return {"ok": False, "error": "процесс %s не найден" % name}
        else:
            return {"ok": False, "error": "нужен pid или name"}
        return {"ok": True, "terminated": killed}

    def lmstudio(self, action="status", model=None, **kw):
        prov = self.cfg["providers"][self.cfg["provider"]]
        lms = prov.get("lms_cli")
        from . import llm as llm_mod
        if action in ("status", "models"):
            try:
                client = llm_mod.LLM(self.cfg)
                return {"ok": True, "base": client.base, "models": client.models(), "alive": client.alive()}
            except Exception as exc:
                return {"ok": False, "error": str(exc)}
        if not lms or not os.path.exists(lms):
            return {"ok": False, "error": "lms.exe не найден по %s" % lms}
        cmd = {
            "start": '"%s" server start' % lms,
            "stop": '"%s" server stop' % lms,
            "load": '"%s" load "%s"' % (lms, model or ""),
            "unload": '"%s" unload --all' % lms,
            "ps": '"%s" ps' % lms,
        }.get(action)
        if not cmd:
            return {"ok": False, "error": "действие %s неизвестно" % action}
        return self.shell(cmd=cmd, timeout=120, mode="raw")

    def remember(self, text=None, **kw):
        if not self.cfg.get("memory_enabled", False):
            return {"ok": False, "error": "долговременная память выключена в настройках"}
        from . import memory as mem_mod
        res = mem_mod.add_fact(text)
        try:
            notes = os.path.join(DATA_DIR, "notes.md")
            with open(notes, "a", encoding="utf-8") as fh:
                fh.write("\n- %s — %s" % (time.strftime("%Y-%m-%d %H:%M"), (text or "").strip()))
        except Exception:
            pass
        return res

    def recall(self, query=None, **kw):
        if not self.cfg.get("memory_enabled", False):
            return {"ok": False, "error": "долговременная память выключена в настройках"}
        from . import memory as mem_mod
        facts = mem_mod.search_facts(query)
        return {"ok": True, "facts": facts, "count": len(facts)}

    def generate_image(self, prompt, negative_prompt="", width=512, height=512, steps=20, seed=None, **kw):
        from . import comfyui
        return comfyui.generate_image(self.cfg, prompt=prompt, negative_prompt=negative_prompt,
                                      width=width, height=height, steps=steps, seed=seed)

    def cluster_run(self, action="status", kind="compute_bench", items=None, prompt=None, node_url=None, chunks=12, **kw):
        from . import cluster
        act = str(action or "status").strip().lower()
        if act == "status":
            return cluster.status(self.cfg)
        if act == "bench":
            return cluster.run_cluster_benchmark(chunks=chunks or 12)
        if act == "map":
            return cluster.map_tasks(kind or "compute_bench", items or [])
        if act == "llm":
            if not prompt:
                return {"ok": False, "error": "нужен prompt для LAN LLM"}
            return cluster.query_remote_llm(prompt, node_url=node_url)
        if act == "rpc_start":
            return cluster.start_rpc_server(port=int(kw.get("port") or 50052))
        if act == "rpc_stop":
            return cluster.stop_rpc_server()
        return {"ok": False, "error": "неизвестное действие: %s (status|map|bench|llm|rpc_start|rpc_stop)" % act}

    def rag_search(self, query=None, top_k=5, **kw):
        from . import rag as rag_mod
        return rag_mod.search(query, top_k=top_k, cfg=self.cfg)

    def rag_index(self, path=None, **kw):
        from . import rag as rag_mod
        return rag_mod.index_path(path, cfg=self.cfg)

    def unsloth_train(self, action="status", **kw):
        from . import unsloth_trainer as ut
        act = str(action or "status").strip().lower()
        if act == "env":
            return ut.env_status(force=True)
        if act == "datasets":
            return ut.list_datasets()
        if act == "status":
            return ut.job_status()
        if act == "stop":
            return ut.stop_job()
        if act == "install":
            return ut.install_unsloth_env()
        if act == "script":
            return {"ok": True, "script": ut.generate_unsloth_script(kw)}
        if act == "autotune":
            return ut.autotune_for_gpu(kw.get("model", "unsloth/Qwen3-4B-bnb-4bit"), kw.get("method", "sft"))
        if act == "synthesize":
            return ut.generate_synthetic_dataset(kw.get("topic", ""), kw.get("count", 10), kw.get("name", "synthetic_sft.jsonl"), cfg=self.cfg)
        if act == "eval":
            return ut.eval_adapter(kw.get("adapter_dir", ""), kw.get("prompt", ""))
        if act == "layers":
            return ut.inspect_model_layers(kw.get("model", ""))
        if act == "quantize":
            return ut.quantize_gguf_standalone(kw.get("input_gguf", ""), output_gguf=kw.get("output_gguf", ""), quant_type=kw.get("quant_type", "Q4_K_M"))
        if act == "hf_search":
            return ut.search_hf_models(kw.get("query", ""))
        if act == "start":
            return ut.start_training(kw)
        return {"ok": False, "error": "неизвестное действие: %s (env|datasets|script|start|status|stop|install|layers|quantize|hf_search)" % act}

    def dataset_from_sessions(self, name="sessions_sft.jsonl", max_sessions=100, **kw):
        from . import unsloth_trainer as ut
        return ut.export_sessions_to_dataset(dataset_name=name, max_sessions=int(max_sessions or 100))

    def call(self, name, args):
        name, args = normalize_tool_call(name, args)
        if name == "jobs":
            try:
                return self.jobs_tool(**(args or {}))
            except Exception as exc:
                return {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}
        fn = getattr(self, name, None)
        if fn is None or name.startswith("_") or name in ("call", "cfg", "jobs"):
            if str(name).startswith("mcp__"):
                from . import mcp_client
                mcp_res = mcp_client.call_tool(name, args)
                if mcp_res is not None:
                    return mcp_res
            from . import plugins
            external = plugins.call(name, self.cfg, args)
            if external is not None:
                return external
            return {"ok": False, "error": "нет такого инструмента: %s" % name}
        try:
            return fn(**(args or {}))
        except TypeError as exc:
            return {"ok": False, "error": "кривые аргументы: %s" % exc}
        except Exception as exc:
            return {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}


def psutil_alive(pid):
    try:
        import psutil
        return psutil.pid_exists(int(pid))
    except Exception:
        return None


# ---------------- Windows desktop primitives (ctypes, no PowerShell startup) ----------------
class RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


class INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", ctypes.c_byte * 32), ("ki", ctypes.c_byte * 24)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", ctypes.c_uint), ("ii", INPUT_UNION)]


VK = {"enter": 0x0D, "return": 0x0D, "tab": 0x09, "esc": 0x1B, "escape": 0x1B, "space": 0x20,
      "backspace": 0x08, "delete": 0x2E, "del": 0x2E, "up": 0x26, "down": 0x28, "left": 0x25,
      "right": 0x27, "home": 0x24, "end": 0x23, "pgup": 0x21, "pgdn": 0x22, "win": 0x5B,
      "ctrl": 0x11, "control": 0x11, "alt": 0x12, "shift": 0x10, "f1": 0x70, "f2": 0x71, "f3": 0x72,
      "f4": 0x73, "f5": 0x74, "f6": 0x75, "f7": 0x76, "f8": 0x77, "f9": 0x78, "f10": 0x79}

# Клавиши, которые игровой режим держит нажатыми между вызовами (hold).
_HELD_KEYS = set()


def _user32():
    return ctypes.windll.user32


def _win(toolkit, action="list", title=None, hwnd=None, combo=None, text=None, x=None, y=None):
    if os.name != "nt":
        return {"ok": False, "error": "оконные действия доступны только на Windows"}
    u = _user32()
    if action == "list":
        found = []
        EnumProc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def cb(hwnd, _param):
            if not u.IsWindowVisible(hwnd):
                return True
            length = u.GetWindowTextLengthW(hwnd)
            if not length:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            u.GetWindowTextW(hwnd, buf, length + 1)
            proc_id = ctypes.c_uint()
            u.GetWindowThreadProcessId(hwnd, ctypes.byref(proc_id))
            name = ""
            try:
                import psutil
                name = psutil.Process(proc_id.value).name()
            except Exception:
                pass
            found.append({"hwnd": hwnd, "title": buf.value, "pid": proc_id.value, "process": name})
            return True

        u.EnumWindows(EnumProc(cb), 0)
        return {"ok": True, "windows": found[:60], "count": len(found)}
    if action == "focus":
        handle = int(hwnd) if hwnd else None
        if handle is None and title:
            for item in _win(toolkit, "list")["windows"]:
                if title.lower() in item["title"].lower():
                    handle = item["hwnd"]
                    break
        if not handle:
            return {"ok": False, "error": "окно не найдено — дай title или hwnd из windows(action='list')"}
        u.ShowWindow(handle, 9)
        u.SetForegroundWindow(handle)
        return {"ok": True, "hwnd": handle}
    if action == "keys":
        if not combo:
            return {"ok": False, "error": "нужен combo, например ctrl+s или enter"}
        parts = [p.strip().lower() for p in str(combo).split("+")]
        codes = [VK.get(p, ord(p.upper())) for p in parts]
        mods, key = codes[:-1], codes[-1]
        for code in mods:
            u.keybd_event(ctypes.c_ubyte(code), 0, 0, 0)
        u.keybd_event(ctypes.c_ubyte(key), 0, 0, 0)
        u.keybd_event(ctypes.c_ubyte(key), 0, 2, 0)
        for code in reversed(mods):
            u.keybd_event(ctypes.c_ubyte(code), 0, 2, 0)
        return {"ok": True, "pressed": combo}
    if action == "type":
        if text is None:
            return {"ok": False, "error": "нужен text"}
        esc = str(text).replace("'", "''")
        res = toolkit.shell(cmd="Set-Clipboard -Value '%s'" % esc, timeout=20)
        if not res.get("ok"):
            return res
        u.keybd_event(0x11, 0, 0, 0)
        u.keybd_event(0x56, 0, 0, 0)
        u.keybd_event(0x56, 0, 2, 0)
        u.keybd_event(0x11, 0, 2, 0)
        return {"ok": True, "typed_len": len(str(text)), "note": "ввод через буфер обмена + Ctrl+V; буфер перезаписан"}
    if action in ("click", "move"):
        if x is None or y is None:
            return {"ok": False, "error": "нужны координаты x,y"}
        u.SetCursorPos(int(x), int(y))
        if action == "click":
            u.mouse_event(0x0002, 0, 0, 0, 0)
            time.sleep(0.04)
            u.mouse_event(0x0004, 0, 0, 0, 0)
        return {"ok": True, "at": [int(x), int(y)]}
    return {"ok": False, "error": "действие %s неизвестно" % action}


def _game_control(toolkit, action="act", window=None, actions=None, key=None, combo=None,
                  button="left", x=None, y=None, x2=None, y2=None, dx=None, dy=None, duration=0.08,
                  relative=False, screenshot=False, amount=120, **kw):
    """Игровой контроллер: аппаратные скан-коды клавиш (DirectInput/DirectX),
    клики, относительный поворот камеры (dx, dy для 3D/FPS), действия и захват кадра."""
    if os.name != "nt":
        return {"ok": False, "error": "game_control доступен только на Windows"}
    u = _user32()

    target_hwnd = None
    win_rect = None
    if window:
        w_low = str(window).lower()
        for item in _win(toolkit, "list").get("windows", []):
            if (w_low in item["title"].lower() or
                w_low in (item.get("process") or "").lower() or
                str(item.get("hwnd")) == w_low):
                target_hwnd = item["hwnd"]
                break
        if not target_hwnd:
            return {"ok": False, "executed": [],
                    "error": "окно не найдено: %s — проверь windows(action='list')" % window}
        u.ShowWindow(target_hwnd, 9)
        u.SetForegroundWindow(target_hwnd)
        time.sleep(0.08)
        r = RECT()
        if u.GetWindowRect(target_hwnd, ctypes.byref(r)):
            win_rect = (int(r.left), int(r.top), int(r.right - r.left), int(r.bottom - r.top))

    EXTENDED_VK = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E}

    def _failsafe_triggered():
        if not toolkit.cfg.get("game_failsafe", True):
            return False
        # 0x1B = Escape, 0x13 = Pause
        if (u.GetAsyncKeyState(0x1B) & 0x8000) or (u.GetAsyncKeyState(0x13) & 0x8000):
            for code in set(VK.values()) | _HELD_KEYS | {0x57, 0x41, 0x53, 0x44, 0x20}:
                sc = u.MapVirtualKeyW(code, 0)
                u.keybd_event(ctypes.c_ubyte(code), ctypes.c_ubyte(sc), 2, 0)
            _HELD_KEYS.clear()
            u.mouse_event(0x0004, 0, 0, 0, 0)
            u.mouse_event(0x0010, 0, 0, 0, 0)
            u.mouse_event(0x0040, 0, 0, 0, 0)
            return True
        return False

    def _num(value, default=0.0):
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    def _get_vk(k):
        if not k:
            return None
        k = str(k).strip().lower()
        if k in VK:
            return VK[k]
        if len(k) == 1:
            return ord(k.upper())
        return None

    def _key_event(code, is_up=False):
        sc = u.MapVirtualKeyW(code, 0)
        flags = (0x0002 if is_up else 0x0000) | (0x0001 if code in EXTENDED_VK else 0x0000)
        u.keybd_event(ctypes.c_ubyte(code), ctypes.c_ubyte(sc), flags, 0)
        if is_up:
            _HELD_KEYS.discard(code)
        else:
            _HELD_KEYS.add(code)

    def _coords(mx, my):
        if mx is None or my is None:
            return None, None
        gx, gy = int(_num(mx)), int(_num(my))
        if relative and win_rect:
            gx += win_rect[0]
            gy += win_rect[1]
        return gx, gy

    def _step(act_type, params):
        act = (act_type or params.get("action") or "press").lower()
        k = params.get("key") or key
        cmb = params.get("combo") or combo
        btn = (params.get("button") or button or "left").lower()
        dur = _num(params.get("duration") if params.get("duration") is not None else duration, 0.08)
        dur = dur if dur > 0 else 0.08
        px, py = _coords(params.get("x") if params.get("x") is not None else x,
                         params.get("y") if params.get("y") is not None else y)
        px2, py2 = _coords(params.get("x2") if params.get("x2") is not None else x2,
                           params.get("y2") if params.get("y2") is not None else y2)

        # 3D/FPS camera rotation / relative mouse movement
        if act in ("look", "turn", "mouse_rel") or (params.get("dx") is not None or params.get("dy") is not None):
            rdx = int(_num(params.get("dx") if params.get("dx") is not None else dx))
            rdy = int(_num(params.get("dy") if params.get("dy") is not None else dy))
            u.mouse_event(0x0001, rdx, rdy, 0, 0)  # MOUSEEVENTF_MOVE (relative delta)
            return {"action": "look", "dx": rdx, "dy": rdy, "ok": True}

        if act == "focus":
            if target_hwnd:
                u.ShowWindow(target_hwnd, 9)
                u.SetForegroundWindow(target_hwnd)
                time.sleep(0.08)
                return {"action": "focus", "ok": True, "hwnd": target_hwnd}
            w = params.get("window") or window
            if w:
                w_find = str(w).lower()
                for item in _win(toolkit, "list").get("windows", []):
                    if (w_find in item["title"].lower() or
                        w_find in (item.get("process") or "").lower() or
                        str(item.get("hwnd")) == w_find):
                        u.ShowWindow(item["hwnd"], 9)
                        u.SetForegroundWindow(item["hwnd"])
                        time.sleep(0.08)
                        return {"action": "focus", "ok": True, "hwnd": item["hwnd"]}
                return {"action": "focus", "ok": False, "error": "окно не найдено: %s" % w}
            return {"action": "focus", "ok": False, "error": "нужно имя окна"}

        if act in ("press", "key"):
            code = _get_vk(k)
            if not code:
                return {"action": act, "ok": False, "error": "неизвестная клавиша: %s" % k}
            _key_event(code, is_up=False)
            time.sleep(max(0.02, min(dur, 10.0)))
            _key_event(code, is_up=True)
            return {"action": "press", "key": k, "duration": dur, "ok": True}

        if act in ("hold", "key_down"):
            code = _get_vk(k)
            if not code:
                return {"action": act, "ok": False, "error": "неизвестная клавиша: %s" % k}
            _key_event(code, is_up=False)
            return {"action": "key_down", "key": k, "ok": True}

        if act in ("release", "key_up"):
            code = _get_vk(k)
            if not code:
                return {"action": act, "ok": False, "error": "неизвестная клавиша: %s" % k}
            _key_event(code, is_up=True)
            return {"action": "key_up", "key": k, "ok": True}

        if act == "combo":
            if not cmb:
                return {"action": act, "ok": False, "error": "нужен combo (например shift+w)"}
            parts = [p.strip().lower() for p in str(cmb).split("+")]
            codes = [_get_vk(p) for p in parts if _get_vk(p)]
            for c in codes:
                _key_event(c, is_up=False)
                time.sleep(0.02)
            time.sleep(max(0.03, min(dur, 5.0)))
            for c in reversed(codes):
                _key_event(c, is_up=True)
            return {"action": "combo", "combo": cmb, "ok": True}

        if act in ("move", "mouse_move"):
            if px is not None and py is not None:
                u.SetCursorPos(px, py)
            return {"action": "move", "x": px, "y": py, "ok": True}

        if act in ("click", "mouse_click"):
            if px is not None and py is not None:
                u.SetCursorPos(px, py)
                time.sleep(0.02)
            down_flag = 0x0008 if btn == "right" else (0x0020 if btn == "middle" else 0x0002)
            up_flag = 0x0010 if btn == "right" else (0x0040 if btn == "middle" else 0x0004)
            u.mouse_event(down_flag, 0, 0, 0, 0)
            time.sleep(max(0.03, min(dur, 5.0)))
            u.mouse_event(up_flag, 0, 0, 0, 0)
            return {"action": "click", "button": btn, "x": px, "y": py, "ok": True}

        if act in ("double_click", "dblclick"):
            if px is not None and py is not None:
                u.SetCursorPos(px, py)
                time.sleep(0.02)
            down_flag = 0x0008 if btn == "right" else 0x0002
            up_flag = 0x0010 if btn == "right" else 0x0004
            u.mouse_event(down_flag, 0, 0, 0, 0)
            u.mouse_event(up_flag, 0, 0, 0, 0)
            time.sleep(0.05)
            u.mouse_event(down_flag, 0, 0, 0, 0)
            u.mouse_event(up_flag, 0, 0, 0, 0)
            return {"action": "double_click", "button": btn, "x": px, "y": py, "ok": True}

        if act in ("down", "mouse_down"):
            down_flag = 0x0008 if btn == "right" else (0x0020 if btn == "middle" else 0x0002)
            u.mouse_event(down_flag, 0, 0, 0, 0)
            return {"action": "mouse_down", "button": btn, "ok": True}

        if act in ("up", "mouse_up"):
            up_flag = 0x0010 if btn == "right" else (0x0040 if btn == "middle" else 0x0004)
            u.mouse_event(up_flag, 0, 0, 0, 0)
            return {"action": "mouse_up", "button": btn, "ok": True}

        if act == "drag":
            if None in (px, py, px2, py2):
                return {"action": "drag", "ok": False, "error": "нужны x, y, x2, y2"}
            u.SetCursorPos(px, py)
            time.sleep(0.03)
            u.mouse_event(0x0002, 0, 0, 0, 0)
            steps = 10
            for s in range(1, steps + 1):
                cx = int(px + (px2 - px) * (s / steps))
                cy = int(py + (py2 - py) * (s / steps))
                u.SetCursorPos(cx, cy)
                time.sleep(max(0.01, dur / steps))
            u.mouse_event(0x0004, 0, 0, 0, 0)
            return {"action": "drag", "from": [px, py], "to": [px2, py2], "ok": True}

        if act in ("scroll", "wheel"):
            amt = int(_num(params.get("amount") if params.get("amount") is not None else amount, 120))
            u.mouse_event(0x0800, 0, 0, amt, 0)
            return {"action": "scroll", "amount": amt, "ok": True}

        if act in ("wait", "sleep"):
            secs = max(0.01, min(_num(params.get("seconds") if params.get("seconds") is not None else dur,
                                     0.1), 10.0))
            time.sleep(secs)
            return {"action": "wait", "seconds": secs, "ok": True}

        if act == "screenshot":
            return {"action": "screenshot", "ok": True}

        return {"action": act, "ok": False, "error": "неизвестное действие: %s" % act}

    executed = []
    if _failsafe_triggered():
        return {"ok": False, "error": "Экстренная остановка (нажат Escape/Pause) — управление перехвачено пользователем", "executed": []}
    if isinstance(actions, list) and actions:
        for item in actions:
            if _failsafe_triggered():
                executed.append({"action": "failsafe", "ok": False, "error": "Экстренная остановка (нажат Escape/Pause)"})
                break
            if isinstance(item, dict):
                executed.append(_step(item.get("action"), item))
    elif action != "act":
        executed.append(_step(action, kw))
    elif key or combo or (x is not None and y is not None):
        default_act = "combo" if combo else ("press" if key else "click")
        executed.append(_step(default_act, kw))
    else:
        executed.append({"action": "check", "window": window, "ok": bool(target_hwnd or not window)})

    shot_res = None
    need_shot = screenshot or action == "screenshot" or any(r.get("action") == "screenshot" for r in executed)
    if need_shot:
        if target_hwnd:
            shot_res = toolkit.screenshot(region="window", hwnd=target_hwnd)
        else:
            shot_res = toolkit.screenshot(region="screen")

    out = {"ok": True, "executed": executed, "window": window, "rect": win_rect}
    if shot_res and shot_res.get("ok"):
        out["path"] = shot_res.get("path")
        out["screenshot"] = shot_res.get("path")
        out["image"] = shot_res.get("path")
        out["note"] = "действия выполнены; скриншот прикреплен для vision-модели"
    return out
