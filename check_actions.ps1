param(
    [ValidateRange(1, 100)][int]$Limit = 5,
    [long]$RunId,
    [string]$Workflow,
    [string]$HeadSha,
    [switch]$Wait,
    [ValidateRange(5, 300)][int]$PollSeconds = 15,
    [ValidateRange(10, 3600)][int]$TimeoutSeconds = 900,
    [switch]$Json
)
$ErrorActionPreference = 'Stop'
if ($HeadSha -and $HeadSha -notmatch '^[0-9a-fA-F]{7,40}$') { throw "Invalid HeadSha: $HeadSha" }

function Get-GitHubToken {
    foreach ($val in @($env:FOREIGN_CARDS_GITHUB_ACTIONS_PAT, [Environment]::GetEnvironmentVariable('FOREIGN_CARDS_GITHUB_ACTIONS_PAT', 'User'))) {
        if (-not [string]::IsNullOrWhiteSpace($val)) { return $val.Trim() }
    }
    $envFile = Join-Path $PSScriptRoot '.env'
    if (Test-Path $envFile) {
        foreach ($line in Get-Content $envFile) {
            if ($line -match '^\s*FOREIGN_CARDS_GITHUB_ACTIONS_PAT\s*=\s*(.+?)\s*$') {
                $val = $Matches[1].Trim('"', "'", ' ')
                if (-not [string]::IsNullOrWhiteSpace($val)) { return $val }
            }
        }
    }
    throw "FOREIGN_CARDS_GITHUB_ACTIONS_PAT is not set in environment or .env"
}

function Get-GitHubRepo {
    $remote = (git -C $PSScriptRoot remote get-url origin 2>$null)
    if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($remote)) { throw "Failed to read git 'origin' remote" }
    if ($remote.Trim() -match 'github\.com[:/]([^/]+/[^/.]+?)(?:\.git)?$') { return $Matches[1] }
    throw "Origin remote is not a GitHub repository: $remote"
}

$token = Get-GitHubToken
$repo = Get-GitHubRepo
$headers = @{
    Authorization          = "Bearer $token"
    Accept                 = "application/vnd.github+json"
    "X-GitHub-Api-Version" = "2022-11-28"
    "User-Agent"           = "ForeignCards-Actions-Check"
}

function Get-WorkflowRuns([int]$Count) {
    $uri = if ([string]::IsNullOrWhiteSpace($Workflow)) { "https://api.github.com/repos/$repo/actions/runs?per_page=$Count" } else { "https://api.github.com/repos/$repo/actions/workflows/$Workflow/runs?per_page=$Count" }
    return (Invoke-RestMethod -Uri $uri -Headers $headers).workflow_runs
}

$run = $null
if ($Wait) {
    $timer = [System.Diagnostics.Stopwatch]::StartNew()
    if ($RunId -le 0) {
        $appearDeadline = if ($HeadSha) { 45 } else { 0 }
        while ($true) {
            $runs = Get-WorkflowRuns 10
            $match = if ($HeadSha) { $runs | Where-Object { $_.head_sha -like "$HeadSha*" } | Select-Object -First 1 } else { $runs | Select-Object -First 1 }
            if ($match) { $RunId = [long]$match.id; break }
            if ($timer.Elapsed.TotalSeconds -ge $appearDeadline) {
                $target = if ($HeadSha) { "commit $HeadSha" } else { "workflow" }
                throw "No workflow run found for $target within ${appearDeadline}s"
            }
            Start-Sleep -Seconds ([Math]::Min($PollSeconds, 5))
        }
    }
    $lastStatus = $null
    while ($true) {
        $run = Invoke-RestMethod -Uri "https://api.github.com/repos/$repo/actions/runs/$RunId" -Headers $headers
        if (-not $Json -and $run.status -ne $lastStatus) {
            Write-Host "[$(Get-Date -Format 'HH:mm:ss')] Run $RunId ($($run.name)): $($run.status)"
            $lastStatus = $run.status
        }
        if ($run.status -eq 'completed') { break }
        if ($timer.Elapsed.TotalSeconds -ge $TimeoutSeconds) { throw "Timed out after ${TimeoutSeconds}s waiting for run $RunId (status: $($run.status))" }
        Start-Sleep -Seconds $PollSeconds
    }
}

if ($RunId -gt 0) {
    if (-not $run) { $run = Invoke-RestMethod -Uri "https://api.github.com/repos/$repo/actions/runs/$RunId" -Headers $headers }
    $jobs = Invoke-RestMethod -Uri "https://api.github.com/repos/$repo/actions/runs/$RunId/jobs?per_page=100" -Headers $headers
    if ($Json) { [PSCustomObject]@{ run = $run; jobs = $jobs.jobs } | ConvertTo-Json -Depth 10; if ($Wait -and $run.conclusion -ne 'success') { exit 1 }; return }
    $run | Select-Object id, name, status, conclusion, head_branch, head_sha, event, created_at, updated_at, html_url | Format-List | Out-Host
    foreach ($job in $jobs.jobs) {
        Write-Host "Job: $($job.name) [$($job.status) / $($job.conclusion)]"
        $job.steps | Select-Object number, name, status, conclusion | Format-Table -AutoSize | Out-Host
    }
    if ($Wait -and $run.conclusion -ne 'success') { exit 1 }
    return
}

$runs = Get-WorkflowRuns $Limit
if ($HeadSha) { $runs = @($runs | Where-Object { $_.head_sha -like "$HeadSha*" }) }
if ($Json) { [PSCustomObject]@{ workflow_runs = $runs } | ConvertTo-Json -Depth 10; return }
$runs | Select-Object id, name, status, conclusion, head_branch, @{ N = 'sha'; E = { $_.head_sha.Substring(0, 7) } }, event, created_at | Format-Table -AutoSize
