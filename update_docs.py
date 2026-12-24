"""Запуск из корня SubtitleGenerator командой python update_docs.py."""
from pathlib import Path
import os
import re
import subprocess
import sys
import tempfile

root = Path.cwd()
paths = [root / name for name in ("api.py", "app.py")]
if not all(p.is_file() for p in paths):
    sys.exit("Откройте терминал в папке с api.py и app.py.")
original = {p: p.read_bytes() for p in paths}
api, ui = [original[p].decode("utf-8-sig").replace("\r\n", "\n") for p in paths]

def replace_once(source, old, new):
    if source.count(old) != 1:
        sys.exit(f"Проверьте версию проекта. Ожидалось одно совпадение {old!r}. Записи не было.")
    return source.replace(old, new)

api = replace_once(api, 'title="SubtitleGenerator API"', 'title="SubtitleGenerator — генератор субтитров"')
api = replace_once(api, 'description="API для автоматической генерации субтитров с помощью Whisper"', '''description=(
        "Для автоматического создания субтитров используйте `/transcribe`. "
        "Для редактирования сначала вызовите `/prepare`. Передайте полученный "
        "`session_id` в `/preview` для прослушивания или в `/export` для сохранения. "
        "При редактировании можно менять текст и удалять фразы. "
        "Сохраните исходные временные отметки оставшихся фраз."
    )''')
routes = {
    "health": ("Состояние сервера", "Проверить доступность API", "Сервер доступен."),
    "transcribe": ("Генерация субтитров", "Создать субтитры автоматически", "ZIP-архив с SRT и, для видео, роликом со встроенными субтитрами."),
    "prepare": ("Редактор", "Подготовить субтитры к редактированию", "Идентификатор сеанса, имя и тип файла, список фраз с временными отметками."),
    "preview": ("Редактор", "Прослушать фрагмент с учётом настроек цензуры", "Аудиофрагмент в формате WAV."),
    "export": ("Редактор", "Сохранить отредактированные субтитры", "Для видео — архив с MP4 и SRT. Для аудио — файл SRT."),
}
for name, (tag, title, result) in routes.items():
    method = "get" if name == "health" else "post"
    old = f'@app.{method}("/{name}")'
    extra = ""
    if method == "post":
        extra = '''    responses={
        400: {"description": "Проверьте переданные данные."},
        422: {"description": "Отсутствует обязательное поле или неверно указан тип значения."},
        500: {"description": "Ошибка обработки на сервере."},
'''
        if name in ("preview", "export"):
            extra += '        404: {"description": "Сеанс или файл не найден."},\n'
        extra += "    },\n"
    api = replace_once(api, old, f'''@app.{method}(
    "/{name}",
    tags=["{tag}"],
    summary="{title}",
    response_description="{result}",
{extra})''')

fields = {
    "file": "Видео MP4, MOV, MKV, AVI или аудио MP3, WAV, M4A, FLAC, OGG.",
    "model_name": "Модель Whisper. small работает быстрее, medium может точнее распознавать речь.",
    "target_language": "original — без перевода, ru — русский, en — английский, de — немецкий, fr — французский, es — испанский, zh — китайский.",
    "censor_profanity": "Заменить ненормативную лексику звёздочками в тексте и сигналом в звуковой дорожке.",
    "subtitle_mode": "single — один язык для всей записи. multiple — языки по интервалам. Учитывается время начала фразы.",
    "intervals": 'Непересекающиеся интервалы в формате JSON. Пример `[{"start":"00:00:00","end":"00:01:30","language":"ru"}]`.',
    "session_id": "Значение session_id из ответа /prepare.",
    "segments": 'Список фраз в формате JSON. Пример `[{"start":2.56,"end":5.16,"text":"Привет!"}]`. Используйте время из /prepare.',
    "start": "Начало фрагмента в секундах, например 2.56.",
    "end": "Конец фрагмента в секундах, например 5.16."
}
for key, desc in fields.items():
    pattern = rf'(?m)^(    {key}: \w+ = (?:Form|File)\([^()\n]*)\)(,?)$'
    api, count = re.subn(pattern, lambda m: m[1]+", description="+repr(desc)+")"+m[2], api)
    if count != (1 if key in ("segments","start","end") else 2):
        sys.exit(f"Неожиданное число параметров {key}. Записи не было.")

events = {
    "generate_subtitles": "Создать субтитры для видео или аудио.",
    "prepare_for_editor": "Загрузить распознанные фразы в редактор.",
    "export_edited_subtitles": "Сохранить результат с учётом правок.",
    "select_subtitle_segment": "Показать сведения о выбранной фразе.",
    "play_selected_segment": "Прослушать выбранную фразу.",
    "delete_selected_segment": "Удалить выбранную фразу из субтитров.",
    "update_subtitle_mode": "Переключить режим выбора языка.",
    "add_interval": "Добавить языковой интервал."
}
for fn, desc in events.items():
    old = f"        fn={fn},"
    ui = replace_once(ui, old, old + f'\n        api_description="{desc}",')

updated = {}
for path, source in zip(paths, (api, ui)):
    compile(source, str(path), "exec")
    if b"\r\n" in original[path]:
        source = source.replace("\n", "\r\n")
    updated[path] = source.encode("utf-8-sig" if original[path].startswith(b"\xef\xbb\xbf") else "utf-8")
backup = Path(tempfile.mkdtemp(prefix="SubtitleGenerator_docs_"))
for p in paths:
    (backup / p.name).write_bytes(original[p])
print("Резервная копия", backup, flush=True)
check = """
from api import app
from app import demo
schema = app.openapi()
for path, summary in EXPECTED.items():
    entry = schema['paths'][path]['get' if path == '/health' else 'post']
    if entry['summary'] != summary:
        raise ValueError(path)
    print(path, summary)
    if path != '/health':
        body = next(iter(entry['requestBody']['content'].values()))['schema']
        if '$ref' in body:
            body = schema['components']['schemas'][body['$ref'].split('/')[-1]]
        for field, info in body['properties'].items():
            if not info.get('description'):
                raise ValueError((path, field))
print('Проверены пять методов FastAPI и загрузка интерфейса Gradio.')
"""
expected = {"/"+k:v[1] for k,v in routes.items()}
try:
    for p in paths:
        p.write_bytes(updated[p])
    subprocess.run([sys.executable, "-B", "-c", "EXPECTED="+repr(expected)+"\n"+check],
                   check=True, env=dict(os.environ, GRADIO_ANALYTICS_ENABLED="False"))
except BaseException:
    for p in paths:
        if p.read_bytes() == updated[p]:
            p.write_bytes(original[p])
    print("Проверка не прошла. Изменения скрипта отменены.")
    raise
print("Готово. Перезапустите FastAPI и Gradio.")
