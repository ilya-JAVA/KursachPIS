import json
import shutil
import uuid
import zipfile

from pathlib import Path

import gradio as gr
import requests

from api import parse_timestamp

API_URL = "http://127.0.0.1:8000/transcribe"
PREPARE_API_URL = "http://127.0.0.1:8000/prepare"
EXPORT_API_URL = "http://127.0.0.1:8000/export"
PREVIEW_API_URL = "http://127.0.0.1:8000/preview"

RESULTS_DIR = Path("output/gradio_results")

VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".avi"}
AUDIO_EXTENSIONS = {".mp3", ".wav", ".m4a", ".flac", ".ogg"}
ALLOWED_EXTENSIONS = VIDEO_EXTENSIONS | AUDIO_EXTENSIONS


def generate_subtitles(
    file_path,
    model_name,
    target_language,
    censor_profanity,
    subtitle_mode,
    intervals
):
    """Отправляет аудио или видео в FastAPI и получает результаты."""

    if not file_path:
        raise gr.Error("Сначала выберите аудио- или видеофайл.")

    input_file = Path(file_path)

    if not input_file.is_file():
        raise gr.Error("Выбранный файл не найден.")

    extension = input_file.suffix.lower()

    if extension not in ALLOWED_EXTENSIONS:
        raise gr.Error(
            "Неподдерживаемый формат файла. "
            "Выберите аудио или видео."
        )

    if subtitle_mode == "multiple":
        parsed_intervals = []

        for interval in intervals:
            try:
                start = parse_timestamp(interval["start"])
                end = parse_timestamp(interval["end"])
            except (ValueError, TypeError, KeyError):
                raise gr.Error(
                    "Некорректное время. Используйте формат HH:MM:SS."
                )

            if start >= end:
                raise gr.Error(
                    "Начало интервала должно быть раньше окончания."
                )

            parsed_intervals.append((start, end))

        for i in range(len(parsed_intervals)):
            for j in range(i + 1, len(parsed_intervals)):
                start1, end1 = parsed_intervals[i]
                start2, end2 = parsed_intervals[j]

                if start1 < end2 and start2 < end1:
                    raise gr.Error(
                        "Вы указали одинаковые или пересекающиеся "
                        "диапазоны времени. Измените интервалы."
                    )

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)

    result_dir = RESULTS_DIR / str(uuid.uuid4())
    result_dir.mkdir(parents=True, exist_ok=True)

    try:
        with input_file.open("rb") as uploaded_file:
            response = requests.post(
                API_URL,
                files={
                    "file": (
                        input_file.name,
                        uploaded_file,
                        "application/octet-stream"
                    )
                },
                data={
                    "model_name": model_name,
                    "target_language": target_language,
                    "censor_profanity": str(censor_profanity).lower(),
                    "subtitle_mode": subtitle_mode,
                    "intervals": json.dumps(intervals, ensure_ascii=False)
                },
                timeout=1800
            )

        response.raise_for_status()

        archive_path = result_dir / "results.zip"
        archive_path.write_bytes(response.content)

        with zipfile.ZipFile(archive_path, "r") as archive:
            for member in archive.infolist():
                if member.is_dir():
                    continue

                filename = Path(member.filename).name
                file_extension = Path(filename).suffix.lower()

                if file_extension not in {".mp4", ".srt"}:
                    continue

                output_path = result_dir / filename

                with archive.open(member) as source:
                    with output_path.open("wb") as destination:
                        shutil.copyfileobj(source, destination)

        output_video = next(
            result_dir.glob("*_subtitled.mp4"),
            None
        )

        output_srt = next(
            result_dir.glob("*.srt"),
            None
        )


        if output_srt is None:
            raise gr.Error("Сервер не вернул файл субтитров.")

        if output_video is not None:
            status_message = "Видео с субтитрами и файл SRT успешно созданы!"
        else:
            status_message = "Файл субтитров SRT успешно создан!"

        return (
            str(output_video) if output_video else None,
            str(output_srt),
            status_message
        )

    except gr.Error:
        shutil.rmtree(result_dir, ignore_errors=True)
        raise

    except requests.exceptions.ConnectionError:
        shutil.rmtree(result_dir, ignore_errors=True)
        raise gr.Error(
            "Не удалось подключиться к FastAPI. "
            "Проверьте, запущен ли сервер."
        )

    except requests.exceptions.Timeout:
        shutil.rmtree(result_dir, ignore_errors=True)
        raise gr.Error("Время ожидания обработки истекло.")

    except requests.exceptions.HTTPError as error:
        shutil.rmtree(result_dir, ignore_errors=True)

        try:
            detail = error.response.json().get("detail", str(error))
        except (ValueError, AttributeError):
            detail = str(error)

        raise gr.Error(f"Ошибка FastAPI: {detail}")

    except requests.exceptions.RequestException as error:
        shutil.rmtree(result_dir, ignore_errors=True)
        raise gr.Error(f"Ошибка при обращении к API: {error}")

    except (zipfile.BadZipFile, OSError) as error:
        shutil.rmtree(result_dir, ignore_errors=True)
        raise gr.Error(
            f"Не удалось обработать результаты сервера: {error}"
        )

    except Exception as error:
        shutil.rmtree(result_dir, ignore_errors=True)
        raise gr.Error(f"Ошибка обработки: {error}")

def format_editor_timestamp(seconds: float) -> str:
    """Преобразует секунды в формат HH:MM:SS.mmm."""

    # Переводим секунды в целое количество миллисекунд.
    total_ms = round(seconds * 1000)

    # Вычисляем количество часов.
    hours = total_ms // 3_600_000

    # Вычисляем количество минут.
    minutes = (total_ms % 3_600_000) // 60_000

    # Вычисляем количество секунд.
    secs = (total_ms % 60_000) // 1000

    # Получаем оставшиеся миллисекунды.
    milliseconds = total_ms % 1000

    # Формируем читаемую временную отметку.
    return (
        f"{hours:02d}:{minutes:02d}:"
        f"{secs:02d}.{milliseconds:03d}"
    )


def parse_editor_timestamp(timestamp: str) -> float:
    """Преобразует время HH:MM:SS.mmm обратно в секунды."""

    # Разделяем время на часы, минуты и секунды.
    hours, minutes, seconds_part = timestamp.split(":")

    # Отделяем секунды от миллисекунд.
    seconds, milliseconds = seconds_part.split(".")

    # Преобразуем все составляющие в числа.
    return (
        int(hours) * 3600
        + int(minutes) * 60
        + int(seconds)
        + int(milliseconds) / 1000
    )

def parse_editor_row(row) -> dict:
    """Извлекает данные сегмента из строки редактора."""

    # Проверяем количество столбцов в строке.
    if len(row) == 3:

        # Режим одного языка.
        start, end, text = row

        interval_number = None
        language = None

    elif len(row) == 5:

        # Режим нескольких интервалов.
        interval_number, language, start, end, text = row

    else:
        raise ValueError(
            "Некорректное количество столбцов в строке."
        )

    # Возвращаем данные в едином формате.
    return {
        "start": start,
        "end": end,
        "text": text,
        "interval_number": interval_number,
        "language": language
    }

def build_editor_table(segments: list, subtitle_mode: str):
    """Формирует таблицу редактора в зависимости от режима субтитров."""

    # Создаём словарь соответствия кодов языков их названиям.
    language_names = {
        code: name
        for name, code in LANGUAGE_CHOICES
    }

    rows = []

    # Формируем таблицу для нескольких интервалов.
    if subtitle_mode == "multiple":

        for segment in segments:

            # Получаем код языка сегмента.
            language_code = segment["language"]

            # Получаем читаемое название языка.
            language_name = language_names.get(
                language_code,
                language_code
            )

            # Формируем строку из пяти столбцов.
            rows.append([
                str(segment["interval_number"]),
                language_name,
                format_editor_timestamp(segment["start"]),
                format_editor_timestamp(segment["end"]),
                segment["text"]
            ])

        return gr.update(
            headers=["Интервал", "Язык", "Начало", "Конец", "Текст"],
            datatype=["str"] * 5,
            column_count=(5, "fixed"),
            row_count=(max(1, len(rows)), "fixed"),
            static_columns=[0, 1, 2, 3],
            value=rows
        )

    # Формируем таблицу для режима одного языка.
    for segment in segments:

        rows.append([
            format_editor_timestamp(segment["start"]),
            format_editor_timestamp(segment["end"]),
            segment["text"]
        ])

    return gr.update(
        headers=["Начало", "Конец", "Текст"],
        datatype=["str"] * 3,
        column_count=(3, "fixed"),
        row_count=(max(1, len(rows)), "fixed"),
        static_columns=[0, 1],
        value=rows
    )

def prepare_for_editor(
    file_path,
    model_name,
    target_language,
    censor_profanity,
    subtitle_mode,
    intervals
):
    """Подготавливает субтитры для последующего редактирования."""

    if not file_path:
        raise gr.Error("Сначала выберите аудио- или видеофайл.")

    input_file = Path(file_path)

    if not input_file.is_file():
        raise gr.Error("Выбранный файл не найден.")

    if input_file.suffix.lower() not in ALLOWED_EXTENSIONS:
        raise gr.Error("Неподдерживаемый формат файла.")

    try:
        with input_file.open("rb") as uploaded_file:
            response = requests.post(
                PREPARE_API_URL,
                files={
                    "file": (
                        input_file.name,
                        uploaded_file,
                        "application/octet-stream"
                    )
                },
                data={
                    "model_name": model_name,
                    "target_language": target_language,
                    "censor_profanity": str(censor_profanity).lower(),
                    "subtitle_mode": subtitle_mode,
                    "intervals": json.dumps(
                        intervals,
                        ensure_ascii=False
                    )
                },
                timeout=1800
            )

        response.raise_for_status()

        result = response.json()

        session_id = result["session_id"]

        # Получаем подготовленные сегменты от FastAPI.
        segments = result["segments"]

        # Формируем таблицу в зависимости от режима субтитров.
        editor_table = build_editor_table(
            segments,
            subtitle_mode
        )

        return (
            session_id,
            result["media_type"],
            editor_table,
            f"Подготовлено сегментов: {len(segments)}. Можно приступать к редактированию.",
            None,
            "Сегмент не выбран",
            None
        )

    except requests.exceptions.ConnectionError:
        raise gr.Error("Не удалось подключиться к FastAPI.")

    except requests.exceptions.Timeout:
        raise gr.Error("Время ожидания обработки истекло.")

    except requests.exceptions.HTTPError as error:
        try:
            detail = error.response.json().get("detail", str(error))
        except (ValueError, AttributeError):
            detail = str(error)

        raise gr.Error(f"Ошибка FastAPI: {detail}")

    except requests.exceptions.RequestException as error:
        raise gr.Error(f"Ошибка обращения к API: {error}")

    except (KeyError, ValueError) as error:
        raise gr.Error(f"Некорректный ответ сервера: {error}")


def export_edited_subtitles(session_id, media_type, dataframe):
    """Отправляет отредактированные субтитры на экспорт."""

    if not session_id:
        raise gr.Error("Сначала подготовьте субтитры для редактирования.")

    if dataframe is None:
        raise gr.Error("Таблица субтитров пуста.")

    if hasattr(dataframe, "tolist"):
        rows = dataframe.tolist()
    else:
        rows = list(dataframe)

    segments = []

    for index, row in enumerate(rows, start=1):
        if not row or all(value is None or str(value).strip() == "" for value in row):
            continue

        try:
            # Извлекаем данные из строки таблицы.
            segment = parse_editor_row(row)

            # Преобразуем временные отметки в секунды.
            start = parse_editor_timestamp(segment["start"])
            end = parse_editor_timestamp(segment["end"])

            # Получаем отредактированный текст субтитров.
            text = str(segment["text"] or "").strip()

        except (ValueError, TypeError, AttributeError):
            raise gr.Error(
                f"Некорректные данные в строке №{index}."
            )

        if start < 0 or end <= start:
            raise gr.Error(f"Некорректный временной интервал в строке №{index}.")

        if not text:
            raise gr.Error(f"Текст в строке №{index} не должен быть пустым.")

        segments.append({
            "start": start,
            "end": end,
            "text": text
        })

    if not segments:
        raise gr.Error("Нет субтитров для экспорта.")

    try:
        response = requests.post(
            EXPORT_API_URL,
            data={
                "session_id": session_id,
                "segments": json.dumps(segments, ensure_ascii=False)
            },
            timeout=1800
        )

        response.raise_for_status()

        RESULTS_DIR.mkdir(parents=True, exist_ok=True)
        result_dir = RESULTS_DIR / str(uuid.uuid4())
        result_dir.mkdir(parents=True, exist_ok=True)

        if media_type == "video":

            # Сохраняем полученный от FastAPI ZIP-архив.
            archive_path = result_dir / "edited_result.zip"
            archive_path.write_bytes(response.content)

            # Определяем пути к итоговым файлам.
            video_path = result_dir / "edited_subtitled_video.mp4"
            srt_path = result_dir / "edited_subtitles.srt"

            try:
                # Открываем архив с результатами.
                with zipfile.ZipFile(archive_path, "r") as archive:

                    # Проверяем наличие необходимых файлов.
                    required_files = {
                        "edited_subtitled_video.mp4",
                        "edited_subtitles.srt"
                    }

                    if not required_files.issubset(archive.namelist()):
                        raise gr.Error(
                            "В архиве отсутствуют необходимые файлы."
                        )

                    # Извлекаем видео и файл субтитров.
                    archive.extract(
                        "edited_subtitled_video.mp4",
                        result_dir
                    )

                    archive.extract(
                        "edited_subtitles.srt",
                        result_dir
                    )

            except zipfile.BadZipFile:
                raise gr.Error(
                    "Получен некорректный архив с результатами."
                )

            # Удаляем архив, поскольку он больше не нужен.
            archive_path.unlink(missing_ok=True)

            # Возвращаем оба файла в интерфейс.
            return (
                str(video_path),
                str(srt_path),
                "Отредактированное видео и файл SRT успешно созданы!"
            )

        if media_type == "audio":
            output_path = result_dir / "edited_subtitles.srt"
            output_path.write_bytes(response.content)

            return (
                None,
                str(output_path),
                "Отредактированный файл SRT успешно создан!"
            )

        raise gr.Error("Неизвестный тип исходного файла.")

    except requests.exceptions.ConnectionError:
        raise gr.Error("Не удалось подключиться к FastAPI.")

    except requests.exceptions.Timeout:
        raise gr.Error("Время ожидания экспорта истекло.")

    except requests.exceptions.HTTPError as error:
        try:
            detail = error.response.json().get("detail", str(error))
        except (ValueError, AttributeError):
            detail = str(error)

        raise gr.Error(f"Ошибка FastAPI: {detail}")

    except requests.exceptions.RequestException as error:
        raise gr.Error(f"Ошибка обращения к API: {error}")

def select_subtitle_segment(dataframe, evt: gr.SelectData):
    """Определяет выбранный сегмент субтитров."""

    if not evt.selected or evt.index is None:
        return None, "Сегмент не выбран"

    row_index = evt.index[0]

    if dataframe is None or not 0 <= row_index < len(dataframe):
        return None, "Сегмент не выбран"

    row = dataframe[row_index]

    # Получаем данные независимо от количества столбцов.
    try:
        segment = parse_editor_row(row)
    except (ValueError, TypeError):
        return None, "Некорректный сегмент"

    start = segment["start"]
    end = segment["end"]
    text = segment["text"]

    # Формируем информацию о выбранном сегменте.
    segment_info = f"Сегмент №{row_index + 1} | "

    # Добавляем информацию об интервале и языке,
    # если используется режим нескольких интервалов.
    if segment["interval_number"] is not None:
        segment_info += (
            f"Интервал №{segment['interval_number']} | "
            f"{segment['language']} | "
        )

    # Добавляем время и текст субтитров.
    segment_info += f"{start} — {end} | {text}"

    return row_index, segment_info

def delete_selected_segment(row_index, dataframe):
    """Удаляет выбранный сегмент субтитров."""

    if row_index is None:
        raise gr.Error("Сначала выберите сегмент в таблице.")

    if dataframe is None or not 0 <= row_index < len(dataframe):
        raise gr.Error("Выбранный сегмент не найден.")

    rows = list(dataframe)

    if len(rows) <= 1:
        raise gr.Error("Нельзя удалить последний сегмент.")

    rows.pop(row_index)

    return (
        gr.update(
            value=rows,
            row_count=(len(rows), "fixed")
        ),
        None,
        "Сегмент не выбран",
        None
    )

def play_selected_segment(session_id, row_index, dataframe):
    """Воспроизводит аудио выбранного сегмента."""

    if not session_id:
        raise gr.Error(
            "Сначала подготовьте субтитры для редактирования."
        )

    if row_index is None:
        raise gr.Error(
            "Сначала выберите сегмент в таблице."
        )

    if dataframe is None or not 0 <= row_index < len(dataframe):
        raise gr.Error(
            "Выбранный сегмент не найден."
        )

    row = dataframe[row_index]

    try:
        # Получаем данные выбранного сегмента.
        segment = parse_editor_row(row)

        # Преобразуем временные отметки в секунды.
        start = parse_editor_timestamp(segment["start"])
        end = parse_editor_timestamp(segment["end"])
    except (ValueError, TypeError, IndexError):
        raise gr.Error(
            "Некорректные временные границы сегмента."
        )

    return preview_selected_segment(
        session_id,
        start,
        end
    )

def preview_selected_segment(session_id, start, end):
    """Получает аудиофрагмент для прослушивания."""

    if not session_id:
        raise gr.Error(
            "Сначала подготовьте субтитры для редактирования."
        )

    if start is None or end is None:
        raise gr.Error(
            "Сначала выберите сегмент субтитров."
        )

    try:
        response = requests.post(
            PREVIEW_API_URL,
            data={
                "session_id": session_id,
                "start": start,
                "end": end
            },
            timeout=60
        )

        response.raise_for_status()

        result_dir = RESULTS_DIR / str(uuid.uuid4())
        result_dir.mkdir(parents=True, exist_ok=True)

        preview_path = result_dir / "preview.wav"
        preview_path.write_bytes(response.content)

        return str(preview_path)

    except requests.exceptions.ConnectionError:
        raise gr.Error(
            "Не удалось подключиться к FastAPI."
        )

    except requests.exceptions.Timeout:
        raise gr.Error(
            "Превышено время ожидания аудиофрагмента."
        )

    except requests.exceptions.HTTPError as error:
        raise gr.Error(
            f"Ошибка получения аудиофрагмента: "
            f"{error.response.text}"
        )

    except requests.exceptions.RequestException as error:
        raise gr.Error(
            f"Ошибка запроса: {error}"
        )

    except OSError as error:
        raise gr.Error(
            f"Ошибка сохранения аудиофрагмента: {error}"
        )

LANGUAGE_CHOICES = [
    ("Оригинальный язык", "original"),
    ("Русский", "ru"),
    ("Английский", "en"),
    ("Немецкий", "de"),
    ("Французский", "fr"),
    ("Испанский", "es"),
    ("Китайский (упрощённый)", "zh")
]


def add_interval(intervals):
    intervals = list(intervals)
    intervals.append({
        "start": "00:00:00",
        "end": "00:01:00",
        "language": "ru"
    })
    return intervals


def remove_interval(intervals, index):
    intervals = list(intervals)

    if len(intervals) > 1:
        intervals.pop(index)

    return intervals


def update_interval(start, end, language, intervals, index):
    intervals = list(intervals)

    intervals[index] = {
        "start": start,
        "end": end,
        "language": language
    }

    return intervals


def update_subtitle_mode(mode):
    return (
        gr.update(visible=(mode == "single")),
        gr.update(visible=(mode == "multiple"))
    )

with gr.Blocks(title="SubtitleGenerator") as demo:
    editor_session_state = gr.State(None)
    editor_media_type_state = gr.State(None)

    intervals_state = gr.State([
        {
            "start": "00:00:00",
            "end": "00:01:30",
            "language": "ru"
        },
        {
            "start": "00:01:30",
            "end": "00:03:00",
            "language": "en"
        }
    ])

    gr.Markdown(
        """
        # SubtitleGenerator

        ### Автоматическая генерация субтитров для аудио и видео

        Загрузите аудио- или видеофайл, чтобы распознать речь
        и создать субтитры.

        Для видео субтитры также будут встроены
        непосредственно в видеоролик.
        """
    )

    file_input = gr.File(
        label="Выберите аудио- или видеофайл",
        type="filepath"
    )

    model_input = gr.Dropdown(
        choices=["small", "medium"],
        value="small",
        label="Модель распознавания Whisper",
        info="small — быстрее, medium — потенциально точнее",
        interactive=True
    )

    language_input = gr.Dropdown(
        choices=[
            ("Оригинальный язык (без перевода)", "original"),
            ("Русский", "ru"),
            ("Английский", "en"),
            ("Немецкий", "de"),
            ("Французский", "fr"),
            ("Испанский", "es"),
            ("Китайский (упрощённый)", "zh")
        ],
        value="original",
        label="Язык субтитров",
        info="Выберите язык, на котором должны быть созданы субтитры",
        interactive=True
    )

    subtitle_mode = gr.Radio(
        choices=[
            ("Один язык для всего видео", "single"),
            ("Несколько языков по интервалам", "multiple")
        ],
        value="single",
        label="Режим создания субтитров",
        interactive=True
    )

    censor_input = gr.Checkbox(
        label="Цензурировать ненормативную лексику",
        value=False,
        info="Заменять ненормативные слова на *** и звуковой сигнал"
    )

    # Настройка языковых интервалов находится внизу интерфейса.
    with gr.Column(visible=False) as intervals_container:

        gr.Markdown("### Настройка языковых интервалов")

        add_interval_button = gr.Button("+ Добавить интервал")


        @gr.render(inputs=intervals_state)
        def render_intervals(intervals):

            for index, interval in enumerate(intervals):

                with gr.Row():

                    start_input = gr.Textbox(
                        label="Начало",
                        value=interval["start"],
                        placeholder="00:00:00",
                        interactive=True
                    )

                    end_input = gr.Textbox(
                        label="Конец",
                        value=interval["end"],
                        placeholder="00:01:00",
                        interactive=True
                    )

                    language_input_interval = gr.Dropdown(
                        choices=LANGUAGE_CHOICES,
                        value=interval["language"],
                        label="Язык",
                        interactive=True
                    )

                    remove_button = gr.Button(
                        "Удалить",
                        size="sm"
                    )

                for component in [
                    start_input,
                    end_input,
                    language_input_interval
                ]:
                    component.change(
                        fn=lambda start, end, language, current, i=index:
                        update_interval(
                            start,
                            end,
                            language,
                            current,
                            i
                        ),
                        inputs=[
                            start_input,
                            end_input,
                            language_input_interval,
                            intervals_state
                        ],
                        outputs=intervals_state
                    )

                remove_button.click(
                    fn=lambda current, i=index:
                    remove_interval(current, i),
                    inputs=intervals_state,
                    outputs=intervals_state
                )

    # Обработчик добавления интервала регистрируется один раз.
    add_interval_button.click(
        fn=add_interval,
        api_description="Добавить языковой интервал.",
        inputs=intervals_state,
        outputs=intervals_state
    )

    generate_button = gr.Button(
        "Создать субтитры",
        variant="primary"
    )

    editor_prepare_button = gr.Button(
        "Подготовить субтитры для редактирования",
        variant="secondary"
    )

    gr.Markdown("## Редактор субтитров")
    gr.Markdown(
        "После подготовки субтитров здесь появятся распознанные фрагменты. "
        "Вы можете редактировать текст, прослушивать аудиофрагменты "
        "и удалять ненужные сегменты. "
        "Временные отметки определяются автоматически "
        "и недоступны для редактирования."
    )

    editor_dataframe = gr.Dataframe(
        headers=["Начало", "Конец", "Текст"],
        datatype=["str", "str", "str"],
        type="array",
        interactive=True,
        static_columns=[0, 1],
        row_count=(1, "fixed"),
        column_count=(3, "fixed"),
        label="Сегменты субтитров"
    )

    selected_row_state = gr.State(None)

    selected_segment_info = gr.Textbox(
        label="Выбранный сегмент",
        value="Сегмент не выбран",
        interactive=False
    )

    preview_button = gr.Button(
        "Прослушать фрагмент",
        variant="secondary"
    )

    delete_segment_button = gr.Button(
        "Удалить выбранный сегмент",
        variant="stop"
    )

    preview_audio = gr.Audio(
        label="Аудиофрагмент выбранного сегмента",
        interactive=False,
        autoplay=True
    )

    editor_export_button = gr.Button(
        "Сохранить отредактированные субтитры",
        variant="primary"
    )

    status = gr.Textbox(
        label="Статус обработки",
        interactive=False
    )

    video_output = gr.Video(
        label="Видео с субтитрами"
    )

    srt_output = gr.File(
        label="Скачать файл субтитров (SRT)"
    )

    # Переключение между режимами.
    subtitle_mode.change(
        fn=update_subtitle_mode,
        api_description="Переключить режим выбора языка.",
        inputs=subtitle_mode,
        outputs=[
            language_input,
            intervals_container
        ]
    )

    # Запуск генерации субтитров.
    generate_button.click(
        fn=generate_subtitles,
        api_description="Создать субтитры для видео или аудио.",
        inputs=[
            file_input,
            model_input,
            language_input,
            censor_input,
            subtitle_mode,
            intervals_state
        ],
        outputs=[
            video_output,
            srt_output,
            status
        ]
    )

    # Подготовка субтитров для редактора.
    editor_prepare_button.click(
        fn=prepare_for_editor,
        api_description="Загрузить распознанные фразы в редактор.",
        inputs=[
            file_input,
            model_input,
            language_input,
            censor_input,
            subtitle_mode,
            intervals_state
        ],
        outputs=[
            editor_session_state,
            editor_media_type_state,
            editor_dataframe,
            status,
            selected_row_state,
            selected_segment_info,
            preview_audio
        ]
    )

    # Экспорт отредактированных субтитров.
    editor_export_button.click(
        fn=export_edited_subtitles,
        api_description="Сохранить результат с учётом правок.",
        inputs=[
            editor_session_state,
            editor_media_type_state,
            editor_dataframe
        ],
        outputs=[
            video_output,
            srt_output,
            status
        ]
    )

    editor_dataframe.select(
        fn=select_subtitle_segment,
        api_description="Показать сведения о выбранной фразе.",
        inputs=[editor_dataframe],
        outputs=[
            selected_row_state,
            selected_segment_info
        ]
    )

    preview_button.click(
        fn=play_selected_segment,
        api_description="Прослушать выбранную фразу.",
        inputs=[
            editor_session_state,
            selected_row_state,
            editor_dataframe
        ],
        outputs=[preview_audio]
    )

    delete_segment_button.click(
        fn=delete_selected_segment,
        api_description="Удалить выбранную фразу из субтитров.",
        inputs=[
            selected_row_state,
            editor_dataframe
        ],
        outputs=[
            editor_dataframe,
            selected_row_state,
            selected_segment_info,
            preview_audio
        ]
    )

if __name__ == "__main__":

    russian_api = r"""
    <script>
    (() => {
        const translations = {
            "API documentation": "Документация API",
            "API Documentation": "Документация API",
            "API Recorder": "Запись запросов API",
            "API endpoints": "методов API",
            "API name:": "Название метода:",
            "API name": "Название метода",
            "Copy Page": "Скопировать страницу",
            "Copy": "Копировать",
            "Copied!": "Скопировано!",
            "Accepts": "Принимает",
            "Returns": "Возвращает",
            "parameters": "параметров",
            "parameter": "параметр",
            "element": "элемент",
            "elements": "элементов",
            "required": "обязательно",
            "optional": "необязательно",
            "Default": "По умолчанию",
            "docs": "документация",
            "Close": "Закрыть"
        };

        function translateText(text) {
            const key = text.trim();

            if (Object.hasOwn(translations, key)) {
                return text.replace(key, translations[key]);
            }

            return text
                .replace(
                    "Choose one of the following ways to interact with the API.",
                    "Выберите один из способов взаимодействия с API."
                )
                .replace(
                    "Install the Python client",
                    "Установите клиент Python"
                )
                .replace(
                    "if you don't already have it installed.",
                    "если он ещё не установлен."
                )
                .replace(
                    "Find the API endpoint below corresponding to your desired function in the app.",
                    "Найдите ниже метод API, соответствующий нужной функции приложения."
                )
                .replace(
                    "Copy the code snippet, replacing the placeholder values with your own input data.",
                    "Скопируйте пример кода и подставьте свои данные."
                )
                .replace(
                    "Or use the",
                    "Или используйте"
                )
                .replace(
                    "to automatically generate your API requests.",
                    "для автоматического формирования запросов к API."
                )
                .replace(/Accepts (\d+) parameters?:?/g,
                    "Входные параметры ($1)")
                .replace(/Returns (\d+) elements?/g,
                    "Возвращаемые значения ($1)")
                .replace(/(\d+) API endpoints?/g,
                    "Количество методов API — $1")
                .replace(/API documentation/g,
                    "Документация API")
                .replace(/API name:/g,
                    "Название метода:");
        }

        function translatePage() {
            if (new URLSearchParams(location.search).get("view") !== "api") {
                return;
            }

            const walker = document.createTreeWalker(
                document.body,
                NodeFilter.SHOW_TEXT
            );

            let node;

            while (node = walker.nextNode()) {
                const parent = node.parentElement;

                if (!parent || parent.closest(
                    "script, style, pre, code, textarea, input, [contenteditable]"
                )) {
                    continue;
                }

                const translated = translateText(node.nodeValue);

                if (translated !== node.nodeValue) {
                    node.nodeValue = translated;
                }
            }
        }

        window.addEventListener("load", () => {
            translatePage();

            const observer = new MutationObserver(translatePage);

            observer.observe(document.body, {
                childList: true,
                subtree: true,
                characterData: true
            });

            setInterval(translatePage, 1500);
        });
    })();
    </script>
    """

    demo.launch(
        server_name="127.0.0.1",
        server_port=7860,
        head=russian_api
    )