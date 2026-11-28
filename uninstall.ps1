#Requires -Version 5.1
<#
  LAser 卸载脚本（由 uninstall.bat 调用）

  设计原则：默认只删「程序 + 配置」，把 workspace 里的数据留给用户，
  想彻底删除必须再输入 DELETE 确认一次 —— 删数据是不可逆的，不能一步做完。

  参数（自动化测试用，普通用户直接双击 bat）：
    -Mode Keep|All   跳过菜单直接选模式
    -Yes             跳过所有交互确认
    -NoPause         结束时不等待回车
#>
param(
    [ValidateSet('Keep', 'All')][string]$Mode,
    [switch]$Yes,
    [switch]$NoPause
)

$ErrorActionPreference = 'SilentlyContinue'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path

function Get-TargetSize {
    param([string]$Path)
    if (-not (Test-Path -LiteralPath $Path)) { return 0 }
    $item = Get-Item -LiteralPath $Path
    if (-not $item.PSIsContainer) { return [long]$item.Length }
    $sum = (Get-ChildItem -LiteralPath $Path -Recurse -Force -File | Measure-Object -Property Length -Sum).Sum
    if ($null -eq $sum) { return 0 }
    return [long]$sum
}

function Format-Size {
    param([long]$Bytes)
    if ($Bytes -ge 1GB) { return ('{0:N1} GB' -f ($Bytes / 1GB)) }
    if ($Bytes -ge 1MB) { return ('{0:N1} MB' -f ($Bytes / 1MB)) }
    if ($Bytes -ge 1KB) { return ('{0:N1} KB' -f ($Bytes / 1KB)) }
    return "$Bytes B"
}

Write-Host ''
Write-Host '  LAser 卸载程序' -ForegroundColor Cyan
Write-Host "  安装位置：$root" -ForegroundColor DarkGray
Write-Host ('  ' + ('-' * 56)) -ForegroundColor DarkGray

# ---------- 1. 先关掉正在运行的实例，否则 exe 删不掉 ----------
$running = Get-Process -Name 'LAser' -ErrorAction SilentlyContinue |
    Where-Object {
        $_.Path -and $_.Path.ToLower().StartsWith(($root.TrimEnd('\') + '\').ToLower())
    }
if ($running) {
    Write-Host '  发现 LAser 正在运行，先关闭它…' -ForegroundColor Yellow
    $running | Stop-Process -Force -ErrorAction SilentlyContinue
    Start-Sleep -Milliseconds 900
    $still = Get-Process -Name 'LAser' -ErrorAction SilentlyContinue |
        Where-Object { $_.Path -and $_.Path.ToLower().StartsWith(($root.TrimEnd('\') + '\').ToLower()) }
    if ($still) {
        Write-Host '  无法关闭 LAser，请手动退出后重试。' -ForegroundColor Red
        if (-not $NoPause) { Read-Host '按回车退出' | Out-Null }
        exit 1
    }
}

# ---------- 2. 盘点会删什么、不会删什么 ----------
$appFiles = @(
    (Join-Path $root 'LAser.exe'),
    (Join-Path $root 'laser.log'),
    (Join-Path $root 'laser-setup.log'),
    (Join-Path $root '.env'),
    (Join-Path $root 'models.json'),
    (Join-Path $root '.plugin-data')
)
$dataDir = Join-Path $root 'workspace'

$appSize = 0
foreach ($f in $appFiles) { $appSize += (Get-TargetSize -Path $f) }
$dataSize = Get-TargetSize -Path $dataDir

Write-Host ''
Write-Host '  将要删除：' -ForegroundColor Gray
foreach ($f in $appFiles) {
    if (Test-Path -LiteralPath $f) {
        $n = Split-Path -Leaf $f
        $s = Format-Size (Get-TargetSize -Path $f)
        Write-Host ("    - {0,-18} {1,10}" -f $n, $s)
    }
}
Write-Host ("    小计：{0}" -f (Format-Size $appSize)) -ForegroundColor DarkGray
Write-Host ''

if (-not $Mode) {
    Write-Host '  workspace 里是你的数据和产出的报告：' -ForegroundColor Gray
    Write-Host ("    路径 {0}" -f $dataDir) -ForegroundColor DarkGray
    Write-Host ("    大小 {0}" -f (Format-Size $dataSize)) -ForegroundColor DarkGray
    Write-Host ''
    Write-Host '  [1] 保留数据（推荐）—— 只删程序与配置，workspace 原样留下'
    Write-Host '  [2] 彻底删除       —— 连 workspace 里的数据和报告一起删'
    Write-Host '  [0] 取消'
    Write-Host ''
    $pick = Read-Host '  请选择 1 / 2 / 0（回车默认 1）'
    if ($pick -eq '0') {
        Write-Host '  已取消，什么都没删。' -ForegroundColor Yellow
        if (-not $NoPause) { Read-Host '按回车关闭' | Out-Null }
        exit 0
    }
    if ($pick -eq '2') { $Mode = 'All' } else { $Mode = 'Keep' }
}

if ($Mode -eq 'All') {
    Write-Host ''
    Write-Host '  ⚠ 彻底删除会把 workspace 里的数据文件和历史报告一起删掉，无法恢复。' -ForegroundColor Red
    if (-not $Yes) {
        $confirm = Read-Host '  确定要继续请输入大写 DELETE'
        if ($confirm -cne 'DELETE') {
            Write-Host '  输入不匹配，已取消，什么都没删。' -ForegroundColor Yellow
            if (-not $NoPause) { Read-Host '按回车关闭' | Out-Null }
            exit 0
        }
    }
}

# ---------- 3. 执行删除 ----------
$removed = @()
$failed = @()
$freed = 0

foreach ($f in $appFiles) {
    if (Test-Path -LiteralPath $f) {
        $s = Get-TargetSize -Path $f
        Remove-Item -LiteralPath $f -Recurse -Force -ErrorAction SilentlyContinue
        if (Test-Path -LiteralPath $f) {
            $failed += (Split-Path -Leaf $f)
        } else {
            $removed += (Split-Path -Leaf $f)
            $freed += $s
        }
    }
}

if ($Mode -eq 'All' -and (Test-Path -LiteralPath $dataDir)) {
    $s = Get-TargetSize -Path $dataDir
    Remove-Item -LiteralPath $dataDir -Recurse -Force -ErrorAction SilentlyContinue
    if (Test-Path -LiteralPath $dataDir) {
        $failed += 'workspace'
    } else {
        $removed += 'workspace'
        $freed += $s
    }
}

# ---------- 4. 结果 ----------
Write-Host ''
Write-Host ('  ' + ('-' * 56)) -ForegroundColor DarkGray
if ($removed.Count -gt 0) {
    Write-Host ("  已删除 {0} 项，释放 {1}" -f $removed.Count, (Format-Size $freed)) -ForegroundColor Green
    foreach ($r in $removed) { Write-Host "    - $r" -ForegroundColor DarkGray }
} else {
    Write-Host '  没有找到可删除的文件（可能已经卸载过了）。' -ForegroundColor Yellow
}
if ($failed.Count -gt 0) {
    Write-Host '  以下项目没能删掉，可能被占用：' -ForegroundColor Red
    foreach ($r in $failed) { Write-Host "    - $r" -ForegroundColor Red }
}

$left = Get-ChildItem -LiteralPath $root -Force |
    Where-Object { $_.Name -notin @('uninstall.bat', 'uninstall.ps1') } |
    Select-Object -ExpandProperty Name
if ($left) {
    Write-Host ''
    Write-Host '  程序目录里还留着这些（源码 / 文档，可手动删除整个文件夹）：' -ForegroundColor Gray
    foreach ($n in $left) { Write-Host "    $n" -ForegroundColor DarkGray }
}

Write-Host ''
Write-Host '  卸载完成。' -ForegroundColor Cyan
if (-not $NoPause) { Read-Host '按回车关闭窗口' | Out-Null }
if ($failed.Count -gt 0) { exit 1 }
exit 0
