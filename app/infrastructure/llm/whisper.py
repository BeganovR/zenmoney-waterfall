import asyncio
import os
import tempfile
import wave
from contextlib import suppress
from pathlib import Path

from app.application.llm_ports import AiUnavailable


async def _run(*args: str, data: bytes = b"") -> bytes:
    process = await asyncio.create_subprocess_exec(
        *args,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        cwd="/",
        env={"PATH": os.defpath, "LANG": "C.UTF-8"},
    )
    try:
        output, _ = await process.communicate(data)
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()
    if process.returncode:
        raise AiUnavailable("Не удалось обработать запись.")
    return output


class LocalWhisper:
    model_name = "whisper.cpp-ru"
    timeout_seconds = 300

    def __init__(self, binary: str, model: str):
        self.binary = binary
        self.model = model
        self.lock = asyncio.Lock()

    async def transcribe(self, audio: bytes, filename: str) -> str:
        if not audio.startswith(b"OggS") or len(audio) > 8_000_000:
            raise AiUnavailable("Нужна голосовая запись Telegram до 8 МБ.")
        try:
            async with self.lock:
                with tempfile.TemporaryDirectory(prefix="waterfall-voice-") as temp:
                    path = str(Path(temp) / "voice.wav")
                    await _run(
                        "ffmpeg",
                        "-nostdin",
                        "-v",
                        "error",
                        "-protocol_whitelist",
                        "pipe",
                        "-f",
                        "ogg",
                        "-i",
                        "pipe:0",
                        "-vn",
                        "-t",
                        "61",
                        "-ar",
                        "16000",
                        "-ac",
                        "1",
                        "-c:a",
                        "pcm_s16le",
                        path,
                        data=audio,
                    )
                    with wave.open(path, "rb") as wav:
                        if not 0 < wav.getnframes() <= 60 * wav.getframerate():
                            raise AiUnavailable("Нужна запись до одной минуты.")
                        # Whisper uses 50 audio context positions per second. Keep padding for speech endings.
                        context = min(1500, max(900, (wav.getnframes() + 319) // 320 + 150))
                    output = await _run(
                        self.binary,
                        "-np",
                        "-nt",
                        "-nf",
                        "-ac",
                        str(context),
                        "-bs",
                        "2",
                        "-t",
                        "2",
                        "-m",
                        self.model,
                        "-l",
                        "ru",
                        "-f",
                        path,
                    )
        except (OSError, EOFError, wave.Error):
            raise AiUnavailable("Локальное распознавание недоступно.") from None
        text = " ".join(output.decode("utf-8", errors="replace").split())
        if not text or len(text) > 4000 or text.startswith(("[", "(")):
            raise AiUnavailable("Не удалось разобрать речь.")
        return text

    async def aclose(self) -> None:
        pass
