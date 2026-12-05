# Ensure local benchmark/test traffic bypasses shell HTTP/HTTPS proxies
$required = @("127.0.0.1", "localhost", "::1")
$existing = @()
if ($env:NO_PROXY) {
    $existing = $env:NO_PROXY -split "," | ForEach-Object { $_.Trim() } | Where-Object { $_ }
}
$merged = @($existing + $required | Select-Object -Unique) -join ","
$env:NO_PROXY = $merged
$env:no_proxy = $merged
