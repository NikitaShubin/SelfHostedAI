#!/usr/bin/env python3
# Скрипт мониторинга ресурсов системы и контейнера Ollama
# ВЕРСИЯ С ИСПРАВЛЕННЫМИ RAM/CPU/GPU МЕТРИКАМИ

import os
import re
import time
import threading
import urllib.request
from collections import deque
from datetime import datetime
import logging
import json
import subprocess

import psutil

try:
    import pynvml  # type: ignore[import-untyped]

    NVIDIA_AVAILABLE = True
except ImportError:
    NVIDIA_AVAILABLE = False

from flask import Flask, render_template, jsonify, send_file, abort

# Путь к корневому сертификату CA (монтируется из хоста в /workspace через docker-compose)
CA_CERT_PATH = "/workspace/data/nginx/ca.crt"

# Настройка логирования
log_level = os.getenv("LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    level=getattr(logging, log_level),
    format="%(asctime)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

app = Flask(__name__)

UPDATE_INTERVAL = max(1, int(os.getenv("UPDATE_INTERVAL", "5")))
RETENTION_TIME = max(UPDATE_INTERVAL, int(os.getenv("RETENTION_TIME", "3600")))
# +1 точка, чтобы oldest..newest покрывали ровно RETENTION_TIME секунд
BUFFER_SIZE = max(2, (RETENTION_TIME + UPDATE_INTERVAL - 1) // UPDATE_INTERVAL + 1)

# Глобальные переменные
total_system_ram_gb = psutil.virtual_memory().total / (1024**3)
metrics = {
    "timestamps": deque(maxlen=BUFFER_SIZE),
    "system": {
        "cpu": deque(maxlen=BUFFER_SIZE),
        "ram_percent": deque(maxlen=BUFFER_SIZE),
        "ram_gb": deque(maxlen=BUFFER_SIZE),
        "gpu_util": deque(maxlen=BUFFER_SIZE),
        "gpu_mem": deque(maxlen=BUFFER_SIZE),
    },
    "ollama": {
        "cpu": deque(maxlen=BUFFER_SIZE),
        "ram_percent": deque(maxlen=BUFFER_SIZE),
        "ram_gb": deque(maxlen=BUFFER_SIZE),
        "gpu_util": deque(maxlen=BUFFER_SIZE),
        "gpu_mem": deque(maxlen=BUFFER_SIZE),
    },
}

gpu_handles: list = []
gpu_count = 0
last_cpu_stats = None
last_ollama_pids: set = set()
last_gpu_ollama_share: dict = {}
last_gpu_ollama_mem: dict = {}


def init_gpu():
    """Инициализация доступа к GPU через NVML"""
    global gpu_handles, gpu_count, NVIDIA_AVAILABLE
    if not NVIDIA_AVAILABLE:
        logger.warning("⚠️ PyNVML не установлен, GPU метрики будут нулевыми")
        return False

    try:
        pynvml.nvmlInit()
        gpu_count = pynvml.nvmlDeviceGetCount()
        logger.info(f"✅ Найдено GPU: {gpu_count}")

        for i in range(gpu_count):
            handle = pynvml.nvmlDeviceGetHandleByIndex(i)
            gpu_handles.append(handle)
            name = pynvml.nvmlDeviceGetName(handle)
            logger.info(f"  GPU {i}: {name}")

        return True
    except Exception as e:
        logger.error(f"❌ NVML ошибка: {e}")
        NVIDIA_AVAILABLE = False
        return False


def get_system_metrics():
    """Сбор CPU/RAM метрик всей системы"""
    try:
        # interval=None не блокирует цикл: процент считается с прошлого вызова
        cpu = psutil.cpu_percent(interval=None)
        mem = psutil.virtual_memory()
        # Занятая память = недоступная для новых процессов
        ram_used = max(0, mem.total - mem.available)
        ram_percent = (ram_used / mem.total * 100) if mem.total > 0 else 0

        return {
            "cpu": cpu,
            "ram_percent": ram_percent,
            "ram_gb": ram_used / (1024**3),
            "gpu_util": 0,
            "gpu_mem": 0,
        }
    except Exception as e:
        logger.error(f"❌ Ошибка сбора системных метрик: {e}", exc_info=True)
        return {"cpu": 0, "ram_percent": 0, "ram_gb": 0, "gpu_util": 0, "gpu_mem": 0}


def get_compute_processes_on_gpu(handle):
    """Получить только CUDA/compute процессы на GPU с использованием памяти"""
    processes = {}
    try:
        compute_procs = pynvml.nvmlDeviceGetComputeRunningProcesses(handle)
        for proc in compute_procs:
            processes[proc.pid] = getattr(proc, "usedGpuMemory", 0) or 0
    except Exception as e:
        logger.debug(f"Ошибка получения compute процессов: {e}")
        return None
    return processes


def get_graphics_processes_on_gpu(handle):
    """Получить только graphics процессы на GPU с использованием памяти"""
    processes = {}
    try:
        graphics_procs = pynvml.nvmlDeviceGetGraphicsRunningProcesses(handle)
        for proc in graphics_procs:
            processes[proc.pid] = getattr(proc, "usedGpuMemory", 0)
    except Exception as e:
        logger.debug(f"Ошибка получения graphics процессов: {e}")
    return processes


def collect_gpu_metrics():
    """Единый замер GPU-метрик системы и Ollama.

    100% = полная загрузка всех GPU. База — device utilization NVML, одинаковая
    для обеих линий. Доля Ollama на GPU вычисляется по последним per-process
    SM-семплам; при единственном процессе Ollama получает всю загрузку GPU.
    Сбой получения per-process семплов (NVML_ERROR_NOT_FOUND во время
    загрузки/выгрузки модели) не должен обнулять метрики Ollama.
    """
    result = {
        "system_gpu_util": 0,
        "system_gpu_mem": 0,
        "ollama_gpu_util": 0,
        "ollama_gpu_mem": 0,
    }
    if not (NVIDIA_AVAILABLE and gpu_handles and gpu_count > 0):
        return result

    ollama_pids = get_ollama_container_pids()
    total_device_util = 0.0
    total_ollama_device_util = 0.0
    total_mem_used = 0
    total_mem_total = 0
    total_ollama_mem = 0

    for gpu_index, handle in enumerate(gpu_handles):
        try:
            device_util = pynvml.nvmlDeviceGetUtilizationRates(handle).gpu
            mem_info = pynvml.nvmlDeviceGetMemoryInfo(handle)
        except Exception as e:
            logger.debug(f"Ошибка базовых GPU-метрик {gpu_index}: {e}")
            continue

        total_device_util += device_util
        total_mem_used += mem_info.used
        total_mem_total += mem_info.total

        compute_procs = None
        gpu_ollama_mem = last_gpu_ollama_mem.get(gpu_index, 0)
        if ollama_pids:
            compute_procs = get_compute_processes_on_gpu(handle)
            if compute_procs is not None:
                gpu_ollama_pids = {pid for pid in ollama_pids if pid in compute_procs}
                gpu_ollama_mem = sum(compute_procs[pid] for pid in gpu_ollama_pids)
                last_gpu_ollama_mem[gpu_index] = gpu_ollama_mem
            else:
                gpu_ollama_pids = set(ollama_pids)
        else:
            gpu_ollama_pids = set()
        total_ollama_mem += gpu_ollama_mem

        share = None
        if compute_procs is not None:
            try:
                samples = pynvml.nvmlDeviceGetProcessUtilization(handle, 0)
                latest = {}
                for sample in samples:
                    if sample.pid not in compute_procs:
                        continue
                    prev = latest.get(sample.pid)
                    if prev is None or sample.timeStamp >= prev[0]:
                        latest[sample.pid] = (sample.timeStamp, max(0, sample.smUtil))

                total_sm = sum(value[1] for value in latest.values())
                ollama_sm = sum(
                    max(0, latest[pid][1]) for pid in gpu_ollama_pids if pid in latest
                )
                if total_sm > 0:
                    share = min(ollama_sm / total_sm, 1.0)
            except Exception as e:
                logger.debug(f"Ошибка сбора загрузки процессов GPU {gpu_index}: {e}")

        if share is None:
            if not gpu_ollama_pids:
                share = 0.0
            elif compute_procs is None:
                share = last_gpu_ollama_share.get(gpu_index, 0.0)
            elif all(pid in ollama_pids for pid in compute_procs):
                # На GPU нет других compute-процессов — загрузка от Ollama.
                share = 1.0
            else:
                share = last_gpu_ollama_share.get(gpu_index, 0.0)
                if share <= 0:
                    total_compute_mem = sum(compute_procs.values())
                    if total_compute_mem > 0:
                        share = min(gpu_ollama_mem / total_compute_mem, 1.0)
        last_gpu_ollama_share[gpu_index] = share
        total_ollama_device_util += device_util * share

    result["system_gpu_util"] = total_device_util / gpu_count
    result["ollama_gpu_util"] = total_ollama_device_util / gpu_count
    if total_mem_total > 0:
        result["system_gpu_mem"] = total_mem_used / total_mem_total * 100
        result["ollama_gpu_mem"] = total_ollama_mem / total_mem_total * 100
    return result


def get_ollama_container_pids():
    """Получить хостовые PID всех процессов контейнера Ollama"""
    global last_ollama_pids
    try:
        result = subprocess.run(
            [
                "curl",
                "-s",
                "--unix-socket",
                "/var/run/docker.sock",
                "http://localhost/containers/ollama/top?ps_args=aux",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )

        if result.returncode != 0:
            logger.debug("Не удалось получить список процессов Ollama через Docker API")
            return set(last_ollama_pids)

        data = json.loads(result.stdout)

        if "Processes" not in data or "Titles" not in data:
            logger.debug("Неправильный формат ответа Docker API")
            return set(last_ollama_pids)

        titles = data["Titles"]
        pid_index = None
        for idx, title in enumerate(titles):
            if title == "PID":
                pid_index = idx
                break

        if pid_index is None:
            logger.warning("PID column not found in docker top output")
            return set(last_ollama_pids)

        pids = set()
        for process in data["Processes"]:
            if pid_index < len(process):
                try:
                    pid = int(process[pid_index])
                    pids.add(pid)
                except (ValueError, IndexError):
                    continue

        if pids:
            last_ollama_pids = set(pids)
            logger.debug(
                f"Найдено {len(pids)} процессов в контейнере Ollama: {sorted(pids)}"
            )
        else:
            last_ollama_pids = set()

        return pids

    except Exception as e:
        logger.error(f"❌ Ошибка получения PID Ollama: {e}", exc_info=True)
        return set(last_ollama_pids)


def get_ollama_metrics():
    """Сбор CPU/RAM метрик контейнера Ollama"""
    global last_cpu_stats

    try:
        # Получаем основные stats через Docker API
        result = subprocess.run(
            [
                "curl",
                "-s",
                "--unix-socket",
                "/var/run/docker.sock",
                "http://localhost/containers/ollama/stats?stream=false&one-shot=true",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )

        if result.returncode != 0:
            logger.debug("Не удалось получить stats контейнера Ollama")
            return {
                "cpu": 0,
                "ram_percent": 0,
                "ram_gb": 0,
                "gpu_util": 0,
                "gpu_mem": 0,
            }

        stats = json.loads(result.stdout)

        # CPU расчет через delta (0-100%, где 100% = все ядра).
        # API с one-shot=true возвращает precpu_stats с нулями, поэтому
        # сравниваем cpu_stats с сохранённым предыдущим cpu_stats.
        cpu_percent = 0
        cpu_stats = stats.get("cpu_stats") or {}
        cpu_usage = cpu_stats.get("cpu_usage") or {}
        current_cpu = cpu_usage.get("total_usage")
        current_system = cpu_stats.get("system_cpu_usage")
        if last_cpu_stats is not None and current_cpu is not None and current_system is not None:
            try:
                prev_cpu_stats = last_cpu_stats.get("cpu_stats") or {}
                prev_usage = prev_cpu_stats.get("cpu_usage") or {}
                prev_cpu = prev_usage.get("total_usage")
                prev_system = prev_cpu_stats.get("system_cpu_usage")
                if prev_cpu is not None and prev_system is not None:
                    cpu_delta = float(current_cpu) - float(prev_cpu)
                    system_delta = float(current_system) - float(prev_system)
                    if cpu_delta >= 0 and system_delta > 0:
                        cpu_percent = (cpu_delta / system_delta) * 100
            except Exception as e:
                logger.debug(f"Ошибка расчета CPU: {e}")
        last_cpu_stats = stats

        # RAM — вычитаем page cache (Docker usage включает кеш ядра)
        ram_gb = 0
        ram_percent = 0
        if "memory_stats" in stats:
            memory_stats = stats["memory_stats"]
            usage_raw = memory_stats.get("usage", 0)
            cache = memory_stats.get("stats", {}).get("cache", 0)
            usage = max(0, usage_raw - cache)
            ram_gb = usage / (1024**3)
            ram_percent = (
                (ram_gb / total_system_ram_gb * 100) if total_system_ram_gb > 0 else 0
            )
            ram_percent = min(ram_percent, 100.0)

        return {
            "cpu": round(cpu_percent, 2),
            "ram_percent": round(ram_percent, 2),
            "ram_gb": round(ram_gb, 2),
            "gpu_util": 0,
            "gpu_mem": 0,
        }
    except Exception as e:
        logger.error(f"❌ Ошибка метрик Ollama: {e}", exc_info=True)
        return {"cpu": 0, "ram_percent": 0, "ram_gb": 0, "gpu_util": 0, "gpu_mem": 0}


def collect_metrics():
    """Фоновый сбор метрик в бесконечном цикле"""
    logger.info("=== Запуск фонового сбора метрик и управления ===")
    init_gpu()

    global last_cpu_stats
    last_cpu_stats = None

    # Прогрев счётчиков, чтобы первый замер был за полный интервал
    psutil.cpu_percent(interval=None)
    get_ollama_metrics()

    iteration = 0
    next_tick = time.monotonic() + UPDATE_INTERVAL
    while True:
        now = time.monotonic()
        if next_tick > now:
            time.sleep(next_tick - now)
        else:
            next_tick = now
        next_tick += UPDATE_INTERVAL

        try:
            iteration += 1
            timestamp = datetime.now().isoformat()
            collect_started = time.monotonic()

            # 1. Единый замер GPU-метрик системы и Ollama
            gpu_metrics = collect_gpu_metrics()

            # 2. CPU/RAM системы и Ollama
            sys_metrics = get_system_metrics()
            ollama_metrics = get_ollama_metrics()

            # 3. GPU-метрики из единого замера
            sys_metrics["gpu_util"] = gpu_metrics["system_gpu_util"]
            sys_metrics["gpu_mem"] = gpu_metrics["system_gpu_mem"]
            ollama_metrics["gpu_util"] = gpu_metrics["ollama_gpu_util"]
            ollama_metrics["gpu_mem"] = gpu_metrics["ollama_gpu_mem"]

            metrics["timestamps"].append(timestamp)
            for key in metrics["system"]:
                if key in sys_metrics:
                    metrics["system"][key].append(sys_metrics[key])
            for key in metrics["ollama"]:
                if key in ollama_metrics:
                    metrics["ollama"][key].append(ollama_metrics[key])

            if iteration % 3 == 0:
                sys_str = f"CPU={sys_metrics['cpu']:.1f}% RAM={sys_metrics['ram_percent']:.1f}%({sys_metrics['ram_gb']:.1f}GB) GPU={sys_metrics['gpu_util']:.1f}%({sys_metrics['gpu_mem']:.1f}% mem)"
                ollama_str = f"CPU={ollama_metrics['cpu']:.1f}% RAM={ollama_metrics['ram_percent']:.1f}%({ollama_metrics['ram_gb']:.1f}GB) GPU={ollama_metrics['gpu_util']:.1f}%({ollama_metrics['gpu_mem']:.1f}% mem)"
                logger.info(f"✅ Система: {sys_str} | Ollama: {ollama_str}")

            elapsed = time.monotonic() - collect_started
            if elapsed > UPDATE_INTERVAL:
                logger.warning(
                    f"Сбор метрик занял {elapsed:.2f} с > интервала {UPDATE_INTERVAL} с"
                )
        except Exception as e:
            logger.error(f"❌ Ошибка в цикле: {e}", exc_info=True)


def format_duration(seconds):
    """Человекочитаемая длительность для заголовка панели"""
    if seconds >= 60 and seconds % 60 == 0:
        return f"{seconds // 60} мин"
    if seconds >= 60:
        return f"{seconds // 60} мин {seconds % 60} сек"
    return f"{seconds} сек"


@app.route("/")
def index():
    return render_template(
        "index.html",
        update_interval=UPDATE_INTERVAL * 1000,
        retention_label=format_duration(RETENTION_TIME),
        max_points=BUFFER_SIZE,
    )


@app.route("/cert")
def cert_page():
    """Страница с инструкцией по установке корневого сертификата и кнопкой скачивания."""
    cert_available = os.path.isfile(CA_CERT_PATH)
    return render_template(
        "cert.html",
        cert_available=cert_available,
        cert_path="/ca.crt",
    )


@app.route("/ca.crt")
def download_ca():
    """Скачивание корневого сертификата CA."""
    if not os.path.isfile(CA_CERT_PATH):
        abort(404, description="Корневой сертификат ещё не создан.")
    return send_file(
        CA_CERT_PATH,
        as_attachment=True,
        download_name="ca.crt",
        mimetype="application/x-x509-ca-cert",
    )


@app.route("/api/metrics")
def get_metrics_api():
    return jsonify(
        {
            "timestamps": list(metrics["timestamps"]),
            "system": {k: list(v) for k, v in metrics["system"].items()},
            "ollama": {k: list(v) for k, v in metrics["ollama"].items()},
        }
    )


@app.route("/api/system-info")
def get_system_info():
    """Возвращает информацию о системе"""
    global total_system_ram_gb, gpu_count, gpu_handles, NVIDIA_AVAILABLE

    cpu_cores = psutil.cpu_count()

    total_gpu_mem_gb = 0
    if NVIDIA_AVAILABLE and gpu_handles:
        for handle in gpu_handles:
            try:
                mem_info = pynvml.nvmlDeviceGetMemoryInfo(handle)
                total_gpu_mem_gb += mem_info.total / (1024**3)
            except Exception as e:
                logger.debug(f"Ошибка получения памяти GPU: {e}")

    return jsonify(
        {
            "success": True,
            "cpu_cores": cpu_cores,
            "total_ram_gb": round(total_system_ram_gb, 2),
            "total_gpus": gpu_count,
            "total_gpu_mem_gb": round(total_gpu_mem_gb, 2),
        }
    )


@app.route("/api/ollama/unload/<path:model>", methods=["POST"])
def unload_ollama_model(model):
    """Выгрузить модель из памяти Ollama через keep_alive=0"""
    try:
        req = urllib.request.Request(
            "http://ollama:11434/api/generate",
            data=json.dumps({"model": model, "keep_alive": 0}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            result = json.loads(resp.read().decode())
            logger.info(f"✅ Модель {model} выгружена: {result}")
            return jsonify({"success": True, "model": model, "result": result})
    except Exception as e:
        logger.error(f"❌ Ошибка выгрузки модели {model}: {e}")
        return jsonify({"success": False, "model": model, "error": str(e)}), 500


@app.route("/api/ollama/unload-all", methods=["POST"])
def unload_all_ollama_models():
    """Выгрузить все модели из памяти Ollama"""
    try:
        req = urllib.request.Request("http://ollama:11434/api/ps")
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode())

        models = data.get("models", [])
        unloaded = []
        errors = []

        for m in models:
            try:
                model_name = m.get("name", "")
                if not model_name:
                    continue
                ureq = urllib.request.Request(
                    "http://ollama:11434/api/generate",
                    data=json.dumps({"model": model_name, "keep_alive": 0}).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(ureq, timeout=30) as uresp:
                    json.loads(uresp.read().decode())
                unloaded.append(model_name)
                logger.info(f"✅ Модель {model_name} выгружена")
            except Exception as e:
                errors.append({"model": model_name, "error": str(e)})
                logger.error(f"❌ Ошибка выгрузки {model_name}: {e}")

        return jsonify(
            {
                "success": True,
                "unloaded": unloaded,
                "errors": errors,
                "total": len(models),
            }
        )
    except Exception as e:
        logger.error(f"❌ Ошибка получения списка моделей: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/ollama/cancel-load", methods=["POST"])
def cancel_ollama_load():
    """Принудительно остановить загрузку модели (убить llama-server)"""
    try:
        result = subprocess.run(
            ["docker", "exec", "ollama", "ps", "aux"],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode != 0:
            return jsonify({"success": False, "error": "Не удалось получить процессы Ollama"}), 500

        killed = []
        for line in result.stdout.split("\n"):
            if "llama-server" in line and "--model" in line:
                parts = line.split()
                if len(parts) > 1:
                    pid = parts[1]
                    subprocess.run(
                        ["docker", "exec", "ollama", "kill", pid],
                        capture_output=True, text=True, timeout=10,
                    )
                    killed.append(pid)
                    logger.info(f"✅ Убит процесс llama-server (PID {pid})")

        if not killed:
            return jsonify({"success": False, "error": "Процесс llama-server не найден"}), 404

        return jsonify({"success": True, "killed_pids": killed})
    except Exception as e:
        logger.error(f"❌ Ошибка отмены загрузки: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/ollama/models")
def get_ollama_models():
    """Получить список загруженных моделей Ollama"""
    try:
        req = urllib.request.Request("http://ollama:11434/api/ps")
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode())

        models = []
        for m in data.get("models", []):
            models.append(
                {
                    "name": m.get("name", ""),
                    "size": m.get("size", 0),
                    "size_formatted": m.get("size_formatted", ""),
                    "processor": m.get("details", {}).get("format", ""),
                    "family": m.get("details", {}).get("family", ""),
                    "parameter_size": m.get("details", {}).get("parameter_size", ""),
                    "quantization": m.get("details", {}).get("quantization_level", ""),
                }
            )

        # Проверяем, не загружаются ли ещё модели (llama-server в процессе прогрева)
        loaded_names = {m["name"] for m in models}
        for loading in get_loading_models(loaded_names):
            if loading["name"] not in loaded_names:
                models.append(loading)
                loaded_names.add(loading["name"])

        return jsonify({"success": True, "models": models, "count": len(models)})
    except Exception as e:
        logger.error(f"❌ Ошибка получения моделей: {e}")
        return jsonify({"success": False, "models": [], "count": 0, "error": str(e)})


OLLAMA_MANIFESTS_DIR = "/root/.ollama/models/manifests"
OLLAMA_DEFAULT_REGISTRY = "registry.ollama.ai"
OLLAMA_DEFAULT_NAMESPACE = "library"


def model_name_from_manifest_path(path):
    """Преобразовать путь манифеста Ollama в имя модели: namespace/model:tag"""
    manifest_root = OLLAMA_MANIFESTS_DIR.rstrip("/") + "/"
    if path.startswith(manifest_root):
        rel_path = path[len(manifest_root):]
    elif "/manifests/" in path:
        rel_path = path.split("/manifests/", 1)[1]
    else:
        return None

    parts = [part for part in rel_path.strip("/").split("/") if part]
    if len(parts) < 3:
        return None
    if len(parts) == 3:
        registry = OLLAMA_DEFAULT_REGISTRY
        namespace, model, tag = parts
    else:
        registry = parts[0]
        namespace = "/".join(parts[1:-2])
        model, tag = parts[-2], parts[-1]

    if registry == OLLAMA_DEFAULT_REGISTRY:
        if namespace == OLLAMA_DEFAULT_NAMESPACE:
            return f"{model}:{tag}"
        return f"{namespace}/{model}:{tag}"
    return f"{registry}/{namespace}/{model}:{tag}"


def get_llama_server_hashes(ps_output):
    """Найти хеши blob-моделей во всех процессах llama-server"""
    hashes = []
    for line in ps_output.splitlines():
        if "llama-server" not in line or "--model" not in line:
            continue
        for match in re.finditer(r"--model(?:=|\s+)(\S+)", line):
            model_path = match.group(1)
            path_match = re.search(r"(?:^|/)sha256-([0-9a-fA-F]+)$", model_path)
            if path_match is None:
                path_match = re.search(r"sha256-([0-9a-fA-F]+)", model_path)
            if path_match is None:
                continue
            hex_hash = path_match.group(1)
            if hex_hash not in hashes:
                hashes.append(hex_hash)
    return hashes


def find_manifest_model_names(hex_hash):
    """Найти имена моделей в манифестах, ссылающихся на blob с данным хешем"""
    # В манифестах хеш записан как sha256:hex_hash
    grep = subprocess.run(
        ["docker", "exec", "ollama", "find",
         OLLAMA_MANIFESTS_DIR, "-type", "f",
         "-exec", "grep", "-l", hex_hash, "{}", "+"],
        capture_output=True, text=True, timeout=10,
    )
    if grep.returncode != 0 or not grep.stdout.strip():
        return []

    names = []
    for path in grep.stdout.splitlines():
        name = model_name_from_manifest_path(path.strip())
        if name and name not in names:
            names.append(name)
    return names


def get_ollama_tags_by_name():
    """Получить теги Ollama, проиндексированные по имени модели"""
    try:
        tags_req = urllib.request.Request("http://ollama:11434/api/tags")
        with urllib.request.urlopen(tags_req, timeout=10) as tags_resp:
            tags_data = json.loads(tags_resp.read().decode())
        return {
            m["name"]: m
            for m in tags_data.get("models", [])
            if m.get("name")
        }
    except Exception:
        return {}


def build_loading_model(name, tags_by_name):
    """Собрать запись загружающейся модели, обогатив данными из /api/tags"""
    tag_info = tags_by_name.get(name)
    if not tag_info:
        return {"name": name, "status": "loading", "size": 0}

    details = tag_info.get("details", {})
    size = tag_info.get("size", 0)
    if size > 1073741824:
        size_formatted = f"{size / 1073741824:.1f} GB"
    elif size > 0:
        size_formatted = f"{size / 1048576:.0f} MB"
    else:
        size_formatted = ""

    return {
        "name": name,
        "status": "loading",
        "size": size,
        "size_formatted": size_formatted,
        "processor": details.get("format", ""),
        "family": details.get("family", ""),
        "parameter_size": details.get("parameter_size", ""),
        "quantization": details.get("quantization_level", ""),
    }


def get_loading_models(loaded_names=None):
    """Определить загружающиеся модели: llama-server запущен, но модели ещё нет в /api/ps"""
    try:
        result = subprocess.run(
            ["docker", "exec", "ollama", "ps", "aux"],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode != 0:
            return []

        hex_hashes = get_llama_server_hashes(result.stdout)
        if not hex_hashes:
            return []

        loaded_names = set(loaded_names or [])
        tags_by_name = None
        loading_models = []
        seen_names = set()
        for hex_hash in hex_hashes:
            names = find_manifest_model_names(hex_hash)
            if not names:
                fallback_name = f"sha256-{hex_hash}"
                if fallback_name not in loaded_names and fallback_name not in seen_names:
                    loading_models.append(
                        {"name": fallback_name, "status": "loading", "size": 0}
                    )
                    seen_names.add(fallback_name)
                continue

            if any(name in loaded_names for name in names):
                continue

            if tags_by_name is None:
                tags_by_name = get_ollama_tags_by_name()
            name = names[0]
            for candidate in names:
                if candidate in tags_by_name:
                    name = candidate
                    break

            if name in seen_names:
                continue
            seen_names.add(name)
            loading_models.append(build_loading_model(name, tags_by_name))

        return loading_models
    except Exception as e:
        logger.error(f"❌ Ошибка определения загружаемой модели: {e}")
        return []


def get_loading_model(loaded_names=None):
    """Определить модель, которая сейчас загружается (llama-server запущен, но /api/ps ещё пуст)"""
    loading_models = get_loading_models(loaded_names)
    return loading_models[0] if loading_models else None


logger.info("=== ИНИЦИАЛИЗАЦИЯ ПАНЕЛИ УПРАВЛЕНИЯ ===")
logger.info(f"Общая RAM системы: {total_system_ram_gb:.1f} GB")
collector_thread = threading.Thread(target=collect_metrics, daemon=True)
collector_thread.start()
logger.info(f"Фоновый поток запущен: {collector_thread.is_alive()}")

if __name__ == "__main__":
    logger.info("🚀 Flask сервер запускается на порту 5000")
    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)
