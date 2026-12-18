"""Живая расшифровка трансляции Телемоста: ссылка зрителя → HLS → ffmpeg → шлюз relay (/asr) → SpeechKit → файл .md.

Имена говорящих берутся из картинки трансляции (рамка + подпись под плиткой), см. speakers.py.
Настройки — из окружения (.env), см. settings.py.

CLI без веб-формы:
    python live.py https://telemost.yandex.ru/live/<id> /out/telemost.md [--no-speakers]
"""

import argparse
import asyncio
import json
import logging
import os
import re
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path

import numpy as np
import websockets

from settings import Settings, get_settings
from segments import split
from speakers import SpeakerTracker

logger = logging.getLogger(__name__)
PAGE_HEADERS = {"Origin": "https://telemost.yandex.ru", "Referer": "https://telemost.yandex.ru/"}
STREAM_HEADERS = {"Origin": "https://runtime.strm.yandex.ru", "Referer": "https://runtime.strm.yandex.ru/"}
CHUNK_MS = 100  # сколько звука в одном кадре WebSocket


def fetch(url: str, headers: dict[str, str]) -> str:
    """GET и текст ответа.

    Args:
        url: адрес.
        headers: заголовки запроса.

    Returns:
        Тело ответа строкой.
    """
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=20) as r:
        return r.read().decode()


def broadcast_state(live_url: str, api: str) -> dict:
    """Состояние трансляции из API Телемоста (без авторизации, для трансляций с доступом «Для всех»).

    Args:
        live_url: ссылка для зрителей https://telemost.yandex.ru/live/<id>.
        api: шаблон адреса TELEMOST_STATE_API с {url}.

    Returns:
        {"status": "CREATED" | "STARTED" | "ONAIR" | "ENDED" | ..., "player_url": ...}.

    Example:
        >>> broadcast_state("https://telemost.yandex.ru/live/c696…", get_settings().telemost_state_api)["status"]
        'ONAIR'
    """
    return json.loads(fetch(api.format(url=urllib.parse.quote(live_url, safe="")), {"Accept": "application/json", **PAGE_HEADERS}))


def stream_url(player_url: str, height: int | None) -> str:
    """Находит в странице плеера подписанный master.m3u8 и выбирает вариант потока.

    Args:
        player_url: адрес плеера runtime.strm.yandex.ru/player/episode/<id>.
        height: нужная высота кадра (для поиска говорящего); None — самый лёгкий вариант, звук в нём тот же.

    Returns:
        Адрес медиаплейлиста.

    Raises:
        RuntimeError: в странице плеера нет HLS-потока.
    """
    html = fetch(player_url, PAGE_HEADERS).replace("\\/", "/").replace("\\u0026", "&")
    found = re.search(r"https://strm\.yandex\.ru/live/[^\"'\s<>]+?/master\.m3u8[^\"'\s<>]*", html)
    if not found:
        raise RuntimeError("в странице плеера нет master.m3u8")
    master = found.group(0)
    lines = fetch(master, STREAM_HEADERS).splitlines()
    variants = []  # (высота, битрейт, адрес)
    for i, line in enumerate(lines[:-1]):
        if line.startswith("#EXT-X-STREAM-INF"):
            res = re.search(r"RESOLUTION=\d+x(\d+)", line)
            variants.append((int(res.group(1)) if res else 0, int(re.search(r"BANDWIDTH=(\d+)", line).group(1)), lines[i + 1]))
    if not variants:
        return master
    if height is None:
        chosen = min(variants, key=lambda v: v[1])
    else:
        chosen = min((v for v in variants if v[0] >= height), key=lambda v: (v[0], v[1]), default=max(variants))
    return urllib.parse.urljoin(master, chosen[2])


async def transcribe(url: str, relay: str, out: Path, ffmpeg: str, tracker: SpeakerTracker | None, fps: int, sample_rate: int = 16000) -> None:
    """Один проход: ffmpeg читает HLS, звук идёт в шлюз, кадры — в tracker; итоговые фразы дописываются в файл.

    Args:
        url: медиаплейлист HLS.
        relay: адрес WebSocket шлюза.
        out: файл расшифровки.
        ffmpeg: путь к ffmpeg.
        tracker: журнал говорящих или None (без имён).
        fps: кадров в секунду для tracker.
        sample_rate: частота PCM для шлюза (SPEECHKIT_SAMPLE_RATE).
    """
    hdr = "".join(f"{k}: {v}\r\n" for k, v in STREAM_HEADERS.items())
    args = [ffmpeg, "-hide_banner", "-loglevel", "error", "-headers", hdr, "-i", url,
            "-map", "0:a:0", "-ac", "1", "-ar", str(sample_rate), "-f", "s16le", "pipe:1"]
    read_fd = write_fd = None
    if tracker:
        read_fd, write_fd = os.pipe()
        args += ["-map", "0:v:0", "-vf", f"fps={fps},scale={tracker.width}:{tracker.height}", "-pix_fmt", "rgb24", "-f", "rawvideo", f"pipe:{write_fd}"]
    proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE, pass_fds=(write_fd,) if tracker else ())
    if write_fd is not None:
        os.close(write_fd)
    chunk = sample_rate * 2 * CHUNK_MS // 1000
    started = time.time()
    async with websockets.connect(relay, max_size=None) as ws:

        async def pump() -> None:
            """Шлёт звук в шлюз, пока ffmpeg его отдаёт; в конце — текстовый кадр «конец звука»."""
            while data := await proc.stdout.read(chunk):
                await ws.send(data)
            await ws.send("end")

        async def frames() -> None:
            """Читает кадры из второго выхода ffmpeg и отдаёт их tracker с временем от начала потока."""
            reader = asyncio.StreamReader(limit=tracker.frame_bytes * 2)
            transport, _ = await asyncio.get_running_loop().connect_read_pipe(
                lambda: asyncio.StreamReaderProtocol(reader), os.fdopen(read_fd, "rb", 0))
            index = 0
            try:
                while True:
                    try:
                        data = await reader.readexactly(tracker.frame_bytes)
                    except asyncio.IncompleteReadError:
                        return
                    frame = np.frombuffer(data, np.uint8).reshape(tracker.height, tracker.width, 3)
                    await asyncio.to_thread(tracker.add_frame, index / fps, frame)
                    index += 1
            finally:
                transport.close()

        async def write() -> None:
            """Дописывает итоговые фразы в файл: строка на предложение — время, имя говорящего (если известно), текст.

            Фраза SpeechKit может содержать реплики нескольких людей (в диалоге без пауз), поэтому она режется
            по словам: у каждого слова время, а кто говорил — по рамке в этот момент (segments.split).
            """
            async for raw in ws:
                event = json.loads(raw)
                if event["type"] == "final":
                    if event.get("words"):
                        logger.debug("слова: " + " ".join(f"{w[0]}@{w[1]}" for w in event["words"]))
                    if tracker and event.get("words"):
                        parts = split(event["text"], event["words"], tracker.name_at)
                    else:
                        parts = [(event["start"], tracker.speaker(event["start"], event["end"]) if tracker else None, event["text"])]
                    lines = []
                    for start, name, text in parts:
                        clock = time.strftime("%H:%M:%S", time.localtime(started + start))
                        lines.append(f"**[{clock}]{f' {name}:' if name else ''}** {text}\n\n")
                    with out.open("a", encoding="utf-8") as f:
                        f.write("".join(lines))
                elif event["type"] in ("done", "error"):
                    if event["type"] == "error":
                        raise RuntimeError(f"шлюз: {event.get('message')}")
                    return

        tasks = [pump(), write()] + ([frames()] if tracker else [])
        try:
            await asyncio.gather(*tasks)
        finally:
            if proc.returncode is None:
                proc.kill()


async def watch(live_url: str, out: Path, settings: Settings, speakers: bool = True,
                on_status: Callable[[str], None] = print, ffmpeg: str = "ffmpeg") -> None:
    """Слушает трансляцию, пока она в эфире: ждёт старта, при обрыве потока или связи переподключается.

    Args:
        live_url: ссылка для зрителей https://telemost.yandex.ru/live/<id>.
        out: файл расшифровки (дописывается).
        settings: настройки.
        speakers: определять говорящих по картинке (вариант SPEAKER_HEIGHT) или нет (самый лёгкий поток).
        on_status: куда сообщать состояние: «ждёт эфира», «в эфире», «закончилась»…
        ffmpeg: путь к ffmpeg.

    Raises:
        RuntimeError: связь не восстановилась за RECONNECT_ATTEMPTS попыток.

    Example:
        >>> await watch("https://telemost.yandex.ru/live/c696…", Path("/out/t.md"), get_settings())
    """
    out.parent.mkdir(parents=True, exist_ok=True)
    if not out.exists():
        out.write_text(f"# Трансляция Телемоста {time.strftime('%d.%m.%Y %H:%M')}\n\n{live_url}\n\n", encoding="utf-8")
    failures = 0
    while True:
        try:
            state = await asyncio.to_thread(broadcast_state, live_url, settings.telemost_state_api)
            status = state.get("status")
            if status != "ONAIR":
                if status in ("CREATED", "STARTED"):  # создана или запускается
                    on_status("ждёт эфира")
                    await asyncio.sleep(5)
                    continue
                on_status("закончилась")
                return
            url = await asyncio.to_thread(stream_url, state["player_url"], settings.speaker_height if speakers else None)
            on_status("в эфире" + (", слежу за говорящими" if speakers else ""))
            failures = 0
            tracker = SpeakerTracker(settings) if speakers else None
            await transcribe(url, settings.relay_ws, out, ffmpeg, tracker, settings.speaker_fps, settings.speechkit_sample_rate)
        except (OSError, websockets.WebSocketException, RuntimeError) as e:  # сеть, шлюз, плеер
            failures += 1
            if failures > settings.reconnect_attempts:
                raise RuntimeError(f"связь не восстановилась: {e}") from e
            on_status(f"сбой связи ({e}), повтор {failures}/{settings.reconnect_attempts}")
            await asyncio.sleep(5)
            continue
        await asyncio.sleep(2)


async def main() -> None:
    """CLI: слушает одну трансляцию и пишет расшифровку в файл."""
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("live_url")
    p.add_argument("out", type=Path)
    p.add_argument("--no-speakers", action="store_true", help="не определять говорящих (самый лёгкий поток)")
    a = p.parse_args()
    await watch(a.live_url, a.out, get_settings(), not a.no_speakers, lambda s: print(f"{time.strftime('%H:%M:%S')} {s}", flush=True))


if __name__ == "__main__":
    asyncio.run(main())
