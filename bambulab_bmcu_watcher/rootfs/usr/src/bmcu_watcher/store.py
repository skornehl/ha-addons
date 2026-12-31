"""Small persistent key/value store in /data/state.json."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

_LOGGER = logging.getLogger(__name__)

DEFAULT_PATH = Path("/data/state.json")


class Store:
    def __init__(self, path: Path = DEFAULT_PATH) -> None:
        self._path = path
        self._data: dict[str, Any] = {}
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                self._data = loaded
        except FileNotFoundError:
            pass
        except (OSError, json.JSONDecodeError) as err:
            _LOGGER.warning("Ignoring unreadable state file %s: %s", path, err)

    def get(self, key: str, default: Any = None) -> Any:
        return self._data.get(key, default)

    def set(self, key: str, value: Any) -> bool:
        """Keep the value; False when it could not be written to the disk."""
        self._data[key] = value
        tmp = self._path.with_suffix(".tmp")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(self._data, indent=2, sort_keys=True), encoding="utf-8")
            os.replace(tmp, self._path)
        except OSError as err:
            _LOGGER.warning("Cannot save state to %s: %s", self._path, err)
            return False
        return True
