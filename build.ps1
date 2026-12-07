param([Parameter(Mandatory=$true)][ValidatePattern('^[a-zA-Z0-9_-]+$')][string]$BuildId, [string]$PythonPath)
$ErrorActionPreference = 'Stop'
$taskRoot = $PSScriptRoot
$taskPython = if ($PythonPath) { (Resolve-Path -LiteralPath $PythonPath).Path } else { Join-Path $taskRoot '.venv\Scripts\python.exe' }
Push-Location $taskRoot
try {
    $taskState = & git status --porcelain
    if ($LASTEXITCODE -ne 0 -or $taskState) { throw '请先提交源码；打包需要干净工作区。' }
    $taskVersion = (Get-Content -LiteralPath "$taskRoot\src\version.json" -Raw | ConvertFrom-Json).version
    $taskCommit = (& git rev-parse HEAD).Trim()
    $taskDist = Join-Path $taskRoot "交付_${taskVersion}_${BuildId}"
    $taskBuild = Join-Path $taskRoot "build_${taskVersion}_${BuildId}"
    if ((Test-Path -LiteralPath $taskDist) -or (Test-Path -LiteralPath $taskBuild)) { throw '构建编号已存在，请使用新编号；不覆盖旧产物。' }
    New-Item -ItemType Directory -Path $taskBuild | Out-Null
    $taskInfo = @{source_commit=$taskCommit; build_id=$BuildId; version=$taskVersion; built_at=(Get-Date -Format o)}
    $taskInfo | ConvertTo-Json | Set-Content -LiteralPath "$taskBuild\build_info.json" -Encoding UTF8
    $taskOldPath = $env:PATH
    try {
        # Avoid unrelated host Poppler/Libheif DLLs.
        $env:PATH = "$env:WINDIR\System32;$env:WINDIR;$(Split-Path -Parent $taskPython)"
        $taskChecker = Join-Path $taskRoot 'tools\jst_xls_build_check.py'
        $taskEnvReport = Join-Path $taskBuild 'jst-xls-environment.json'
        & $taskPython $taskChecker environment (Join-Path $taskRoot 'requirements-win-amd64.lock') --report $taskEnvReport
        if ($LASTEXITCODE -ne 0) { throw '聚水潭 XLS 的构建环境检查未通过。' }
        & $taskPython -m PyInstaller --clean --windowed --onedir --hidden-import xlrd --hidden-import xlwt --hidden-import xlutils.copy --add-data "$taskRoot\src\jst-order-template.xls;." --add-data "$taskRoot\src\jst-delivery-profile-template.xlsx;." --noupx --name '补货助手' --icon "$taskRoot\src\app.ico" --add-data "$taskRoot\src\default_config.json;." --add-data "$taskRoot\src\default_must_sell.json;." --add-data "$taskRoot\src\version.json;." --add-data "$taskBuild\build_info.json;." --add-data "$taskRoot\src\app.ico;." --exclude-module numpy --exclude-module pandas --exclude-module matplotlib --exclude-module scipy --exclude-module IPython --exclude-module lxml --exclude-module tkinter --distpath $taskDist --workpath "$taskBuild\work" --specpath $taskBuild "$taskRoot\src\app.py"
        if ($LASTEXITCODE -ne 0) { throw '打包失败；保留目录供排查，重试请使用新编号。' }
        $taskMain = Join-Path $taskDist '补货助手'
        & $taskPython $taskChecker executable (Join-Path $taskMain '补货助手.exe') --environment-report $taskEnvReport --report (Join-Path $taskMain '聚水潭制表打包校验.json')
        if ($LASTEXITCODE -ne 0) { throw '主程序缺少聚水潭 XLS 所需的内嵌模块。' }
        # A console entry is required for MCP stdin/stdout; the windowed GUI cannot serve stdio.
        & $taskPython -m PyInstaller --clean --console --onedir --noupx --name '补货助手AI接口' --add-data "$taskRoot\src\version.json;." --add-data "$taskBuild\build_info.json;." --exclude-module numpy --exclude-module pandas --exclude-module matplotlib --exclude-module scipy --exclude-module IPython --exclude-module lxml --exclude-module tkinter --distpath "$taskBuild\bridge-dist" --workpath "$taskBuild\bridge-work" --specpath $taskBuild "$taskRoot\src\automation_bridge.py"
        if ($LASTEXITCODE -ne 0) { throw 'AI 接口打包失败；保留目录供排查。' }
        Copy-Item -LiteralPath "$taskBuild\bridge-dist\补货助手AI接口" -Destination "$taskDist\补货助手\AI接口" -Recurse
    } finally { $env:PATH = $taskOldPath }
    & $taskPython "$taskRoot\prepare_delivery.py" --delivery "$taskDist\补货助手"
    if ($LASTEXITCODE -ne 0) { throw '交付文档整理失败' }
    Write-Output $taskDist
} finally { Pop-Location }
