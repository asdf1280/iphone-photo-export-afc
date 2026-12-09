# iPhone Photo Copier

Export photos and their associated files from an iPhone to a Windows PC
over USB.

The program reads the iPhone Photos library database
(`/PhotoData/Photos.sqlite`) to identify assets, locate their original
files, and organize the export by capture month. It also handles edited
versions, Live Photos, sidecar files, burst photos, and assets in
Recently Deleted.

## Features

-   Exports assets within an inclusive `YYYYMM` date range.
-   Preserves the original filenames recorded by the Photos library.
-   Copies associated resources, including Live Photo videos and AAE
    sidecars.
-   Exports edited full-size renders when the database indicates that an
    edited version exists.
-   Groups burst photos into a dedicated folder, with the selected key
    image used to name that folder.
-   Separates Recently Deleted assets into `*_trash_*` folders.
-   Checks destination names before transferring files to avoid
    overwriting existing files.
-   Uses a cached AFC directory listing to reduce repeated lookups.
-   Transfers large files in chunks through an asynchronous
    reader/writer pipeline.
-   Displays per-file and per-chunk transfer progress.

## Requirements

-   A PC running Python 3.
-   An iPhone connected to the PC over USB.
-   The iPhone must be accessible through Apple's USB device
    communication services.
-   `pymobiledevice3`.

Install the Python dependency:

``` bash
python -m pip install pymobiledevice3
```

Depending on the Windows environment and the installed `pymobiledevice3`
version, additional Apple device drivers or support components may be
required for USB communication.

## Usage

1.  Connect and unlock the iPhone.

2.  Open a terminal in the directory containing the script.

3.  Run the program:

    ``` bash
    python iphone_photo_copier.py
    ```

4.  Enter the requested values:

    ``` text
    Beginning month (YYYYMM):
    Ending month (YYYYMM):
    Output directory:
    ```

Both month values are inclusive. For example, entering `202401` and
`202406` selects assets whose creation month is January through June
2024.

The output directory is created automatically when it does not already
exist.

## Export organization

Assets are grouped by the month derived from `ZDATECREATED`.

An ordinary asset is placed in a monthly directory:

``` text
Export/
├── Photos.sqlite
├── Photos.sqlite-wal
├── 202401_a/
│   ├── IMG_1001.HEIC
│   ├── IMG_1001.MOV
│   └── IMG_1001.AAE
└── 202402_a/
    └── IMG_1002.HEIC
```

The SQLite auxiliary files are copied only when they exist on the
iPhone.

### Name collisions

If a monthly directory already contains a destination filename, the
asset is assigned to the next available directory suffix:

``` text
202401_a/
202401_b/
202401_c/
```

The allocator checks existing local directory contents and names already
reserved during the current run. Filename comparisons are
case-insensitive.

All files belonging to one ordinary asset are allocated together, so its
associated resources stay in the same monthly directory.

### Recently Deleted

Assets marked as trashed in the database are exported separately:

``` text
202401_trash_a/
202401_trash_b/
```

### Burst photos

Each burst is exported under one monthly directory, with a subdirectory
named after the key image's original filename (without its extension).

For example:

``` text
202401_a/
└── IMG_2001/
    ├── IMG_2001.HEIC
    ├── IMG_2001.MOV
    ├── IMG_2002.HEIC
    └── IMG_2003.HEIC
```

The key image's original and associated resources are stored in the same
burst subdirectory as the other frames. When multiple burst assets
produce the same output filename, numbered suffixes such as `(2)` and
`(3)` are added to prevent overwriting.

## What gets copied

For each selected asset, the program uses its database UUID to find
files in the asset's source directory. This includes files sharing that
UUID, such as image originals, Live Photo videos, and sidecars.

When the database indicates that an edited version exists, the program
also checks the corresponding `PhotoData/Mutations` directory for
`FullSizeRender` files. Edited exports receive an `_E` filename marker,
for example:

``` text
IMG_2001.HEIC
IMG_E2001.HEIC
```

If the edited-resource directory hierarchy cannot be enumerated
successfully, the original resources are still included in the export.

**Photos in Shared with You library aren't exported** because iOS doesn't
allow AFC to read those files. Save to the album manually to backup them.

## Progress display

The program displays a 25-character progress bar and the current
destination filename. During a transfer, it also reports chunk progress
and the number of queued chunks waiting to be written.

Example:

``` text
[=====                    ] 20/100 IMG_2001.HEIC [2/4] (+1)
```

Completed files are printed on separate lines.

## Important notes

-   Keep the iPhone connected and unlocked for the duration of the
    export.
-   Ensure the PC has enough free storage space for the selected media.
-   The program copies the `Photos.sqlite` database before reading it.
    If a database file already exists in the output directory, the
    existing copy is reused.
-   The export is based on records in the copied Photos database. Files
    that are absent from the database or cannot be located through AFC
    are not discovered by this process.
-   The program does not modify or delete content on the iPhone.
-   The database and its optional `-wal` and `-shm` files are useful for
    preserving the library data used during the export.

## Troubleshooting

### The iPhone is not detected

-   Unlock the iPhone.
-   Reconnect the USB cable.
-   Check that Windows recognizes the connected Apple device.
-   Confirm that the installed `pymobiledevice3` environment can
    communicate with the device over USB.

### The export stops during transfer

Keep the iPhone connected and unlocked, then run the program again.
Check the terminal error message to identify the failed operation. The
program does not provide automatic resume of partially transferred
files.

### Some edited files are missing

Edited files are located through the asset's mutation directory and are
included when `ZADJUSTMENTSSTATE` indicates an edited version. The
original resources remain eligible for export when edited-resource
discovery fails.

### A file is placed in a later monthly folder

This indicates that a filename or reserved directory name conflicted
with an existing entry or another allocation. The allocator uses the
next available suffix to preserve existing files.

## Source code credit

Source code implementation and engineering: ChatGPT (OpenAI), based on
the project requirements and subsequent implementation changes provided
by the user.
