#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""Tag JPEG photos with GPS coordinates taken from a GPX track.

The script, exiftool.exe, and exactly one GPX file live in the same folder:

    GPS_Tagger/
        tag_gps.py
        exiftool.exe
        track.gpx
        INPUT/          JPEG photos waiting to be tagged
        GPS_TAGGED/     photos moved here after GPS is written
        log.txt         created on each run

Only JPEG files directly inside INPUT are processed. A successfully tagged
photo is moved, never copied, into GPS_TAGGED. Photos that already contain
GPS are left in INPUT unless you confirm the replacement.

Pixel data is never decoded and never recompressed. ExifTool rewrites only
the metadata segments of each JPEG.

Run from any working directory:

    python tag_gps.py

Python 3.11 or newer is required. Install the only third-party dependency
with:

    pip install gpxpy
"""

from __future__ import annotations

import bisect
import json
import math
import queue
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    import gpxpy
except ImportError:
    print(
        "Missing required package: gpxpy\nInstall it with: pip install gpxpy",
        file=sys.stderr,
    )
    raise SystemExit(1)


# ---------------------------------------------------------------------------
# User configuration
# ---------------------------------------------------------------------------
#
# DateTimeOriginal is the camera clock. It is treated as a local timestamp
# with no timezone of its own. GPX timestamps are UTC.
#
# The instant used for matching is:
#
#     match_time = DateTimeOriginal + TIME_OFFSET
#
# Change only TIME_OFFSET when the camera clock does not already agree with
# UTC. The sign is "how much must be added to the camera clock to reach UTC".
#
#     Camera already set to UTC:              timedelta(hours=0)
#     Camera set one hour ahead of UTC:       timedelta(hours=-1)
#     Camera set five hours behind UTC:       timedelta(hours=5)
#     Camera clock running 30 seconds fast:   timedelta(seconds=-30)

TIME_OFFSET = timedelta(hours=0)

# A photo is skipped when its nearest GPX fix is farther away than this.
MATCH_WINDOW = timedelta(minutes=5)

# Width of the console bar. 22 cells makes 260/400 render as 14 filled cells,
# which is the 65% example layout.
BAR_WIDTH = 22

# ExifTool rewrites a JPEG by streaming it through a temporary file. Large
# images still need a bounded wait so a hung process cannot stall the batch.
COMMAND_TIMEOUT_SECONDS = 120.0
VERSION_TIMEOUT_SECONDS = 30.0

JPEG_SUFFIXES = {".jpg", ".jpeg"}
SEPARATOR = "================================="


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class FatalError(Exception):
    """A problem that prevents the batch from continuing."""


class ExifToolCommError(Exception):
    """The persistent ExifTool process stopped speaking the stay-open protocol."""


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TrackPoint:
    """One timestamped position taken from the GPX file."""

    captured_at: datetime
    latitude: float
    longitude: float
    altitude: float | None


@dataclass(frozen=True)
class TrackIndex:
    """GPX fixes sorted by time so each photo can be matched with a binary search."""

    points: list[TrackPoint]

    def nearest(self, moment: datetime) -> TrackPoint | None:
        """Return the closest fix, or None when nothing falls inside MATCH_WINDOW.

        The two fixes that bracket the photo are compared. No position is
        interpolated between them. An equal time gap keeps the earlier fix.
        """

        if not self.points:
            return None

        index = bisect.bisect_left(
            self.points,
            moment,
            key=lambda point: point.captured_at,
        )
        candidates: list[TrackPoint] = []
        if index < len(self.points):
            candidates.append(self.points[index])
        if index > 0:
            candidates.append(self.points[index - 1])

        best = candidates[0]
        best_gap = abs(best.captured_at - moment)
        for candidate in candidates[1:]:
            gap = abs(candidate.captured_at - moment)
            if gap < best_gap:
                best = candidate
                best_gap = gap
            elif gap == best_gap and candidate.captured_at < best.captured_at:
                best = candidate
                best_gap = gap

        if best_gap > MATCH_WINDOW:
            return None
        return best


@dataclass(frozen=True)
class Workspace:
    """Absolute locations of the tools and folders used by one run."""

    root: Path
    exiftool: Path
    gpx_file: Path
    input_dir: Path
    output_dir: Path


@dataclass
class Summary:
    """Counters printed after the batch and stored at the end of log.txt."""

    total: int = 0
    added: int = 0
    replaced: int = 0
    skipped: int = 0
    no_match: int = 0
    errors: int = 0


# ---------------------------------------------------------------------------
# Console
# ---------------------------------------------------------------------------


def enable_windows_virtual_terminal() -> bool:
    """Turn on ANSI cursor control in the classic Windows console.

    Windows Terminal already accepts these sequences. cmd.exe on Windows 10
    and 11 accepts them only after ENABLE_VIRTUAL_TERMINAL_PROCESSING is set.
    Failure is not fatal: the progress display then prints a fresh block per
    file instead of redrawing one block.
    """

    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        standard_output = kernel32.GetStdHandle(-11)
        if standard_output in (0, -1):
            return False
        mode = ctypes.c_ulong()
        if kernel32.GetConsoleMode(standard_output, ctypes.byref(mode)) == 0:
            return False
        enabled = mode.value | 0x0004
        if kernel32.SetConsoleMode(standard_output, enabled) == 0:
            return False
        return True
    except Exception:
        return False


def configure_console() -> bool:
    """Prepare UTF-8 output and report whether an in-place progress bar is safe."""

    virtual_terminal = True
    if sys.platform == "win32":
        virtual_terminal = enable_windows_virtual_terminal()

    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            pass

    return bool(getattr(sys.stdout, "isatty", lambda: False)()) and virtual_terminal


def bar_glyphs() -> tuple[str, str]:
    """Pick the progress glyphs the active console encoding can actually draw."""

    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    try:
        "█".encode(encoding)
    except (UnicodeEncodeError, LookupError):
        return "#", "-"
    return "█", "-"


class ProgressDisplay:
    """Redraw one multi-line status block without scrolling on every file.

    The visible layout is:

        [██████████████--------] 65% (260/400)

        Current file:

        IMG_2548.JPG
    """

    def __init__(self, total: int, use_ansi: bool) -> None:
        self.total = total
        self._use_ansi = use_ansi
        self._anchored = False
        self._filled, self._empty = bar_glyphs()

    def update(self, current: int, filename: str) -> None:
        """Show file number ``current`` (1-based) as the file now being processed."""

        lines = self._compose(current, filename)
        try:
            self._emit(lines)
        except UnicodeEncodeError:
            self._filled = "#"
            self._empty = "-"
            self._emit(self._compose(current, filename))

    def suspend(self) -> None:
        """Keep the current block on screen and allow normal output underneath it.

        The next update prints a new block instead of moving the cursor back
        into a question the operator still needs to read.
        """

        self._anchored = False

    def _compose(self, current: int, filename: str) -> list[str]:
        total = self.total if self.total else 1
        percent = min(100, current * 100 // total)
        filled = min(BAR_WIDTH, current * BAR_WIDTH // total)
        bar = self._filled * filled + self._empty * (BAR_WIDTH - filled)
        header = f"[{bar}] {percent}% ({current}/{self.total})"
        return [
            self._clip(header),
            "",
            "Current file:",
            "",
            self._clip(filename),
        ]

    def _clip(self, text: str) -> str:
        width = shutil.get_terminal_size(fallback=(80, 24)).columns
        limit = max(1, width - 1)
        if len(text) <= limit:
            return text
        if limit == 1:
            return text[:1]
        return text[: limit - 1] + "~"

    def _emit(self, lines: list[str]) -> None:
        if self._use_ansi and self._anchored:
            sys.stdout.write(f"\033[{len(lines)}A")
        for line in lines:
            if self._use_ansi:
                sys.stdout.write("\033[2K")
            sys.stdout.write(line + "\n")
        sys.stdout.flush()
        self._anchored = self._use_ansi


# ---------------------------------------------------------------------------
# Time
# ---------------------------------------------------------------------------


def format_offset(offset: timedelta) -> str:
    """Format a timedelta as a signed clock offset for the startup banner."""

    total = offset.total_seconds()
    if not math.isfinite(total):
        raise FatalError("TIME_OFFSET is not a finite duration.")
    sign = "+" if total >= 0 else "-"
    whole = int(round(abs(total)))
    hours, remainder = divmod(whole, 3600)
    minutes, seconds = divmod(remainder, 60)
    if seconds:
        return f"{sign}{hours:02d}:{minutes:02d}:{seconds:02d}"
    return f"{sign}{hours:02d}:{minutes:02d}"


def ensure_utc(moment: datetime) -> datetime:
    """Normalise a GPX timestamp to aware UTC. Naive values are already UTC."""

    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def parse_camera_time(raw_value: object, subseconds: object) -> datetime:
    """Parse ExifTool's DateTimeOriginal plus an optional SubSecTimeOriginal.

    The returned value stays naive on purpose. TIME_OFFSET, not the host
    timezone, is the only conversion applied before matching.
    """

    if not isinstance(raw_value, str) or not raw_value.strip():
        raise ValueError("Missing DateTimeOriginal")

    text = raw_value.strip()
    fraction = ""
    if "." in text:
        text, fraction = text.split(".", 1)

    parsed: datetime | None = None
    for pattern in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            parsed = datetime.strptime(text, pattern)
            break
        except ValueError:
            continue
    if parsed is None:
        raise ValueError(f"Unrecognised DateTimeOriginal: {raw_value}")

    digits = fraction.strip()
    if not digits and subseconds is not None and str(subseconds).strip():
        digits = str(subseconds).strip()
    if digits:
        if not digits.isdigit():
            raise ValueError(f"Unrecognised subseconds: {digits}")
        parsed = parsed.replace(microsecond=int(digits[:6].ljust(6, "0")))
    return parsed


def match_instant(camera_time: datetime) -> datetime:
    """Apply TIME_OFFSET and label the result as UTC for GPX comparison."""

    return (camera_time + TIME_OFFSET).replace(tzinfo=timezone.utc)


def format_gps_time(moment: datetime) -> str:
    """Format a UTC instant the way ExifTool expects GPSTimeStamp."""

    utc_time = moment.astimezone(timezone.utc)
    if utc_time.microsecond:
        fraction = f"{utc_time.microsecond:06d}".rstrip("0")
        return f"{utc_time.strftime('%H:%M:%S')}.{fraction}"
    return utc_time.strftime("%H:%M:%S")


# ---------------------------------------------------------------------------
# GPX
# ---------------------------------------------------------------------------


def is_valid_coordinate(latitude: float, longitude: float) -> bool:
    """Reject NaN, infinity, and values outside the WGS-84 ranges."""

    if not math.isfinite(latitude) or not math.isfinite(longitude):
        return False
    if latitude < -90.0 or latitude > 90.0:
        return False
    if longitude < -180.0 or longitude > 180.0:
        return False
    return True


def clean_altitude(value: object) -> float | None:
    """Return a finite elevation in metres, or None when the fix has none."""

    if value is None or isinstance(value, bool):
        return None
    try:
        altitude = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(altitude):
        return None
    return altitude


def read_gpx_text(path: Path) -> str:
    """Read a GPX file, accepting a UTF-8 BOM and falling back to Latin-1."""

    try:
        data = path.read_bytes()
    except OSError as exc:
        raise FatalError(f"Unable to read GPX file: {exc}") from exc

    for encoding in ("utf-8-sig", "utf-8"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")


def _collect_gpx_points(document: object) -> list[TrackPoint]:
    """Collect timestamped fixes from tracks, routes, and waypoints.

    Many devices export the same recording as a route or as lone waypoints.
    Every element with a timestamp and a valid coordinate is eligible. The
    nearest timestamp is used, so extra empty containers do not change the
    result for a normal track file.
    """

    collected: list[TrackPoint] = []
    sources: list[object] = []

    for track in getattr(document, "tracks", []):
        for segment in getattr(track, "segments", []):
            sources.extend(getattr(segment, "points", []))
    for route in getattr(document, "routes", []):
        sources.extend(getattr(route, "points", []))
    sources.extend(getattr(document, "waypoints", []))

    for raw_point in sources:
        moment = getattr(raw_point, "time", None)
        if not isinstance(moment, datetime):
            continue
        try:
            latitude = float(getattr(raw_point, "latitude"))
            longitude = float(getattr(raw_point, "longitude"))
        except (AttributeError, TypeError, ValueError):
            continue
        if not is_valid_coordinate(latitude, longitude):
            continue
        collected.append(
            TrackPoint(
                captured_at=ensure_utc(moment),
                latitude=latitude,
                longitude=longitude,
                altitude=clean_altitude(getattr(raw_point, "elevation", None)),
            )
        )
    return collected


def load_track(path: Path) -> TrackIndex:
    """Parse the GPX file with gpxpy and return a time-sorted index."""

    try:
        document = gpxpy.parse(read_gpx_text(path))
    except FatalError:
        raise
    except Exception as exc:
        raise FatalError(f"Invalid GPX file: {exc}") from exc

    points = _collect_gpx_points(document)
    if not points:
        raise FatalError("GPX file contains no timestamped points.")
    points.sort(key=lambda point: point.captured_at)
    return TrackIndex(points)


# ---------------------------------------------------------------------------
# Persistent ExifTool
# ---------------------------------------------------------------------------


def _read_pipe_to_queue(stream: object, output: queue.Queue[bytes | None]) -> None:
    """Copy one process pipe into a queue, then push None so the reader can stop."""

    try:
        while True:
            line = stream.readline()
            if not line:
                break
            output.put(line)
    except Exception:
        pass
    finally:
        output.put(None)


def _read_pipe_to_deque(
    stream: object,
    output: deque[bytes],
    lock: threading.Lock,
) -> None:
    """Drain stderr so a chatty ExifTool cannot fill the OS pipe and deadlock."""

    try:
        while True:
            line = stream.readline()
            if not line:
                break
            with lock:
                output.append(line)
    except Exception:
        return


class ExifToolSession:
    """One long-lived exiftool.exe process using the official stay-open protocol.

    Commands are written to stdin, one argument per line, and finished with a
    numbered ``-execute`` token. ExifTool then prints the command output and a
    matching ``{readyN}`` line. Numbered sentinels prevent file metadata from
    being mistaken for the end of a response.

    The process is started once and reused for every read and write.
    """

    def __init__(self, executable: Path) -> None:
        self.executable = executable
        self._proc: subprocess.Popen[bytes] | None = None
        self._queue: queue.Queue[bytes | None] = queue.Queue()
        self._stderr: deque[bytes] = deque(maxlen=200)
        self._stderr_lock = threading.Lock()
        self._stdout_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._broken = True
        self._counter = 0

    def __enter__(self) -> ExifToolSession:
        self.start()
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()

    def alive(self) -> bool:
        process = self._proc
        return process is not None and process.poll() is None and not self._broken

    def start(self) -> None:
        """Launch exiftool.exe and confirm that the stay-open pipe answers."""

        self.close()
        if not self.executable.is_file():
            raise FatalError(f"Missing exiftool.exe: {self.executable}")
        self._launch()
        try:
            version = self.execute(["-ver"], timeout=VERSION_TIMEOUT_SECONDS)
        except ExifToolCommError as exc:
            raise FatalError(f"ExifTool did not respond: {exc}") from exc
        if not version.strip():
            self.close()
            raise FatalError("ExifTool returned an empty version response.")

    def close(self) -> None:
        """Ask ExifTool to exit, kill it if it does not, and detach the pipes."""

        process = self._proc
        stdout_thread = self._stdout_thread
        stderr_thread = self._stderr_thread
        self._broken = True
        self._proc = None
        self._stdout_thread = None
        self._stderr_thread = None
        if process is not None:
            _stop_process(process)
        if stderr_thread is not None and stderr_thread.is_alive():
            stderr_thread.join(timeout=1.0)
        if stdout_thread is not None and stdout_thread.is_alive():
            stdout_thread.join(timeout=1.0)

    def run(self, arguments: list[str], timeout: float = COMMAND_TIMEOUT_SECONDS) -> str:
        """Send one command, restarting ExifTool once if the pipe breaks."""

        if not self.alive():
            self.start()
        try:
            return self.execute(arguments, timeout=timeout)
        except ExifToolCommError:
            self.start()
            return self.execute(arguments, timeout=timeout)

    def execute(self, arguments: list[str], timeout: float) -> str:
        """Send arguments and return the text that arrived before ``{readyN}``."""

        for argument in arguments:
            if "\n" in argument or "\r" in argument:
                raise ValueError("ExifTool argument contains a newline")

        process = self._proc
        if (
            process is None
            or process.poll() is not None
            or process.stdin is None
            or self._broken
        ):
            self._fail("ExifTool is not running")

        self._counter += 1
        token = self._counter
        sentinel = f"{{ready{token}}}".encode("ascii")
        payload = ("\n".join(arguments + [f"-execute{token}"]) + "\n").encode("utf-8")

        try:
            assert process is not None and process.stdin is not None
            process.stdin.write(payload)
            process.stdin.flush()
        except (OSError, ValueError) as exc:
            self._fail(f"Unable to send a command to ExifTool: {exc}")

        chunks: list[bytes] = []
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._fail("Timed out waiting for ExifTool")
            try:
                line = self._queue.get(timeout=remaining)
            except queue.Empty:
                self._fail("Timed out waiting for ExifTool")
            if line is None:
                self._fail("ExifTool exited unexpectedly")
            if line.strip() == sentinel:
                break
            chunks.append(line)
        return b"".join(chunks).decode("utf-8", errors="replace")

    def read_metadata(self, image: Path) -> dict[str, object]:
        """Read the tags needed for matching and for the replacement prompt.

        ``-n`` asks for machine-readable values. Composite GPS coordinates are
        then signed decimal degrees (south and west are negative). ``-j``
        selects JSON. Neither option rewrites the file.
        """

        raw = self.run(
            [
                "-j",
                "-n",
                "-DateTimeOriginal",
                "-SubSecTimeOriginal",
                "-GPSLatitude",
                "-GPSLatitudeRef",
                "-GPSLongitude",
                "-GPSLongitudeRef",
                exif_path(image),
            ]
        )
        return metadata_record(raw)

    def write_gps(self, image: Path, point: TrackPoint) -> None:
        """Write one GPS fix into the JPEG metadata, preserving image pixels."""

        self._assert_write_succeeded(self.run(gps_write_arguments(image, point)))

    def _launch(self) -> None:
        command = [
            str(self.executable),
            "-stay_open",
            "True",
            "-@",
            "-",
            "-common_args",
            "-charset",
            "filename=UTF8",
        ]
        launch_options: dict[str, object] = {}
        if sys.platform == "win32":
            # exiftool.exe is a packed Perl program. Without this flag it
            # flashes a second console window for every launch.
            launch_options["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        try:
            process = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
                **launch_options,
            )
        except OSError as exc:
            raise FatalError(f"Unable to start exiftool.exe: {exc}") from exc

        output: queue.Queue[bytes | None] = queue.Queue()
        errors: deque[bytes] = deque(maxlen=200)
        self._proc = process
        self._queue = output
        self._stderr = errors
        self._broken = False

        if process.stdout is None or process.stderr is None:
            self.close()
            raise FatalError("Unable to attach pipes to exiftool.exe.")

        self._stdout_thread = threading.Thread(
            target=_read_pipe_to_queue,
            args=(process.stdout, output),
            name="exiftool-stdout",
            daemon=True,
        )
        self._stderr_thread = threading.Thread(
            target=_read_pipe_to_deque,
            args=(process.stderr, errors, self._stderr_lock),
            name="exiftool-stderr",
            daemon=True,
        )
        self._stdout_thread.start()
        self._stderr_thread.start()

    def _stderr_text(self) -> str:
        with self._stderr_lock:
            data = b"".join(self._stderr)
        return data.decode("utf-8", errors="replace").strip()

    def _fail(self, message: str) -> None:
        self.close()
        extra = self._stderr_text()
        if extra:
            raise ExifToolCommError(f"{message}: {extra}")
        raise ExifToolCommError(message)

    @staticmethod
    def _assert_write_succeeded(response: str) -> None:
        lines = [line.strip() for line in response.splitlines() if line.strip()]
        errors = [line for line in lines if line.lower().startswith("error")]
        if errors:
            raise RuntimeError("\n".join(errors))
        for line in lines:
            lowered = line.lower()
            if "image files updated" not in lowered and "image files unchanged" not in lowered:
                continue
            tokens = lowered.split()
            if tokens and tokens[0].isdigit() and int(tokens[0]) > 0:
                return
        detail = "\n".join(lines) if lines else "Empty response from ExifTool"
        raise RuntimeError(detail)


def _stop_process(process: subprocess.Popen[bytes]) -> None:
    """Send the documented stay-open shutdown, then kill a process that ignores it."""

    if process.poll() is None and process.stdin is not None:
        try:
            process.stdin.write(b"-stay_open\nFalse\n")
            process.stdin.flush()
        except (OSError, ValueError):
            pass
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
    for stream in (process.stdin, process.stdout, process.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Metadata and GPS writing
# ---------------------------------------------------------------------------


def exif_path(path: Path) -> str:
    """Return a path that is safe to place on one ExifTool argument line.

    The stay-open protocol treats a trailing backslash as a line continuation
    and treats each line as a separate argument. Forward slashes avoid that
    hazard, and ExifTool accepts them on Windows.
    """

    text = path.resolve().as_posix()
    if "\n" in text or "\r" in text:
        raise ValueError(f"Unsupported filename: {path.name}")
    return text


def extract_json_array(raw: str) -> list[object]:
    """Pull the JSON array out of an ExifTool response that may start with warnings."""

    decoder = json.JSONDecoder()
    for index, character in enumerate(raw):
        if character != "[":
            continue
        try:
            payload, _end = decoder.raw_decode(raw[index:])
        except json.JSONDecodeError:
            continue
        if isinstance(payload, list):
            return payload
    message = raw.strip() or "ExifTool returned no JSON"
    raise ValueError(message)


def metadata_record(raw: str) -> dict[str, object]:
    """Return the first JSON object, or raise the ExifTool error it carried."""

    payload = extract_json_array(raw)
    if not payload:
        raise ValueError("ExifTool returned an empty metadata list")
    item = payload[0]
    if not isinstance(item, dict):
        raise ValueError("ExifTool returned unexpected metadata")
    error = item.get("Error")
    if error and "DateTimeOriginal" not in item and "GPSLatitude" not in item:
        raise ValueError(str(error))
    return item


def optional_float(value: object) -> float | None:
    """Convert a JSON number or numeric string, rejecting booleans and NaN."""

    if value is None or value == "" or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(number):
        return None
    return number


def apply_axis(value: float, reference: object, negative_markers: set[str]) -> float:
    """Honour a hemisphere tag without flipping an already-signed coordinate twice.

    With ``-n``, ExifTool's composite latitude and longitude are signed. Some
    files also carry the N/S or E/W reference beside that signed value. Taking
    the absolute value and then applying the reference produces the same
    coordinate for both storage styles.
    """

    if reference is None or reference == "":
        return value
    text = str(reference).strip().upper()
    if text in negative_markers:
        return -abs(value)
    if text in {"N", "NORTH", "E", "EAST"}:
        return abs(value)
    return value


def existing_coordinates(metadata: dict[str, object]) -> tuple[float, float] | None:
    """Return signed decimal degrees already stored in the photo, if any."""

    has_latitude = _tag_present(metadata, "GPSLatitude")
    has_longitude = _tag_present(metadata, "GPSLongitude")
    if not has_latitude and not has_longitude:
        return None
    if not has_latitude or not has_longitude:
        raise ValueError("Incomplete GPS coordinates in image")

    latitude = optional_float(metadata.get("GPSLatitude"))
    longitude = optional_float(metadata.get("GPSLongitude"))
    if latitude is None or longitude is None:
        raise ValueError("Unexpected GPS coordinate format")

    latitude = apply_axis(latitude, metadata.get("GPSLatitudeRef"), {"S", "SOUTH"})
    longitude = apply_axis(longitude, metadata.get("GPSLongitudeRef"), {"W", "WEST"})
    if not is_valid_coordinate(latitude, longitude):
        raise ValueError("Existing GPS coordinates are outside the valid range")
    return latitude, longitude


def _tag_present(metadata: dict[str, object], key: str) -> bool:
    if key not in metadata:
        return False
    value = metadata[key]
    return value is not None and value != ""


def gps_write_arguments(image: Path, point: TrackPoint) -> list[str]:
    """Build the ExifTool arguments that write one WGS-84 fix.

    Latitude and longitude are written as absolute decimal degrees. The
    hemisphere is stored in the reference tags, which is the form Google
    Photos, Windows Photos, Lightroom, Darktable, and digiKam all read.

    Altitude reference names are used instead of the raw bytes 0 and 1.
    ExifTool's print conversion treats the words "Above Sea Level" and
    "Below Sea Level" as the spec values, whereas a bare 0 is easy to lose.

    ``-overwrite_original`` makes ExifTool replace the file with its temporary
    output and delete that temporary file. No ``_original`` copy is kept.
    The JPEG image stream itself is copied through unchanged; only the
    metadata segments differ, so a small size change is expected.
    """

    if not is_valid_coordinate(point.latitude, point.longitude):
        raise ValueError("Matched GPS coordinates are outside the valid range")

    latitude_ref = "S" if point.latitude < 0 else "N"
    longitude_ref = "W" if point.longitude < 0 else "E"
    arguments = [
        "-overwrite_original",
        "-m",
        f"-GPSLatitude={abs(point.latitude):.8f}",
        f"-GPSLatitudeRef={latitude_ref}",
        f"-GPSLongitude={abs(point.longitude):.8f}",
        f"-GPSLongitudeRef={longitude_ref}",
        "-GPSMapDatum=WGS-84",
        "-GPSVersionID=2 3 0 0",
    ]

    if point.altitude is not None:
        if point.altitude < 0:
            arguments.append(f"-GPSAltitude={abs(point.altitude):.3f}")
            arguments.append("-GPSAltitudeRef=Below Sea Level")
        else:
            arguments.append(f"-GPSAltitude={point.altitude:.3f}")
            arguments.append("-GPSAltitudeRef=Above Sea Level")

    utc_time = point.captured_at.astimezone(timezone.utc)
    arguments.append(f"-GPSDateStamp={utc_time.strftime('%Y:%m:%d')}")
    arguments.append(f"-GPSTimeStamp={format_gps_time(utc_time)}")
    arguments.append(exif_path(image))
    return arguments


def maps_url(latitude: float, longitude: float) -> str:
    """Build the Google Maps link shown before a replacement is confirmed."""

    return f"https://maps.google.com/?q={latitude:.6f},{longitude:.6f}"


def show_comparison(
    filename: str,
    current: tuple[float, float],
    proposed: tuple[float, float],
) -> None:
    """Print the existing fix, the GPX fix, and a map link for each."""

    current_lat, current_lon = current
    new_lat, new_lon = proposed
    print()
    print(filename)
    print()
    print(f"Existing GPS: {current_lat:.6f}, {current_lon:.6f}")
    print("Google Maps URL:")
    print(maps_url(current_lat, current_lon))
    print()
    print(f"New GPS: {new_lat:.6f}, {new_lon:.6f}")
    print("Google Maps URL:")
    print(maps_url(new_lat, new_lon))
    print()
    sys.stdout.flush()


def ask_replace(progress: ProgressDisplay) -> bool:
    """Ask for a single-letter confirmation. Anything else is asked again."""

    progress.suspend()
    while True:
        try:
            answer = input("Replace GPS? (Y/N) ").strip().lower()
        except EOFError as exc:
            raise FatalError("Input closed while asking to replace GPS.") from exc
        if answer == "y":
            return True
        if answer == "n":
            return False
        print("Enter Y or N.")


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------


class RunLogger:
    """Session log beside the script. Each run replaces the previous log."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._handle = path.open("w", encoding="utf-8", errors="replace", newline="\n")
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
        self._handle.write(f"{stamp}\n\n")
        self._handle.flush()

    def record(self, filename: str, status: str) -> None:
        self._write(f"{filename}\n{status}\n\n")

    def record_error(self, filename: str, detail: str) -> None:
        clean = detail.strip() or "Unknown error"
        self._write(f"{filename}\nError:\n{clean}\n\n")

    def record_fatal(self, detail: str) -> None:
        clean = detail.strip() or "Unknown error"
        self._write(f"Error:\n{clean}\n\n")

    def write_summary(self, summary: Summary, heading: str = "Finished") -> None:
        self._write(summary_text(summary, heading) + "\n")

    def close(self) -> None:
        handle = self._handle
        if handle is None or handle.closed:
            return
        try:
            handle.flush()
            handle.close()
        except OSError:
            return

    def _write(self, text: str) -> None:
        try:
            self._handle.write(text)
            self._handle.flush()
        except OSError as exc:
            print(f"Unable to write log.txt: {exc}", file=sys.stderr)


def tidy_error(exc: BaseException) -> str:
    """Turn an exception into the multi-line message stored under Error:."""

    text = str(exc).strip() or exc.__class__.__name__
    lines = [line.rstrip() for line in text.splitlines() if line.strip()]
    return "\n".join(lines) if lines else exc.__class__.__name__


# ---------------------------------------------------------------------------
# Workspace and per-image flow
# ---------------------------------------------------------------------------


def prepare_workspace(root: Path) -> Workspace:
    """Check the folder layout described at the top of this file.

    GPS_TAGGED is created when it is missing. A missing INPUT folder, a
    missing exiftool.exe, or any GPX count other than one stops the run.
    """

    exiftool = root / "exiftool.exe"
    if not exiftool.is_file():
        raise FatalError("Missing exiftool.exe beside the script.")

    gpx_files = [
        path
        for path in root.iterdir()
        if path.is_file() and path.suffix.lower() == ".gpx"
    ]
    gpx_files.sort(key=lambda path: path.name.casefold())
    if not gpx_files:
        raise FatalError("No GPX file found beside the script.")
    if len(gpx_files) > 1:
        names = ", ".join(path.name for path in gpx_files)
        raise FatalError(
            f"More than one GPX file found: {names}. Leave exactly one GPX file beside the script."
        )

    input_dir = root / "INPUT"
    if not input_dir.exists():
        raise FatalError("Missing INPUT folder.")
    if not input_dir.is_dir():
        raise FatalError("INPUT exists but is not a folder.")

    output_dir = root / "GPS_TAGGED"
    if output_dir.exists() and not output_dir.is_dir():
        raise FatalError("GPS_TAGGED exists but is not a folder.")
    try:
        output_dir.mkdir(exist_ok=True)
    except OSError as exc:
        raise FatalError(f"Unable to create GPS_TAGGED folder: {exc}") from exc

    return Workspace(
        root=root,
        exiftool=exiftool,
        gpx_file=gpx_files[0],
        input_dir=input_dir,
        output_dir=output_dir,
    )


def collect_images(folder: Path) -> list[Path]:
    """List JPEG files directly inside INPUT, in case-insensitive alphabetical order."""

    try:
        images = [
            path
            for path in folder.iterdir()
            if path.is_file() and path.suffix.lower() in JPEG_SUFFIXES
        ]
    except OSError as exc:
        raise FatalError(f"Unable to read INPUT: {exc}") from exc
    images.sort(key=lambda path: path.name.casefold())
    return images


def move_to_tagged(source: Path, output_dir: Path) -> None:
    """Rename a tagged photo into GPS_TAGGED. This is a move, not a copy."""

    destination = output_dir / source.name
    if destination.exists():
        raise FileExistsError(f"GPS_TAGGED already contains {source.name}")
    try:
        source.replace(destination)
    except OSError as exc:
        raise OSError(f"Unable to move {source.name} into GPS_TAGGED: {exc}") from exc


def tag_one(
    image: Path,
    track: TrackIndex,
    session: ExifToolSession,
    output_dir: Path,
    progress: ProgressDisplay,
    logger: RunLogger,
    summary: Summary,
) -> None:
    """Match one photo, write GPS when appropriate, and record the outcome.

    Added and Replaced are counted only after the metadata write and the move
    both succeed. A failure leaves the earlier counters untouched and records
    an error instead, so the summary cannot claim a photo was tagged when it
    is still sitting in INPUT.
    """

    try:
        metadata = session.read_metadata(image)
        camera_time = parse_camera_time(
            metadata.get("DateTimeOriginal"),
            metadata.get("SubSecTimeOriginal"),
        )
        point = track.nearest(match_instant(camera_time))
        if point is None:
            summary.no_match += 1
            logger.record(image.name, "No matching GPX point")
            return

        current = existing_coordinates(metadata)
        if current is not None:
            progress.suspend()
            show_comparison(image.name, current, (point.latitude, point.longitude))
            if not ask_replace(progress):
                summary.skipped += 1
                logger.record(image.name, "Skipped (User)")
                return
            outcome = "Replaced"
        else:
            outcome = "Added"

        destination = output_dir / image.name
        if destination.exists():
            raise FileExistsError(f"GPS_TAGGED already contains {image.name}")

        session.write_gps(image, point)
        try:
            move_to_tagged(image, output_dir)
        except OSError as exc:
            raise OSError(
                f"GPS tags were written but the file could not be moved: {exc}"
            ) from exc

        if outcome == "Added":
            summary.added += 1
        else:
            summary.replaced += 1
        logger.record(image.name, outcome)
    except FatalError:
        raise
    except Exception as exc:
        summary.errors += 1
        logger.record_error(image.name, tidy_error(exc))


def tag_all(
    images: list[Path],
    track: TrackIndex,
    session: ExifToolSession,
    output_dir: Path,
    progress: ProgressDisplay,
    logger: RunLogger,
    summary: Summary,
) -> None:
    """Process the already-sorted image list from first to last."""

    for index, image in enumerate(images, start=1):
        progress.update(index, image.name)
        try:
            tag_one(image, track, session, output_dir, progress, logger, summary)
        except FatalError as exc:
            summary.errors += 1
            logger.record_error(image.name, tidy_error(exc))
            raise


def summary_text(summary: Summary, heading: str = "Finished") -> str:
    """The closing report, shared by the console and log.txt."""

    return "\n".join(
        [
            SEPARATOR,
            "",
            heading,
            "",
            SEPARATOR,
            "",
            f"Total Photos : {summary.total}",
            "",
            f"GPS Added : {summary.added}",
            "",
            f"GPS Replaced : {summary.replaced}",
            "",
            f"Skipped : {summary.skipped}",
            "",
            f"No Match : {summary.no_match}",
            "",
            f"Errors : {summary.errors}",
        ]
    )


def print_summary(summary: Summary, heading: str = "Finished") -> None:
    print(summary_text(summary, heading))
    sys.stdout.flush()


def print_banner(workspace: Workspace, track: TrackIndex, images: list[Path]) -> None:
    print(f"GPX: {workspace.gpx_file.name}")
    print(f"Track points: {len(track.points)}")
    print(f"Photos: {len(images)}")
    print(f"Time offset: {format_offset(TIME_OFFSET)}")
    print()
    sys.stdout.flush()


def main() -> int:
    """Validate the folder, tag every JPEG, and always release ExifTool."""

    if sys.version_info < (3, 11):
        print("Python 3.11 or newer is required.", file=sys.stderr)
        return 1
    if not isinstance(TIME_OFFSET, timedelta):
        print("TIME_OFFSET must be a timedelta.", file=sys.stderr)
        return 1

    use_ansi = configure_console()
    root = Path(__file__).resolve().parent

    try:
        logger = RunLogger(root / "log.txt")
    except OSError as exc:
        print(f"Unable to create log.txt: {exc}", file=sys.stderr)
        return 1

    summary = Summary()
    progress: ProgressDisplay | None = None
    interrupted = False
    exit_code = 0
    tagging_started = False

    try:
        workspace = prepare_workspace(root)
        track = load_track(workspace.gpx_file)
        images = collect_images(workspace.input_dir)
        summary.total = len(images)
        print_banner(workspace, track, images)
        tagging_started = True
        if not images:
            print("No JPEG images found in INPUT.")
        else:
            progress = ProgressDisplay(summary.total, use_ansi)
            with ExifToolSession(workspace.exiftool) as session:
                tag_all(
                    images,
                    track,
                    session,
                    workspace.output_dir,
                    progress,
                    logger,
                    summary,
                )
    except FatalError as exc:
        exit_code = 1
        print(str(exc), file=sys.stderr)
        logger.record_fatal(str(exc))
    except KeyboardInterrupt:
        interrupted = True
        exit_code = 130
    finally:
        if progress is not None:
            progress.suspend()
        if tagging_started:
            heading = "Interrupted" if interrupted else "Finished"
            print()
            print_summary(summary, heading)
            logger.write_summary(summary, heading)
            print()
            print(f"Log file: {logger.path}")
        elif interrupted:
            print()
            print("Interrupted.")
        logger.close()

    if exit_code == 0 and summary.errors:
        exit_code = 1
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
