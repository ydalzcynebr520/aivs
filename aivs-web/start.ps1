[CmdletBinding()]
param(
    [ValidateRange(0, 65535)]
    [int]$Port = 8787,
    [string]$Python
)

$ErrorActionPreference = 'Stop'

function Find-PythonApplication {
    param([string]$Name)

    if ($Name -match '[\\/]') {
        Get-Item -LiteralPath $Name -ErrorAction SilentlyContinue |
            Where-Object { $_ -is [System.IO.FileInfo] } |
            Select-Object -ExpandProperty FullName
    } else {
        Get-Command -Name ([WildcardPattern]::Escape($Name)) -CommandType Application -All -ErrorAction SilentlyContinue |
            Select-Object -ExpandProperty Source
    }
}

function Get-RegisteredPythonPath {
    foreach ($hive in 'CurrentUser', 'LocalMachine') {
        foreach ($view in 'Registry64', 'Registry32') {
            try {
                $baseKey = [Microsoft.Win32.RegistryKey]::OpenBaseKey($hive, $view)
                try {
                    $pythonCore = $baseKey.OpenSubKey('SOFTWARE\Python\PythonCore')
                    if (-not $pythonCore) { continue }
                    try {
                        foreach ($tag in $pythonCore.GetSubKeyNames()) {
                            try {
                                $install = $pythonCore.OpenSubKey("$tag\InstallPath")
                                if (-not $install) { continue }
                                try {
                                    $executable = $install.GetValue('ExecutablePath')
                                    if ($executable -is [string] -and $executable) { $executable }
                                    $directory = $install.GetValue('')
                                    if ($directory -is [string] -and $directory) {
                                        [System.IO.Path]::Combine($directory, 'python.exe')
                                    }
                                } finally { $install.Dispose() }
                            } catch { continue }
                        }
                    } finally { $pythonCore.Dispose() }
                } finally { $baseKey.Dispose() }
            } catch { continue }
        }
    }
}

function Get-PythonCandidate {
    param([string]$Explicit)

    if ($Explicit) {
        Find-PythonApplication $Explicit | ForEach-Object { @{ Path = $_; Arguments = @() } }
        return
    }

    if ($env:LX04_WEB_PYTHON) {
        Find-PythonApplication $env:LX04_WEB_PYTHON | ForEach-Object { @{ Path = $_; Arguments = @() } }
    }
    foreach ($name in 'python', 'python3') {
        Find-PythonApplication $name | ForEach-Object { @{ Path = $_; Arguments = @() } }
    }
    Find-PythonApplication 'py' | ForEach-Object { @{ Path = $_; Arguments = @('-3') } }

    $installRoots = @(
        if ($env:LOCALAPPDATA) { Join-Path $env:LOCALAPPDATA 'Programs\Python' }
        'C:\'
        $env:ProgramFiles
        $env:ProgramW6432
        ${env:ProgramFiles(x86)}
    )
    foreach ($root in $installRoots) {
        if ($root) {
            $pattern = Join-Path $root 'Python3*\python.exe'
            Get-ChildItem -Path $pattern -File -ErrorAction SilentlyContinue |
                ForEach-Object { @{ Path = $_.FullName; Arguments = @() } }
        }
    }
    Get-RegisteredPythonPath | ForEach-Object { @{ Path = $_; Arguments = @() } }
    if ($env:LOCALAPPDATA) {
        $pattern = Join-Path $env:LOCALAPPDATA 'Doubao\User Data\sandbox_runtime\bases\*\python\python.exe'
        Get-ChildItem -Path $pattern -File -ErrorAction SilentlyContinue |
            ForEach-Object { @{ Path = $_.FullName; Arguments = @() } }
    }
}

function Test-PythonCandidate {
    param([hashtable]$Candidate)

    if (-not (Test-Path -LiteralPath $Candidate.Path -PathType Leaf -ErrorAction SilentlyContinue)) { return $false }
    $ErrorActionPreference = 'Continue'
    $candidateArgs = $Candidate.Arguments
    $global:LASTEXITCODE = 1
    $probe = 'import sys; sys.version_info >= (3, 11) or sys.exit(1); import requests; print(''LX04_WEB_PYTHON_OK'')'
    try {
        $output = & $Candidate.Path @candidateArgs -B -c $probe 2>$null
        return ($global:LASTEXITCODE -eq 0 -and $output -contains 'LX04_WEB_PYTHON_OK')
    } catch {
        return $false
    }
}

$seen = @{}
$interpreter = Get-PythonCandidate $Python | Where-Object {
    $key = $_.Path + '|' + ($_.Arguments -join ' ')
    if (-not $seen.ContainsKey($key)) {
        $seen[$key] = $true
        Test-PythonCandidate $_
    }
} | Select-Object -First 1

if (-not $interpreter) {
    if ($Python) { [Console]::Error.WriteLine('The interpreter specified with -Python could not be used.') }
    [Console]::Error.WriteLine('No usable Python interpreter found. Install Python 3.11 or newer and requests, or use -Python to specify a compatible python.exe.')
    exit 1
}

$pythonArgs = $interpreter.Arguments
Write-Host (('Using Python: ' + $interpreter.Path + ' ' + ($pythonArgs -join ' ')).TrimEnd())
$script = Join-Path -Path $PSScriptRoot -ChildPath 'server.py'
& $interpreter.Path @pythonArgs -B $script --port $Port
exit $LASTEXITCODE
