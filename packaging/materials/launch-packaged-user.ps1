param([string]$Mode,[string]$OperationId,[switch]$CallerHoldsProfileLock)
$ErrorActionPreference='Stop'
. 'C:\CodexRemoteWorker\worker-profile-guard.ps1'
$python='C:\CodexRemoteWorker\.runtime\python313\pythonw.exe'
$script='C:\CodexRemoteWorker-AppServer-8790\packaged-background.py'
if(-not(Test-Path -LiteralPath $python)){throw 'No pythonw.exe runtime'}
if($Mode -notin @('identity-probe','protocol-probe','protocol-probe-no-environment','doctor','serve')){throw 'Invalid mode'}
[void][Guid]::Parse($OperationId)
$activate = {
    if (!(Get-WorkerProfileLoaded)) { throw 'The service account profile is not mounted for package activation.' }
    if ([Security.Principal.WindowsIdentity]::GetCurrent().Name -ne "$env:COMPUTERNAME\CodexWorkerSvc") {
        throw 'Package activation requires CodexWorkerSvc.'
    }
    Invoke-CommandInDesktopPackage -PackageFamilyName 'OpenAI.Codex_2p2nqsd0c76g0' -AppId 'App' -Command $python -Args ('-X utf8 "'+$script+'" '+$Mode+' --operation-id '+$OperationId) -PreventBreakaway
}
if ($CallerHoldsProfileLock) { Assert-WorkerProfileLockHeld; & $activate }
else { Invoke-WorkerProfileOperation -Name "package-8787-$Mode" -Action $activate }
