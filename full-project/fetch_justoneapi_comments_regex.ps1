param(
  [Parameter(Mandatory=$true)][string]$Token,
  [Parameter(Mandatory=$true)][string]$ItemId,
  [int]$StartPage = 1,
  [int]$EndPage = 50,
  [string]$OutDir = ".\douyin_comment_pages"
)

$ProgressPreference = 'SilentlyContinue'
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
$logs = @()

function Get-JsonCode([string]$Text) {
  $m = [regex]::Match($Text, '"code":\s*("?)([^,"]+)\1')
  if ($m.Success) { return $m.Groups[2].Value }
  return 'UNKNOWN'
}

function Get-CommentCount([string]$Text) {
  return ([regex]::Matches($Text, '"Content"\s*:')).Count
}

for ($page = $StartPage; $page -le $EndPage; $page++) {
  $pageFile = Join-Path $OutDir ("page_{0:D3}.json" -f $page)
  $tmpFile = Join-Path $OutDir ("tmp_{0:D3}.json" -f $page)

  if ((Test-Path $tmpFile) -and -not (Test-Path $pageFile)) {
    $text = Get-Content $tmpFile -Raw
    $code = Get-JsonCode $text
    if ($code -eq '0') {
      Move-Item -Force $tmpFile $pageFile
    }
  }

  if (Test-Path $pageFile) {
    $text = Get-Content $pageFile -Raw
    $logs += [pscustomobject]@{ page=$page; code=(Get-JsonCode $text); count=(Get-CommentCount $text); cached=$true }
    continue
  }

  $done = $false
  for ($try = 1; $try -le 6 -and -not $done; $try++) {
    $url = "https://api.justoneapi.com/api/douyin-ec/get-item-comments/v1?itemId=$ItemId&page=$page&token=$Token"
    & curl.exe -sS -L --max-time 45 -A "Mozilla/5.0" -o $tmpFile $url
    if ($LASTEXITCODE -ne 0) {
      $logs += [pscustomobject]@{ page=$page; code=("CURL" + $LASTEXITCODE); count=0; cached=$false }
      Start-Sleep -Seconds (2 * $try)
      continue
    }

    $text = Get-Content $tmpFile -Raw
    $code = Get-JsonCode $text
    $count = Get-CommentCount $text
    $logs += [pscustomobject]@{ page=$page; code=$code; count=$count; cached=$false }
    if ($code -eq '0') {
      Move-Item -Force $tmpFile $pageFile
      $done = $true
    } elseif ($code -in @('301','302','303')) {
      Start-Sleep -Seconds (2 * $try)
    } else {
      Move-Item -Force $tmpFile (Join-Path $OutDir ("page_{0:D3}_code_{1}.json" -f $page, $code))
      $done = $true
    }
  }
  Start-Sleep -Milliseconds 600
}

$logs | Export-Csv -Path (Join-Path $OutDir ("fetch_regex_{0:D3}_{1:D3}.csv" -f $StartPage, $EndPage)) -NoTypeInformation -Encoding UTF8
$logs | Format-Table -AutoSize
