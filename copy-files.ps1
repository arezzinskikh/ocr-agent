<#
.SYNOPSIS
    Copies (or, with -Move, moves) files matching an extension (default: JSON)
    from one folder to another, as fast as possible, with an optional cap on
    how many files to process. Top-level files only (no subfolders), matching
    the scope discussed for this script.

    Uses robocopy (built into Windows) with multi-threaded, unbuffered copying -
    the fastest reliable way to bulk-copy many files, especially many small ones
    like JSON. The Count cap is implemented by passing robocopy an explicit list
    of file names, rather than a wildcard, since robocopy itself has no
    "process only N files" option.

    Before copying/moving, zips the whole source folder as a backup (see
    SkipZip to disable) - so if -Move deletes the source files after copying
    them, you still have everything that was there.

.PARAMETER Move
    Move the files instead of copying them (deletes them from the source
    folder once successfully copied to the destination). Off by default.

.PARAMETER SourcePath
    Folder to copy files from.

.PARAMETER DestinationPath
    Folder to copy files into. Created if it doesn't exist.

.PARAMETER Extension
    File extension to copy, e.g. ".json" or "json". Default: ".json".

.PARAMETER Count
    How many matching files to copy. 0 (default) = copy all matching files.

.PARAMETER Newest
    When Count is set, pick the Count most recently modified files instead of
    the first Count alphabetically.

.PARAMETER SkipZip
    Skip the zip backup of the entire source folder that runs before copying.
    By default a backup zip IS created, since this is run before a bulk file
    operation on the source folder.

.PARAMETER ZipPath
    Where to put the backup zip. Defaults to a timestamped .zip file next to
    the source folder (its sibling, never inside it).

.PARAMETER BackupMethod
    "Zip" (default) - Compress-Archive, with no compression (fastest, trades
    disk space for speed - fine for a throwaway pre-move safety backup) and
    progress-bar rendering disabled (Compress-Archive's Write-Progress updates
    are themselves a major slowdown on folders with many files).
    "RawCopy" - skip zipping entirely; robocopy-mirror the source folder to a
    backup folder instead. No compression step at all, so for "a lot of
    files" this is usually noticeably faster than any zip approach, at the
    cost of using as much disk space as the source folder itself.

.EXAMPLE
    .\copy-files.ps1 -SourcePath "D:\Data\In" -DestinationPath "D:\Data\Out"

.EXAMPLE
    .\copy-files.ps1 -SourcePath "D:\Data\In" -DestinationPath "D:\Data\Out" -Count 500

.EXAMPLE
    .\copy-files.ps1 -SourcePath "D:\Data\In" -DestinationPath "D:\Data\Out" -Count 500 -Newest

.EXAMPLE
    .\copy-files.ps1 -SourcePath "D:\Data\In" -DestinationPath "D:\Data\Out" -SkipZip

.EXAMPLE
    .\copy-files.ps1 -SourcePath "D:\Data\In" -DestinationPath "D:\Data\Out" -Count 500 -Move

.EXAMPLE
    .\copy-files.ps1 -SourcePath "D:\Data\In" -DestinationPath "D:\Data\Out" -Move -BackupMethod RawCopy
#>
param(
    [Parameter(Mandatory)]
    [string]$SourcePath,

    [Parameter(Mandatory)]
    [string]$DestinationPath,

    [string]$Extension = ".json",

    [int]$Count = 0,

    [switch]$Newest,

    [switch]$Move,

    [switch]$SkipZip,

    [string]$ZipPath,

    [ValidateSet("Zip", "RawCopy")]
    [string]$BackupMethod = "Zip"
)

$source = (Resolve-Path -LiteralPath $SourcePath).ProviderPath

if (-not $SkipZip) {
    $parent = Split-Path -Path $source -Parent
    $leaf = Split-Path -Path $source -Leaf
    $stamp = Get-Date -Format "yyyyMMdd_HHmmss"

    $zipSw = [System.Diagnostics.Stopwatch]::StartNew()

    if ($BackupMethod -eq "RawCopy") {
        $backupDir = if ($ZipPath) { $ZipPath } else { Join-Path $parent "$leaf`_backup_$stamp" }
        Write-Host "Backing up source folder (raw copy, no compression) to: $backupDir" -ForegroundColor Cyan
        # /MIR mirrors the whole tree; /MT:16 + /J same reasoning as the main copy below.
        # No compression step at all - for "a lot of files" this is normally the fastest safe
        # pre-move backup on Windows, at the cost of using as much disk space as the source.
        & robocopy $source $backupDir /MIR /MT:16 /J /R:2 /W:1 /NFL /NDL /NJH /NJS /NP
        if ($LASTEXITCODE -ge 8) {
            Write-Error "robocopy backup reported failures (exit code $LASTEXITCODE) - aborting before touching the source files."
            return
        }
    } else {
        if (-not $ZipPath) { $ZipPath = Join-Path $parent "$leaf`_backup_$stamp.zip" }
        if (Test-Path -LiteralPath $ZipPath) { Remove-Item -LiteralPath $ZipPath -Force }
        Write-Host "Backing up source folder to: $ZipPath" -ForegroundColor Cyan
        # Two changes from a "normal" Compress-Archive call, both specifically for speed on
        # folders with many files:
        #  - CompressionLevel NoCompression: this is a throwaway safety backup, not a space-saving
        #    archive - skipping compression entirely removes most of the per-file CPU cost.
        #  - $ProgressPreference = SilentlyContinue: Compress-Archive's internal Write-Progress
        #    calls (one burst per file) are themselves a well-known, major slowdown in PowerShell
        #    - this alone can be the difference between minutes and seconds on many small files.
        $prevProgressPreference = $ProgressPreference
        $ProgressPreference = "SilentlyContinue"
        try {
            Compress-Archive -Path (Join-Path $source "*") -DestinationPath $ZipPath -CompressionLevel NoCompression
        } finally {
            $ProgressPreference = $prevProgressPreference
        }
    }

    $zipSw.Stop()
    Write-Host ("Backup done in {0:N1}s" -f $zipSw.Elapsed.TotalSeconds) -ForegroundColor Green
}

if (-not (Test-Path -LiteralPath $DestinationPath)) {
    New-Item -ItemType Directory -Path $DestinationPath -Force | Out-Null
}
$destination = (Resolve-Path -LiteralPath $DestinationPath).ProviderPath

$ext = if ($Extension.StartsWith(".")) { $Extension } else { ".$Extension" }
$pattern = "*$ext"

$files = Get-ChildItem -LiteralPath $source -File -Filter $pattern
if (-not $files -or $files.Count -eq 0) {
    Write-Warning "No files matching '$pattern' found in: $source"
    return
}

if ($Count -gt 0) {
    if ($Newest) {
        $files = $files | Sort-Object LastWriteTime -Descending | Select-Object -First $Count
    } else {
        $files = $files | Sort-Object Name | Select-Object -First $Count
    }
}

$verb = if ($Move) { "Moving" } else { "Copying" }
Write-Host "$verb $($files.Count) file(s) matching '$pattern'" -ForegroundColor Cyan
Write-Host "  from: $source"
Write-Host "  to:   $destination"

$fileNames = $files.Name
$sw = [System.Diagnostics.Stopwatch]::StartNew()

# /MT:16  multi-threaded copy (big win for many files)
# /J      unbuffered I/O (faster for large files, no benefit but no harm for small ones)
# /R:2 /W:1  don't hang on a transient error, retry twice with a 1s wait
# /NFL /NDL /NJH /NJS /NP  suppress per-file/per-dir logging - console output is itself a
#                          bottleneck when copying thousands of files
# /MOV    (only with -Move) delete each source file once it's successfully copied
$roboArgs = @($source, $destination) + $fileNames + @("/MT:16", "/J", "/R:2", "/W:1", "/NFL", "/NDL", "/NJH", "/NJS", "/NP")
if ($Move) { $roboArgs += "/MOV" }
& robocopy @roboArgs

$sw.Stop()

# robocopy exit codes 0-7 all mean success (with varying detail); 8+ means real failure.
if ($LASTEXITCODE -ge 8) {
    Write-Error "robocopy reported failures (exit code $LASTEXITCODE) - re-run to retry, or check the source/destination paths."
} else {
    Write-Host ("Done: {0} file(s) {1} in {2:N1}s" -f $files.Count, $(if ($Move) {"moved"} else {"copied"}), $sw.Elapsed.TotalSeconds) -ForegroundColor Green
}
