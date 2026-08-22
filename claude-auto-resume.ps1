param(
    [string]$prompt = "continue",
    [switch]$c
)
Write-Host "Starting Claude Auto-Resume Monitor..." -ForegroundColor Cyan
while ($true) {
    # Check current status
    $output = claude -p "check" 2>&1
    if ($output -match "limit reached|resets (?<time>.*)") {
        $resetTime = $Matches['time']
        Write-Host "Rate limit active. Resets at: $resetTime" -ForegroundColor Yellow
        Write-Host "Waiting 5 minutes before checking again..." -ForegroundColor Gray
        Start-Sleep -Seconds 300
    } else {
        Write-Host "Limit cleared! Resuming Claude session..." -ForegroundColor Green
        if ($c) {
            claude -c -p $prompt
        } else {
            claude -p $prompt
        }
        break
    }
}
