"""Author Plugin: Click-QA — Live Browser Click-Tester, Whole-Project Bug Scanner & Auto-Fixer.

Checks an entire project WITHOUT ever creating `test.py` or temporary files inside the workspace:
1. Real Chrome/Edge CDP Click-Crawler (`qa_click_test`): opens the web UI (existing URL or ephemeral
   read-only static server), clicks tabs, buttons, accordions, toggles & modals, and catches JS
   runtime exceptions, unhandled Promise rejections, console.error, broken assets, and HTTP 4xx/5xx.
2. Zero-File In-Memory Project Scanner (`qa_scan_project`): analyzes Python AST bugs, JS syntax
   (`node --check`), HTML duplicate IDs, missing DOM `#id` selectors, frontend/backend `/api/*`
   mismatches, and JSON config errors strictly in memory (`PYTHONDONTWRITEBYTECODE=1`).
3. Surgical Auto-Fixer (`qa_autofix` / `qa_full_check`): fixes deterministic bugs (JSON trailing
   commas, Python mutable defaults, assert-tuple bugs, TabError) + optional LLM surgical patching
   verified in memory before atomic save, then re-verifies clean.
"""
import ast
import contextlib
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.parse
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

from harness import browser as browser_mod
from harness import config as config_mod
from harness import netio

NAME = "click_qa"
AUTHOR = "LocalHarness Core Team"
VERSION = "1.0"
DESC = (
    "Авторский плагин проверки проектов кликами без создания test.py: "
    "живой автопроклик интерфейса в Chrome/Edge (перехват JS-ошибок, Promise и HTTP 4xx/5xx), "
    "глубокий скан Python/JS/HTML/JSON в памяти и хирургический автофикс багов."
)

SETTINGS = [
    {"key": "default_url", "label": "URL приложения для проклика (пусто = автоопределение / встроенный сервер)", "type": "string", "default": ""},
    {"key": "headless", "label": "Скрытый режим браузера (выключи, чтобы видеть клики на экране)", "type": "bool", "default": True},
    {"key": "max_clicks", "label": "Максимум кликов по элементам за прогон (10–250)", "type": "number", "default": 55},
    {"key": "click_delay_ms", "label": "Пауза после каждого клика для реакции UI (мс)", "type": "number", "default": 140},
    {"key": "auto_fix_default", "label": "Автоматически исправлять баги в полном прогоне", "type": "bool", "default": True},
]

_SKIP_DIRS = {
    ".git", "__pycache__", "node_modules", "venv", "env",
    "dist", "build", "_internal", "site-packages", "lora_train_reference",
}

_DANGEROUS_LABEL_RE = re.compile(
    r"\b(удал\w*|delete\w*|remove\w*|drop|format|reset\w*|сброс\w*|очист\w*|clear\s+all|wipe\w*|"
    r"выход|logout|sign\s*out|shutdown|выключ\w*|reboot|перезагр\w*|uninstall\w*|kill|стоп|stop)\b",
    re.IGNORECASE,
)


def _is_dangerous_control(label="", el_id=""):
    norm_id = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", str(el_id or "")).replace("_", " ").replace("-", " ")
    norm_lbl = str(label or "")
    return bool(_DANGEROUS_LABEL_RE.search(norm_lbl) or _DANGEROUS_LABEL_RE.search(norm_id))

_LAST_REPORT = {}
_LOCK = threading.RLock()


def _read_utf8(path):
    with open(path, encoding="utf-8", errors="replace") as fh:
        return fh.read()


def _plugin_settings(cfg=None):
    cur = cfg if isinstance(cfg, dict) else config_mod.load()
    return dict(((cur.get("plugin_settings") or {}).get(NAME)) or {})


def _as_int(val, default, lo, hi):
    try:
        return max(lo, min(int(float(val)), hi))
    except (TypeError, ValueError):
        return default


def _resolve_project_dir(cfg=None, path_arg=""):
    raw = str(path_arg or "").strip()
    if not raw and isinstance(cfg, dict) and cfg.get("workspace_enabled", True) and cfg.get("workspace"):
        raw = str(cfg.get("workspace") or "").strip()
    if not raw:
        raw = config_mod.app_root()
    return os.path.realpath(os.path.expandvars(os.path.expanduser(raw)))


def _should_skip_dir(dirname, rel_parent="", abs_parent=""):
    low_d = dirname.lower()
    if dirname.startswith(".") or low_d in _SKIP_DIRS or low_d.endswith("_venv") or low_d.startswith("venv_"):
        return True
    if abs_parent and os.path.isfile(os.path.join(abs_parent, dirname, "pyvenv.cfg")):
        return True
    rel_norm = (rel_parent + "/" + dirname).strip("/").replace("\\", "/").lower()
    return rel_norm in (
        "data/freellmapi",
        "data/sessions",
        "data/models",
        "data/llama_runtime",
        "data/rag",
        "plugins/_workshop",
    )


def _snapshot_test_files(project_dir):
    """Return set of test*.py / *_test.py relative paths inside project_dir to prove zero test-file creation."""
    found = set()
    if not os.path.isdir(project_dir):
        return found
    for cur, dirs, files in os.walk(project_dir):
        rel_cur = os.path.relpath(cur, project_dir).replace("\\", "/")
        if rel_cur == ".":
            rel_cur = ""
        dirs[:] = [d for d in dirs if not _should_skip_dir(d, rel_cur, cur)]
        for fn in files:
            low = fn.lower()
            if low.endswith(".py") and (low == "test.py" or low.startswith("test_") or low.endswith("_test.py")):
                rel_f = (rel_cur + "/" + fn).strip("/")
                found.add(rel_f)
    return found


def _find_browser_bin():
    for cmd in ("chrome", "google-chrome", "chromium", "msedge", "brave"):
        hit = shutil.which(cmd)
        if hit and os.path.isfile(hit):
            return hit
    if os.name == "nt":
        pf = os.environ.get("ProgramFiles") or r"C:\Program Files"
        pfx86 = os.environ.get("ProgramFiles(x86)") or r"C:\Program Files (x86)"
        local = os.environ.get("LOCALAPPDATA") or ""
        candidates = [
            os.path.join(pf, "Google", "Chrome", "Application", "chrome.exe"),
            os.path.join(pfx86, "Google", "Chrome", "Application", "chrome.exe"),
            os.path.join(local, "Google", "Chrome", "Application", "chrome.exe") if local else "",
            os.path.join(pf, "Microsoft", "Edge", "Application", "msedge.exe"),
            os.path.join(pfx86, "Microsoft", "Edge", "Application", "msedge.exe"),
            os.path.join(local, "Microsoft", "Edge", "Application", "msedge.exe") if local else "",
            os.path.join(pf, "BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
        ]
        for c in candidates:
            if c and os.path.isfile(c):
                return c
    return ""


def _find_node_bin():
    hit = shutil.which("node")
    if hit and os.path.isfile(hit):
        return hit
    if os.name == "nt":
        pf = os.environ.get("ProgramFiles") or r"C:\Program Files"
        pfx86 = os.environ.get("ProgramFiles(x86)") or r"C:\Program Files (x86)"
        local = os.environ.get("LOCALAPPDATA") or ""
        for folder in (
            os.path.join(pf, "AutoClaw", "resources", "node"),
            os.path.join(pf, "nodejs"),
            os.path.join(pfx86, "nodejs"),
            os.path.join(local, "Programs", "nodejs") if local else "",
        ):
            cand = os.path.join(folder, "node.exe")
            if folder and os.path.isfile(cand):
                return cand
    return ""


def _free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])
    finally:
        s.close()


# ---------------- In-Memory Project Bug Scanner ----------------

def _extract_target_names(target):
    names = set()
    if isinstance(target, ast.Name):
        names.add(target.id)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            names.update(_extract_target_names(elt))
    return names


def _check_closure_loop_vars(loop_node, rel_path, bugs):
    loop_vars = set()
    if isinstance(loop_node, ast.For):
        loop_vars = _extract_target_names(loop_node.target)
    if not loop_vars:
        return
    for child in ast.walk(loop_node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            bound_args = {a.arg for a in child.args.args} | {a.arg for a in child.args.kwonlyargs}
            if child.args.vararg:
                bound_args.add(child.args.vararg.arg)
            if child.args.kwarg:
                bound_args.add(child.args.kwarg.arg)
            unbound = loop_vars - bound_args
            if not unbound:
                continue
            used = set()
            for sub in ast.walk(child):
                if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load) and sub.id in unbound:
                    used.add(sub.id)
            if used:
                fn_label = getattr(child, "name", "<lambda>")
                bugs.append({
                    "id": f"py_closure:{rel_path}:{child.lineno}",
                    "severity": "medium",
                    "category": "py_loop_closure",
                    "file": rel_path,
                    "line": int(child.lineno),
                    "title": f"Замыкание '{fn_label}' внутри цикла использует переменную {', '.join(sorted(used))} без привязки",
                    "detail": "Все итерации цикла разделят последнее значение переменной. Привяжите её аргументом по умолчанию.",
                    "fixable": "ai",
                })


def _scan_python_source(text, rel_path):
    bugs = []
    try:
        tree = ast.parse(text, filename=rel_path)
    except IndentationError as exc:
        is_tab = isinstance(exc, TabError) or "tab" in str(exc.msg or "").lower()
        bugs.append({
            "id": f"py_syntax:{rel_path}:{exc.lineno or 1}",
            "severity": "critical",
            "category": "py_tab_error" if is_tab else "py_syntax",
            "file": rel_path,
            "line": int(exc.lineno or 1),
            "col": int(exc.offset or 1),
            "title": f"{'TabError' if is_tab else 'IndentationError'}: {exc.msg}",
            "detail": (exc.text or "").strip()[:160],
            "fixable": "auto" if is_tab else "ai",
        })
        return bugs, set()
    except SyntaxError as exc:
        bugs.append({
            "id": f"py_syntax:{rel_path}:{exc.lineno or 1}",
            "severity": "critical",
            "category": "py_syntax",
            "file": rel_path,
            "line": int(exc.lineno or 1),
            "col": int(exc.offset or 1),
            "title": f"SyntaxError: {exc.msg}",
            "detail": (exc.text or "").strip()[:160],
            "fixable": "ai",
        })
        return bugs, set()

    api_routes = set(re.findall(r"""['"](/api/[A-Za-z0-9_./-]+)['"]""", text))

    # Scope-level duplicate definitions & unreachable code check
    def _check_body_list(stmts, scope_name):
        seen_defs = {}
        terminated_at = None
        for st in stmts:
            if terminated_at is not None:
                bugs.append({
                    "id": f"py_unreach:{rel_path}:{st.lineno}",
                    "severity": "medium",
                    "category": "py_unreachable",
                    "file": rel_path,
                    "line": int(st.lineno),
                    "title": f"Недостижимый код после return/raise/break (стр. {terminated_at})",
                    "detail": f"В блоке {scope_name} инструкции после строки {terminated_at} никогда не выполнятся.",
                    "fixable": "ai",
                })
                break
            if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                # Skip @property.setter and @typing.overload overloads
                is_overload = any(
                    (isinstance(d, ast.Attribute) and d.attr in ("setter", "deleter", "getter", "overload"))
                    or (isinstance(d, ast.Name) and d.id == "overload")
                    for d in getattr(st, "decorator_list", [])
                )
                if not is_overload:
                    if st.name in seen_defs and not st.name.startswith("_"):
                        bugs.append({
                            "id": f"py_dupdef:{rel_path}:{st.lineno}",
                            "severity": "high",
                            "category": "py_dup_def",
                            "file": rel_path,
                            "line": int(st.lineno),
                            "title": f"Повторное определение '{st.name}' перезаписывает строку {seen_defs[st.name]}",
                            "detail": f"В {scope_name} имя '{st.name}' объявлено дважды.",
                            "fixable": "ai",
                        })
                    seen_defs[st.name] = st.lineno
            if isinstance(st, (ast.Return, ast.Raise, ast.Break, ast.Continue)):
                terminated_at = st.lineno

    _check_body_list(tree.body, "module")

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _check_body_list(node.body, node.name)
            all_args = list(node.args.posonlyargs) + list(node.args.args)
            n_defs = len(node.args.defaults)
            paired = list(zip(all_args[-n_defs:], node.args.defaults)) if n_defs else []
            for kw_a, kw_d in zip(node.args.kwonlyargs, node.args.kw_defaults):
                if kw_d is not None:
                    paired.append((kw_a, kw_d))
            for arg_node, def_node in paired:
                if isinstance(def_node, (ast.List, ast.Dict, ast.Set)):
                    kind = "list" if isinstance(def_node, ast.List) else ("dict" if isinstance(def_node, ast.Dict) else "set")
                    bugs.append({
                        "id": f"py_mutdef:{rel_path}:{node.lineno}:{arg_node.arg}",
                        "severity": "medium",
                        "category": "py_mutable_default",
                        "file": rel_path,
                        "line": int(node.lineno),
                        "arg": arg_node.arg,
                        "default_kind": kind,
                        "title": f"Изменяемый аргумент по умолчанию `{arg_node.arg}={kind}()` в `{node.name}()`",
                        "detail": "Объект создаётся один раз при импорте и мутирует между вызовами функции.",
                        "fixable": "auto",
                    })
        elif isinstance(node, ast.ClassDef):
            _check_body_list(node.body, node.name)
        elif isinstance(node, ast.Assert) and isinstance(node.test, ast.Tuple) and len(node.test.elts) >= 2:
            bugs.append({
                "id": f"py_assert_tup:{rel_path}:{node.lineno}",
                "severity": "high",
                "category": "py_assert_tuple",
                "file": rel_path,
                "line": int(node.lineno),
                "title": "Ложный `assert (условие, сообщение)` — кортеж всегда True!",
                "detail": "В Python непустой tuple всегда истинен, поэтому такой assert никогда не сработает.",
                "fixable": "auto",
            })
        elif isinstance(node, ast.Dict):
            seen_k = {}
            for k_node in node.keys:
                if isinstance(k_node, ast.Constant) and isinstance(k_node.value, (str, int)):
                    kv = k_node.value
                    if kv in seen_k:
                        bugs.append({
                            "id": f"py_dupkey:{rel_path}:{k_node.lineno}:{kv}",
                            "severity": "high",
                            "category": "py_dup_dict_key",
                            "file": rel_path,
                            "line": int(k_node.lineno),
                            "title": f"Дублирующийся ключ словаря `{kv!r}` (ранее на стр. {seen_k[kv]})",
                            "detail": "Второе значение молча перезапишет первое при создании словаря.",
                            "fixable": "ai",
                        })
                    seen_k[kv] = k_node.lineno
        elif isinstance(node, ast.For):
            _check_closure_loop_vars(node, rel_path, bugs)

    return bugs, api_routes


def _strip_json_trailing_commas(text):
    clean = text.lstrip("\ufeff")
    clean = re.sub(r",(\s*[}\]])", r"\1", clean)
    return clean


def _scan_json_source(text, rel_path):
    bugs = []
    try:
        if text.startswith("\ufeff"):
            raise json.JSONDecodeError("UTF-8 BOM in JSON", text, 0)
        json.loads(text)
    except json.JSONDecodeError as exc:
        repaired = _strip_json_trailing_commas(text)
        can_auto = False
        if repaired != text:
            try:
                json.loads(repaired)
                can_auto = True
            except ValueError:
                can_auto = False
        bugs.append({
            "id": f"json_err:{rel_path}:{exc.lineno}",
            "severity": "high",
            "category": "json_trailing_comma" if can_auto else "json_syntax",
            "file": rel_path,
            "line": int(exc.lineno or 1),
            "col": int(exc.colno or 1),
            "title": f"Ошибка JSON ({exc.msg}) на стр. {exc.lineno}",
            "detail": "Лишняя запятая или BOM — исправляется автоматически." if can_auto else f"Строка {exc.lineno}, столбец {exc.colno}",
            "fixable": "auto" if can_auto else "ai",
        })
    return bugs


def _scan_html_source(text, rel_path, project_dir):
    bugs = []
    ids_in_file = {}
    # Strip HTML comments before scanning IDs so commented-out markup isn't false-flagged
    clean = re.sub(r"<!--[\s\S]*?-->", lambda m: "\n" * m.group(0).count("\n"), text)
    clean_no_script = re.sub(r"<script\b[^>]*>[\s\S]*?</script>", lambda m: "\n" * m.group(0).count("\n"), clean, flags=re.IGNORECASE)

    for idx, line in enumerate(clean_no_script.splitlines(), 1):
        for m in re.finditer(r"""\bid\s*=\s*["']([^"'${}<>]+)["']""", line):
            id_val = m.group(1).strip()
            if not id_val:
                continue
            if id_val in ids_in_file:
                bugs.append({
                    "id": f"html_dupid:{rel_path}:{idx}:{id_val}",
                    "severity": "high",
                    "category": "html_dup_id",
                    "file": rel_path,
                    "line": idx,
                    "dup_id": id_val,
                    "first_line": ids_in_file[id_val],
                    "title": f"Дублирующийся HTML id=\"{id_val}\" (также на стр. {ids_in_file[id_val]})",
                    "detail": f"document.getElementById('{id_val}') и обработчики кликов привяжутся только к первому элементу.",
                    "fixable": "ai",
                })
            else:
                ids_in_file[id_val] = idx

    html_dir = os.path.dirname(os.path.join(project_dir, rel_path))
    for idx, line in enumerate(clean.splitlines(), 1):
        for attr_m in re.finditer(r"""<(?:script|link)\b[^>]+?\b(?:src|href)\s*=\s*["']([^"']+)["']""", line, flags=re.IGNORECASE):
            ref = attr_m.group(1).strip()
            if not ref or ref.startswith(("http://", "https://", "//", "data:", "javascript:", "#", "{", "%")):
                continue
            ref_path = ref.split("?", 1)[0].split("#", 1)[0]
            if not ref_path or ref_path == "/favicon.ico":
                continue
            cand1 = os.path.join(html_dir, ref_path.lstrip("/"))
            cand2 = os.path.join(project_dir, ref_path.lstrip("/"))
            if not os.path.isfile(cand1) and not os.path.isfile(cand2):
                bugs.append({
                    "id": f"html_asset:{rel_path}:{idx}:{ref_path}",
                    "severity": "high",
                    "category": "html_missing_asset",
                    "file": rel_path,
                    "line": idx,
                    "title": f"Битая ссылка на локальный ресурс `{ref_path}`",
                    "detail": f"Файл `{ref_path}` не найден ни рядом с `{rel_path}`, ни в корне проекта.",
                    "fixable": "ai",
                })

    return bugs, set(ids_in_file.keys())


def _check_js_syntax_no_files(node_bin, abs_js_path, rel_path):
    """Run `node --check` on an existing JS file without creating any temporary files."""
    if not node_bin:
        return []
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            [node_bin, "--check", abs_js_path],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
            creationflags=flags,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode == 0:
        return []
    err = (proc.stderr or proc.stdout or "").strip()
    line_no = 1
    m = re.search(r":(\d+)\b", err)
    if m:
        try:
            line_no = int(m.group(1))
        except ValueError:
            line_no = 1
    msg_lines = [ln.strip() for ln in err.splitlines() if "SyntaxError" in ln or "Error" in ln]
    headline = msg_lines[0] if msg_lines else (err.splitlines()[0] if err else "JS SyntaxError")
    return [{
        "id": f"js_syntax:{rel_path}:{line_no}",
        "severity": "critical",
        "category": "js_syntax",
        "file": rel_path,
        "line": line_no,
        "title": f"JS SyntaxError: {headline[:140]}",
        "detail": err[:320],
        "fixable": "ai",
    }]


def _validate_js_code_in_memory(node_bin, js_code):
    """Validate JS code buffer via stdin (`node --check`) with ZERO temporary files on disk."""
    if not node_bin:
        return True, ""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            [node_bin, "--check"],
            input=js_code,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
            check=False,
            creationflags=flags,
        )
        return proc.returncode == 0, (proc.stderr or proc.stdout or "")[:300]
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)


def scan_project_in_memory(project_dir):
    """Deep multi-language bug scan strictly in memory (zero test.py or temporary files)."""
    t0 = time.time()
    bugs = []
    counts = {"python": 0, "javascript": 0, "html": 0, "json": 0, "total": 0}
    backend_api_routes = set()
    html_ids_by_dir = {}
    all_html_ids = set()
    js_files = []
    node_bin = _find_node_bin()

    # De-duplicate mirrored harness/webui if root webui/ exists
    has_root_webui = os.path.isdir(os.path.join(project_dir, "webui")) and os.path.isdir(os.path.join(project_dir, "harness", "webui"))

    for cur, dirs, files in os.walk(project_dir):
        rel_cur = os.path.relpath(cur, project_dir).replace("\\", "/")
        if rel_cur == ".":
            rel_cur = ""
        if has_root_webui and (rel_cur == "harness/webui" or rel_cur.startswith("harness/webui/")):
            dirs[:] = []
            continue
        dirs[:] = [d for d in dirs if not _should_skip_dir(d, rel_cur, cur)]

        for fn in files:
            full = os.path.join(cur, fn)
            if os.path.islink(full):
                continue
            try:
                sz = os.path.getsize(full)
            except OSError:
                continue
            if sz > 2 * 1024 * 1024:
                continue
            rel_f = (rel_cur + "/" + fn).strip("/")
            ext = os.path.splitext(fn)[1].lower()

            if ext == ".py":
                counts["python"] += 1
                counts["total"] += 1
                try:
                    src = _read_utf8(full)
                except OSError:
                    continue
                p_bugs, routes = _scan_python_source(src, rel_f)
                bugs.extend(p_bugs)
                backend_api_routes.update(routes)

            elif ext == ".json" and fn.lower() not in ("package-lock.json", "tsconfig.json"):
                counts["json"] += 1
                counts["total"] += 1
                try:
                    src = _read_utf8(full)
                except OSError:
                    continue
                bugs.extend(_scan_json_source(src, rel_f))

            elif ext in (".html", ".htm"):
                counts["html"] += 1
                counts["total"] += 1
                try:
                    src = _read_utf8(full)
                except OSError:
                    continue
                h_bugs, h_ids = _scan_html_source(src, rel_f, project_dir)
                bugs.extend(h_bugs)
                html_ids_by_dir.setdefault(rel_cur, set()).update(h_ids)
                all_html_ids.update(h_ids)

            elif ext in (".js", ".mjs"):
                counts["javascript"] += 1
                counts["total"] += 1
                js_files.append((full, rel_f, rel_cur))

    # Pass 2: JS syntax + DOM IDs + API routes cross-check
    all_dyn_js_ids = set()
    js_sources = []
    for full, rel_f, rel_cur in js_files:
        bugs.extend(_check_js_syntax_no_files(node_bin, full, rel_f))
        try:
            src = _read_utf8(full)
        except OSError:
            continue
        js_sources.append((rel_f, rel_cur, src))
        all_dyn_js_ids.update(re.findall(r"""\bid\s*=\s*\\?["']([A-Za-z][A-Za-z0-9_-]*)\\?["']""", src))
        for m_id in re.finditer(r"""\.id\s*=\s*["']([A-Za-z][A-Za-z0-9_-]*)["']""", src):
            all_dyn_js_ids.add(m_id.group(1))

    known_dom_ids = all_html_ids | all_dyn_js_ids
    for rel_f, rel_cur, src in js_sources:
        # Cross-check DOM #id lookups if HTML exists in same folder or project
        if all_html_ids and (rel_cur in html_ids_by_dir or not rel_cur):
            seen_missing = set()
            for lineno, line in enumerate(src.splitlines(), 1):
                if line.lstrip().startswith("//"):
                    continue
                for m in re.finditer(r"""(?:\$|querySelector|getElementById)\(\s*['"]#?([A-Za-z][A-Za-z0-9_-]*)['"]\s*\)""", line):
                    raw_tok = m.group(0)
                    el_id = m.group(1)
                    if "getElementById" not in raw_tok and "'#" not in raw_tok and '"#' not in raw_tok:
                        continue
                    if el_id not in known_dom_ids and el_id not in seen_missing:
                        seen_missing.add(el_id)
                        bugs.append({
                            "id": f"dom_id:{rel_f}:{lineno}:{el_id}",
                            "severity": "medium",
                            "category": "dom_missing_id",
                            "file": rel_f,
                            "line": lineno,
                            "missing_id": el_id,
                            "title": f"Селектор `#{el_id}` в JS не найден ни в одном HTML-файле проекта",
                            "detail": f"В `{rel_f}:{lineno}` запрашивается `#{el_id}`, но такого `id` нет в разметке.",
                            "fixable": "ai",
                        })

        # Cross-check frontend /api/... calls against Python backend routes
        if backend_api_routes:
            seen_ep = set()
            for lineno, line in enumerate(src.splitlines(), 1):
                if line.lstrip().startswith("//"):
                    continue
                for em in re.finditer(r"""(?:fetch|api)\(\s*['"](/api/[A-Za-z0-9_/-]+)(?:['"?])""", line):
                    ep = em.group(1).rstrip("/")
                    if ep in seen_ep:
                        continue
                    matched = (
                        ep in backend_api_routes
                        or any(ep.startswith(r.rstrip("/") + "/") or r.startswith(ep + "/") for r in backend_api_routes)
                    )
                    if not matched:
                        seen_ep.add(ep)
                        bugs.append({
                            "id": f"api_404:{rel_f}:{lineno}:{ep}",
                            "severity": "high",
                            "category": "api_route_mismatch",
                            "file": rel_f,
                            "line": lineno,
                            "endpoint": ep,
                            "title": f"Вызов несуществующего бэкенд-маршрута `{ep}`",
                            "detail": f"Фронтенд (`{rel_f}:{lineno}`) обращается к `{ep}`, но такой маршрут не найден в Python-бэкенде.",
                            "fixable": "ai",
                        })

    sev_rank = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    bugs.sort(key=lambda b: (sev_rank.get(b.get("severity"), 9), b.get("file", ""), int(b.get("line") or 0)))
    return {
        "ok": True,
        "files_scanned": counts,
        "bugs_count": len(bugs),
        "bugs": bugs,
        "duration_ms": max(1, int((time.time() - t0) * 1000)),
    }


# ---------------- Ephemeral Read-Only Static Server & URL Detector ----------------

class _QuietStaticHandler(SimpleHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return


def _find_web_root(project_dir):
    for sub in ("", "webui", "public", "dist", "build", "static", "frontend", "client/dist"):
        cand = os.path.join(project_dir, sub) if sub else project_dir
        if os.path.isfile(os.path.join(cand, "index.html")):
            return cand
    # Also check any single .html file in project root
    if os.path.isdir(project_dir):
        for fn in sorted(os.listdir(project_dir)):
            if fn.lower().endswith(".html"):
                return project_dir, fn
    return ""


def _resolve_or_serve_url(cfg, project_dir, explicit_url=""):
    """Determine live URL to click-test, or spin up an ephemeral read-only server in memory."""
    url = str(explicit_url or "").strip()
    if url:
        return {"url": url, "server": None, "mode": "explicit", "web_root": project_dir}

    # If testing LocalHarness itself and its server is already up on configured port, use it!
    with contextlib.suppress(OSError, ValueError, TypeError):
        app_r = os.path.realpath(config_mod.app_root())
        if os.path.normcase(project_dir) == os.path.normcase(app_r):
            lh_port = int((cfg or {}).get("port") or 7788)
            cand_lh = f"http://127.0.0.1:{lh_port}"
            ping = netio.request("GET", cand_lh + "/", timeout=0.6, max_bytes=32_000)
            if 200 <= int(ping.get("status") or 0) < 400:
                return {"url": cand_lh, "server": None, "mode": "running_localharness", "web_root": os.path.join(project_dir, "webui")}

    found = _find_web_root(project_dir)
    entry_file = "index.html"
    if isinstance(found, tuple):
        web_root, entry_file = found
    else:
        web_root = found

    if web_root and os.path.isdir(web_root):
        port = _free_port()
        handler = partial(_QuietStaticHandler, directory=web_root)
        srv = ThreadingHTTPServer(("127.0.0.1", port), handler)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        target_u = f"http://127.0.0.1:{port}/" + ("" if entry_file == "index.html" else entry_file)
        return {"url": target_u, "server": srv, "mode": "ephemeral_static", "web_root": web_root}

    return {"url": "", "server": None, "mode": "none", "web_root": ""}


# ---------------- Persistent CDP Session & Live Click-Crawler ----------------

_QA_OBSERVER_JS = r"""
(() => {
  if (window.__lhQA) return;
  const qa = {
    errors: [],
    httpErrors: [],
    dialogs: [],
    cursor: 0
  };
  const pushErr = (kind, message, source, line, col, stack) => {
    if (qa.errors.length < 200) {
      qa.errors.push({
        seq: ++qa.cursor,
        kind,
        message: String(message || '').slice(0, 400),
        source: String(source || ''),
        line: Number(line || 0),
        col: Number(col || 0),
        stack: String(stack || '').slice(0, 600)
      });
    }
  };
  window.addEventListener('error', (ev) => {
    if (ev && ev.target && ev.target !== window && (ev.target.tagName === 'SCRIPT' || ev.target.tagName === 'LINK' || ev.target.tagName === 'IMG')) {
      const u = ev.target.src || ev.target.href || '';
      pushErr('resource_error', 'Не загрузился ресурс <' + ev.target.tagName.toLowerCase() + '>: ' + u, u, 0, 0, '');
      return;
    }
    const errObj = ev && ev.error;
    pushErr('js_exception', (ev && ev.message) || (errObj && errObj.message) || 'Uncaught Error', (ev && ev.filename) || '', (ev && ev.lineno) || 0, (ev && ev.colno) || 0, (errObj && errObj.stack) || '');
  }, true);

  window.addEventListener('unhandledrejection', (ev) => {
    const r = ev ? ev.reason : '';
    const msg = (r && r.message) ? r.message : String(r || 'Unhandled Promise rejection');
    const st = (r && r.stack) ? r.stack : '';
    pushErr('promise_rejection', msg, '', 0, 0, st);
  });

  const origConsoleErr = console.error.bind(console);
  console.error = (...args) => {
    try {
      const txt = args.map((a) => (a && a.stack) ? a.stack : (typeof a === 'object' ? JSON.stringify(a) : String(a))).join(' ');
      pushErr('console_error', txt, '', 0, 0, '');
    } catch (_) {}
    origConsoleErr(...args);
  };

  window.alert = (m) => { qa.dialogs.push({ type: 'alert', text: String(m || '') }); };
  window.confirm = (m) => { qa.dialogs.push({ type: 'confirm', text: String(m || '') }); return true; };
  window.prompt = (m, d) => { qa.dialogs.push({ type: 'prompt', text: String(m || '') }); return d || ''; };
  window.open = (u) => { qa.dialogs.push({ type: 'window_open', url: String(u || '') }); return null; };

  if (typeof window.fetch === 'function') {
    const origFetch = window.fetch.bind(window);
    window.fetch = async (...args) => {
      const reqUrl = typeof args[0] === 'string' ? args[0] : ((args[0] && args[0].url) || '');
      try {
        const resp = await origFetch(...args);
        if (resp && resp.status >= 400 && qa.httpErrors.length < 150) {
          qa.httpErrors.push({ seq: ++qa.cursor, url: String(reqUrl), status: resp.status, statusText: resp.statusText || '' });
        }
        return resp;
      } catch (err) {
        if (qa.httpErrors.length < 150) {
          qa.httpErrors.push({ seq: ++qa.cursor, url: String(reqUrl), status: 0, statusText: String((err && err.message) || err) });
        }
        throw err;
      }
    };
  }
  window.__lhQA = qa;
})();
"""


class _CDPSession:
    def __init__(self, ws_url):
        self.sock, self.frame = browser_mod._connect(ws_url)
        self._next_id = 1

    def call(self, method, params=None, timeout=15.0):
        msg_id = self._next_id
        self._next_id += 1
        browser_mod._send(self.sock, json.dumps({"id": msg_id, "method": method, "params": params or {}}))
        deadline = time.time() + timeout
        while time.time() < deadline:
            raw = self.frame.read_frame(max(0.5, deadline - time.time()))
            if not raw:
                continue
            try:
                msg = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                continue
            if msg.get("id") == msg_id:
                if msg.get("error"):
                    raise browser_mod.BrowserError(msg["error"].get("message", "CDP error"))
                return msg.get("result") or {}
        raise browser_mod.BrowserError(f"CDP timeout waiting for {method}")

    def eval_js(self, expression, timeout=15.0):
        res = self.call(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
            timeout=timeout,
        )
        if res.get("exceptionDetails"):
            exc_d = res["exceptionDetails"]
            txt = exc_d.get("text") or "JS evaluation error"
            return {"__cdp_exception__": txt}
        return (res.get("result") or {}).get("value")

    def close(self):
        with contextlib.suppress(OSError):
            self.sock.close()


def _map_url_to_project_file(source_url, stack_text, base_url, web_root, project_dir):
    """Map `http://127.0.0.1:PORT/app.js` or stack line `:123:45` back to workspace relative path & line."""
    src = str(source_url or "").strip()
    line = 0
    if stack_text:
        m = re.search(r"(https?://[^\s):]+):(\d+):(\d+)", str(stack_text))
        if m:
            if not src:
                src = m.group(1)
            line = int(m.group(2))
    if not src or not base_url:
        return "", line
    parsed = urllib.parse.urlsplit(src)
    rel_u = parsed.path.lstrip("/")
    if not rel_u:
        rel_u = "index.html"
    for base_folder in (web_root, project_dir):
        if not base_folder:
            continue
        cand = os.path.join(base_folder, rel_u)
        if os.path.isfile(cand):
            return os.path.relpath(cand, project_dir).replace("\\", "/"), line
    return rel_u, line


def click_test_project(cfg, args=None):
    """Launch isolated Chrome/Edge via CDP, click interactive controls across the UI, and collect bugs."""
    args = dict(args or {})
    ps = _plugin_settings(cfg)
    project_dir = _resolve_project_dir(cfg, args.get("path") or "")
    explicit_url = str(args.get("url") or ps.get("default_url") or "").strip()
    headless = bool(args["headless"]) if "headless" in args else bool(ps.get("headless", True))
    max_clicks = _as_int(args.get("max_clicks") or ps.get("max_clicks") or 55, 55, 5, 250)
    delay_ms = _as_int(args.get("click_delay_ms") or ps.get("click_delay_ms") or 140, 140, 30, 2000)
    allow_destructive = bool(args.get("allow_destructive", False))

    resolved = _resolve_or_serve_url(cfg, project_dir, explicit_url=explicit_url)
    target_url = resolved["url"]
    ephemeral_srv = resolved["server"]
    web_root = resolved["web_root"]

    if not target_url:
        return {
            "ok": True,
            "skipped": True,
            "reason": "no_web_ui",
            "note": "В проекте не найден веб-интерфейс (index.html) и не указан URL — выполнен только глубокий скан кода.",
            "clicks_count": 0,
            "clicks": [],
            "bugs": [],
        }

    browser_bin = _find_browser_bin()
    if not browser_bin:
        if ephemeral_srv:
            with contextlib.suppress(OSError):
                ephemeral_srv.shutdown()
                ephemeral_srv.server_close()
        return {
            "ok": False,
            "error": "Не найден браузер Chrome / Edge для CDP-проклика.",
            "url": target_url,
            "clicks_count": 0,
            "clicks": [],
            "bugs": [],
        }

    cdp_port = _free_port()
    profile_dir = tempfile.mkdtemp(prefix="lh_click_qa_cdp_")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    cmd = [
        browser_bin,
        f"--remote-debugging-port={cdp_port}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-extensions",
        "--disable-popup-blocking",
        "--disable-background-networking",
        "--window-size=1366,900",
    ]
    if headless:
        cmd.extend(["--headless=new", "--disable-gpu"])
    cmd.append("about:blank")

    proc = None
    cdp = None
    t0 = time.time()
    clicks_log = []
    bugs = []

    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
        cdp_http = f"http://127.0.0.1:{cdp_port}"
        ws_tab_url = ""
        deadline = time.time() + 12.0
        while time.time() < deadline:
            if proc.poll() is not None:
                break
            with contextlib.suppress(OSError, ValueError, TypeError):
                r = netio.request("GET", cdp_http + "/json/list", timeout=0.8, max_bytes=64_000)
                if int(r.get("status") or 0) == 200:
                    tabs = json.loads(r.get("text") or "[]")
                    page = next((t for t in tabs if t.get("type") == "page" and t.get("webSocketDebuggerUrl")), None)
                    if page:
                        ws_tab_url = page["webSocketDebuggerUrl"]
                        break
            time.sleep(0.2)

        if not ws_tab_url:
            return {
                "ok": False,
                "error": "Не удалось подключиться к CDP-порту браузера.",
                "url": target_url,
                "clicks_count": 0,
                "clicks": [],
                "bugs": [],
            }

        cdp = _CDPSession(ws_tab_url)
        cdp.call("Page.enable")
        cdp.call("Runtime.enable")
        cdp.call("Page.addScriptToEvaluateOnNewDocument", {"source": _QA_OBSERVER_JS})
        cdp.call("Page.navigate", {"url": target_url})

        # Wait for page load complete
        load_deadline = time.time() + 12.0
        while time.time() < load_deadline:
            st = cdp.eval_js("document.readyState")
            if st == "complete":
                break
            time.sleep(0.15)
        time.sleep(max(0.25, delay_ms / 1000.0))
        cdp.eval_js(_QA_OBSERVER_JS)

        err_idx = 0
        http_idx = 0
        seen_bug_keys = set()

        def _drain_Step_errors(trigger_label):
            nonlocal err_idx, http_idx
            snap_raw = cdp.eval_js(
                "JSON.stringify({e: (window.__lhQA && window.__lhQA.errors) || [], h: (window.__lhQA && window.__lhQA.httpErrors) || []})"
            )
            try:
                snap = json.loads(snap_raw or "{}")
            except ValueError:
                snap = {}
            e_list = snap.get("e") or []
            h_list = snap.get("h") or []
            step_issues = []

            for e_item in e_list[err_idx:]:
                msg = str(e_item.get("message") or "JS Error").strip()
                kind = str(e_item.get("kind") or "js_exception")
                rel_file, st_line = _map_url_to_project_file(
                    e_item.get("source"), e_item.get("stack"), target_url, web_root, project_dir
                )
                line_no = int(e_item.get("line") or st_line or 0)
                dedup = (kind, msg[:120], rel_file, line_no)
                step_issues.append(f"{kind}: {msg[:120]}")
                if dedup not in seen_bug_keys:
                    seen_bug_keys.add(dedup)
                    bugs.append({
                        "id": f"click_{kind}:{rel_file or 'page'}:{line_no}:{len(bugs)+1}",
                        "severity": "critical" if kind in ("js_exception", "promise_rejection") else "high",
                        "category": "click_runtime_error" if kind != "resource_error" else "click_resource_error",
                        "file": rel_file,
                        "line": line_no,
                        "triggered_by": trigger_label,
                        "title": f"[{trigger_label}] {msg[:150]}",
                        "detail": (str(e_item.get("stack") or msg))[:420],
                        "fixable": "ai" if rel_file else "manual",
                    })
            err_idx = len(e_list)

            for h_item in h_list[http_idx:]:
                st_code = int(h_item.get("status") or 0)
                h_url = str(h_item.get("url") or "")
                # Ignore expected 404 favicon
                if h_url.endswith("/favicon.ico"):
                    continue
                dedup_h = ("http", st_code, h_url.split("?", 1)[0])
                step_issues.append(f"HTTP {st_code} {h_url}")
                if dedup_h not in seen_bug_keys:
                    seen_bug_keys.add(dedup_h)
                    bugs.append({
                        "id": f"click_http:{st_code}:{len(bugs)+1}",
                        "severity": "high" if st_code >= 500 or st_code == 0 else "medium",
                        "category": "click_http_error",
                        "file": "",
                        "line": 0,
                        "triggered_by": trigger_label,
                        "title": f"[{trigger_label}] Сбой запроса {h_url} (HTTP {st_code or 'NetworkError'})",
                        "detail": f"При действии `{trigger_label}` запрос `{h_url}` вернул статус {st_code} ({h_item.get('statusText', '')}).",
                        "fixable": "ai",
                    })
            http_idx = len(h_list)
            return step_issues

        _drain_Step_errors("Загрузка страницы")

        # Helper JS to enumerate visible clickable items cleanly
        discover_js = r"""
        ((phase) => {
          const vis = (el) => {
            if (!el || el.disabled || el.hidden) return false;
            const st = getComputedStyle(el);
            if (st.display === 'none' || st.visibility === 'hidden' || st.pointerEvents === 'none') return false;
            const r = el.getBoundingClientRect();
            return r.width > 2 && r.height > 2;
          };
          const sigOf = (el) => {
            if (el.id) return '#' + el.id;
            const dv = el.getAttribute('data-view') || el.getAttribute('data-tab') || el.getAttribute('data-action') || '';
            const txt = (el.innerText || el.value || el.getAttribute('aria-label') || el.title || '').trim().replace(/\s+/g, ' ').slice(0, 42);
            return el.tagName.toLowerCase() + (dv ? '[data=' + dv + ']' : '') + (txt ? ':' + txt : '');
          };
          const sel = phase === 'tabs'
            ? '[role="tab"], .view-tab, [data-view], [data-tab], .seg-btn, nav button'
            : 'button, summary, [role="button"], input[type="checkbox"], a[href^="#"]';
          const out = [];
          const nodes = Array.from(document.querySelectorAll(sel));
          nodes.forEach((el, idx) => {
            if (!vis(el)) return;
            el.setAttribute('data-lh-qa-idx', String(idx));
            out.push({
              idx,
              sig: sigOf(el),
              tag: el.tagName.toLowerCase(),
              id: el.id || '',
              label: (el.innerText || el.value || el.getAttribute('aria-label') || el.title || el.id || el.tagName).trim().replace(/\s+/g, ' ').slice(0, 60)
            });
          });
          return JSON.stringify(out);
        })
        """

        clicked_sigs = set()

        for phase in ("tabs", "controls"):
            if len(clicks_log) >= max_clicks:
                break
            raw_items = cdp.eval_js(f"{discover_js}({json.dumps(phase)})")
            try:
                candidates = json.loads(raw_items or "[]")
            except ValueError:
                candidates = []

            for item in candidates:
                if len(clicks_log) >= max_clicks:
                    break
                sig = item.get("sig") or ""
                label = item.get("label") or sig
                el_id = item.get("id") or ""
                # Do not click our own Click-QA run buttons if testing live LocalHarness to avoid infinite recursion!
                if el_id.startswith("cqa") or "click-qa" in label.lower():
                    continue
                if sig in clicked_sigs:
                    continue
                if not allow_destructive and _is_dangerous_control(label, el_id):
                    continue
                clicked_sigs.add(sig)

                selector = f"#{el_id}" if el_id else f"[data-lh-qa-idx=\"{item['idx']}\"]"
                click_res = cdp.eval_js(
                    f"""(() => {{
                      const el = document.querySelector({json.dumps(selector)});
                      if (!el || el.disabled) return 'skipped';
                      const r = el.getBoundingClientRect();
                      if (r.width <= 0 || r.height <= 0) return 'hidden';
                      el.scrollIntoView({{block: 'center', inline: 'center'}});
                      el.click();
                      return 'clicked';
                    }})()"""
                )
                if click_res != "clicked":
                    continue

                time.sleep(delay_ms / 1000.0)
                trigger_desc = f"Клик {sig}" + (f" («{label}»)" if label and label not in sig else "")
                issues = _drain_Step_errors(trigger_desc)
                clicks_log.append({
                    "selector": selector,
                    "sig": sig,
                    "label": label,
                    "phase": phase,
                    "ok": len(issues) == 0,
                    "issues": issues,
                })

                # Close any modal dialog opened by the click so it doesn't trap focus
                cdp.eval_js(
                    """(() => {
                      document.querySelectorAll('dialog[open]').forEach((d) => { try { d.close(); } catch (_) {} });
                    })()"""
                )

                # When switching tabs in phase 1, also click up to 6 controls inside that newly revealed view!
                if phase == "tabs" and len(clicks_log) < max_clicks:
                    sub_raw = cdp.eval_js(f"{discover_js}('controls')")
                    try:
                        sub_cands = json.loads(sub_raw or "[]")
                    except ValueError:
                        sub_cands = []
                    sub_done = 0
                    for sub in sub_cands:
                        if len(clicks_log) >= max_clicks or sub_done >= 5:
                            break
                        s_sig = sub.get("sig") or ""
                        s_lbl = sub.get("label") or s_sig
                        s_id = sub.get("id") or ""
                        if s_id.startswith("cqa") or s_sig in clicked_sigs:
                            continue
                        if not allow_destructive and _is_dangerous_control(s_lbl, s_id):
                            continue
                        clicked_sigs.add(s_sig)
                        s_sel = f"#{s_id}" if s_id else f"[data-lh-qa-idx=\"{sub['idx']}\"]"
                        sr = cdp.eval_js(
                            f"""(() => {{
                              const el = document.querySelector({json.dumps(s_sel)});
                              if (!el || el.disabled) return 'skipped';
                              const r = el.getBoundingClientRect();
                              if (r.width <= 0 || r.height <= 0) return 'hidden';
                              el.click();
                              return 'clicked';
                            }})()"""
                        )
                        if sr != "clicked":
                            continue
                        sub_done += 1
                        time.sleep(delay_ms / 1000.0)
                        s_desc = f"Клик {s_sig}" + (f" («{s_lbl}»)" if s_lbl and s_lbl not in s_sig else "")
                        s_issues = _drain_Step_errors(s_desc)
                        clicks_log.append({
                            "selector": s_sel,
                            "sig": s_sig,
                            "label": s_lbl,
                            "phase": "tab_controls",
                            "ok": len(s_issues) == 0,
                            "issues": s_issues,
                        })
                        cdp.eval_js("document.querySelectorAll('dialog[open]').forEach((d)=>{try{d.close();}catch(_){}});")

        page_title = cdp.eval_js("document.title") or ""
        return {
            "ok": True,
            "url": target_url,
            "url_mode": resolved["mode"],
            "browser": os.path.basename(browser_bin),
            "headless": headless,
            "page_title": page_title,
            "clicks_count": len(clicks_log),
            "failed_clicks": sum(1 for c in clicks_log if not c["ok"]),
            "clicks": clicks_log,
            "bugs_count": len(bugs),
            "bugs": bugs,
            "duration_ms": max(1, int((time.time() - t0) * 1000)),
        }
    finally:
        if cdp is not None:
            cdp.close()
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except (OSError, subprocess.SubprocessError):
                with contextlib.suppress(OSError):
                    proc.kill()
        if ephemeral_srv is not None:
            with contextlib.suppress(OSError):
                ephemeral_srv.shutdown()
                ephemeral_srv.server_close()
        shutil.rmtree(profile_dir, ignore_errors=True)


# ---------------- Surgical Auto-Fixer (Deterministic + AI, Zero test.py) ----------------

def _atomic_write_text(abs_path, text):
    tmp = abs_path + ".lh_qa_tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    os.replace(tmp, abs_path)


def _fix_python_mutable_defaults(src):
    """Deterministically rewrite `def f(x=[]):` -> `def f(x=None):` + `if x is None: x = []`."""
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return src, 0
    lines = src.splitlines(keepends=True)
    edits = []  # (func_node, [(arg_name, literal_node, factory_src)])

    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not node.body:
            continue
        all_args = list(node.args.posonlyargs) + list(node.args.args)
        n_defs = len(node.args.defaults)
        paired = list(zip(all_args[-n_defs:], node.args.defaults)) if n_defs else []
        for kw_a, kw_d in zip(node.args.kwonlyargs, node.args.kw_defaults):
            if kw_d is not None:
                paired.append((kw_a, kw_d))
        muts = []
        for a_node, d_node in paired:
            if isinstance(d_node, ast.List) and not d_node.elts:
                muts.append((a_node.arg, d_node, "[]"))
            elif isinstance(d_node, ast.Dict) and not d_node.keys:
                muts.append((a_node.arg, d_node, "{}"))
            elif isinstance(d_node, ast.Set) and not d_node.elts:
                muts.append((a_node.arg, d_node, "set()"))
        if muts:
            edits.append((node, muts))

    if not edits:
        return src, 0

    # Apply bottom-up by line/col so offsets stay valid
    line_offsets = [0]
    for ln in lines:
        line_offsets.append(line_offsets[-1] + len(ln))

    def _abs_pos(lineno, col):
        return line_offsets[lineno - 1] + col

    replacements = []
    fixed_cnt = 0
    for fn_node, muts in edits:
        first_stmt = fn_node.body[0]
        # Skip docstring statement when inserting init guard
        insert_stmt = fn_node.body[1] if (
            len(fn_node.body) > 1
            and isinstance(first_stmt, ast.Expr)
            and isinstance(getattr(first_stmt, "value", None), ast.Constant)
            and isinstance(first_stmt.value.value, str)
        ) else first_stmt
        stmt_line = lines[insert_stmt.lineno - 1]
        indent = stmt_line[:len(stmt_line) - len(stmt_line.lstrip(" \t"))]
        # Only handle normal multi-line def bodies cleanly
        if insert_stmt.lineno == fn_node.lineno:
            continue
        guard_lines = "".join(f"{indent}if {aname} is None:\n{indent}    {aname} = {fsrc}\n" for aname, _dn, fsrc in muts)
        ins_pos = _abs_pos(insert_stmt.lineno, 0)
        replacements.append((ins_pos, ins_pos, guard_lines))
        for _aname, d_node, _fsrc in muts:
            if getattr(d_node, "end_lineno", None) is not None and getattr(d_node, "end_col_offset", None) is not None:
                s_p = _abs_pos(d_node.lineno, d_node.col_offset)
                e_p = _abs_pos(d_node.end_lineno, d_node.end_col_offset)
                replacements.append((s_p, e_p, "None"))
                fixed_cnt += 1

    replacements.sort(key=lambda r: (r[0], r[1]), reverse=True)
    out = src
    for s_p, e_p, rep in replacements:
        out = out[:s_p] + rep + out[e_p:]
    try:
        ast.parse(out)
        return out, fixed_cnt
    except SyntaxError:
        return src, 0


def _fix_python_assert_tuples(src):
    """Rewrite `assert (cond, msg)` -> `assert cond, msg` safely."""
    fixed = 0
    out_lines = []
    for line in src.splitlines():
        m = re.match(r"^(\s*)assert\s*\((.+,.+)\)\s*$", line)
        if m:
            candidate = f"{m.group(1)}assert {m.group(2)}"
            try:
                ast.parse(candidate.lstrip())
                out_lines.append(candidate)
                fixed += 1
                continue
            except SyntaxError:
                pass
        out_lines.append(line)
    if not fixed:
        return src, 0
    candidate_src = "\n".join(out_lines) + ("\n" if src.endswith("\n") else "")
    try:
        ast.parse(candidate_src)
        return candidate_src, fixed
    except SyntaxError:
        return src, 0


def _ai_surgical_fix_file(cfg, abs_path, rel_path, file_bugs, node_bin=""):
    """Ask configured LocalHarness LLM for a minimal JSON {find, replace} patch and validate syntax in memory."""
    try:
        from harness import llm as llm_mod
    except ImportError:
        return []

    try:
        original = _read_utf8(abs_path)
    except OSError:
        return []

    lines = original.splitlines()
    focus_snippets = []
    for b in file_bugs[:4]:
        ln = max(1, int(b.get("line") or 1))
        lo = max(1, ln - 25)
        hi = min(len(lines), ln + 25)
        numbered = "\n".join(f"{i}: {lines[i-1]}" for i in range(lo, hi + 1))
        focus_snippets.append(f"Баг ({b.get('category')} стр. {ln}): {b.get('title')}\nДетали: {b.get('detail', '')}\nКонтекст:\n{numbered}")

    prompt = (
        f"Исправь найденные баги в файле `{rel_path}` минимальной точечной заменой.\n"
        "СТРОГИЕ ПРАВИЛА:\n"
        "1. НЕ создавай никаких тестовых файлов (test.py и т.п.).\n"
        "2. Верни ТОЛЬКО валидный JSON-объект вида:\n"
        '{"patches": [{"find": "точный фрагмент из файла без номеров строк", "replace": "исправленный фрагмент", "reason": "что исправлено"}]}\n\n'
        + "\n\n---\n\n".join(focus_snippets)
    )

    try:
        client = llm_mod.LLM(cfg)
        resp = client.complete([
            {"role": "system", "content": "Ты — хирургический автофиксер кода. Отвечай строго одним JSON-объектом {\"patches\": [...]} без markdown-ограждений."},
            {"role": "user", "content": prompt},
        ], protocol="none")
        raw_txt = str((resp or {}).get("content") or "").strip()
    except (OSError, ValueError, RuntimeError, KeyError):
        return []

    m = re.search(r"\{[\s\S]*\}", raw_txt)
    if not m:
        return []
    try:
        parsed = json.loads(m.group(0))
    except ValueError:
        return []

    patches = parsed.get("patches") if isinstance(parsed, dict) else None
    if not isinstance(patches, list) or not patches:
        return []

    updated = original
    applied = []
    for p in patches:
        if not isinstance(p, dict):
            continue
        f_txt = str(p.get("find") or "")
        r_txt = str(p.get("replace") or "")
        if f_txt and f_txt != r_txt and f_txt in updated:
            updated = updated.replace(f_txt, r_txt, 1)
            applied.append({"file": rel_path, "method": "ai_patch", "reason": str(p.get("reason") or "AI surgical fix")[:180]})

    if not applied or updated == original:
        return []

    ext = os.path.splitext(rel_path)[1].lower()
    if ext == ".py":
        try:
            ast.parse(updated, filename=rel_path)
        except SyntaxError:
            return []
    elif ext == ".json":
        try:
            json.loads(updated)
        except ValueError:
            return []
    elif ext in (".js", ".mjs"):
        ok_js, _err = _validate_js_code_in_memory(node_bin, updated)
        if not ok_js:
            return []

    _atomic_write_text(abs_path, updated)
    return applied


def autofix_project_bugs(cfg, project_dir, bugs, use_ai=False):
    """Apply verified deterministic fixes (+ optional AI surgical patches) without creating test.py."""
    applied_fixes = []
    by_file = {}
    for b in bugs or []:
        f = str(b.get("file") or "").strip()
        if f:
            by_file.setdefault(f, []).append(b)

    node_bin = _find_node_bin()
    app_r = os.path.realpath(config_mod.app_root())
    is_lh_self = os.path.normcase(project_dir) == os.path.normcase(app_r)

    for rel_f, f_bugs in by_file.items():
        abs_f = os.path.realpath(os.path.join(project_dir, rel_f))
        if not abs_f.startswith(os.path.realpath(project_dir)) or not os.path.isfile(abs_f):
            continue
        cats = {b.get("category") for b in f_bugs}
        try:
            src = _read_utf8(abs_f)
        except OSError:
            continue

        cur = src
        # 1. JSON trailing comma / BOM fix
        if "json_trailing_comma" in cats:
            repaired = _strip_json_trailing_commas(cur)
            try:
                json.loads(repaired)
                cur = repaired
                applied_fixes.append({"file": rel_f, "method": "deterministic", "reason": "Удалены лишние запятые / BOM в JSON"})
            except ValueError:
                pass

        # 2. Python TabError normalization
        if "py_tab_error" in cats:
            detabbed = cur.expandtabs(4)
            try:
                ast.parse(detabbed, filename=rel_f)
                cur = detabbed
                applied_fixes.append({"file": rel_f, "method": "deterministic", "reason": "Смешанные табы и пробелы нормализованы до 4 пробелов"})
            except SyntaxError:
                pass

        # 3. Python mutable defaults
        if "py_mutable_default" in cats:
            cur2, n_mut = _fix_python_mutable_defaults(cur)
            if n_mut > 0:
                cur = cur2
                applied_fixes.append({"file": rel_f, "method": "deterministic", "reason": f"Исправлены изменяемые аргументы по умолчанию ({n_mut} шт.)"})

        # 4. Python assert-tuple bug
        if "py_assert_tuple" in cats:
            cur3, n_ast = _fix_python_assert_tuples(cur)
            if n_ast > 0:
                cur = cur3
                applied_fixes.append({"file": rel_f, "method": "deterministic", "reason": f"Исправлен ложный assert-кортеж ({n_ast} шт.)"})

        if cur != src:
            _atomic_write_text(abs_f, cur)
            if is_lh_self and rel_f.startswith("webui/"):
                mirror = os.path.join(project_dir, "harness", rel_f)
                if os.path.isdir(os.path.dirname(mirror)):
                    _atomic_write_text(mirror, cur)

        # 5. Optional AI surgical fixes for remaining bugs in this file
        if use_ai:
            remaining = [b for b in f_bugs if b.get("fixable") == "ai"]
            if remaining:
                ai_done = _ai_surgical_fix_file(cfg, abs_f, rel_f, remaining, node_bin=node_bin)
                if ai_done:
                    applied_fixes.extend(ai_done)
                    if is_lh_self and rel_f.startswith("webui/"):
                        mirror = os.path.join(project_dir, "harness", rel_f)
                        if os.path.isdir(os.path.dirname(mirror)):
                            shutil.copyfile(abs_f, mirror)

    return applied_fixes


# ---------------- Plugin Tool Entrypoints ----------------

def _tool_scan_project(cfg, args):
    project_dir = _resolve_project_dir(cfg, (args or {}).get("path") or "")
    if not os.path.isdir(project_dir):
        return {"ok": False, "error": f"Папка проекта не найдена: {project_dir}"}
    before_tests = _snapshot_test_files(project_dir)
    res = scan_project_in_memory(project_dir)
    after_tests = _snapshot_test_files(project_dir)
    res["project_dir"] = project_dir
    res["created_test_files"] = sorted(after_tests - before_tests)
    with _LOCK:
        _LAST_REPORT.update({"project_dir": project_dir, "scan": res, "updated_at": int(time.time())})
    return res


def _tool_click_test(cfg, args):
    project_dir = _resolve_project_dir(cfg, (args or {}).get("path") or "")
    if not os.path.isdir(project_dir):
        return {"ok": False, "error": f"Папка проекта не найдена: {project_dir}"}
    before_tests = _snapshot_test_files(project_dir)
    res = click_test_project(cfg, args=args)
    after_tests = _snapshot_test_files(project_dir)
    res["project_dir"] = project_dir
    res["created_test_files"] = sorted(after_tests - before_tests)
    with _LOCK:
        _LAST_REPORT.update({"project_dir": project_dir, "clicks": res, "updated_at": int(time.time())})
    return res


def _tool_autofix(cfg, args):
    args = dict(args or {})
    project_dir = _resolve_project_dir(cfg, args.get("path") or "")
    if not os.path.isdir(project_dir):
        return {"ok": False, "error": f"Папка проекта не найдена: {project_dir}"}
    use_ai = bool(args.get("use_ai", False))
    before_tests = _snapshot_test_files(project_dir)
    initial_scan = scan_project_in_memory(project_dir)
    bugs = list(initial_scan.get("bugs") or [])
    with _LOCK:
        prev_clicks = (_LAST_REPORT.get("clicks") or {}).get("bugs") or []
        if _LAST_REPORT.get("project_dir") == project_dir:
            bugs.extend(prev_clicks)
    fixes = autofix_project_bugs(cfg, project_dir, bugs, use_ai=use_ai)
    after_scan = scan_project_in_memory(project_dir)
    after_tests = _snapshot_test_files(project_dir)
    return {
        "ok": True,
        "project_dir": project_dir,
        "fixes_applied": len(fixes),
        "fixes": fixes,
        "bugs_before": len(bugs),
        "bugs_after": after_scan["bugs_count"],
        "remaining_bugs": after_scan["bugs"],
        "created_test_files": sorted(after_tests - before_tests),
    }


def _tool_full_check(cfg, args):
    """Full 1-click cycle: in-memory scan + live browser click-crawl + autofix + re-verify (zero test.py!)."""
    args = dict(args or {})
    ps = _plugin_settings(cfg)
    project_dir = _resolve_project_dir(cfg, args.get("path") or "")
    if not os.path.isdir(project_dir):
        return {"ok": False, "error": f"Папка проекта не найдена: {project_dir}"}

    auto_fix = bool(args["auto_fix"]) if "auto_fix" in args else bool(ps.get("auto_fix_default", True))
    use_ai = bool(args.get("use_ai", False))
    t0 = time.time()
    before_tests = _snapshot_test_files(project_dir)

    scan1 = scan_project_in_memory(project_dir)
    click1 = click_test_project(cfg, args=args)
    all_bugs = list(click1.get("bugs") or []) + list(scan1.get("bugs") or [])

    fixes = []
    final_scan = scan1
    final_click = click1
    if auto_fix and all_bugs:
        fixes = autofix_project_bugs(cfg, project_dir, all_bugs, use_ai=use_ai)
        if fixes:
            final_scan = scan_project_in_memory(project_dir)
            if not click1.get("skipped") and click1.get("ok"):
                final_click = click_test_project(cfg, args=args)

    final_bugs = list(final_click.get("bugs") or []) + list(final_scan.get("bugs") or [])
    after_tests = _snapshot_test_files(project_dir)
    created_tests = sorted(after_tests - before_tests)

    report = {
        "ok": True,
        "project_dir": project_dir,
        "url": final_click.get("url") or "",
        "url_mode": final_click.get("url_mode") or "",
        "browser": final_click.get("browser") or "",
        "files_scanned": final_scan.get("files_scanned") or {},
        "clicks_count": int(final_click.get("clicks_count") or 0),
        "failed_clicks": int(final_click.get("failed_clicks") or 0),
        "clicks": final_click.get("clicks") or [],
        "bugs_found_initial": len(all_bugs),
        "fixes_applied": len(fixes),
        "fixes": fixes,
        "bugs_remaining": len(final_bugs),
        "bugs": final_bugs,
        "created_test_files": created_tests,
        "zero_test_files_verified": len(created_tests) == 0,
        "duration_ms": max(1, int((time.time() - t0) * 1000)),
    }
    with _LOCK:
        _LAST_REPORT.clear()
        _LAST_REPORT.update({"project_dir": project_dir, "full": report, "scan": final_scan, "clicks": final_click, "updated_at": int(time.time())})
    return report


def get_last_report():
    with _LOCK:
        return dict(_LAST_REPORT) if _LAST_REPORT else {}


TOOLS = [
    {
        "name": "qa_full_check",
        "desc": "Полная проверка всего проекта кликами в реальном браузере + глубокий анализ кода в памяти + автоисправление багов БЕЗ создания test.py",
        "params": {
            "path": ("string?", "путь к папке проекта (по умолчанию активное рабочее пространство)"),
            "url": ("string?", "URL запущенного приложения (пусто = автоопределение или временный сервер)"),
            "headless": ("bool?", "скрытый браузер true/false (false — показать живые клики на экране)"),
            "max_clicks": ("number?", "максимум кликов по вкладкам и кнопкам (по умолчанию 55)"),
            "auto_fix": ("bool?", "автоматически исправлять найденные баги (по умолчанию true)"),
            "use_ai": ("bool?", "использовать LLM для хирургического патча сложных багов (по умолчанию false)"),
        },
        "required": [],
        "fn": _tool_full_check,
    },
    {
        "name": "qa_click_test",
        "desc": "Живой проклик всех вкладок, кнопок и форм веб-интерфейса через Chrome/Edge CDP с перехватом JS-ошибок, Promise и HTTP 4xx/5xx (без создания test.py)",
        "params": {
            "path": ("string?", "путь к проекту"),
            "url": ("string?", "URL страницы для проклика"),
            "headless": ("bool?", "скрытый режим браузера (false = показать клики в окне)"),
            "max_clicks": ("number?", "лимит кликов (по умолчанию 55)"),
        },
        "required": [],
        "fn": _tool_click_test,
    },
    {
        "name": "qa_scan_project",
        "desc": "Глубокий скан всего проекта строго в памяти без создания test.py: Python AST-баги, JS синтаксис, дубли HTML id, битые DOM #id и маршруты /api/*",
        "params": {
            "path": ("string?", "путь к проекту (по умолчанию активное рабочее пространство)"),
        },
        "required": [],
        "fn": _tool_scan_project,
    },
    {
        "name": "qa_autofix",
        "desc": "Хирургическое автоисправление найденных багов проекта с проверкой синтаксиса в памяти без создания test.py",
        "params": {
            "path": ("string?", "путь к проекту"),
            "use_ai": ("bool?", "разрешить LLM-патч для сложных багов (по умолчанию false)"),
        },
        "required": [],
        "fn": _tool_autofix,
    },
]
