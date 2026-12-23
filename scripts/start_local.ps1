# 文件用途：按需启动本地依赖、独立索引工作进程与接口服务，并等待就绪检查通过。

param([switch]$StartDependencies)

$ErrorActionPreference = 'Stop'
# 以脚本位置确定仓库根目录，避免启动位置影响相对路径。
$projectRoot = Split-Path -Parent $PSScriptRoot
# 使用项目虚拟环境解释器，确保接口与工作进程运行在同一依赖环境。
$pythonPath = Join-Path $projectRoot '.venv\Scripts\python.exe'
# 保存进程编号及标准输出、错误日志，便于后续启动复用。
$runtimeDir = Join-Path $projectRoot 'data\runtime'
if (-not (Test-Path -LiteralPath $pythonPath)) {
    throw 'Run uv sync --inexact --group dev in the project root first.'
}
New-Item -ItemType Directory -Path $runtimeDir -Force | Out-Null
Push-Location $projectRoot
try {
    # 1. 显式指定开关时先启动本地基础依赖。
    if ($StartDependencies) {
        & docker compose -p supermew --env-file .env -f deploy/docker-compose.yml up -d mysql redis etcd minio standalone
        if ($LASTEXITCODE -ne 0) { throw 'Dependency startup failed; check Docker output.' }
    }
    # 2. 从集中配置读取监听端口，先检查现有实例是否已就绪。
    $port = & $pythonPath -c 'from backend.core.config import get_settings; print(get_settings().app_port)'
    if ($LASTEXITCODE -ne 0) { throw 'Configuration validation failed.' }
    $baseUrl = "http://127.0.0.1:$port"
    try {
        $ready = Invoke-RestMethod -Uri "$baseUrl/health/ready" -TimeoutSec 5
        if ($ready.status -eq 'ok') {
            Write-Output "SuperMew is ready: $baseUrl"
            return
        }
    } catch { }
    # 3. 核对历史进程所属仓库与解释器，仅复用本项目进程。
    $statePath = Join-Path $runtimeDir 'processes.json'
    $state = @{ root = $projectRoot; port = [int]$port; processes = @{} }
    if (Test-Path -LiteralPath $statePath) {
        $previous = Get-Content -LiteralPath $statePath -Raw | ConvertFrom-Json
        if ($previous.root -eq $projectRoot) {
            foreach ($role in @('worker', 'api')) {
                $process = Get-Process -Id $previous.processes.$role -ErrorAction SilentlyContinue
                if ($process -and $process.Path -eq $pythonPath) {
                    $state.processes[$role] = $process.Id
                }
            }
        }
    }
    foreach ($role in @('worker', 'api')) {
        if ($state.processes.ContainsKey($role)) { continue }
        # 4. 对缺失的角色分别启动独立工作进程与接口进程。
        $arguments = if ($role -eq 'worker') { '-X utf8 -m backend.modules.documents.worker' } else { '-X utf8 -m backend.main' }
        $process = Start-Process -FilePath $pythonPath -ArgumentList $arguments -WorkingDirectory $projectRoot `
            -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $runtimeDir "$role.stdout.log") `
            -RedirectStandardError (Join-Path $runtimeDir "$role.stderr.log")
        $state.processes[$role] = $process.Id
    }
    $state | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $statePath -Encoding UTF8
    # 5. 轮询完整就绪检查，失败时通过运行目录日志定位原因。
    for ($attempt = 0; $attempt -lt 45; $attempt++) {
        try {
            $ready = Invoke-RestMethod -Uri "$baseUrl/health/ready" -TimeoutSec 5
            if ($ready.status -eq 'ok') {
                Write-Output "SuperMew is ready: $baseUrl"
                return
            }
        } catch { }
        Start-Sleep -Seconds 2
    }
    throw "Readiness failed. Inspect logs in $runtimeDir"
} finally {
    Pop-Location
}
