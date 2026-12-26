import logging
import shutil
import tempfile
import uuid
import asyncio
import json
import subprocess
import math

from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, UploadFile, Request
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

from interval_validation import parse_timestamp, validate_intervals
from media_jobs import check_page, close_page, run_job
from subtitle_generator import load_srt, save_segments_to_srt
from video_processor import get_media_duration

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s"
)

logger = logging.getLogger(__name__)

EDITOR_SESSIONS_DIR = Path("output/editor_sessions")
EDITOR_SESSIONS_DIR.mkdir(parents=True, exist_ok=True)

app = FastAPI(
    title="SubtitleGenerator API",
    description="API для автоматической генерации субтитров с помощью Whisper",
    version="1.0.0"
)

@app.get("/health")
async def health_check():
    """Проверка работоспособности API."""
    return {
        "status": "ok",
        "message": "SubtitleGenerator API is running"
    }


@app.post("/cancel", include_in_schema=False)
async def cancel_page(page: uuid.UUID = Form(...)):
    """Отменяет только операции закрытой вкладки локального интерфейса."""
    close_page(page)
    return {"cancelled": True}


def read_intervals(raw, mode):
    try:
        return validate_intervals(json.loads(raw), mode)
    except json.JSONDecodeError:
        raise HTTPException(400, "Некорректный JSON интервалов.")
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


async def save_upload(request, file, target):
    await check_page(request)
    with target.open("wb") as buffer:
        while chunk := await file.read(1024 * 1024):
            buffer.write(chunk)
            await check_page(request)
    if not target.stat().st_size:
        raise HTTPException(400, "Загруженный файл пуст.")


@app.post("/prepare")
async def prepare_subtitles(
    request: Request,
    file: UploadFile = File(...),
    model_name: str = Form("small"),
    target_language: str = Form("original"),
    censor_profanity: bool = Form(False),
    subtitle_mode: str = Form("single"),
    intervals: str = Form("[]")
):
    """Подготавливает субтитры для последующего редактирования."""

    video_extensions = {".mp4", ".mov", ".mkv", ".avi"}
    audio_extensions = {".mp3", ".wav", ".m4a", ".flac", ".ogg"}
    allowed_extensions = video_extensions | audio_extensions

    if model_name not in {"small", "medium"}:
        raise HTTPException(
            status_code=400,
            detail="Неподдерживаемая модель."
        )

    if target_language not in {"original", "ru", "en", "de", "fr", "es", "zh"}:
        raise HTTPException(
            status_code=400,
            detail="Неподдерживаемый язык перевода."
        )

    if subtitle_mode not in {"single", "multiple"}:
        raise HTTPException(
            status_code=400,
            detail="Неподдерживаемый режим субтитров."
        )

    intervals_data = read_intervals(intervals, subtitle_mode)

    filename = file.filename or ""
    extension = Path(filename).suffix.lower()

    if not filename or extension not in allowed_extensions:
        raise HTTPException(
            status_code=400,
            detail="Неподдерживаемый формат файла."
        )

    session_id = str(uuid.uuid4())
    session_dir = EDITOR_SESSIONS_DIR / session_id
    session_dir.mkdir(parents=True, exist_ok=True)

    input_path = session_dir / f"original{extension}"

    try:
        await save_upload(request, file, input_path)
        await run_job(
            request, session_dir, "prepare", input_path,
            video=extension in video_extensions, model_name=model_name,
            target_language=target_language, censor_profanity=censor_profanity,
            subtitle_mode=subtitle_mode, intervals=intervals_data
        )
        manifest = session_dir / "prepared.json"
        data = json.loads(manifest.read_text(encoding="utf-8"))
        manifest.unlink()
        prepared_segments = data["segments"]
        srt_path = session_dir / data["srt"]

        # Загружаем сегменты из сохранённого SRT.
        # Используем именно эти временные отметки,
        # чтобы сохранить совместимость с проверкой при экспорте.
        segments = load_srt(srt_path)

        if subtitle_mode == "multiple":

            # Проверяем соответствие количества сегментов.
            if len(segments) != len(prepared_segments):
                raise ValueError(
                    "Количество сохранённых и подготовленных "
                    "сегментов не совпадает."
                )

            # Объединяем данные SRT с информацией об интервалах.
            for segment, prepared in zip(segments, prepared_segments):

                # Проверяем соответствие временных отметок
                # с учётом округления до миллисекунд.
                if (
                        round(segment["start"] * 1000)
                        != round(prepared["start"] * 1000)
                        or round(segment["end"] * 1000)
                        != round(prepared["end"] * 1000)
                        or segment["text"] != prepared["text"].strip()
                ):
                    raise ValueError(
                        "Сохранённый сегмент не соответствует "
                        "подготовленному сегменту."
                    )

                # Добавляем номер интервала и выбранный язык.
                segment["interval_number"] = prepared["interval_number"]
                segment["language"] = prepared["language"]

        return {
            "session_id": session_id,
            "filename": filename,
            "media_type": "video" if extension in video_extensions else "audio",
            "segments": segments
        }

    except (HTTPException, asyncio.CancelledError):
        shutil.rmtree(session_dir, ignore_errors=True)
        raise

    except Exception:
        logger.exception("Ошибка подготовки субтитров: %s", session_id)
        shutil.rmtree(session_dir, ignore_errors=True)

        raise HTTPException(
            status_code=500,
            detail="Не удалось подготовить субтитры."
        )

    finally:
        await file.close()


@app.post("/export")
async def export_subtitles(
    request: Request,
    session_id: str = Form(...),
    segments: str = Form(...)
):
    """Экспортирует отредактированные субтитры."""

    # Проверяем идентификатор сессии.
    try:
        session_uuid = uuid.UUID(session_id)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail="Некорректный идентификатор сессии."
        )

    session_dir = EDITOR_SESSIONS_DIR / str(session_uuid)

    if not session_dir.is_dir():
        raise HTTPException(
            status_code=404,
            detail="Сессия редактора не найдена."
        )

    # Читаем и проверяем отредактированные сегменты.
    try:
        segments_data = json.loads(segments)
    except json.JSONDecodeError:
        raise HTTPException(
            status_code=400,
            detail="Некорректный формат субтитров."
        )

    if not isinstance(segments_data, list):
        raise HTTPException(
            status_code=400,
            detail="Субтитры должны быть списком."
        )

    validated_segments = []

    for segment in segments_data:
        if not isinstance(segment, dict):
            raise HTTPException(
                status_code=400,
                detail="Некорректный сегмент субтитров."
            )

        try:
            start = float(segment["start"])
            end = float(segment["end"])
            text = segment["text"]
        except (KeyError, TypeError, ValueError):
            raise HTTPException(
                status_code=400,
                detail="Некорректные данные сегмента."
            )

        if (
                not isinstance(text, str)
                or not text.strip()
                or not math.isfinite(start)
                or not math.isfinite(end)
                or start < 0
                or end <= start
        ):
            raise HTTPException(
                status_code=400,
                detail="Проверь текст и временные метки субтитров."
            )

        validated_segments.append({
            "start": start,
            "end": end,
            "text": text.strip()
        })

    if not validated_segments:
        raise HTTPException(
            status_code=400,
            detail="Нет субтитров для экспорта."
        )

    # Находим первоначальные субтитры.
    original_srt_files = list(
        session_dir.glob("original_*.srt")
    )

    if len(original_srt_files) != 1:
        raise HTTPException(
            status_code=404,
            detail="Первоначальные субтитры сессии не найдены."
        )

    # Загружаем первоначальные сегменты.
    try:
        original_segments = load_srt(
            str(original_srt_files[0])
        )
    except (OSError, ValueError):
        logger.exception(
            "Не удалось загрузить первоначальные субтитры."
        )

        raise HTTPException(
            status_code=500,
            detail="Не удалось прочитать первоначальные субтитры."
        )

    # Формируем список разрешённых временных интервалов.
    allowed_intervals = [
        (segment["start"], segment["end"])
        for segment in original_segments
    ]

    # Проверяем неизменность временных отметок.
    for segment in validated_segments:
        interval = (
            segment["start"],
            segment["end"]
        )

        if interval not in allowed_intervals:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Изменение временных отметок, добавление "
                    "и дублирование сегментов запрещено."
                )
            )

        allowed_intervals.remove(interval)

    # Проверяем наличие исходного файла.
    original_files = [
        path for path in session_dir.glob("original.*")
        if path.suffix.lower() in {
            ".mp4", ".mov", ".mkv", ".avi",
            ".mp3", ".wav", ".m4a", ".flac", ".ogg"
        }
    ]

    if len(original_files) != 1:
        raise HTTPException(
            status_code=404,
            detail="Исходный файл сессии не найден."
        )

    original_path = original_files[0]

    # Проверяем временные метки относительно длительности файла.
    try:
        media_duration = await asyncio.to_thread(get_media_duration, original_path)
    except Exception:
        logger.exception("Не удалось определить длительность файла.")
        raise HTTPException(
            status_code=500,
            detail="Не удалось определить длительность исходного файла."
        )

    for segment in validated_segments:
        if segment["end"] > media_duration:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Временные метки субтитров выходят "
                    "за пределы длительности файла."
                )
            )

    directory = Path(tempfile.mkdtemp(prefix="sub_export_"))
    try:
        await check_page(request)
        result = directory / "edited_subtitles.srt"
        save_segments_to_srt(validated_segments, str(result))
        mime = "application/x-subrip"
        if original_path.suffix.lower() in {".mp4", ".mov", ".mkv", ".avi"}:
            audio = next(session_dir.glob("*_censored.wav"), None)
            await run_job(request, directory, "export", original_path,
                          audio=str(audio.resolve()) if audio else None)
            result = directory / "edited_result.zip"
            mime = "application/zip"
        return FileResponse(result, media_type=mime, filename=result.name,
                            background=BackgroundTask(shutil.rmtree, directory, ignore_errors=True))
    except (HTTPException, asyncio.CancelledError):
        shutil.rmtree(directory, ignore_errors=True)
        raise
    except Exception:
        shutil.rmtree(directory, ignore_errors=True)
        logger.exception("Ошибка экспорта субтитров")
        raise HTTPException(500, "Не удалось экспортировать результат.")


@app.post("/preview")
async def preview_segment(
    request: Request,
    session_id: str = Form(...),
    start: float = Form(...),
    end: float = Form(...)
):
    """Возвращает аудиофрагмент выбранного сегмента."""

    # Проверяем идентификатор сессии.
    try:
        session_uuid = uuid.UUID(session_id)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail="Некорректный идентификатор сессии."
        )

    session_dir = EDITOR_SESSIONS_DIR / str(session_uuid)

    if not session_dir.is_dir():
        raise HTTPException(
            status_code=404,
            detail="Сессия редактора не найдена."
        )

    # Проверяем временные границы.
    if (
        not math.isfinite(start)
        or not math.isfinite(end)
        or start < 0
        or end <= start
    ):
        raise HTTPException(
            status_code=400,
            detail="Некорректные временные границы."
        )

    # Находим исходный медиафайл.
    original_files = [
        path for path in session_dir.glob("original.*")
        if path.suffix.lower() in {
            ".mp4", ".mov", ".mkv", ".avi",
            ".mp3", ".wav", ".m4a", ".flac", ".ogg"
        }
    ]

    if len(original_files) != 1:
        raise HTTPException(
            status_code=404,
            detail="Исходный медиафайл не найден."
        )

    original_path = original_files[0]

    # Проверяем наличие цензурированной аудиодорожки.
    censored_files = list(
        session_dir.glob("*_censored.wav")
    )

    # Выбираем источник звука для прослушивания.
    audio_source = (
        censored_files[0]
        if censored_files
        else original_path
    )

    # Проверяем длительность исходного файла.
    try:
        media_duration = await asyncio.to_thread(get_media_duration, original_path)
    except (ValueError, OSError, subprocess.SubprocessError):
        raise HTTPException(
            status_code=500,
            detail="Не удалось определить длительность файла."
        )

    if end > media_duration:
        raise HTTPException(
            status_code=400,
            detail="Конец сегмента превышает длительность файла."
        )

    directory = Path(tempfile.mkdtemp(prefix="sub_preview_"))
    try:
        await run_job(request, directory, "preview", audio_source, start=start, duration=end-start)
        return FileResponse(directory / "preview.wav", media_type="audio/wav", filename="preview.wav",
                            background=BackgroundTask(shutil.rmtree, directory, ignore_errors=True))
    except (HTTPException, asyncio.CancelledError):
        shutil.rmtree(directory, ignore_errors=True)
        raise
    except Exception:
        shutil.rmtree(directory, ignore_errors=True)
        logger.exception("Ошибка создания аудиофрагмента")
        raise HTTPException(500, "Не удалось создать аудиофрагмент.")


@app.post("/transcribe")
async def transcribe_video(
    request: Request,
    file: UploadFile = File(...),
    model_name: str = Form("small"),
    target_language: str = Form("original"),
    censor_profanity: bool = Form(False),
    subtitle_mode: str = Form("single"),
    intervals: str = Form("[]")
):
    """Распознаёт речь, создаёт SRT и обрабатывает аудио и видео."""

    video_extensions = {".mp4", ".mov", ".mkv", ".avi"}
    audio_extensions = {".mp3", ".wav", ".m4a", ".flac", ".ogg"}

    allowed_extensions = video_extensions | audio_extensions
    allowed_models = {"small", "medium"}

    allowed_languages = {
        "original", "ru", "en", "de", "fr", "es", "zh"
    }

    allowed_subtitle_modes = {"single", "multiple"}

    if subtitle_mode not in allowed_subtitle_modes:
        raise HTTPException(
            status_code=400,
            detail="Неподдерживаемый режим субтитров."
        )

    intervals_data = read_intervals(intervals, subtitle_mode)

    if target_language not in allowed_languages:
        raise HTTPException(
            status_code=400,
            detail="Неподдерживаемый язык перевода."
        )

    if model_name not in allowed_models:
        raise HTTPException(
            status_code=400,
            detail="Неподдерживаемая модель. Доступны: small, medium."
        )

    filename = file.filename or ""
    extension = Path(filename).suffix.lower()

    if not filename:
        raise HTTPException(
            status_code=400,
            detail="Имя файла не указано."
        )

    if extension not in allowed_extensions:
        raise HTTPException(
            status_code=400,
            detail="Неподдерживаемый формат файла."
        )

    request_id = str(uuid.uuid4())

    temp_dir = Path(tempfile.mkdtemp())
    input_path = temp_dir / f"{request_id}{extension}"

    try:
        await save_upload(request, file, input_path)
        await run_job(
            request, temp_dir, "transcribe", input_path,
            video=extension in video_extensions, model_name=model_name,
            target_language=target_language, censor_profanity=censor_profanity,
            subtitle_mode=subtitle_mode, intervals=intervals_data
        )
        zip_path = temp_dir / "subtitle_results.zip"

        logger.info("Обработка успешно завершена: %s", request_id)

        return FileResponse(
            path=zip_path,
            media_type="application/zip",
            filename="subtitle_results.zip",
            background=BackgroundTask(
                shutil.rmtree,
                temp_dir,
                ignore_errors=True
            )
        )

    except (HTTPException, asyncio.CancelledError):
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise

    except Exception:
        logger.exception(
            "Ошибка при обработке файла. ID запроса: %s",
            request_id
        )

        shutil.rmtree(temp_dir, ignore_errors=True)

        raise HTTPException(
            status_code=500,
            detail="Произошла ошибка при обработке файла."
        )

    finally:
        await file.close()
