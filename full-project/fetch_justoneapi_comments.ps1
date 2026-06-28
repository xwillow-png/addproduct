param(
  [Parameter(Mandatory=$true)][string]$Token,
  [Parameter(Mandatory=$true)][string]$ItemId,
  [int]$StartPage = 1,
  [int]$EndPage = 50,
  [string]$OutDir = ".\douyin_comment_pages"
)

$ProgressPreference = 'SilentlyContinue'
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null

function Get-CommentList($data) {
  if ($null -eq $data) { return @() }
  if ($data.Comments) { return @($data.Comments) }
  if ($data.comments) { return @($data.comments) }
  if ($data.comment_list) { return @($data.comment_list) }
  if ($data.list) { return @($data.list) }
  if ($data -is [System.Array]) { return @($data) }
  return @()
}

$logs = @()

for ($page = $StartPage; $page -le $EndPage; $page++) {
  $pageFile = Join-Path $OutDir ("page_{0:D3}.json" -f $page)
  if (Test-Path $pageFile) {
    $existing = Get-Content $pageFile -Raw | ConvertFrom-Json
    $logs += [pscustomobject]@{ page=$page; try=0; code=$existing.code; count=(Get-CommentList $existing.data).Count; message='cached' }
    continue
  }

  $done = $false
  for ($try = 1; $try -le 5 -and -not $done; $try++) {
    $url = "https://api.justoneapi.com/api/douyin-ec/get-item-comments/v1?itemId=$ItemId&page=$page&token=$Token"
    try {
      $tmpFile = Join-Path $OutDir ("tmp_{0:D3}.json" -f $page)
      & curl.exe -sS -L --max-time 45 -A "Mozilla/5.0" -o $tmpFile $url
      if ($LASTEXITCODE -ne 0) {
        $logs += [pscustomobject]@{ page=$page; try=$try; code=("CURL" + $LASTEXITCODE); count=0; message='curl failed' }
        Start-Sleep -Seconds (2 * $try)
        continue
      }

      $obj = Get-Content $tmpFile -Raw | ConvertFrom-Json
      $count = (Get-CommentList $obj.data).Count
      $logs += [pscustomobject]@{ page=$page; try=$try; code=$obj.code; count=$count; message=$obj.message }

      if ($obj.code -eq 0) {
        Move-Item -Force $tmpFile $pageFile
        $done = $true
      } elseif ($obj.code -in @(301,302,303)) {
        Start-Sleep -Seconds (2 * $try)
      } else {
        Move-Item -Force $tmpFile (Join-Path $OutDir ("page_{0:D3}_code_{1}.json" -f $page, $obj.code))
        $done = $true
      }
    } catch {
      $logs += [pscustomobject]@{ page=$page; try=$try; code='HTTPERR'; count=0; message=$_.Exception.Message }
      Start-Sleep -Seconds (2 * $try)
    }
  }
  Start-Sleep -Milliseconds 500
}

$logs | Export-Csv -Path (Join-Path $OutDir ("fetch_{0:D3}_{1:D3}.csv" -f $StartPage, $EndPage)) -NoTypeInformation -Encoding UTF8
$logs | Format-Table -AutoSize
