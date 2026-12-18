"""Потоковое распознавание через Yandex SpeechKit API v3 (gRPC RecognizeStreaming)."""

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field

import grpc
from yandex.cloud.ai.stt.v3 import stt_pb2, stt_service_pb2_grpc

from settings import Settings

logger = logging.getLogger(__name__)

Receive = Callable[[], Awaitable[bytes | None]]
Send = Callable[[dict], Awaitable[None]]
FATAL = {grpc.StatusCode.UNAUTHENTICATED, grpc.StatusCode.PERMISSION_DENIED, grpc.StatusCode.INVALID_ARGUMENT}


@dataclass
class _Session:
    """Состояние клиентской сессии поверх одного или нескольких gRPC-потоков.

    Attributes:
        language: код языка или "auto".
        sent_ms: сколько звука уже отправлено в SpeechKit, мс (сдвиг времени для нового потока).
        finished: клиент закончил присылать звук.
        pending: сырые финальные фразы по final_index, ждут нормализованный текст.
    """

    language: str
    sent_ms: float = 0.0
    finished: bool = False
    pending: dict[int, dict] = field(default_factory=dict)


class SpeechKitService:
    """Шлюз к SpeechKit: каждому клиенту — потоковая сессия; если SpeechKit закрыл поток, открывается новый.

    Example:
        >>> service = SpeechKitService(get_settings())
        >>> await service.start()
        >>> await service.transcribe(receive, send, trace="5f0c…", language="ru-RU")
    """

    def __init__(self, settings: Settings) -> None:
        """Сохраняет настройки; соединение открывает start().

        Args:
            settings: параметры SpeechKit.
        """
        self.settings = settings
        self.channel: grpc.aio.Channel | None = None
        self.stub: stt_service_pb2_grpc.RecognizerStub | None = None
        self.bytes_per_ms = settings.sample_rate * 2 / 1000

    async def start(self) -> None:
        """Проверяет ключ и TLS-соединение с SpeechKit.

        Raises:
            RuntimeError: ключа нет или API недоступен.
        """
        if not self.settings.api_key:
            raise RuntimeError("не задан SPEECHKIT_API_KEY")
        self.channel = grpc.aio.secure_channel(self.settings.endpoint, grpc.ssl_channel_credentials())
        try:
            await asyncio.wait_for(self.channel.channel_ready(), self.settings.connect_timeout_s)
        except TimeoutError as e:
            raise RuntimeError(f"{self.settings.endpoint} недоступен за {self.settings.connect_timeout_s} с") from e
        self.stub = stt_service_pb2_grpc.RecognizerStub(self.channel)

    async def close(self) -> None:
        """Закрывает gRPC-канал."""
        if self.channel:
            await self.channel.close()

    async def transcribe(self, receive: Receive, send: Send, trace: str, language: str | None = None) -> None:
        """Пересылает звук клиента в SpeechKit и отдаёт клиенту текст, пока звук не кончится.

        Клиенту уходят события {"type": "partial", "text", "start"},
        {"type": "final", "text", "start", "end", "words"} и в конце {"type": "done"}; время — секунды от начала сессии.

        Args:
            receive: следующий кусок PCM s16le моно или None, когда звук кончился.
            send: отправка события клиенту.
            trace: идентификатор сессии для логов и заголовка x-client-request-id.
            language: код языка ("ru-RU", "auto"); по умолчанию из настроек.

        Raises:
            RuntimeError: SpeechKit отказал (ключ, параметры) или раз за разом закрывает поток без ответа.
        """
        audio: asyncio.Queue[bytes | None] = asyncio.Queue()
        pump = asyncio.create_task(self._pump(receive, audio))
        session = _Session(language=language or self.settings.language)
        failures = 0
        try:
            while not session.finished:
                offset_ms, answered = session.sent_ms, False
                try:
                    call = self.stub.RecognizeStreaming(self._requests(audio, session), metadata=self._metadata(trace))
                    async for response in call:
                        answered = True
                        await self._handle(response, offset_ms, session, send, trace)
                except grpc.aio.AioRpcError as e:
                    if e.code() in FATAL:
                        raise RuntimeError(f"SpeechKit: {e.code().name}: {e.details()}") from e
                    logger.warning(f"Trace: {trace} | SpeechKit оборвал поток: {e.code().name}: {e.details()}")
                await self._flush(session, send)
                failures = 0 if answered else failures + 1
                if failures > self.settings.max_retries:
                    raise RuntimeError(f"SpeechKit {failures} раз подряд закрыл поток без ответа")
                if not session.finished:
                    logger.info(f"Trace: {trace} | новый поток SpeechKit с {session.sent_ms / 1000:.1f} с")
                    await asyncio.sleep(min(2**failures - 1, 10))
            await send({"type": "done"})
        finally:
            pump.cancel()

    @staticmethod
    async def _pump(receive: Receive, audio: asyncio.Queue[bytes | None]) -> None:
        """Перекладывает звук клиента в очередь; None в конце — даже если клиент отвалился.

        Args:
            receive: источник звука клиента.
            audio: очередь для gRPC-потоков.
        """
        try:
            while (chunk := await receive()) is not None:
                audio.put_nowait(chunk)
        finally:
            audio.put_nowait(None)

    async def _requests(self, audio: asyncio.Queue[bytes | None], session: _Session) -> AsyncIterator[stt_pb2.StreamingRequest]:
        """Запросы одного gRPC-потока: настройки сессии, затем звук из общей очереди.

        Args:
            audio: очередь звука клиента.
            session: состояние сессии; здесь растёт sent_ms и выставляется finished.

        Yields:
            StreamingRequest с session_options или chunk.
        """
        yield stt_pb2.StreamingRequest(session_options=self._options(session.language))
        while (chunk := await audio.get()) is not None:
            session.sent_ms += len(chunk) / self.bytes_per_ms
            yield stt_pb2.StreamingRequest(chunk=stt_pb2.AudioChunk(data=chunk))
        session.finished = True

    async def _handle(self, response: stt_pb2.StreamingResponse, offset_ms: float, session: _Session, send: Send, trace: str) -> None:
        """Переводит ответ SpeechKit в события клиента.

        Сырой final (без пунктуации) ждёт final_refinement с нормализованным текстом;
        если нормализация не пришла, его отправит _flush на eou_update или в конце потока.

        Args:
            response: ответ SpeechKit.
            offset_ms: сколько звука ушло в предыдущие потоки сессии.
            session: состояние сессии.
            send: отправка события клиенту.
            trace: идентификатор сессии для логов.
        """
        event = response.WhichOneof("Event")
        if event == "partial" and response.partial.alternatives:
            alt = response.partial.alternatives[0]
            await send({"type": "partial", "text": alt.text, "start": round((offset_ms + alt.start_time_ms) / 1000, 2)})
        elif event == "final" and response.final.alternatives and response.final.alternatives[0].text.strip():
            alt = response.final.alternatives[0]
            session.pending[response.audio_cursors.final_index] = {
                "type": "final",
                "text": alt.text,
                "start": round((offset_ms + alt.start_time_ms) / 1000, 2),
                "end": round((offset_ms + alt.end_time_ms) / 1000, 2),
                # слова сырого текста со временем, с — чтобы клиент мог разрезать фразу по говорящим
                "words": [[w.text, round((offset_ms + w.start_time_ms) / 1000, 2), round((offset_ms + w.end_time_ms) / 1000, 2)] for w in alt.words],
            }
            if not self.settings.text_normalization:
                await self._flush(session, send)
        elif event == "final_refinement":
            item = session.pending.pop(response.final_refinement.final_index, None)
            alts = response.final_refinement.normalized_text.alternatives
            if item:
                item["text"] = alts[0].text if alts and alts[0].text.strip() else item["text"]
                await send(item)
        elif event == "eou_update":
            await self._flush(session, send)
        elif event == "status_code":
            code = stt_pb2.CodeType.Name(response.status_code.code_type)
            if code == "WARNING" or (code == "CLOSED" and not session.finished):  # CLOSED после конца звука — штатно
                logger.warning(f"Trace: {trace} | SpeechKit {code}: {response.status_code.message}")

    @staticmethod
    async def _flush(session: _Session, send: Send) -> None:
        """Отправляет клиенту фразы, для которых не пришёл нормализованный текст.

        Args:
            session: состояние сессии.
            send: отправка события клиенту.
        """
        for index in sorted(session.pending):
            await send(session.pending.pop(index))

    def _options(self, language: str) -> stt_pb2.StreamingOptions:
        """Настройки распознавания для первого сообщения потока.

        Args:
            language: код языка или "auto" (без ограничения языков).

        Returns:
            StreamingOptions: сырой PCM s16le моно, нормализация и пунктуация по настройкам.
        """
        s = self.settings
        normalization = stt_pb2.TextNormalizationOptions
        model = stt_pb2.RecognitionModelOptions(
            model=s.model,
            audio_format=stt_pb2.AudioFormatOptions(
                raw_audio=stt_pb2.RawAudio(audio_encoding=stt_pb2.RawAudio.LINEAR16_PCM, sample_rate_hertz=s.sample_rate, audio_channel_count=1)
            ),
            text_normalization=normalization(
                text_normalization=normalization.TEXT_NORMALIZATION_ENABLED if s.text_normalization else normalization.TEXT_NORMALIZATION_DISABLED,
                profanity_filter=s.profanity_filter,
                literature_text=s.literature_text,
            ),
            audio_processing_type=stt_pb2.RecognitionModelOptions.REAL_TIME,
        )
        if language != "auto":
            model.language_restriction.restriction_type = stt_pb2.LanguageRestrictionOptions.WHITELIST
            model.language_restriction.language_code.append(language)
        return stt_pb2.StreamingOptions(recognition_model=model)

    def _metadata(self, trace: str) -> tuple[tuple[str, str], ...]:
        """gRPC-заголовки: авторизация ключом, id запроса и запрет логирования данных.

        Args:
            trace: идентификатор сессии.

        Returns:
            Пары заголовков для RecognizeStreaming.
        """
        return (
            ("authorization", f"Api-Key {self.settings.api_key}"),
            ("x-client-request-id", trace),
            ("x-data-logging-enabled", str(self.settings.data_logging).lower()),
        )
