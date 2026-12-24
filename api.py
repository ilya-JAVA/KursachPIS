import logging
import shutil
import tempfile
import uuid
import zipfile
import json
import subprocess
import math

from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

from main import (
    process_video,
    process_audio,
    prepare_video_subtitles,
    prepare_audio_subtitles
)

from subtitle_generator import load_srt, save_segments_to_srt
from video_processor import (
    burn_subtitles,
    get_media_duration
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s"
)

from project_logging import configure_logging, install_request_logging, log_generation

logger = configure_logging()

EDITOR_SESSIONS_DIR = Path("output/editor_sessions")
EDITOR_SESSIONS_DIR.mkdir(parents=True, exist_ok=True)

app = FastAPI(
    title="SubtitleGenerator — генератор субтитров",
    description=(
        "Для автоматического создания субтитров используйте `/transcribe`. "
        "Для редактирования сначала вызовите `/prepare`. Передайте полученный "
        "`session_id` в `/preview` для прослушивания или в `/export` для сохранения. "
        "При редактировании можно менять текст и удалять фразы. "
        "Сохраните исходные временные отметки оставшихся фраз."
    ),
    version="1.0.0"
)

install_request_logging(app, logger)

@app.get(
    "/health",
    tags=["Состояние сервера"],
    summary="Проверить доступность API",
    response_description="Сервер доступен.",
)
async def health_check():
    """Проверка работоспособности API."""
    return {
        "status": "ok",
        "message": "SubtitleGenerator API is running"
    }

def parse_timestamp(value: str) -> float:
    """Преобразует время HH:MM:SS в секунды."""

    if not isinstance(value, str):
        raise ValueError("Время должно быть строкой.")

    parts = value.strip().split(":")

    if len(parts) != 3:
        raise ValueError("Используй формат HH:MM:SS.")

    hours, minutes, seconds = map(int, parts)

    if hours < 0 or not 0 <= minutes < 60 or not 0 <= seconds < 60:
        raise ValueError("Некорректное значение времени.")

    return hours * 3600 + minutes * 60 + seconds


@app.post(
    "/prepare",
    tags=["Редактор"],
    summary="Подготовить субтитры к редактированию",
    response_description="Идентификатор сеанса, имя и тип файла, список фраз с временными отметками.",
    responses={
        400: {"description": "Проверьте переданные данные."},
        422: {"description": "Отсутствует обязательное поле или неверно указан тип значения."},
        500: {"description": "Ошибка обработки на сервере."},
    },
)
async def prepare_subtitles(
    file: UploadFile = File(..., description='Видео MP4, MOV, MKV, AVI или аудио MP3, WAV, M4A, FLAC, OGG.'),
    model_name: str = Form("small", description='Модель Whisper. small работает быстрее, medium может точнее распознавать речь.'),
    target_language: str = Form("original", description='original — без перевода, ru — русский, en — английский, de — немецкий, fr — французский, es — испанский, zh — китайский.'),
    censor_profanity: bool = Form(False, description='Заменить ненормативную лексику звёздочками в тексте и сигналом в звуковой дорожке.'),
    subtitle_mode: str = Form("single", description='single — один язык для всей записи. multiple — языки по интервалам. Учитывается время начала фразы.'),
    intervals: str = Form("[]", description='Непересекающиеся интервалы в формате JSON. Пример `[{"start":"00:00:00","end":"00:01:30","language":"ru"}]`.')
):
    """Подготавливает субтитры для последующего редактирования."""
    logger.info('Подготовка субтитров к редактированию')
    log_generation(logger, model_name, target_language, censor_profanity, subtitle_mode)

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

    try:
        intervals_data = json.loads(intervals)
    except json.JSONDecodeError:
        raise HTTPException(
            status_code=400,
            detail="Некорректный формат временных интервалов."
        )

    if not isinstance(intervals_data, list):
        raise HTTPException(
            status_code=400,
            detail="Интервалы должны быть списком."
        )

    allowed_languages = {"original", "ru", "en", "de", "fr", "es", "zh"}

    if subtitle_mode == "multiple" and not intervals_data:
        raise HTTPException(
            status_code=400,
            detail="Необходимо указать хотя бы один интервал."
        )

    for interval in intervals_data:
        if not isinstance(interval, dict):
            raise HTTPException(
                status_code=400,
                detail="Некорректный формат интервала."
            )

        if not all(key in interval for key in ("start", "end", "language")):
            raise HTTPException(
                status_code=400,
                detail="В интервале отсутствуют обязательные поля."
            )

        if interval["language"] not in allowed_languages:
            raise HTTPException(
                status_code=400,
                detail="Неподдерживаемый язык интервала."
            )

        try:
            interval["start"] = parse_timestamp(interval["start"])
            interval["end"] = parse_timestamp(interval["end"])
        except (ValueError, TypeError):
            raise HTTPException(
                status_code=400,
                detail="Некорректное время интервала."
            )

        if interval["start"] >= interval["end"]:
            raise HTTPException(
                status_code=400,
                detail="Начало интервала должно быть раньше окончания."
            )

    if subtitle_mode == "multiple":
        for i in range(len(intervals_data)):
            for j in range(i + 1, len(intervals_data)):
                first = intervals_data[i]
                second = intervals_data[j]

                if (
                    first["start"] < second["end"]
                    and second["start"] < first["end"]
                ):
                    raise HTTPException(
                        status_code=400,
                        detail="Вы указали пересекающиеся интервалы."
                    )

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
        with input_path.open("wb") as buffer:
            shutil.copyfileobj(file.file, buffer)

        if input_path.stat().st_size == 0:
            raise HTTPException(
                status_code=400,
                detail="Загруженный файл пуст."
            )

        if extension in video_extensions:
            srt_path, censored_audio_path, prepared_segments = prepare_video_subtitles(
                str(input_path),
                model_name=model_name,
                target_language=target_language,
                censor_profanity=censor_profanity,
                subtitle_mode=subtitle_mode,
                intervals=intervals_data,
                output_dir=str(session_dir)
            )
        else:
            srt_path, censored_audio_path, prepared_segments = prepare_audio_subtitles(
                str(input_path),
                model_name=model_name,
                target_language=target_language,
                censor_profanity=censor_profanity,
                subtitle_mode=subtitle_mode,
                intervals=intervals_data,
                output_dir=str(session_dir)
            )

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

    except HTTPException:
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


@app.post(
    "/export",
    tags=["Редактор"],
    summary="Сохранить отредактированные субтитры",
    response_description="Для видео — архив с MP4 и SRT. Для аудио — файл SRT.",
    responses={
        400: {"description": "Проверьте переданные данные."},
        422: {"description": "Отсутствует обязательное поле или неверно указан тип значения."},
        500: {"description": "Ошибка обработки на сервере."},
        404: {"description": "Сеанс или файл не найден."},
    },
)
async def export_subtitles(
    session_id: str = Form(..., description='Значение session_id из ответа /prepare.'),
    segments: str = Form(..., description='Список фраз в формате JSON. Пример `[{"start":2.56,"end":5.16,"text":"Привет!"}]`. Используйте время из /prepare.')
):
    """Экспортирует отредактированные субтитры."""
    logger.info('Экспорт отредактированных субтитров')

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
        media_duration = get_media_duration(original_path)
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

    # Сохраняем отредактированный SRT.
    srt_path = session_dir / "edited_subtitles.srt"

    save_segments_to_srt(
        validated_segments,
        str(srt_path)
    )

    video_extensions = {".mp4", ".mov", ".mkv", ".avi"}

    try:
        if original_path.suffix.lower() in video_extensions:
            censored_files = list(
                session_dir.glob("*_censored.wav")
            )

            censored_audio = (
                str(censored_files[0])
                if censored_files
                else None
            )

            output_video = session_dir / "final_video.mp4"

            burn_subtitles(
                video_path=str(original_path),
                subtitles_path=str(srt_path),
                output_path=str(output_video),
                audio_path=censored_audio
            )

            # Создаём архив с результатами редактирования.
            archive_path = session_dir / "edited_result.zip"

            # Помещаем в архив видео и отредактированный SRT.
            with zipfile.ZipFile(
                    archive_path,
                    mode="w",
                    compression=zipfile.ZIP_DEFLATED
            ) as archive:
                # Добавляем видео со встроенными субтитрами.
                archive.write(
                    output_video,
                    arcname="edited_subtitled_video.mp4"
                )

                # Добавляем отдельный файл субтитров.
                archive.write(
                    srt_path,
                    arcname="edited_subtitles.srt"
                )

            # Отправляем архив с двумя файлами клиенту.
            return FileResponse(
                path=archive_path,
                media_type="application/zip",
                filename="edited_result.zip"
            )

        return FileResponse(
            path=srt_path,
            media_type="application/x-subrip",
            filename="edited_subtitles.srt"
        )

    except HTTPException:
        raise

    except Exception:
        logger.exception(
            "Ошибка экспорта субтитров: %s",
            session_id
        )

        raise HTTPException(
            status_code=500,
            detail="Не удалось экспортировать результат."
        )

@app.post(
    "/preview",
    tags=["Редактор"],
    summary="Прослушать фрагмент с учётом настроек цензуры",
    response_description="Аудиофрагмент в формате WAV.",
    responses={
        400: {"description": "Проверьте переданные данные."},
        422: {"description": "Отсутствует обязательное поле или неверно указан тип значения."},
        500: {"description": "Ошибка обработки на сервере."},
        404: {"description": "Сеанс или файл не найден."},
    },
)
def preview_segment(
    session_id: str = Form(..., description='Значение session_id из ответа /prepare.'),
    start: float = Form(..., description='Начало фрагмента в секундах, например 2.56.'),
    end: float = Form(..., description='Конец фрагмента в секундах, например 5.16.')
):
    """Возвращает аудиофрагмент выбранного сегмента."""
    logger.info('Прослушивание сегмента')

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
        media_duration = get_media_duration(original_path)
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

    # Создаём временный файл для прослушивания.
    preview_path = session_dir / f"preview_{uuid.uuid4()}.wav"

    command = [
        "ffmpeg",
        "-y",
        "-ss", str(start),
        "-i", str(audio_source),
        "-t", str(end - start),
        "-vn",
        "-ac", "1",
        "-ar", "44100",
        "-c:a", "pcm_s16le",
        str(preview_path)
    ]

    try:
        subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=True
        )
    except (OSError, subprocess.SubprocessError):
        preview_path.unlink(missing_ok=True)

        logger.exception("Ошибка создания аудиофрагмента.")

        raise HTTPException(
            status_code=500,
            detail="Не удалось создать аудиофрагмент."
        )

    return FileResponse(
        path=preview_path,
        media_type="audio/wav",
        filename="preview.wav",
        background=BackgroundTask(
            preview_path.unlink,
            missing_ok=True
        )
    )
@app.post(
    "/transcribe",
    tags=["Генерация субтитров"],
    summary="Создать субтитры автоматически",
    response_description="ZIP-архив с SRT и, для видео, роликом со встроенными субтитрами.",
    responses={
        400: {"description": "Проверьте переданные данные."},
        422: {"description": "Отсутствует обязательное поле или неверно указан тип значения."},
        500: {"description": "Ошибка обработки на сервере."},
    },
)
async def transcribe_video(
    file: UploadFile = File(..., description='Видео MP4, MOV, MKV, AVI или аудио MP3, WAV, M4A, FLAC, OGG.'),
    model_name: str = Form("small", description='Модель Whisper. small работает быстрее, medium может точнее распознавать речь.'),
    target_language: str = Form("original", description='original — без перевода, ru — русский, en — английский, de — немецкий, fr — французский, es — испанский, zh — китайский.'),
    censor_profanity: bool = Form(False, description='Заменить ненормативную лексику звёздочками в тексте и сигналом в звуковой дорожке.'),
    subtitle_mode: str = Form("single", description='single — один язык для всей записи. multiple — языки по интервалам. Учитывается время начала фразы.'),
    intervals: str = Form("[]", description='Непересекающиеся интервалы в формате JSON. Пример `[{"start":"00:00:00","end":"00:01:30","language":"ru"}]`.')
):
    """Распознаёт речь, создаёт SRT и обрабатывает аудио и видео."""
    logger.info('Автоматическая генерация субтитров')
    log_generation(logger, model_name, target_language, censor_profanity, subtitle_mode)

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

    try:
        intervals_data = json.loads(intervals)
    except json.JSONDecodeError:
        raise HTTPException(
            status_code=400,
            detail="Некорректный формат временных интервалов."
        )

    if not isinstance(intervals_data, list):
        raise HTTPException(
            status_code=400,
            detail="Интервалы должны быть списком."
        )

    allowed_interval_languages = {
        "original", "ru", "en", "de", "fr", "es", "zh"
    }


    if subtitle_mode == "multiple":
        if not intervals_data:
            raise HTTPException(
                status_code=400,
                detail="Необходимо указать хотя бы один интервал."
            )

        # Сначала проверяем и преобразуем каждый интервал
        for interval in intervals_data:
            if not isinstance(interval, dict):
                raise HTTPException(
                    status_code=400,
                    detail="Некорректный формат интервала."
                )

            if not all(key in interval for key in ("start", "end", "language")):
                raise HTTPException(
                    status_code=400,
                    detail="В интервале отсутствуют обязательные поля."
                )

            if interval["language"] not in allowed_interval_languages:
                raise HTTPException(
                    status_code=400,
                    detail="Неподдерживаемый язык интервала."
                )

            try:
                interval["start"] = parse_timestamp(interval["start"])
                interval["end"] = parse_timestamp(interval["end"])
            except (ValueError, TypeError, KeyError):
                raise HTTPException(
                    status_code=400,
                    detail="Некорректное время интервала. Используй HH:MM:SS."
                )

            if interval["start"] >= interval["end"]:
                raise HTTPException(
                    status_code=400,
                    detail="Начало интервала должно быть раньше его окончания."
                )

        # Затем проверяем интервалы на пересечения
        for i in range(len(intervals_data)):
            for j in range(i + 1, len(intervals_data)):
                start1 = intervals_data[i]["start"]
                end1 = intervals_data[i]["end"]

                start2 = intervals_data[j]["start"]
                end2 = intervals_data[j]["end"]

                if start1 < end2 and start2 < end1:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            "Вы указали одинаковые или пересекающиеся "
                            "диапазоны времени. Измените интервалы."
                        )
                    )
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

    generated_files = [
        Path("output") / f"{request_id}_original_subtitled.mp4",
        Path("output") / f"{request_id}_ru_subtitled.mp4",
        Path("output") / f"{request_id}_en_subtitled.mp4",
        Path("output") / f"{request_id}_de_subtitled.mp4",
        Path("output") / f"{request_id}_fr_subtitled.mp4",
        Path("output") / f"{request_id}_es_subtitled.mp4",
        Path("output") / f"{request_id}_zh_subtitled.mp4",
        Path("output") / f"{request_id}_{model_name}_{target_language}.srt",
        Path("output") / (
            f"{request_id}_{model_name}_{target_language}_censored.wav"
        )
    ]

    try:
        logger.info(
            "Получен файл: %s. ID запроса: %s",
            filename,
            request_id
        )

        with input_path.open("wb") as buffer:
            shutil.copyfileobj(file.file, buffer)

        if input_path.stat().st_size == 0:
            raise HTTPException(
                status_code=400,
                detail="Загруженный файл пуст."
            )

        logger.info("Начинаем обработку: %s", request_id)

        output_audio = None

        if extension in video_extensions:
            output_video, output_srt = process_video(
                str(input_path),
                model_name=model_name,
                target_language=target_language,
                censor_profanity=censor_profanity,
                subtitle_mode=subtitle_mode,
                intervals=intervals_data
            )
        else:
            output_srt, output_audio = process_audio(
                str(input_path),
                model_name=model_name,
                target_language=target_language,
                censor_profanity=censor_profanity,
                subtitle_mode=subtitle_mode,
                intervals=intervals_data
            )
            output_video = None

        zip_path = temp_dir / "subtitle_results.zip"

        with zipfile.ZipFile(
            zip_path,
            "w",
            compression=zipfile.ZIP_DEFLATED
        ) as archive:

            if output_video is not None:
                archive.write(output_video, Path(output_video).name)

            archive.write(output_srt, Path(output_srt).name)

            if output_audio is not None:
                archive.write(output_audio, Path(output_audio).name)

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

    except HTTPException:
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
        for generated_file in generated_files:
            generated_file.unlink(missing_ok=True)

        await file.close()
