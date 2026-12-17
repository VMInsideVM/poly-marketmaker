# release.ps1 — 一键发布:构建 -> 算 SHA-256 -> 打 tag -> gh release create。
# 用法:先改 version.py 的版本号,再运行:
#   powershell -ExecutionPolicy Bypass -File release.ps1
$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
Set-Location $root

# 1) 检查 gh CLI 已安装且已登录
$gh = Get-Command gh -ErrorAction SilentlyContinue
if (-not $gh) {
  throw "未找到 gh CLI。请先安装:winget install --id GitHub.cli  然后运行 gh auth login"
}
& gh auth status
if ($LASTEXITCODE -ne 0) { throw "gh 未登录。请运行: gh auth login" }

# 2) 读版本号
$ver = (& python -c "import version; print(version.__version__)").Trim()
if (-not $ver) { throw "无法从 version.py 读取版本号" }
$tag = "v$ver"
Write-Host "准备发布 $tag" -ForegroundColor Cyan

# 3) tag 不能已存在(避免覆盖已发布版本)
$existing = & git tag --list $tag
if ($existing) {
  throw "tag $tag 已存在。请先在 version.py 提升版本号再发布。"
}

# 3.5) 接口自检:对真实 Polymarket 接口核对程序依赖的假设(查询标签、Gamma 批量条数、
#      结算状态字段、批量盘口对齐……)。任一项 FAIL 就不发——这类假设失效时程序不报错,
#      只会悄悄「配置全对却不生效」。需要能连上 Polymarket(本机走 HTTPS_PROXY)。
& python "$root\check_api_assumptions.py"
if ($LASTEXITCODE -ne 0) { throw "接口自检未通过,先看上面的 FAIL 项再发版" }

# 4) 构建安装包(build_installer.ps1 会用 version.py 注入版本)
& "$root\build_installer.ps1"
if ($LASTEXITCODE -ne 0) { throw "构建失败" }

$setup = "$root\installer\PolymarketMarketMaker_Setup.exe"
if (-not (Test-Path $setup)) { throw "未找到安装包: $setup" }

# 5) 算 SHA-256 写同名 .sha256(纯 hash,UTF-8 无 BOM)
$hash = (Get-FileHash $setup -Algorithm SHA256).Hash.ToLower()
$shaFile = "$setup.sha256"
[System.IO.File]::WriteAllText($shaFile, $hash)
Write-Host "SHA-256: $hash" -ForegroundColor DarkGray

# 6) 打 tag 并推送
& git tag $tag
if ($LASTEXITCODE -ne 0) { throw "git tag 失败" }
& git push origin $tag
if ($LASTEXITCODE -ne 0) { throw "git push tag 失败" }

# 7) 创建 Release 并上传 setup.exe + .sha256
#    RELEASE_NOTES.md 按版本往下叠放。GitHub 这一版只取最上面一节，
#    否则 10.0.7 的说明里会带上 10.0.6、10.0.5……
$notesPath = "$root\RELEASE_NOTES.md"
if (Test-Path $notesPath) {
  $raw = [System.IO.File]::ReadAllText($notesPath)
  $sections = [regex]::Split($raw, '(?m)^(?=## )') | Where-Object { $_.Trim().StartsWith('## ') }
  $latest = ($sections | Select-Object -First 1).Trim() + "`n"
  $latestPath = "$root\RELEASE_NOTES.latest.md"
  [System.IO.File]::WriteAllText($latestPath, $latest)
  Write-Host "使用 RELEASE_NOTES.md 最上面一节作为发布说明" -ForegroundColor DarkGray
  & gh release create $tag $setup $shaFile --title $tag --notes-file $latestPath
  Remove-Item $latestPath -ErrorAction SilentlyContinue
} else {
  & gh release create $tag $setup $shaFile --title $tag --generate-notes
}
if ($LASTEXITCODE -ne 0) { throw "gh release create 失败" }

Write-Host ""
Write-Host "已发布 $tag,资源已上传到 GitHub Release。" -ForegroundColor Green
