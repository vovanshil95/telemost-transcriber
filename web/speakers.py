"""Кто говорит в трансляции Телемоста: цветная рамка вокруг плитки говорящего + имя под плиткой (tesseract)."""

import logging
import re
import subprocess
import tempfile
from collections import Counter

import numpy as np

from settings import Settings

logger = logging.getLogger(__name__)
KEEP_S = 900.0  # сколько секунд журнала говорящих держать в памяти


class SpeakerTracker:
    """Ведёт журнал «время потока → кто в рамке» и подписывает фразы именами.

    Телемост обводит плитку говорящего рамкой цвета SPEAKER_BORDER_RGB, имя участника подписано
    белым текстом по центру внизу плитки. Имя читает tesseract и кэширует по положению плитки.
    Пороги подобраны для кадра 720p и масштабируются под SPEAKER_HEIGHT.

    Example:
        >>> tracker = SpeakerTracker(get_settings())
        >>> tracker.add_frame(12.5, frame)  # frame: np.ndarray (720, 1280, 3), RGB
        >>> tracker.speaker(11.0, 14.0)
        'Иван Петров'
    """

    def __init__(self, settings: Settings) -> None:
        """Создаёт пустой журнал.

        Args:
            settings: настройки (размер кадра, цвет рамки, языки OCR, время жизни имени).
        """
        self.settings = settings
        self.width, self.height = settings.speaker_width, settings.speaker_height
        self.frame_bytes = self.width * self.height * 3
        self.scale = self.height / 720
        self.rgb = np.array(settings.speaker_border_rgb, dtype=np.int16)
        self.timeline: list[tuple[float, str | None]] = []
        self.names: dict[tuple[int, ...], tuple[float, str]] = {}
        self.last_name: str | None = None

    def add_frame(self, t: float, frame: np.ndarray) -> None:
        """Запоминает, кто говорит в момент t.

        Args:
            t: время кадра от начала потока, с.
            frame: кадр RGB (height, width, 3).
        """
        rect = self.active_tile(frame)
        name = self._name(t, frame, rect) if rect else None
        if name and name != self.last_name:  # для подбора SPEAKER_LAG_S: когда рамка перешла к другому
            logger.debug(f"рамка: {t:.1f} с — {name}")
            self.last_name = name
        self.timeline.append((t, name))
        while self.timeline and self.timeline[0][0] < t - KEEP_S:
            self.timeline.pop(0)

    def speaker(self, start: float, end: float) -> str | None:
        """Кто чаще всех был в рамке, пока звучала фраза; если никто — кто говорил перед ней.

        Args:
            start: начало фразы от начала потока, с.
            end: конец фразы, с.

        Returns:
            Имя участника или None.
        """
        during = [n for t, n in self.timeline if start - 0.3 <= t <= end + 0.3 and n]
        if during:
            return Counter(during).most_common(1)[0][0]
        before = [n for t, n in self.timeline if start - 3 <= t < start and n]
        return before[-1] if before else None

    def name_at(self, t: float, window: float = 0.5) -> str | None:
        """Кто чаще всех был в рамке в окрестности момента t (для подписи отдельных слов).

        Args:
            t: время от начала потока, с.
            window: полуширина окна, с (при 2 кадрах в секунду — 2 кадра).

        Returns:
            Имя или None.
        """
        t += self.settings.speaker_lag_s
        near = [n for ft, n in self.timeline if t - window <= ft <= t + window and n]
        return Counter(near).most_common(1)[0][0] if near else None

    def active_tile(self, frame: np.ndarray) -> tuple[int, int, int, int] | None:
        """Ищет рамку говорящего: длинные горизонтальные и вертикальные линии её цвета.

        Args:
            frame: кадр RGB.

        Returns:
            (top, bottom, left, right) рамки или None, если никто не говорит.
        """
        mask = np.abs(frame.astype(np.int16) - self.rgb).max(axis=2) <= self.settings.speaker_border_tolerance
        rows = np.flatnonzero(mask.sum(axis=1) > 150 * self.scale)
        cols = np.flatnonzero(mask.sum(axis=0) > 80 * self.scale)
        if len(rows) < 2 or len(cols) < 2 or rows[-1] - rows[0] < 60 * self.scale or cols[-1] - cols[0] < 100 * self.scale:
            return None
        return int(rows[0]), int(rows[-1]), int(cols[0]), int(cols[-1])

    def _name(self, t: float, frame: np.ndarray, rect: tuple[int, int, int, int]) -> str | None:
        """Имя плитки из кэша или распознанное заново.

        Args:
            t: время кадра, с.
            frame: кадр RGB.
            rect: рамка плитки.

        Returns:
            Имя или None, если подпись не прочиталась и в кэше пусто.
        """
        key = tuple(v // 8 for v in rect)
        cached = self.names.get(key)
        if cached and t - cached[0] < self.settings.speaker_name_ttl_s:
            return cached[1]
        name = self.read_label(frame, rect)
        if name:
            self.names[key] = (t, name)
        return name or (cached[1] if cached else None)

    def read_label(self, frame: np.ndarray, rect: tuple[int, int, int, int]) -> str | None:
        """Распознаёт подпись по центру внизу плитки.

        Args:
            frame: кадр RGB.
            rect: (top, bottom, left, right) плитки.

        Returns:
            Текст подписи или None.
        """
        top, bottom, left, right = rect
        band, gap = round(22 * self.scale), round(12 * self.scale)
        center, half = (left + right) // 2, min(round(240 * self.scale), (right - left) // 2 - 6)
        gray = frame[max(top, bottom - band):bottom - 1, center - half:center + half].mean(axis=2)
        on = np.flatnonzero((gray > 150).any(axis=0))
        if not len(on):
            return None
        lo = hi = min(int(np.searchsorted(on, half)), len(on) - 1)  # группа столбцов с текстом у центра
        while lo > 0 and on[lo] - on[lo - 1] <= gap:
            lo -= 1
        while hi < len(on) - 1 and on[hi + 1] - on[hi] <= gap:
            hi += 1
        text = 255 - gray[:, max(0, on[lo] - 6):on[hi] + 7]  # тёмный текст на светлом
        zoom = max(2, round(4 / self.scale))
        image = np.pad(text.repeat(zoom, axis=0).repeat(zoom, axis=1), 16, constant_values=255).astype(np.uint8)
        with tempfile.NamedTemporaryFile(suffix=".pgm") as f:
            f.write(f"P5 {image.shape[1]} {image.shape[0]} 255\n".encode() + image.tobytes())
            f.flush()
            try:
                out = subprocess.run(["tesseract", f.name, "stdout", "-l", self.settings.ocr_langs, "--psm", "7"],
                                     capture_output=True, text=True, timeout=10).stdout
            except (OSError, subprocess.TimeoutExpired):  # нет tesseract или он завис
                return None
        name = re.sub(r"\s+", " ", re.sub(r"[^\w .'\-]", "", out)).strip()
        return name if len(name) > 1 else None
