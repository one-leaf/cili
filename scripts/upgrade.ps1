# Cili Agent upgrade tool
# Downloads the latest code package and applies it immediately (extract + overwrite).
# Pure PowerShell on purpose: this path must also work when the bundled Python or the
# dependency environment is broken (that is often exactly why an upgrade is needed),
# so it never calls into Python. The built-in Python apply path (backup + rollback)
# stays as the fallback: on failure the package is kept in the project root and
# start.ps1 retries it on the next start.
# data/ and workspace directories are never overwritten or pruned.

param(
    [string]$ProjectRoot = ""
)

[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$ErrorActionPreference = "Stop"

Write-Host "========================================" -ForegroundColor Cyan
Write-Host "  Cili Agent Upgrade Tool" -ForegroundColor Cyan
Write-Host "========================================" -ForegroundColor Cyan
Write-Host ""

# ==================== Switch to project root ====================

if (-not $ProjectRoot) {
    $ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
} else {
    $ProjectRoot = (Resolve-Path $ProjectRoot).Path
}
Set-Location $ProjectRoot
Write-Host "[INFO] Working directory: $(Get-Location)" -ForegroundColor Gray
Write-Host ""

# ==================== Exclude list ====================
# Top-level directories that hold local data: never overwritten, never pruned.
# Workspace directories configured directly under the project root are included
# (same rule as _current_exclude_dirs in core/platform/updater.py).

function Get-ProjectChildDirName {
    # Top-level directory name when the path resolves to a direct child of the
    # project root; $null otherwise.
    param([string]$PathValue)
    if (-not $PathValue) { return $null }
    $full = $PathValue
    if (-not [System.IO.Path]::IsPathRooted($full)) {
        $full = Join-Path $ProjectRoot $full
    }
    try { $full = [System.IO.Path]::GetFullPath($full) } catch { return $null }
    $full = $full.TrimEnd('\', '/')
    if ($full -match '^[A-Za-z]:$') { return $null }  # drive root: Split-Path throws
    $parent = Split-Path -Parent $full
    if (-not $parent) { return $null }
    if ([System.IO.Path]::GetFullPath($parent) -ieq [System.IO.Path]::GetFullPath($ProjectRoot)) {
        return (Split-Path -Leaf $full)
    }
    return $null
}

$excludeTop = New-Object 'System.Collections.Generic.HashSet[string]' ([System.StringComparer]::OrdinalIgnoreCase)
foreach ($name in @('data', 'workspace', 'workspaces', '.git')) { [void]$excludeTop.Add($name) }

$settingFile = Join-Path $ProjectRoot 'setting.json'
if (Test-Path -LiteralPath $settingFile) {
    try {
        $cfg = Get-Content -LiteralPath $settingFile -Raw -Encoding UTF8 | ConvertFrom-Json
        $name = Get-ProjectChildDirName ([string]$cfg.workspaces.root)
        if ($name) { [void]$excludeTop.Add($name) }
    } catch {
        Write-Host "[WARN] Could not read setting.json (workspace root not excluded): $($_.Exception.Message)" -ForegroundColor Yellow
    }
}

$wsIndex = Join-Path $ProjectRoot 'data\cili\workspaces.json'
if (Test-Path -LiteralPath $wsIndex) {
    try {
        $parsed = Get-Content -LiteralPath $wsIndex -Raw -Encoding UTF8 | ConvertFrom-Json
        # PS 5.1 returns a JSON array as a single object (no unrolling): iterating
        # it directly yields one record whose .directory is the whole array.
        $entries = if ($parsed -is [System.Array]) { $parsed } else { @($parsed) }
        foreach ($entry in $entries) {
            $name = Get-ProjectChildDirName ([string]$entry.directory)
            if ($name) { [void]$excludeTop.Add($name) }
        }
    } catch {
        Write-Host "[WARN] Could not read data/cili/workspaces.json: $($_.Exception.Message)" -ForegroundColor Yellow
    }
}

Write-Host "[INFO] Preserved top-level: $((@($excludeTop) | Sort-Object) -join ', ')" -ForegroundColor Gray
Write-Host ""

# ==================== Download upgrade zip ====================
# The package is stored in the project root, matching get_upgrade_zip_path()
# in core/platform/updater.py.

Write-Host "[DOWNLOAD] Downloading the latest upgrade package..." -ForegroundColor Cyan

$destZip = Join-Path $ProjectRoot "cili-update.zip"
$stageZip = "$destZip.new"

# Download using BITS (has progress bar)
Import-Module BitsTransfer -ErrorAction SilentlyContinue

$urls = @(
    'https://ghfast.top/https://github.com/one-leaf/cili/archive/refs/heads/main.zip',
    'https://ghproxy.net/https://github.com/one-leaf/cili/archive/refs/heads/main.zip',
    'https://gh-proxy.com/https://github.com/one-leaf/cili/archive/refs/heads/main.zip',
    'https://github.com/one-leaf/cili/archive/refs/heads/main.zip'
)

$downloaded = $false
foreach ($url in $urls) {
    try {
        Write-Host "  Trying: $url" -ForegroundColor Cyan
        # Download to a staging name: a package left by an earlier failed run is the
        # startup fallback and must survive a failed download attempt.
        if (Test-Path $stageZip) { Remove-Item $stageZip -Force }
        Start-BitsTransfer -Source $url -Destination $stageZip -DisplayName 'Downloading' -ErrorAction Stop
        if ((Test-Path $stageZip) -and ((Get-Item $stageZip).Length -gt 1024)) {
            # Validate it's actually a zip file (PK header magic bytes)
            $bytes = [System.IO.File]::ReadAllBytes($stageZip)[0..3]
            if ($bytes[0] -eq 0x50 -and $bytes[1] -eq 0x4B) {
                Write-Host "  OK! Size: $([math]::Round((Get-Item $stageZip).Length/1KB)) KB" -ForegroundColor Green
                Move-Item -LiteralPath $stageZip -Destination $destZip -Force
                $downloaded = $true
                break
            } else {
                Write-Host "  Invalid file (not a zip)" -ForegroundColor Yellow
                Remove-Item $stageZip -Force
            }
        }
    } catch {
        Write-Host "  Failed: $_" -ForegroundColor Yellow
        if (Test-Path $stageZip) { Remove-Item $stageZip -Force }
    }
}

if (-not $downloaded) {
    Write-Host "[ERROR] Download failed" -ForegroundColor Red
    Write-Host ""
    Write-Host "Check your network connection or use a VPN" -ForegroundColor Yellow
    Write-Host ""
    Read-Host "Press Enter to exit"
    exit 1
}

# ==================== Helpers ====================

# Content comparison: size first, then MD5. Unchanged files are not rewritten,
# matching _copy_tree in core/platform/upgrade_archive.py.
function Test-SameFileContent {
    param([string]$Source, [string]$Target)
    try {
        if ((Get-Item -LiteralPath $Source).Length -ne (Get-Item -LiteralPath $Target).Length) {
            return $false
        }
        $md5 = [System.Security.Cryptography.MD5]::Create()
        try {
            $result = @()
            foreach ($p in @($Source, $Target)) {
                $stream = [System.IO.File]::OpenRead($p)
                try { $result += [System.BitConverter]::ToString($md5.ComputeHash($stream)) }
                finally { $stream.Dispose() }
            }
            return ($result[0] -eq $result[1])
        } finally { $md5.Dispose() }
    } catch {
        return $false
    }
}

# Delete entries under DstDir that the new package no longer contains (shared code
# directories only; mirrors _prune_stale_files). Directories named .git are kept at
# any depth, and failures are reported but do not abort the upgrade.
function Remove-StaleEntries {
    param([string]$DstDir, [string]$SrcDir)
    Get-ChildItem -LiteralPath $DstDir -Force -ErrorAction SilentlyContinue | ForEach-Object {
        if ($_.Name -eq '.git') { return }
        $srcItem = Join-Path $SrcDir $_.Name
        if (-not (Test-Path -LiteralPath $srcItem)) {
            try {
                Remove-Item -LiteralPath $_.FullName -Recurse -Force -ErrorAction Stop
                $script:staleCount++
                $relPath = $_.FullName.Substring($ProjectRoot.Length + 1)
                Write-Host "  [-] $relPath" -ForegroundColor Yellow
            } catch {
                Write-Host "  [warn] Could not remove $($_.FullName): $($_.Exception.Message)" -ForegroundColor Yellow
            }
        } elseif ($_.PSIsContainer) {
            Remove-StaleEntries $_.FullName $srcItem
        }
    }
}

$script:newCount = 0
$script:updateCount = 0
$script:skipCount = 0
$script:staleCount = 0
$script:copyFailures = New-Object System.Collections.ArrayList

function Copy-PackageFile {
    param([System.IO.FileInfo]$File, [string]$BaseDir)
    $rel = $File.FullName.Substring($BaseDir.Length + 1)
    $target = Join-Path $ProjectRoot $rel
    try {
        $targetDir = Split-Path -Parent $target
        if (-not (Test-Path -LiteralPath $targetDir)) {
            New-Item -ItemType Directory -Path $targetDir -Force | Out-Null
        }
        if (Test-Path -LiteralPath $target -PathType Container) {
            throw "target path is a directory"
        } elseif (Test-Path -LiteralPath $target) {
            if (Test-SameFileContent $File.FullName $target) {
                $script:skipCount++
                return
            }
            $script:updateCount++
            Write-Host "  [~] $rel" -ForegroundColor Yellow
        } else {
            $script:newCount++
            Write-Host "  [+] $rel" -ForegroundColor Green
        }
        Copy-Item -LiteralPath $File.FullName -Destination $target -Force -ErrorAction Stop
    } catch {
        [void]$script:copyFailures.Add("$rel ($($_.Exception.Message))")
        Write-Host "  [warn] Could not write ${rel}: $($_.Exception.Message)" -ForegroundColor Yellow
    }
}

# ==================== Extract + apply ====================

$tempExtract = Join-Path $env:TEMP ("cili-upgrade-" + [guid]::NewGuid().ToString("N"))
try {
    Write-Host "[EXTRACT] Extracting the upgrade package..." -ForegroundColor Cyan
    try {
        Expand-Archive -Path $destZip -DestinationPath $tempExtract -Force -ErrorAction Stop
    } catch {
        throw "Extraction failed: $($_.Exception.Message)"
    }

    # GitHub archive root: <repo>-<branch>/ (or <repo>/<sha>/ after a rename)
    $extractedDir = Get-ChildItem -LiteralPath $tempExtract -Directory |
        Where-Object { Test-Path -LiteralPath (Join-Path $_.FullName 'main.py') } |
        Select-Object -First 1
    if (-not $extractedDir) {
        throw "No cili source directory found in the extracted package"
    }

    Write-Host "[UPDATE] Applying files..." -ForegroundColor Cyan

    # Skip excluded top-level dirs and .git at any depth
    $packageFiles = @(Get-ChildItem -LiteralPath $extractedDir.FullName -Recurse -File -Force |
        Where-Object {
            $rel = $_.FullName.Substring($extractedDir.FullName.Length + 1)
            $parts = $rel.Split([System.IO.Path]::DirectorySeparatorChar)
            (-not $excludeTop.Contains($parts[0])) -and ($parts -notcontains '.git')
        })

    # scripts/ is copied last: the running .cmd/.ps1 files are touched only after
    # everything else is in place.
    foreach ($f in $packageFiles) {
        $rel = $f.FullName.Substring($extractedDir.FullName.Length + 1)
        if ($rel.Split([System.IO.Path]::DirectorySeparatorChar)[0] -ne 'scripts') {
            Copy-PackageFile $f $extractedDir.FullName
        }
    }
    foreach ($f in $packageFiles) {
        $rel = $f.FullName.Substring($extractedDir.FullName.Length + 1)
        if ($rel.Split([System.IO.Path]::DirectorySeparatorChar)[0] -eq 'scripts') {
            Copy-PackageFile $f $extractedDir.FullName
        }
    }

    # ==================== Cleanup stale entries ====================

    Write-Host ""
    Write-Host "[CLEANUP] Removing files that the new version no longer ships..." -ForegroundColor Cyan

    Get-ChildItem -LiteralPath $extractedDir.FullName -Directory -Force | ForEach-Object {
        if ($_.Name -eq '.git' -or $excludeTop.Contains($_.Name)) { return }
        $dstDir = Join-Path $ProjectRoot $_.Name
        if (Test-Path -LiteralPath $dstDir -PathType Container) {
            Remove-StaleEntries $dstDir $_.FullName
        }
    }
    Write-Host "  [INFO] Removed $script:staleCount stale entries" -ForegroundColor Gray

    # ==================== Verify ====================

    $missing = @()
    foreach ($f in $packageFiles) {
        $rel = $f.FullName.Substring($extractedDir.FullName.Length + 1)
        if (-not (Test-Path -LiteralPath (Join-Path $ProjectRoot $rel))) {
            $missing += $rel
            if ($missing.Count -ge 10) { break }
        }
    }
    if ($missing.Count -gt 0 -or $script:copyFailures.Count -gt 0) {
        $detail = @()
        if ($missing.Count -gt 0) { $detail += "missing: $($missing -join ', ')" }
        if ($script:copyFailures.Count -gt 0) {
            $detail += "failed: $(($script:copyFailures | Select-Object -First 10) -join '; ')"
        }
        throw "Overwrite incomplete ($($detail -join ' | '))"
    }
} catch {
    Write-Host ""
    Write-Host "[ERROR] $($_.Exception.Message)" -ForegroundColor Red
    Write-Host "The upgrade package was kept: $destZip" -ForegroundColor Yellow
    Write-Host "Restarting the service (start.cmd) retries it with the built-in apply path (backup + rollback)." -ForegroundColor Yellow
    Write-Host ""
    Read-Host "Press Enter to exit"
    exit 1
} finally {
    if (Test-Path -LiteralPath $tempExtract) {
        Remove-Item -LiteralPath $tempExtract -Recurse -Force -ErrorAction SilentlyContinue
    }
}

# ==================== Done ====================
# The package is deleted only after a complete, verified overwrite: start.ps1 then
# finds nothing to apply, and a leftover package can never re-apply at startup.

try {
    Remove-Item -LiteralPath $destZip -Force -ErrorAction Stop
} catch {
    Write-Host "[WARN] Could not delete $destZip; the next start re-applies it (same version)" -ForegroundColor Yellow
}

Write-Host ""
Write-Host "[INFO] Files: $script:newCount added, $script:updateCount updated, $script:skipCount unchanged" -ForegroundColor Gray
Write-Host "  [+] added  [~] updated  [-] stale removed" -ForegroundColor Gray
Write-Host ""
Write-Host "========================================" -ForegroundColor Green
Write-Host "  [OK] Upgrade applied!" -ForegroundColor Green
Write-Host "========================================" -ForegroundColor Green
Write-Host ""
Write-Host "Notes:" -ForegroundColor Cyan
Write-Host "  - data/ and workspace directories were preserved"
Write-Host "  - Restart the service (close the start.cmd window and run it again) to load the new code"
Write-Host ""
Read-Host "Press Enter to exit"
