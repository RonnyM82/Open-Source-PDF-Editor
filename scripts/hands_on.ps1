# Hands-on test of the PACKAGED app, with real mouse and keyboard input.
#
#   .\scripts\hands_on.ps1                      every scenario
#   .\scripts\hands_on.ps1 -Only edit_quote,window
#   .\scripts\hands_on.ps1 -List                the scenario names
#   .\scripts\hands_on.ps1 -SelfTest            proves a wrong result is caught
#
# IT TAKES OVER THE MOUSE AND KEYBOARD. It refuses to start until nobody has
# used the computer for 10 minutes, and stops at once (exit 2) if somebody
# does, if the screen locks, or if another program's window gets in front.
# It closes only the programs it started.
#
# It tests a fresh copy of the portable build (dist\pdf-editor-portable-*.zip,
# or -Zip, which also takes an unpacked pdf-editor folder), on copies of the
# samples, in a temporary folder. The installed app and its settings are not
# touched. Printing goes to Microsoft Print to PDF.
#
# Development only. The one extra package (comtypes, for finding controls by
# name) comes from scripts\hands_on\requirements.txt into .venv; nothing in src
# imports it and pdf_editor.spec excludes it.
#
# Exit codes: 0 all passed, 1 something failed, 2 stopped before the end.
param(
    [string]$Zip,
    [string[]]$Only = @(),
    [string]$Out,
    [string]$IdleFile,
    [switch]$SelfTest,
    [switch]$List
)
$ErrorActionPreference = "Stop"
$root = Resolve-Path "$PSScriptRoot\.."
$py = Join-Path $root ".venv\Scripts\python.exe"

if (-not $Zip) {
    . "$PSScriptRoot\_version.ps1"
    $Zip = Join-Path $root "dist\pdf-editor-portable-$(Get-AppVersion).zip"
}
if (-not (Test-Path $Zip)) {
    Write-Host "Not found: $Zip. Build it first with scripts\build.ps1."
    exit 1
}

& $py -m pip install --quiet --disable-pip-version-check -r "$PSScriptRoot\hands_on\requirements.txt"
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

$arguments = @("$PSScriptRoot\hands_on\hands_on.py", "--zip", $Zip)
if ($Only) { $arguments += @("--only", ($Only -join ",")) }
if ($Out) { $arguments += @("--out", $Out) }
if ($IdleFile) { $arguments += @("--idle-file", $IdleFile) }
if ($SelfTest) { $arguments += "--self-test" }
if ($List) { $arguments += "--list" }
$env:PYTHONUTF8 = "1"
& $py -u @arguments
exit $LASTEXITCODE
