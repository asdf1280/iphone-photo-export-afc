from __future__ import annotations

import time
import asyncio
import os
import re
import posixpath
import sqlite3
from pathlib import Path
from datetime import datetime, timedelta, timezone
from collections import defaultdict

import ctypes
from ctypes import wintypes

from pymobiledevice3.lockdown import create_using_usbmux
from pymobiledevice3.services.afc import AfcService

# Code to download photos from an iPhone using AFC and the Photos.sqlite database.


# ============================================================
# Configuration
# ============================================================

REMOTE_PHOTO_ROOT = "/PhotoData"
REMOTE_DATABASE = f"{REMOTE_PHOTO_ROOT}/Photos.sqlite"

PROGRESS_WIDTH = 20

COCOA_EPOCH = datetime(2001, 1, 1, tzinfo=timezone.utc)

AFC_CHUNK_SIZE = 4 * 1024 * 1024
WRITE_QUEUE_SIZE = 1024
PRODUCER_FLUSH_THRESHOLD = 4 * 1024 * 1024 * 1024 # 4 GiB is the threshold for flushing chunks to the queue despite fragmentation.
MAX_CONCURRENT_PRODUCERS = 8

# Maximum possible RAM usage solely by contents: PRODUCER_FLUSH_THRESHOLD * MAX_CONCURRENT_PRODUCERS + WRITE_QUEUE_SIZE * AFC_CHUNK_SIZE (bytes)
# Of course, this number isn't likely to be reached.

# ============================================================
# Filename utilities
# ============================================================

def get_ext(filenamestr: str) -> str:
    """Return the extension without the period."""
    name, dot, ext = filenamestr.rpartition(".")
    if not dot or not name:
        return ""
    return ext


def remove_ext(filenamestr: str) -> str:
    """Remove the last extension, if present."""
    ext = get_ext(filenamestr)
    if not ext:
        return filenamestr
    return filenamestr[:-(len(ext) + 1)]


def switch_ext(
    filenamestr: str,
    oldext: str,
    newext: str
) -> str:
    """
    Replace the trailing extension.

    oldext/newext must not contain periods.
    An empty oldext means no existing extension.
    An empty newext means remove the existing extension.
    """
    if oldext:
        suffix = "." + oldext
        if filenamestr.casefold().endswith(suffix.casefold()):
            filenamestr = filenamestr[:-len(suffix)]

    if newext:
        return filenamestr + "." + newext

    return filenamestr


def edited_filename(filenamestr: str) -> str:
    """
    IMG_1234.HEIC -> IMG_E1234.HEIC
    OtherName.HEIC -> OtherName_E.HEIC
    """
    match = re.fullmatch(
        r"IMG_(\d{4})(\..+)",
        filenamestr,
        flags=re.IGNORECASE
    )

    if match:
        return f"IMG_E{match.group(1)}{match.group(2)}"

    stem = remove_ext(filenamestr)
    ext = get_ext(filenamestr)

    return f"{stem}_E" + (f".{ext}" if ext else "")


# ============================================================
# Date utilities
# ============================================================

def cocoa_to_datetime(value: float) -> datetime:
    return COCOA_EPOCH + timedelta(seconds=value)


def month_folder_name(dt: datetime) -> str:
    return dt.strftime("%Y%m")


def validate_yyyymm(value: str) -> str:
    if not re.fullmatch(r"\d{6}", value):
        raise ValueError("Date must use YYYYMM format.")

    datetime.strptime(value, "%Y%m")
    return value

def set_file_timestamps(path: Path, timestamp: float):
    """
    Set Windows file creation and modification times.

    timestamp: Unix timestamp in seconds.
    """
    if os.name != "nt":
        raise OSError(
            "Setting file creation time requires Windows."
        )

    class FILETIME(ctypes.Structure):
        _fields_ = [
            ("dwLowDateTime", wintypes.DWORD),
            ("dwHighDateTime", wintypes.DWORD),
        ]

    # FILETIME counts 100-nanosecond intervals since 1601-01-01 UTC.
    filetime_value = int(
        (timestamp + 11644473600) * 10_000_000
    )

    filetime = FILETIME(
        filetime_value & 0xFFFFFFFF,
        filetime_value >> 32
    )

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE

    kernel32.SetFileTime.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
    ]
    kernel32.SetFileTime.restype = wintypes.BOOL

    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    handle = kernel32.CreateFileW(
        str(path),
        0x0100,             # FILE_WRITE_ATTRIBUTES
        0x00000007,         # FILE_SHARE_READ | WRITE | DELETE
        None,
        3,                  # OPEN_EXISTING
        0x00000080,         # FILE_ATTRIBUTE_NORMAL
        None,
    )

    invalid_handle = ctypes.c_void_p(-1).value

    if handle == invalid_handle:
        raise ctypes.WinError(ctypes.get_last_error())

    try:
        result = kernel32.SetFileTime(
            handle,
            ctypes.byref(filetime),  # Creation time
            None,                    # Preserve access time
            ctypes.byref(filetime),  # Last modification time
        )

        if not result:
            raise ctypes.WinError(ctypes.get_last_error())

    finally:
        kernel32.CloseHandle(handle)

# ============================================================
# AFC directory cache
# ============================================================

class AFCDirectoryCache:
    """
    Every remote directory listing must pass through listdir().

    A directory is listed at most once during the session.
    """

    def __init__(self, afc: AfcService):
        self.afc = afc
        self.cache: dict[str, set[str]] = {}

    async def listdir(self, directory: str) -> set[str]:
        directory = posixpath.normpath(directory)

        if directory not in self.cache:
            entries = await self.afc.listdir(directory)
            self.cache[directory] = set(entries)

        return self.cache[directory]

    async def isdir(self, directory: str) -> bool:
        try:
            return await self.afc.isdir(directory)
        except Exception:
            return False


# ============================================================
# Output directory allocation
# ============================================================

def folder_suffix(index: int) -> str:
    """0 -> a, 1 -> b, ..., 25 -> z, 26 -> aa."""
    result = ""

    while True:
        index, remainder = divmod(index, 26)
        result = chr(ord("a") + remainder) + result

        if index == 0:
            return result

        index -= 1


class OutputAllocator:

    def __init__(self, root: Path):
        self.root = root
        self.occupied: dict[str, set[str]] = defaultdict(set)
        self.next_index: dict[str, int] = defaultdict(int)

    def get_occupied(self, folder: str) -> set[str]:
        if folder not in self.occupied:
            path = self.root / folder

            if path.is_dir():
                self.occupied[folder] = {
                    name.casefold()
                    for name in os.listdir(path)
                }
            else:
                self.occupied[folder] = set()

        return self.occupied[folder]

    def allocate(
        self,
        month: str,
        filenames: list[str],
        trashed: bool = False,
        reserved_names: tuple[str, ...] = ()
    ) -> str:

        normalized = [name.casefold() for name in filenames]

        if len(normalized) != len(set(normalized)):
            raise ValueError(
                f"Duplicate output names within one asset: {filenames}"
            )

        # reserved_names represents directories that will be created inside
        # the allocated folder. Reserve them too, so a previous export or a
        # filename cannot silently collide with an avalanche subfolder.
        reserved = [name.casefold() for name in reserved_names]
        if len(reserved) != len(set(reserved)):
            raise ValueError(
                f"Duplicate reserved output names: {reserved_names}"
            )

        if set(normalized) & set(reserved):
            raise ValueError(
                f"Output filename conflicts with reserved directory: "
                f"{filenames}, {reserved_names}"
            )

        category = f"{month}_trash" if trashed else month

        index = 0

        while True:
            folder = f"{category}_{folder_suffix(index)}"
            occupied = self.get_occupied(folder)

            collision = any(
                name in occupied for name in (*normalized, *reserved)
            )

            if not collision:
                self.occupied[folder].update((*normalized, *reserved))
                self.next_index[category] = index
                return folder

            index += 1


# ============================================================
# Database handling
# ============================================================

def read_assets(database_path: Path):
    connection = sqlite3.connect(
        f"file:{database_path.as_posix()}?mode=ro",
        uri=True
    )

    connection.row_factory = sqlite3.Row

    try:
        query = """
            SELECT
                A.Z_PK,
                A.ZADJUSTMENTSSTATE,
                A.ZTRASHEDSTATE,
                A.ZDIRECTORY,
                A.ZFILENAME,
                A.ZDATECREATED,
                A.ZADDITIONALATTRIBUTES,
                A.ZAVALANCHEKIND,
                A.ZAVALANCHEUUID,
                A.ZAVALANCHEPICKTYPE,
                D.ZORIGINALFILENAME

            FROM ZASSET AS A

            INNER JOIN ZADDITIONALASSETATTRIBUTES AS D
                ON A.ZADDITIONALATTRIBUTES = D.Z_PK

            WHERE A.ZDATECREATED IS NOT NULL
                AND A.ZSAVEDASSETTYPE != 12

            ORDER BY A.ZDATECREATED ASC, A.Z_PK ASC
        """

        return connection.execute(query).fetchall()

    finally:
        connection.close()

# ============================================================
# Remote file discovery
# ============================================================

async def discover_asset_files(
    cache: AFCDirectoryCache,
    asset
) -> list[tuple[str, str, bool]]:
    """
    Returns:
        [(remote_source, output_filename, is_edited), ...]

    No file contents are downloaded here.
    """

    directory = asset["ZDIRECTORY"]
    filename = asset["ZFILENAME"]
    original = asset["ZORIGINALFILENAME"]

    if not directory or not filename or not original:
        return []

    uuid = remove_ext(filename)

    remote_directory = "/" + directory.lstrip("/")
    result = []

    # --------------------------------------------------------
    # 1. Original files: HEIC, MOV, AAE, etc.
    # --------------------------------------------------------

    entries = await cache.listdir(remote_directory)

    for entry in sorted(entries, key=str.casefold):

        if remove_ext(entry).casefold() != uuid.casefold():
            continue

        output_name = switch_ext(
            original,
            get_ext(original),
            get_ext(entry)
        )

        source = posixpath.join(remote_directory, entry)

        result.append((source, output_name, False))

    # --------------------------------------------------------
    # 2. Edited versions
    # --------------------------------------------------------

    if not asset["ZADJUSTMENTSSTATE"]:
        return result

    mutation_directory = posixpath.join(
        REMOTE_PHOTO_ROOT,
        "Mutations",
        directory.lstrip("/")
    )

    mutation_asset_directory = posixpath.join(
        mutation_directory,
        uuid
    )

    adjustments_directory = posixpath.join(
        mutation_asset_directory,
        "Adjustments"
    )

    # Every level must exist and be successfully enumerated.
    try:
        await cache.listdir(mutation_directory)
        await cache.listdir(mutation_asset_directory)
        adjustment_entries = await cache.listdir(
            adjustments_directory
        )

    except Exception:
        return result

    for entry in sorted(adjustment_entries, key=str.casefold):

        if remove_ext(entry).casefold() != "fullsizerender":
            continue

        output_name = edited_filename(
            switch_ext(
                original,
                get_ext(original),
                get_ext(entry)
            )
        )

        source = posixpath.join(
            adjustments_directory,
            entry
        )

        result.append((source, output_name, True))

    return result


# ============================================================
# Burst / avalanche grouping
# ============================================================

def avalanche_folder_name(asset) -> str:
    """
    Use the key asset's original filename (without extension) as the
    directory name. Sanitize path separators and Windows-invalid characters
    because the export destination is commonly a Windows filesystem.
    """
    filename = (
        asset["ZORIGINALFILENAME"]
        or asset["ZFILENAME"]
        or "Burst"
    )
    stem = remove_ext(filename).strip()
    stem = re.sub(r'[<>:"/\\\\|?*]', "_", stem).rstrip(" .")
    return stem or "Burst"


def is_avalanche_asset(asset) -> bool:
    """An asset belongs to a burst when Photos marks its avalanche kind."""
    return bool(asset["ZAVALANCHEKIND"])


# ============================================================
# Main copy routine
# ============================================================

async def copy_photos(
    begin_month: str,
    end_month: str,
    output_directory: str
):
    begin_month = validate_yyyymm(begin_month)
    end_month = validate_yyyymm(end_month)

    if begin_month > end_month:
        raise ValueError(
            "Beginning month must precede ending month."
        )

    if MAX_CONCURRENT_PRODUCERS < 1:
        raise ValueError(
            "MAX_CONCURRENT_PRODUCERS must be at least 1."
        )

    if AFC_CHUNK_SIZE < 1:
        raise ValueError(
            "AFC_CHUNK_SIZE must be at least 1."
        )

    if WRITE_QUEUE_SIZE < 1:
        raise ValueError(
            "WRITE_QUEUE_SIZE must be at least 1."
        )

    output_root = Path(output_directory).expanduser().resolve()
    output_root.mkdir(parents=True, exist_ok=True)

    print("Connecting to iPhone...")

    async with await create_using_usbmux() as lockdown:
        async with AfcService(lockdown) as afc:

            cache = AFCDirectoryCache(afc)

            # ------------------------------------------------
            # 1. Download Photos.sqlite
            # ------------------------------------------------

            database_path = output_root / "Photos.sqlite"

            if not database_path.is_file():
                print("Downloading Photos.sqlite...")

                remote_file = await afc.fopen(
                    REMOTE_DATABASE, "r"
                )

                try:
                    total_size = int(
                        (await afc.stat(REMOTE_DATABASE))["st_size"]
                    )

                    downloaded = 0

                    with database_path.open("wb") as local_file:
                        while downloaded < total_size:
                            chunk = await afc.fread(
                                remote_file,
                                min(
                                    AFC_CHUNK_SIZE,
                                    total_size - downloaded
                                )
                            )

                            if not chunk:
                                raise IOError(
                                    "Unexpected EOF during database download."
                                )

                            await asyncio.to_thread(
                                local_file.write, chunk
                            )

                            downloaded += len(chunk)

                            percent = (
                                downloaded * 100 // total_size
                            )

                            print(
                                f"\rDownloading: {percent:3d}% "
                                f"{downloaded:,} / {total_size:,} bytes",
                                end="",
                                flush=True
                            )

                finally:
                    await afc.fclose(remote_file)

                print("\nDownloading SQLite auxiliary files...")

                photo_root_entries = await cache.listdir(
                    REMOTE_PHOTO_ROOT
                )

                for suffix in ("-wal", "-shm"):
                    name = "Photos.sqlite" + suffix

                    if name in photo_root_entries:
                        data = await afc.get_file_contents(
                            f"{REMOTE_PHOTO_ROOT}/{name}"
                        )

                        await asyncio.to_thread(
                            (output_root / name).write_bytes,
                            data
                        )

                        print(f"Saved: {name}")

                print("Database download completed.")

            else:
                print(f"Using existing: {database_path}")

            # ------------------------------------------------
            # 2. Read and filter assets
            # ------------------------------------------------

            print("Reading asset database...")

            assets = read_assets(database_path)
            selected_assets = []

            for asset in assets:
                dt = cocoa_to_datetime(
                    asset["ZDATECREATED"]
                )

                month = month_folder_name(dt)

                if begin_month <= month <= end_month:
                    selected_assets.append((asset, dt))

            print(
                f"Selected assets: {len(selected_assets)} "
                f"/ {len(assets)}"
            )

            # ------------------------------------------------
            # 3. Build copy plan
            # ------------------------------------------------

            print("Scanning source files...")

            allocator = OutputAllocator(output_root)
            copy_plan = []

            # Build groups from the selected assets. The month is part of
            # the key so assets from different output months never share a
            # destination directory, even if the database UUID is identical.
            avalanche_groups = defaultdict(list)

            for asset, dt in selected_assets:
                if not is_avalanche_asset(asset):
                    continue

                avalanche_uuid = asset["ZAVALANCHEUUID"]
                if not avalanche_uuid:
                    # A malformed/incomplete burst record is exported as an
                    # ordinary individual asset.
                    continue

                month = month_folder_name(dt)
                group_key = (month, str(avalanche_uuid).casefold())
                avalanche_groups[group_key].append((asset, dt))

            processed_groups = set()

            for asset, dt in selected_assets:
                month = month_folder_name(dt)

                avalanche_uuid = (
                    asset["ZAVALANCHEUUID"]
                    if is_avalanche_asset(asset)
                    else None
                )
                group_key = (
                    (month, str(avalanche_uuid).casefold())
                    if avalanche_uuid
                    else None
                )

                # ----------------------------------------------------
                # Ordinary, non-burst asset
                # ----------------------------------------------------
                if group_key is None:
                    files = await discover_asset_files(cache, asset)

                    if not files:
                        continue

                    filenames = [
                        output_name
                        for _, output_name, _ in files
                    ]

                    folder = allocator.allocate(
                        month,
                        filenames,
                        trashed=bool(asset["ZTRASHEDSTATE"])
                    )

                    for remote_source, output_name, _ in files:
                        copy_plan.append(
                            (
                                remote_source,
                                output_root / folder / output_name,
                                dt.timestamp()
                            )
                        )

                    continue

                # A burst group is processed exactly once, at the position
                # of its first asset in the database's date-ordered results.
                if group_key in processed_groups:
                    continue

                processed_groups.add(group_key)
                group = avalanche_groups[group_key]

                # PICKTYPE is a bit field. Mask 20 selects either of the
                # key-image flags (4 or 16). If multiple assets match, keep
                # the first in database order; if none match, use the first
                # asset in the group.
                key_entry = next(
                    (
                        entry for entry in group
                        if int(entry[0]["ZAVALANCHEPICKTYPE"] or 0) & 20
                    ),
                    group[0]
                )
                key_asset, key_dt = key_entry

                key_files = await discover_asset_files(cache, key_asset)
                burst_folder_name = avalanche_folder_name(key_asset)

                # Allocate one parent folder for this whole burst. The key
                # asset's resources and other frames go into its subfolder.
                # Reserving the subfolder name prevents collisions with
                # existing exports and with the key asset's filenames.
                key_filenames = [
                    output_name
                    for _, output_name, _ in key_files
                ]

                folder = allocator.allocate(
                    month,
                    key_filenames,
                    trashed=bool(key_asset["ZTRASHEDSTATE"]),
                    reserved_names=(burst_folder_name,)
                )

                # Track names across all non-key assets in this burst.
                # If two assets produce the same output filename, add a
                # deterministic suffix rather than overwriting one resource.
                burst_output_names = set()

                for remote_source, output_name, _ in key_files:
                    burst_output_names.add(output_name.casefold())

                    copy_plan.append(
                        (
                            remote_source,
                            output_root
                            / folder
                            / burst_folder_name
                            / output_name,
                            key_dt.timestamp()
                        )
                    )

                for other_asset, other_dt in group:
                    if other_asset is key_asset:
                        continue

                    files = await discover_asset_files(cache, other_asset)

                    for remote_source, output_name, _ in files:
                        candidate = output_name
                        stem = remove_ext(output_name)
                        extension = get_ext(output_name)
                        suffix = 2

                        while candidate.casefold() in burst_output_names:
                            candidate = (
                                f"{stem} ({suffix})"
                                + (f".{extension}" if extension else "")
                            )
                            suffix += 1

                        burst_output_names.add(candidate.casefold())

                        copy_plan.append(
                            (
                                remote_source,
                                output_root
                                / folder
                                / burst_folder_name
                                / candidate,
                                other_dt.timestamp()
                            )
                        )

            # ------------------------------------------------
            # 4. Prepare concurrent transfer pipeline
            # ------------------------------------------------

            total = len(copy_plan)

            print()
            print(f"Files to copy: {total}")

            if total == 0:
                print("Nothing to copy.")
                return

            # All producers share this single bounded queue.
            #
            # Each queue item contains:
            #     (file_id, file_state, chunk)
            #
            # chunk=None indicates the end of a file.
            queue = asyncio.Queue[tuple[int, dict[str, any], bytes | None]](
                maxsize=WRITE_QUEUE_SIZE
            )

            # Separate queue containing files waiting to be processed.
            # Its entries are small metadata tuples, not file contents.
            jobs = asyncio.Queue[tuple[int, str, Path, float]]()

            for file_id, (remote_source, destination, timestamp) in enumerate(copy_plan):
                jobs.put_nowait(
                    (file_id, remote_source, destination, timestamp)
                )

            STOP = object()

            # One stop marker per producer.
            for _ in range(MAX_CONCURRENT_PRODUCERS):
                jobs.put_nowait(STOP)

            copied_files = 0
            copied_bytes = 0

            # ------------------------------------------------
            # Progress renderer
            # ------------------------------------------------

            def get_nice_file_size(size: int) -> str:
                """Return a human-readable file size string."""
                if size < 1024:
                    return f"{size} B"
                elif size < 1024**2:
                    return f"{size / 1024:.2f} KiB"
                elif size < 1024**3:
                    return f"{size / 1024**2:.2f} MiB"
                else:
                    return f"{size / 1024**3:.2f} GiB"

            last_line_width = 0
            ongoing_states = list[dict[str, any]]()
            last_render_time = 0.0

            def render_progress():
                nonlocal last_line_width, ongoing_states, last_render_time

                now = time.monotonic()

                # Limit rendering to once every 0.1 seconds.
                if now - last_render_time < 0.1:
                    return

                last_render_time = now

                # Sort by total_chunks in descending order (stable sort).
                ongoing_states.sort(
                    key=lambda state: state["total_chunks"],
                    reverse=True
                )

                # Overall progress is weighted equally per file.
                overall_progress = copied_files / total

                filled = min(
                    PROGRESS_WIDTH,
                    int(overall_progress * PROGRESS_WIDTH)
                )

                bar = (
                    "["
                    + "=" * filled
                    + " " * (PROGRESS_WIDTH - filled)
                    + "]"
                )

                line = f"{bar} {copied_files}/{total}"

                misc_found = 0
                misc_saved = 0
                misc_received = 0
                i = 0

                for state in ongoing_states:
                    filename = state["destination"].name

                    if state["completed"]:
                        nline = (
                            f"[DONE] {filename} "
                            f"({get_nice_file_size(state['file_size'])})"
                        )
                        print("\r" + nline.ljust(last_line_width))
                        last_line_width = 0
                        continue

                    if i >= 4:
                        misc_found += state["total_chunks"]
                        misc_received += state["received_chunks"]
                        misc_saved += state["copied_chunks"]
                        continue

                    current_chunk = (
                        state["active_chunk"]
                        if state["active_chunk"] is not None
                        else state["copied_chunks"]
                    )

                    line += f" {filename} "

                    if state["total_chunks"] != state["received_chunks"]:
                        line += (
                            f"[{current_chunk}/"
                            f"{state['received_chunks']}/"
                            f"{state['total_chunks']}] "
                        )
                    else:
                        line += (
                            f"[{current_chunk}/"
                            f"{state['total_chunks']}/"
                            f"{state['total_chunks']}] "
                        )

                    i += 1

                # Pending chunks.
                if misc_found > 0:
                    line += f" (+{misc_saved}/{misc_received}/{misc_found})"

                last_line_width = max(last_line_width, len(line))

                print(
                    "\r" + line.ljust(last_line_width),
                    end="",
                    flush=True
                )

                # Delete completed states.
                ongoing_states = [
                    state for state in ongoing_states
                    if not state["completed"]
                ]

            # ------------------------------------------------
            # Producer worker: AFC reader
            # ------------------------------------------------

            lock = asyncio.Lock()
            async def producer_worker(worker_id: int):
                """
                Each worker independently reads files from the job queue.

                All workers use the same AfcService instance and the same
                bounded write queue.

                A worker reads one file at a time, but different workers
                process different files concurrently.
                """

                nonlocal ongoing_states, lock

                while True:
                    job = await jobs.get()

                    try:
                        if job is STOP:
                            return

                        file_id, remote_source, destination, timestamp = job

                        # Determine exact chunk count from file size.
                        file_size = int(
                            (await afc.stat(remote_source))["st_size"]
                        )

                        total_chunks = (
                            file_size + AFC_CHUNK_SIZE - 1
                        ) // AFC_CHUNK_SIZE

                        state = {
                            "file_id": file_id,
                            "destination": destination,
                            "timestamp": timestamp,
                            "file_size": file_size,
                            "total_chunks": total_chunks,
                            "received_chunks": 0,
                            "copied_chunks": 0,
                            "active_chunk": None,
                            "completed": False
                        }

                        remote_file = await afc.fopen(
                            remote_source, "r"
                        )

                        ongoing_states.append(state)

                        try:
                            remaining = file_size

                            chunks = list[(int, dict[str, any], bytes)]()
                            total_buf_bytes = 0

                            async def flush_chunks():
                                nonlocal total_buf_bytes, chunks
                                async with lock:
                                    for chunk in chunks:
                                        await queue.put(chunk)
                                        render_progress()
                                chunks.clear()
                                total_buf_bytes = 0

                            while remaining > 0:

                                target_size = min(
                                    AFC_CHUNK_SIZE,
                                    remaining
                                )

                                # Accumulate partial AFC reads so every
                                # queued chunk has its expected size,
                                # except the final chunk.
                                buffer = bytearray()

                                while len(buffer) < target_size:

                                    part = await afc.fread(
                                        remote_file,
                                        target_size - len(buffer)
                                    )

                                    if not part:
                                        raise IOError(
                                            f"Unexpected EOF: {remote_source}"
                                        )

                                    buffer.extend(part)

                                chunk = bytes(buffer)

                                total_buf_bytes += len(chunk)

                                chunks.append((file_id, state, chunk))
                                state["received_chunks"] += 1

                                if total_buf_bytes >= PRODUCER_FLUSH_THRESHOLD:
                                    await flush_chunks()

                                remaining -= len(chunk)

                            chunks.append((file_id, state, None))  # EOF marker

                            # Don't begin copying until the whole file is copied into memory, unless the file is very large.
                            await flush_chunks()

                        finally:
                            await afc.fclose(remote_file)

                    finally:
                        jobs.task_done()

            # ------------------------------------------------
            # Consumer: single local disk writer
            # ------------------------------------------------

            async def consumer():
                nonlocal copied_files, copied_bytes

                # Multiple local files can be active in the queue at once.
                # Keep one local handle for each file until its EOF marker.
                open_files = {}

                try:
                    while True:

                        item = await queue.get()

                        try:
                            if item is STOP:
                                break

                            file_id, state, chunk = item
                            destination = state["destination"]

                            # --------------------------------
                            # End of file
                            # --------------------------------

                            if chunk is None:

                                if (
                                    state["copied_chunks"]
                                    != state["total_chunks"]
                                ):
                                    raise IOError(
                                        f"Incomplete file: {destination}"
                                    )

                                # Create empty files as well.
                                current_file = open_files.pop(
                                    file_id,
                                    None
                                )

                                if current_file is None:

                                    await asyncio.to_thread(
                                        destination.parent.mkdir,
                                        parents=True,
                                        exist_ok=True
                                    )

                                    current_file = await asyncio.to_thread(
                                        destination.open, "wb"
                                    )

                                await asyncio.to_thread(
                                    current_file.close
                                )

                                await asyncio.to_thread(
                                    set_file_timestamps,
                                    destination,
                                    state["timestamp"]
                                )

                                copied_files += 1

                                state["completed"] = True

                                render_progress()

                                continue

                            # --------------------------------
                            # Write chunk
                            # --------------------------------

                            state["active_chunk"] = (
                                state["copied_chunks"] + 1
                            )

                            render_progress()

                            current_file = open_files.get(file_id)

                            if current_file is None:

                                await asyncio.to_thread(
                                    destination.parent.mkdir,
                                    parents=True,
                                    exist_ok=True
                                )

                                current_file = await asyncio.to_thread(
                                    destination.open, "wb"
                                )

                                open_files[file_id] = current_file

                            written = await asyncio.to_thread(
                                current_file.write, chunk
                            )

                            if written != len(chunk):
                                raise IOError(
                                    f"Incomplete write: {destination}"
                                )

                            copied_bytes += written

                            state["copied_chunks"] += 1
                            state["active_chunk"] = None

                            render_progress()

                        finally:
                            queue.task_done()

                finally:
                    # Close every file still open if the consumer fails
                    # or is cancelled.
                    for current_file in open_files.values():
                        try:
                            await asyncio.to_thread(
                                current_file.close
                            )
                        except Exception:
                            pass

            # ------------------------------------------------
            # 5. Run pipeline
            # ------------------------------------------------

            consumer_task = asyncio.create_task(
                consumer()
            )

            producer_tasks = [
                asyncio.create_task(
                    producer_worker(worker_id)
                )
                for worker_id in range(MAX_CONCURRENT_PRODUCERS)
            ]

            async def finish_producers():
                # Wait until every producer has processed its jobs.
                await asyncio.gather(*producer_tasks)

                # All producer output is now in the write queue.
                # STOP is placed after that output, so the consumer
                # drains the queue before terminating.
                await queue.put(STOP)

            coordinator_task = asyncio.create_task(
                finish_producers()
            )

            try:
                # Monitor both sides of the pipeline.
                #
                # If the consumer fails, producer workers are cancelled
                # instead of remaining blocked on queue.put().
                #
                # If a producer fails, the coordinator fails and the
                # consumer is cancelled as well.
                done, pending = await asyncio.wait(
                    (coordinator_task, consumer_task),
                    return_when=asyncio.FIRST_COMPLETED
                )

                if consumer_task in done:
                    await consumer_task

                    if not coordinator_task.done():
                        raise RuntimeError(
                            "Consumer terminated before producers finished."
                        )

                await coordinator_task
                await consumer_task

            except BaseException:
                coordinator_task.cancel()
                consumer_task.cancel()

                for task in producer_tasks:
                    task.cancel()

                await asyncio.gather(
                    coordinator_task,
                    consumer_task,
                    *producer_tasks,
                    return_exceptions=True
                )

                if last_line_width:
                    print()

                raise

            # ------------------------------------------------
            # 6. Summary
            # ------------------------------------------------

            print()
            print("Copy completed.")
            print(f"Output: {output_root}")
            print(f"Copied files: {copied_files}")
            print(f"Transferred bytes: {copied_bytes:,}")
            print(f"Selected assets: {len(selected_assets)}")


# ============================================================
# User interaction
# ============================================================

def main():

    print("iPhone Photo Copier")
    print("=" * 40)

    begin_month = input(
        "Beginning month (YYYYMM): "
    ).strip()

    end_month = input(
        "Ending month (YYYYMM): "
    ).strip()

    output_directory = input(
        "Output directory: "
    ).strip().strip('"')

    asyncio.run(
        copy_photos(
            begin_month,
            end_month,
            output_directory
        )
    )


if __name__ == "__main__":
    main()