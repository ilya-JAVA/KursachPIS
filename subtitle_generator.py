def format_timestamp(seconds: float) -> str:
    """Преобразует секунды в формат времени SRT."""
    milliseconds = round(seconds * 1000)

    hours = milliseconds // 3_600_000
    milliseconds %= 3_600_000

    minutes = milliseconds // 60_000
    milliseconds %= 60_000

    secs = milliseconds // 1000
    milliseconds %= 1000

    return (
        f"{hours:02}:{minutes:02}:{secs:02},"
        f"{milliseconds:03}"
    )


def save_segments_to_srt(segments: list, output_path: str) -> None:
    """Сохраняет список сегментов в файл SRT."""

    with open(output_path, "w", encoding="utf-8") as file:
        for index, segment in enumerate(segments, start=1):
            start = format_timestamp(segment["start"])
            end = format_timestamp(segment["end"])
            text = segment["text"].strip()

            file.write(f"{index}\n")
            file.write(f"{start} --> {end}\n")
            file.write(f"{text}\n\n")


def save_srt(result: dict, output_path: str) -> None:
    """Сохраняет результат распознавания в файл SRT."""

    save_segments_to_srt(
        result["segments"],
        output_path
    )


def parse_srt_timestamp(timestamp: str) -> float:
    """Преобразует время SRT в секунды."""

    hours, minutes, seconds = timestamp.split(":")
    seconds, milliseconds = seconds.split(",")

    return (
        int(hours) * 3600
        + int(minutes) * 60
        + int(seconds)
        + int(milliseconds) / 1000
    )


def load_srt(input_path: str) -> list:
    """Загружает SRT и возвращает список сегментов."""

    segments = []

    with open(input_path, "r", encoding="utf-8-sig") as file:
        content = file.read().strip()

    if not content:
        return segments

    blocks = content.replace("\r\n", "\n").split("\n\n")

    for block in blocks:
        lines = block.strip().split("\n")

        if len(lines) < 3:
            continue

        timestamps = lines[1].split(" --> ")

        if len(timestamps) != 2:
            continue

        segments.append({
            "start": parse_srt_timestamp(timestamps[0]),
            "end": parse_srt_timestamp(timestamps[1]),
            "text": "\n".join(lines[2:])
        })

    return segments
