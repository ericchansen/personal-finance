# Rebuild/start just the review service, then install the on-demand shortcuts for the current Windows user.
param([Parameter(Mandatory)][string]$DataDir)
$ErrorActionPreference = 'Stop'
$data = (Resolve-Path -LiteralPath $DataDir).Path
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
if ($data -eq $repo -or $data.StartsWith($repo + '\', [StringComparison]::OrdinalIgnoreCase)) {
    throw 'The private data directory must be outside the checkout.'
}
$context = docker context show
if ($LASTEXITCODE -or $context -notmatch '^[\w.-]+$') { throw 'Select the local Docker Desktop context.' }
$endpoint = docker context inspect $context --format '{{.Endpoints.docker.Host}}'
if ($LASTEXITCODE -or $endpoint -notlike 'npipe:*') { throw 'Review setup requires a local Docker named pipe.' }
$config = Join-Path $data 'labels\config.json'
$envFile = Join-Path $data 'compose.env'
foreach ($required in @($envFile, $config, (Join-Path $data 'simplefin\local-last-sync.json'), (Join-Path $data 'simplefin\account-map.json'))) {
    if (-not (Test-Path -LiteralPath $required -PathType Leaf)) { throw 'Configure labels and complete the first sync before installing review.' }
}

# Add exactly the source files named by the existing label configuration, not whole export directories.
$settings = Get-Content -Raw -LiteralPath $config | ConvertFrom-Json
$mounts = @()
foreach ($kind in 'descriptionFiles','cardmembers') {
    foreach ($entry in $settings.$kind) {
        $relative = $entry.file.Replace('\','/')
        if ([IO.Path]::IsPathRooted($relative) -or $relative -match '(^|/)\.\.?(/|$)|[:$]' -or
            ($kind -eq 'descriptionFiles' -and $relative -notmatch '\.csv$') -or
            ($kind -eq 'cardmembers' -and $relative -notmatch '\.(qfx|ofx)$')) { throw 'Invalid configured review input. Use a relative export file.' }
        $file = Get-Item -LiteralPath (Join-Path $data $relative) -ErrorAction SilentlyContinue
        if (-not $file -or $file.PSIsContainer) { throw 'A configured review input is missing.' }
        for ($item = $file; $item.FullName -ne $data; $item = Get-Item -LiteralPath (Split-Path -Parent $item.FullName)) {
            if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Review inputs may not traverse a link.' }
        }
        $mounts += @{type='bind'; source=$file.FullName; target="/finance/$relative"; read_only=$true; bind=@{create_host_path=$false}}
    }
}
$legacyMarker = Join-Path $data 'simplefin\local-sync-crashed'
if (Test-Path -LiteralPath $legacyMarker -PathType Leaf) {
    $mounts += @{type='bind'; source=$legacyMarker; target='/finance/simplefin/local-sync-crashed'; read_only=$true; bind=@{create_host_path=$false}}
}
$private = Join-Path $data 'review'
$null = New-Item -ItemType Directory -Force $private
$override = Join-Path $private 'compose.mounts.json'
@{services=@{review=@{volumes=@($mounts | Sort-Object { $_.target } -Unique)}}} |
    ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $override -Encoding utf8
$options = @('--context',$context,'compose','--project-name','wealthfolio','--profile','review','--env-file',$envFile,
             '-f',(Join-Path $repo 'compose.yml'),'-f',$override)
$rendered = docker @options config --format json | ConvertFrom-Json
if ($LASTEXITCODE) { throw 'Invalid private review Compose configuration.' }
$labels = $rendered.services.review.volumes | Where-Object target -eq '/finance/labels'
if ([IO.Path]::GetFullPath($labels.source) -ne (Join-Path $data 'labels') -or
    @($rendered.services.review.ports).Count -ne 1 -or $rendered.services.review.ports[0].host_ip -ne '127.0.0.1') {
    throw 'Review must use the selected private data directory and publish only to loopback.'
}
docker @options up -d --no-deps --build --force-recreate --wait review
if ($LASTEXITCODE) { throw 'Review did not become ready; shortcuts have not been replaced.' }
docker @options exec -T review python -m labeling.service check
if ($LASTEXITCODE) { throw 'Review cannot use the configured private files; shortcuts have not been replaced.' }

$folder = Join-Path $env:LOCALAPPDATA 'HouseholdFinance\launcher'
$null = New-Item -ItemType Directory -Force $folder
$launcher = Join-Path $folder 'open-review.ps1'
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'open-review.ps1') -Destination $launcher -Force
$shell = New-Object -ComObject WScript.Shell
foreach ($location in 'Programs','DesktopDirectory') {
    $link = $shell.CreateShortcut((Join-Path ([Environment]::GetFolderPath($location)) 'Finance review.lnk'))
    $link.TargetPath = (Get-Command powershell.exe).Source
    $link.WorkingDirectory = $folder
    $link.Arguments = "-NoProfile -NonInteractive -WindowStyle Hidden -File `"$launcher`" -Context `"$context`""
    $link.Description = 'Open the private Finance review container on this PC.'
    $link.Save()
}
Write-Output 'Finance review is ready. Open it from Start or the desktop.'
