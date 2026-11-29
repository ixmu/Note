<#
deploy/fix-ssh-key.ps1 —— 修好「从这台 Windows 免密登 Debian 13 构建机」这条链路。
一次跑完三步：TCP 可达性 -> 私钥可非交互使用 -> ssh 握手。

两个必踩的历史坑（本脚本就是为它们写的，必须在沙箱外/真实用户下执行一次）：
  A. 口令：ssh-keygen 只要带上口令（-N 的空串参数被 shell 吞掉时会退化成交互式输入），
     私钥头部 KDF 就是 bcrypt；非交互 ssh 会永久卡在 Enter passphrase。
  B. ACL：在 Windows 沙箱里生成的文件，属主是沙箱账号（CodexSandboxOffline），
     真实用户没有权限。Windows OpenSSH 对私钥 ACL 强校验，会报
     "UNPROTECTED PRIVATE KEY FILE" 并忽略该密钥 -> Permission denied (publickey)。

用法：
  powershell -NoProfile -ExecutionPolicy Bypass -File deploy/fix-ssh-key.ps1
  加 -Force      强制重新生成密钥（公钥会变，要重新贴到服务器）
  加 -NoConnect  只修密钥，不发 ssh 握手
#>
[CmdletBinding()]
param([string] $KeyName = 'chinaip_ed25519', [switch] $Force, [switch] $NoConnect)
$ErrorActionPreference = 'Stop'

$root = Split-Path $PSScriptRoot -Parent
$dir  = Join-Path $root '.cache\ssh'
$key  = Join-Path $dir  $KeyName
$pub  = "$key.pub"
$cfg  = Join-Path $dir  'config'
New-Item -ItemType Directory -Force -Path $dir | Out-Null

function Step([string] $m){ Write-Host ("==> {0}" -f $m) -ForegroundColor Cyan }
function Good([string] $m){ Write-Host ("    OK    {0}" -f $m) -ForegroundColor Green }
function Bad([string] $m) { Write-Host ("    FAIL  {0}" -f $m) -ForegroundColor Red }

function CfgValue([string] $name){
  if(-not (Test-Path -LiteralPath $cfg)){ return $null }
  foreach($l in Get-Content -LiteralPath $cfg){
    if($l -match ('(?i)^\s*{0}\s+(\S+)' -f $name)){ return $Matches[1] }
  }
  return $null
}

function Test-KeyEncrypted([string] $p){
  if(-not (Test-Path -LiteralPath $p)){ return $false }
  try { $rawT = Get-Content -LiteralPath $p -Raw -ErrorAction Stop } catch { return $true }  # 读不动=不可用
  $lines = ($rawT) -split '\r?\n'
  $b64 = (($lines | Where-Object { $_ -notmatch '-----' -and $_.Trim() -ne '' }) -join '')
  try { $bytes = [Convert]::FromBase64String($b64) } catch { return $true }
  # Latin-1 逐字节映射，避免字符集转换吞掉字节
  return ([Text.Encoding]::GetEncoding(28591).GetString($bytes)).Contains('bcrypt')
}

$hostName = CfgValue 'HostName'
$portRaw  = CfgValue 'Port'
$userName = CfgValue 'User'
$port = 22
if($portRaw){ $port = [int]$portRaw }

Step ('[1/3] TCP {0}:{1}' -f $hostName, $port)
if([string]::IsNullOrWhiteSpace($hostName) -or $hostName -like '*REPLACE_ME*'){
  Bad 'config 的 HostName 还是占位符，先填服务器地址'
} else {
  $tcp = New-Object Net.Sockets.TcpClient
  $ar  = $tcp.BeginConnect($hostName, $port, $null, $null)
  if($ar.AsyncWaitHandle.WaitOne(6000) -and $tcp.Connected){
    Good ('{0}:{1} 端口开放' -f $hostName, $port)
  } else {
    Bad ('{0}:{1} 6 秒内连不上（安全组/防火墙/sshd 未监听/端口不是 {1}）' -f $hostName, $port)
  }
  $tcp.Close()
}

Step '[2/3] 私钥与 ACL'
if((Test-Path -LiteralPath $key) -and -not (Test-KeyEncrypted $key) -and -not $Force){
  Good '私钥已是无口令状态，跳过生成'
} else {
  if(Test-Path -LiteralPath $key){
    $bak = '{0}.enc-{1}.bak' -f $key, (Get-Date -Format 'yyyyMMddHHmmss')
    try { Move-Item -LiteralPath $key $bak -Force -ErrorAction Stop }
    catch {
      try { Remove-Item -LiteralPath $key -Force -ErrorAction Stop }
      catch { throw ('旧私钥既不能移动也不能删除（属主不是当前用户）。先在沙箱外/管理员 PowerShell 里删掉它，或用 -KeyName 换个文件名：{0}' -f $key) }
    }
    Write-Host ("    带口令的旧私钥已备份 -> {0}" -f $bak)
    if(Test-Path -LiteralPath $pub){ Remove-Item -LiteralPath $pub -Force }
  }
  # cmd /c 里的 "" 必然成为一个空 argv，不受 PowerShell 版本差异影响
  $cl = 'ssh-keygen -t ed25519 -f "{0}" -N "" -C codex-chinaip -q' -f $key
  cmd /c $cl
  if($LASTEXITCODE -ne 0){ throw ('ssh-keygen 失败，退出码 {0}' -f $LASTEXITCODE) }
  if(Test-KeyEncrypted $key){ throw '生成后私钥仍带口令，请手工检查' }
  Good '已生成无口令 ed25519 密钥'
}

$me = '{0}\{1}' -f $env:USERDOMAIN, $env:USERNAME
icacls $key /inheritance:r /grant ('{0}:(F)' -f $me) /grant '*S-1-5-18:(F)' | Out-Null
if($LASTEXITCODE -ne 0){ throw 'icacls 收紧 ACL 失败' }
$prev = $ErrorActionPreference
$ErrorActionPreference = 'Continue'
$y = (& ssh-keygen -y -f $key 2>&1) | ForEach-Object { "$_" }
$ErrorActionPreference = $prev
$pubLine = ($y | Where-Object { $_ -match '^(ssh-|ecdsa-)' } | Select-Object -First 1)
if(-not $pubLine){ throw ('私钥无法非交互导出公钥：{0}' -f ($y -join ' | ')) }
Set-Content -LiteralPath $pub -Value $pubLine -Encoding Ascii
Good ('ACL 只保留 {0} + SYSTEM' -f $me)
Write-Host '    公钥（追加到服务器 ~/.ssh/authorized_keys）：' -ForegroundColor Yellow
Write-Host ('      {0}' -f $pubLine)

if($NoConnect -or $hostName -like '*REPLACE_ME*'){ Step '[3/3] 跳过 ssh 握手'; return }
Step ('[3/3] ssh 免密握手 -> {0}@{1}:{2}' -f $userName, $hostName, $port)
$ErrorActionPreference = 'Continue'
$r = (& ssh -F $cfg -o BatchMode=yes -o ConnectTimeout=8 chinaip 'echo CHINAIP_SSH_OK; uname -sr; python3 -V' 2>&1) | ForEach-Object { "$_" }
$ErrorActionPreference = $prev
$r | ForEach-Object { Write-Host ("    {0}" -f $_) }
if(($LASTEXITCODE -eq 0) -and (($r -join '') -match 'CHINAIP_SSH_OK')){
  Good '远端免密可用，可以开始在 Debian 13 上调测开发'
} else {
  Bad '握手未通过'
  Write-Host '    最常见原因：公钥还没贴到服务器。在服务器上执行这一条：' -ForegroundColor Yellow
  Write-Host ('      mkdir -p ~/.ssh && chmod 700 ~/.ssh && echo ''{0}'' >> ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys' -f $pubLine)
}