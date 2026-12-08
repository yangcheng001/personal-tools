param(
    [Parameter(Mandatory = $true)]
    [string]$MarkdownPath,

    [string]$ConfigPath,

    [string]$Webhook,

    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'

if (-not $ConfigPath) {
    $ConfigPath = Join-Path $PSScriptRoot '..\..\config.json'
}

if (-not (Test-Path -LiteralPath $MarkdownPath)) {
    throw "Digest file not found: $MarkdownPath"
}

if (-not $Webhook) {
    $Webhook = $env:DAILY_NEWS_WEBHOOK
}

if (-not $Webhook -and (Test-Path -LiteralPath $ConfigPath)) {
    $config = Get-Content -LiteralPath $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
    $Webhook = $config.webhook_url
}

if (-not $DryRun -and [string]::IsNullOrWhiteSpace($Webhook)) {
    throw "Webhook not configured. Set DAILY_NEWS_WEBHOOK, pass -Webhook, or fill webhook_url in $ConfigPath"
}

$lines = (Get-Content -LiteralPath $MarkdownPath -Raw -Encoding UTF8) -split "`r?`n"

$title = 'AI Daily Digest'
$start = 0
if ($lines.Count -gt 0 -and $lines[0] -match '^#\s+(.+)$') {
    $title = $Matches[1].Trim()
    $start = 1
}

$body = ''
if ($lines.Count -gt $start) {
    $body = (@($lines[$start..($lines.Count - 1)]) -join "`n").Trim()
}
if ([string]::IsNullOrWhiteSpace($body)) {
    throw "Digest content is empty: $MarkdownPath"
}

# Feishu cards have a size limit; split the body into chunks of 2800 chars.
$chunks = New-Object System.Collections.Generic.List[string]
$current = ''
foreach ($line in ($body -split "`n")) {
    if (($current.Length + $line.Length + 1) -gt 2800) {
        if ($current.Trim()) { $chunks.Add($current.TrimEnd()) }
        $current = ''
    }
    $current += $line + "`n"
}
if ($current.Trim()) { $chunks.Add($current.TrimEnd()) }

$elements = New-Object System.Collections.Generic.List[object]
foreach ($chunk in $chunks) {
    $elements.Add([ordered]@{ tag = 'markdown'; content = $chunk })
}

$payload = [ordered]@{
    msg_type = 'interactive'
    card     = [ordered]@{
        config   = [ordered]@{ wide_screen_mode = $true }
        header   = [ordered]@{
            template = 'blue'
            title    = [ordered]@{ tag = 'plain_text'; content = $title }
        }
        elements = $elements
    }
} | ConvertTo-Json -Depth 12 -Compress

if ($DryRun) {
    Write-Output $payload
    Write-Output "DryRun OK: $title, $($chunks.Count) chunk(s), $($payload.Length) chars"
    return
}

$bytes = [System.Text.Encoding]::UTF8.GetBytes($payload)
$resp = Invoke-RestMethod -Uri $Webhook -Method Post -ContentType 'application/json; charset=utf-8' -Body $bytes

if ($resp.code -ne 0) {
    throw "Feishu push failed: code=$($resp.code) msg=$($resp.msg)"
}

Write-Output "Pushed OK: $title ($($chunks.Count) chunk(s))"
