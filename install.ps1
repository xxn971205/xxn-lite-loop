Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$Target = ""
$Wheel = ""
$WithHelperSkills = $false
$SkipToolInstall = $false
$DryRun = $false
$Help = $false

for ($Index = 0; $Index -lt $args.Count; $Index++) {
    $Flag = $args[$Index]
    switch ($Flag) {
        { $_ -in "-Target", "-Wheel" } {
            $Index++
            $Value = if ($Index -lt $args.Count) { [string]$args[$Index] } else { "" }
            if ([string]::IsNullOrWhiteSpace($Value) -or $Value.StartsWith("-")) {
                [Console]::Error.WriteLine("ERROR: $Flag 缺少参数值")
                exit 2
            }
            if ($Flag -eq "-Target") { $Target = $Value } else { $Wheel = $Value }
        }
        "-WithHelperSkills" { $WithHelperSkills = $true }
        "-SkipToolInstall"  { $SkipToolInstall = $true }
        "-DryRun"           { $DryRun = $true }
        "-Help"             { $Help = $true }
        default {
            [Console]::Error.WriteLine("ERROR: 未知参数: $Flag")
            exit 2
        }
    }
}

if ($Help) {
    @"
用法: pwsh -File install.ps1 [选项]

选项:
  -Target <目录>         指定技能安装根目录（默认 ~/.agents/skills，若 ~/.claude 存在则同步 ~/.claude/skills）
  -Wheel <路径>          指定本地 .whl 文件供 uv tool install 安装（默认安装当前仓库目录）
  -WithHelperSkills      额外注册随包辅助技能（绝不覆盖目标目录中已存在的同名技能）
  -SkipToolInstall       跳过 uv tool install，仅注册技能与执行升级检查
  -DryRun                仅预览计划动作，不写入或删除任何文件
  -Help                  显示本帮助
"@
    exit 0
}

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ResolvedScriptDir = (Resolve-Path -LiteralPath $ScriptDir).Path
$SkillName = "xxn-lite-loop"
$BundledSkillsDir = Join-Path $ResolvedScriptDir "src\xxn_lite_loop\skills"

$HomeDir = if ($env:USERPROFILE) { $env:USERPROFILE } else { $HOME }

if (-not $SkipToolInstall) {
    $uvCmd = Get-Command uv -ErrorAction SilentlyContinue
    if (-not $uvCmd) {
        Write-Error "未找到 uv。请先安装 uv（无需系统 python3）：powershell -ExecutionPolicy ByPass -c `"irm https://astral.sh/uv/install.ps1 | iex`""
        exit 1
    }
    $InstallSrc = if ($Wheel) { $Wheel } else { $ResolvedScriptDir }
    if ($DryRun) {
        Write-Output "[dry-run] 将执行: uv tool install --force --reinstall `"$InstallSrc`""
    } else {
        & uv tool install --force --reinstall $InstallSrc
        if ($LASTEXITCODE -ne 0) {
            exit $LASTEXITCODE
        }
    }
}

$SkillRoots = @()
if ($Target) {
    $SkillRoots += $Target
} else {
    $SkillRoots += (Join-Path $HomeDir ".agents\skills")
    $ClaudeDir = Join-Path $HomeDir ".claude"
    if (Test-Path -LiteralPath $ClaudeDir -PathType Container) {
        $SkillRoots += (Join-Path $ClaudeDir "skills")
    }
}

function Test-SamePath([string]$PathA, [string]$PathB) {
    if (-not (Test-Path -LiteralPath $PathA) -or -not (Test-Path -LiteralPath $PathB)) {
        return $false
    }
    $NormA = (Resolve-Path -LiteralPath $PathA).Path.TrimEnd('\', '/')
    $NormB = (Resolve-Path -LiteralPath $PathB).Path.TrimEnd('\', '/')
    return [string]::Equals($NormA, $NormB, [System.StringComparison]::OrdinalIgnoreCase)
}

function Install-MainSkill([string]$RootDir) {
    $Dest = Join-Path $RootDir $SkillName
    if ((Test-SamePath $ResolvedScriptDir $Dest) -or (Test-Path -LiteralPath (Join-Path $Dest ".git"))) {
        Write-Output "[skip] 目标目录与源码仓库相同或为 Git 检出，跳过写操作: $Dest"
        return
    }

    if ($DryRun) {
        Write-Output "[dry-run] 将注册主技能 $SkillName -> $Dest"
        foreach ($Legacy in @("references", "scripts", "hooks")) {
            $LegacyPath = Join-Path $Dest $Legacy
            if (Test-Path -LiteralPath $LegacyPath) {
                Write-Output "[dry-run] 将清理目标安装目录旧 v2 副本: $LegacyPath"
            }
        }
        return
    }

    New-Item -ItemType Directory -Path $Dest -Force | Out-Null
    foreach ($Legacy in @("references", "scripts", "hooks")) {
        $LegacyPath = Join-Path $Dest $Legacy
        if (Test-Path -LiteralPath $LegacyPath) {
            Remove-Item -LiteralPath $LegacyPath -Recurse -Force
            Write-Output "已清理目标安装目录旧 v2 副本: $LegacyPath"
        }
    }

    Copy-Item -LiteralPath (Join-Path $ResolvedScriptDir "SKILL.md") -Destination (Join-Path $Dest "SKILL.md") -Force
    $ReadmePath = Join-Path $ResolvedScriptDir "README.md"
    if (Test-Path -LiteralPath $ReadmePath -PathType Leaf) {
        Copy-Item -LiteralPath $ReadmePath -Destination (Join-Path $Dest "README.md") -Force
    }
    Write-Output "已注册 $SkillName -> $Dest"
}

function Install-LoopHelpSkill([string]$RootDir) {
    $Src = Join-Path $BundledSkillsDir "loop-help"
    $SrcSkill = Join-Path $Src "SKILL.md"
    if (-not (Test-Path -LiteralPath $SrcSkill -PathType Leaf)) {
        return
    }
    $Dest = Join-Path $RootDir "loop-help"
    if (Test-Path -LiteralPath (Join-Path $Dest ".git")) {
        Write-Output "[skip] 目标目录为 Git 检出，跳过写操作: $Dest"
        return
    }
    if ($DryRun) {
        Write-Output "[dry-run] 将注册默认向导技能 loop-help -> $Dest"
        return
    }
    New-Item -ItemType Directory -Path $Dest -Force | Out-Null
    Copy-Item -LiteralPath $SrcSkill -Destination (Join-Path $Dest "SKILL.md") -Force
    Write-Output "已注册 loop-help -> $Dest"
}

function Install-HelperSkills([string]$RootDir) {
    if (-not (Test-Path -LiteralPath $BundledSkillsDir -PathType Container)) {
        return
    }
    foreach ($Child in Get-ChildItem -LiteralPath $BundledSkillsDir -Directory) {
        if ($Child.Name -eq "loop-help") {
            continue
        }
        if (-not (Test-Path -LiteralPath (Join-Path $Child.FullName "SKILL.md") -PathType Leaf)) {
            continue
        }
        $Dest = Join-Path $RootDir $Child.Name
        if (Test-Path -LiteralPath $Dest) {
            Write-Output "辅助技能已存在，跳过不覆盖: $Dest"
            continue
        }
        if ($DryRun) {
            Write-Output "[dry-run] 将注册辅助技能 $($Child.Name) -> $Dest"
        } else {
            New-Item -ItemType Directory -Path $RootDir -Force | Out-Null
            Copy-Item -LiteralPath $Child.FullName -Destination $Dest -Recurse -Force
            Write-Output "已注册辅助技能 $($Child.Name) -> $Dest"
        }
    }
}

function Test-LegacyGuardHookConflicts {
    $LoopHome = if ($env:XXN_LOOP_HOME) { $env:XXN_LOOP_HOME } else { Join-Path $HomeDir ".xxn-loop" }
    $CwdDir = (Get-Location).Path
    $Candidates = [System.Collections.Generic.List[string]]::new()
    foreach ($P in @(
        (Join-Path $HomeDir ".claude\settings.json"),
        (Join-Path $HomeDir ".claude\settings.local.json"),
        (Join-Path $HomeDir ".codex\hooks.json"),
        (Join-Path $HomeDir ".gemini\config\hooks.json"),
        (Join-Path $HomeDir ".agents\hooks.json"),
        (Join-Path $LoopHome "hooks.json"),
        (Join-Path $CwdDir ".claude\settings.json"),
        (Join-Path $CwdDir ".codex\hooks.json"),
        (Join-Path $CwdDir ".agents\hooks.json")
    )) {
        $Candidates.Add($P)
    }
    $AgyBase = Join-Path $HomeDir ".t3\userdata\providers\antigravity"
    if (Test-Path -LiteralPath $AgyBase -PathType Container) {
        foreach ($Inst in Get-ChildItem -LiteralPath $AgyBase -Force -ErrorAction SilentlyContinue) {
            $Hooks = Join-Path $Inst.FullName "config\hooks.json"
            if (Test-Path -LiteralPath $Hooks -PathType Leaf) {
                $Candidates.Add($Hooks)
            }
        }
    }
    $Seen = @{}
    $Found = $false
    foreach ($Cfg in $Candidates) {
        if (-not (Test-Path -LiteralPath $Cfg -PathType Leaf)) {
            continue
        }
        $Key = (Resolve-Path -LiteralPath $Cfg).Path.ToLowerInvariant()
        if ($Seen.ContainsKey($Key)) {
            continue
        }
        $Seen[$Key] = $true
        $Text = Get-Content -LiteralPath $Cfg -Raw -Encoding UTF8 -ErrorAction SilentlyContinue
        if ($Text -and $Text.Contains("guard-command.mjs")) {
            [Console]::Error.WriteLine("WARNING: 检测到旧版 v2 守门 Hook 引用 (guard-command.mjs): $Cfg")
            $Found = $true
        }
    }
    if ($Found) {
        [Console]::Error.WriteLine("WARNING: 请将上述旧版 guard-command.mjs 配置替换为 v3 守门脚本（运行 ``loop guard --print-hook-paths`` 获取 loop-guard.ps1 路径）。")
    }
}

foreach ($RootDir in $SkillRoots) {
    Install-MainSkill $RootDir
    Install-LoopHelpSkill $RootDir
    if ($WithHelperSkills) {
        Install-HelperSkills $RootDir
    }
}

Test-LegacyGuardHookConflicts

if ($DryRun) {
    Write-Output "预览完成（-DryRun 未做任何磁盘改动）。"
} else {
    Write-Output "安装完成。下一步可运行："
    Write-Output "  loop doctor"
    Write-Output "  loop init --dry-run"
}
