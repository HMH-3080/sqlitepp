param(
    [string]$LibDir = $env:SQLPP_LIB_DIR
)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
if (-not $LibDir) { $LibDir = (Get-Location).Path }
function Find-One($name) {
    $p = Join-Path $LibDir $name
    if (Test-Path $p) { return (Get-Item $p) }
    $hit = Get-ChildItem $LibDir -Filter $name -File -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($hit) { return $hit }
    throw "$name not found under $LibDir"
}
$imp = $null
foreach ($cand in @("libsqlpp.lib", "sqlpp.lib")) {
    try { $imp = Find-One $cand; break } catch {}
}
if (-not $imp) { throw "libsqlpp.lib/sqlpp.lib not found under $LibDir" }
$dll = $null
foreach ($cand in @("libsqlpp.dll", "sqlpp.dll")) {
    try { $dll = Find-One $cand; break } catch {}
}
if (-not $dll) { throw "libsqlpp.dll/sqlpp.dll not found under $LibDir" }
New-Item -ItemType Directory -Force -Path (Join-Path $PSScriptRoot "build") | Out-Null
Copy-Item $imp.FullName (Join-Path $PSScriptRoot "libsqlpp.lib") -Force
Push-Location $PSScriptRoot
try {
    npx --yes node-gyp rebuild --directory .
    if ($LASTEXITCODE -ne 0) { throw "node-gyp rebuild failed" }
} finally {
    Pop-Location
}
$release = Join-Path $PSScriptRoot "build\Release"
Copy-Item $dll.FullName (Join-Path $release $dll.Name) -Force
Write-Host "built $release\sqlpp.node with $($dll.Name)"
