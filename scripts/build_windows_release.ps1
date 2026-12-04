[CmdletBinding()]
param(
    [ValidateSet("Build", "Package", "All")]
    [string]$Mode = "All",

    [string]$ArtifactVersion = "",

    [string]$PythonCommand = "python"
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RepositoryRoot = [System.IO.Path]::GetFullPath(
    (Join-Path $PSScriptRoot "..")
)
$BuildRoot = Join-Path $RepositoryRoot "build/windows-release"
$PyInstallerWorkRoot = Join-Path $BuildRoot "pyinstaller-work"
$PyInstallerDistRoot = Join-Path $BuildRoot "pyinstaller-dist"
$DependencyManifest = Join-Path $BuildRoot "DEPENDENCIES.txt"
$Executable = Join-Path $PyInstallerDistRoot "CodebeamerAutomationSuite.exe"
$ReleaseRoot = Join-Path $RepositoryRoot "release-artifacts"
$VersionFile = Join-Path $RepositoryRoot "VERSION"
$SpecFile = Join-Path $RepositoryRoot "packaging/CodebeamerAutomationSuite.spec"

function Assert-RepositoryChildPath {
    param([Parameter(Mandatory = $true)][string]$Path)

    $fullPath = [System.IO.Path]::GetFullPath($Path)
    $separatorCharacters = [char[]]@(
        [System.IO.Path]::DirectorySeparatorChar,
        [System.IO.Path]::AltDirectorySeparatorChar
    )
    $repositoryPrefix = $RepositoryRoot.TrimEnd($separatorCharacters) + `
        [System.IO.Path]::DirectorySeparatorChar
    if (-not $fullPath.StartsWith(
        $repositoryPrefix,
        [System.StringComparison]::OrdinalIgnoreCase
    )) {
        throw "Refusing to modify a path outside the repository: $fullPath"
    }
}

function Remove-BuildDirectory {
    param([Parameter(Mandatory = $true)][string]$Path)

    Assert-RepositoryChildPath -Path $Path
    if (Test-Path -LiteralPath $Path) {
        Remove-Item -LiteralPath $Path -Recurse -Force
    }
}

function Invoke-Python {
    param([Parameter(Mandatory = $true)][string[]]$Arguments)

    & $PythonCommand @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "Python command failed with exit code $LASTEXITCODE."
    }
}

function Build-Application {
    if ($env:OS -ne "Windows_NT") {
        throw "Windows release builds must run on Windows."
    }
    if (-not (Test-Path -LiteralPath $VersionFile -PathType Leaf)) {
        throw "VERSION file is missing: $VersionFile"
    }

    Remove-BuildDirectory -Path $BuildRoot
    New-Item -ItemType Directory -Path $BuildRoot -Force | Out-Null

    $freezeOutput = & $PythonCommand -m pip freeze --all
    if ($LASTEXITCODE -ne 0) {
        throw "Unable to collect the dependency manifest."
    }
    $freezeOutput | Sort-Object | Set-Content -LiteralPath $DependencyManifest -Encoding utf8NoBOM
    # Only the EXE is shipped, so keep the transitive dependency list in the build log.
    Write-Host "Build dependencies (pip freeze --all):"
    $freezeOutput | Sort-Object | ForEach-Object { Write-Host "  $_" }

    Invoke-Python -Arguments @(
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--workpath",
        $PyInstallerWorkRoot,
        "--distpath",
        $PyInstallerDistRoot,
        $SpecFile
    )

    if (-not (Test-Path -LiteralPath $Executable -PathType Leaf)) {
        throw "PyInstaller did not create the expected onefile executable: $Executable"
    }
    # A onefile build leaves only the EXE in dist; anything else means the spec fell back to onedir.
    $distEntries = @(Get-ChildItem -LiteralPath $PyInstallerDistRoot -Force)
    if ($distEntries.Count -ne 1) {
        throw "PyInstaller dist must contain only the onefile executable."
    }
}

function Package-Application {
    $version = (Get-Content -LiteralPath $VersionFile -Raw).Trim()
    if ($version -notmatch "^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$") {
        throw "VERSION must contain an X.Y.Z version."
    }
    $effectiveArtifactVersion = $ArtifactVersion
    if ([string]::IsNullOrWhiteSpace($effectiveArtifactVersion)) {
        $effectiveArtifactVersion = "v$version"
    }
    if ($effectiveArtifactVersion -notmatch "^(v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(-rc\.(0|[1-9][0-9]*))?|dev-[0-9a-f]{7,40})$") {
        throw "ArtifactVersion must be a supported release tag or dev-<commit>."
    }
    if ($effectiveArtifactVersion.StartsWith("v", [System.StringComparison]::Ordinal)) {
        Invoke-Python -Arguments @(
            (Join-Path $RepositoryRoot "scripts/release_metadata.py"),
            "validate-tag",
            "--tag",
            $effectiveArtifactVersion,
            "--version-file",
            $VersionFile
        )
    }

    if (-not (Test-Path -LiteralPath $Executable -PathType Leaf)) {
        throw "Build output is missing: $Executable"
    }

    Remove-BuildDirectory -Path $ReleaseRoot
    New-Item -ItemType Directory -Path $ReleaseRoot -Force | Out-Null

    $exeName = "Codebeamer-Automation-Suite-$effectiveArtifactVersion-windows-x64.exe"
    $exePath = Join-Path $ReleaseRoot $exeName
    Copy-Item -LiteralPath $Executable -Destination $exePath

    $checksum = (Get-FileHash -LiteralPath $exePath -Algorithm SHA256).Hash.ToLowerInvariant()
    "$checksum  $exeName" | Set-Content `
        -LiteralPath (Join-Path $ReleaseRoot "SHA256SUMS.txt") `
        -Encoding ascii

    Write-Host "Created onefile release: $exePath"
}

if ($Mode -eq "Build" -or $Mode -eq "All") {
    Build-Application
}
if ($Mode -eq "Package" -or $Mode -eq "All") {
    Package-Application
}
