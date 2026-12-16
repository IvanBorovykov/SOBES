"""WASAPI loopback capture at the output's native rate -> 16 kHz mono PCM16."""

import array
import audioop
import math
import threading

import pyaudiowpatch as pyaudio


TAPS = 31
CUTOFF_HZ = 7000


def lowpass_taps(rate):
    """Hamming-windowed sinc with unity DC gain: removes what would alias above 8 kHz."""
    fc, middle = CUTOFF_HZ / rate, TAPS // 2
    taps = [(math.sin(2 * math.pi * fc * (i - middle)) / (math.pi * (i - middle)) if i != middle else 2 * fc)
            * (.54 - .46 * math.cos(2 * math.pi * i / (TAPS - 1))) for i in range(TAPS)]
    total = sum(taps)
    return [tap / total for tap in taps]


class PcmConverter:
    def __init__(self, rate, channels):
        self.rate, self.channels = rate, channels
        self.state = None
        self.pending = bytearray()
        # audioop.ratecv only interpolates; without a low-pass, 8-24 kHz folds into speech.
        self.taps = lowpass_taps(rate) if rate > 16000 else None
        self.history = None

    def _lowpass(self, data):
        # 32-bit samples (<<16) at half scale keep headroom and avoid per-tap rounding loss.
        wide = audioop.lin2lin(data, 2, 4)
        if self.history is None:
            self.history = wide[:4] * (TAPS - 1)
        wide = self.history + wide
        count = len(data) // 2
        out = audioop.mul(wide[:count * 4], 4, self.taps[0] / 2)
        for index in range(1, TAPS):
            out = audioop.add(out, audioop.mul(wide[index * 4:(index + count) * 4], 4, self.taps[index] / 2), 4)
        self.history = wide[-(TAPS - 1) * 4:]
        out = audioop.mul(audioop.bias(out, 4, 1 << 14), 4, 2)  # round, then clip at full scale
        return audioop.lin2lin(out, 4, 2)

    def feed(self, data):
        if self.channels == 2:
            data = audioop.tomono(data, 2, .5, .5)
        elif self.channels > 2:
            samples = array.array('h', data)
            data = array.array('h', (round(sum(samples[i:i + self.channels]) / self.channels)
                                    for i in range(0, len(samples), self.channels))).tobytes()
        if self.taps and data:
            data = self._lowpass(data)
        if self.rate != 16000:
            data, self.state = audioop.ratecv(data, 2, 1, self.rate, 16000, self.state)
        self.pending.extend(data)
        while len(self.pending) >= 640:
            frame = bytes(self.pending[:640])
            del self.pending[:640]
            yield frame


class WindowsSystemAudio:
    def __init__(self, on_audio, on_error, on_ready=lambda: None):
        self._stop = threading.Event()
        self._on_audio, self._on_error, self._on_ready = on_audio, on_error, on_ready
        self._worker = threading.Thread(target=self._run, daemon=True, name='wasapi-loopback')
        self._worker.start()

    def _run(self):
        try:
            with pyaudio.PyAudio() as pa:
                device = pa.get_default_wasapi_loopback()
                rate, channels = int(device['defaultSampleRate']), int(device['maxInputChannels'])
                if channels < 1:
                    raise ValueError('Устройство вывода не поддерживает loopback.')
                converter = PcmConverter(rate, channels)
                with pa.open(format=pyaudio.paInt16, channels=channels, rate=rate, input=True,
                             input_device_index=device['index'], frames_per_buffer=max(1, rate // 50)) as stream:
                    if self._stop.is_set():
                        return
                    self._on_ready()
                    while not self._stop.is_set():
                        # A short CPU stall (e.g. while screen sharing) overflows WASAPI's buffer.
                        # Raising here used to stop capture for good: lose a few ms, keep listening.
                        data = stream.read(max(1, rate // 50), exception_on_overflow=False)
                        for frame in converter.feed(data):
                            if not self._stop.is_set():
                                self._on_audio(frame)
        except (OSError, ValueError, LookupError) as error:
            if not self._stop.is_set():
                self._on_error(f'Не удалось захватить звук Windows: {error}. '
                               'Проверьте устройство вывода и повторно нажмите «Применить».')

    def close(self):
        self._stop.set()
        if threading.current_thread() is not self._worker:
            self._worker.join(timeout=2)
