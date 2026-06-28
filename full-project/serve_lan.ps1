param(
  [int]$Port = 8766,
  [string]$Root = (Get-Location).Path
)

$rootFull = [IO.Path]::GetFullPath($Root)
$listener = New-Object System.Net.Sockets.TcpListener([Net.IPAddress]::Any, $Port)
$listener.Start()
Write-Host "Serving $rootFull on 0.0.0.0:$Port"

function Get-TypeForPath([string]$Path) {
  switch ([IO.Path]::GetExtension($Path).ToLowerInvariant()) {
    ".html" { "text/html; charset=utf-8"; break }
    ".csv" { "text/csv; charset=utf-8"; break }
    ".txt" { "text/plain; charset=utf-8"; break }
    ".js" { "text/javascript; charset=utf-8"; break }
    ".css" { "text/css; charset=utf-8"; break }
    ".jpg" { "image/jpeg"; break }
    ".jpeg" { "image/jpeg"; break }
    ".png" { "image/png"; break }
    default { "application/octet-stream"; break }
  }
}

function Send-Response($stream, [int]$Status, [string]$Type, [byte[]]$Body) {
  $statusText = if ($Status -eq 200) { "OK" } elseif ($Status -eq 404) { "Not Found" } else { "Forbidden" }
  $header = "HTTP/1.1 $Status $statusText`r`nContent-Type: $Type`r`nContent-Length: $($Body.Length)`r`nAccess-Control-Allow-Origin: *`r`nConnection: close`r`n`r`n"
  $headBytes = [Text.Encoding]::ASCII.GetBytes($header)
  $stream.Write($headBytes, 0, $headBytes.Length)
  $stream.Write($Body, 0, $Body.Length)
}

while ($true) {
  $client = $listener.AcceptTcpClient()
  try {
    $stream = $client.GetStream()
    $buffer = New-Object byte[] 8192
    $read = $stream.Read($buffer, 0, $buffer.Length)
    $request = [Text.Encoding]::UTF8.GetString($buffer, 0, $read)
    $firstLine = ($request -split "`r?`n")[0]
    $parts = $firstLine -split " "
    $path = if ($parts.Length -ge 2) { $parts[1] } else { "/" }
    $path = [Uri]::UnescapeDataString(($path -split "\?")[0]).TrimStart("/")
    if ([string]::IsNullOrWhiteSpace($path)) { $path = "index.html" }
    $full = [IO.Path]::GetFullPath((Join-Path $rootFull $path))

    if (-not $full.StartsWith($rootFull)) {
      Send-Response $stream 403 "text/plain; charset=utf-8" ([Text.Encoding]::UTF8.GetBytes("Forbidden"))
    } elseif (-not (Test-Path $full -PathType Leaf)) {
      Send-Response $stream 404 "text/plain; charset=utf-8" ([Text.Encoding]::UTF8.GetBytes("Not Found"))
    } else {
      Send-Response $stream 200 (Get-TypeForPath $full) ([IO.File]::ReadAllBytes($full))
    }
  } catch {
    try {
      Send-Response $stream 500 "text/plain; charset=utf-8" ([Text.Encoding]::UTF8.GetBytes("Server error"))
    } catch {}
  } finally {
    $client.Close()
  }
}
