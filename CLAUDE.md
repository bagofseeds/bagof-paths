# CLAUDE.md — bagof-paths

Repo-specific guidance for coding agents. bagofseeds publishes standalone
**`bagof-*`** packages (this is one) and the **`fiery-*`** namespace; they
share packaging, CI, docs, and workflow conventions. For those shared
conventions see the org guide (`bagofseeds/.github`, `CONTRIBUTING.md` +
`CLAUDE.md`). This file records only what is specific to `bagof.paths`.

## What this package is

A **wrapper** over any path-like object — stdlib `pathlib.Path`,
universal-pathlib's `UPath`, cloudpathlib's `CloudPath`/`AnyPath`, or an
unknown driver — exposing one uniform, `pathlib`-style surface. For each
member of that surface it does one of three things:

- **delegate** to the wrapped object when it implements the member;
- **synthesize a fallback** from more primitive members it does have
  (`read_text` from `read_bytes`, `read_bytes` from `open`, `copy` from
  `shutil`, `walk` from `iterdir`, …);
- **raise** one named error, `UnsupportedPathOperation`, when neither is
  possible.

Anything a driver exposes that the surface does not name is still reachable
through `path.wrapped`. A sync `Path` and an async `AsyncPath` share the whole
surface; `AsyncPath` runs a synchronous driver in a worker thread. A third
front-end, `PurePath`, exposes only the lexical surface (no I/O), and a remote
URL is parsed with no backend installed -- the same lexical driver also backs
`Path` as the no-backend fallback, so a lexical operation works and only an I/O
call raises.

## Layout

```
src/bagof/paths/
  __init__.py    # re-exports, and nothing else -- the public face
  _constants.py  # SCHEME_RE, member kinds/result policies, the member sets
                 #   (ADAPTER_MEMBERS, COMPUTED_MEMBERS, ACCESSOR_MEMBERS),
                 #   LOCAL_PROTOCOLS
  _errors.py     # UnsupportedPathOperation, NoDriverError
  _spec.py       # the Member table: the whole delegated surface, once
  _engine.py     # the policy engine: delegate -> normalize kwargs -> unwrap
                 #   wrapper args -> re-wrap path results -> else fallback ->
                 #   else raise
  _base.py       # BaseWrapper: construction/selection, identity, derivation,
                 #   the location + driver-specific accessor properties
  _fallbacks.py  # the synthesis functions named by Member.fallback
  _match.py      # vendored CPython 3.13 glob.translate (PSF-licensed) for
                 #   match/full_match, computed lexically on the canonical path,
                 #   and for the shared glob
  _glob.py       # the shared glob/rglob: CPython 3.14's selectors (PSF) over
                 #   any driver's listing, sans-IO for Path and AsyncPath
  _pathinfo.py   # PathInfo/AsyncPathInfo and the Facts record behind
                 #   `pathinfo`: 3.14's two views, from a listing or asked once
  _drivers.py    # driver adapters (rmdir/copy/move/walk divergence, listings,
                 #   glob_tree, pathinfo reads) +
                 #   register_driver
  _protocols.py  # ProtocolTraits, register_protocol, canonical_scheme
  _detect.py     # is_async_driver: whether a driver's members are coroutines
  _select.py     # driver selection: build a backend from a URL string
  _purepath.py   # PurePathMixin: the lexical surface, shared sync by both
  _pure_driver.py # PureCloudPath: the dependency-free lexical driver for a
                 #   remote URL (no backend needed); also the _select fallback
  _pure.py       # PurePath: the public pure level (lexical surface, no I/O)
  _path.py       # Path: thin, real-signature methods over the engine
  _async_path.py # AsyncPath + AsyncFile: the async surface over the bridge
  _async_fsspec.py # AsyncFSPath: a native async path over an fsspec
                 #   AsyncFileSystem (the async cloud driver)
  _local_copy.py # local_copy() / local_stage(): scoped local copies of
                 #   remote paths for libraries that open by name
  _bridge.py     # run a blocking callable in the default thread pool
  _staged.py     # Stage/AsyncStage: staged writes, commit/discard, and the
                 #   atomic file objects behind atomic=
tests/
  test_import.py, test_identity.py, test_derivation.py
  test_path_sync.py, test_path_io.py, test_fallbacks.py, test_match.py
  test_pathinfo.py            # pathinfo vs the measured 3.14 info table
  test_glob.py                # glob vs the measured 3.14 tables, per driver
  test_internals.py, test_drivers.py, test_async.py
  test_parity_gap.py          # the pathlib/UPath/cloud surface parity
  test_driver_selection.py    # URL construction + register_protocol
  test_url_query.py           # what part of a URL is not the path
  test_is_local.py            # is_local() agrees with __fspath__
  test_staged.py              # staged() writes and atomic= writers
  test_local_copy.py          # local_copy() / local_stage() lifetimes
  test_parity.py              # sync/async surfaces stay in lockstep
  test_docstrings.py          # every pycon block in a docstring or page
  test_licensing.py
```

**Every module is private; `__init__.py` holds no code.** A name a user should
reach is re-exported there and listed in `__all__`. griffe builds the API
reference from dotted paths, so a public function and a module of the same
name would collide.

## How it works

- **The surface is described once, in `_spec.py`.** A `Member` says how a
  pathlib member is delegated: its `kind` (PURE = lexical, never async; IO =
  touches a filesystem, gets an async counterpart), how its result is treated
  (`SCALAR` / re-wrap a path / a tuple or iterator of paths), the kwargs
  forwarding policy (`normalize`: forward a keyword only when it differs from
  its default, so a driver with an older signature still works), and an
  optional `fallback` with the `needs` that gate it.
- **`_engine.py` is the one place the delegate/fallback/raise decision lives.**
  Every `Path`/`AsyncPath` method is a thin call into it, so the policy is
  written once rather than in sixty method bodies.
- **`_purepath.py` holds the lexical members** — they never block, so both
  wrappers inherit them as the same synchronous methods. IO members are the
  only thing written twice (a sync method on `Path`, an async one on
  `AsyncPath`); `test_parity.py` fails the moment the two drift.
- **A remote URL's query is never part of its name** (issue #17, design
  §5). An unencoded `?` starts the query on every remote scheme (`query`
  trait, on by default); a `#` starts a fragment only on `http(s)`
  (`fragment` trait), elsewhere it is a character of the name. The lexical
  members run on `BaseWrapper._query_free()` (`_protocols.path_part`), the
  driver rebuilt via its own `with_segments`. This is deliberate even where
  a backend keeps `?` in a key (s3, gs, memory): names must move *across*
  stores. The string, `.path`, identity and I/O keep the query; a derived
  path drops it; `without_query()` returns the whole path without it. Where
  the wrapper builds a path from a name inside one store (`copy_into`,
  `move_into`, the fallback `walk`) it uses `_store_name()`, so two keys
  differing only after a `?` are never merged. Local paths keep `?`/`#`;
  `file:` URIs follow Python 3.14's `from_uri` on every version
  (`_local_from_file_uri`), never the running pathlib.
- **`is_local()` and `__fspath__` share one test** (`BaseWrapper.is_local`:
  `_store()` is `""`, i.e. the protocol is in `LOCAL_PROTOCOLS` and the path
  is not an fsspec chain), so a path is local exactly when `os.fspath` gives
  its file name. It is lexical and synchronous on every front-end; the local
  set is fixed, not a protocol trait. Code that branches on "local" calls
  `is_local()`, never `protocol in LOCAL_PROTOCOLS`: a backendless chain's
  protocol is `""` (issue #49).
- **Staged writes (`_staged.py`, design §5).** `staged()` yields a path in a
  hidden staging directory beside the target (local temp dir for a remote
  target), named exactly like the target; commit moves whatever was created
  there (file: one `os.replace`; directory or type change: move aside, move
  in, move back on failure; remote: upload, never a streamed write, since
  fsspec commits on close even after an error). A failed commit removes the
  staged data and raises `CommitError` (`keep_on_failure=True` keeps it for
  another commit) -- unless it failed after changing the target
  (`_TargetChanged`): then nothing is removed, and an old directory that
  could not be moved back stays in its own `.<name>.old-*` beside the
  target, named by `CommitError.previous` (#57). `atomic=` on the writers is built on it
  (`AtomicStage`/`AsyncAtomicStage`, `atomic()`/`aatomic()`) and must act as
  the plain write wherever the stage would show: it refuses a directory
  (#45), a failure leaves nothing behind and raises the error itself (#46),
  and the error names the target, not the staging directory (#47). An
  `OSError` leaving a `staged()` block names the target too (#60), changed
  in place (`_name_target`); inside the block it names the staged path.
  `AsyncPath.staged` is a plain method returning an `AsyncStage` (marked
  `_awaitable` for the parity tests): no I/O until it is entered or awaited.
- **Local copies (`_local_copy.py`).** `local_copy()` (one mixin on `Path`
  and `AsyncPath`) downloads a remote file/tree under its exact name into a
  stage: the explicit `stage=`, else the active `local_stage()` (a
  `ContextVar`, so per thread and task -- the bridge runs worker calls in a
  copy of the caller's context so the stage reaches them), else a private
  one. A stage lays copies out as `<scheme>/<bucket>/<key>` and ref-counts
  them: each goes with its last holder; the stage removes leftovers on close.
  A copy taken by hand is never removed by GC (a library may still read it);
  only `cleanup()` or its stage closing removes it.
- **`pathinfo` (`_pathinfo.py`, design §5, #64)** answers as 3.14's
  `Path.info` on every driver: an `LSTAT` view (the path itself; filled by
  a listing -- `iterdir`, `glob`, `walk` -- at no cost) and a `STAT` view
  (what it leads to; read once, when first needed). A listed non-link is
  typed by its listing; `exists()`, `size()` and `mtime()` come from
  `STAT`, read together; a listed entry keeps no failed `STAT` read, as
  `os.DirEntry` keeps no failed stat. The adapter reads a view
  (`query_facts`); `tests/test_pathinfo.py` holds every driver to the
  measured 3.14 table.
- **One shared `glob` (`_glob.py`, design §5).** `glob`/`rglob` never
  delegate while the driver has `iterdir`: CPython 3.14's selectors run
  over the wrapper's own `iterdir()` children (so matches carry
  `pathinfo`), yielding I/O requests that `iterate`/`aiterate` answer. A
  `**` first asks the adapter's `glob_tree` for one recursive listing
  (UPath `fs.find`, cloudpathlib `walk()`, `AsyncFSPath._find`; never a
  local or symlinked store). Results are 3.14's on every driver and
  version; the reconciled differences are in the §5 table.
- **`_drivers.py` absorbs the operations backends genuinely disagree on** —
  `rmdir` recursion, native `copy`/`move`, `walk` — behind adapters selected
  by driver type. A `GenericAdapter` duck-types any driver; named subclasses
  override only the points a known driver diverges. **Data-loss defaults are
  defused here** (UPath's bare `rmdir()` recurses, so the wrapper always
  passes `recursive=False`).
- **`_base.py` builds and identifies the wrapper.** Identity is
  driver-independent: `__eq__`/`__hash__` on a canonical `(store, path)`
  key (`_store()`: the scheme with aliases folded, or every link of an fsspec
  chain), and front-end-independent (a `Path`, a `PurePath` and an
  `AsyncPath` at one location are equal). Derivation flows through one hook, `with_wrapped`, so a subclass's
  state rides onto every derived path.
- **`AsyncPath` handles two kinds of driver.** A *synchronous* driver is run
  on a sync view of the same driver in a worker thread (`_bridge.run` =
  `loop.run_in_executor` + `functools.partial`, stdlib only, 3.8-safe), so no
  policy is written twice. A *natively-async* driver (coroutine members, e.g.
  `anyio.Path`) is awaited directly through the `_call`/`_aiter`/`open` seam;
  the few members it lacks (`copy`, `walk`, ...) fall back to a **local stdlib
  view** run in a thread, and results are re-wrapped back into the driver's
  family. Which strategy applies is `_is_async_driver(wrapped)`, worked out
  once per driver type and cached; a non-local async driver has no local
  view, so a member it lacks raises rather than round-tripping through a cache
  path.

### The native async cloud driver (`_async_fsspec.py`)

`AsyncPath("s3://...")` gets a real coroutine I/O surface, not a synchronous
driver in a thread, when the scheme's installed fsspec backend is natively
async. `AsyncFSPath` is a **wrapped driver object** (like a `UPath`), not a
wrapper: `AsyncPath` holds one and reaches it through the native seam. It
presents synchronous lexical members (over a `PurePosixPath` of the fs path)
and coroutine I/O members whose names match the pathlib surface, each mapping
to fsspec's own async method (`read_bytes`⇐`_cat_file`, `write_bytes`⇐
`_pipe_file`, `iterdir`⇐`_ls`, `walk`⇐`_walk`, `rmdir`⇐`_rm` with `recursive`
wired through so a bare `rmdir()` never deletes a tree, `rename`/`move`⇐
`_mv_file`, `copy`⇐`_cp_file`). `.path` is the backend's own
`_strip_protocol`, so identity matches `UPath` at the same URL. A
`relative_to` result carries an explicit relative flag (s3's `b/k` has no
leading slash to tell it apart): it prints and joins without the scheme, is
not absolute, refuses I/O, and -- on every front-end (`_base._is_relative`)
-- compares as the bare relative POSIX path, as `UPath` does (#65).

Three things are load-bearing:

- **The filesystem is resolved per running event loop**, not captured once.
  fsspec's instance cache is keyed by options and thread, not by loop, so a
  session built under one loop is dead under another (verified: two
  `asyncio.run` calls get the same cached instance). `_resolve_fs` keys a
  cache on `asyncio.get_running_loop()`, builds with `asynchronous=True,
  skip_instance_cache=True` (mandatory, or fsspec's cache undoes the per-loop
  keying; no `loop=` is passed), holds a per-loop `asyncio.Lock` so a startup
  fan-out builds one filesystem rather than N (kept only while a build is
  waited for: before 3.10 a lock holds its loop), and `await`s
  `set_session()` only when the attribute exists (s3fs/HTTP-specific, absent
  on the base). The cache is weak on the loop, but a backend's aiohttp
  session captures the loop and keeps it alive, so the weak key never fires
  for exactly the session-holding backends -- `_sweep_closed_loops` on each
  resolve drops entries whose loop has closed (only drops: nothing can be
  awaited on a closed loop, so such a loop leaks its connections). The
  options cache key comes from `_freeze`, which falls back to an object's
  **identity** (not its `repr`) for an unhashable leaf, so two distinct
  credential objects never collide onto one filesystem.
- **Sessions are closed by the loop's `shutdown_asyncgens()`** (#69). In
  async mode s3fs (`_s3creator`), HTTP/gcsfs (`_session`) and adlfs
  (`service_client`) leave closing to the caller, and we build these
  filesystems, so closing them is ours. The first filesystem cached on a loop
  that *has* one of those attributes (`_holds_session`: the attribute, not
  its value -- gcsfs opens `_session` on its first request) starts
  `_close_on_shutdown`, an async generator kept in that loop's cache (never
  for a session-less filesystem: the generator's finalizer holds the loop,
  which would defeat the weak key; its frame holds no loop). Its object is
  renamed (`_CLOSER_NAME`) so asyncio's own warnings about it name no
  private helper. Its `finally` -- run by `shutdown_asyncgens()`, alongside
  every other live generator's `aclose()` -- adds the loop to `_FINISHED`,
  drops its cache entry and closes every session concurrently (failures
  swallowed). It waits for nothing else and reads no asyncio internals, so
  it is deterministic on any loop. A resolve on a finished loop raises
  `RuntimeError` and builds nothing; one whose build was under way when the
  closer ran closes what it built and raises (`_keep`). The contract, as the
  README says: cloud I/O from another generator's cleanup during that
  shutdown is unsupported (it races the close, or raises), and a *first*
  session opened then starts a closer the loop never closes (leaked -- no
  public way to tell that shutdown has begun). `_FS_BY_LOOP` and
  `_FINISHED` are shared by every thread's loops, so `_CACHE_LOCK` guards
  them (never across an await); a per-loop cache is only touched on its own
  loop. Left to the backends: aiobotocore's own per-request generators,
  and anything a backend registers for itself.
- **fsspec is imported lazily**, inside functions, so importing the module (and
  the package) never imports fsspec -- the dependency-free core still imports
  on the 3.8 floor.

Selection is an overridable hook: `BaseWrapper._from_string` runs the shared
selection; `AsyncPath._from_string` prefers `AsyncFSPath` for a remote URL
whose backend is natively async (explicit `driver=` still wins), else falls
back to today's behavior (a synchronous driver in a thread), so nothing
regresses when no async backend is installed. The six adapter members
(`copy`/`copy_into`/`move`/`move_into`/`rmdir`/`walk`) are not on the spec
table, so `_call`/`_aiter` do not carry them; `AsyncPath` routes them to a
native driver directly when it has the member, else through the sync-view
bridge. **Testing** uses an in-process natively-async backend
(`AsyncFileSystemWrapper` over `MemoryFileSystem`) -- no credentials, no
network; the true loop/session rebinding only shows against a real backend
(s3fs/HTTP), which is a documented coverage gap.

### Adding a member to the surface

1. Add a `Member` to `_spec.py` (pick `kind`, `result`, `normalize`, and a
   `fallback`/`needs` if it can be synthesized).
2. If it can be synthesized, add the function to `_fallbacks.py` and its name
   to `FALLBACKS`.
3. Add a thin method on `Path` (sync) and, for an IO member, on `AsyncPath`
   (async, bridged) with **matching signatures** — `test_parity.py` enforces
   this.
4. Lexical members go on `PurePathMixin` instead (shared, sync on both).
5. A driver-specific *accessor* (a property like `bucket`/`fs`) lives on
   `BaseWrapper` and is listed in `ACCESSOR_MEMBERS`; `supports()` answers for
   it from the driver **class**, never by reading the property (reading
   universal-pathlib's `fs`/`info` builds the filesystem and can raise).

### Driver selection (`_select.py` + `_protocols.py`)

`Path("s3://…")` picks a backend: explicit `driver=` > a protocol's registered
preference > universal-pathlib > cloudpathlib's concrete class > `NoDriverError`.
universal-pathlib is the automatic default (it builds any fsspec URL lazily);
cloudpathlib is the fallback, selected from its own registry — never `AnyPath`,
which silently returns a local path for an unknown scheme. Only
universal-pathlib's *unknown-scheme* `ValueError` becomes `NoDriverError`; a
recognised scheme's real error, and any preferred driver's error, propagate.
`register_protocol` carries a scheme's traits (bucketed, aliases, absolute) and
optional preferred driver in one call; register protocols **at import time**,
since traits feed a path's canonical identity.

**Credentials ride on `storage_options`.** `Path(url, storage_options={...})`
forwards a connection dict to the chosen factory. Per-scheme defaults are set
with `set_storage_options(scheme, {...})`, which keeps the scheme's other
traits; `register_protocol` **replaces a scheme wholesale**, so it is for
*defining* a scheme, not for adding options to a built-in one (doing that
would drop `bucketed`/`absolute` and detach aliases). A per-call dict
overrides the per-scheme default key by key; the merge lives in
`_protocols.merged_storage_options`, used by both `_select.build` and the
explicit-`driver=` path in `_build_from_string` (so an explicit driver still
gets the scheme's defaults). The factory contract is `driver(text,
**options)`, called with the URL alone when there are no options (so a
historical `str -> path` driver still works). A per-scheme default keys on the
leading scheme, so an fsspec **chain** URL (`simplecache::s3://...`, whose
identity scheme is empty) carries per-call options only. `storage_options` is valid
only for a remote URL: a local path, a local scheme, or a pre-built driver
object with options is a `TypeError`. cloudpathlib takes a `Client`, not an
options dict, so options + only cloudpathlib available is a `TypeError`
pointing at `driver=`. Secrets never reach a printed surface:
`ProtocolTraits.__repr__` redacts `storage_options` to `<redacted>`; the
`path.storage_options` accessor deliberately returns the live dict (secrets and
all) and says so. A **synchronous `Path` refuses an async driver** at
construction (`is_async_driver` in `_detect.py`, shared with `AsyncPath`) since
a sync method over coroutine members returns un-awaited coroutines.

## Conventions specific to this repo (do not regress)

1. **Wide Python (3.8+).** Runtime code must stay old-compatible: no walrus in
   paths 3.8 rejects, no PEP 604 `|` or PEP 585 `list[...]` in *values*, never
   subscript an abc/builtin generic at runtime. Modern typing lives in
   **annotations only** — every module starts with `from __future__ import
   annotations`.
2. **All typing goes through `import typing_extensions as tx`.** Do not import
   from `typing` or `collections.abc`.
3. **The core stays dependency-free.** Only `typing_extensions`; `upath` and
   `cloudpathlib` are optional extras (Python ≥ 3.9), so the 3.8 CI leg is
   core-only. Tests against the real backends use `pytest.importorskip`. The
   coverage job installs the backends (they are in `tests/requirements.txt`),
   so adapter/accessor code measured there is exercised against them.
4. **Never leak an internal name into a user-facing error.** Name the
   operation and the driver, never a private helper.
5. **`match`/`full_match` are computed lexically** on the canonical path via
   the vendored `_match.py`, never delegated — so they are identical across
   drivers and Python versions.
6. **Mark every workaround for an upstream bug.** A backend wrong by its own
   contract (not merely unlike pathlib) is worked around where its answer is
   consumed, never monkeypatched, under a comment starting `# upstream:`
   that names the package, the version measured, the bug, our issue, and
   what to do once it is fixed upstream. Add a row to *Upstream bugs worked
   around* in `design/path-wrapper.md` §5, with its regression test.

## When a behaviour is a judgement call, check the neighbours first

`pathlib`, `UPath`, and `cloudpathlib` have met most of these questions.
Before deciding one by argument, **find out what they do — by running it**:

```sh
python3 -m venv /tmp/priorart && /tmp/priorart/bin/pip install -q universal-pathlib cloudpathlib
```

The design records where their behaviours are reconciled and why (see
`design/path-wrapper.md` §5, the measured divergence table). Where a
divergence would silently corrupt data (UPath's recursive `rmdir`,
cloudpathlib's `unlink(missing_ok=True)` default), the wrapper picks the safe
answer and there is a regression test for it.

## Documentation style (`README.md`, `docs/*.md`, public docstrings)

Docs are for Python developers who want a uniform path API — not experts in
fsspec, cloud SDKs, or this wrapper's internals.

1. **Lead with what the user writes**; show the simplest spelling first.
2. **Say what it does, not how it works** — no internal names or private
   attributes in a public docstring (mkdocstrings renders it as a doc page).
3. **Real `pycon`, not pseudo-code.** `tests/test_docstrings.py` runs every
   ```pycon``` block in a docstring, the README, and `docs/comparison.md`, on
   the 3.8 core-only leg too. So a runnable example must use a **local** path
   (a `s3://` example needs a backend and would fail there) — put cloud
   illustrations in a plain ```python``` fence, which the site renders but the
   test never runs.
4. **Short sentences, no filler.**

## Gate before a PR

```sh
pip install .[test]
cd /tmp && python -m pytest <repo>/tests -q     # from a neutral cwd
ruff check src tests
codespell src tests docs
```

**Run more than one Python before pushing** if you touched anything
version-sensitive — `pathlib` gained members across versions (`walk` 3.12,
`copy`/`info` 3.14; `is_junction` 3.12; `hardlink_to` 3.10) and drops others
(`link_to` removed 3.12); pathlib 3.15 also reads `__vfspath__` from a
`copy`/`move` target's class. CI covers 3.8 and current, and those ends are where
things differ; a member present on one interpreter and synthesized on another
will only show the gap on the version that lacks it. The coverage job runs a
single current interpreter, so a fallback that only fires on old Pythons needs
a test that drives it with a driver lacking the native member (see the
walk-fallback and `hardlink_to`-fallback tests) or it reads as uncovered.

## Deferred (not yet built)

- A **sync-over-async portal** -- `Path` (synchronous) over an async driver,
  by driving an event loop. (`AsyncPath` over an async driver, including the
  fsspec cloud driver, is done; the reverse is not.)
- A **`to()`** converter between drivers.
