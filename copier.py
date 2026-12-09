
from __future__ import annotations

import asyncio
import os
import re
import posixpath
import sqlite3
from pathlib import Path
from datetime import datetime, timedelta, timezone
from collections import defaultdict

from pymobiledevice3.lockdown import create_using_usbmux
from pymobiledevice3.services.afc import AfcService

# Code to download photos from an iPhone using AFC and the Photos.sqlite database.


# ============================================================
# Configuration
# ============================================================

REMOTE_PHOTO_ROOT = "/PhotoData"
REMOTE_DATABASE = f"{REMOTE_PHOTO_ROOT}/Photos.sqlite"

PROGRESS_WIDTH = 25
PROGRESS_INTERVAL = 1

COCOA_EPOCH = datetime(2001, 1, 1, tzinfo=timezone.utc)

AFC_CHUNK_SIZE = 256 * 1024 * 1024       # 256 MiB
WRITE_QUEUE_SIZE = 10                   # 2560 MiB maximum queued data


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
# Progress reporting
# ============================================================

def print_progress(done: int, total: int, pending: int = 0):
    percent = int(done * 100 / total) if total else 100

    filled = int(PROGRESS_WIDTH * done / total) if total else PROGRESS_WIDTH

    bar = "=" * filled + " " * (PROGRESS_WIDTH - filled)

    if not pending == 0:
        print(
            f"\r[{bar}] {percent:2d}% "
            f"{done} / {total} (+{pending})                 ",
            end="",
            flush=True
        )
        return
    else:
        print(
            f"\r[{bar}] {percent:2d}% {done} / {total}               ",
            end="",
            flush=True
        )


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
                    print(asset["Z_PK"], asset["ZDIRECTORY"])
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
                                output_root / folder / output_name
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
                key_asset, _ = key_entry

                key_files = await discover_asset_files(cache, key_asset)
                burst_folder_name = avalanche_folder_name(key_asset)

                # Allocate one parent folder for this whole burst. The key
                # asset's own resources stay directly in that folder;
                # every other frame's resources go into the named subfolder.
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
                    # copy_plan.append(
                    #     (
                    #         remote_source,
                    #         output_root / folder / output_name
                    #     )
                    # )

                    burst_output_names.add(output_name.casefold())

                    copy_plan.append(
                        (
                            remote_source,
                            output_root / folder / burst_folder_name / output_name
                        )
                    )

                for other_asset, _ in group:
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
                                / candidate
                            )
                        )

            # ------------------------------------------------
            # 4. Execute copy plan
            # ------------------------------------------------

            total = len(copy_plan)

            print()
            print(f"Files to copy: {total}")

            if total == 0:
                print("Nothing to copy.")
                return

            queue = asyncio.Queue(
                maxsize=WRITE_QUEUE_SIZE
            )

            STOP = object()

            copied_files = 0
            copied_bytes = 0

            # Shared progress state for both tasks.
            progress_state = None

            # Width of the previously rendered line.
            last_line_width = 0

            # ------------------------------------------------
            # Progress renderer
            # ------------------------------------------------

            def render_progress():
                nonlocal last_line_width

                state = progress_state

                if state is None:
                    return

                completed = state["completed"]
                total_chunks = state["total_chunks"]

                # Overall progress, weighted equally per file. Every
                # resource in an avalanche is a normal copy-plan entry, so
                # burst-internal copies participate in the same progress
                # accounting and are rendered individually.
                overall_progress = (
                    copied_files + 1
                ) / total

                # Exactly 25 characters inside the brackets.
                filled = min(
                    25,
                    int(overall_progress * 25)
                )

                bar = (
                    "["
                    + "=" * filled
                    + " " * (25 - filled)
                    + "]"
                )

                filename = state["destination"].name

                line = (
                    f"{bar} "
                    f"{copied_files}/{total} "
                    f"{filename}"
                )

                if not completed:
                    # Show the active chunk, or the last
                    # successfully written chunk.
                    current_chunk = (
                        state["active_chunk"]
                        if state["active_chunk"] is not None
                        else state["copied_items"]
                    )

                    line += (
                        f" [{current_chunk}/{total_chunks}]"
                    )

                    # Pending chunks = enqueued - successfully written.
                    queued_items = state["queued_items"]
                    copied_items = state["copied_items"]

                    if queued_items > copied_items:
                        line += (
                            f" (+{queued_items - copied_items})"
                        )

                # Clear remnants of longer previous updates.
                last_line_width = max(
                    last_line_width,
                    len(line)
                )

                print(
                    "\r" + line.ljust(last_line_width),
                    end="",
                    flush=True
                )

                # Completed files receive their own permanent line.
                if completed:
                    print()
                    last_line_width = 0

            # ------------------------------------------------
            # Producer: AFC reader
            # ------------------------------------------------

            async def producer():
                nonlocal progress_state

                try:
                    for remote_source, destination in copy_plan:

                        # Determine exact chunk count from file size.
                        file_size = int(
                            (await afc.stat(remote_source))["st_size"]
                        )

                        total_chunks = (
                            file_size + AFC_CHUNK_SIZE - 1
                        ) // AFC_CHUNK_SIZE

                        remote_file = await afc.fopen(
                            remote_source, "r"
                        )

                        try:
                            # Create shared state for this file.
                            state = {
                                "destination": destination,
                                "total_chunks": total_chunks,
                                "queued_items": 0,
                                "copied_items": 0,
                                "active_chunk": None,
                                "completed": False,
                                "done_event": asyncio.Event()
                            }

                            progress_state = state

                            render_progress()

                            remaining = file_size

                            while remaining > 0:

                                target_size = min(
                                    AFC_CHUNK_SIZE,
                                    remaining
                                )

                                # Accumulate partial AFC reads so
                                # every queued chunk has its expected
                                # size (except the final chunk).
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

                                # Producer progress update.
                                state["queued_items"] += 1

                                render_progress()

                                await queue.put(
                                    (destination, chunk)
                                )

                                remaining -= len(chunk)

                            # Signal the end of this file.
                            await queue.put(
                                (destination, None)
                            )

                            render_progress()

                            # Do not start the next file until
                            # the consumer has finished this one.
                            await state["done_event"].wait()

                        finally:
                            await afc.fclose(remote_file)

                finally:
                    # Let the consumer terminate after draining
                    # all previously queued chunks.
                    task = asyncio.current_task()

                    if (
                        not task.cancelling()
                        and not consumer_task.done()
                    ):
                        await queue.put(STOP)

            # ------------------------------------------------
            # Consumer: local disk writer
            # ------------------------------------------------

            async def consumer():
                nonlocal copied_files, copied_bytes

                current_file = None

                try:
                    while True:

                        item = await queue.get()

                        try:
                            if item is STOP:
                                break

                            destination, chunk = item

                            state = progress_state

                            if (
                                state is None
                                or state["destination"] != destination
                            ):
                                raise RuntimeError(
                                    "Unexpected file in copy queue."
                                )

                            # --------------------------------
                            # End of file
                            # --------------------------------

                            if chunk is None:

                                if (
                                    state["copied_items"]
                                    != state["total_chunks"]
                                ):
                                    raise IOError(
                                        f"Incomplete file: {destination}"
                                    )

                                # Create empty files as well.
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

                                current_file = None

                                # Update completed file count.
                                copied_files += 1

                                state["completed"] = True

                                # Consumer progress update.
                                render_progress()

                                # Release producer to start next file.
                                state["done_event"].set()

                                continue

                            # --------------------------------
                            # Write chunk
                            # --------------------------------

                            state["active_chunk"] = (
                                state["copied_items"] + 1
                            )

                            # Consumer progress update:
                            # a chunk has started being written.
                            render_progress()

                            if current_file is None:

                                await asyncio.to_thread(
                                    destination.parent.mkdir,
                                    parents=True,
                                    exist_ok=True
                                )

                                current_file = await asyncio.to_thread(
                                    destination.open, "wb"
                                )

                            written = await asyncio.to_thread(
                                current_file.write, chunk
                            )

                            if written != len(chunk):
                                raise IOError(
                                    f"Incomplete write: {destination}"
                                )

                            copied_bytes += written

                            state["copied_items"] += 1
                            state["active_chunk"] = None

                            # Consumer progress update:
                            # a chunk has been successfully written.
                            render_progress()

                        finally:
                            queue.task_done()

                finally:
                    if current_file is not None:
                        await asyncio.to_thread(
                            current_file.close
                        )

            # ------------------------------------------------
            # 5. Run pipeline
            # ------------------------------------------------

            consumer_task = asyncio.create_task(consumer())
            producer_task = asyncio.create_task(producer())

            try:
                await asyncio.gather(
                    producer_task,
                    consumer_task
                )

            except BaseException:
                producer_task.cancel()
                consumer_task.cancel()

                await asyncio.gather(
                    producer_task,
                    consumer_task,
                    return_exceptions=True
                )

                # Leave the terminal cursor on a new line.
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
