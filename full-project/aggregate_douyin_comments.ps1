param(
  [string]$PagesDir = ".\douyin_comment_pages",
  [string]$CsvOut = ".\douyin_comments_1000.csv",
  [string]$TextOut = ".\douyin_comments_text_only.txt",
  [string]$SummaryOut = ".\douyin_comments_summary.txt"
)

function Json-Unescape([string]$Value) {
  if ($null -eq $Value) { return "" }
  $s = $Value -replace '\\"','"'
  $s = $s -replace '\\n', "`n" -replace '\\r', "`r" -replace '\\t', "`t"
  return [System.Text.RegularExpressions.Regex]::Unescape($s)
}

function Field([string]$Text, [string]$Pattern) {
  $m = [regex]::Match($Text, $Pattern, 'Singleline')
  if ($m.Success) { return Json-Unescape $m.Groups[1].Value }
  return ""
}

$rows = @()
for ($page = 1; $page -le 50; $page++) {
  $file = Join-Path $PagesDir ("page_{0:D3}.json" -f $page)
  if (-not (Test-Path $file)) { continue }
  $text = Get-Content $file -Raw -Encoding UTF8
  $matches = [regex]::Matches($text, '\{"AppId":.*?(?=,\{"AppId":|\],"Count")', 'Singleline')
  $index = 0
  foreach ($m in $matches) {
    $index++
    $block = $m.Value
    $price = Field $block '"order_sku_price":(\d+)'
    if ($price -ne "") { $price = [string]([decimal]$price / 100) }
    $rows += [pscustomobject]@{
      page = $page
      index = $index
      comment_id = Field $block '"Id":(\d+)'
      comment_time = Field $block '"CommentTime":"((?:\\.|[^"\\])*)"'
      rank = Field $block '"Rank":(\d+)'
      rank_product = Field $block '"RankProduct":(\d+)'
      content = Field $block '"Content":"((?:\\.|[^"\\])*)"'
      sku = Field $block '"Sku":"((?:\\.|[^"\\])*)"'
      price = $price
      user_name = Field $block '"UserName":"((?:\\.|[^"\\])*)"'
      shop_name = Field $block '"shop_name":"((?:\\.|[^"\\])*)"'
      likes = Field $block '"Likes":(\d+)'
    }
  }
}

$rows | Export-Csv -Path $CsvOut -Encoding UTF8 -NoTypeInformation

$textRows = $rows | Where-Object { $_.content -and $_.content.Trim().Length -gt 0 }
$textRows | ForEach-Object {
  "[{0}] {1}星 {2} {3}元 {4}" -f $_.comment_time, $_.rank, $_.sku, $_.price, ($_.content -replace "`r?`n", " / ")
} | Set-Content -Path $TextOut -Encoding UTF8

$rankStats = $rows | Group-Object rank | Sort-Object Name | ForEach-Object { "{0}星: {1}" -f $_.Name, $_.Count }
$skuStats = $rows | Group-Object sku | Sort-Object Count -Descending | Select-Object -First 12 | ForEach-Object { "{0}: {1}" -f $_.Name, $_.Count }
$negative = $rows | Where-Object { ([int]($_.rank -replace '\D','0')) -le 3 }

@(
  "total=$($rows.Count)"
  "text_comments=$($textRows.Count)"
  "empty_comments=$(($rows.Count - $textRows.Count))"
  ""
  "rank_stats:"
  $rankStats
  ""
  "top_skus:"
  $skuStats
  ""
  "negative_or_risk_mentions=$($negative.Count)"
) | Set-Content -Path $SummaryOut -Encoding UTF8

[pscustomobject]@{
  total = $rows.Count
  text_comments = $textRows.Count
  empty_comments = ($rows.Count - $textRows.Count)
  negative_or_risk_mentions = $negative.Count
  csv = $CsvOut
  text = $TextOut
  summary = $SummaryOut
} | ConvertTo-Json -Depth 3
