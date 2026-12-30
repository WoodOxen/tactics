"""Bounded OpenGL framebuffer reuse and same-frame pixel transfers."""

from __future__ import annotations

import ctypes
from collections import deque
from contextlib import ExitStack
from typing import TYPE_CHECKING

import numpy as np

if TYPE_CHECKING:
    import moderngl


class _TransferError(RuntimeError):
    """The driver could not complete buffered readback."""


class _Fences:
    """OpenGL 3.2 sync functions absent from ModernGL's Python interface."""

    def __init__(self, ctx):
        # Resolve against the active EGL context, just as ModernGL does.
        load = ctx.mglo._context.load_opengl_function
        pointer, uint = ctypes.c_void_p, ctypes.c_uint
        self._insert = ctypes.CFUNCTYPE(pointer, uint, uint)(load("glFenceSync"))
        self._wait = ctypes.CFUNCTYPE(uint, pointer, uint, ctypes.c_uint64)(
            load("glClientWaitSync")
        )
        self._delete = ctypes.CFUNCTYPE(None, pointer)(load("glDeleteSync"))
        if not (self._insert and self._wait and self._delete):
            raise _TransferError("OpenGL sync unavailable")

    def _submit(self):
        fence = self._insert(0x9117, 0)  # GL_SYNC_GPU_COMMANDS_COMPLETE
        if not fence:
            raise _TransferError("Could not insert readback fence")
        return fence

    def _finish(self, fence):
        # GL_SYNC_FLUSH_COMMANDS_BIT submits any commands still queued.
        status = self._wait(fence, 1, 5_000_000_000)
        if status not in (0x911A, 0x911C):  # ALREADY_SIGNALED, CONDITION_SATISFIED
            raise _TransferError("OpenGL readback fence failed or timed out")


# Shader locations: RGB, axial depth and draw index, world normal, pixel motion.
_ATTACHMENTS = ((3, "f1"), (2, "f4"), (3, "f4"), (2, "f4"))


def _pixels(size, data, components, dtype, offset=0):
    """Own contiguous top-down arrays before recycling a readback slot."""
    width, height = size
    pixels = np.frombuffer(
        data,
        np.uint8 if dtype == "f1" else np.float32,
        count=width * height * components,
        offset=offset,
    )
    return pixels.reshape(height, width, components)[::-1].copy()


class _Target:
    """One view's draw attachments and optional pixel pack buffer."""

    def __init__(self, ctx, size):
        self.size = size
        self._buffer = None
        # Pack RGB last to keep float offsets aligned even for odd image sizes.
        self._offsets = [0] * len(_ATTACHMENTS)
        self._bytes = 0
        with ExitStack() as stack:
            targets = []
            for i, (components, dtype) in reversed(tuple(enumerate(_ATTACHMENTS))):
                attachment = ctx.renderbuffer(size, components=components, dtype=dtype)
                stack.callback(attachment.release)
                targets.append(attachment)
                self._offsets[i] = self._bytes
                self._bytes += size[0] * size[1] * components * int(dtype[1])
            depth = ctx.depth_renderbuffer(size)
            stack.callback(depth.release)
            self.fbo = ctx.framebuffer(targets[::-1], depth)
            stack.callback(self.fbo.release)
            self._resources = stack.pop_all()

    def _read(self):
        return tuple(
            _pixels(self.size, self.fbo.read(attachment=i, components=n, dtype=dtype), n, dtype)
            for i, (n, dtype) in enumerate(_ATTACHMENTS)
        )

    def _enqueue(self, ctx, fences):
        import moderngl

        try:
            if self._buffer is None:
                self._buffer = ctx.buffer(reserve=self._bytes)
                self._resources.callback(self._buffer.release)
            for i, (n, dtype) in enumerate(_ATTACHMENTS):
                self.fbo.read_into(
                    self._buffer,
                    attachment=i,
                    components=n,
                    dtype=dtype,
                    write_offset=self._offsets[i],
                )
            return fences._submit()
        except moderngl.Error as exc:
            raise _TransferError("Could not submit buffered readback") from exc

    def _collect(self):
        import moderngl

        try:
            # ModernGL's native buffer supports the Python buffer protocol.
            # Copy rows directly into their final arrays while the PBO is mapped.
            with memoryview(self._buffer.mglo) as data:
                return tuple(
                    _pixels(self.size, data, n, dtype, self._offsets[i])
                    for i, (n, dtype) in enumerate(_ATTACHMENTS)
                )
        except (moderngl.Error, AttributeError, BufferError, TypeError) as exc:
            raise _TransferError("Could not read pixel buffer") from exc

    def _close(self):
        self._resources.close()


class _Readback:
    """Pipeline two views on the context thread, draining before returning."""

    def __init__(self, ctx: moderngl.Context):
        self._ctx = ctx
        self._slots: list[_Target | None] = [None, None]
        try:
            self._fences = _Fences(ctx)
        except (AttributeError, TypeError, OSError, _TransferError):
            self._fences = None

    def _close(self):
        for i, target in enumerate(self._slots):
            if target is not None:
                target._close()
                self._slots[i] = None

    def _target(self, slot, view):
        size = (view.width, view.height)
        target = self._slots[slot]
        if target is None or target.size != size:
            if target is not None:
                target._close()
                self._slots[slot] = None
            self._slots[slot] = target = _Target(self._ctx, size)
        target.fbo.use()
        target.fbo.clear()
        return target

    def _render(self, views, draw):
        if self._fences is not None and len(views) > 1:
            try:
                return self._pipeline(views, draw)
            except _TransferError:
                # Replay only the current views. Never publish a partial batch.
                self._close()
                self._fences = None
        results = []
        for view in views:
            target = self._target(0, view)
            draw(view)
            results.append(target._read())
        return tuple(results)

    def _resolve(self, target, fence):
        try:
            self._fences._finish(fence)
            return target._collect()
        finally:
            self._fences._delete(fence)

    def _pipeline(self, views, draw):
        results = []
        pending = deque()
        try:
            for i, view in enumerate(views):
                if len(pending) == len(self._slots):
                    results.append(self._resolve(*pending.popleft()))
                target = self._target(i % len(self._slots), view)
                draw(view)
                pending.append((target, target._enqueue(self._ctx, self._fences)))
            while pending:
                results.append(self._resolve(*pending.popleft()))
            return tuple(results)
        finally:
            for _, fence in pending:
                self._fences._delete(fence)
