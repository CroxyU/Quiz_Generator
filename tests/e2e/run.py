"""Запуск сквозных (e2e) тестов интерфейса в настоящем Chrome.

    python tests/e2e/run.py

Нужны: Chrome или Edge, Node.js 22+ (без npm-пакетов). ИИ, OCR и почта подменяются заглушками (serve.py),
база — временная. Путь к браузеру можно задать переменной CHROME_PATH.
E2E_KEEP=1 — не удалять рабочую папку (скриншоты лежат в out/); E2E_PORT — порт сервера (по умолчанию 8765).
"""
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
PORT = int(os.getenv("E2E_PORT", "8765"))
BASE = f"http://127.0.0.1:{PORT}/"
WORK = Path(tempfile.mkdtemp(prefix="quiz_e2e_"))
CONTROL = WORK / "control"
(WORK / "out").mkdir()
CONTROL.mkdir()


def start_server():
    log = open(WORK / "server.log", "ab")
    proc = subprocess.Popen([sys.executable, "-I", str(HERE / "serve.py"), str(ROOT), str(PORT), str(WORK)],
                            stdout=log, stderr=subprocess.STDOUT, env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    for _ in range(200):
        try:
            urllib.request.urlopen(BASE + "api/health", timeout=1).read()
            return proc
        except Exception:
            if proc.poll() is not None:
                raise SystemExit("Сервер не запустился, см. " + str(WORK / "server.log"))
            time.sleep(0.1)
    raise SystemExit("Сервер не ответил за 20 секунд")


def stop_server(proc):
    proc.terminate()
    try:
        proc.wait(10)
    except subprocess.TimeoutExpired:
        proc.kill()


def main() -> int:
    node = shutil.which("node")
    if not node:
        print("Не найден Node.js (нужна версия 22+)")
        return 2
    server = start_server()
    scenario = subprocess.Popen([node, str(HERE / "scenario.mjs"), BASE, str(ROOT), str(WORK)])
    try:
        # Сценарий просит остановить/запустить сервер (проверка офлайн-режима), записывая файл-команду.
        while scenario.poll() is None:
            if (CONTROL / "stop").exists():
                stop_server(server)
                (CONTROL / "stop").unlink()
                (CONTROL / "stopped").write_text("ok")
            elif (CONTROL / "start").exists():
                server = start_server()
                (CONTROL / "start").unlink()
                (CONTROL / "started").write_text("ok")
            time.sleep(0.1)
        code = scenario.returncode
    finally:
        if scenario.poll() is None:
            scenario.kill()
        if server.poll() is None:
            stop_server(server)
        if os.getenv("E2E_KEEP"):
            print("Рабочая папка (скриншоты в out/):", WORK)
        else:
            shutil.rmtree(WORK, ignore_errors=True)
    return code


if __name__ == "__main__":
    sys.exit(main())
