$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [Text.Encoding]::UTF8
[Console]::OutputEncoding = [Text.Encoding]::UTF8
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
function Emit($v) { ConvertTo-Json -InputObject $v -Depth 8 -Compress }
function Allowed($e) {
  $p = Get-Process -Id $e.Current.ProcessId -ErrorAction Stop
  return $p.ProcessName.ToLowerInvariant() -notin @('cypher','cmd','powershell','pwsh','windowsterminal','wsl','regedit','mmc','taskmgr','consent','credentialuibroker','logonui','runas')
}
function Find-Window($q) {
  $items = [Windows.Automation.AutomationElement]::RootElement.FindAll([Windows.Automation.TreeScope]::Children,[Windows.Automation.Condition]::TrueCondition)
  $found = @()
  foreach ($e in $items) {
    try {
      if ($e.Current.Name -and (Allowed $e) -and $e.Current.Name.IndexOf($q,[StringComparison]::OrdinalIgnoreCase) -ge 0) { $found += $e }
    } catch {}
  }
  if ($found.Count -ne 1) { throw "Specify a unique window title; matched $($found.Count) windows." }
  return $found[0]
}
function Info($e) {
  if ($e.Current.IsPassword -or $e.Current.IsOffscreen) { return $null }
  $patterns = @($e.GetSupportedPatterns() | ForEach-Object { $_.ProgrammaticName.Replace('PatternIdentifiers.Pattern','').Replace('Identifiers.Pattern','') })
  return @{runtime=($e.GetRuntimeId() -join '.'); automation_id=$e.Current.AutomationId; control_handle=$e.Current.NativeWindowHandle; name=([string]$e.Current.Name).Substring(0,[Math]::Min(120,([string]$e.Current.Name).Length)); type=$e.Current.ControlType.ProgrammaticName; enabled=$e.Current.IsEnabled; patterns=$patterns}
}
function Collect-Text($window) {
  $walker = [Windows.Automation.TreeWalker]::ControlViewWalker
  $queue = New-Object 'System.Collections.Generic.Queue[object]'
  $queue.Enqueue(@($window,0))
  $parts = New-Object System.Collections.Generic.List[string]
  $visited = 0
  while ($queue.Count -gt 0 -and $visited -lt 250 -and $parts.Count -lt 80) {
    $pair = $queue.Dequeue(); $e = $pair[0]; $depth = [int]$pair[1]; $visited++
    try {
      if ($e.Current.IsPassword) { continue }
      $name = [string]$e.Current.Name
      if ($name -and -not $e.Current.IsOffscreen) {
        if ($name.Length -gt 160) { $name = $name.Substring(0,160) }
        $parts.Add($name)
      }
      if ($depth -lt 8) {
        $child=$walker.GetFirstChild($e)
        while ($null -ne $child -and $queue.Count -lt 250) { $queue.Enqueue(@($child,($depth+1))); $child=$walker.GetNextSibling($child) }
      }
    } catch {}
  }
  $text = [string]::Join("`n", $parts)
  if ($text.Length -gt 6000) { $text = $text.Substring(0,6000) }
  return $text
}
try {
  $q = [Console]::In.ReadToEnd() | ConvertFrom-Json
  if ($q.op -eq 'windows') {
    $out = @()
    $items = [Windows.Automation.AutomationElement]::RootElement.FindAll([Windows.Automation.TreeScope]::Children,[Windows.Automation.Condition]::TrueCondition)
    foreach ($e in $items) { try { if ($e.Current.Name -and (Allowed $e)) { $out += @{title=$e.Current.Name; pid=$e.Current.ProcessId} } } catch {} }
    Emit @{windows=@($out | Select-Object -First 40)}; exit 0
  }
  if ($q.op -eq 'observe') {
    if (-not ('CypherForeground' -as [type])) {
      Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class CypherForeground {
  [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
}
'@
    }
    $window = $null
    $items = [Windows.Automation.AutomationElement]::RootElement.FindAll([Windows.Automation.TreeScope]::Children,[Windows.Automation.Condition]::TrueCondition)
    if ($q.window) {
      $want = [string]$q.window
      foreach ($e in $items) {
        try {
          if (-not (Allowed $e) -or -not $e.Current.Name) { continue }
          if ($q.pid -and [int]$e.Current.ProcessId -ne [int]$q.pid) { continue }
          if ($e.Current.Name.Equals($want,[StringComparison]::Ordinal)) { $window = $e; break }
        } catch {}
      }
    } else {
      $hwnd = [CypherForeground]::GetForegroundWindow().ToInt64()
      foreach ($e in $items) {
        try {
          if ((Allowed $e) -and [int64]$e.Current.NativeWindowHandle -eq $hwnd) { $window = $e; break }
        } catch {}
      }
    }
    if ($null -eq $window) { Emit @{found=$false}; exit 0 }
    Emit @{found=$true; title=$window.Current.Name; pid=$window.Current.ProcessId; handle=$window.Current.NativeWindowHandle; text=(Collect-Text $window)}
    exit 0
  }
  if ($q.op -eq 'inspect') {
    $window = Find-Window ([string]$q.window)
  } else {
    # Resolve through the same desktop tree as inspection. FromHandle in a fresh
    # client can expose a different provider tree before UIA proxies initialize.
    $window = Find-Window ([string]$q.window_title)
    if ($null -eq $window -or $window.Current.NativeWindowHandle -ne $q.handle -or $window.Current.ProcessId -ne $q.pid -or -not (Allowed $window) -or $window.Current.Name -cne $q.window_title) { throw 'Window changed; inspect again.' }
  }
  $walker = [Windows.Automation.TreeWalker]::ControlViewWalker
  $queue = New-Object 'System.Collections.Generic.Queue[object]'
  $queue.Enqueue(@($window,0))
  $nodes = @(); $target = $null; $candidates = @(); $visited = 0
  while ($queue.Count -gt 0 -and $visited -lt 400) {
    $pair = $queue.Dequeue(); $e = $pair[0]; $depth = [int]$pair[1]; $visited++
    try {
      if ($e.Current.IsPassword) { continue }
      $info = Info $e
      if ($null -ne $info) {
        if ($q.op -eq 'inspect') { $nodes += $info }
        elseif ($info.name -ceq $q.name -and $info.type -ceq $q.type) {
          $identityOk = $true
          if ($q.automation_id -and $info.automation_id -cne $q.automation_id) { $identityOk = $false }
          if ($q.control_handle -and $info.control_handle -ne $q.control_handle) { $identityOk = $false }
          if ($identityOk) { $candidates += $e }
        }
      }
      if ($depth -lt 10) {
        $child=$walker.GetFirstChild($e)
        while ($null -ne $child -and $queue.Count -lt 400) { $queue.Enqueue(@($child,($depth+1))); $child=$walker.GetNextSibling($child) }
      }
    } catch { }
  }
  if ($q.op -eq 'inspect') {
    Emit @{title=$window.Current.Name; handle=$window.Current.NativeWindowHandle; pid=$window.Current.ProcessId; nodes=@($nodes | Select-Object -First 60); truncated=($visited -ge 400 -or $nodes.Count -gt 60)}
    exit 0
  }
  if ($candidates.Count -ne 1 -or ($queue.Count -gt 0 -and -not $q.control_handle)) { throw 'Target is missing or ambiguous; inspect again.' }
  $target = $candidates[0]
  if ($null -eq $target -or $target.Current.IsPassword -or $target.Current.IsOffscreen -or -not $target.Current.IsEnabled) { throw 'Target unavailable; inspect again.' }
  $actual=Info $target
  if ($actual.name -cne $q.name -or $actual.type -cne $q.type) { throw "Target changed; inspect again. Expected [$($q.name)] [$($q.type)], observed [$($actual.name)] [$($actual.type)]." }
  switch ($q.op) {
    'invoke' { ([Windows.Automation.InvokePattern]$target.GetCurrentPattern([Windows.Automation.InvokePattern]::Pattern)).Invoke() }
    'set_value' {
      $pattern=$null
      if ($target.TryGetCurrentPattern([Windows.Automation.ValuePattern]::Pattern,[ref]$pattern)) {
        if ($pattern.Current.IsReadOnly) { throw 'Field is read-only' }
        $pattern.SetValue([string]$q.text)
        if ($pattern.Current.Value -cne [string]$q.text) { throw 'Value verification failed' }
      } else {
        # Win32 multiline editors often expose TextPattern but no writable ValuePattern.
        # Only a known editor class on the exact UIA-observed HWND is eligible.
        $class=$target.Current.ClassName
        if (-not $q.control_handle -or ($class -notin @('Edit','RICHEDIT50W','RichEdit20W','RichEditD2DPT') -and -not $class.StartsWith('WindowsForms10.EDIT.'))) { throw 'This document does not expose a supported text-editing interface.' }
        Add-Type -TypeDefinition @'
using System;
using System.Text;
using System.Runtime.InteropServices;
public static class CypherEdit {
 [DllImport("user32.dll", EntryPoint="GetWindowLongW")]
 public static extern int Style(IntPtr h,int index);
 [DllImport("user32.dll", EntryPoint="SendMessageTimeoutW", CharSet=CharSet.Unicode, SetLastError=true)]
 public static extern IntPtr SetText(IntPtr h,uint m,IntPtr w,string text,uint flags,uint timeout,out UIntPtr result);
 [DllImport("user32.dll", EntryPoint="SendMessageTimeoutW", CharSet=CharSet.Unicode, SetLastError=true)]
 public static extern IntPtr ReadText(IntPtr h,uint m,IntPtr w,StringBuilder text,uint flags,uint timeout,out UIntPtr result);
}
'@
        $result=[UIntPtr]::Zero
        $hwnd=[IntPtr][long]$q.control_handle
        if (([CypherEdit]::Style($hwnd,-16) -band 2080) -ne 0) { throw 'Read-only and password editors cannot be changed.' }
        if ([CypherEdit]::SetText($hwnd,12,[IntPtr]::Zero,[string]$q.text,2,2000,[ref]$result) -eq [IntPtr]::Zero -or $result -eq [UIntPtr]::Zero) { throw 'Editor did not accept text.' }
        $buffer=New-Object Text.StringBuilder 12002
        if ([CypherEdit]::ReadText($hwnd,13,[IntPtr]12002,$buffer,2,2000,[ref]$result) -eq [IntPtr]::Zero -or $buffer.ToString() -cne [string]$q.text) { throw 'Editor text verification failed.' }
      }
    }
    'select' { ([Windows.Automation.SelectionItemPattern]$target.GetCurrentPattern([Windows.Automation.SelectionItemPattern]::Pattern)).Select() }
    'read' {
      $pattern=$null
      if ($target.TryGetCurrentPattern([Windows.Automation.TextPattern]::Pattern,[ref]$pattern)) { $text=$pattern.DocumentRange.GetText(12000) }
      elseif ($target.TryGetCurrentPattern([Windows.Automation.ValuePattern]::Pattern,[ref]$pattern)) { $text=$pattern.Current.Value }
      else { $text=$target.Current.Name }
      Emit @{text=([string]$text).Substring(0,[Math]::Min(12000,([string]$text).Length))}; exit 0
    }
    default { throw 'Unsupported UI operation' }
  }
  Emit @{ok=$true; operation=$q.op; target=$q.name}
} catch { Emit @{error=$_.Exception.Message}; exit 1 }
