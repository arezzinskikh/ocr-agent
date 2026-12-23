<#
.SYNOPSIS
    Counts files in a folder (including subfolders), with a breakdown by extension
    and by containing folder. Built for very large trees: streams file paths instead
    of loading them all into memory, and skips folders it can't access (permissions)
    instead of aborting.

.PARAMETER Path
    Folder to scan. Defaults to the current directory.

.PARAMETER NoRecurse
    Only count files directly inside Path, skip subfolders.

.PARAMETER SortBy
    How to sort the "By folder" table: "Date" (default) - most recently modified
    folder first, newest to oldest - or "Count" - most files first.

.EXAMPLE
    .\count-files.ps1 -Path "D:\Data"

.EXAMPLE
    .\count-files.ps1 -Path "D:\Data" -NoRecurse

.EXAMPLE
    .\count-files.ps1 -Path "D:\Data" -SortBy Count
#>
param(
    [string]$Path = ".",
    [switch]$NoRecurse,
    [ValidateSet("Date", "Count")]
    [string]$SortBy = "Date"
)

$root = (Resolve-Path -LiteralPath $Path).ProviderPath
Write-Host "Scanning: $root" -ForegroundColor Cyan
if (-not $NoRecurse) { Write-Host "(including subfolders)" -ForegroundColor DarkGray }

function Get-FilesStreaming {
    param([string]$Folder, [bool]$Recurse)

    $opt = [System.IO.SearchOption]::TopDirectoryOnly
    try {
        foreach ($f in [System.IO.Directory]::EnumerateFiles($Folder, "*", $opt)) {
            $f
        }
    } catch [System.UnauthorizedAccessException] {
        Write-Warning "Access denied: $Folder"
    } catch {
        Write-Warning "Could not read $Folder : $($_.Exception.Message)"
    }

    if ($Recurse) {
        try {
            foreach ($sub in [System.IO.Directory]::EnumerateDirectories($Folder)) {
                Get-FilesStreaming -Folder $sub -Recurse $true
            }
        } catch [System.UnauthorizedAccessException] {
            Write-Warning "Access denied: $Folder"
        } catch {
            Write-Warning "Could not list subfolders of $Folder : $($_.Exception.Message)"
        }
    }
}

$total = 0
$byExt = @{}
$byFolder = @{}
$sw = [System.Diagnostics.Stopwatch]::StartNew()

foreach ($file in Get-FilesStreaming -Folder $root -Recurse (-not $NoRecurse)) {
    $total++
    $ext = [System.IO.Path]::GetExtension($file)
    if ([string]::IsNullOrEmpty($ext)) { $ext = "(no extension)" } else { $ext = $ext.ToLowerInvariant() }
    if ($byExt.ContainsKey($ext)) { $byExt[$ext]++ } else { $byExt[$ext] = 1 }

    $folder = [System.IO.Path]::GetDirectoryName($file)
    if ($byFolder.ContainsKey($folder)) { $byFolder[$folder]++ } else { $byFolder[$folder] = 1 }

    if ($total % 10000 -eq 0) {
        Write-Host ("...{0:N0} files so far" -f $total) -ForegroundColor DarkGray
    }
}

$sw.Stop()

Write-Host ""
Write-Host ("Total files: {0:N0}" -f $total) -ForegroundColor Green
Write-Host ("Elapsed: {0:N1}s" -f $sw.Elapsed.TotalSeconds)
Write-Host ""
Write-Host "By extension:" -ForegroundColor Cyan
$byExt.GetEnumerator() | Sort-Object Value -Descending | ForEach-Object {
    "{0,-20} {1,10:N0}" -f $_.Key, $_.Value
}
Write-Host ""
Write-Host "By folder (with folder's last-modified date), sorted by $SortBy (newest/most first):" -ForegroundColor Cyan
$folderRows = foreach ($entry in $byFolder.GetEnumerator()) {
    $modified = [datetime]::MinValue
    try { $modified = [System.IO.Directory]::GetLastWriteTime($entry.Key) } catch {}
    [PSCustomObject]@{ Folder = $entry.Key; Count = $entry.Value; Modified = $modified }
}

if ($SortBy -eq "Date") {
    $sortedRows = $folderRows | Sort-Object -Property Modified -Descending
} else {
    $sortedRows = $folderRows | Sort-Object -Property Count -Descending
}

foreach ($row in $sortedRows) {
    "{0,10:N0}  {1,-16}  {2}" -f $row.Count, $row.Modified.ToString("yyyy-MM-dd HH:mm"), $row.Folder
}
