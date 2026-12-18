"""GPU thermal monitoring, token pacing (throttling), and emergency cooldown/unload."""
import atexit
import json
import os
import shutil
import subprocess
import threading
import time

NO_WINDOW = 0x08000000 if os.name == "nt" else 0

_THERMAL_CACHE = {
    "at": 0.0,
    "value": None,
    "lock": threading.Lock(),
    "simulated_temp": None,
}
_THERMAL_TTL = 1.0  # Cache duration for sensor queries
_SENSOR_QUERY_LOCK = threading.Lock()
_SMI_PATH = shutil.which("nvidia-smi") or shutil.which("nvidia-smi.exe") or ""
_SMI_STREAM = {"proc": None, "thread": None, "stop": threading.Event(), "lock": threading.Lock()}


def _parse_smi_csv_line(line):
    parts = [p.strip() for p in line.split(",")]
    if len(parts) < 2:
        return None
    row = {
        "has_gpu": True,
        "gpu_name": parts[0],
        "temp_c": None,
        "utilization_pct": None,
        "vram_used_mb": 0.0,
        "vram_total_mb": 0.0,
        "fan_speed": None,
        "power_w": None,
        "simulated": False,
    }
    try:
        row["temp_c"] = int(float(parts[1]))
    except (ValueError, TypeError):
        pass
    if len(parts) >= 3:
        try:
            row["utilization_pct"] = int(float(parts[2]))
        except (ValueError, TypeError):
            pass
    if len(parts) >= 5:
        try:
            row["vram_used_mb"] = round(float(parts[3]), 1)
            row["vram_total_mb"] = round(float(parts[4]), 1)
        except (ValueError, TypeError):
            pass
    if len(parts) >= 6:
        fan_raw = parts[5].strip()
        if fan_raw and not fan_raw.startswith("[") and "N/A" not in fan_raw:
            try:
                row["fan_speed"] = int(float(fan_raw))
            except (ValueError, TypeError):
                row["fan_speed"] = fan_raw
    if len(parts) >= 7:
        pwr_raw = parts[6].strip()
        if pwr_raw and not pwr_raw.startswith("[") and "N/A" not in pwr_raw:
            try:
                row["power_w"] = round(float(pwr_raw), 1)
            except (ValueError, TypeError):
                pass
    return row


def start_sensor_stream(interval_ms=2000):
    """Keep a single persistent `nvidia-smi --loop-ms` reader alive so telemetry causes 0 process spawns."""
    smi = _SMI_PATH or shutil.which("nvidia-smi") or shutil.which("nvidia-smi.exe")
    if not smi:
        return False
    with _SMI_STREAM["lock"]:
        t = _SMI_STREAM["thread"]
        if t is not None and t.is_alive():
            return True
        _SMI_STREAM["stop"].clear()

        def _reader():
            cmd = [
                smi,
                "--query-gpu=name,temperature.gpu,utilization.gpu,memory.used,memory.total,fan.speed,power.draw",
                "--format=csv,noheader,nounits",
                f"--loop-ms={max(500, int(interval_ms))}",
            ]
            while not _SMI_STREAM["stop"].is_set():
                proc = None
                try:
                    proc = subprocess.Popen(
                        cmd,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        bufsize=1,
                        creationflags=NO_WINDOW,
                    )
                    with _SMI_STREAM["lock"]:
                        _SMI_STREAM["proc"] = proc
                    for raw_ln in proc.stdout:
                        if _SMI_STREAM["stop"].is_set():
                            break
                        ln = raw_ln.strip()
                        if not ln:
                            continue
                        row = _parse_smi_csv_line(ln)
                        if row is not None:
                            with _THERMAL_CACHE["lock"]:
                                cur = _THERMAL_CACHE["value"]
                                if cur is None or not cur.get("has_gpu") or row["vram_total_mb"] >= cur.get("vram_total_mb", 0):
                                    _THERMAL_CACHE["value"] = row
                                    _THERMAL_CACHE["at"] = time.monotonic()
                except Exception:
                    pass
                finally:
                    if proc is not None and proc.poll() is None:
                        try:
                            proc.terminate()
                        except Exception:
                            pass
                if not _SMI_STREAM["stop"].is_set():
                    _SMI_STREAM["stop"].wait(3.0)

        th = threading.Thread(target=_reader, daemon=True, name="nvidia-smi-stream")
        _SMI_STREAM["thread"] = th
        th.start()
        return True


def stop_sensor_stream():
    _SMI_STREAM["stop"].set()
    with _SMI_STREAM["lock"]:
        proc = _SMI_STREAM["proc"]
        _SMI_STREAM["proc"] = None
        th = _SMI_STREAM["thread"]
        _SMI_STREAM["thread"] = None
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=1.5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    if th is not None and th is not threading.current_thread():
        th.join(timeout=1.5)


atexit.register(stop_sensor_stream)

_COOLDOWN_STATE = {
    "active": False,
    "started_at": 0.0,
    "duration": 180,
    "target_temp": 70,
    "initial_temp": None,
    "completed": False,
}
_COOLDOWN_LOCK = threading.Lock()


def set_simulated_temp(temp_c):
    """Sets a simulated GPU temperature for testing/demonstration, or None to reset."""
    with _THERMAL_CACHE["lock"]:
        _THERMAL_CACHE["simulated_temp"] = int(temp_c) if temp_c is not None else None
        _THERMAL_CACHE["at"] = 0.0  # Invalidate cache
        _THERMAL_CACHE["value"] = None


def get_simulated_temp():
    with _THERMAL_CACHE["lock"]:
        return _THERMAL_CACHE["simulated_temp"]


def read_gpu_sensors(force=False):
    """Queries hardware sensors (nvidia-smi or fallbacks) with thread-safe caching."""
    with _THERMAL_CACHE["lock"]:
        if (not force and _THERMAL_CACHE["value"] is not None
                and time.monotonic() - _THERMAL_CACHE["at"] < _THERMAL_TTL):
            return _sensor_snapshot()

    # Dashboard, token streaming and HTTP status requests share one sensor query.
    # Recheck after waiting: another thread may have already refreshed the cache.
    with _SENSOR_QUERY_LOCK:
        with _THERMAL_CACHE["lock"]:
            if (not force and _THERMAL_CACHE["value"] is not None
                    and time.monotonic() - _THERMAL_CACHE["at"] < _THERMAL_TTL):
                return _sensor_snapshot()
        data = _query_gpu_sensors()
        with _THERMAL_CACHE["lock"]:
            _THERMAL_CACHE["value"] = data
            _THERMAL_CACHE["at"] = time.monotonic()
            return _sensor_snapshot()


def _sensor_snapshot():
    """Copy cached values with the simulation override; caller holds the cache lock."""
    data = dict(_THERMAL_CACHE["value"])
    sim = _THERMAL_CACHE["simulated_temp"]
    if sim is not None:
        data["temp_c"] = sim
        data["simulated"] = True
        if not data["has_gpu"]:
            data["has_gpu"] = True
            data["gpu_name"] = "Simulated GPU"
    return data


def _query_gpu_sensors():
    """Run hardware tools once; synchronization and simulation are handled above."""
    data = {
        "has_gpu": False,
        "gpu_name": "",
        "temp_c": None,
        "utilization_pct": None,
        "vram_used_mb": 0.0,
        "vram_total_mb": 0.0,
        "fan_speed": None,
        "power_w": None,
        "simulated": False,
    }

    # 1. Try NVIDIA-SMI (supports multi-GPU: picks the primary discrete GPU with highest VRAM/load)
    smi = shutil.which("nvidia-smi") or shutil.which("nvidia-smi.exe")
    if smi:
        try:
            cmd = [
                smi,
                "--query-gpu=name,temperature.gpu,utilization.gpu,memory.used,memory.total,fan.speed,power.draw",
                "--format=csv,noheader,nounits"
            ]
            proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=2.5, creationflags=NO_WINDOW)
            if proc.returncode == 0 and proc.stdout:
                lines = [ln.strip() for ln in proc.stdout.decode("utf-8", "replace").strip().splitlines() if ln.strip()]
                best = None
                for line in lines:
                    parts = [p.strip() for p in line.split(",")]
                    if len(parts) < 2:
                        continue
                    row = {
                        "has_gpu": True,
                        "gpu_name": parts[0],
                        "temp_c": None,
                        "utilization_pct": None,
                        "vram_used_mb": 0.0,
                        "vram_total_mb": 0.0,
                        "fan_speed": None,
                        "power_w": None,
                        "simulated": False,
                    }
                    try:
                        row["temp_c"] = int(float(parts[1]))
                    except (ValueError, TypeError):
                        pass
                    if len(parts) >= 3:
                        try:
                            row["utilization_pct"] = int(float(parts[2]))
                        except (ValueError, TypeError):
                            pass
                    if len(parts) >= 5:
                        try:
                            row["vram_used_mb"] = round(float(parts[3]), 1)
                            row["vram_total_mb"] = round(float(parts[4]), 1)
                        except (ValueError, TypeError):
                            pass
                    if len(parts) >= 6:
                        fan_raw = parts[5].strip()
                        if fan_raw and not fan_raw.startswith("[") and "N/A" not in fan_raw:
                            try:
                                row["fan_speed"] = int(float(fan_raw))
                            except (ValueError, TypeError):
                                row["fan_speed"] = fan_raw
                    if len(parts) >= 7:
                        pwr_raw = parts[6].strip()
                        if pwr_raw and not pwr_raw.startswith("[") and "N/A" not in pwr_raw:
                            try:
                                row["power_w"] = round(float(pwr_raw), 1)
                            except (ValueError, TypeError):
                                pass
                    if best is None or (row["vram_total_mb"], row["utilization_pct"] or 0, row["temp_c"] or 0) > (
                        best["vram_total_mb"], best["utilization_pct"] or 0, best["temp_c"] or 0
                    ):
                        best = row
                if best is not None:
                    data = best
        except Exception:
            pass

    # 2. AMD rocm-smi fallback if NVIDIA not present
    if not data["has_gpu"]:
        rocm = shutil.which("rocm-smi")
        if rocm:
            try:
                cmd = [rocm, "--showtemp", "--json"]
                proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=2.5, creationflags=NO_WINDOW)
                if proc.returncode == 0 and proc.stdout:
                    parsed = json.loads(proc.stdout.decode("utf-8", "replace"))
                    for _card, vals in parsed.items():
                        if isinstance(vals, dict):
                            for k, v in vals.items():
                                if "Temperature" in k:
                                    try:
                                        data["temp_c"] = int(float(v))
                                        data["has_gpu"] = True
                                        data["gpu_name"] = "AMD Radeon GPU"
                                        break
                                    except (ValueError, TypeError):
                                        pass
            except Exception:
                pass

    return data


def get_cached_thermal(cfg=None):
    """Returns calculated thermal status (using cached sensors)."""
    return get_thermal_status(cfg=cfg, force=False)


def _live_cfg(cfg=None):
    """Возвращает свежий конфиг, чтобы включение тихого режима и смена макс. температуры
    действовали мгновенно прямо во время работы цели или генерации."""
    try:
        from . import config as config_mod
        live = config_mod.load()
        if isinstance(cfg, dict) and cfg:
            merged = dict(live)
            # Если caller явно передал тестовые значения (например в unit-тестах), сохраняем их,
            # но даём приоритет live-конфигу только если cfg не переопределяет quiet_*
            for k, v in cfg.items():
                if k not in merged or v != merged.get(k):
                    merged[k] = v
            return merged
        return live
    except Exception:
        return cfg if isinstance(cfg, dict) else {}


_QUIET_CAP_AT = 0.0


def get_thermal_status(cfg=None, force=False):
    """Calculates full thermal status, status label, throttling state, quiet-bg mode, and cooldown info."""
    cfg = cfg or {}
    sensor = read_gpu_sensors(force=force)
    temp_c = sensor.get("temp_c")

    enabled = cfg.get("gpu_thermal_enabled", True)
    warn_th = int(cfg.get("gpu_temp_warn", 80))
    throttle_th = int(cfg.get("gpu_temp_throttle", 85))
    critical_th = int(cfg.get("gpu_temp_critical", 95))
    target_th = int(cfg.get("gpu_target_temp", 70))
    duration_cfg = int(cfg.get("gpu_cooldown_duration", 180))

    quiet_mode = bool(cfg.get("quiet_bg_mode", False))
    try:
        quiet_max = max(45, min(90, int(cfg.get("quiet_max_temp", 68) or 68)))
    except (TypeError, ValueError):
        quiet_max = 68
    try:
        quiet_max_load = max(10, min(100, int(cfg.get("quiet_max_load", 40) or 40)))
    except (TypeError, ValueError):
        quiet_max_load = 40
    quiet_resume = max(40, quiet_max - 5)
    quiet_pause_needed = False

    status = "normal"
    status_label = "Норма"
    throttle_active = False
    throttle_delay = 0.0
    cooldown_recommended = False
    message = "Температура видеокарты в норме."

    if quiet_mode:
        # Базовая плавная задержка токенов исходя из выбранной пользователем макс. нагрузки (10–100%)
        load_base_delay = round(max(0.0, (100 - quiet_max_load) / 100.0 * 0.16), 3)
        gpu_util = sensor.get("utilization_pct")
        load_excess_delay = 0.0
        if gpu_util is not None and gpu_util > quiet_max_load:
            load_excess_delay = round(min(0.22, (gpu_util - quiet_max_load) / 100.0 * 0.25), 3)
        load_delay = round(min(0.35, load_base_delay + load_excess_delay), 3)

        # Тихий фоновый режим: плавная неспешная работа, ПК не греется, авто-пауза при >= quiet_max
        if not sensor.get("has_gpu") or temp_c is None:
            status = "quiet_ok"
            status_label = "❄️ Тихий фон (≤%d°C · %d%%)" % (quiet_max, quiet_max_load)
            throttle_active = load_delay > 0
            throttle_delay = max(0.04, load_delay) if quiet_max_load < 100 else 0.0
            message = "Тихий фоновый режим активен (лимит нагрузки %d%%, датчик GPU не найден)." % quiet_max_load
        elif temp_c >= critical_th:
            status = "critical"
            status_label = "🔥 Перегрев (%d°C)" % temp_c
            cooldown_recommended = True
            quiet_pause_needed = True
            throttle_active = True
            throttle_delay = 0.35
            message = "Критическая температура GPU (%d°C)! Авто-пауза охлаждения до %d°C." % (temp_c, quiet_resume)
        elif temp_c >= quiet_max:
            status = "quiet_pause"
            status_label = "❄️ Охлаждение (%d°C > %d°C)" % (temp_c, quiet_max)
            quiet_pause_needed = True
            throttle_active = True
            throttle_delay = max(0.30, load_delay)
            message = "Тихий режим: %d°C ≥ лимита %d°C. Пауза до охлаждения ниже %d°C." % (temp_c, quiet_max, quiet_resume)
        elif temp_c >= (quiet_max - 5):
            status = "quiet_warm"
            status_label = "❄️ Тихий (%d°C / %d°C · %d%%)" % (temp_c, quiet_max, quiet_max_load)
            throttle_active = True
            throttle_delay = round(min(0.35, max(0.14, load_delay + 0.05)), 3)
            message = "Тихий режим: %d°C близко к лимиту %d°C (нагрузка ≤%d%%) — снижаю темп." % (temp_c, quiet_max, quiet_max_load)
        else:
            status = "quiet_ok"
            status_label = "❄️ Тихий (%d°C / %d°C · %d%%)" % (temp_c, quiet_max, quiet_max_load)
            throttle_active = load_delay > 0
            throttle_delay = load_delay
            if gpu_util is not None and gpu_util > quiet_max_load:
                message = "Тихий режим: нагрузка GPU %d%% > лимита %d%% — плавно сбавляю темп (%d°C / %d°C)." % (
                    gpu_util, quiet_max_load, temp_c, quiet_max
                )
            else:
                message = "Тихий фоновый режим: %d°C (лимит %d°C, нагрузка ≤%d%%). ПК работает тихо и холодно." % (
                    temp_c, quiet_max, quiet_max_load
                )
    elif not sensor.get("has_gpu") or temp_c is None:
        status = "no_sensor"
        status_label = "Датчик не обнаружен"
        message = "Датчик температуры видеокарты не обнаружен или GPU не установлена."
    elif temp_c < warn_th:
        status = "normal"
        status_label = "Норма (%d°C)" % temp_c
        message = "Температура видеокарты в норме (%d°C)." % temp_c
    elif warn_th <= temp_c < throttle_th:
        status = "warm"
        status_label = "Повышенная (%d°C)" % temp_c
        message = "Повышенная температура GPU (%d°C). Нагрузка возрастает." % temp_c
    elif throttle_th <= temp_c < critical_th:
        status = "hot"
        status_label = "Троттлинг (%d°C)" % temp_c
        if enabled:
            throttle_active = True
            excess = temp_c - throttle_th
            # Delay scales from ~0.035s up to ~0.15s
            throttle_delay = round(min(0.20, 0.035 + (excess * 0.012)), 3)
            message = "Высокая температура GPU (%d°C). Скорость токенов снижена для охлаждения чипа." % temp_c
        else:
            message = "Высокая температура GPU (%d°C). Термо-троттлинг отключён в настройках." % temp_c
    else:  # temp_c >= critical_th (e.g. 95°C / 100°C+)
        status = "critical"
        status_label = "Критический перегрев (%d°C)" % temp_c
        cooldown_recommended = True
        if enabled:
            throttle_active = True
            excess = max(0, temp_c - critical_th)
            throttle_delay = round(min(0.35, 0.18 + (excess * 0.015)), 3)
        message = "Экстремальная температура GPU (%d°C)! Опасность перегрева. Рекомендуется выгрузить модель." % temp_c

    cooldown_info = get_cooldown_status(cfg)

    return {
        "has_gpu": sensor.get("has_gpu", False),
        "gpu_name": sensor.get("gpu_name", ""),
        "temp_c": temp_c,
        "utilization_pct": sensor.get("utilization_pct"),
        "vram_used_mb": sensor.get("vram_used_mb"),
        "vram_total_mb": sensor.get("vram_total_mb"),
        "fan_speed": sensor.get("fan_speed"),
        "power_w": sensor.get("power_w"),
        "simulated": sensor.get("simulated", False),
        "status": status,
        "status_label": status_label,
        "throttle_active": throttle_active,
        "throttle_delay": throttle_delay,
        "cooldown_recommended": cooldown_recommended,
        "quiet_mode": quiet_mode,
        "quiet_max_temp": quiet_max,
        "quiet_max_load": quiet_max_load,
        "quiet_resume_temp": quiet_resume,
        "quiet_pause_needed": quiet_pause_needed,
        "message": message,
        "cooldown": cooldown_info,
        "thresholds": {
            "enabled": enabled,
            "warn": warn_th,
            "throttle": throttle_th,
            "critical": critical_th,
            "target": target_th,
            "duration": duration_cfg,
            "quiet_bg_mode": quiet_mode,
            "quiet_max_temp": quiet_max,
            "quiet_max_load": quiet_max_load,
        }
    }


def get_stream_delay(cfg=None):
    """Calculates stream pacing delay in seconds during token generation."""
    try:
        st = get_thermal_status(_live_cfg(cfg))
        if st.get("throttle_active"):
            return float(st.get("throttle_delay", 0.0))
    except Exception:
        pass
    return 0.0


def wait_for_quiet_thermal(cfg=None, bridge=None, stop_event=None):
    """В тихом фоновом режиме следит за выбранной пользователем максимальной температурой:
    - держит пониженный приоритет/CPU cap для llama-server;
    - при приближении к порогу делает мягкую паузу 1.5с;
    - при достижении/превышении порога ставит авто-паузу, пока GPU не остынет на 5°C.
    Возвращает True если была термопауза, False иначе."""
    global _QUIET_CAP_AT
    live = _live_cfg(cfg)
    if not live.get("quiet_bg_mode"):
        return False

    q_load = max(10, min(100, int(live.get("quiet_max_load", 40) or 40)))
    # Раз в 15 секунд мягко подтверждаем выбранный лимит CPU affinity и приоритет для llama-server
    now = time.monotonic()
    if now - _QUIET_CAP_AT > 15.0:
        _QUIET_CAP_AT = now
        try:
            from . import lms as lms_mod
            lms_mod.enforce_cpu_cap(q_load)
        except Exception:
            pass

    st = get_thermal_status(live, force=True)
    temp_c = st.get("temp_c")
    gpu_util = st.get("utilization_pct")
    q_max = st.get("quiet_max_temp", 68)
    q_resume = st.get("quiet_resume_temp", max(40, q_max - 5))

    # Пауза-передышка между шагами, пропорциональная лимиту нагрузки
    step_rest = max(0.0, (100 - q_load) / 100.0 * 2.5)
    if gpu_util is not None and gpu_util > q_load:
        step_rest = min(4.0, step_rest + ((gpu_util - q_load) / 100.0 * 2.0))

    if temp_c is None:
        if step_rest > 0.1:
            if stop_event:
                stop_event.wait(step_rest)
            else:
                time.sleep(step_rest)
        return False

    if temp_c < q_max:
        pause_s = max(step_rest, 2.0) if temp_c >= (q_max - 5) else step_rest
        if pause_s > 0.1:
            if stop_event:
                stop_event.wait(pause_s)
            else:
                time.sleep(pause_s)
        return False

    # Температура достигла или превысила выбранный пользователем максимум -> авто-пауза охлаждения
    if bridge is not None:
        try:
            bridge.emit({
                "type": "notice",
                "text": "❄️ Тихий режим: %d°C ≥ %d°C — пауза охлаждения, жду снижения до %d°C…" % (temp_c, q_max, q_resume),
                "thermal": st,
            })
        except Exception:
            pass

    waited = 0
    while True:
        if stop_event and stop_event.is_set():
            return True
        if stop_event:
            if stop_event.wait(2.0):
                return True
        else:
            time.sleep(2.0)
        waited += 2
        live = _live_cfg(cfg)
        if not live.get("quiet_bg_mode"):
            if bridge is not None:
                try:
                    bridge.emit({"type": "notice", "text": "Тихий режим выключен — продолжаю работу."})
                except Exception:
                    pass
            return True
        st = get_thermal_status(live, force=True)
        cur_t = st.get("temp_c")
        q_max = st.get("quiet_max_temp", 68)
        q_resume = st.get("quiet_resume_temp", max(40, q_max - 5))
        if cur_t is None or cur_t <= q_resume:
            if bridge is not None:
                try:
                    bridge.emit({
                        "type": "notice",
                        "text": "❄️ Остыло до %s°C (≤ %d°C) — продолжаю работу в тихом режиме." % (
                            cur_t if cur_t is not None else "?", q_resume
                        ),
                        "thermal": st,
                    })
                except Exception:
                    pass
            return True
        if waited % 20 == 0 and bridge is not None:
            try:
                bridge.emit({
                    "type": "notice",
                    "text": "❄️ Охлаждение: сейчас %d°C, жду %d°C (%dс)…" % (cur_t, q_resume, waited),
                    "thermal": st,
                })
            except Exception:
                pass


def unload_model(cfg=None):
    """Unloads active models from GPU memory (supporting both LM Studio and Ollama)."""
    cfg = cfg or {}
    provider = cfg.get("provider", "lmstudio")
    results = {"ok": True, "provider": provider, "actions": []}

    # 1. LM Studio
    try:
        from . import lms as lms_mod
        lms_mod.invalidate()
        cli = lms_mod.cli_path(cfg)
        if cli and os.path.exists(cli):
            cmd = [cli, "unload", "--all"]
            proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=10, creationflags=NO_WINDOW)
            results["actions"].append({
                "target": "lmstudio",
                "code": proc.returncode,
                "stdout": proc.stdout.decode("utf-8", "replace").strip(),
            })
    except Exception as exc:
        results["actions"].append({"target": "lmstudio", "error": str(exc)})

    # 2. Ollama
    try:
        prov = (cfg.get("providers") or {}).get("ollama") or {}
        base_url = prov.get("base_url") or "http://127.0.0.1:11434/v1"
        root = base_url.rstrip("/")
        if root.endswith("/v1"):
            root = root[:-3].rstrip("/")
        import urllib.request
        req = urllib.request.Request(root + "/api/ps", headers={"User-Agent": "LocalHarness"})
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            for m in (data.get("models") or []):
                name = m.get("name") or m.get("model")
                if name:
                    un_req = urllib.request.Request(
                        root + "/api/generate",
                        data=json.dumps({"model": name, "keep_alive": 0}).encode("utf-8"),
                        headers={"Content-Type": "application/json", "User-Agent": "LocalHarness"},
                        method="POST"
                    )
                    with urllib.request.urlopen(un_req, timeout=2.5):
                        results["actions"].append({"target": "ollama", "model": name, "status": "unloaded"})
    except Exception:
        pass

    return results


def start_cooldown(duration=None, target_temp=None, unload=True, cfg=None):
    """Initiates an emergency or manual cooldown cycle."""
    cfg = cfg or {}
    if duration is None:
        duration = int(cfg.get("gpu_cooldown_duration", 180))
    if target_temp is None:
        target_temp = int(cfg.get("gpu_target_temp", 70))

    cur = get_thermal_status(cfg, force=True)
    initial_temp = cur.get("temp_c")

    unload_res = None
    if unload:
        unload_res = unload_model(cfg)

    with _COOLDOWN_LOCK:
        _COOLDOWN_STATE.update({
            "active": True,
            "started_at": time.time(),
            "duration": max(30, int(duration)),
            "target_temp": int(target_temp),
            "initial_temp": initial_temp,
            "completed": False,
        })

    status = get_cooldown_status(cfg)
    status["unload_result"] = unload_res
    return status


def cancel_cooldown():
    """Cancels active cooldown."""
    with _COOLDOWN_LOCK:
        _COOLDOWN_STATE["active"] = False
        _COOLDOWN_STATE["completed"] = False
        return dict(_COOLDOWN_STATE)


def get_cooldown_status(cfg=None):
    """Returns dynamic cooldown timer, remaining seconds, and target temperature."""
    with _COOLDOWN_LOCK:
        if not _COOLDOWN_STATE["active"]:
            return dict(_COOLDOWN_STATE)

        elapsed = time.time() - _COOLDOWN_STATE["started_at"]
        duration = _COOLDOWN_STATE["duration"]
        remaining = max(0, int(duration - elapsed))

        sensor = read_gpu_sensors(force=False)
        cur_temp = sensor.get("temp_c")

        completed = False
        # If timer finished OR temperature dropped below target after at least 10s
        if remaining <= 0:
            completed = True
        elif cur_temp is not None and cur_temp <= _COOLDOWN_STATE["target_temp"] and elapsed >= 10:
            completed = True

        if completed:
            _COOLDOWN_STATE["completed"] = True
            _COOLDOWN_STATE["active"] = False

        return {
            "active": _COOLDOWN_STATE["active"],
            "completed": _COOLDOWN_STATE["completed"],
            "started_at": _COOLDOWN_STATE["started_at"],
            "duration": duration,
            "remaining": remaining,
            "elapsed": int(elapsed),
            "target_temp": _COOLDOWN_STATE["target_temp"],
            "initial_temp": _COOLDOWN_STATE["initial_temp"],
            "current_temp": cur_temp,
        }
