"""Общие правила для Gradio и FastAPI. Время в редакторе SRT разбирается отдельно."""
import re

LANGUAGES = {"original", "ru", "en", "de", "fr", "es", "zh"}


def parse_timestamp(value: str) -> int:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{2}:[0-5][0-9]:[0-5][0-9]", value):
        raise ValueError("Введите время в формате ЧЧ:ММ:СС, например 00:01:30.")
    hours, minutes, seconds = map(int, value.split(":"))
    return hours * 3600 + minutes * 60 + seconds


def validate_intervals(rows, mode):
    if not isinstance(rows, list):
        raise ValueError("Интервалы должны быть списком.")
    if mode == "multiple" and not rows:
        raise ValueError("Добавьте хотя бы один интервал.")
    result = []
    for i, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            raise ValueError(f"Интервал {i}. Некорректная запись.")
        lang = row.get("language")
        if not isinstance(lang, str) or lang not in LANGUAGES:
            raise ValueError(f"Интервал {i}. Выберите язык.")
        times = {}
        for key, label in (("start", "Начало"), ("end", "Конец")):
            try:
                times[key] = parse_timestamp(row.get(key))
            except ValueError as exc:
                raise ValueError(f"Интервал {i}, поле «{label}». {exc}") from exc
        if times["start"] >= times["end"]:
            raise ValueError(f"Интервал {i}. Начало должно быть раньше окончания.")
        result.append(dict(times, language=lang))
    ordered = sorted(enumerate(result, 1), key=lambda pair: pair[1]["start"])
    for (i, left), (j, right) in zip(ordered, ordered[1:]):
        if left["end"] > right["start"]:
            raise ValueError(f"Интервалы {i} и {j} пересекаются.")
    return result
