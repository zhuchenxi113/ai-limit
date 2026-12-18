[CmdletBinding()]
param(
    [Parameter(Mandatory, Position=0)][ValidateSet('enable','disable','status','discover','repair','apply')][string]$Action,
    [ValidateSet('Anthropic','Cloudflare','Google','GitHub')][string[]]$Service,
    [string[]]$UplinkAlias,
    [string]$TunnelAlias = 'Meta',
    [ValidateSet('native','nat','mirrored')][string]$ClientMode = 'native',
    [string[]]$WslUplinkPrefix
)

$ErrorActionPreference = 'Stop'
$key = 'HKLM:\SOFTWARE\AI Limit\Windows Guard'
$nativeRule = 'AILimitGuard-6c70a96e-Native'
$wslRule = 'AILimitGuard-6c70a96e-WSL'
$wslCreator = '{40E0AC32-46A5-438A-A0B2-2B479E8F2E90}'

function Get-GuardState {
    if (!(Test-Path -LiteralPath $key)) { return $null }
    $raw = (Get-ItemProperty -LiteralPath $key).Configuration
    if (!$raw) { return [pscustomobject]@{ Phase = 'incomplete'; Routes = @() } }
    ConvertFrom-Json $raw
}

function Save-GuardState($State) {
    if (!(Test-Path -LiteralPath $key)) { New-Item -Path $key -Force | Out-Null }
    Set-ItemProperty -LiteralPath $key -Name Configuration -Value ($State | ConvertTo-Json -Compress -Depth 8)
}

function Get-GuardRules([string]$Store) {
    Get-NetFirewallRule -PolicyStore $Store | Where-Object Name -CEQ $nativeRule
    if (Get-Command Get-NetFirewallHyperVRule -ErrorAction SilentlyContinue) {
        Get-NetFirewallHyperVRule -PolicyStore $Store | Where-Object Name -CEQ $wslRule
    }
}

function Find-JournalRoute($Existing, $Recorded) {
    $Existing | Where-Object {
        $_.DestinationPrefix -eq $Recorded.Prefix -and $_.InterfaceIndex -eq $Recorded.Index -and
        $_.NextHop -eq $Recorded.Hop -and $_.RouteMetric -eq $Recorded.Metric
    }
}

function Invoke-GuardLinux($State, $Distribution, $Operation, $Device) {
    $code = [Convert]::ToBase64String([IO.File]::ReadAllBytes((Join-Path $PSScriptRoot 'ai-guard-wsl.py')))
    $launcher = "source=__import__('base64').b64decode('$code');exec(source)"
    $prefixes = ($State.Ranges | Where-Object { $_ -like '*:*' }) -join ','
    # Windows PowerShell can promote a WSL startup diagnostic to a terminating error.
    $ErrorActionPreference = 'Continue'
    $answer = @(& wsl.exe --distribution $Distribution --user root --exec /usr/bin/python3 -I -c $launcher $Operation $State.LinuxTable $Device $prefixes 2>&1)
    if ($LASTEXITCODE) { throw "IPv6 guard $Operation failed in $Distribution. $($answer -join ' ')" }
    $outputLines = @($answer | Where-Object { $_ -is [string] })
    if ($Operation -ne 'create' -and $outputLines.Count -ne 1) { throw "Invalid guard response for $Operation." }
    return ($outputLines -join '').Trim()
}

function Get-GuardDistributions {
    $names = @(wsl.exe --list --running --quiet | ForEach-Object {
        ($_ -replace '\x00','').Trim([char]0xfeff).Trim()
    } | Where-Object { $_ })
    if ($LASTEXITCODE -or !$names.Count) { throw 'Cannot confirm running WSL distributions.' }
    $names
}

function Get-TunnelAddresses($State, $Distribution) {
    $addresses = @(Get-NetIPAddress -InterfaceAlias $State.TunnelAlias -AddressFamily IPv6 |
        Where-Object { !([ipaddress]$_.IPAddress).IsIPv6LinkLocal -and !$_.SkipAsSource } |
        Select-Object -ExpandProperty IPAddress)
    if (!$addresses.Count) { throw 'Missing mirrored tunnel IPv6 address.' }
    $addresses -join ','
}

function Resolve-GuardTunnel($State, $Distribution) {
    $index = Invoke-GuardLinux $State $Distribution resolve (Get-TunnelAddresses $State $Distribution)
    if ($index -notmatch '^[1-9][0-9]*$') { throw 'Ambiguous WSL tunnel.' }
    $index
}

function Clear-Guard($State) {
    if ($State.ClientMode -eq 'mirrored' -and !(Get-Command Get-NetFirewallHyperVRule -ErrorAction SilentlyContinue)) {
        throw 'Cannot verify cleanup without the Hyper-V firewall commands.'
    }
    if ($State.LinuxTable) {
        foreach ($distribution in $State.Distributions) {
            $decision = Invoke-GuardLinux $State $distribution busy 0
            if ($decision -notin 'absent','idle') {
                throw "Protected IPv6 TCP connections remain in $distribution. Guard retained. Close clients and retry disable after retransmissions finish."
            }
        }
        foreach ($distribution in $State.Distributions) {
            Invoke-GuardLinux $State $distribution uninstall 0 | Out-Null
            $decision = Invoke-GuardLinux $State $distribution delete 0
            if ($decision -notin 'absent','removed') { throw 'WSL guard removal deferred. Retry disable.' }
        }
    }
    if ($State.Routes.Count) {
        $existing = @(Get-NetRoute -PolicyStore ActiveStore)
        foreach ($recorded in $State.Routes) {
            Find-JournalRoute $existing $recorded | Remove-NetRoute -Confirm:$false
        }
    }
    foreach ($rule in @(Get-GuardRules PersistentStore)) {
        if ($rule.Name -ceq $nativeRule) {
            Remove-NetFirewallRule -Name $nativeRule -PolicyStore PersistentStore
        } else {
            Remove-NetFirewallHyperVRule -Name $wslRule -PolicyStore PersistentStore
        }
    }
    if (@(Get-GuardRules PersistentStore).Count) { throw 'An AI Limit rule remains after cleanup.' }
    if ($State.Routes.Count) {
        $remaining = @(Get-NetRoute -PolicyStore ActiveStore)
        foreach ($recorded in $State.Routes) {
            if (Find-JournalRoute $remaining $recorded) { throw 'An AI Limit route remains after cleanup.' }
        }
    }
    if (Test-Path -LiteralPath $key) { Remove-Item -LiteralPath $key }
}

function Test-IPPrefix([string]$Address, [string]$Prefix) {
    $parts = $Prefix.Split('/')
    $addressBytes = ([ipaddress]$Address).GetAddressBytes()
    $networkBytes = ([ipaddress]$parts[0]).GetAddressBytes()
    if ($addressBytes.Length -ne $networkBytes.Length) { return $false }
    $bits = [int]$parts[1]
    for ($index = 0; $bits -gt 0; $index++) {
        $width = [Math]::Min(8, $bits)
        $mask = 256 - (1 -shl (8 - $width))
        if (($addressBytes[$index] -band $mask) -ne ($networkBytes[$index] -band $mask)) { return $false }
        $bits -= $width
    }
    return $true
}

function Get-UncoveredUplinkAddresses($State, $Adapter) {
    Get-NetIPAddress -InterfaceIndex $Adapter.ifIndex | Where-Object {
        $address = [ipaddress]$_.IPAddress
        !$address.IsIPv6LinkLocal -and !$address.IsIPv6Multicast -and !$_.SkipAsSource -and
        !($State.WslUplinkPrefix | Where-Object { Test-IPPrefix $address.ToString() $_ })
    }
}

function Test-RunningWslMode([string]$Expected) {
    $names = @(wsl.exe --list --running --quiet | ForEach-Object { ($_ -replace '\x00', '').Trim([char]0xfeff).Trim() } |
        Where-Object { $_ })
    if ($LASTEXITCODE -ne 0 -or !$names.Count) { return $false }
    foreach ($name in $names) {
        $mode = & wsl.exe --distribution $name --exec wslinfo --networking-mode
        if ($LASTEXITCODE -ne 0 -or $mode -ne $Expected) { return $false }
    }
    return $true
}

function Get-Drift($State, $Routes) {
    $adapters = @(Get-NetAdapter -IncludeHidden)
    $allow = @()
    foreach ($uplink in $State.Uplinks) {
        $interface = $adapters | Where-Object { [string]$_.InterfaceGuid -eq $uplink.Id -and $_.Name -eq $uplink.Name }
        if (!$interface) { "uplink_changed:$($uplink.Name)"; continue }
        $allow += $interface.ifIndex
        if ($State.ClientMode -eq 'mirrored' -and (Get-UncoveredUplinkAddresses $State $interface)) {
            "wsl_source_outside_configured_prefixes:$($uplink.Name)"
        }
    }
    $tunnel = $adapters | Where-Object { $_.Name -eq $State.TunnelAlias -and [string]$_.InterfaceGuid -eq $State.TunnelId -and $_.Status -eq 'Up' }
    if ($tunnel) { $allow += $tunnel.ifIndex } else { 'tunnel_unavailable_or_changed' }
    foreach ($route in $Routes | Where-Object { $_.DestinationPrefix -in '0.0.0.0/0','::/0' -and $_.InterfaceIndex -notin $allow }) {
        "unconfigured_default_route:$($route.InterfaceAlias):$($route.DestinationPrefix)"
    }
    $ownedRouteIndexes = @($State.Routes | ForEach-Object { $_.Index })
    foreach ($route in $Routes | Where-Object {
        $_.DestinationPrefix -notin '0.0.0.0/0','::/0' -and $_.InterfaceIndex -notin $ownedRouteIndexes -and
        ($_.InterfaceIndex -notin $allow -or ($State.ClientMode -eq 'nat' -and $_.InterfaceIndex -ne $tunnel.ifIndex))
    }) {
        $base, $size = $route.DestinationPrefix.Split('/')
        foreach ($prefix in $State.Ranges) {
            $target, $length = $prefix.Split('/')
            if (([int]$size -ge [int]$length -and (Test-IPPrefix $base $prefix)) -or
                ($route.InterfaceIndex -notin $allow -and (Test-IPPrefix $target $route.DestinationPrefix))) {
                "unconfigured_target_route:$($route.InterfaceAlias):$($route.DestinationPrefix)"
                break
            }
        }
    }
    foreach ($profile in Get-NetFirewallProfile -PolicyStore ActiveStore) {
        if ($profile.Enabled -ne 'True' -or $profile.AllowLocalFirewallRules -eq 'False') {
            "firewall_profile_unavailable:$($profile.Name)"
        }
    }
    if ($State.ClientMode -eq 'mirrored') {
        if (!$State.LinuxTable) { 'wsl_ipv6_filter_missing' }
        elseif ($State.Phase -eq 'installed') {
            try {
                foreach ($distribution in Get-GuardDistributions) {
                    $index = Resolve-GuardTunnel $State $distribution
                    if ($distribution -notin $State.Distributions -or
                        (Invoke-GuardLinux $State $distribution verify 0) -ne 'installed' -or
                        (Invoke-GuardLinux $State $distribution count $index) -notmatch '^\d+$') {
                        "wsl_ipv6_filter_changed:$distribution"
                    }
                }
            } catch { "wsl_ipv6_unverified:$($_.Exception.Message)" }
        }
        if (!(Get-Command Get-NetFirewallHyperVVMSetting -ErrorAction SilentlyContinue)) { 'wsl_firewall_unavailable' }
        else {
            $creator = Get-NetFirewallHyperVVMSetting -PolicyStore ActiveStore -Name $wslCreator
            if ($creator.Enabled -ne 'True' -or $creator.AllowLocalFirewallRules -eq 'False') { 'wsl_firewall_unavailable' }
        }
        if ($tunnel) {
            $tunnelAddresses = @(Get-NetIPAddress -InterfaceIndex $tunnel.ifIndex | Where-Object { !$_.SkipAsSource })
            foreach ($address in $tunnelAddresses.IPAddress) {
                if ($State.WslUplinkPrefix | Where-Object { Test-IPPrefix $address $_ }) { "wsl_source_prefix_overlaps_tunnel:$address" }
            }
        }
    }
    foreach ($recorded in $State.Routes) {
        if (!(Find-JournalRoute $Routes $recorded)) { "route_missing:$($recorded.Prefix):$($recorded.Index)" }
    }
    if ($State.ClientMode -ne 'native' -and !(Test-RunningWslMode $State.ClientMode)) { 'wsl_mode_unconfirmed_or_changed' }
}

function Show-GuardAdapters {
    $defaults = @(Get-NetRoute -PolicyStore ActiveStore | Where-Object DestinationPrefix -in '0.0.0.0/0','::/0')
    $addresses = @(Get-NetIPAddress | Where-Object { !$_.SkipAsSource -and !([ipaddress]$_.IPAddress).IsIPv6LinkLocal })
    $items = foreach ($nic in Get-NetAdapter | Where-Object Status -eq 'Up') {
        $prefixes = foreach ($entry in $addresses | Where-Object InterfaceIndex -eq $nic.ifIndex) {
            "$($entry.IPAddress)/$($entry.PrefixLength)"
        }
        @{Name=$nic.Name; Default=($nic.ifIndex -in $defaults.InterfaceIndex); Prefixes=@($prefixes)}
    }
    @{Adapters=@($items)} | ConvertTo-Json -Depth 5
}

function Show-GuardStatus($State) {
    $stored = @(Get-GuardRules PersistentStore | Select-Object -ExpandProperty Name)
    $effective = @(Get-GuardRules ActiveStore | Where-Object {
        $_.Enabled -eq 'True' -and $_.Action -eq 'Block' -and $_.Direction -eq 'Outbound'
    } | Select-Object -ExpandProperty Name)
    $issues = @()
    $result = 'disabled'
    if ($State -or $stored.Count -or $effective.Count) {
        $result = 'degraded'
        if ($State.Phase -eq 'installed') {
            $issues = @(Get-Drift $State @(Get-NetRoute -PolicyStore ActiveStore))
            $required = @($nativeRule)
            if ($State.ClientMode -eq 'mirrored') { $required += $wslRule }
            $issues += @($required | Where-Object { $_ -notin $stored -or $_ -notin $effective } | ForEach-Object { "rule_missing:$_" })
            if (!$issues.Count) { $result = 'configured' }
        } else {
            $issues = @('installation_incomplete_or_untracked_rules')
        }
    }
    [pscustomobject]@{
        Status = $result; ClientMode = $State.ClientMode; Services = $State.Services
        Tunnel = $State.TunnelAlias; Uplinks = @($State.Uplinks | ForEach-Object { $_.Name })
        Prefixes = @($State.WslUplinkPrefix)
        StoredRules = $stored; ActiveRules = $effective; Issues = $issues
    } | ConvertTo-Json -Depth 5
    if ($result -eq 'degraded') { if ($GuardRoot) { $global:GuardExit = 2 } else { exit 2 } }
}

function New-GuardState {
    if (!$Service -or !$UplinkAlias) { throw 'Enable requires -Service and -UplinkAlias.' }
    if ($ClientMode -eq 'mirrored' -and !$WslUplinkPrefix) { throw 'Mirrored WSL2 requires -WslUplinkPrefix.' }
    if ($ClientMode -ne 'mirrored' -and $WslUplinkPrefix) { throw 'WSL uplink prefixes apply only to mirrored mode.' }
    foreach ($prefix in $WslUplinkPrefix) {
        if ($prefix -notmatch '^([0-9a-fA-F:.]+)/([1-9][0-9]{0,2})$') { throw "Invalid WSL prefix: $prefix" }
        $ip = [ipaddress]::Parse($Matches[1])
        if ([int]$Matches[2] -gt 8 * $ip.GetAddressBytes().Length) { throw "Invalid WSL prefix: $prefix" }
    }
    $adapters = @(Get-NetAdapter -IncludeHidden)
    $uplinks = @(foreach ($alias in ($UplinkAlias | Sort-Object -Unique)) {
        $adapter = $adapters | Where-Object Name -EQ $alias
        if (!$adapter -or $alias -eq $TunnelAlias -or $alias -match '[*?\[\]]') { throw "Invalid uplink: $alias" }
        @{Name = $adapter.Name; Id = [string]$adapter.InterfaceGuid}
    })
    $tunnel = $adapters | Where-Object { $_.Name -eq $TunnelAlias -and $_.Status -eq 'Up' }
    if (!$tunnel -or $TunnelAlias -match '[*?\[\]]') { throw 'The tunnel adapter must be up when enabling.' }
    $groups = Get-Content -Raw -LiteralPath (Join-Path $PSScriptRoot 'ai-guard-networks.json') | ConvertFrom-Json
    $ranges = @(foreach ($group in $Service) { $groups.$group }) | Sort-Object -Unique
    if (!$ranges) { throw 'No target networks.' }
    @{
        Phase = 'installing'; Services = @($Service | Sort-Object -Unique); Ranges = @($ranges)
        TunnelId = [string]$tunnel.InterfaceGuid; TunnelAlias = $TunnelAlias
        Uplinks = $uplinks; ClientMode = $ClientMode; WslUplinkPrefix = @($WslUplinkPrefix); Routes = @()
    }
}

function Get-NatRoutes($State, $Existing) {
    $tunnel = Get-NetAdapter -IncludeHidden | Where-Object Name -EQ $State.TunnelAlias
    foreach ($prefix in $State.Ranges) {
        $address, $length = $prefix.Split('/')
        $family = if ($address.Contains(':')) { 'IPv6' } else { 'IPv4' }
        $loopback = if ($family -eq 'IPv6') { '::1' } else { '127.0.0.1' }
        if ($Existing | Where-Object {
            $base, $size = $_.DestinationPrefix.Split('/')
            [int]$size -ge [int]$length -and (Test-IPPrefix $base $prefix)
        }) { throw "An exact or more specific route already exists for $prefix." }
        $parents = @($Existing | Where-Object {
            $base, $size = $_.DestinationPrefix.Split('/')
            $_.InterfaceIndex -eq $tunnel.ifIndex -and [int]$size -lt [int]$length -and
            (Test-IPPrefix $address $_.DestinationPrefix)
        } | Sort-Object @{Expression={[int]($_.DestinationPrefix.Split('/')[1])};Descending=$true},RouteMetric)
        if (!$parents.Count) { throw "The tunnel has no parent route for $prefix." }
        $loopIndex = (Get-NetIPAddress -IPAddress $loopback).InterfaceIndex
        $onLink = if ($family -eq 'IPv6') { '::' } else { '0.0.0.0' }
        @{Prefix=$prefix; Index=$loopIndex; Hop=$onLink; Metric=4000}
        @{Prefix=$prefix; Index=$tunnel.ifIndex; Hop=$parents[0].NextHop; Metric=1}
    }
}

function Add-NativeBlock($state) {
    New-NetFirewallRule -Name $nativeRule -DisplayName 'AI Limit Guard (Windows)' -PolicyStore PersistentStore `
        -Direction Outbound -Action Block -InterfaceAlias @($state.Uplinks.Name) -RemoteAddress $state.Ranges -Profile Any | Out-Null
}
function Add-MirroredBlock($state) {
    New-NetFirewallHyperVRule -Name $wslRule -DisplayName 'AI Limit Guard (WSL mirrored)' -PolicyStore PersistentStore `
        -Direction Outbound -Action Block -VMCreatorId $wslCreator -LocalAddresses $state.WslUplinkPrefix -RemoteAddresses $state.Ranges | Out-Null
}

function Install-Guard($state) {
    $ClientMode = $state.ClientMode
    Save-GuardState $state
    try {
        Add-NativeBlock $state
        if ($ClientMode -eq 'mirrored') {
            foreach ($distribution in $state.Distributions) {
                $index = Resolve-GuardTunnel $state $distribution
                if ($index -ne $state.LinuxIndex) { throw 'Inconsistent mirrored interfaces.' }
                Invoke-GuardLinux $state $distribution install (Get-TunnelAddresses $state $distribution) | Out-Null
                if ((Invoke-GuardLinux $state $distribution busy 0) -eq 'absent') {
                    Invoke-GuardLinux $state $distribution create $index | Out-Null
                }
                if ((Invoke-GuardLinux $state $distribution count $index) -notmatch '^\d+$') { throw 'WSL guard verification failed.' }
            }
            Add-MirroredBlock $state
        }
        foreach ($route in $state.Routes) {
            New-NetRoute -DestinationPrefix $route.Prefix -InterfaceIndex $route.Index -NextHop $route.Hop `
                -RouteMetric $route.Metric -PolicyStore ActiveStore | Out-Null
        }
        $active = @(Get-GuardRules ActiveStore | Where-Object {
            $_.Enabled -eq 'True' -and $_.Action -eq 'Block' -and $_.Direction -eq 'Outbound'
        } | Select-Object -ExpandProperty Name)
        if ($nativeRule -notin $active -or ($ClientMode -eq 'mirrored' -and $wslRule -notin $active)) {
            throw 'The requested rules did not appear in the active policy.'
        }
        $issues = @(Get-Drift $state @(Get-NetRoute -PolicyStore ActiveStore))
        if ($issues.Count) { throw ($issues -join ', ') }
        $state.Phase = 'installed'
        Save-GuardState $state
    } catch {
        $failure = $_
        $state.Phase = 'incomplete'
        try { Clear-Guard $state } catch { throw "$failure Cleanup failed: $_. Run disable again." }
        throw $failure
    }
}

function Repair-Guard($state) {
    if ($state.Phase -ne 'installed') { throw 'No complete policy to repair.' }
    $routes = @(Get-NetRoute -PolicyStore ActiveStore)
    $problems = @(Get-Drift $state $routes | Where-Object { $_ -notmatch '^route_missing:' })
    if ($problems.Count) { throw ($problems -join ', ') }
    $stored = @(Get-GuardRules PersistentStore | Select-Object -ExpandProperty Name)
    if ($nativeRule -notin $stored) { Add-NativeBlock $state }
    if ($state.ClientMode -eq 'mirrored' -and $wslRule -notin $stored) { Add-MirroredBlock $state }
    if ($state.ClientMode -ne 'nat') { return }
    # Restore only recorded routes. Never take over a route owned by another app.
    $others = @($routes | Where-Object { $r = $_; !($state.Routes | Where-Object { Find-JournalRoute @($r) $_ }) })
    $expected = @(Get-NatRoutes $state $others)
    foreach ($entry in $state.Routes) {
        if (!(Find-JournalRoute $routes $entry)) {
            if (!($expected | Where-Object { $_.Prefix -eq $entry.Prefix -and $_.Index -eq $entry.Index -and $_.Hop -eq $entry.Hop -and $_.Metric -eq $entry.Metric })) {
                throw 'Tunnel route changed. Review the selected interfaces.'
            }
            New-NetRoute -DestinationPrefix $entry.Prefix -InterfaceIndex $entry.Index -NextHop $entry.Hop -RouteMetric $entry.Metric -PolicyStore ActiveStore | Out-Null
        }
    }
}

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
if (![Environment]::Is64BitProcess) { throw 'Run this command in 64-bit PowerShell.' }
if ($Action -notin 'status','discover' -and !$isAdmin) { throw 'Run this command from an elevated PowerShell session.' }

if ($Action -eq 'discover') { Show-GuardAdapters; return }
$lock = [Threading.Mutex]::new($false, 'Global\AILimitGuard-6c70a96e')
$locked = $false
try {
    try { $locked = $lock.WaitOne([TimeSpan]::FromSeconds(5)) }
    catch [Threading.AbandonedMutexException] { $locked = $true }
    if (!$locked) { throw 'Another AI Limit guard command is running.' }
    $state = Get-GuardState
    switch ($Action) {
        'status' { Show-GuardStatus $state }
        'disable' { Clear-Guard $state; Show-GuardStatus $null }
        'repair' {
            Repair-Guard $state
            Show-GuardStatus $state
        }
        { $_ -in 'apply','enable' } {
            $previous = $state
            if ($previous) {
                if ($Action -ne 'apply' -or $previous.Phase -ne 'installed') { throw 'Disable the previous policy before enabling a new one.' }
            } elseif (@(Get-GuardRules PersistentStore).Count) { throw 'Untracked guard rules.' }
            $state = New-GuardState
            if ($ClientMode -eq 'mirrored') {
                $state.LinuxTable = 'ailimit_guard_' + [guid]::NewGuid().ToString('N')
                $state.Distributions = @(Get-GuardDistributions)
                $state.LinuxIndex = Resolve-GuardTunnel $state $state.Distributions[0]
            }
            $routes = @(Get-NetRoute -PolicyStore ActiveStore)
            $issues = @(Get-Drift $state $routes)
            if ($issues.Count) { throw ($issues -join ', ') }
            if ($previous) {
                Clear-Guard $previous
            }
            try {
                if ($ClientMode -eq 'nat') { $state.Routes = @(Get-NatRoutes $state @(Get-NetRoute -PolicyStore ActiveStore)) }
                Install-Guard $state
            } catch {
                $reason = $_
                if ($previous -and !(Get-GuardState)) {
                    $previous.Phase = 'installing'
                    Install-Guard $previous
                }
                throw $reason
            }
            Show-GuardStatus $state
        }
    }
} finally {
    if ($locked) { $lock.ReleaseMutex() }
    $lock.Dispose()
}
