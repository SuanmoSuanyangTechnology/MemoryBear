from src.infrastructure.redis import RedisManager

_CURSOR = "ai_personality:scan_cursor:v1"


class PersonalityScanCursor:
    def __init__(self, backend: RedisManager) -> None:
        self._backend = backend

    def read(self) -> str | None:
        return self._backend.client().get(_CURSOR)

    def save(self, after_id: str | None) -> None:
        if after_id is None:
            self._backend.client().delete(_CURSOR)
        else:
            self._backend.client().set(_CURSOR, after_id)
