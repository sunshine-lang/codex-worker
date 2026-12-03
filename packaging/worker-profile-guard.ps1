# Shared by all three installed Workers, in both Windows PowerShell and PowerShell 7.
$WorkerProfileGuardSource = $PSCommandPath

function Install-WorkerProfileGuard {
    $base = 'C:\CodexRemoteWorker'
    $destination = Join-Path $base 'worker-profile-guard.ps1'
    # A permanent, read-only-to-the-service lock file; never unlink it to break a lock.
    $path = Join-Path $base 'worker-profile.lock'
    if (![IO.File]::Exists($path)) {
        try { [IO.File]::Open($path,'CreateNew','Write','Read').Dispose() }
        catch [IO.IOException] { if (![IO.File]::Exists($path)) { throw } }
    }
    $lease = Enter-WorkerProfileLock
    try {
        if (!(Test-Path -LiteralPath $destination) -or
            (Get-FileHash $WorkerProfileGuardSource).Hash -ne (Get-FileHash $destination).Hash) {
            $stage = "$destination.$([guid]::NewGuid().ToString('N')).tmp"
            try {
                [IO.File]::Copy($WorkerProfileGuardSource,$stage)
                if ([IO.File]::Exists($destination)) {
                    [IO.File]::Replace($stage,$destination,[System.Management.Automation.Language.NullString]::Value)
                } else { [IO.File]::Move($stage,$destination) }
            } finally { if ([IO.File]::Exists($stage)) { [IO.File]::Delete($stage) } }
        }
        if (![Diagnostics.EventLog]::SourceExists('CodexWorkerProfile')) {
            [Diagnostics.EventLog]::CreateEventSource('CodexWorkerProfile','Application')
        }
    } finally { $lease.Dispose() }
}

function Enter-WorkerProfileLock {
    $path = 'C:\CodexRemoteWorker\worker-profile.lock'
    $deadline = [datetime]::UtcNow.AddMinutes(4)
    while ($true) {
        try { return [IO.File]::Open($path, 'Open', 'Read', 'None') }
        catch [IO.IOException] {
            if (($_.Exception.GetBaseException().HResult -band 0xffff) -notin 32,33 -or
                [datetime]::UtcNow -ge $deadline) { throw }
            Start-Sleep -Milliseconds 150
        }
    }
}

function Assert-WorkerProfileLockHeld {
    try { $probe = [IO.File]::Open('C:\CodexRemoteWorker\worker-profile.lock','Open','Read','None') }
    catch [IO.IOException] {
        if (($_.Exception.GetBaseException().HResult -band 0xffff) -in 32,33) { return }
        throw
    }
    $probe.Dispose()
    throw 'The parent must hold the service-account profile lock.'
}

function Write-WorkerProfileEvent([string]$Message, [int]$Id = 7700) {
    $level = if ($Id -eq 7702) {'Error'} else {'Information'}
    try { [Diagnostics.EventLog]::WriteEntry('CodexWorkerProfile', "pid=$PID $Message", $level, $Id) }
    catch { Write-Warning "Worker profile event $Id : $Message" }
}

function Get-WorkerProfileLoaded {
    $expected = 'C:\Users\CodexWorkerSvc'
    $account = [Security.Principal.NTAccount]::new($env:COMPUTERNAME, 'CodexWorkerSvc')
    $sid = $account.Translate([Security.Principal.SecurityIdentifier]).Value
    $key = "HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList\$sid"
    $registered = [Environment]::ExpandEnvironmentVariables((Get-ItemProperty -LiteralPath $key -Name ProfileImagePath -ErrorAction Stop).ProfileImagePath)
    if ($registered -ne $expected -or (Test-Path -LiteralPath "$key.bak" -ErrorAction Stop)) {
        throw "Invalid profile registration for CodexWorkerSvc: $registered (check ProfileList and .bak)."
    }
    if (-not ('WorkerProfile.DosDevice' -as [type])) {
        # A secondary logon can inherit the administrator's TEMP. Windows PowerShell compiles here.
        $savedTemp = $env:TEMP
        $savedTmp = $env:TMP
        try {
            if ([Security.Principal.WindowsIdentity]::GetCurrent().User.Value -eq $sid) {
                $env:TEMP = Join-Path $expected 'AppData\Local\Temp'
                $env:TMP = $env:TEMP
            }
            Add-Type -Namespace WorkerProfile -Name DosDevice -MemberDefinition @'
[System.Runtime.InteropServices.DllImport("kernel32.dll", CharSet=System.Runtime.InteropServices.CharSet.Unicode, SetLastError=true)]
public static extern uint QueryDosDevice(string name, System.Text.StringBuilder target, int size);
'@
        } finally { $env:TEMP = $savedTemp; $env:TMP = $savedTmp }
    }
    $target = [Text.StringBuilder]::new(1024)
    if (![WorkerProfile.DosDevice]::QueryDosDevice('C:', $target, $target.Capacity)) { throw 'Cannot resolve the NT device for C:' }
    $table = Get-Item -LiteralPath 'HKLM:\SYSTEM\CurrentControlSet\Control\hivelist' -ErrorAction Stop
    $loaded = @()
    foreach ($pair in @(@($sid,'NTUSER.DAT'),@("${sid}_Classes",'AppData\Local\Microsoft\Windows\UsrClass.dat'))) {
        $file = Join-Path $expected $pair[1]
        if (!(Test-Path -LiteralPath $file -PathType Leaf -ErrorAction Stop)) { throw "Missing profile hive: $file" }
        $mounted = ([string]$table.GetValue(('\REGISTRY\USER\' + $pair[0]))).TrimEnd([char]0)
        $exists = Test-Path -LiteralPath ('Registry::HKEY_USERS\' + $pair[0]) -ErrorAction Stop
        if ($exists -ne [bool]$mounted -or ($mounted -and $mounted -ne ($target.ToString() + $file.Substring(2)))) {
            throw "Unexpected backing file for $($pair[0]): '$mounted' (expected $file)."
        }
        $loaded += $exists
    }
    if ($loaded[0] -ne $loaded[1]) { throw 'Only one of the two CodexWorkerSvc profile hives is mounted.' }
    return $loaded[0]
}

function Invoke-WorkerProfileOperation {
    param([string]$Name,[scriptblock]$Action,[switch]$RequireLoadedAfter,[switch]$Quiet)
    $lock = Enter-WorkerProfileLock
    try {
        $mounted = Get-WorkerProfileLoaded
        if (!$Quiet) { Write-WorkerProfileEvent "$Name before loaded=$mounted" }
        try { & $Action (!$mounted) }
        finally {
            $after = Get-WorkerProfileLoaded
            if ($RequireLoadedAfter -and !$after) { throw "$Name ended with the service profile unloaded." }
            if (!$Quiet) { Write-WorkerProfileEvent "$Name after loaded=$after" 7701 }
        }
    } catch {
        Write-WorkerProfileEvent "$Name failed: $($_.Exception.Message)" 7702
        throw
    } finally { $lock.Dispose() }
}
