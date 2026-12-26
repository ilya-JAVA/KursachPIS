"""Управление задачами локального сервера Uvicorn с одним рабочим процессом."""
import asyncio
import json
import logging
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from uuid import UUID

from fastapi import HTTPException, Request

logger = logging.getLogger(__name__)
WORKER = Path(__file__).with_name("media_worker.py").resolve()
# Старые запросы могут дойти после pagehide (загрузка большого файла или очередь).
_closed = {}
_model_slot = asyncio.Semaphore(1)


def close_page(page: UUID):
    now = time.monotonic()
    for key in list(_closed):
        if _closed[key] <= now:
            del _closed[key]
    _closed[str(page)] = now + 3600


async def check_page(request: Request):
    key = request.headers.get("x-subtitle-page")
    if (key and _closed.get(key, 0) > time.monotonic()) or await request.is_disconnected():
        logger.info("Отмена операции %s при отключении страницы", request.url.path)
        raise HTTPException(409, "Страница закрыта. Обработка отменена.")


async def stop_tree(proc):
    if os.name == "posix":
        # Отдельная сессия охватывает Python, Whisper, перевод и дочерние FFmpeg.
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            await asyncio.sleep(0.35)
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    elif proc.returncode is None:
        await asyncio.to_thread(subprocess.run, ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                                capture_output=True)
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
    await proc.wait()


async def run_job(request, directory, task, source, **options):
    await check_page(request)
    needs_model = task in {"prepare", "transcribe"}
    if needs_model:
        while True:
            try:
                await asyncio.wait_for(_model_slot.acquire(), 0.2)
                break
            except TimeoutError:
                await check_page(request)
    try:
        await check_page(request)
        directory = Path(directory).resolve()
        proc = await asyncio.create_subprocess_exec(
            sys.executable, str(WORKER), task, str(Path(source).resolve()),
            cwd=directory, stdin=asyncio.subprocess.PIPE, start_new_session=os.name == "posix",
            env={**os.environ, "TMPDIR": str(directory), "TMP": str(directory), "TEMP": str(directory)}
        )
        logger.info("Запуск %s, PID %s", task, proc.pid)
        try:
            stream = asyncio.create_task(proc.communicate(json.dumps(options).encode()))
            while not stream.done():
                await asyncio.wait({stream}, timeout=0.15)
                await check_page(request)
            await stream
            if proc.returncode:
                raise RuntimeError(f"Операция {task} завершилась с кодом {proc.returncode}")
        finally:
            if proc.returncode is None:
                await stop_tree(proc)
                logger.info("Задача %s остановлена, PID %s", task, proc.pid)
            await asyncio.gather(stream, return_exceptions=True)
    finally:
        if needs_model:
            _model_slot.release()
