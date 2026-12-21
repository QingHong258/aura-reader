param(
  [string]$Version = "",
  [string]$PythonExe = "python"
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
if (-not $Version) {
  $SrvText = Get-Content (Join-Path $RepoRoot "server.py") -Raw -Encoding UTF8
  if ($SrvText -match "APP_VERSION\s*=\s*'([^']+)'") { $Version = $Matches[1] } else { $Version = "1.0.0" }
}
$BuildRoot = Join-Path $RepoRoot "build\portable"
$DistRoot = Join-Path $RepoRoot "dist"

if (Test-Path $BuildRoot) { Remove-Item $BuildRoot -Recurse -Force }
New-Item -ItemType Directory -Path $BuildRoot -Force | Out-Null
New-Item -ItemType Directory -Path $DistRoot -Force | Out-Null

# 1. Generate zlib-compressed embedded static assets (no plaintext HTML exposed in release)
$EmbedPy = Join-Path $BuildRoot "_embedded_assets.py"
$StaticDir = Join-Path $RepoRoot "static"
& $PythonExe -c "
import os, sys, zlib
static_dir, out_py = sys.argv[1], sys.argv[2]
assets = {}
for fn in ('index.html', 'icon.png'):
    with open(os.path.join(static_dir, fn), 'rb') as f:
        assets[fn] = zlib.compress(f.read(), level=9)
with open(out_py, 'w', encoding='utf-8') as f:
    f.write('ASSETS = ' + repr(assets) + '\n')
print('Embedded assets generated:', {k: len(v) for k, v in assets.items()})
" $StaticDir $EmbedPy

# 2. Generate Windows VSVersionInfo file
$VerTuple = ($Version -split '\.' | ForEach-Object { [int]$_ })
while ($VerTuple.Count -lt 4) { $VerTuple += 0 }
$VerTupleStr = "($($VerTuple[0]), $($VerTuple[1]), $($VerTuple[2]), $($VerTuple[3]))"
$VerFile = Join-Path $BuildRoot "version_info.txt"
@"
VSVersionInfo(
  ffi=FixedFileInfo(
    filevers=$VerTupleStr,
    prodvers=$VerTupleStr,
    mask=0x3f,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0)
  ),
  kids=[
    StringFileInfo([
      StringTable(
        '080404B0',
        [
          StringStruct('CompanyName', '清泓 (bilibili: 清泓也)'),
          StringStruct('FileDescription', '灵光阅读 (Aura Reader) · 轻量本地电子书阅读器'),
          StringStruct('FileVersion', '$Version.0'),
          StringStruct('InternalName', 'AuraReader'),
          StringStruct('LegalCopyright', 'Copyright (c) 2027 清泓 (bilibili: 清泓也) · Co-built with 她的吉米奈猫'),
          StringStruct('OriginalFilename', '灵光阅读.exe'),
          StringStruct('ProductName', '灵光阅读 (Aura Reader)'),
          StringStruct('ProductVersion', '$Version')
        ]
      )
    ]),
    VarFileInfo([VarStruct('Translation', [2052, 1200])])
  ]
)
"@ | Set-Content -Path $VerFile -Encoding UTF8

# 3. Build portable executable via PyInstaller
Push-Location $RepoRoot
try {
  & $PythonExe -m PyInstaller `
    --noconfirm --clean --onedir --windowed `
    --name "灵光阅读" `
    --icon (Join-Path $RepoRoot "aura_icon.ico") `
    --version-file $VerFile `
    --paths $BuildRoot `
    --collect-data certifi `
    --hidden-import _embedded_assets `
    --hidden-import edge_tts `
    --hidden-import pymupdf `
    --exclude-module tkinter `
    --exclude-module _tkinter `
    --exclude-module numpy `
    --exclude-module PIL `
    --exclude-module pydantic `
    --exclude-module pydantic_core `
    --exclude-module setuptools `
    --distpath $DistRoot `
    --workpath (Join-Path $BuildRoot "work") `
    --specpath $BuildRoot `
    (Join-Path $RepoRoot "launcher.py")
  if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed" }
} finally {
  Pop-Location
}

# 4. Strip unused PyMuPDF optional ONNX layout models & C/C++ dev headers (~55 MiB saved)
$AppOutDir = Join-Path $DistRoot "灵光阅读"
foreach ($TrimSub in @("_internal\pymupdf\layout", "_internal\pymupdf\mupdf-devel")) {
  $TrimPath = Join-Path $AppOutDir $TrimSub
  if (Test-Path $TrimPath) { Remove-Item $TrimPath -Recurse -Force }
}

# 5. Add usage guide, license files, and compress clean release zip
@"
灵光阅读（Aura Reader）v$Version 绿色免安装版 · 使用说明
================================================

1. 启动方式
   - 解压整个文件夹到任意位置（如 D:\灵光阅读）
   - 双击「灵光阅读.exe」即可自动打开独立阅读窗口
   - 无需安装 Python 或其他依赖；如 Windows 弹出 SmartScreen 提示，点「更多信息 → 仍要运行」即可

2. 核心功能
   - 支持格式：EPUB / PDF（按章懒加载秒开 + 重排/原版双模式 + 扫描页右下角记笔记）/ TXT / Markdown
   - 直接把电子书拖进窗口即可导入，书库按最近阅读自动置顶
   - 轻量多书标签栏（最多同时挂 5 本书，随时切换并记住各自阅读位置）
   - 三套阅读皮肤：暖素纸 / 护眼绿 / 暗夜
   - 三色划线批注（蓝·重点 / 红·摘录 / 黄·疑问），支持导出 Markdown
   - 左侧独立目录 + 全书关键词搜索；右侧功能栏支持拖动调节宽度
   - 划词流式翻译（支持「贴到段下」双语对照）与 AI 聊书（每书自动保留最近 20 条、支持一键复制对话）
   - Edge TTS 语音朗读：支持划词读选段，以及打开朗读栏后点击任意段落开始听

3. 数据与缓存
   - 默认数据存放在程序同级的 data 文件夹内
   - 可在书库右上角「⚙ 数据目录」中一键迁移数据目录或清理临时缓存

------------------------------------------------
版本: v$Version
作者: 清泓 · bilibili: 清泓也
Co-built with 她的吉米奈猫 · 2027
"@ | Set-Content -Path (Join-Path $AppOutDir "使用说明.txt") -Encoding UTF8
foreach ($DocName in @("LICENSE", "THIRD_PARTY_NOTICES.md")) {
  $DocSrc = Join-Path $RepoRoot $DocName
  if (Test-Path $DocSrc) { Copy-Item $DocSrc -Destination (Join-Path $AppOutDir $DocName) -Force }
}

$ZipPath = Join-Path $DistRoot "灵光阅读-v$Version-绿色免安装版.zip"
if (Test-Path $ZipPath) { Remove-Item $ZipPath -Force }
Compress-Archive -Path $AppOutDir -DestinationPath $ZipPath -CompressionLevel Optimal
$SizeMB = (Get-Item $ZipPath).Length / 1MB
$Sha256 = (Get-FileHash -Path $ZipPath -Algorithm SHA256).Hash
Write-Output ("Build complete: {0} ({1:N1} MB)" -f $ZipPath, $SizeMB)
Write-Output ("SHA-256: {0}" -f $Sha256)
