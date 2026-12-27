"""
Typer CLI entry point. Discovers presets, resolves plugin paths (explicit
flags beat platform defaults), builds typed Jobs, and drives the pool.
"""
from __future__ import annotations

import itertools
import json
import logging
import time
from pathlib import Path
from typing import Optional

import typer
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    TextColumn,
    TimeElapsedColumn,
    TimeRemainingColumn,
)

from .config import DEFAULT_MULTISAMPLE_WAIT, default_plugin_path
from .discover import (
    compose_filename,
    discover_presets,
    get_midi_duration,
    resolve_output_paths,
)
from .engine import LoaderVersionError, check_serum2_loader
from .formats import PresetFormat
from .jobs import Job
from .output import FORMATS, check_bit_depth
from .pool import WorkerDied, iter_jobs, resolve_worker_count
from .provenance import PROVENANCE_FILE, run_provenance

logger = logging.getLogger("serum_render")

app = typer.Typer(
    add_completion=False,
    help="Batch-render Serum presets (.fxp, .SerumPreset) to audio.",
)

_FLAG_FOR = {PresetFormat.SERUM1: "--serum1", PresetFormat.SERUM2: "--serum2"}
_EXT_FOR = {PresetFormat.SERUM1: ".fxp", PresetFormat.SERUM2: ".SerumPreset"}
_PLUGIN_NAME_FOR = {PresetFormat.SERUM1: "Serum 1", PresetFormat.SERUM2: "Serum 2"}


# --json stream version. Bumped only on an incompatible shape change;
# consumers should reject an unknown value rather than guess at it.
_JSON_SCHEMA = 1


def _emit(event: dict) -> None:
    """Write one NDJSON event to stdout. Under --json, stdout carries
    these and nothing else — every human-readable line goes to stderr."""
    typer.echo(json.dumps(event))


def _setup_logging(verbose: bool) -> None:
    """Only the CLI configures logging — library code uses a named logger."""
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )


@app.command()
def render(
    presets: Path = typer.Argument(..., help="Path to a single preset (.fxp or .SerumPreset) or a directory of them."),
    output: Path = typer.Argument(..., help="Output directory (created if missing)."),
    serum1: Optional[Path] = typer.Option(
        None, "--serum1",
        help="Path to a Serum 1 plugin that loads .fxp presets — the VST2 "
             "binary (.dll on Windows, .vst bundle on macOS). Defaults to "
             "the standard install location if .fxp files are being "
             "rendered and it exists.",
    ),
    serum2: Optional[Path] = typer.Option(
        None, "--serum2",
        help="Path to the Serum 2 VST3 plugin. Defaults to the standard "
             "install location if .SerumPreset files are being rendered "
             "and it exists.",
    ),
    note: Optional[int] = typer.Option(None, min=0, max=127, help="MIDI note (0-127). Default 48 (C3)."),
    velocity: int = typer.Option(127, min=1, max=127, help="MIDI velocity (1-127)."),
    duration: float = typer.Option(1.0, help="Note-on duration in seconds (> 0)."),
    tail: float = typer.Option(1.0, min=0.0, help="Release silence in seconds (>= 0)."),
    sample_rate: int = typer.Option(44100, "--sample-rate", min=1, help="Output sample rate in Hz."),
    bit_depth: str = typer.Option("16", "--bit-depth", help="Output bit depth: 16, 24, or 32f."),
    fmt: str = typer.Option("wav", "--format", help="Output format: wav, flac, ogg (Vorbis), or npy (raw float32 array). Bit depth applies to wav and flac; flac takes 16 or 24."),
    filename_template: str = typer.Option(
        "{preset}", "--filename-template",
        help="Filename template. Vars: {preset} {note} {velocity} {folder} {subpath} {subdir} {format}. {subdir} nests output to mirror the preset tree; {format} splits a mixed batch into serum1/ and serum2/ folders.",
    ),
    midi: Optional[Path] = typer.Option(None, "--midi", help="Path to a .mid file to render instead of a single note. Cannot be combined with --note."),
    workers: int = typer.Option(-1, "--workers", help="Parallel workers. -1 = cpu_count - 1."),
    skip_existing: bool = typer.Option(False, "--skip-existing", help="Skip if output file already exists."),
    skip_missing_format: bool = typer.Option(
        False, "--skip-missing-format",
        help="Render the presets whose plugin is installed instead of refusing "
             "the whole batch. Presets needing a missing plugin are reported "
             "as skipped with reason 'no_plugin'. Still exits 2 if nothing is "
             "renderable.",
    ),
    keep_mpe: bool = typer.Option(
        False, "--keep-mpe",
        help="Keep each Serum 2 preset's own MPE settings. Default: MPE off, "
             "as with a fresh Serum instance. For MIDI files written for MPE; "
             "no effect on Serum 1 presets.",
    ),
    multisample_wait: float = typer.Option(
        DEFAULT_MULTISAMPLE_WAIT, "--multisample-wait",
        help="Seconds to wait between loading a Serum 2 preset that uses "
             "MultiSample and its first note, so its samples finish loading. "
             "0 turns the wait off. Other presets never wait.",
    ),
    deterministic: bool = typer.Option(
        False, "--deterministic",
        help="Render every preset in a fresh single-use process so batch "
             "output is bit-reproducible. Slower: one plugin load per "
             "preset instead of per worker.",
    ),
    no_recurse: bool = typer.Option(False, "--no-recurse", help="Do not recurse into subdirectories."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Print presets that would render and exit."),
    verbose: bool = typer.Option(False, "--verbose", help="Per-preset status logging."),
    json_out: bool = typer.Option(
        False, "--json",
        help="Emit one JSON event per line on stdout (start, job_start and "
             "result per preset, done) and move all human-readable output to "
             "stderr. "
             "Output shape is unstable until 1.0.",
    ),
) -> None:
    _setup_logging(verbose)

    # --note and --midi are mutually exclusive. Typer can't detect a
    # user-set default, so we use None sentinel + manual check.
    if midi is not None and note is not None:
        raise typer.BadParameter(
            "--note and --midi are mutually exclusive. Use --midi to render a "
            "MIDI sequence, or --note to render a single note."
        )
    if note is None:
        note = 48

    # Typer's `min=` is inclusive and lets nan and inf through.
    if not 0 < duration < float("inf"):
        raise typer.BadParameter(f"--duration must be > 0 and finite (got {duration}).")
    if not 0 <= tail < float("inf"):
        raise typer.BadParameter(f"--tail must be >= 0 and finite (got {tail}).")

    if not 0 <= multisample_wait < float("inf"):
        raise typer.BadParameter(
            f"--multisample-wait must be >= 0 and finite (got {multisample_wait})."
        )

    if bit_depth not in ("16", "24", "32f"):
        raise typer.BadParameter(f"--bit-depth must be 16, 24, or 32f (got {bit_depth!r}).")
    if fmt not in FORMATS:
        raise typer.BadParameter(
            f"--format must be one of {', '.join(FORMATS)} (got {fmt!r})."
        )
    try:
        check_bit_depth(fmt, bit_depth)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from None

    # Path.exists() returns True for VST3 bundle directories on macOS and
    # for plain .vst3 / .dll / .vst files on Windows + macOS — both shapes
    # are valid plugin paths, so no is_file() check.
    if serum1 is not None and not serum1.exists():
        typer.echo(f"Plugin not found: {serum1}", err=True)
        raise typer.Exit(code=2)
    if serum2 is not None and not serum2.exists():
        typer.echo(f"Plugin not found: {serum2}", err=True)
        raise typer.Exit(code=2)
    if not presets.exists():
        typer.echo(f"Presets path not found: {presets}", err=True)
        raise typer.Exit(code=2)
    if output.exists() and not output.is_dir():
        typer.echo(f"Output path exists and is not a directory: {output}", err=True)
        raise typer.Exit(code=2)

    try:
        preset_files = discover_presets(presets, recurse=not no_recurse)
    except ValueError as exc:
        # Single-file mode with an unsupported extension.
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from None
    if not preset_files:
        typer.echo(
            f"No supported preset files (.fxp, .SerumPreset) found under {presets}",
            err=True,
        )
        # Emit the full pair anyway. Exiting 0 with an empty stream is
        # indistinguishable from a successful run to a consumer, and a
        # mistyped preset directory is the likeliest way to land here.
        if json_out:
            _emit({
                "event": "start", "schema": _JSON_SCHEMA, "total": 0,
                "workers": resolve_worker_count(workers),
                "provenance": run_provenance({}),
            })
            _emit({
                "event": "done", "ok": 0, "skipped": 0, "failed": 0,
                "elapsed": 0.0,
            })
        raise typer.Exit(code=0)

    # Resolve plugin paths: an explicit flag always wins; otherwise fall
    # back to the standard install location — but only for formats that
    # actually appear in the discovered set, and only if the default
    # exists on disk (a missing default is "unset", not an error).
    discovered_formats = {fmt_tag for _, fmt_tag in preset_files}
    plugin_paths: dict[PresetFormat, Path] = {}
    explicit = {PresetFormat.SERUM1: serum1, PresetFormat.SERUM2: serum2}
    for preset_fmt in discovered_formats:
        if explicit[preset_fmt] is not None:
            plugin_paths[preset_fmt] = explicit[preset_fmt]
        else:
            fallback = default_plugin_path(preset_fmt)
            if fallback is not None:
                plugin_paths[preset_fmt] = fallback
                typer.echo(
                    f"Using default {_PLUGIN_NAME_FOR[preset_fmt]} plugin: {fallback}",
                    err=True,
                )

    missing = discovered_formats - set(plugin_paths)
    # Presets dropped for want of a plugin. Reported as ordinary skipped
    # results so `done`'s counts stay reconcilable, distinguished from
    # skip-existing skips by `reason`.
    skipped_results: list[dict] = []
    if missing:
        msgs = sorted(
            f"found {_EXT_FOR[m]} files but {_FLAG_FOR[m]} was not provided "
            f"and no default {_PLUGIN_NAME_FOR[m]} install was found"
            for m in missing
        )
        for m in msgs:
            typer.echo(m, err=True)
        # Refusing the whole batch is the default on purpose: a typo'd plugin
        # flag must fail loudly rather than quietly render half a library.
        if not skip_missing_format:
            raise typer.Exit(code=2)
        renderable = [(p, f) for p, f in preset_files if f in plugin_paths]
        if not renderable:
            typer.echo(
                "No discovered preset has an installed plugin; nothing to render.",
                err=True,
            )
            raise typer.Exit(code=2)
        skipped_results = [
            {
                "status": "skipped",
                "path": str(p.resolve()),
                "reason": "no_plugin",
            }
            for p, f in preset_files
            if f not in plugin_paths
        ]
        preset_files = renderable

    # Single-file mode: presets_root=None so {subpath} collapses out.
    # Resolve when a directory so `relative_to` works against the absolute
    # preset paths that discover_presets returns — a relative presets arg
    # would otherwise silently collapse {subpath} to an empty string.
    presets_root: Path | None = presets.resolve() if presets.is_dir() else None

    # Compute MIDI duration once in the main process — all workers share it.
    midi_duration: float | None = None
    midi_str: str | None = None
    if midi is not None:
        if not midi.exists():
            typer.echo(f"MIDI file not found: {midi}", err=True)
            raise typer.Exit(code=2)
        try:
            midi_duration = get_midi_duration(midi)
        except (TypeError, ValueError) as exc:
            typer.echo(f"Error reading MIDI file '{midi}': {exc}", err=True)
            raise typer.Exit(code=2) from None
        midi_str = str(midi.resolve())

    extension = FORMATS[fmt].extension
    stems = [
        compose_filename(filename_template, p, presets_root, note, velocity, pfmt)
        for p, pfmt in preset_files
    ]
    output_paths = resolve_output_paths(stems, output, extension)
    jobs = [
        Job(
            preset_path=str(p.resolve()),
            format=preset_fmt,
            note=note,
            velocity=velocity,
            duration=duration,
            tail=tail,
            midi_path=midi_str,
            midi_duration=midi_duration,
            output_path=out,
            bit_depth=bit_depth,
            output_format=fmt,
            skip_existing=skip_existing,
            keep_mpe=keep_mpe,
            multisample_wait=multisample_wait,
        )
        for (p, preset_fmt), out in zip(preset_files, output_paths)
    ]

    total = len(jobs) + len(skipped_results)
    provenance = run_provenance(plugin_paths)

    if dry_run:
        if json_out:
            # No separate "plan" event — a start with the total is the
            # same information, and one fewer branch for a consumer.
            _emit({
                "event": "start", "schema": _JSON_SCHEMA, "total": total,
                "workers": resolve_worker_count(workers), "provenance": provenance,
            })
        else:
            typer.echo(f"Would render {len(jobs)} preset(s):")
            for j in jobs:
                typer.echo(f"  {j.preset_path}  ->  {j.output_path}")
        raise typer.Exit(code=0)

    if PresetFormat.SERUM2 in plugin_paths:
        try:
            check_serum2_loader()
        except LoaderVersionError as exc:
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(code=2) from None

    output.mkdir(parents=True, exist_ok=True)
    n_workers = resolve_worker_count(workers)
    serum1_str = (
        str(plugin_paths[PresetFormat.SERUM1].resolve())
        if PresetFormat.SERUM1 in plugin_paths
        else None
    )
    serum2_str = (
        str(plugin_paths[PresetFormat.SERUM2].resolve())
        if PresetFormat.SERUM2 in plugin_paths
        else None
    )
    output_for ={j.preset_path: j.output_path for j in jobs}

    results: list[dict] = []
    t0 = time.monotonic()
    # Fires when a job is handed to a free worker, so a consumer can show
    # what is in flight. `path` is the same string the result carries.
    on_start = None
    if json_out:
        on_start = lambda job: _emit({"event": "job_start", "path": job.preset_path})  # noqa: E731
    if deterministic:
        from .pool import iter_jobs_isolated

        result_iter = iter_jobs_isolated(
            jobs, n_workers, serum1_str, serum2_str, sample_rate, on_start=on_start
        )
    else:
        result_iter = iter_jobs(
            jobs, n_workers, serum1_str, serum2_str, sample_rate, on_start=on_start
        )

    # The dropped presets are already decided, so they lead the stream and a
    # consumer sees one result per preset counted in `total`.
    result_iter = itertools.chain(skipped_results, result_iter)

    # A dead worker ends the batch, but the summary (and the `done` event a
    # --json consumer is waiting on) still goes out with the counts so far.
    aborted: list[str] = []

    def _until_worker_dies(it):
        try:
            yield from it
        except WorkerDied as exc:
            aborted.append(str(exc))

    result_iter = _until_worker_dies(result_iter)

    # One self-contained line per written file, appended as results land, so
    # an aborted run still records what it wrote and one grep answers "which
    # files came from loader X" across every run in this folder. Opened on
    # the first written file, so a run that writes nothing leaves no log. A
    # log that can't be written warns once and stops logging; it never costs
    # the batch its remaining renders or its `done` event.
    def _record_provenance(it):
        log = None
        try:
            for result in it:
                if result["status"] == "ok" and log is not False:
                    line = {
                        "output": str(Path(output_for[result["path"]]).relative_to(output)),
                        "preset": result["path"],
                        **{k: v for k, v in result.items() if k.startswith("preset_") or k == "keep_mpe"},
                        **provenance,
                    }
                    try:
                        if log is None:
                            log = open(output / PROVENANCE_FILE, "a", encoding="utf-8")
                        log.write(json.dumps(line) + "\n")
                        log.flush()
                    except OSError as exc:
                        typer.echo(
                            f"Warning: provenance log not written, "
                            f"{output / PROVENANCE_FILE}: {exc}",
                            err=True,
                        )
                        if log:
                            log.close()
                        log = False
                yield result
        finally:
            if log:
                log.close()

    result_iter = _record_provenance(result_iter)

    # --json is tested before --verbose: they are independent flags, and
    # the other order would silently drop the stream when both are set.
    # In verbose mode, per-preset DEBUG logs replace the progress bar so
    # the two don't fight for the terminal. Under --json the bar is
    # suppressed outright: rich writes it to stdout, and when stdout is
    # not a tty it still prints one final renderable that would corrupt
    # the stream.
    if json_out:
        _emit({
            "event": "start", "schema": _JSON_SCHEMA, "total": total,
            "workers": n_workers, "provenance": provenance,
        })
        for result in result_iter:
            results.append(result)
            _emit({"event": "result", **result})
    elif verbose:
        typer.echo(
            f"Rendering {len(jobs)} preset(s) with {n_workers} workers…", err=True
        )
        results = list(result_iter)
    else:
        with Progress(
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            MofNCompleteColumn(),
            TextColumn("•"),
            TimeElapsedColumn(),
            TextColumn("•"),
            TimeRemainingColumn(),
        ) as progress:
            task_id = progress.add_task(
                f"Rendering ({n_workers} workers)", total=total
            )
            for result in result_iter:
                results.append(result)
                progress.advance(task_id)

    ok = sum(1 for r in results if r["status"] == "ok")
    skipped = sum(1 for r in results if r["status"] == "skipped")
    errors = [r for r in results if r["status"] == "error"]

    if json_out:
        done = {
            "event": "done", "ok": ok, "skipped": skipped,
            "failed": len(errors), "elapsed": round(time.monotonic() - t0, 3),
        }
        if aborted:
            done["aborted"] = aborted[0]
        _emit(done)
    else:
        typer.echo(f"Done: {ok} rendered, {skipped} skipped, {len(errors)} failed.")
    for r in errors:
        typer.echo(f"  FAIL {r.get('path')}: {r.get('error')}", err=True)
    if aborted:
        typer.echo(f"ABORTED: {aborted[0]}", err=True)
    raise typer.Exit(code=1 if errors or aborted else 0)
