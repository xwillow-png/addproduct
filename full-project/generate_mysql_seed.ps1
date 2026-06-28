param(
  [string]$CsvPath = ".\douyin_comments_1000.csv",
  [string]$OutPath = ".\douyin_analysis_seed.sql"
)

function SqlStr($Value) {
  if ($null -eq $Value -or [string]::IsNullOrEmpty([string]$Value)) {
    return "NULL"
  }
  $s = [string]$Value
  $s = $s.Replace("\", "\\").Replace("'", "''")
  return "'" + $s + "'"
}

function SqlNum($Value) {
  if ($null -eq $Value -or [string]::IsNullOrWhiteSpace([string]$Value)) {
    return "NULL"
  }
  return ([string]$Value).Trim()
}

$productId = "3622763363144202205"
$productUrl = "https://v.douyin.com/4YZyiJRZ0fY/"
$productTitle = "MINAIER Douyin face towel product"
$shopName = "MINAIER official flagship store"

$rows = Import-Csv $CsvPath -Encoding UTF8
$textRows = @($rows | Where-Object { $_.content -and $_.content.Trim().Length -gt 0 })
$rank1 = @($textRows | Where-Object { $_.rank -eq "1" }).Count
$rankLow = @($textRows | Where-Object { ([int]$_.rank) -ge 1 -and ([int]$_.rank) -le 3 }).Count

$sql = New-Object System.Collections.Generic.List[string]
$sql.Add("SET NAMES utf8mb4;")
$sql.Add("CREATE TABLE IF NOT EXISTS douyin_products (")
$sql.Add("  product_id BIGINT NOT NULL PRIMARY KEY,")
$sql.Add("  product_url VARCHAR(500) NOT NULL,")
$sql.Add("  title VARCHAR(500) NOT NULL,")
$sql.Add("  shop_name VARCHAR(200) NULL,")
$sql.Add("  min_price DECIMAL(10,2) NULL,")
$sql.Add("  max_price DECIMAL(10,2) NULL,")
$sql.Add("  sales_count BIGINT NULL,")
$sql.Add("  source VARCHAR(50) NOT NULL DEFAULT 'douyin',")
$sql.Add("  created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,")
$sql.Add("  updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP")
$sql.Add(") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;")
$sql.Add("")
$sql.Add("CREATE TABLE IF NOT EXISTS douyin_comments (")
$sql.Add("  comment_id BIGINT NOT NULL PRIMARY KEY,")
$sql.Add("  product_id BIGINT NOT NULL,")
$sql.Add("  comment_time DATETIME NULL,")
$sql.Add("  rank_score INT NULL,")
$sql.Add("  rank_product INT NULL,")
$sql.Add("  sku VARCHAR(500) NULL,")
$sql.Add("  price DECIMAL(10,2) NULL,")
$sql.Add("  user_name VARCHAR(100) NULL,")
$sql.Add("  content TEXT NOT NULL,")
$sql.Add("  likes INT NULL DEFAULT 0,")
$sql.Add("  source_page INT NULL,")
$sql.Add("  created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,")
$sql.Add("  KEY idx_product_time (product_id, comment_time),")
$sql.Add("  KEY idx_product_rank (product_id, rank_score),")
$sql.Add("  CONSTRAINT fk_douyin_comments_product FOREIGN KEY (product_id) REFERENCES douyin_products(product_id)")
$sql.Add(") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;")
$sql.Add("")
$sql.Add("CREATE TABLE IF NOT EXISTS douyin_analysis_reports (")
$sql.Add("  id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,")
$sql.Add("  product_id BIGINT NOT NULL,")
$sql.Add("  sample_count INT NOT NULL,")
$sql.Add("  text_comment_count INT NOT NULL,")
$sql.Add("  rank1_text_count INT NOT NULL,")
$sql.Add("  low_rank_text_count INT NOT NULL,")
$sql.Add("  summary TEXT NOT NULL,")
$sql.Add("  created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,")
$sql.Add("  KEY idx_product_created (product_id, created_at)")
$sql.Add(") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;")
$sql.Add("")

$sql.Add(("INSERT INTO douyin_products (product_id, product_url, title, shop_name, min_price, max_price, sales_count) VALUES ({0}, {1}, {2}, {3}, 19.90, 209.90, 6422698) ON DUPLICATE KEY UPDATE product_url=VALUES(product_url), title=VALUES(title), shop_name=VALUES(shop_name), min_price=VALUES(min_price), max_price=VALUES(max_price), sales_count=VALUES(sales_count);" -f $productId, (SqlStr $productUrl), (SqlStr $productTitle), (SqlStr $shopName)))
$sql.Add("")

foreach ($row in $textRows) {
  $line = "INSERT INTO douyin_comments (comment_id, product_id, comment_time, rank_score, rank_product, sku, price, user_name, content, likes, source_page) VALUES ({0}, {1}, {2}, {3}, {4}, {5}, {6}, {7}, {8}, {9}, {10}) ON DUPLICATE KEY UPDATE comment_time=VALUES(comment_time), rank_score=VALUES(rank_score), rank_product=VALUES(rank_product), sku=VALUES(sku), price=VALUES(price), user_name=VALUES(user_name), content=VALUES(content), likes=VALUES(likes), source_page=VALUES(source_page);" -f `
    (SqlNum $row.comment_id), `
    $productId, `
    (SqlStr $row.comment_time), `
    (SqlNum $row.rank), `
    (SqlNum $row.rank_product), `
    (SqlStr $row.sku), `
    (SqlNum $row.price), `
    (SqlStr $row.user_name), `
    (SqlStr $row.content), `
    (SqlNum $row.likes), `
    (SqlNum $row.page)
  $sql.Add($line)
}

$summary = "sample_count=1000; empty comments skipped; inserted_text_comments=$($textRows.Count); rank1_text_comments=$rank1; low_rank_text_comments=$rankLow; main risks: size mismatch, unstable quality, lint, description mismatch, packaging."
$sql.Add("")
$sql.Add(("INSERT INTO douyin_analysis_reports (product_id, sample_count, text_comment_count, rank1_text_count, low_rank_text_count, summary) VALUES ({0}, 1000, {1}, {2}, {3}, {4});" -f $productId, $textRows.Count, $rank1, $rankLow, (SqlStr $summary)))

$sql | Set-Content -Path $OutPath -Encoding UTF8
[pscustomobject]@{
  out = $OutPath
  sample_count = $rows.Count
  inserted_comments = $textRows.Count
  skipped_empty_comments = ($rows.Count - $textRows.Count)
  rank1_text_comments = $rank1
  low_rank_text_comments = $rankLow
} | ConvertTo-Json -Depth 3
