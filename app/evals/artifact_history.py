"""Distinguish unreadable storage from invalid or absent historical evidence."""

import json


class HistoryError(ValueError):
    def __init__(self, code, *, unavailable=False):
        super().__init__(code)
        self.unavailable = unavailable


def read_bytes(path, limit=None):
    try:
        if limit is None:
            return path.read_bytes()
        with path.open("rb") as stream:
            return stream.read(limit + 1)
    except FileNotFoundError:
        raise HistoryError("HISTORY_MISSING") from None
    except OSError:
        raise HistoryError("HISTORY_STORAGE_UNAVAILABLE", unavailable=True) from None


def read_json(raw):
    try:
        return json.loads(raw)
    except (ValueError, UnicodeError):
        raise HistoryError("HISTORY_FORMAT_INVALID") from None
