import logging
import time
import uuid
from contextvars import ContextVar
from logging.handlers import RotatingFileHandler
from pathlib import Path

request_id = ContextVar("request_id", default="-")

class RequestFilter(logging.Filter):
    def filter(self, record):
        record.request_id = request_id.get()
        return True


def configure_logging():
    directory = Path(__file__).resolve().parent / "logs"
    directory.mkdir(exist_ok=True)
    logger = logging.getLogger("subtitlegenerator")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    if not logger.handlers:
        formatter = logging.Formatter(
            "%(asctime)s | %(levelname)s | %(request_id)s | %(message)s"
        )
        for handler in (
            logging.StreamHandler(),
            RotatingFileHandler(directory / "app.log", maxBytes=5 * 1024 * 1024,
                                backupCount=5, encoding="utf-8")
        ):
            handler.setFormatter(formatter)
            handler.addFilter(RequestFilter())
            logger.addHandler(handler)
    return logger


def install_request_logging(app, logger):
    @app.middleware("http")
    async def log_request(request, call_next):
        token = request_id.set(uuid.uuid4().hex[:12])
        started = time.perf_counter()
        # Do not log query strings, headers, uploaded files or subtitle text.
        path = request.url.path
        logger.info("Запрос: %s %r", request.method, path)
        try:
            response = await call_next(request)
            code = response.status_code
            level = logging.ERROR if code >= 500 else logging.WARNING if code >= 400 else logging.INFO
            logger.log(level, "Ответ: %s %r | HTTP %s | %.3f с | тип=%s",
                       request.method, path, code, time.perf_counter() - started,
                       response.headers.get("content-type", "-"))
            response.headers["X-Request-ID"] = request_id.get()
            return response
        except Exception as exc:
            logger.error("Необработанная ошибка: %s | %.3f с", type(exc).__name__,
                         time.perf_counter() - started)
            raise
        finally:
            request_id.reset(token)

    async def startup():
        logger.info("Сервер SubtitleGenerator запущен")

    async def shutdown():
        logger.info("Сервер SubtitleGenerator остановлен")

    app.router.add_event_handler("startup", startup)
    app.router.add_event_handler("shutdown", shutdown)


def log_generation(logger, model, language, censor, mode):
    logger.info("Обработка: модель=%s | язык=%s | цензура=%s | режим=%s",
                model if model in {"small", "medium"} else "invalid",
                language if language in {"original", "ru", "en", "de", "fr", "es", "zh"} else "invalid",
                censor, mode if mode in {"single", "multiple"} else "invalid")
