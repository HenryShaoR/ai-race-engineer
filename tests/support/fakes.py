"""Deterministic fakes shared by the test suite: clock and shared-memory mappings."""

from __future__ import annotations

from collections.abc import Callable


class FakeClock:
    """Controllable clock: call it for the current time, ``advance`` to move it."""

    def __init__(self, initial: float = 0.0) -> None:
        self.now = float(initial)

    def __call__(self) -> float:
        return self.now

    def advance(self, delta_s: float) -> None:
        self.now += delta_s


class FakeBlock:
    """One open fake mapping; records reads and close."""

    def __init__(self, shm: FakeShm, name: str) -> None:
        self.shm, self.name = shm, name
        self.size = len(shm.data[name])
        self.closed = False

    def read(self, size: int | None = None) -> bytes:
        self.shm.reads.append(self.name)
        hook = self.shm.on_read.get(self.name)
        if hook is not None:
            hook()
        data = self.shm.data[self.name]
        return data if size is None else data[:size]

    def close(self) -> None:
        self.closed = True


class FakeShm:
    """Named fake mappings; ``opener`` has the ShmBuffer BlockOpener signature."""

    def __init__(self) -> None:
        self.data: dict[str, bytes] = {}
        self.on_read: dict[str, Callable[[], None]] = {}
        self.opened: list[str] = []
        self.reads: list[str] = []

    def opener(self, name: str, min_size: int) -> FakeBlock:
        if name not in self.data:
            raise FileNotFoundError(name)
        if len(self.data[name]) < min_size:
            raise ValueError(f"{name}: mapping too small")
        self.opened.append(name)
        return FakeBlock(self, name)
