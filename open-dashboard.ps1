param(
    [Parameter(Mandatory = $true)]
    [string]$Url
)

$ready = $false
$serverSeen = $false
$deadline = (Get-Date).AddMinutes(5)
$port = ([System.Uri]$Url).Port

# Keep waiting while the launched uvicorn process is alive. The initial
# deadline only prevents a hidden watcher from being orphaned on early failure.
while ($true) {
    try {
        $response = Invoke-WebRequest -UseBasicParsing -Uri "$Url/api/state" -TimeoutSec 1
        if ($response.StatusCode -eq 200) {
            $ready = $true
            break
        }
    } catch {
    }

    $server = Get-CimInstance Win32_Process | Where-Object {
        $_.CommandLine -match 'uvicorn' -and
        $_.CommandLine -match 'server:app' -and
        $_.CommandLine -match [string]$port
    }
    if ($server) {
        $serverSeen = $true
    } elseif ($serverSeen -or (Get-Date) -gt $deadline) {
        break
    }
    Start-Sleep -Milliseconds 500
}

if ($ready) {
    Start-Process $Url
}
