import os
import re
import subprocess
import tempfile
import time
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Iterator, Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field


VOICE_PATTERN = re.compile(r"^(?P<name>.+?)\s{2,}(?P<locale>\S+)\s+#\s(?P<sample>.+)$")


@dataclass
class CacheConfig:
    cache_dir: Path = Path(".cache/audio")
    ttl_seconds: int = 86400
    cleanup_interval_seconds: int = 300
    max_files: int = 0
    max_bytes: int = 0


CACHE_CONFIG = CacheConfig()
LAST_CACHE_CLEANUP_AT = 0.0

app = FastAPI(
    title="macOS Say Server",
    description="Expose the macOS say command over HTTP and return AIFF audio.",
    version="0.1.0",
)


class SynthesizeRequest(BaseModel):
    text: str = Field(..., min_length=1, description="Text that should be spoken")
    voice: Optional[str] = Field(default=None, description="Optional macOS voice name")


def configure_cache(
    *,
    cache_dir: Path = Path(".cache/audio"),
    ttl_seconds: int = 86400,
    cleanup_interval_seconds: int = 300,
    max_files: int = 0,
    max_bytes: int = 0,
) -> None:
    global CACHE_CONFIG

    CACHE_CONFIG = CacheConfig(
        cache_dir=cache_dir,
        ttl_seconds=max(0, ttl_seconds),
        cleanup_interval_seconds=max(0, cleanup_interval_seconds),
        max_files=max(0, max_files),
        max_bytes=max(0, max_bytes),
    )


def _run_command(command: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(command, capture_output=True, text=True, check=True)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=500, detail="macOS say command is not available") from exc
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.strip() or exc.stdout.strip() or "macOS say command failed"
        raise HTTPException(status_code=400, detail=detail) from exc


def _iter_audio_chunks(output_path: Path) -> Iterator[bytes]:
    with output_path.open("rb") as audio_file:
        while True:
            chunk = audio_file.read(64 * 1024)
            if not chunk:
                break
            yield chunk


def _cache_key(text: str, voice: Optional[str]) -> str:
    digest = sha256()
    digest.update((voice or "default").encode("utf-8"))
    digest.update(b"\0")
    digest.update(text.encode("utf-8"))
    return digest.hexdigest()


def _cache_path(text: str, voice: Optional[str]) -> Path:
    return CACHE_CONFIG.cache_dir / f"{_cache_key(text, voice)}.aiff"


def _is_cache_expired(path: Path, now: float) -> bool:
    if CACHE_CONFIG.ttl_seconds == 0:
        return True
    try:
        return now - path.stat().st_mtime >= CACHE_CONFIG.ttl_seconds
    except FileNotFoundError:
        return True


def _touch_cache(path: Path, now: float) -> None:
    os.utime(path, (now, now))


def _cleanup_expired_cache(now: float) -> None:
    global LAST_CACHE_CLEANUP_AT

    if CACHE_CONFIG.ttl_seconds == 0:
        return
    if now - LAST_CACHE_CLEANUP_AT < CACHE_CONFIG.cleanup_interval_seconds:
        return

    LAST_CACHE_CLEANUP_AT = now
    if not CACHE_CONFIG.cache_dir.exists():
        return

    for cached_file in CACHE_CONFIG.cache_dir.glob("*.aiff"):
        if _is_cache_expired(cached_file, now):
            cached_file.unlink(missing_ok=True)


def _prune_cache_limits(protected_path: Optional[Path] = None) -> None:
    if CACHE_CONFIG.max_files == 0 and CACHE_CONFIG.max_bytes == 0:
        return
    if not CACHE_CONFIG.cache_dir.exists():
        return

    cache_entries: list[tuple[Path, float, int]] = []
    total_bytes = 0
    for cached_file in CACHE_CONFIG.cache_dir.glob("*.aiff"):
        try:
            stat_result = cached_file.stat()
        except FileNotFoundError:
            continue
        file_size = stat_result.st_size
        total_bytes += file_size
        cache_entries.append((cached_file, stat_result.st_mtime, file_size))

    cache_entries.sort(key=lambda entry: entry[1])
    current_files = len(cache_entries)

    for cached_file, _mtime, file_size in cache_entries:
        if protected_path is not None and cached_file == protected_path:
            continue

        files_over_limit = CACHE_CONFIG.max_files > 0 and current_files > CACHE_CONFIG.max_files
        bytes_over_limit = CACHE_CONFIG.max_bytes > 0 and total_bytes > CACHE_CONFIG.max_bytes
        if not files_over_limit and not bytes_over_limit:
            break

        cached_file.unlink(missing_ok=True)
        current_files -= 1
        total_bytes -= file_size


def _cache_entries() -> list[tuple[Path, os.stat_result]]:
    if not CACHE_CONFIG.cache_dir.exists():
        return []

    entries: list[tuple[Path, os.stat_result]] = []
    for cached_file in CACHE_CONFIG.cache_dir.glob("*.aiff"):
        try:
            entries.append((cached_file, cached_file.stat()))
        except FileNotFoundError:
            continue
    return entries


def _cache_stats() -> dict[str, object]:
    now = time.time()
    entries = _cache_entries()
    expired_files = 0
    total_bytes = 0
    oldest_mtime: Optional[float] = None
    newest_mtime: Optional[float] = None

    for cached_file, stat_result in entries:
        total_bytes += stat_result.st_size
        file_mtime = stat_result.st_mtime
        if oldest_mtime is None or file_mtime < oldest_mtime:
            oldest_mtime = file_mtime
        if newest_mtime is None or file_mtime > newest_mtime:
            newest_mtime = file_mtime
        if _is_cache_expired(cached_file, now):
            expired_files += 1

    return {
        "cache_dir": str(CACHE_CONFIG.cache_dir),
        "cache_dir_exists": CACHE_CONFIG.cache_dir.exists(),
        "total_files": len(entries),
        "expired_files": expired_files,
        "total_bytes": total_bytes,
        "ttl_seconds": CACHE_CONFIG.ttl_seconds,
        "cleanup_interval_seconds": CACHE_CONFIG.cleanup_interval_seconds,
        "max_files": CACHE_CONFIG.max_files,
        "max_bytes": CACHE_CONFIG.max_bytes,
        "oldest_mtime": oldest_mtime,
        "newest_mtime": newest_mtime,
        "last_cleanup_at": LAST_CACHE_CLEANUP_AT or None,
    }


def _audio_response(output_path: Path, voice: Optional[str], cache_status: str) -> StreamingResponse:
    filename_voice = (voice or "default").replace(" ", "-")
    headers = {
        "Content-Disposition": f'inline; filename="speech-{filename_voice}.aiff"',
        "X-Cache": cache_status,
    }
    return StreamingResponse(
        _iter_audio_chunks(output_path),
        media_type="audio/aiff",
        headers=headers,
    )


def _synthesize_audio(text: str, voice: Optional[str]) -> StreamingResponse:
    normalized_text = text.strip()
    if not normalized_text:
        raise HTTPException(status_code=400, detail="text must not be empty")

    now = time.time()
    CACHE_CONFIG.cache_dir.mkdir(parents=True, exist_ok=True)
    _cleanup_expired_cache(now)

    cached_path = _cache_path(normalized_text, voice)
    if cached_path.exists() and not _is_cache_expired(cached_path, now):
        _touch_cache(cached_path, now)
        _prune_cache_limits(protected_path=cached_path)
        return _audio_response(cached_path, voice, cache_status="HIT")

    cached_path.unlink(missing_ok=True)

    with tempfile.NamedTemporaryFile(dir=CACHE_CONFIG.cache_dir, suffix=".aiff", delete=False) as temporary_file:
        output_path = Path(temporary_file.name)

    command = ["say", "-o", str(output_path)]
    if voice:
        command.extend(["-v", voice])
    command.append(normalized_text)

    try:
        _run_command(command)
    except HTTPException:
        output_path.unlink(missing_ok=True)
        raise

    os.replace(output_path, cached_path)
    _touch_cache(cached_path, now)
    _prune_cache_limits(protected_path=cached_path)
    return _audio_response(cached_path, voice, cache_status="MISS")


@app.get("/health")
def healthcheck() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/voices")
def list_voices() -> list[dict[str, str]]:
    result = _run_command(["say", "-v", "?"])
    voices: list[dict[str, str]] = []
    for line in result.stdout.splitlines():
        match = VOICE_PATTERN.match(line.rstrip())
        if not match:
            continue
        voices.append(match.groupdict())
    return voices


@app.get("/cache/stats")
def cache_stats() -> dict[str, object]:
    return _cache_stats()


@app.get("/speak")
def speak(text: str = Query(..., min_length=1), voice: Optional[str] = None) -> StreamingResponse:
    return _synthesize_audio(text=text, voice=voice)


@app.post("/speak")
def speak_from_json(request: SynthesizeRequest) -> StreamingResponse:
    return _synthesize_audio(text=request.text, voice=request.voice)
