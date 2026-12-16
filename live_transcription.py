"""Experimental Q input: warm STT with an ordered keypress finalization barrier."""
import asyncio
from array import array
import math
import os
from collections import deque
from dataclasses import dataclass, field
import threading
import time
import queue

from google.genai import types
from realtime_hints import RealtimeHints, Channel

PACKET_BYTES = 3200
SILENT_PACKET = bytes(PACKET_BYTES)
# 2026-12-16, real API: an open turn with no audio is closed by the server after ~30-60 s with
# "1008 The operation was aborted"; Windows loopback delivers no frames while nothing plays,
# so the app looped reconnecting and dropped questions. 100 ms of zeros keeps the turn alive.
KEEPALIVE_SECONDS = .1
# Normal finalization takes 0.3-0.55 s; the old 1.2/1.5 s limits tore the session down
# (and wiped the transcript) whenever the server was briefly slower.
QUESTION_TIMEOUT = 2.5
SERVER_FINALIZE_TIMEOUT = 4.0
# An internal turn boundary is only requested after real speech followed by a short pause.
# A noise-only turn never gets generation_complete and used to time out every 30 s.
SPEECH_RMS = 300
INTERNAL_TURN_SECONDS = 25
INTERNAL_PAUSE_SECONDS = .6

MODEL = os.environ.get('GEMINI_TRANSCRIBE_LIVE_MODEL', 'gemini-3.5-transcribe-live')
# Measured on synthetic ru-RU interview questions: these terms fix "deep dependency injection",
# "мьютексов" and "O от log n"; adding uk-UA/en-US instead turned "asyncio" into Russian slang.
VOCABULARY = ['SQL', 'WHERE', 'HAVING', 'Python', 'async def', 'time.sleep',
              'asyncio.sleep', 'бинарный поиск',
              'list', 'tuple', 'dict', 'set', 'GraphQL', 'REST API', 'event loop', 'await', 'asyncio',
              'dependency injection', 'race condition', 'mutex', 'garbage collector', 'binary search',
              'O(log n)', 'Java', 'JavaScript', 'TypeScript', 'React', 'Docker', 'Kubernetes', 'Git',
              'SOLID', 'ORM', 'JOIN', 'GROUP BY', 'HTTP', 'JSON']


@dataclass
class Finalize:
    pressed: float
    seconds: int
    event: threading.Event = field(default_factory=threading.Event)
    text: str = ''
    error: str = ''
    sent: bool = False
    final_seen: bool = False
    internal: bool = False


class TranscriptionChannel(Channel):
    def __init__(self):
        super().__init__()
        self.reset_audio()

    def reset_audio(self):
        # Cover the finalization hold and two 2s transport deadlines.
        self.audio = queue.Queue(maxsize=192000 // PACKET_BYTES)  # 100 ms packets, at most six seconds.


class LiveTranscription(RealtimeHints):
    def __init__(self, keys, on_status=None):
        self._segments = deque(maxlen=200)
        self._pending = None
        self._pcm_pending = bytearray()
        self._pcm_started = 0
        self._turn_speech = False
        self.entry_id = None
        self.metrics = {'pcm_bytes': 0, 'audio_packets': 0, 'max_queue_ms': 0}
        super().__init__(keys, MODEL, '', on_status, channel=TranscriptionChannel(), config=types.LiveConnectConfig(
            response_modalities=['TEXT'], input_audio_transcription=types.AudioTranscriptionConfig(
                language_codes=['ru-RU'], custom_vocabulary=VOCABULARY),
            realtime_input_config=types.RealtimeInputConfig(
                automatic_activity_detection=types.AutomaticActivityDetection(disabled=True))))

    def _begin_turn(self, channel):
        # STT has no answers to invalidate when someone starts talking again.
        channel.receiving = True

    async def _session(self, channel, entry, generation):
        self.entry_id = entry.id
        try:
            await super()._session(channel, entry, generation)
        finally:
            self.entry_id = None

    def _invalidate(self, channel, error=''):
        with self._condition:
            self._segments.clear()
            self._pcm_pending.clear()
            self._turn_speech = False
            if self._pending:
                self._pending.error = error or 'Распознавание переподключается'
                self._pending.event.set()
                self._pending = None
            super()._invalidate(channel, error)

    def _flush_pcm(self):
        if self._pcm_pending:
            self._channel.audio.put_nowait((self._pcm_started, bytes(self._pcm_pending)))
            self._pcm_pending.clear()

    def offer_audio(self, pcm):
        # Group five 20 ms capture frames. Keypress flushes the partial packet
        # before its marker, so batching never waits for more speech at Q.
        with self._condition:
            if not self.enabled or self._closed or not self._channel.hint.ready:
                return
            if not self._pcm_pending:
                self._pcm_started = time.monotonic()
            self._pcm_pending.extend(pcm)
            if not self._turn_speech and self._is_speech(pcm):
                self._turn_speech = True
            if len(self._pcm_pending) >= PACKET_BYTES:
                try:
                    self._flush_pcm()
                except queue.Full:
                    self._invalidate(self._channel, 'Очередь звука переполнена; переподключаюсь')

    @staticmethod
    def _is_speech(pcm):
        if len(pcm) < 2 or not any(pcm):
            return False
        samples = array('h', pcm[:len(pcm) // 2 * 2])
        return math.sqrt(sum(value * value for value in samples) / len(samples)) >= SPEECH_RMS

    async def _send_audio(self, session, data):
        await asyncio.wait_for(session.send_realtime_input(audio=types.Blob(
            data=data, mime_type='audio/pcm;rate=16000')), 2)

    async def _sender(self, channel, session, generation):
        await asyncio.wait_for(session.send_realtime_input(activity_start=types.ActivityStart()), 2)
        window_started = time.monotonic()
        window_has_speech = False
        last_speech = 0.0
        while self._current(generation):
            try:
                captured, item = await asyncio.to_thread(channel.audio.get, True, KEEPALIVE_SECONDS)
            except queue.Empty:
                # No capture frames (silent loopback, paused device): keep the open turn alive.
                if self._current(generation) and channel.hint.ready:
                    await self._send_audio(session, SILENT_PACKET)
                continue
            if not self._current(generation):
                return
            if not channel.hint.ready or time.monotonic() - captured > 6:
                raise ConnectionError('Очередь распознавания отстала; переподключаюсь')
            if isinstance(item, Finalize):
                item.sent = True
                await asyncio.wait_for(session.send_realtime_input(activity_end=types.ActivityEnd()), 2)
                # Later audio stays local until this question is finalized. It must
                # not enter the transcript frozen for the current keypress.
                if not await asyncio.to_thread(item.event.wait, SERVER_FINALIZE_TIMEOUT):
                    raise TimeoutError('Распознавание не завершило вопрос вовремя')
                if item.error and not item.internal and item.error != 'Вопрос не распознан':
                    raise ConnectionError(item.error)
                await asyncio.wait_for(session.send_realtime_input(activity_start=types.ActivityStart()), 2)
                window_started = time.monotonic()
                window_has_speech = False
            else:
                self.metrics['max_queue_ms'] = max(self.metrics['max_queue_ms'],
                                                  (time.monotonic() - captured) * 1000)
                await self._send_audio(session, item)
                self.metrics['audio_packets'] += 1
                self.metrics['pcm_bytes'] += len(item)
                now = time.monotonic()
                if self._is_speech(item):
                    window_has_speech, last_speech = True, now
                # Bound the size of a manual turn even if Q has not been pressed: only after
                # real speech and during a pause, so a question is never split in the middle.
                # These markers use the same FIFO; only one end may be outstanding.
                if now - window_started >= INTERNAL_TURN_SECONDS:
                    with self._condition:
                        if not window_has_speech:
                            window_started = now
                        elif self._pending is None and now - last_speech >= INTERNAL_PAUSE_SECONDS:
                            self._flush_pcm()
                            ticket = Finalize(now, 60, internal=True)
                            channel.audio.put_nowait((ticket.pressed, ticket))
                            self._pending = ticket
                            self._turn_speech = False

    def _receive_message(self, channel, message):
        with self._condition:
            if message.go_away:
                raise ConnectionError('Распознавание обновляет сессию')
            content = message.server_content
            if not content:
                return
            if content.input_transcription and content.input_transcription.text:
                self._segments.append((time.monotonic(), content.input_transcription.text))
                if self._pending and self._pending.sent:
                    self._pending.final_seen = True
            if content.generation_complete and self._pending and self._pending.sent:
                ticket = self._pending
                # Text streamed before the marker counts too; segments are cleared after
                # every answered keypress, so an older question cannot come back.
                ticket.text = ' '.join(text for received, text in self._segments
                                       if received >= ticket.pressed - ticket.seconds).strip()
                if not ticket.text and not ticket.internal:
                    ticket.error = 'Вопрос не распознан'
                if not ticket.internal:
                    self._segments.clear()  # Never repeat the previous button's question.
                self._pending = None
                ticket.event.set()
                self._condition.notify_all()

    def question(self, seconds, cancelled):
        deadline = time.monotonic() + QUESTION_TIMEOUT
        with self._condition:
            # An automatic turn boundary may be finishing; it normally takes ~0.4 s.
            while (self._pending is not None and self._pending.internal
                   and time.monotonic() < deadline and not cancelled()):
                self._condition.wait(.02)
            if not self.enabled or not self._channel.hint.ready:
                raise ConnectionError('Поток распознавания не подключён или на паузе')
            if self._pending is not None:
                raise ConnectionError('Предыдущая финализация ещё не завершена')
            if not self._turn_speech:
                # The server never completes a turn without speech, so don't wait for it. The
                # question may already be final from an automatic boundary during the pause.
                text = ' '.join(text for received, text in self._segments
                                if received >= time.monotonic() - seconds).strip()
                self._segments.clear()
                if not text:
                    raise ConnectionError('Вопрос не распознан')
                self.metrics['finalize_ms'] = 0
                return text
            ticket = Finalize(time.monotonic(), seconds)
            # Same lock as offer_audio: this marker follows every earlier PCM frame.
            self._flush_pcm()
            self._channel.audio.put_nowait((ticket.pressed, ticket))
            self._pending = ticket
            self._turn_speech = False
        while not cancelled():
            if ticket.event.wait(.02):
                if ticket.error:
                    raise ConnectionError(ticket.error)
                self.metrics['finalize_ms'] = (time.monotonic() - ticket.pressed) * 1000
                return ticket.text
            if time.monotonic() > deadline:
                raise TimeoutError('Распознавание не завершило вопрос вовремя')
        raise InterruptedError('Запрос отменён')

    def clear_transcript(self):
        """«Очистить»: forget heard text without tearing down a healthy connection."""
        with self._condition:
            if self._pending is None:
                self._segments.clear()

    def status(self):
        with self._condition:
            if not self.enabled:
                return 'Распознавание речи на паузе'
            hint = self._channel.hint
            state = 'подключено' if hint.ready else hint.error[:90] or 'подключается'
            return f'Распознавание речи · {state}'
