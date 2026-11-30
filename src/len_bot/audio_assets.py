"""Bound and identify plugin audio bytes; the protocol endpoint performs any transcoding."""

from io import BytesIO
from struct import error as StructError
import wave


MAX_AUDIO_BYTES = 10_000_000


def _inspect_wav(data: bytes) -> None:
    size = int.from_bytes(data[4:8], 'little') + 8
    if not 12 <= size <= len(data):
        raise ValueError("插件 WAV 的 RIFF 长度无效")
    try:
        with wave.open(BytesIO(data[:size]), 'rb') as audio:
            frames = audio.getnframes()
            frame_size = audio.getsampwidth() * audio.getnchannels()
            if (frames <= 0 or frame_size <= 0 or audio.getframerate() <= 0
                    or frames * frame_size > size or len(audio.readframes(frames)) != frames * frame_size):
                raise ValueError("插件 WAV 的帧数、采样率或数据长度无效")
    except (EOFError, StructError, wave.Error) as error:
        raise ValueError("插件 WAV 的音频头无效") from error


def _mp3_frame(data: bytes) -> bool:
    return (len(data) >= 4 and data[0] == 0xff and data[1] & 0xe0 == 0xe0
            and data[1] & 0x18 != 0x08 and data[1] & 0x06 == 0x02
            and data[2] >> 4 not in (0, 15) and data[2] & 0x0c != 0x0c)


def inspect_audio(data: bytes) -> None:
    """Check a nonempty payload, size and a known header (not a full decode)."""
    if not isinstance(data, bytes) or not data:
        raise ValueError("插件语音须提供非空字节")
    if len(data) > MAX_AUDIO_BYTES:
        raise ValueError(f"插件语音不得超过 {MAX_AUDIO_BYTES} 字节")
    if data.startswith(b'RIFF') and data[8:12] == b'WAVE':
        _inspect_wav(data)
        return
    if len(data) >= 28 and data.startswith(b'OggS\x00') and len(data) >= 27 + data[26]:
        return
    if _mp3_frame(data) or (len(data) > 10 and data.startswith(b'ID3') and data[3] in (2, 3, 4)
                            and all(byte < 128 for byte in data[6:10])):
        return
    headers = (b'#!SILK_V3', b'\x02#!SILK_V3', b'#!AMR\n', b'#!AMR-WB\n')
    if any(data.startswith(header) and len(data) > len(header) for header in headers):
        return
    raise ValueError("无法识别插件语音格式；支持 WAV、OGG、MP3、SILK、AMR")
