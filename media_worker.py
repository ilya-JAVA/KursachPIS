"""Одна операция в отдельном процессе. Рабочая папка принадлежит только запросу."""
import json
from pathlib import Path
import subprocess
import sys
import zipfile


def run(task, source, options):
    if task == "preview":
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y",
                        "-ss", str(options["start"]), "-i", source,
                        "-t", str(options["duration"]), "-vn", "-ac", "1",
                        "-ar", "44100", "-c:a", "pcm_s16le", "preview.wav"], check=True)
        return
    if task == "export":
        from video_processor import burn_subtitles
        burn_subtitles(video_path=source, subtitles_path="edited_subtitles.srt",
                       output_path="edited_subtitled_video.mp4", audio_path=options["audio"])
        with zipfile.ZipFile("edited_result.zip", "w", zipfile.ZIP_DEFLATED) as archive:
            archive.write("edited_subtitled_video.mp4")
            archive.write("edited_subtitles.srt")
        return

    from main import (prepare_audio_subtitles, prepare_video_subtitles,
                      process_audio, process_video)
    video = options.pop("video")
    if task == "prepare":
        prepare = prepare_video_subtitles if video else prepare_audio_subtitles
        srt, _, segments = prepare(source, output_dir=str(Path.cwd()), **options)
        # Не сериализуем внутренние поля Whisper и тензоры.
        fields = ("start", "end", "text", "interval_number", "language")
        data = {"srt": Path(srt).name, "segments": [
            {k: row[k] for k in fields} for row in segments
        ] if options["subtitle_mode"] == "multiple" else []}
        Path("prepared.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    elif task == "transcribe":
        process = process_video if video else process_audio
        files = process(source, **options)
        with zipfile.ZipFile("subtitle_results.zip", "w", zipfile.ZIP_DEFLATED) as archive:
            for path in files:
                if path:
                    archive.write(path, Path(path).name)
    else:
        raise ValueError("Неизвестная операция")


if __name__ == "__main__":
    task, source = sys.argv[1:]
    run(task, source, json.loads(sys.stdin.buffer.read()))
