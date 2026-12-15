"""The user's settings file.

Mistakes in it are errors, not warnings: a misspelt speed limit that is quietly
ignored could saturate somebody's connection for days.
"""

import os
import tomllib
from pathlib import Path

# 0 means no limit. Speeds are in KiB/s, with 1 KiB = 1024 bytes.
DEFAULTS = {
    "max_upload_speed": 0,
    "max_download_speed": 0,
    # whether acknowledging received data counts as upload, and the like
    "rate_limit_ip_overhead": True,
    # upload for all torrents together whose connected peers have nothing we need
    "unhelpful_upload_speed": 0,
}


class SettingsError(ValueError):
    pass


def default_path():
    base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(base) / "torrentweaver" / "settings.toml"


def load(path=None):
    """Read `path`, or the default file if there is one. Returns every setting."""
    explicit = path is not None
    path = Path(path) if explicit else default_path()
    try:
        # (Windows editors like to add a byte order mark)
        found = tomllib.loads(path.read_text("utf-8-sig"))
    except FileNotFoundError:
        if explicit:
            raise SettingsError(f"{path}: no such file") from None
        return dict(DEFAULTS)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise SettingsError(f"{path}: {e}") from None
    for name, value in found.items():
        if name not in DEFAULTS:
            raise SettingsError(f"{path}: unknown setting {name!r}; known are {', '.join(DEFAULTS)}")
        if type(DEFAULTS[name]) is bool:
            if type(value) is not bool:
                raise SettingsError(f"{path}: {name} must be true or false")
        elif type(value) is not int or value < 0:
            raise SettingsError(f"{path}: {name} must be a whole number of KiB/s, or 0 for no limit")
    return {**DEFAULTS, **found}


def rate_limit(speed):
    """A speed in KiB/s as libtorrent wants it: bytes/s in a 32-bit integer."""
    return min(speed * 1024, 2**31 - 1)
