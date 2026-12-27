# Decisions

The *why* behind non-trivial choices, so they aren't silently re-litigated.
Append entries; don't rewrite history.

## [2026-07-16] Ground-up rewrite rather than refactor of the predecessor

**Decision:** Rebuild from scratch in a fresh repo rather than refactor the predecessor library in place.

**Reason:** The predecessor's render path was implemented twice (an in-process module and a separate loky worker module), the CLI bypassed the public API through an untyped 14-key job-dict "public seam", plugin-path validation was spread across four layers, mutable config forced a freeze-on-enter hack, and its engine dataclass carried five nullable fields. The rebuild keeps all verified DawDreamer knowledge (import order, no threading, engine-per-format, warmup render, absolute paths, loky crash semantics) and the full unit-test suite, but collapses everything onto one render core (`EngineHost`) shared by sequential, parallel, and CLI paths.

**Alternatives considered:** Incremental refactor — rejected because the duplication was structural (two entry stacks with different import-order contracts) and every intermediate state would need both stacks kept green.

## [2026-07-16] Scope is Serum 1 + Serum 2 only, permanently

**Decision:** Support `.fxp` (Serum 1) and `.SerumPreset` (Serum 2) only. No Vital, no generic `.vstpreset`, ever.

**Reason:** Owner's explicit call: Vital support was abandoned and will not return. Hardcoding two formats removes the extensibility machinery (format registry as public seam, per-format flag plumbing) that helped convolute the predecessor.

## [2026-07-16] Determinism exit criterion (pre-committed before probing)

**Decision:** `scripts/probe_determinism.py` measures the cold-vs-cold ceiling per format FIRST (same preset, two fully isolated fresh processes). If a per-job reset strategy achieves bit-identity — or matches the measured ceiling — it ships as `--deterministic`. If no strategy reaches the ceiling, the best strategy ships under the mechanism-honest name `--reset-per-job` instead, and the README states the measured residual. Strategy may differ per format. Candidate strategies in cost order: (a) all-notes-off + idle drain render, (b) discarded per-job warmup render, (c) full synth reload per job (always paired with a warmup render, and probed over a long batch with RSS monitoring — DawDreamer issue #1 leak risk).

**Reason:** A 1491-preset sweep (2026-05) measured that 97% of presets render audibly differently warm vs cold (state contamination: LFO phase, envelope residue, lazy-loaded sample data). Committing the exit criterion before running the probe prevents shipping a flag whose name overpromises. Bit-reproducibility may be structurally unreachable if Serum seeds LFO phase / analog drift from an RNG or clock — the ceiling measurement detects that case up front.

## [2026-07-16] Deterministic mode ships as fresh-process-per-preset (probe results)

**Decision:** `--deterministic` / `RenderConfig.deterministic` renders every preset in a fresh single-use process (`serum_render/isolated.py`), fanned out across the worker count. Both formats use the same mechanism. The flag keeps the name `--deterministic` because the pre-committed criterion was met: output is bit-identical across runs.

**Reason:** Probe results (`scripts/probe_determinism.py`, 30 presets/format sampled across the factory libraries, raw report in `docs/determinism-probe-2026-07-16.json`):

| | ceiling (cold-vs-cold) | baseline | drain | warmup | reload (in-process) |
|---|---|---|---|---|---|
| Serum 1 | bit-identical | 1/30 bit-identical | 1/30 | 0/30 | 4/30 |
| Serum 2 | bit-identical | 1/30 bit-identical | 1/30 | 0/30 | **30/30 bit-identical** |

Three findings drove the design:
1. The cold-vs-cold ceiling is bit-identical for both formats, so bit-reproducibility is achievable — Serum does not seed LFO phase or drift from an RNG/clock across process launches.
2. Serum 2 is fully reset by an in-process engine + plugin reload (30/30).
3. Serum 1 is NOT: even a full `RenderEngine` + `make_plugin_processor` rebuild in the same process leaves 26/30 presets audibly contaminated. Serum 1 keeps state in dylib-level globals that survive plugin re-instantiation; only process death resets it.

Fresh-process-per-preset is the one mechanism that works for both formats, is exactly the isolation the ceiling measured, keeps a single code path, and sidesteps the documented engine-per-job anti-pattern (DawDreamer issues #88/#1) inside long-lived workers. Verified end-to-end: a mixed batch rendered twice in different orders is bit-identical per preset (`test_deterministic_batches_are_bit_identical`), and two full CLI runs produce `cmp`-identical WAVs.

**Cost:** one interpreter start + plugin load per preset (~2–4s overhead each, parallelised across `--workers`) instead of one per worker. The default fast path is unchanged.

**Alternatives considered:** per-format split (in-process reload for Serum 2, subprocess only for Serum 1) — rejected: two code paths to keep in sync for a modest Serum 2 speedup, and in-worker engine rebuilding is the pattern upstream warns leaks. Drain / per-job-warmup strategies — rejected: measured ineffective (≤1/30).

## [2026-07-16] Default plugin paths, resolved per discovered format

**Decision:** When `--serum1` / `--serum2` is omitted, fall back to the standard install location — but only for formats actually present in the discovered preset set, and only if the default path exists on disk. A missing default is treated as "unset" (normal missing-plugin error naming the flag), never an error by itself. Explicit flag always beats the default. Invariant: the Serum 1 default is always a VST2 binary (macOS `/Library/Audio/Plug-Ins/VST/Serum.vst`, Windows `C:/Program Files/Common Files/VST3/Serum_x64.dll`) — never the Serum 1 VST3, which silently mis-loads `.fxp`.

**Reason:** Serum-only-forever scope makes stock-install defaults safe and a big UX win (`serum-render presets/ out/` just works). Filling only discovered formats avoids booting an unused synth (wasted init, JUCE stderr noise, per-job reset cost in deterministic mode).

## [2026-09-01] No settle render for the Serum 2 multisample instability

**Status:** Superseded by 2026-11-06, "Wait after loading a Serum 2 preset that uses MultiSample".

**Decision:** Leave the render path alone. Sample-based Serum 2 presets can render at the wrong level or unstably (see `KNOWN_ISSUES.md`); a throwaway "settle" render between `load_state` and the real render is **not** the fix and is not shipping. The 0.1s warmup at `EngineHost` construction stays exactly as it is.

**Reason:** Swept a post-load settle render from 0 to 3 seconds across five sample-based Factory presets, 8 consecutive loads each, recording peak amplitude:

| preset | settle=0 | settle=1.0s |
|---|---|---|
| PN - Piano Classic Layer | stable 0.0512 (wrong level) | ~0.3325, 0.2% jitter |
| PN - Piano Space | 2 distinct | **1 distinct — stable** |
| GTR - Acoustic Guitar Duo | 2 distinct | **1 distinct — stable** |
| PN - Piano Dance | stable 0.0327 | **2 distinct — worse** |
| PN - Ambient Piano | 8 distinct (0.08–0.30) | 8 distinct (0.10–0.30) |

It fixes two presets, regresses one, and does nothing for a fourth. Shipping it would trade a documented problem for an undocumented one that varies per preset.

Two effects are mixed together here, which is why one knob cannot address them:

1. **A load-completeness effect.** `Piano Classic Layer` renders a *stable but wrong* 0.0512 with no settle and converges to ~0.333 with one; settle values of 1.0, 2.0 and 3.0 give byte-identical results, so it does plateau. Stable-but-wrong is the nastier failure — re-rendering and comparing, the detection advice in `KNOWN_ISSUES.md`, will not catch it.
2. **Per-note randomisation inside the preset.** `Ambient Piano` gives 8 distinct peaks across 8 loads regardless of settle time. A spread that wide and that settle-independent reads as random phase / noise / sample-start in the preset itself, which no host-side warmup can remove.

Also measured: with no settle, most presets are stable across loads 2..N and only load 1 differs. That is the order-dependence already documented, not a third effect.

**Alternatives considered:** a longer warmup at `EngineHost` construction — rejected, it happens before any preset is loaded, so it cannot affect a per-preset sample load. A per-preset settle tuned by sample count or blob size — not attempted: worth doing only if a structural trait is first shown to predict which presets drift, and that has not been established. Waiting on a load-complete signal from the plugin — no such signal is known to be exposed via DawDreamer.

## [2026-09-01] A GUI drives serum-render as a subprocess over `--json`, not as a library

**Decision:** the forthcoming GUI (separate repo, PySide6) spawns `python -m serum_render ... --json` and parses an NDJSON event stream from stdout. serum-render gains `--json`, `__main__.py`, an atomic `write_audio`, and a `peak` field on the result dict. It does **not** gain a public batch API for the GUI to call.

**Reason:** the GUI must not host the render, because DawDreamer hangs off the main thread (`engine.py`) — that is settled. What was not obvious is which *kind* of process boundary. The deciding factor is packaging: the GUI is intended to ship as a bundled app, and a frozen PySide6 app must never host loky's workers, because `spawn` re-executes `sys.executable`, which inside a bundle is the app itself. Spawning a separate interpreter sidesteps that entirely. Secondarily, `--json` is useful for scripting independent of any GUI, and the subprocess reuses the ~110 lines of validation, discovery, filename composition and collision resolution in `cli.py` rather than duplicating them.

Two reasons that were considered and are explicitly **not** why, recorded so they are not repeated as justification: *crash isolation* (the parent process is identical either way — dawdreamer only loads inside `EngineHost.__init__`, in a worker — so a segfault kills a worker in both designs, and no worker death has ever been observed here), and *cleaner cancellation* (loky's `shutdown(wait=True, kill_workers=True)` is one line, against the ~40 lines of process-group code the subprocess boundary requires).

**Alternatives considered:** extract `cli.py`'s job-building into a public `plan_jobs() -> list[Job]` and drive `pool.iter_jobs` from a GUI background thread — genuinely works (the pool parent never imports dawdreamer, and `iter_jobs_isolated` already threads the parent), and is roughly 200 lines cheaper overall, but forecloses the bundled-app path above. A GUI-owned driver subprocess emitting its own protocol — pays the protocol cost *and* duplicates `cli.py`. Rejected: putting the event stream on stderr, which would delete the stdout-hygiene work but move events onto the one stream with observed C-level writes (JUCE, see `KNOWN_ISSUES.md`). Rejected: an `os.dup2(2, 1)` worker initializer to pre-empt stdout pollution — the hazard is structural but has never been observed, and placing it in `init_worker` breaks every `--deterministic` render, since `isolated.py` calls that same function and then prints its result line to stdout.

**Contract the GUI depends on, recorded because it lives nowhere else:** exit `0` clean, `1` some renders failed, `2` usage or validation error. Validation errors produce no events, so exit 0 always implies at least one `done` event — including the no-presets case, which emits `start` with `total: 0`. Shape is unstable until 1.0; the `schema` key exists so a consumer fails loudly instead of mis-parsing.

**Reversal criterion:** revisit if the GUI ever needs per-job *start* events (the parent submits all futures at once and cannot know when a job begins, so that needs a worker-side change) or the audio array itself.

## [2026-09-05] Render what the installed plugins cover, behind a flag

**Decision:** Add `--skip-missing-format`, default off. With it, a batch whose library holds a format with no installed plugin renders the presets it can and reports the rest as ordinary `skipped` results carrying `"reason": "no_plugin"`; without it, `cli.py`'s existing refusal of the whole batch with exit 2 is unchanged. Skips from `--skip-existing` gained the matching `"reason": "exists"`. `start`'s `total` counts dropped presets, matching how skip-existing skips were already counted inside it. If *nothing* is renderable, the flag still exits 2.

**Reason:** A library holding both `.fxp` and `.SerumPreset` on a machine with one synth installed was entirely unrenderable — and that is the common install, not an edge case. The GUI's design makes filtering a hard requirement: it states the split ("770 will render · 765 need Serum 2, skipped") in the footer and puts the renderable count on the Render button, so it cannot call a code path that aborts instead. Default-off keeps the failure loud where it should be: a typo'd `--serum2` path must not quietly render half a library, and the flag is opt-in precisely so that mistake still costs an exit 2. `reason` rather than a new status value means `done`'s `skipped` count already includes these and an existing consumer needs no new branch — while the GUI, which must word the two skips differently ("never renderable" vs "already rendered"), can tell them apart.

**Alternatives considered:** `--only-format serum1|serum2`, with the caller running one batch per installed synth — two plugin cold starts at ~10–15s each and two event streams to merge, to express what one flag says. Passing an explicit preset list instead of a directory — the CLI's whole input contract is one path, so this is a larger change than the problem. Making the filtering behaviour the default — rejected because it silently converts a misconfiguration into a half-finished batch. A distinct `"status": "unrenderable"` — rejected because every existing consumer would need a new branch to keep its counts reconciling.

**Note:** the GUI plan (revision 3) explicitly said "do not add a `--skip-missing-format` flag on speculation." That was correct on the information then available; the speculation resolved when the design made batch filtering a requirement rather than a guess.

## [2026-09-05] Expected plugin suffix lives beside the default plugin paths

**Decision:** Add `_PLUGIN_SUFFIXES` to `config.py` alongside `_DEFAULT_PLUGIN_PATHS`, with `plugin_suffix_for(fmt, platform)` and `plugin_path_looks_valid(path, fmt, platform)`. Serum 1 (VST2) expects `.vst` on macOS, `.dll` on Windows, `.so` on Linux; Serum 2 (VST3) expects `.vst3` everywhere. Validity is `exists()` plus a case-folded suffix match; an unknown platform enforces existence only.

**Reason:** A user browsing for a plugin by hand can pick the folder above the bundle, or hand the Serum 2 row a Serum 1 `.vst` — and the Serum 1 VST3 in particular *silently mis-loads* `.fxp` presets rather than failing, which is the exact failure this check exists to catch before a 1500-preset batch runs. Putting the table next to `_DEFAULT_PLUGIN_PATHS` means the check and the default read the same platform knowledge and cannot drift apart, which is why this lives in serum-render rather than in the GUI that needs it.

**Alternatives considered:** Implementing the check GUI-side — rejected because the two tables would then encode the same platform facts in two repos. Using `is_file()` — actively wrong: both plugin formats are *bundles* (directories) on macOS, so `is_file()` rejects every valid macOS plugin.

## [2026-09-06] Semantic Versioning, and what counts as observable

**Decision:** Patch releases carry fixes and performance work with no observable change. Minor releases carry any new flag, output format, `--json` event, or changed default; before 1.0 a minor may also break. 1.0 freezes the `--json` shape and the flag set. Purely additive `--json` keys do not bump the schema number. The same policy applies to serum2-preset-loader.

**Reason:** The GUI pins `serum-render` by range and reads the `--json` stream; it needs to know from the version number alone whether a new release can change what it parses. Recorded so the question is not re-derived per release.

## [2026-09-06] Output formats live in serum-render, not the GUI

**Decision:** `--format` gains `flac` (16/24-bit) and `ogg` (Vorbis at libsndfile's default quality, `OGG_COMPRESSION_LEVEL` in output.py, no flag). One table in output.py drives validation, the extension, and the writer. Not MP3, not Opus.

**Reason:** The CLI owns what lands on disk: `--skip-existing`, collision suffixes, atomic writes and reruns all key on the final filename. A GUI-side transcode from WAV would need marker files to keep the CLI's skip predicate honest. libsndfile 1.2.2 already writes both containers, so this costs no dependency.

**Alternatives considered:** Transcoding in serum-render-gui, rejected for the reason above. An OGG quality flag, deferred until someone asks; the constant is named so it can be exposed without a search.

## [2026-09-06] Sample-based presets: spread them out, recycle the worker after

**Decision:** `pool.spread_big_presets` spaces presets over 16 MB evenly through the job list, and `psutil` is a dependency so loky recycles a worker whose memory grew more than 300 MB past its post-first-job baseline.

**Reason:** Converting a 160 MB sample-based `.SerumPreset` (the Splice "Serum 2 Essential Keys" pack) peaks at ~2.9 GB in the worker and leaves ~2.7 GB resident afterwards; CPython does not return the freed float heap to the OS. Those presets sort together by folder, so all seven workers converted one at the same time and a 16 GB machine went 8 GB into swap. Spreading limits how many convert at once; recycling keeps a worker that touched one from carrying 2.7 GB through the rest of a 4000-preset run. Measured on the full library before merging.

**Alternatives considered:** Converting in a short-lived subprocess per preset, which frees the heap but does nothing about seven concurrent conversions and adds ~0.1 s to every Serum 2 preset. A cross-process semaphore for big presets, which loky cannot hand to its workers without reaching into its spawn internals. Rewriting the loader to transform CBOR at the byte level without decoding, the only real fix for the transient peak, far larger than the problem.

## [2026-09-06] A dead worker stops the batch once

**Decision:** `iter_jobs` raises `WorkerDied` on loky's `TerminatedWorkerError`; the CLI prints one ABORTED line, still emits the summary and the `done` event (with an additive `aborted` message), and exits 1.

**Reason:** loky flags the executor broken after one worker dies and fails every pending future with the same message. Before this, a plugin crash on one preset produced thousands of identical per-preset errors, no hint which preset was involved, and a `done` event whose `failed` count looked like a real result. Which preset was running cannot be recovered from loky, so the message says so and points at `--skip-existing`.

## [2026-09-06] Filenames keep letters in any script

**Decision:** `sanitize` keeps `\w` plus `-` instead of `[A-Za-z0-9_-]`.

**Reason:** A CJK-only preset name sanitized to an empty stem and the render was written under its folder's name (`Folder.wav`, then `Folder_1.wav`). Modern filesystems take Unicode filenames; the ASCII restriction bought nothing.

**Alternatives considered:** A hash fallback for an empty `{preset}`, which keeps ASCII output but gives the file a name nobody can read back to the preset.

## [2026-09-07] `job_start` is a parent-side event over a bounded submission window

**Decision:** The pool keeps at most one submitted job per worker (`pool._windowed`) and fires `on_start(job)` in the main process as each job is handed to a free worker. The CLI turns that into `{"event": "job_start", "path": ...}` under `--json`, flushed at submit time, with `path` the same string the `result` carries. No worker id. Schema stays 1 (additive). 0.5.0.

**Reason:** The GUI wants "what is in flight now" and per-preset durations. Workers inherit the parent's stdout, so a worker-side print could interleave with the stream; and loky cannot say which process took a job. With the window equal to the worker count, a submit only happens when a worker is free, so the parent-side event is the real start to within loky's hand-off, and it costs no IPC. Under `--deterministic` the same window drives the subprocess spawns, which is the true start there too.

**Alternatives considered:** A worker-side emit through a queue or per-worker pipe, more machinery for a worker id the GUI said it would not display because it is approximate on the warm pool. Submitting everything up front and emitting on submit, which would report queue position, not start.

## [2026-10-23] Require serum2-preset-loader >=0.1.4,<0.3

**Decision:** The dependency is pinned to `>=0.1.4,<0.3` (was `>=0.1.3`). Error results fall back to the exception's type name when its message is empty. 0.5.1.

**Reason:** 0.1.4 treats preset files as untrusted: a crafted file that used to hang a worker or OOM-kill it (which stops the whole batch, per "A dead worker stops the batch once") now fails as one preset with a `ValueError`. The floor makes that protection a guarantee rather than a matter of what happens to be installed. The upper bound follows the shared versioning policy: before 1.0 a minor release may break, so 0.3 must be tested before it is allowed. `str(MemoryError())` is empty, which left FAIL lines and `--json` `error` fields blank.

**Alternatives considered:** Keeping the open-ended pin, which would install an untested breaking 0.3.0. Catching specific library exception types, which isn't needed: `run_job` already turns any exception into a per-preset error.


## [2026-10-25] Allow serum2-preset-loader 0.3

**Decision:** The dependency is widened to `>=0.1.4,<0.4`. 0.5.2.

**Reason:** 0.2.0 and 0.3.0 only add API (a preset writer and a parameter table); `convert_preset_file`, the call serum-render makes, produces the same bytes (its body was split out to share with the new `convert_preset_tree`). `wrap_xferjson_precompressed`, used only in tests, now refuses NaN in metadata. The suite passes against 0.3.0. The upper bound stays one minor ahead, per the versioning policy.

## [2026-10-25] Require serum2-preset-loader >=0.4,<0.5

**Decision:** The dependency moves to `>=0.4,<0.5`. 0.5.3, a patch.

**Reason:** 0.4.0 fixes the converter stamping version 10.0 on every Serum 2 preset, which made Serum skip its own migration for presets saved before 2.1.4 (most factory presets), so those rendered differently from Serum's own load (FX Distortion Freq, ModSlot output, behaviour-compat flags). The floor guarantees the fix, as the 0.1.4 floor did. `convert_preset_file`, the call serum-render makes, keeps its signature. A patch, not a minor: no flag, output format or `--json` field changes (only the rendered audio of affected presets, which now matches Serum), and serum-render-gui's `<0.6` pin picks it up without a GUI release.

**Alternatives considered:** Only widening to `<0.5` (an existing install could keep 0.3.0 and the bug). 0.6.0 (the GUI would need its own release to get the fix).

## [2026-10-26] Record render provenance in `--json` and a per-folder log

**Decision:** Every CLI run records the serum-render, serum2-preset-loader and plugin versions, plus each Serum 2 preset's `productVersion`. One dict feeds two places. The `--json` `start` event gets a `provenance` object, and each `ok` result gets `preset_version`. Every written file also gets one self-contained line, appended to `serum-render-provenance.jsonl` in the output folder. The preset version is the one in the preset body, as the converter applied it, parsed from the header of the converted state's IComponent; when the file header disagrees, the line keeps `preset_header_version` as well and sets `preset_version_mismatch`. The plugin version is `CFBundleShortVersionString` from the bundle's `Info.plist` on macOS and `null` elsewhere. Provenance never costs a render: an unreadable preset version becomes `preset_version_error`, and an unwritable log warns once and stops logging. The log is append-only, so the last line for an `output` describes the file on disk. Ships in 0.6.0, a minor: it adds an output file.

**Reason:** serum2-preset-loader before 0.4 rendered most Serum 2 presets wrong, and nothing in the output said which loader made a file, so finding the renders to redo meant guessing from the preset side. `--json` alone only helps when a consumer kept the stream; the folder log exists for every CLI run and survives the run, and one self-contained line per file makes "which files came from loader X" a single grep. Reading the version from the converted state rather than decoding the preset a second time keeps the worker's memory peak where it was (a sample-based preset's tree is ~2 GB), and decoding only the header's base64 prefix costs well under a millisecond. Checked against all 777 installed presets: the parsed value matched the decoded body every time, and no header disagreed. On Windows no source has been verified against Serum's own reported version yet, so it stays null rather than guessed.

**Alternatives considered:** A JSON sidecar per render (doubles the file count in folders that go into a DAW; `--skip-existing`, atomic writes and collisions would all have to cover two files; deleted audio leaves orphans). Tags inside the audio file (no `.npy` support, and editors strip them). A run header line followed by per-file lines (smaller, but a file's line no longer says which versions made it without reading back to the header). Decoding the preset body in the worker (a second ~2 GB tree on sample-based presets). The library API exposes none of it yet: it writes no files, and `Renderer.render` and `ParallelRenderer.iter_batch` return audio only.

## [2026-11-05] Require serum2-preset-loader >=0.6,<0.7, MPE off by default, add --keep-mpe

**Decision:** The dependency moves to `>=0.6,<0.7` and both `LoaderVersionError` messages name it. The loader's default stands: a preset file's MPE keys stay out of the state, so MPE is off as with a fresh Serum instance. `--keep-mpe` (`RenderConfig.keep_mpe`, `Job.keep_mpe`) passes `keep_mpe=True` to the loader and adds `"keep_mpe": true` to that preset's result and provenance line. 0.7.0, a minor: a new flag and a changed default, per the versioning policy. `serum-render-gui` pins `<0.7`, so it stays on 0.6.0 until its own release.

**Reason:** Loaders before 0.6 kept MPE on in the state, where a fresh Serum instance has it off (Serum's editor load is believed to leave it off too, which is not verified in a host), and let a bad FX entry crash Serum. Rechecked 2026-11-25 with Serum 2.1.5, `--deterministic` and the same loader with and without `--keep-mpe`, so MPE is the only difference: on factory presets whose file has MPE on, single notes did not change on 100, and a MIDI file on one channel (notes, channel pressure and pitch bend) did not change on 28. The same moves on member channels 2 to 4 changed 6 of those 28, by -9.2 to -0.6 dB RMS against the render. So a file written for MPE needs a way to get it.

**Alternatives considered:** Passing `keep_mpe=True` always (keeps old MIDI output, but disagrees with Serum's own load for every preset). No option (leaves MIDI files written for MPE with no correct render). 0.6.1 as a patch (the policy reserves patches for no observable change, and it would reach the GUI without its own release).

## [2026-11-06] Wait after loading a Serum 2 preset that uses MultiSample

**Decision:** Between `load_state` and the first note, `EngineHost.render` sleeps `Job.multisample_wait` seconds when any oscillator's `plainParams.kParamType` is `kOsc_MultiSample`, read from `decode_preset_file`'s tree. The default is 10 seconds, set by `--multisample-wait` or `RenderConfig.multisample_wait`; 0 turns it off and skips the decode. Other presets and Serum 1 never wait. 0.7.1, a patch at the owner's call because it fixes a bug, though the versioning policy would make a new flag a minor.

**Reason:** This reverses the 2026-09-01 entry, whose sweep ran consecutive loads in one process, so the race was mixed with warm-instance history. Renders with one fresh instance each and identical host calls isolate it: Serum's state load returns before a MultiSample oscillator's samples are ready, and a note that starts earlier renders short of part of its sound. A plain `time.sleep` after the load, with no host calls, fixes it, so the loading needs wall-clock time, not host calls. Rechecked 2026-11-25 with `--deterministic`: `PN - Piano EDM` gave the same wrong render 5 of 5 times without a wait and the same settled one 3 of 3 times with 10 seconds (KNOWN_ISSUES.md has the numbers). The default comes from `docs/multisample-wait-2026-11-05.json`: at 7 and 8 workers the worst preset was `PN - Piano EDM` at 8 workers, 7 of 8 at 3 seconds and 8 of 8 from 5, so 10 is twice what was needed. Presets that embed their audio needed no wait. Every oscillator has a `MultiSampleOsc` subkey whatever its type, so the type is what must be read.

**Alternatives considered:** Holding one decoded tree through `convert_preset_tree` (22% more peak memory on the largest preset, 3,042 MB against 2,483 MB, where decoding once more and dropping the tree first costs 9%, 2,704 MB; on presets without embedded audio a decode takes about a millisecond). A throwaway render instead of a sleep (gives the threads time only by accident, and changes host history). A wait per preset scaled by sample count (more to get wrong for little gain: the race depends on disk and load too). A load-complete signal (DawDreamer exposes none). A lower default near 5 seconds (no margin for a slower machine).


## 2026-11-25 — Back Serum behaviour claims with checks anyone can rerun
Status: Accepted
Confidence: High
Decision: The MultiSample race in KNOWN_ISSUES.md and the 2026-11-06 entry now describes only what a host sees (the state load returns before the samples are ready; a plain wait fixes it), with a rerun on 2026-11-25 as its evidence and a new gated smoke test, `test_multisample_wait_settles_a_fresh_render`. The description of Serum's internals and the citation of material outside this repo are gone. The 2026-11-05 MPE entry now cites a fresh render comparison instead of a data file outside this repo, and the claim that Serum's editor load leaves MPE off is marked unverified there and replaced in `engine.py` by what a host sees (a fresh instance has MPE off). No behaviour changes.
Reason: This repo's claims about Serum should rest on what a host can observe, and a citation the reader can't open proves nothing to them. The reruns used Serum 2.1.5 through serum-render itself: `PN - Piano EDM` rendered the same wrong way 5 of 5 times without a wait and the same settled way 3 of 3 times with the default; with `--keep-mpe` as the only difference, 100 single notes and 28 one-channel MIDI renders did not change and 6 of 28 member-channel MIDI renders did. The loader's matching change backs its FX and proxy rules with its own host test.
Alternatives considered: Rewriting git history to drop the citations from old commits (breaks every clone, fork and release tag, and copies already made keep the text). Leaving the text as it was (keeps a mechanism no host can observe and citations a reader can't open, with nothing they can check).
Revisit if: a host path to Serum's browser load becomes available to settle the editor-load claim, or a Serum update makes the MultiSample smoke test fail.

## 2026-11-25 — Allow serum2-preset-loader 0.7
Status: Accepted
Confidence: High
Decision: The dependency widens from `>=0.6,<0.7` to `>=0.6,<0.8`, and both `LoaderVersionError` messages name the new range. The floor stays 0.6. `test_pyproject_pin_matches_the_version_check` now checks only that the pyproject floor equals `MIN_SERUM2_LOADER`, since the cap can now sit more than one minor above it. 0.7.2, a patch as with the 2026-10-25 widening to 0.3.
Reason: Loader 0.7.0 is a minor because it drops Python 3.9, which serum-render never supported (it requires 3.11). Its other changes since 0.6.1 are docs, an opt-in host test, and the `InvalidFXTypeError` message now saying "can crash"; `convert_preset_file` is unchanged. The suite passes against 0.7.0. The cap stays one minor ahead of the newest loader, per the versioning policy.
Alternatives considered: Raising the floor to 0.7 too (forces an upgrade that changes nothing serum-render uses, and leaves 0.6 installs refused for no reason). Leaving the cap at `<0.7` (new installs keep resolving to 0.6.1 and miss later loader fixes).
Revisit if: a loader 0.7.x changes `convert_preset_file` output, or loader 0.8 ships.

## 2026-12-27 — Stop the batch once however the pool breaks
Status: Accepted
Confidence: High
Decision: `iter_jobs` raises `WorkerDied` for any loky `BrokenProcessPool`, whether it comes from a job's future or from handing the pool the next job. Results that had already come back are reported first, and the count in the message includes the preset that crashed. This extends the 2026-09-06 entry "A dead worker stops the batch once".
Reason: That entry covered only futures. Since jobs are submitted one per free worker, a crash usually shows up at the next submit, so most batches ended in a traceback with no summary and no `done` event. A plugin that fails to load breaks the pool the same way.
Alternatives considered: Catching the error in the CLI (leaves library callers with loky's own exception). Restarting the pool and going on (renders the crashing preset's neighbours with no word about which one crashed).
Revisit if: loky starts replacing a dead worker instead of breaking the pool.

## 2026-12-27 — Write audio in blocks
Status: Accepted
Confidence: High
Decision: `write_audio` writes WAV, FLAC and OGG in blocks of 131,072 frames.
Reason: The Vorbis encoder takes stack memory in step with its first write, so one large write kills the process: past about 45 s at 44.1 kHz on macOS, and past 400,000 frames (9 s) on a 1 MB stack. The block needs 512 KB. Measured on libsndfile 1.2.2: WAV and FLAC files are byte-identical to a single write, and an OGG longer than one block decodes differently only in its first 3 ms.
Alternatives considered: Blocks for OGG only (a second code path for no gain). A larger block (fewer OGG files change, but nearer the limit on a small stack).
Revisit if: libvorbis stops using the stack for this.

## 2026-12-27 — Names that differ only in case collide
Status: Accepted
Confidence: High
Decision: `resolve_output_paths` compares names with `str.casefold`, so `Bass` and `bass` become `Bass` and `bass_1`, on every system. Names keep their own case, and a batch without such a pair gets the names it always got.
Reason: macOS and Windows disks ignore case by default, so the second render replaced the first while both were reported as `ok`. `casefold` matched APFS on every pair tried, including `ß` and `ss`. On the 5,152 installed factory and Splice presets no name changes, under three templates.
Alternatives considered: Asking the output disk whether it ignores case (the same batch would get different names on different disks). `str.lower` (misses pairs APFS treats as equal).
Revisit if: a preset name turns up that the disk folds and `casefold` doesn't.
