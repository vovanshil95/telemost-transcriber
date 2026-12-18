"""Настройки веб-формы и расшифровки из окружения. Все значения задаются в .env в корне репозитория (шаблон — .env.example)."""

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    """Параметры веб-формы, трансляций Телемоста и поиска говорящих; переменные окружения — те же имена в верхнем регистре.

    Attributes:
        web_user: логин веб-формы.
        web_password: пароль веб-формы, обязателен.
        relay_ws: WebSocket шлюза распознавания (/asr).
        relay_health: адрес проверки шлюза при старте.
        out_dir: папка расшифровок внутри контейнера.
        max_sessions: сколько трансляций расшифровывать одновременно.
        reconnect_attempts: сколько сбоев связи подряд терпеть (пауза 5 с), прежде чем остановить расшифровку.
        page_poll_ms: как часто страница расшифровки запрашивает новый текст, мс.
        telemost_state_api: адрес состояния трансляции, {url} — закодированная ссылка зрителя.
        speaker_fps: кадров в секунду на поиск говорящего.
        speaker_height: высота кадра для поиска говорящего (берётся вариант HLS не ниже, кадр 16:9).
        speaker_border_rgb: цвет рамки, которой Телемост обводит плитку говорящего.
        speaker_border_tolerance: допуск цвета рамки по каждому каналу RGB.
        speaker_name_ttl_s: через сколько секунд перечитать имя под плиткой (участник мог смениться).
        speaker_lag_s: насколько рамка говорящего запаздывает за звуком, с (сдвиг при подписи слов).
        ocr_langs: языки tesseract для подписей участников.
        speechkit_sample_rate: частота PCM, которую ждёт шлюз (та же переменная, что у шлюза).
        bb_url: адрес сервера bb; пусто — подсказки bb выключены.
        bb_access_token: локальный токен bb (без префикса bbl_), тот же, что получает контейнер bb.
        bb_interval_min: раз во сколько минут отправлять в bb новые реплики.
        bb_model: модель bb harness; пусто — по умолчанию у аккаунта, в который вошли в bb.
        bb_turn_timeout_s: сколько ждать ответа bb на одно сообщение.
        log_level: уровень логов.

    Example:
        >>> get_settings().speaker_width
        1280
    """

    web_user: str = "telemost"
    web_password: str = ""
    relay_ws: str = "ws://relay:8000/asr"
    relay_health: str = "http://relay:8000/health"
    out_dir: Path = Path("/out")
    max_sessions: int = 2
    reconnect_attempts: int = 12
    page_poll_ms: int = 2000
    telemost_state_api: str = "https://cloud-api.yandex.ru/telemost_front/v2/telemost/broadcast/{url}/state"
    speaker_fps: int = 2
    speaker_height: int = 720
    speaker_border_rgb: tuple[int, int, int] = (68, 194, 126)
    speaker_border_tolerance: int = 40
    speaker_name_ttl_s: float = 120.0
    speaker_lag_s: float = 0.0
    ocr_langs: str = "rus+eng"
    speechkit_sample_rate: int = 16000
    bb_url: str = ""
    bb_access_token: str = ""
    bb_interval_min: float = 5.0
    bb_model: str = ""
    bb_turn_timeout_s: float = 300.0
    log_level: str = "INFO"

    @property
    def bb_enabled(self) -> bool:
        """Включены ли подсказки bb.

        Returns:
            True, если заданы адрес и токен bb.
        """
        return bool(self.bb_url and self.bb_access_token)

    @property
    def speaker_width(self) -> int:
        """Ширина кадра для поиска говорящего (16:9).

        Returns:
            Ширина в пикселях.
        """
        return self.speaker_height * 16 // 9


@lru_cache
def get_settings() -> Settings:
    """Читает настройки один раз на процесс.

    Returns:
        Settings из окружения.
    """
    return Settings()
