import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

from serum_render.output import _BLOCK_FRAMES, write_audio


def _audio():
    # (channels, samples) float32, as the engine returns it
    return np.zeros((2, 100), dtype=np.float32)


def test_wav_written_and_transposed(tmp_path: Path):
    out = tmp_path / "a.wav"
    write_audio(_audio(), str(out), 44100, "16", "wav")
    data, sr = sf.read(str(out))
    assert sr == 44100
    assert data.shape == (100, 2)  # (samples, channels) on disk


@pytest.mark.parametrize("depth,subtype", [("16", "PCM_16"), ("24", "PCM_24"), ("32f", "FLOAT")])
def test_bit_depths(tmp_path: Path, depth, subtype):
    out = tmp_path / f"a_{depth}.wav"
    write_audio(_audio(), str(out), 44100, depth, "wav")
    info = sf.info(str(out))
    assert info.subtype == subtype


def test_npy_skips_bit_depth(tmp_path: Path):
    out = tmp_path / "a.npy"
    write_audio(_audio(), str(out), 44100, "ignored", "npy")
    arr = np.load(str(out))
    assert arr.shape == (2, 100)  # raw engine layout, no transpose


def test_creates_parent_dirs(tmp_path: Path):
    out = tmp_path / "deep" / "nested" / "a.wav"
    write_audio(_audio(), str(out), 44100, "16", "wav")
    assert out.exists()


def test_unknown_bit_depth_raises(tmp_path: Path):
    with pytest.raises(ValueError, match="bit depth"):
        write_audio(_audio(), str(tmp_path / "a.wav"), 44100, "8", "wav")


def test_unknown_format_raises(tmp_path: Path):
    with pytest.raises(ValueError, match="format"):
        write_audio(_audio(), str(tmp_path / "a.mp3"), 44100, "16", "mp3")


@pytest.mark.parametrize("depth,subtype", [("16", "PCM_16"), ("24", "PCM_24")])
def test_flac_bit_depths(tmp_path: Path, depth, subtype):
    out = tmp_path / f"a_{depth}.flac"
    write_audio(_audio(), str(out), 44100, depth, "flac")
    info = sf.info(str(out))
    assert (info.format, info.subtype, info.channels) == ("FLAC", subtype, 2)


def test_flac_rejects_float(tmp_path: Path):
    with pytest.raises(ValueError, match="flac cannot be written at bit depth '32f'"):
        write_audio(_audio(), str(tmp_path / "a.flac"), 44100, "32f", "flac")


def test_ogg_is_vorbis_and_ignores_bit_depth(tmp_path: Path):
    out = tmp_path / "a.ogg"
    write_audio(_audio(), str(out), 44100, "ignored", "ogg")
    info = sf.info(str(out))
    assert (info.format, info.subtype, info.channels) == ("OGG", "VORBIS", 2)


# ---- atomic write ---------------------------------------------------------
#
# write_audio renames a temp file into place so a killed render can never
# leave a truncated file at the target — skip_existing would otherwise skip
# that garbage forever on the re-run.


@pytest.mark.parametrize("name,fmt", [("a.wav", "wav"), ("a.npy", "npy")])
def test_no_temp_file_survives_a_successful_write(tmp_path: Path, name, fmt):
    write_audio(_audio(), str(tmp_path / name), 44100, "16", fmt)
    assert sorted(p.name for p in tmp_path.iterdir()) == [name]


def test_temp_suffix_stays_out_of_extension_globs(tmp_path: Path):
    """`a.wav.tmp`, never `a.tmp.wav` — a stray from a SIGKILL must not be
    picked up by the `*.wav` globs callers use over the output directory."""
    write_audio(_audio(), str(tmp_path / "a.wav"), 44100, "16", "wav")
    assert [p.name for p in tmp_path.glob("*.wav")] == ["a.wav"]


def test_failed_write_leaves_nothing_behind(tmp_path: Path, monkeypatch):
    """The existing unknown-format/bit-depth cases raise *before* any write,
    so the cleanup path needs a failure during one."""
    def boom(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(sf.SoundFile, "write", boom)
    with pytest.raises(RuntimeError, match="disk full"):
        write_audio(_audio(), str(tmp_path / "a.wav"), 44100, "16", "wav")
    assert list(tmp_path.iterdir()) == []


def test_long_ogg_does_not_crash(tmp_path: Path):
    """One big write needs stack memory in step with its length and kills the
    process, so this runs in a child: a regression fails instead of taking
    pytest down with it."""
    out = tmp_path / "long.ogg"
    code = (
        "import sys, numpy as np\n"
        "from serum_render.output import write_audio\n"
        "a = np.random.default_rng(0).uniform(-.3, .3, (2, 90 * 44100)).astype('float32')\n"
        "write_audio(a, sys.argv[1], 44100, '16', 'ogg')\n"
    )
    proc = subprocess.run([sys.executable, "-c", code, str(out)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert sf.info(str(out)).frames == 90 * 44100


@pytest.mark.parametrize("fmt,depth", [("wav", "24"), ("flac", "16"), ("npy", "16")])
def test_audio_longer_than_a_block_is_written_whole(tmp_path: Path, fmt, depth):
    audio = np.random.default_rng(0).uniform(-0.5, 0.5, (2, 2 * _BLOCK_FRAMES + 7)).astype(np.float32)
    out = tmp_path / f"a.{fmt}"
    write_audio(audio, str(out), 44100, depth, fmt)
    data = np.load(out).T if fmt == "npy" else sf.read(str(out))[0]
    assert data.shape == audio.T.shape
    assert np.allclose(data, audio.T, atol=2 / 2**15)
