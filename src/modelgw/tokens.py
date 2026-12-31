"""How long a request is, in the model's own tokens (MGW-026).

The encodings are files that ``modelgw tokenizers`` fetches when an image is built; the service
never downloads anything. Without a file the length in bytes is used. A token is at least one byte,
so that is never too low, only too high: a long request may then be refused that would have fitted.
"""

from __future__ import annotations

import hashlib
import logging
import os
from collections.abc import Callable, Mapping
from pathlib import Path

log = logging.getLogger(__name__)

FILES: Mapping[str, str] = {
    "o200k_base": "https://openaipublic.blob.core.windows.net/encodings/o200k_base.tiktoken",
    "cl100k_base": "https://openaipublic.blob.core.windows.net/encodings/cl100k_base.tiktoken",
}
Count = Callable[[str], int]
PER_MESSAGE = 8
"""More than the providers' own marks around a message."""


def in_bytes(text: str) -> int:
    return len(text.encode("utf-8", "surrogatepass"))


def _file(folder: Path, name: str) -> Path:
    """Where ``tiktoken`` looks for it in its cache folder."""
    return folder / hashlib.sha1(FILES[name].encode(), usedforsecurity=False).hexdigest()


def load(folder: Path | None) -> dict[str, Count]:
    """A counter for each encoding whose file is there. ``tiktoken`` checks the file's digest."""
    out: dict[str, Count] = {}
    for name in FILES:
        if folder is None or not _file(folder, name).is_file():
            log.warning("no file for the encoding %s: its requests are counted in bytes", name)
            continue
        out[name] = _counter(folder, name)
    return out


def _counter(folder: Path, name: str) -> Count:
    import tiktoken

    os.environ["TIKTOKEN_CACHE_DIR"] = str(folder)
    encoding = tiktoken.get_encoding(name)
    # Text that looks like a control token is text.
    return lambda text: len(encoding.encode_ordinary(text))


def fetch(folder: Path) -> list[str]:
    """For the build of an image. Needs the internet."""
    folder.mkdir(parents=True, exist_ok=True)
    for name in FILES:
        _counter(folder, name)
    return sorted(FILES)
