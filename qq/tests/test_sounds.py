"""Sounds between QQ and the rooms, in kinds the other side plays."""

import asyncio
import io
import shutil
import struct
import wave

import pytest

from qq_bridge import fit
from qq_bridge.fit import QQ_AUDIO, prepare, to_opus

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")


def tone(seconds=1):
    out = io.BytesIO()
    with wave.open(out, "wb") as sound:
        sound.setnchannels(1)
        sound.setsampwidth(2)
        sound.setframerate(16000)
        sound.writeframes(b"".join(struct.pack("<h", 8000 if i // 40 % 2 else -8000) for i in range(16000 * seconds)))
    return out.getvalue()


def test_a_voice_becomes_ogg_opus():
    sound = asyncio.run(to_opus(tone()))
    assert sound[:4] == b"OggS" and b"OpusHead" in sound[:100] and len(sound) < len(tone())


@pytest.mark.parametrize("data", [b"", b"no sound", b"#!SILK_V3" + bytes(200)])
def test_what_is_no_sound_is_left(data):
    assert asyncio.run(to_opus(data)) is None


def test_an_ogg_goes_to_qq_as_mp3_and_an_mp3_as_it_is():
    ogg = asyncio.run(to_opus(tone()))
    sent = asyncio.run(prepare(ogg, "m.audio", "audio/ogg", "voice.ogg"))
    assert (sent.filename, sent.file_type) == ("voice.mp3", QQ_AUDIO) and sent.data != ogg
    assert sent.data[:3] == b"ID3" or sent.data[0] == 0xFF
    again = asyncio.run(prepare(sent.data, "m.audio", "audio/mpeg", "voice.mp3"))
    assert again.data == sent.data


def test_a_sound_that_cannot_be_turned_is_offered_as_it_is(monkeypatch):
    assert asyncio.run(prepare(b"no sound", "m.audio", "audio/ogg", "voice.ogg")).data == b"no sound"
    monkeypatch.setattr(fit.shutil, "which", lambda _: None)
    assert asyncio.run(to_opus(tone())) is None
