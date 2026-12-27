"""
CliRunner coverage for serum_render.cli. These tests never reach the
worker pool — they assert argument parsing, validation, error messaging,
exit codes, default-plugin-path resolution, and the --dry-run path.

Output is read via `result.output` (the merged stream) so the suite is
portable across Click versions. The --json cases at the bottom are the
exception: stdout hygiene is only observable in a real subprocess, so
those shell out rather than using CliRunner.

Default-path resolution is stubbed in most tests: this machine may have
real Serum installs, and the CLI would otherwise silently pick them up
and proceed past the validation being tested.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import mido
import pytest
from typer.testing import CliRunner

import serum_render.cli as cli
from serum_render.cli import app
from serum_render.config import DEFAULT_MULTISAMPLE_WAIT, default_plugin_path
from serum_render.formats import PresetFormat

runner = CliRunner()


def _touch(p: Path, data: bytes = b"") -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)


@pytest.fixture
def no_defaults(monkeypatch):
    """Make default-plugin-path resolution find nothing, so tests exercise
    the explicit-flag paths regardless of what's installed on this machine."""
    monkeypatch.setattr(cli, "default_plugin_path", lambda fmt, platform=None: None)


@pytest.fixture
def fake_env(tmp_path: Path):
    """A dummy Serum 1 plugin file + a nested preset dir — valid CLI inputs
    for dry-run."""
    plugin = tmp_path / "Serum.vst"
    _touch(plugin)
    presets = tmp_path / "presets"
    _touch(presets / "Leads" / "lead.fxp")
    _touch(presets / "Bass" / "bass.fxp")
    output = tmp_path / "out"
    return plugin, presets, output


# ---- argument validation --------------------------------------------------


def test_note_and_midi_mutually_exclusive(fake_env, tmp_path, no_defaults):
    plugin, presets, output = fake_env
    midi = tmp_path / "seq.mid"
    mid = mido.MidiFile(type=1)
    mid.tracks.append(mido.MidiTrack())
    mid.save(str(midi))

    result = runner.invoke(
        app, [
            str(presets), str(output),
            "--serum1", str(plugin),
            "--note", "60",
            "--midi", str(midi),
        ]
    )
    assert result.exit_code != 0
    assert "mutually exclusive" in result.output


def test_bad_bit_depth(fake_env, no_defaults):
    plugin, presets, output = fake_env
    result = runner.invoke(
        app, [str(presets), str(output), "--serum1", str(plugin), "--bit-depth", "8"]
    )
    assert result.exit_code != 0
    assert "must be 16, 24, or 32f" in result.output


def test_bad_format(fake_env, no_defaults):
    plugin, presets, output = fake_env
    result = runner.invoke(
        app, [str(presets), str(output), "--serum1", str(plugin), "--format", "mp3"]
    )
    assert result.exit_code != 0
    assert "must be one of wav, flac, ogg, npy" in result.output


def test_flac_rejects_32f(fake_env, no_defaults):
    plugin, presets, output = fake_env
    result = runner.invoke(
        app, [str(presets), str(output), "--serum1", str(plugin),
              "--format", "flac", "--bit-depth", "32f"]
    )
    assert result.exit_code != 0
    assert "flac cannot be written at bit depth '32f'" in result.output


@pytest.mark.parametrize("fmt,ext", [("flac", ".flac"), ("ogg", ".ogg"), ("npy", ".npy")])
def test_format_sets_extension(fake_env, no_defaults, fmt, ext):
    plugin, presets, output = fake_env
    result = runner.invoke(
        app, [str(presets), str(output), "--serum1", str(plugin),
              "--format", fmt, "--dry-run"]
    )
    assert result.exit_code == 0
    assert f"lead{ext}" in result.output


def test_json_emits_job_start_before_each_result(fake_env, no_defaults, monkeypatch):
    def fake_iter_jobs(jobs, *a, on_start=None, **k):
        for job in jobs:
            on_start(job)
            yield {"status": "ok", "path": job.preset_path, "peak": 0.5}

    monkeypatch.setattr(cli, "iter_jobs", fake_iter_jobs)
    plugin, presets, output = fake_env
    result = runner.invoke(
        app, [str(presets), str(output), "--serum1", str(plugin), "--json"]
    )
    assert result.exit_code == 0
    events = _json_lines(result.stdout)
    kinds = [e["event"] for e in events]
    assert kinds == ["start", "job_start", "result", "job_start", "result", "done"]
    starts = [e["path"] for e in events if e["event"] == "job_start"]
    results = [e["path"] for e in events if e["event"] == "result"]
    assert starts == results and all(Path(p).is_absolute() for p in starts)


@pytest.mark.parametrize("flags, expected", [([], False), (["--keep-mpe"], True)])
def test_keep_mpe_flag_reaches_every_job(fake_env, no_defaults, monkeypatch, flags, expected):
    seen = []

    def fake_iter_jobs(jobs, *a, on_start=None, **k):
        seen.extend(jobs)
        return iter(())

    monkeypatch.setattr(cli, "iter_jobs", fake_iter_jobs)
    plugin, presets, output = fake_env
    result = runner.invoke(app, [str(presets), str(output), "--serum1", str(plugin), *flags])
    assert result.exit_code == 0
    assert len(seen) == 2 and all(j.keep_mpe is expected for j in seen)


def test_keep_mpe_reaches_the_provenance_log(fake_env, no_defaults, monkeypatch):
    def fake_iter_jobs(jobs, *a, on_start=None, **k):
        yield {"status": "ok", "path": jobs[0].preset_path, "peak": 0.5, "preset_version": "2.1.3", "keep_mpe": True}
        yield {"status": "ok", "path": jobs[1].preset_path, "peak": 0.5, "preset_version": "2.1.3"}

    monkeypatch.setattr(cli, "iter_jobs", fake_iter_jobs)
    plugin, presets, output = fake_env
    runner.invoke(app, [str(presets), str(output), "--serum1", str(plugin)])
    lines = [json.loads(s) for s in (output / "serum-render-provenance.jsonl").read_text().splitlines()]
    assert [line.get("keep_mpe") for line in lines] == [True, None]


def test_provenance_in_start_event_and_folder_log(fake_env, no_defaults, monkeypatch):
    def fake_iter_jobs(jobs, *a, on_start=None, **k):
        yield {"status": "ok", "path": jobs[0].preset_path, "peak": 0.5,
               "preset_version": "2.1.3", "preset_header_version": "2.1.4",
               "preset_version_mismatch": True}
        yield {"status": "error", "path": jobs[1].preset_path, "error": "boom"}

    monkeypatch.setattr(cli, "iter_jobs", fake_iter_jobs)
    plugin, presets, output = fake_env
    result = runner.invoke(
        app, [str(presets), str(output), "--serum1", str(plugin), "--json"]
    )
    events = _json_lines(result.stdout)
    prov = events[0]["provenance"]
    assert set(prov) == {"started", "serum_render", "serum2_preset_loader", "plugins"}
    assert set(prov["plugins"]) == {"serum1"}
    assert events[1]["preset_version_mismatch"] is True

    # Only the written file gets a line; it carries the run fields too.
    lines = [json.loads(s) for s in (output / "serum-render-provenance.jsonl").read_text().splitlines()]
    assert len(lines) == 1
    assert lines[0]["preset"] == events[1]["path"]
    assert not Path(lines[0]["output"]).is_absolute()
    assert (output / lines[0]["output"]).parent.is_dir()
    assert lines[0]["preset_header_version"] == "2.1.4"
    assert lines[0]["serum_render"] == prov["serum_render"]

    # A second run appends rather than replacing.
    runner.invoke(app, [str(presets), str(output), "--serum1", str(plugin), "--json"])
    assert len((output / "serum-render-provenance.jsonl").read_text().splitlines()) == 2


def test_no_provenance_log_when_nothing_is_written(fake_env, no_defaults, monkeypatch):
    def failing_iter_jobs(jobs, *a, **k):
        for job in jobs:
            yield {"status": "error", "path": job.preset_path, "error": "boom"}

    monkeypatch.setattr(cli, "iter_jobs", failing_iter_jobs)
    plugin, presets, output = fake_env
    runner.invoke(app, [str(presets), str(output), "--serum1", str(plugin)])
    assert output.is_dir()
    assert not (output / "serum-render-provenance.jsonl").exists()


def test_unwritable_provenance_log_warns_and_finishes(fake_env, no_defaults, monkeypatch):
    def fake_iter_jobs(jobs, *a, **k):
        for job in jobs:
            yield {"status": "ok", "path": job.preset_path, "peak": 0.5, "preset_version": None}

    monkeypatch.setattr(cli, "iter_jobs", fake_iter_jobs)
    plugin, presets, output = fake_env
    (output / "serum-render-provenance.jsonl").mkdir(parents=True)  # open() fails
    result = runner.invoke(
        app, [str(presets), str(output), "--serum1", str(plugin), "--json"]
    )
    assert result.exit_code == 0
    assert result.stderr.count("provenance log not written") == 1
    events = _json_lines(result.stdout)
    assert [e["event"] for e in events].count("result") == 2
    assert events[-1]["event"] == "done" and events[-1]["ok"] == 2


def test_dry_run_start_carries_provenance(fake_env, no_defaults):
    plugin, presets, output = fake_env
    result = runner.invoke(
        app, [str(presets), str(output), "--serum1", str(plugin), "--json", "--dry-run"]
    )
    assert set(_json_lines(result.stdout)[0]["provenance"]["plugins"]) == {"serum1"}


def test_worker_death_aborts_with_summary(fake_env, no_defaults, monkeypatch):
    from serum_render.pool import WorkerDied

    def dying_iter_jobs(jobs, *a, **k):
        yield {"status": "ok", "path": jobs[0].preset_path, "peak": 0.5}
        raise WorkerDied("A worker process died; 1 preset(s) left unrendered.")

    monkeypatch.setattr(cli, "iter_jobs", dying_iter_jobs)
    plugin, presets, output = fake_env
    result = runner.invoke(
        app, [str(presets), str(output), "--serum1", str(plugin), "--json"]
    )
    assert result.exit_code == 1
    events = _json_lines(result.stdout)
    assert events[-1]["event"] == "done"
    assert events[-1]["ok"] == 1
    assert "worker process died" in events[-1]["aborted"]
    assert "ABORTED" in result.output


def test_duration_zero_rejected(fake_env, no_defaults):
    plugin, presets, output = fake_env
    result = runner.invoke(
        app, [str(presets), str(output), "--serum1", str(plugin), "--duration", "0"]
    )
    assert result.exit_code != 0
    assert "duration must be > 0" in result.output


@pytest.mark.parametrize("flag", ["--duration", "--tail"])
@pytest.mark.parametrize("value", ["nan", "inf"])
def test_non_finite_times_rejected(fake_env, no_defaults, flag, value):
    plugin, presets, output = fake_env
    result = runner.invoke(
        app, [str(presets), str(output), "--serum1", str(plugin), flag, value, "--dry-run"]
    )
    assert result.exit_code == 2
    assert flag in result.output


def test_tail_zero_accepted_in_dry_run(fake_env, no_defaults):
    # tail=0 is valid (percussive) and must not error out.
    plugin, presets, output = fake_env
    result = runner.invoke(
        app, [
            str(presets), str(output),
            "--serum1", str(plugin),
            "--tail", "0",
            "--dry-run",
        ]
    )
    assert result.exit_code == 0, result.output


def test_sample_rate_zero_rejected(fake_env, no_defaults):
    plugin, presets, output = fake_env
    result = runner.invoke(
        app, [
            str(presets), str(output),
            "--serum1", str(plugin),
            "--sample-rate", "0",
        ]
    )
    assert result.exit_code != 0
    # Typer surfaces `min=1` violations with an "Invalid value" range message.
    assert "Invalid value" in result.output and "sample-rate" in result.output


# ---- plugin resolution: flags + defaults -----------------------------------


def test_no_flag_and_no_default_rejected(tmp_path, no_defaults):
    """No --serum1 and no default install found -> clean flag-language error."""
    presets = tmp_path / "presets"
    _touch(presets / "a.fxp")
    result = runner.invoke(app, [str(presets), str(tmp_path / "out")])
    assert result.exit_code == 2
    assert ".fxp" in result.output
    assert "--serum1" in result.output
    assert "no default" in result.output


def test_default_plugin_used_when_flag_omitted(tmp_path, monkeypatch):
    """With a (stubbed) default install present, the flag is optional and
    the CLI announces which default it picked."""
    fake_default = tmp_path / "DefaultSerum.vst"
    _touch(fake_default)
    monkeypatch.setattr(
        cli, "default_plugin_path", lambda fmt, platform=None: fake_default
    )
    presets = tmp_path / "presets"
    _touch(presets / "a.fxp")
    result = runner.invoke(
        app, [str(presets), str(tmp_path / "out"), "--dry-run"]
    )
    assert result.exit_code == 0, result.output
    assert "Using default Serum 1 plugin" in result.output
    assert str(fake_default) in result.output


def test_explicit_flag_beats_default(tmp_path, monkeypatch):
    """--serum1 wins over an existing default; no default announcement."""
    fake_default = tmp_path / "DefaultSerum.vst"
    _touch(fake_default)
    monkeypatch.setattr(
        cli, "default_plugin_path", lambda fmt, platform=None: fake_default
    )
    explicit = tmp_path / "MySerum.vst"
    _touch(explicit)
    presets = tmp_path / "presets"
    _touch(presets / "a.fxp")
    result = runner.invoke(
        app, [str(presets), str(tmp_path / "out"), "--serum1", str(explicit), "--dry-run"]
    )
    assert result.exit_code == 0, result.output
    assert "Using default" not in result.output


def test_default_only_resolved_for_discovered_formats(tmp_path, monkeypatch):
    """An fxp-only preset dir must not resolve (or announce) a Serum 2
    default — no unused synth gets booted."""
    fake_default = tmp_path / "Default.vst"
    _touch(fake_default)
    monkeypatch.setattr(
        cli, "default_plugin_path", lambda fmt, platform=None: fake_default
    )
    presets = tmp_path / "presets"
    _touch(presets / "a.fxp")
    result = runner.invoke(
        app, [str(presets), str(tmp_path / "out"), "--dry-run"]
    )
    assert result.exit_code == 0, result.output
    assert "Serum 1 plugin" in result.output
    assert "Serum 2 plugin" not in result.output


def test_serum2_files_without_serum2_flag(tmp_path, no_defaults):
    """Discovering .SerumPreset files without --serum2 (and no default)
    must error naming the missing flag, not silently dispatch them."""
    plugin = tmp_path / "Serum.vst"
    _touch(plugin)
    presets = tmp_path / "presets"
    _touch(presets / "a.SerumPreset")
    result = runner.invoke(
        app, [str(presets), str(tmp_path / "out"), "--serum1", str(plugin)]
    )
    assert result.exit_code == 2
    assert ".SerumPreset" in result.output
    assert "--serum2" in result.output


def test_fxp_files_without_serum1_flag(tmp_path, no_defaults):
    plugin = tmp_path / "Serum2.vst3"
    _touch(plugin)
    presets = tmp_path / "presets"
    _touch(presets / "a.fxp")
    result = runner.invoke(
        app, [str(presets), str(tmp_path / "out"), "--serum2", str(plugin)]
    )
    assert result.exit_code == 2
    assert ".fxp" in result.output
    assert "--serum1" in result.output


def test_mixed_dir_requires_both_flags(tmp_path, no_defaults):
    plugin = tmp_path / "Serum.vst"
    _touch(plugin)
    presets = tmp_path / "presets"
    _touch(presets / "a.fxp")
    _touch(presets / "b.SerumPreset")
    result = runner.invoke(
        app, [str(presets), str(tmp_path / "out"), "--serum1", str(plugin)]
    )
    assert result.exit_code == 2
    assert "--serum2" in result.output


def test_mixed_dir_with_both_flags_passes_validation(tmp_path, no_defaults):
    serum1_plugin = tmp_path / "Serum.vst"
    serum2_plugin = tmp_path / "Serum2.vst3"
    _touch(serum1_plugin)
    _touch(serum2_plugin)
    presets = tmp_path / "presets"
    _touch(presets / "a.fxp")
    _touch(presets / "b.SerumPreset")
    result = runner.invoke(
        app, [
            str(presets), str(tmp_path / "out"),
            "--serum1", str(serum1_plugin),
            "--serum2", str(serum2_plugin),
            "--dry-run",
        ]
    )
    assert result.exit_code == 0, result.output
    assert "a.fxp" in result.output
    assert "b.SerumPreset" in result.output


# ---- path validation ------------------------------------------------------


def test_missing_serum1_plugin(tmp_path, no_defaults):
    presets = tmp_path / "presets"
    _touch(presets / "a.fxp")
    result = runner.invoke(
        app, [
            str(presets),
            str(tmp_path / "out"),
            "--serum1", str(tmp_path / "nope.vst"),
        ]
    )
    assert result.exit_code == 2
    assert "Plugin not found" in result.output


def test_missing_serum2_plugin(tmp_path, no_defaults):
    presets = tmp_path / "presets"
    _touch(presets / "a.SerumPreset")
    result = runner.invoke(
        app, [
            str(presets),
            str(tmp_path / "out"),
            "--serum2", str(tmp_path / "nope.vst3"),
        ]
    )
    assert result.exit_code == 2
    assert "Plugin not found" in result.output


def test_old_serum2_loader_exits_before_rendering(tmp_path, no_defaults, monkeypatch):
    plugin = tmp_path / "Serum2.vst3"
    _touch(plugin)
    presets = tmp_path / "presets"
    _touch(presets / "a.SerumPreset")
    monkeypatch.setattr("importlib.metadata.version", lambda name: "0.1.3")
    result = runner.invoke(
        app, [str(presets), str(tmp_path / "out"), "--serum2", str(plugin)]
    )
    assert result.exit_code == 2
    assert "0.1.3 is too old" in result.output
    assert not (tmp_path / "out").exists()


def test_missing_presets(tmp_path, no_defaults):
    plugin = tmp_path / "Serum.vst"
    _touch(plugin)
    result = runner.invoke(
        app, [
            str(tmp_path / "nope"),
            str(tmp_path / "out"),
            "--serum1", str(plugin),
        ]
    )
    assert result.exit_code == 2
    assert "Presets path not found" in result.output


def test_output_is_existing_file(fake_env, tmp_path, no_defaults):
    plugin, presets, _ = fake_env
    existing_file = tmp_path / "not_a_dir.txt"
    existing_file.write_bytes(b"hello")
    result = runner.invoke(
        app, [str(presets), str(existing_file), "--serum1", str(plugin)]
    )
    assert result.exit_code == 2
    assert "not a directory" in result.output


def test_no_preset_files_found_in_presets_dir(tmp_path, no_defaults):
    plugin = tmp_path / "Serum.vst"
    _touch(plugin)
    empty_presets = tmp_path / "empty_presets"
    empty_presets.mkdir()
    result = runner.invoke(
        app, [
            str(empty_presets),
            str(tmp_path / "out"),
            "--serum1", str(plugin),
        ]
    )
    # Warning + exit 0 when nothing matches.
    assert result.exit_code == 0
    assert "No supported preset files" in result.output


# ---- MIDI error handling --------------------------------------------------


def test_missing_midi_file(fake_env, tmp_path, no_defaults):
    plugin, presets, output = fake_env
    result = runner.invoke(
        app, [
            str(presets), str(output),
            "--serum1", str(plugin),
            "--midi", str(tmp_path / "nope.mid"),
        ]
    )
    assert result.exit_code == 2
    assert "MIDI file not found" in result.output


def test_type2_midi_file_clean_error(fake_env, tmp_path, no_defaults):
    plugin, presets, output = fake_env
    type2_midi = tmp_path / "type2.mid"
    mid = mido.MidiFile(type=2)
    mid.tracks.append(mido.MidiTrack())
    mid.save(str(type2_midi))

    result = runner.invoke(
        app, [
            str(presets), str(output),
            "--serum1", str(plugin),
            "--midi", str(type2_midi),
        ]
    )
    assert result.exit_code == 2
    assert "Type 2" in result.output
    # No raw traceback should leak through.
    assert "Traceback" not in result.output


def test_corrupt_midi_file_clean_error(fake_env, tmp_path, no_defaults):
    plugin, presets, output = fake_env
    bad = tmp_path / "bad.mid"
    bad.write_bytes(b"not a midi file")

    result = runner.invoke(
        app, [
            str(presets), str(output),
            "--serum1", str(plugin),
            "--midi", str(bad),
        ]
    )
    assert result.exit_code == 2
    assert "Error reading MIDI file" in result.output
    assert "Traceback" not in result.output


# ---- --dry-run + relative-path {subpath} regression -----------------------


def test_dry_run_prints_plan_without_rendering(fake_env, no_defaults):
    plugin, presets, output = fake_env
    result = runner.invoke(
        app, [str(presets), str(output), "--serum1", str(plugin), "--dry-run"]
    )
    assert result.exit_code == 0
    out = result.output
    assert "Would render" in out
    # Pin both sides of the input -> output mapping.
    assert " -> " in out
    assert "lead.fxp" in out and "lead.wav" in out
    assert "bass.fxp" in out and "bass.wav" in out
    # Output directory must not have been created when --dry-run.
    assert not output.exists()


def test_dry_run_with_relative_presets_dir_resolves_subpath(
    tmp_path, monkeypatch, no_defaults
):
    """Regression pin: a relative PRESETS arg must still produce a
    non-empty {subpath} — the CLI must resolve presets_root before
    composing filenames, or relative_to() fails silently."""
    plugin = tmp_path / "Serum.vst"
    plugin.write_bytes(b"")
    (tmp_path / "presets" / "Leads").mkdir(parents=True)
    (tmp_path / "presets" / "Leads" / "lead.fxp").write_bytes(b"")
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(
        app,
        [
            "presets",  # relative — the exact shape the bug needed
            "out",
            "--serum1", str(plugin),
            "--filename-template",
            "{subpath}_{preset}",
            "--dry-run",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "Leads_lead.wav" in result.output


# ---- --json event stream --------------------------------------------------
#
# Stdout hygiene is asserted in a real subprocess, not through CliRunner:
# CliRunner patches sys.stdout in-process, so it cannot see writes that
# reach the real fd 1 (loky workers, and rich's final Progress renderable).
# The content assertions below use CliRunner and are stream-agnostic, so
# they stay portable across Click/Typer versions the way the rest of this
# module is.


def _json_lines(text: str) -> list[dict]:
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def test_json_dry_run_emits_one_start_event(fake_env, no_defaults):
    plugin, presets, output = fake_env
    result = runner.invoke(
        app,
        [str(presets), str(output), "--serum1", str(plugin), "--dry-run", "--json"],
    )
    assert result.exit_code == 0, result.output
    events = _json_lines(result.stdout)
    assert len(events) == 1
    assert events[0]["event"] == "start"
    assert events[0]["schema"] == 1
    assert events[0]["total"] == 2  # fake_env plants two .fxp files


def test_json_no_presets_still_emits_start_and_done(tmp_path, no_defaults):
    """Exit 0 with an empty stream is indistinguishable from success, and a
    mistyped preset directory is the likeliest way to reach this branch."""
    plugin = tmp_path / "Serum.vst"
    _touch(plugin)
    empty = tmp_path / "empty"
    empty.mkdir()
    result = runner.invoke(
        app, [str(empty), str(tmp_path / "out"), "--serum1", str(plugin), "--json"]
    )
    assert result.exit_code == 0
    events = _json_lines(result.stdout)
    assert [e["event"] for e in events] == ["start", "done"]
    assert events[0]["total"] == 0
    assert events[1] == {
        "event": "done", "ok": 0, "skipped": 0, "failed": 0, "elapsed": 0.0,
    }


def _run_cli(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "serum_render", *args],
        capture_output=True,
        text=True,
    )


def test_json_stdout_is_pure_ndjson_in_a_real_process(fake_env):
    """The assertion CliRunner cannot make: nothing else reaches fd 1."""
    plugin, presets, output = fake_env
    proc = _run_cli(
        [str(presets), str(output), "--serum1", str(plugin), "--dry-run", "--json"]
    )
    assert proc.returncode == 0, proc.stderr
    events = _json_lines(proc.stdout)
    assert len(events) == 1 and events[0]["total"] == 2


@pytest.mark.skipif(
    default_plugin_path(PresetFormat.SERUM1) is None,
    reason="No default Serum 1 install to trigger the fallback notice.",
)
def test_json_default_plugin_notice_goes_to_stderr(fake_env):
    """The notice is diagnostic, so it must not land in the event stream."""
    _plugin, presets, output = fake_env
    proc = _run_cli([str(presets), str(output), "--dry-run", "--json"])
    assert proc.returncode == 0, proc.stderr
    assert "Using default" in proc.stderr
    assert "Using default" not in proc.stdout
    assert _json_lines(proc.stdout)  # still parses cleanly


# ---- --skip-missing-format ------------------------------------------------
#
# The common single-synth install: a library holding both formats with only
# one plugin present. Without the flag cli.py refuses the whole batch, which
# makes such a library entirely unrenderable.


@pytest.fixture
def mixed_env(tmp_path: Path):
    """A Serum 1 plugin plus a library holding one preset of each format."""
    plugin = tmp_path / "Serum.vst"
    _touch(plugin)
    presets = tmp_path / "presets"
    _touch(presets / "one.fxp")
    _touch(presets / "two.SerumPreset")
    return plugin, presets, tmp_path / "out"


def test_mixed_library_without_the_flag_refuses_the_whole_batch(mixed_env, no_defaults):
    """Default behaviour is unchanged: a missing plugin fails loudly rather
    than quietly rendering half a library."""
    plugin, presets, output = mixed_env
    result = runner.invoke(app, [str(presets), str(output), "--serum1", str(plugin)])
    assert result.exit_code == 2
    assert "--serum2" in result.output


def test_skip_missing_format_counts_dropped_presets_in_total(mixed_env, no_defaults):
    """`total` covers every preset the run reports on, matching how
    skip-existing skips are already counted inside it."""
    plugin, presets, output = mixed_env
    result = runner.invoke(
        app,
        [str(presets), str(output), "--serum1", str(plugin),
         "--skip-missing-format", "--dry-run", "--json"],
    )
    assert result.exit_code == 0, result.output
    events = _json_lines(result.stdout)
    assert len(events) == 1
    assert events[0]["total"] == 2  # one renderable, one dropped


def test_skip_missing_format_reports_dropped_presets_as_skipped(
    mixed_env, no_defaults, monkeypatch
):
    """The dropped presets arrive as ordinary skipped results carrying a
    reason, so a consumer can tell them from skip-existing skips without a
    new status value — and `done`'s counts still reconcile."""
    plugin, presets, output = mixed_env
    # No plugin to render the .fxp with, so stand in for the pool.
    monkeypatch.setattr(cli, "iter_jobs", lambda *a, **k: iter([]))
    result = runner.invoke(
        app,
        [str(presets), str(output), "--serum1", str(plugin),
         "--skip-missing-format", "--json"],
    )
    assert result.exit_code == 0, result.output
    events = _json_lines(result.stdout)
    assert [e["event"] for e in events] == ["start", "result", "done"]
    assert events[1]["status"] == "skipped"
    assert events[1]["reason"] == "no_plugin"
    assert events[1]["path"].endswith("two.SerumPreset")
    assert events[2]["skipped"] == 1


def test_skip_missing_format_still_exits_2_when_nothing_is_renderable(
    tmp_path: Path, no_defaults
):
    """An empty batch is the same misconfiguration the flag tolerates
    partially — tolerating it completely would exit 0 having done nothing."""
    plugin = tmp_path / "Serum.vst"
    _touch(plugin)
    presets = tmp_path / "presets"
    _touch(presets / "only.SerumPreset")
    result = runner.invoke(
        app,
        [str(presets), str(tmp_path / "out"), "--serum1", str(plugin),
         "--skip-missing-format"],
    )
    assert result.exit_code == 2
    assert "nothing to render" in result.output.lower()


@pytest.mark.parametrize(
    "flags, expected", [([], DEFAULT_MULTISAMPLE_WAIT), (["--multisample-wait", "0"], 0.0), (["--multisample-wait", "7.5"], 7.5)]
)
def test_multisample_wait_flag_reaches_every_job(fake_env, no_defaults, monkeypatch, flags, expected):
    seen = []

    def fake_iter_jobs(jobs, *a, on_start=None, **k):
        seen.extend(jobs)
        return iter(())

    monkeypatch.setattr(cli, "iter_jobs", fake_iter_jobs)
    plugin, presets, output = fake_env
    result = runner.invoke(app, [str(presets), str(output), "--serum1", str(plugin), *flags])
    assert result.exit_code == 0
    assert len(seen) == 2 and all(j.multisample_wait == expected for j in seen)


@pytest.mark.parametrize("bad", ["-1", "inf", "nan"])
def test_multisample_wait_flag_refuses_bad_values(fake_env, no_defaults, bad):
    plugin, presets, output = fake_env
    result = runner.invoke(app, [str(presets), str(output), "--serum1", str(plugin), "--multisample-wait", bad])
    assert result.exit_code == 2
    assert "--multisample-wait" in result.output
