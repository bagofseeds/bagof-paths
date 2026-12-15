"""The asynchronous path wrapper.

`AsyncPath` exposes the same surface as [`Path`][bagof.paths.Path], but its
concrete, I/O-touching members are coroutines. It handles two kinds of driver:

- a **synchronous** driver (`pathlib`, `UPath`, `cloudpathlib`) is run on
  a sync view of the path in a worker thread, so the event loop is never
  stalled and the whole synchronous implementation -- engine, fallbacks,
  adapters -- is reused rather than written a second time;
- a **natively asynchronous** driver (one whose methods are coroutines, such
  as `anyio.Path`) is awaited directly, with no thread. For the few members
  such a driver does not have (`copy`, `walk`, ...), a local stdlib view is
  run in a thread as a fallback, so the whole surface still works.

The pure-path (lexical) members are inherited unchanged: they never block, so
they stay synchronous, exactly as on `Path`.
"""

from __future__ import annotations

import inspect
import os
from pathlib import Path as LocalPath

import typing_extensions as tx

from . import _bridge as bridge
from . import _engine as engine
from . import _glob, _staged
from ._args import path_arg
from ._base import BaseWrapper
from ._constants import LOCAL_PROTOCOLS, SCHEME_RE
from ._detect import is_async_driver as _is_async_driver
from ._errors import UnsupportedPathOperation
from ._fallbacks import MISSING_ERRORS, mode_status
from ._local_copy import LocalCopyMixin
from ._path import Path
from ._pathinfo import AsyncPathInfo, Facts, ask_async
from ._protocols import merged_storage_options
from ._purepath import PurePathMixin
from ._spec import BY_NAME, Member

_WALK_DONE = object()


def _awaitable(func: tx.Callable[..., tx.Any]) -> tx.Callable[..., tx.Any]:
    """Mark a plain method whose result is awaited or used with `async with`.

    Its call does no I/O; the work happens when the result is awaited or
    entered. The sync/async parity tests count it as asynchronous.
    """
    func._returns_awaitable = True  # type: ignore[attr-defined]
    return func


def _accepts_kw(func: tx.Any, name: str) -> bool:
    """Whether `func` declares a keyword parameter `name`."""
    try:
        return name in inspect.signature(func).parameters
    except (TypeError, ValueError):
        return False


class AsyncFile:
    """An async view over a synchronous file object.

    Each operation is one thread hop, so reads and writes on a blocking
    driver handle never stall the event loop. Use it as an async context
    manager and iterate it with `async for`.
    """

    def __init__(self, handle: tx.IO[tx.Any]) -> None:
        self._handle = handle

    async def read(self, *args: tx.Any) -> tx.Any:
        return await bridge.run(self._handle.read, *args)

    async def readline(self, *args: tx.Any) -> tx.Any:
        return await bridge.run(self._handle.readline, *args)

    async def write(self, data: tx.Any) -> int:
        return await bridge.run(self._handle.write, data)

    async def flush(self) -> None:
        await bridge.run(self._handle.flush)

    async def close(self) -> None:
        await bridge.run(self._handle.close)

    async def __aenter__(self) -> AsyncFile:
        return self

    async def __aexit__(self, *exc: tx.Any) -> None:
        await self.close()

    def __aiter__(self) -> AsyncFile:
        return self

    async def __anext__(self) -> tx.Any:
        line = await bridge.run(self._handle.readline)
        if not line:
            raise StopAsyncIteration
        return line


class _NativeAsyncFile:
    """An async view over a file handle that is *already* asynchronous.

    A native driver's `open` returns a handle whose reads and writes are
    coroutines (`anyio`), or an async context manager that yields one
    (`aiopath`). Either way its operations are awaited directly, with no
    thread. The context manager, when there is one, is held so that closing
    finalizes it.
    """

    def __init__(self, handle: tx.Any, cm: tx.Any = None) -> None:
        self._handle = handle
        self._cm = cm

    async def read(self, *args: tx.Any) -> tx.Any:
        return await self._handle.read(*args)

    async def readline(self, *args: tx.Any) -> tx.Any:
        return await self._handle.readline(*args)

    async def write(self, data: tx.Any) -> int:
        return await self._handle.write(data)

    async def flush(self) -> None:
        flush = getattr(self._handle, "flush", None)
        if flush is not None:
            result = flush()
            if inspect.isawaitable(result):
                await result

    async def close(self) -> None:
        if self._cm is not None:
            await self._cm.__aexit__(None, None, None)
            return
        # Prefer the async close; never await a plain sync close (some drivers
        # leak the underlying object's sync close through delegation).
        aclose = getattr(self._handle, "aclose", None)
        if aclose is not None:
            result = aclose()
            if inspect.isawaitable(result):
                await result

    async def __aenter__(self) -> _NativeAsyncFile:
        return self

    async def __aexit__(self, *exc: tx.Any) -> None:
        await self.close()

    def __aiter__(self) -> _NativeAsyncFile:
        return self

    async def __anext__(self) -> tx.Any:
        line = await self.readline()
        if not line:
            raise StopAsyncIteration
        return line


async def _adapt_async_file(opened: tx.Any) -> _NativeAsyncFile:
    """Turn what a native driver's `open` returned into an async file."""
    if inspect.isawaitable(opened):
        # anyio: a coroutine that resolves to the handle.
        return _NativeAsyncFile(await opened)
    if hasattr(opened, "__aenter__") and not hasattr(opened, "read"):
        # aiopath: an async context manager; enter it and keep it to close.
        handle = await opened.__aenter__()
        return _NativeAsyncFile(handle, cm=opened)
    return _NativeAsyncFile(opened)


def _maybe_async_driver(
    text: str,
    driver: tx.Any,
    storage_options: tx.Optional[tx.Mapping[str, tx.Any]],
) -> tx.Any:
    """A natively-async driver for a remote URL, or `None` to fall back.

    Prefers an fsspec `AsyncFileSystem` when the URL names a scheme whose
    installed backend is natively asynchronous. Returns `None` -- so the
    shared selection runs, wrapping a synchronous driver in a thread -- for an
    explicit `driver=`, a local path, an fsspec chain, or a scheme with no
    async backend installed.
    """
    if driver is not None:
        return None
    match = SCHEME_RE.match(text)
    if match is None:
        return None
    scheme = match.group(1).lower()
    if scheme in LOCAL_PROTOCOLS:
        return None
    from ._protocols import traits_for

    if traits_for(scheme).driver is not None:
        # A registered preferred driver wins over the async default, matching
        # the documented selection order.
        return None
    from . import _async_fsspec as fsspec_driver

    if not fsspec_driver.is_async_filesystem(scheme):
        return None
    options = merged_storage_options(scheme, storage_options)
    url = scheme + text[match.end(1):]
    return fsspec_driver.AsyncFSPath.from_url(url, scheme, options)


def _kept(item: tx.Any) -> tx.Tuple[tx.Any, tx.Optional[Facts]]:
    """A sync view's listed child and its listing record, made safe to read
    from the event loop (run where the listing ran: a worker thread)."""
    facts = item._listing_facts() if isinstance(item, BaseWrapper) else None
    if facts is not None:
        facts.freeze()
    return item, facts


async def _aglob_tree(path: tx.Any) -> tx.Optional[_glob.Tree]:
    """The subtree below an `AsyncPath` over a native driver in one
    recursive listing, where the driver has one."""
    lister = getattr(path._wrapped, "_glob_tree", None)
    if lister is None:
        return None
    found = await lister()
    if found is None:
        return None
    base, key, entries = found
    return _glob.tree_from(
        base,
        lambda child: key(child._wrapped),
        (
            (parent, name, path._adopt(child))
            for parent, name, child in entries
        ),
    )


class AsyncPath(PurePathMixin, LocalCopyMixin, BaseWrapper):
    """The `await` version of [`Path`][bagof.paths.Path]: the same
    methods, as coroutines.

    The parts that only describe a path (`name`, `parent`, `/`) stay
    plain; the parts that touch storage are awaited. An `AsyncPath` has
    every member of [`PurePath`][bagof.paths.PurePath], unchanged, and adds
    the methods below.

    ```pycon
    >>> import asyncio
    >>> from bagof.paths import AsyncPath
    >>> async def main() -> None:
    ...     p = AsyncPath("/etc/hostname")
    ...     if await p.exists():
    ...         print(await p.read_text())
    ```
    """

    __slots__ = ()

    _family: tx.ClassVar[str] = "async"
    # An AsyncPath subclass that customizes behavior sets this to its paired
    # sync Path subclass, so those overrides are honored inside the worker
    # thread where the synchronous implementation actually runs.
    _sync_type: tx.ClassVar[tx.Type[Path]] = Path

    # -- selection ---------------------------------------------------------
    def _from_string(
        self,
        text: str,
        driver: tx.Any,
        storage_options: tx.Optional[tx.Mapping[str, tx.Any]],
    ) -> tx.Any:
        """Prefer a natively-async driver, else the shared selection."""
        built = _maybe_async_driver(text, driver, storage_options)
        if built is not None:
            return built
        return super()._from_string(text, driver, storage_options)

    # -- delegation plumbing ----------------------------------------------
    def _native_method(self, name: str) -> tx.Any:
        """The wrapped driver's member, when it is native and implements it.

        The copy/move/rmdir/walk members are not on the spec table, so they
        do not travel through `_call`/`_aiter`. This routes them to a
        native driver directly, leaving the synchronous-view bridge for a
        driver that lacks them.
        """
        if _is_async_driver(self._wrapped):
            return getattr(self._wrapped, name, None)
        return None

    def _sync(self) -> Path:
        """A synchronous view to run in a thread.

        For a sync driver, a view over the driver itself. For a native async
        driver there is no such view, so a local stdlib view over the same
        filesystem path stands in -- used only for the members the driver
        lacks. A non-local async driver has no local stand-in.
        """
        wrapped = self._wrapped
        if _is_async_driver(wrapped):
            if self.is_local():
                return self._sync_type(LocalPath(os.fspath(wrapped)))
            raise UnsupportedPathOperation(
                "this operation",
                driver=wrapped,
                hint=(
                    "this async driver has no synchronous view; only the "
                    "methods it implements itself are available"
                ),
            )
        return self._sync_type(wrapped)

    def _wrap(self, result: tx.Any) -> tx.Any:
        """Re-wrap a sync path result as an async one of this path's type."""
        if isinstance(result, Path):
            driver = result._wrapped
            if _is_async_driver(self._wrapped) and not isinstance(
                driver, type(self._wrapped)
            ):
                # A result from the local stdlib fallback view: put it back in
                # the native driver's family so derived paths stay native.
                driver = type(self._wrapped)(str(driver))
            return self.with_wrapped(driver)
        return result

    async def _call(
        self,
        name: str,
        args: tx.Tuple[tx.Any, ...] = (),
        kwargs: tx.Optional[tx.Mapping[str, tx.Any]] = None,
    ) -> tx.Any:
        """Run one engine member: await the driver, or bridge a sync view."""
        kwargs = dict(kwargs or {})
        if _is_async_driver(self._wrapped):
            method = getattr(self._wrapped, name, None)
            if method is not None:
                member = BY_NAME[name]
                call_kwargs = engine._drop_defaults(kwargs, member.normalize)
                call_args = engine.coerce_args(member, args)
                if member.keyword_fallback and not engine.accepts(
                    self._wrapped, name, call_kwargs
                ):
                    # The method lacks a keyword (anyio.Path mirrors the
                    # running pathlib): answer from the driver's own lstat,
                    # else the local view below synthesizes or raises.
                    if callable(getattr(self._wrapped, "lstat", None)):
                        return await self._no_follow(member)
                else:
                    try:
                        result = method(*call_args, **call_kwargs)
                        if inspect.isawaitable(result):
                            result = await result
                    except (OSError, ValueError):
                        if not engine.quiet_check(self, member):
                            raise
                        return False
                    return engine._finish(self, result, member.result)
        # Sync driver, or a native driver that lacks this member.
        result = await bridge.run(getattr(self._sync(), name), *args, **kwargs)
        return self._wrap(result)

    async def _no_follow(self, member: Member) -> bool:
        """A status check with `follow_symlinks=False`, from `lstat()`."""
        try:
            result = self._wrapped.lstat()
            if inspect.isawaitable(result):
                result = await result
        except MISSING_ERRORS:
            return False
        except (OSError, ValueError):
            if not engine.quiet_check(self, member):
                raise
            return False
        return mode_status(member.name, result.st_mode)

    async def _aiter(
        self,
        name: str,
        args: tx.Tuple[tx.Any, ...] = (),
        kwargs: tx.Optional[tx.Mapping[str, tx.Any]] = None,
    ) -> tx.AsyncIterator[tx.Self]:
        """Iterate a directory member: async on the driver, or bridged."""
        kwargs = dict(kwargs or {})
        if _is_async_driver(self._wrapped):
            method = getattr(self._wrapped, name, None)
            if method is not None:
                member = BY_NAME[name]
                call_kwargs = engine._drop_defaults(kwargs, member.normalize)
                call_args = engine.coerce_args(member, args)
                iterator = method(*call_args, **call_kwargs)
                if inspect.isawaitable(iterator):
                    iterator = await iterator
                if hasattr(iterator, "__aiter__"):
                    async for item in iterator:
                        yield self._adopt(item)
                else:
                    for item in iterator:
                        yield self._adopt(item)
                return
        sync = self._sync()
        items = await bridge.run(
            lambda: [_kept(i) for i in getattr(sync, name)(*args, **kwargs)]
        )
        for item, facts in items:
            yield self._wrap_listed(item, facts)

    def _adopt(self, item: tx.Any) -> tx.Self:
        """A native driver's listed child, holding what its listing said."""
        facts = getattr(item, "_snapshot", None)
        if isinstance(facts, Facts) and facts.listed:
            return self._listed(item, facts)
        return self.with_wrapped(item)

    def _wrap_listed(self, item: tx.Any, facts: tx.Optional[Facts]) -> tx.Any:
        """`_wrap` for a listed child of the sync view, keeping its record."""
        result = self._wrap(item)
        if facts is not None and isinstance(result, BaseWrapper):
            result._snapshot = facts
        return result

    # -- status queries ----------------------------------------------------
    async def exists(self, *, follow_symlinks: bool = True) -> bool:
        """Whether the path exists.

        On a local path this follows Python 3.14 on every version: an
        error returns False rather than raising. A name too long for the
        file system is not there, and neither is one whose parent you may
        not search. To see the error, call `stat()`, which still raises.
        The other status checks (`is_file`, `is_dir`, `is_symlink`, ...)
        do the same.

        `follow_symlinks=False` (also on `is_file` and `is_dir`) asks about
        a symbolic link itself, on every Python version.

        ```pycon
        >>> import asyncio
        >>> asyncio.run(AsyncPath("a" * 300).exists())
        False
        ```
        """
        return await self._call(
            "exists", (), {"follow_symlinks": follow_symlinks}
        )

    async def is_file(self, *, follow_symlinks: bool = True) -> bool:
        """Whether the path is a regular file.

        Like `exists`, it returns False on an error on a local path.
        """
        return await self._call(
            "is_file", (), {"follow_symlinks": follow_symlinks}
        )

    async def is_dir(self, *, follow_symlinks: bool = True) -> bool:
        """Whether the path is a directory.

        Like `exists`, it returns False on an error on a local path.
        """
        return await self._call(
            "is_dir", (), {"follow_symlinks": follow_symlinks}
        )

    async def is_symlink(self) -> bool:
        """Whether the path is a symbolic link."""
        return await self._call("is_symlink")

    async def stat(self, *, follow_symlinks: bool = True) -> os.stat_result:
        """The result of `stat` on the path."""
        return await self._call(
            "stat", (), {"follow_symlinks": follow_symlinks}
        )

    async def lstat(self) -> os.stat_result:
        """Like `stat`, without following symbolic links."""
        return await self._call("lstat")

    @property
    def pathinfo(self) -> AsyncPathInfo:
        """What the path is, as
        [`Path.pathinfo`][bagof.paths.Path.pathinfo] says, with coroutine
        methods: `await p.pathinfo.is_dir()`.

        An answer the path already holds -- from the listing that yielded
        it, or asked before -- is returned without touching the store; any
        other is asked once, without blocking the event loop.
        """
        return self._info_view(AsyncPathInfo)

    async def _aquery_facts(
        self, view: str, key: str, facts: Facts
    ) -> tx.Dict[str, tx.Any]:
        """What the store says about this path, for `pathinfo`.

        Never a blocking call on the event loop: a synchronous driver is
        asked in a worker thread, a native one awaited.
        """
        wrapped = self._wrapped
        if not _is_async_driver(wrapped) or self.is_local():
            # A synchronous driver, or a native local one through its
            # stdlib view: the synchronous answer, in a thread.
            sync = self._sync()
            return await bridge.run(sync._query_facts, view, key, facts)
        from ._async_fsspec import AsyncFSPath

        if isinstance(wrapped, AsyncFSPath):
            # One fs._info() answers a whole view.
            return await wrapped._store_facts(view)
        return await ask_async(self, view, key, facts)

    async def samefile(self, other: tx.Any, *, strict: bool = True) -> bool:
        """Whether the path and `other` refer to the same file.

        `strict=False` works as in
        [`Path.samefile`][bagof.paths.Path.samefile].
        """
        if not strict:
            return await bridge.run(self._names_same_file, other)
        return await self._call("samefile", (other,))

    # -- extended status queries -------------------------------------------
    async def is_mount(self) -> bool:
        """Whether the path is a mount point."""
        return await self._call("is_mount")

    async def is_socket(self) -> bool:
        """Whether the path is a Unix domain socket."""
        return await self._call("is_socket")

    async def is_fifo(self) -> bool:
        """Whether the path is a FIFO (named pipe)."""
        return await self._call("is_fifo")

    async def is_block_device(self) -> bool:
        """Whether the path is a block device."""
        return await self._call("is_block_device")

    async def is_char_device(self) -> bool:
        """Whether the path is a character device."""
        return await self._call("is_char_device")

    async def is_junction(self) -> bool:
        """Whether the path is a junction (a Windows concept; else False)."""
        return await self._call("is_junction")

    # -- reading and writing -----------------------------------------------
    async def open(
        self,
        mode: str = "r",
        buffering: int = -1,
        encoding: tx.Optional[str] = None,
        errors: tx.Optional[str] = None,
        newline: tx.Optional[str] = None,
        *,
        atomic: bool = False,
    ) -> tx.Any:
        """Open the path and return an async file object.

        Use it with `async with` / `async for`. The handle's reads and
        writes are awaited directly on a native driver, or run in a worker
        thread on a synchronous one. `atomic=True` works as in
        [`Path.open`][bagof.paths.Path.open]: closing commits, leaving an
        `async with` block with an error discards.
        """
        if atomic:
            copy = _staged.check_atomic_mode(mode)
            if "x" in mode and await self.exists():
                raise _staged.exists_error(self)
            stage = await _staged.AsyncAtomicStage(self, copy=copy)
            try:
                handle = await stage.path.open(
                    mode, buffering=buffering, encoding=encoding,
                    errors=errors, newline=newline,
                )
            except BaseException as error:
                await stage.discard()
                _staged.reraise_naming_target(error, stage)
            return _staged.AsyncAtomicFile(handle, stage)
        kwargs = {
            "buffering": buffering, "encoding": encoding,
            "errors": errors, "newline": newline,
        }
        if _is_async_driver(self._wrapped):
            driver_open = getattr(self._wrapped, "open", None)
            if driver_open is not None:
                call_kwargs = engine._drop_defaults(
                    kwargs, BY_NAME["open"].normalize
                )
                opened = driver_open(mode, **call_kwargs)
                return await _adapt_async_file(opened)
        handle = await bridge.run(
            self._sync().open, mode,
            buffering=buffering, encoding=encoding,
            errors=errors, newline=newline,
        )
        return AsyncFile(handle)

    async def read_bytes(self) -> bytes:
        """Read the whole file as bytes."""
        return await self._call("read_bytes")

    async def read_text(
        self,
        encoding: tx.Optional[str] = None,
        errors: tx.Optional[str] = None,
        newline: tx.Optional[str] = None,
    ) -> str:
        """Read the whole file as text."""
        return await self._call(
            "read_text", (),
            {"encoding": encoding, "errors": errors, "newline": newline},
        )

    async def write_bytes(self, data: tx.Any, *, atomic: bool = False) -> int:
        """Write `data` to the file as bytes, replacing any content.

        `atomic=True` works as in
        [`Path.write_bytes`][bagof.paths.Path.write_bytes].
        """
        if atomic:
            async with _staged.aatomic(self) as staged:
                return await staged.write_bytes(data)
        return await self._call("write_bytes", (data,))

    async def write_text(
        self,
        data: str,
        encoding: tx.Optional[str] = None,
        errors: tx.Optional[str] = None,
        newline: tx.Optional[str] = None,
        *,
        atomic: bool = False,
    ) -> int:
        """Write `data` to the file as text, replacing any content.

        `atomic=True` works as in
        [`Path.write_bytes`][bagof.paths.Path.write_bytes].
        """
        if atomic:
            async with _staged.aatomic(self) as staged:
                return await staged.write_text(
                    data, encoding=encoding, errors=errors, newline=newline
                )
        return await self._call(
            "write_text", (data,),
            {"encoding": encoding, "errors": errors, "newline": newline},
        )

    # -- staged writes -----------------------------------------------------
    @_awaitable
    def staged(
        self,
        *,
        copy: bool = False,
        replace_type: bool = False,
        keep_on_failure: bool = False,
    ) -> _staged.AsyncStage:
        """A staging area for a new version of this path.

        The same as [`Path.staged`][bagof.paths.Path.staged], used with
        `async with`; the staged path is an `AsyncPath`:

        ```python
        async with AsyncPath("out/scan.nii.gz").staged() as tmp:
            await tmp.write_bytes(content)
        ```

        Outside an `async with` block, `await` it to make the staging
        area, then `await` its `commit()` or `discard()`.
        """
        return _staged.AsyncStage(
            self, copy=copy, replace_type=replace_type,
            keep_on_failure=keep_on_failure,
        )

    # -- directory iteration -----------------------------------------------
    async def iterdir(self) -> tx.AsyncIterator[tx.Self]:
        """Yield the paths of the directory's entries."""
        async for item in self._aiter("iterdir"):
            yield item

    async def glob(
        self,
        pattern: str,
        *,
        case_sensitive: tx.Optional[bool] = None,
        recurse_symlinks: bool = False,
    ) -> tx.AsyncIterator[tx.Self]:
        """Yield the paths matching `pattern` under this directory (the
        same matches as [`Path.glob`][bagof.paths.Path.glob])."""
        async for item in self._aglob(
            pattern, case_sensitive, recurse_symlinks, recursive=False
        ):
            yield item

    async def rglob(
        self,
        pattern: str,
        *,
        case_sensitive: tx.Optional[bool] = None,
        recurse_symlinks: bool = False,
    ) -> tx.AsyncIterator[tx.Self]:
        """Like `glob`, recursively."""
        async for item in self._aglob(
            pattern, case_sensitive, recurse_symlinks, recursive=True
        ):
            yield item

    async def _aglob(
        self,
        pattern: tx.Any,
        case_sensitive: tx.Optional[bool],
        recurse_symlinks: bool,
        *,
        recursive: bool,
    ) -> tx.AsyncIterator[tx.Self]:
        wrapped = self._wrapped
        if not _is_async_driver(wrapped) or self.is_local():
            # The shared glob over the synchronous view (a native local
            # driver's stdlib view), in one worker thread.
            sync = self._sync()
            items = await bridge.run(lambda: [
                _kept(item) for item in sync._glob(
                    pattern, case_sensitive, recurse_symlinks,
                    recursive=recursive,
                )
            ])
            for item, facts in items:
                yield self._wrap_listed(item, facts)
            return
        if not callable(getattr(wrapped, "iterdir", None)):
            # A native driver that cannot list keeps its own glob.
            async for item in self._aiter(
                "rglob" if recursive else "glob", (pattern,),
                {
                    "case_sensitive": case_sensitive,
                    "recurse_symlinks": recurse_symlinks,
                },
            ):
                yield item
            return
        requests = _glob.select(
            self.with_wrapped(wrapped), pattern,
            recursive=recursive, windows=self._windows_patterns(),
            case_sensitive=case_sensitive, recurse_symlinks=recurse_symlinks,
        )
        async for item in _glob.aiterate(requests, _aglob_tree):
            yield item

    # -- creation ----------------------------------------------------------
    async def mkdir(
        self, mode: int = 0o777, parents: bool = False, exist_ok: bool = False
    ) -> None:
        """Create a directory at the path."""
        await self._call(
            "mkdir", (),
            {"mode": mode, "parents": parents, "exist_ok": exist_ok},
        )

    async def touch(self, mode: int = 0o666, exist_ok: bool = True) -> None:
        """Create the file at the path, or update its modification time."""
        await self._call("touch", (), {"mode": mode, "exist_ok": exist_ok})

    # -- removal -----------------------------------------------------------
    async def unlink(self, *, missing_ok: bool = False) -> None:
        """Remove the file at the path."""
        await self._call("unlink", (), {"missing_ok": missing_ok})

    async def rmdir(self, *, recursive: bool = False) -> None:
        """Remove the directory at the path."""
        method = self._native_method("rmdir")
        if method is not None and _accepts_kw(method, "recursive"):
            # A native driver that models recursion itself (fsspec) takes the
            # flag directly; one that does not (a plain async path) falls to
            # the synchronous view, which handles the recursion.
            await method(recursive=recursive)
            return
        await bridge.run(self._sync().rmdir, recursive=recursive)

    # -- copying and moving ------------------------------------------------
    async def copy(
        self,
        target: tx.Any,
        *,
        follow_symlinks: bool = True,
        preserve_metadata: bool = False,
    ) -> tx.Self:
        """Copy this file or directory to `target`; return the new path."""
        method = self._native_method("copy")
        if method is not None:
            return self.with_wrapped(await method(path_arg(target)))
        return self._wrap(
            await bridge.run(
                self._sync().copy, target,
                follow_symlinks=follow_symlinks,
                preserve_metadata=preserve_metadata,
            )
        )

    async def copy_into(
        self,
        target_dir: tx.Any,
        *,
        follow_symlinks: bool = True,
        preserve_metadata: bool = False,
    ) -> tx.Self:
        """Copy into `target_dir`, keeping this path's name."""
        method = self._native_method("copy_into")
        if method is not None:
            return self.with_wrapped(await method(path_arg(target_dir)))
        return self._wrap(
            await bridge.run(
                self._sync().copy_into, target_dir,
                follow_symlinks=follow_symlinks,
                preserve_metadata=preserve_metadata,
            )
        )

    async def move(self, target: tx.Any) -> tx.Self:
        """Move this path to `target`; return the new path."""
        method = self._native_method("move")
        if method is not None:
            return self.with_wrapped(await method(path_arg(target)))
        return self._wrap(await bridge.run(self._sync().move, target))

    async def move_into(self, target_dir: tx.Any) -> tx.Self:
        """Move into `target_dir`, keeping this path's name."""
        method = self._native_method("move_into")
        if method is not None:
            return self.with_wrapped(await method(path_arg(target_dir)))
        return self._wrap(
            await bridge.run(self._sync().move_into, target_dir)
        )

    # -- traversal ---------------------------------------------------------
    async def walk(
        self,
        top_down: bool = True,
        on_error: tx.Optional[tx.Callable] = None,
        follow_symlinks: bool = False,
    ) -> tx.AsyncIterator[tx.Tuple[tx.Self, tx.List[str], tx.List[str]]]:
        """Walk the tree, yielding `(path, dirnames, filenames)` per dir.

        One directory per thread hop, so mutating `dirnames` in place to
        prune the descent works exactly as it does on the sync wrapper. Note
        that `on_error` runs in a worker thread.

        A natively-async driver walks on its own coroutine surface; pruning
        by editing `dirnames` is not propagated there, since the driver
        produced the whole level before it was yielded.
        """
        method = self._native_method("walk")
        if method is not None:
            kw = (
                {"top_down": top_down}
                if _accepts_kw(method, "top_down") else {}
            )
            iterator = method(**kw)
            if inspect.isawaitable(iterator):
                iterator = await iterator
            if hasattr(iterator, "__aiter__"):
                async for row in iterator:
                    path, dirnames, filenames = row
                    yield self._adopt(path), dirnames, filenames
            else:
                for row in iterator:
                    path, dirnames, filenames = row
                    yield self._adopt(path), dirnames, filenames
            return
        rows = self._sync().walk(top_down, on_error, follow_symlinks)

        def step() -> tx.Any:
            row = next(rows, _WALK_DONE)
            if row is _WALK_DONE:
                return row
            return _kept(row[0]), row[1], row[2]

        while True:
            row = await bridge.run(step)
            if row is _WALK_DONE:
                return
            (dirpath, facts), dirnames, filenames = row
            yield self._wrap_listed(dirpath, facts), dirnames, filenames

    # -- resolving and expanding -------------------------------------------
    async def resolve(self, strict: bool = False) -> tx.Self:
        """The absolute path, with symlinks resolved."""
        return await self._call("resolve", (), {"strict": strict})

    async def absolute(self) -> tx.Self:
        """The absolute path, without resolving symlinks."""
        return await self._call("absolute")

    async def expanduser(self) -> tx.Self:
        """The path with a leading `~` expanded."""
        return await self._call("expanduser")

    async def readlink(self) -> tx.Self:
        """The path a symbolic link points to."""
        return await self._call("readlink")

    async def rename(self, target: tx.Any) -> tx.Self:
        """Rename the path to `target` and return the new path."""
        method = self._native_method("rename")
        if method is not None:
            return self.with_wrapped(await method(path_arg(target)))
        return await self._call("rename", (self._coerce_target(target),))

    async def replace(self, target: tx.Any) -> tx.Self:
        """Rename the path to `target`, replacing any existing file."""
        method = self._native_method("replace")
        if method is not None:
            return self.with_wrapped(await method(path_arg(target)))
        return await self._call("replace", (self._coerce_target(target),))

    # -- permissions and ownership -----------------------------------------
    async def chmod(self, mode: int, *, follow_symlinks: bool = True) -> None:
        """Change the file mode and permission bits."""
        await self._call(
            "chmod", (mode,), {"follow_symlinks": follow_symlinks}
        )

    async def lchmod(self, mode: int) -> None:
        """Like `chmod`, without following symbolic links."""
        await self._call("lchmod", (mode,))

    async def owner(self, *, follow_symlinks: bool = True) -> str:
        """The login name of the file's owner."""
        return await self._call(
            "owner", (), {"follow_symlinks": follow_symlinks}
        )

    async def group(self, *, follow_symlinks: bool = True) -> str:
        """The group name of the file."""
        return await self._call(
            "group", (), {"follow_symlinks": follow_symlinks}
        )

    # -- links -------------------------------------------------------------
    async def symlink_to(
        self, target: tx.Any, target_is_directory: bool = False
    ) -> None:
        """Make this path a symbolic link to `target`."""
        await self._call(
            "symlink_to", (target,),
            {"target_is_directory": target_is_directory},
        )

    async def hardlink_to(self, target: tx.Any) -> None:
        """Make this path a hard link to `target`."""
        await self._call("hardlink_to", (target,))

    async def link_to(self, target: tx.Any) -> None:
        """Make `target` a hard link to this path.

        .. deprecated::
           `link_to` takes the *reverse* argument order of
           `hardlink_to` and was removed from `pathlib` in Python
           3.12. Prefer `hardlink_to`; this is kept, and synthesized
           where the driver dropped it, only for backward compatibility.
        """
        await self._call("link_to", (target,))

    # -- cloud transfer and cache ------------------------------------------
    async def as_url(self, **kwargs: tx.Any) -> str:
        """A URL for the path; keyword arguments pass to the driver."""
        return await self._call("as_url", (), kwargs)

    async def download_to(self, destination: tx.Any) -> tx.Any:
        """Download the path's contents to a local `destination`."""
        return await self._call("download_to", (destination,))

    async def upload_from(self, source: tx.Any, **kwargs: tx.Any) -> tx.Any:
        """Upload a local `source` to the path."""
        return await self._call("upload_from", (source,), kwargs)

    async def clear_cache(self) -> None:
        """Discard any locally cached copy of the path (cloudpathlib)."""
        await self._call("clear_cache")

    # -- recursive copy / remove aliases -----------------------------------
    async def rmtree(self) -> None:
        """Remove the directory tree at the path. Alias of `rmdir`."""
        await self.rmdir(recursive=True)

    async def copytree(
        self,
        target: tx.Any,
        *,
        follow_symlinks: bool = True,
        preserve_metadata: bool = False,
    ) -> tx.Self:
        """Copy a directory tree to `target`. Alias of `copy`."""
        return await self.copy(
            target,
            follow_symlinks=follow_symlinks,
            preserve_metadata=preserve_metadata,
        )
