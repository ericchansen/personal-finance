# Installed on-demand launcher. Never start Docker, change any container, or store the invitation.
param([Parameter(Mandatory)][string]$Context)
$ErrorActionPreference = 'Stop'
try {
    $endpoint = docker context inspect $Context --format '{{.Endpoints.docker.Host}}' 2>$null
    if ($LASTEXITCODE -or $endpoint -notlike 'npipe:*') { throw 'Local Docker context unavailable' }
    $link = docker --context $Context exec wealthfolio-review python -m labeling.service open 2>$null
    if ($LASTEXITCODE -ne 0 -or $link -notmatch '^http://127\.0\.0\.1:[0-9]{1,5}/#open=[A-Za-z0-9_-]{43}$') {
        throw 'Review unavailable'
    }
    Start-Process -FilePath $link
} catch {
    Add-Type -AssemblyName System.Windows.Forms
    [void][Windows.Forms.MessageBox]::Show(
        'Finance review is not available. If Docker Desktop is off, open it and wait, then reopen Finance review. If Docker is already running, check the review service.',
        'Finance review')
    exit 1
}
