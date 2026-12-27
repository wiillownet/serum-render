from pathlib import Path

import pytest

from serum_render.discover import compose_filename, resolve_output_paths
from serum_render.formats import PresetFormat


def test_compose_simple_preset(tmp_path: Path):
    preset = tmp_path / "Leads" / "MyPreset.fxp"
    assert compose_filename("{preset}", preset, tmp_path, 48, 127) == "MyPreset"


def test_compose_folder_preset(tmp_path: Path):
    preset = tmp_path / "Leads" / "MyPreset.fxp"
    assert compose_filename("{folder}_{preset}", preset, tmp_path, 48, 127) == "Leads_MyPreset"


def test_compose_subpath_nested(tmp_path: Path):
    preset = tmp_path / "Leads" / "Bright" / "p.fxp"
    assert compose_filename("{subpath}_{preset}", preset, tmp_path, 48, 127) == "Leads_Bright_p"


def test_compose_subpath_none_single_file_mode(tmp_path: Path):
    # Single-file mode: presets_root is None -> {subpath} collapses out
    preset = tmp_path / "p.fxp"
    assert compose_filename("{subpath}_{preset}", preset, None, 48, 127) == "p"


def test_compose_subpath_at_root(tmp_path: Path):
    # Preset directly under the root -> rel.parts == () -> subpath == ""
    preset = tmp_path / "p.fxp"
    assert compose_filename("{subpath}_{preset}", preset, tmp_path, 48, 127) == "p"


def test_compose_note_and_velocity(tmp_path: Path):
    preset = tmp_path / "p.fxp"
    result = compose_filename("{preset}_n{note}_v{velocity}", preset, tmp_path, 60, 100)
    assert result == "p_n60_v100"


def test_compose_sanitizes_preset_stem(tmp_path: Path):
    preset = tmp_path / "Leads" / "Lead [FP].fxp"
    assert compose_filename("{preset}", preset, tmp_path, 48, 127) == "Lead_FP"


def test_compose_sanitizes_folder(tmp_path: Path):
    preset = tmp_path / "Bass (Hard)" / "BA.fxp"
    assert compose_filename("{folder}_{preset}", preset, tmp_path, 48, 127) == "Bass_Hard_BA"


def test_compose_truncates_to_196(tmp_path: Path):
    # Long preset name must truncate to 196 chars to leave collision headroom.
    long_stem = "a" * 300
    preset = tmp_path / f"{long_stem}.fxp"
    result = compose_filename("{preset}", preset, tmp_path, 48, 127)
    assert len(result) == 196


def test_compose_resolved_root_with_absolute_preset(tmp_path, monkeypatch):
    # Happy path: presets_root is absolute (matches the absolute paths
    # discover_presets returns). {subpath} resolves correctly.
    monkeypatch.chdir(tmp_path)
    (tmp_path / "presets" / "Leads").mkdir(parents=True)
    preset_abs = (tmp_path / "presets" / "Leads" / "lead.fxp").resolve()
    preset_abs.write_bytes(b"")

    resolved_root = Path("presets").resolve()
    result = compose_filename("{subpath}_{preset}", preset_abs, resolved_root, 48, 127)
    assert result == "Leads_lead", (
        f"expected subpath to resolve to 'Leads'; got {result!r}"
    )


def test_compose_unresolved_root_with_absolute_preset_collapses_subpath(
    tmp_path, monkeypatch
):
    """compose_filename's contract: presets_root must be absolute (matching
    the absolute paths from discover_presets). If a caller hands it a
    relative root with absolute preset paths, relative_to() raises and
    {subpath} silently collapses to ''. This pins that contract from the
    utility side — the CLI's responsibility is to resolve presets_root
    before calling here. The CLI test double-pins it end-to-end."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "presets" / "Leads").mkdir(parents=True)
    preset_abs = (tmp_path / "presets" / "Leads" / "lead.fxp").resolve()
    preset_abs.write_bytes(b"")

    relative_root = Path("presets")  # NOT resolved — caller-error shape
    result = compose_filename("{subpath}_{preset}", preset_abs, relative_root, 48, 127)
    assert result == "lead", (
        f"expected subpath to collapse to ''; got {result!r}"
    )


def test_compose_preset_outside_root(tmp_path: Path):
    # If the preset isn't under presets_root, subpath silently becomes ""
    # (relative_to raises ValueError, which we swallow).
    preset = tmp_path / "outside" / "p.fxp"
    other_root = tmp_path / "elsewhere"
    other_root.mkdir()
    assert compose_filename("{subpath}_{preset}", preset, other_root, 48, 127) == "p"


def test_resolve_no_collisions(tmp_path: Path):
    paths = resolve_output_paths(["a", "b"], tmp_path, ".wav")
    assert paths == [str(tmp_path / "a.wav"), str(tmp_path / "b.wav")]


def test_resolve_disambiguates_collisions(tmp_path: Path):
    paths = resolve_output_paths(["dup", "dup", "dup"], tmp_path, ".wav")
    assert paths == [
        str(tmp_path / "dup.wav"),
        str(tmp_path / "dup_1.wav"),
        str(tmp_path / "dup_2.wav"),
    ]


def test_resolve_preserves_input_order(tmp_path: Path):
    paths = resolve_output_paths(["z", "a", "m"], tmp_path, ".wav")
    assert [Path(p).stem for p in paths] == ["z", "a", "m"]


def test_resolve_mixes_collisions_with_unique(tmp_path: Path):
    paths = resolve_output_paths(["dup", "unique", "dup"], tmp_path, ".wav")
    assert paths == [
        str(tmp_path / "dup.wav"),
        str(tmp_path / "unique.wav"),
        str(tmp_path / "dup_1.wav"),
    ]


def test_resolve_honors_extension(tmp_path: Path):
    paths = resolve_output_paths(["a"], tmp_path, ".npy")
    assert paths[0].endswith(".npy")


def test_resolve_empty_stem_falls_back_to_index(tmp_path: Path):
    paths = resolve_output_paths(["", "ok", ""], tmp_path, ".wav")
    assert paths == [
        str(tmp_path / "preset_0000.wav"),
        str(tmp_path / "ok.wav"),
        str(tmp_path / "preset_0002.wav"),
    ]


def test_resolve_stem_colliding_with_disambiguated_form(tmp_path: Path):
    """A later stem equal to an earlier one's bumped form must not reuse
    that path — two jobs sharing an output_path silently overwrite."""
    paths = resolve_output_paths(["foo", "foo", "foo_1"], tmp_path, ".wav")
    assert len(set(paths)) == 3
    assert paths == [
        str(tmp_path / "foo.wav"),
        str(tmp_path / "foo_1.wav"),
        str(tmp_path / "foo_1_1.wav"),
    ]


def test_resolve_disambiguated_form_seen_first(tmp_path: Path):
    # Mirror of the above: the taken name arrives before the collision.
    paths = resolve_output_paths(["foo_1", "foo", "foo"], tmp_path, ".wav")
    assert len(set(paths)) == 3
    assert paths == [
        str(tmp_path / "foo_1.wav"),
        str(tmp_path / "foo.wav"),
        str(tmp_path / "foo_2.wav"),
    ]


def test_compose_subdir_mirrors_tree(tmp_path: Path):
    preset = tmp_path / "Bass" / "Hard Bass" / "p.fxp"
    assert compose_filename("{subdir}/{preset}", preset, tmp_path, 48, 127) == (
        "Bass/Hard_Bass/p"
    )


def test_compose_subdir_sanitizes_each_component(tmp_path: Path):
    # Separators must not survive sanitization inside a component.
    preset = tmp_path / "Bass (Hard)" / "Sub / Deep" / "p.fxp"
    result = compose_filename("{subdir}/{preset}", preset, tmp_path, 48, 127)
    assert result == "Bass_Hard/Sub/Deep/p"


def test_compose_subdir_empty_collapses_separator(tmp_path: Path):
    # Preset at the root: no leading "/" left behind.
    preset = tmp_path / "p.fxp"
    assert compose_filename("{subdir}/{preset}", preset, tmp_path, 48, 127) == "p"


def test_compose_subdir_single_file_mode(tmp_path: Path):
    preset = tmp_path / "p.fxp"
    assert compose_filename("{subdir}/{preset}", preset, None, 48, 127) == "p"


def test_compose_subdir_caps_each_component(tmp_path: Path):
    long_dir = "d" * 300
    preset = tmp_path / long_dir / f"{'a' * 300}.fxp"
    parts = compose_filename("{subdir}/{preset}", preset, tmp_path, 48, 127).split("/")
    assert [len(p) for p in parts] == [196, 196]


def test_compose_subdir_cannot_escape_output_dir(tmp_path: Path):
    # ".." sanitizes to "" and drops out — no traversal above output_dir.
    preset = tmp_path / ".." / "p.fxp"
    result = compose_filename("{subdir}/{preset}", preset, tmp_path, 48, 127)
    assert ".." not in result


def test_resolve_output_paths_nests_subdir_stems(tmp_path: Path):
    paths = resolve_output_paths(["Bass/p", "Bass/p"], tmp_path, ".wav")
    assert paths == [
        str(tmp_path / "Bass" / "p.wav"),
        str(tmp_path / "Bass" / "p_1.wav"),
    ]


def test_compose_subpath_still_flattens(tmp_path: Path):
    # {subpath} keeps its underscore-joined behaviour — {subdir} is additive.
    preset = tmp_path / "Bass" / "Hard" / "p.fxp"
    assert compose_filename("{subpath}_{preset}", preset, tmp_path, 48, 127) == (
        "Bass_Hard_p"
    )


# ---- {format}: splitting a mixed batch by synth ---------------------------


def test_compose_format_token(tmp_path: Path):
    preset = tmp_path / "Bass" / "Growl.fxp"
    assert compose_filename(
        "{format}/{preset}", preset, tmp_path, 48, 127, PresetFormat.SERUM1
    ) == "serum1/Growl"
    preset2 = tmp_path / "Pads" / "Air.SerumPreset"
    assert compose_filename(
        "{format}/{preset}", preset2, tmp_path, 48, 127, PresetFormat.SERUM2
    ) == "serum2/Air"


def test_compose_format_omitted_collapses(tmp_path: Path):
    """Callers that don't pass a format still get a usable stem."""
    preset = tmp_path / "Growl.fxp"
    assert compose_filename("{format}/{preset}", preset, tmp_path, 48, 127) == "Growl"


def test_compose_format_combines_with_subdir(tmp_path: Path):
    preset = tmp_path / "Bass" / "Hard" / "Growl.fxp"
    assert compose_filename(
        "{format}/{subdir}/{preset}", preset, tmp_path, 48, 127, PresetFormat.SERUM2
    ) == "serum2/Bass/Hard/Growl"


@pytest.mark.parametrize("stems,expected", [
    (["Bass", "bass"], ["Bass", "bass_1"]),
    (["Bass", "bass", "Bass", "BASS"], ["Bass", "bass_1", "Bass_2", "BASS_3"]),
    (["Bass_1", "bass", "Bass"], ["Bass_1", "bass", "Bass_2"]),
    (["Straße", "STRASSE"], ["Straße", "STRASSE_1"]),
    (["Lead/p", "lead/P"], ["Lead/p", "lead/P_1"]),
])
def test_resolve_separates_names_that_differ_only_in_case(tmp_path: Path, stems, expected):
    """macOS and Windows disks treat these as one file by default."""
    paths = resolve_output_paths(stems, tmp_path, ".wav")
    assert paths == [str(tmp_path / f"{e}.wav") for e in expected]
