# Build the Android APK in Docker (Windows, Docker Desktop). Output: android\dist\
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
docker compose run --rm --build apk
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
