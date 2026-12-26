# 一键打包。在项目根目录运行：.\build.ps1
# 产物：dist\地块面积核对工具\（整个文件夹拷到别的电脑就能用）
#      和 dist\parcel-area-checker-版本号.zip（方便发给别人；名字用 ASCII，
#      中文名经浏览器上传到 GitHub 会被截断）
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$python = ".\.venv\Scripts\python.exe"
$version = (Select-String -Path app\server.py -Pattern 'APP_VERSION = "(.+)"').Matches[0].Groups[1].Value

& $python packaging\make_icon.py
if ($LASTEXITCODE -ne 0) { throw "生成图标失败" }

& $python -m PyInstaller --noconfirm --clean packaging\dkcheck.spec
if ($LASTEXITCODE -ne 0) { throw "PyInstaller 打包失败" }

$zip = Join-Path $PWD "dist\parcel-area-checker-v$version.zip"
if (Test-Path $zip) { Remove-Item $zip }
Add-Type -AssemblyName System.IO.Compression.FileSystem          # ZipFile 比 Compress-Archive 快不少
[System.IO.Compression.ZipFile]::CreateFromDirectory((Join-Path $PWD "dist\地块面积核对工具"), $zip, "Optimal", $true)

$size = [math]::Round((Get-ChildItem "dist\地块面积核对工具" -Recurse -File | Measure-Object Length -Sum).Sum / 1MB)
Write-Host ""
Write-Host "打包完成：dist\地块面积核对工具\（约 $size MB）"
Write-Host "压缩包：$zip（约 $([math]::Round((Get-Item $zip).Length / 1MB)) MB）"
