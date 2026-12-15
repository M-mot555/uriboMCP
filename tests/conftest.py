from __future__ import annotations

import pytest


class _MemoryStore:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    def get(self, key: str) -> str | None:
        return self.values.get(key)

    def set(self, key: str, value: str) -> None:
        self.values[key] = value

    def delete(self, key: str) -> None:
        self.values.pop(key, None)


class _OfflineSyllabusSession:
    """Answers every public-syllabus GET with a 404 so that no test reaches the network."""

    def __init__(self) -> None:
        self.cookies: dict[str, str] = {}
        self.urls: list[str] = []

    def get(self, url: str, **kwargs):
        from types import SimpleNamespace

        self.urls.append(url)
        return SimpleNamespace(status_code=404, content=b"")


@pytest.fixture(autouse=True)
def offline_syllabus_session(monkeypatch) -> _OfflineSyllabusSession:
    """A sync that reads the portfolio would fetch public syllabi: keep it offline and instant."""
    from uribo_mcp import sync

    session = _OfflineSyllabusSession()
    monkeypatch.setattr(sync, "_syllabus_session", lambda: session)
    monkeypatch.setattr(sync, "_syllabus_pause", lambda settings: None)
    return session


@pytest.fixture(autouse=True)
def login_state_store(monkeypatch) -> _MemoryStore:
    """Keep recorded sign-in failures out of the developer's real keyring."""
    from uribo_mcp import auth

    store = _MemoryStore()
    monkeypatch.setattr(auth, "_state_store", lambda: store)
    return store
