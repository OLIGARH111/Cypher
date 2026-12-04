$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [Text.Encoding]::UTF8
[Console]::OutputEncoding = [Text.Encoding]::UTF8
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
$AE = [Windows.Automation.AutomationElement]
function Emit($v) { ConvertTo-Json -InputObject $v -Depth 8 -Compress }

# One cross-process round trip per element instead of one per property.
$script:Cache = New-Object Windows.Automation.CacheRequest
foreach ($p in @($AE::NameProperty, $AE::ControlTypeProperty, $AE::AutomationIdProperty, $AE::NativeWindowHandleProperty,
                 $AE::ProcessIdProperty, $AE::IsEnabledProperty, $AE::IsOffscreenProperty, $AE::IsPasswordProperty,
                 $AE::ClassNameProperty, $AE::RuntimeIdProperty,
                 $AE::IsInvokePatternAvailableProperty, $AE::IsValuePatternAvailableProperty,
                 $AE::IsTogglePatternAvailableProperty, $AE::IsSelectionItemPatternAvailableProperty,
                 $AE::IsExpandCollapsePatternAvailableProperty, $AE::IsTextPatternAvailableProperty,
                 $AE::IsScrollItemPatternAvailableProperty)) { $script:Cache.Add($p) }
$script:Cache.AutomationElementMode = [Windows.Automation.AutomationElementMode]::Full
# Active for every FindAll/TreeWalker call on this thread.
$script:Cache.Push()
$script:PatternProps = [ordered]@{
  Invoke=$AE::IsInvokePatternAvailableProperty; Value=$AE::IsValuePatternAvailableProperty;
  Toggle=$AE::IsTogglePatternAvailableProperty; SelectionItem=$AE::IsSelectionItemPatternAvailableProperty;
  ExpandCollapse=$AE::IsExpandCollapsePatternAvailableProperty; Text=$AE::IsTextPatternAvailableProperty;
  ScrollItem=$AE::IsScrollItemPatternAvailableProperty }
$script:Blocked = @('cypher','cmd','powershell','pwsh','windowsterminal','wsl','regedit','mmc','taskmgr','consent','credentialuibroker','logonui','runas')
$script:ProcNames = @{}

function Prop($e, $p) { try { return $e.GetCachedPropertyValue($p) } catch { return $e.GetCurrentPropertyValue($p) } }
function ProcName([int]$id) {
  if (-not $script:ProcNames.ContainsKey($id)) {
    try { $script:ProcNames[$id] = (Get-Process -Id $id -ErrorAction Stop).ProcessName.ToLowerInvariant() } catch { $script:ProcNames[$id] = $null }
  }
  return $script:ProcNames[$id]
}
function Allowed($e) {
  $name = ProcName ([int](Prop $e $AE::ProcessIdProperty))
  return ($null -ne $name) -and ($name -notin $script:Blocked)
}
function IsElevated([int]$id) {
  # A non-elevated client cannot open a handle to an elevated process (UIPI also hides its UI tree).
  try { $null = [Diagnostics.Process]::GetProcessById($id).Handle; return $false } catch { return $true }
}
function TopWindows {
  $list = @()
  $items = $AE::RootElement.FindAll([Windows.Automation.TreeScope]::Children, [Windows.Automation.Condition]::TrueCondition)
  foreach ($e in $items) {
    try {
      $title = [string](Prop $e $AE::NameProperty)
      if ($title -and (Allowed $e)) { $list += $e }
    } catch {}
  }
  return $list
}
function Pick($found, $label) {
  if ($found.Count -eq 1) { return $found[0] }
  # Hidden/cloaked duplicates are common (UWP hosts, tray windows): prefer what is on screen.
  $visible = @($found | Where-Object { -not (Prop $_ $AE::IsOffscreenProperty) })
  if ($visible.Count -eq 1) { return $visible[0] }
  if ($found.Count -eq 0) { return $null }
  $titles = (@($found | Select-Object -First 8 | ForEach-Object { '"' + (Prop $_ $AE::NameProperty) + '"' }) -join ', ')
  throw "AMBIGUOUS_WINDOW: $($found.Count) windows match '$label': $titles. Use the full title."
}
function Find-Window([string]$q) {
  $all = TopWindows
  $exact = @($all | Where-Object { ([string](Prop $_ $AE::NameProperty)).Equals($q, [StringComparison]::OrdinalIgnoreCase) })
  $w = Pick $exact $q
  if ($null -ne $w) { return $w }
  $partial = @($all | Where-Object { ([string](Prop $_ $AE::NameProperty)).IndexOf($q, [StringComparison]::OrdinalIgnoreCase) -ge 0 })
  $w = Pick $partial $q
  if ($null -eq $w) { throw "WINDOW_NOT_FOUND: no window title contains '$q'." }
  return $w
}
function Find-WindowByHandle($handle, $procId) {
  # Titles change while working (unsaved '*', active tab, document name); the HWND and PID do not.
  foreach ($e in (TopWindows)) {
    if ([int64](Prop $e $AE::NativeWindowHandleProperty) -eq [int64]$handle -and [int](Prop $e $AE::ProcessIdProperty) -eq [int]$procId) { return $e }
  }
  throw 'WINDOW_GONE: the window was closed; inspect again.'
}
function Restore($window) {
  $p = $null
  if ($window.TryGetCurrentPattern([Windows.Automation.WindowPattern]::Pattern, [ref]$p) -and
      $p.Current.WindowVisualState -eq [Windows.Automation.WindowVisualState]::Minimized) {
    $p.SetWindowVisualState([Windows.Automation.WindowVisualState]::Normal); Start-Sleep -Milliseconds 400
  }
}
function Info($e) {
  if (Prop $e $AE::IsPasswordProperty) { return $null }
  $patterns = @(); foreach ($k in $script:PatternProps.Keys) { if (Prop $e $script:PatternProps[$k]) { $patterns += $k } }
  $name = [string](Prop $e $AE::NameProperty)
  if ($name.Length -gt 120) { $name = $name.Substring(0, 120) }
  $rid = Prop $e $AE::RuntimeIdProperty
  return @{runtime=($(if ($rid) { $rid -join '.' } else { '' })); automation_id=[string](Prop $e $AE::AutomationIdProperty);
           control_handle=[int64](Prop $e $AE::NativeWindowHandleProperty); name=$name;
           type=(Prop $e $AE::ControlTypeProperty).ProgrammaticName; enabled=[bool](Prop $e $AE::IsEnabledProperty);
           offscreen=[bool](Prop $e $AE::IsOffscreenProperty); patterns=$patterns}
}
function Walk($window, [int]$maxVisit, [int]$maxDepth, [int]$budgetMs, [scriptblock]$onNode) {
  $walker = [Windows.Automation.TreeWalker]::ControlViewWalker
  $queue = New-Object 'System.Collections.Generic.Queue[object]'
  $queue.Enqueue(@($window, 0))
  $visited = 0; $clock = [Diagnostics.Stopwatch]::StartNew()
  while ($queue.Count -gt 0 -and $visited -lt $maxVisit -and $clock.ElapsedMilliseconds -lt $budgetMs) {
    $pair = $queue.Dequeue(); $e = $pair[0]; $depth = [int]$pair[1]; $visited++
    try {
      if (Prop $e $AE::IsPasswordProperty) { continue }
      if (& $onNode $e) { break }
      if ($depth -lt $maxDepth) {
        $child = $walker.GetFirstChild($e, $script:Cache)
        while ($null -ne $child -and $queue.Count -lt $maxVisit) { $queue.Enqueue(@($child, ($depth + 1))); $child = $walker.GetNextSibling($child, $script:Cache) }
      }
    } catch {}
  }
  return @{visited=$visited; complete=($queue.Count -eq 0)}
}
function Collect-Text($window) {
  $parts = New-Object System.Collections.Generic.List[string]
  $null = Walk $window 400 10 6000 {
    param($e)
    $name = [string](Prop $e $AE::NameProperty)
    if ($name -and -not (Prop $e $AE::IsOffscreenProperty)) { if ($name.Length -gt 160) { $name = $name.Substring(0, 160) }; $parts.Add($name) }
    return ($parts.Count -ge 120)
  }
  $text = [string]::Join("`n", $parts)
  if ($text.Length -gt 6000) { $text = $text.Substring(0, 6000) }
  return $text
}
function Inspect($window, [string]$query) {
  $nodes = New-Object System.Collections.Generic.List[object]
  $state = Walk $window 2500 14 9000 {
    param($e)
    $info = Info $e
    if ($null -eq $info) { return $false }
    $useful = $info.name -or ($info.patterns | Where-Object { $_ -ne 'ScrollItem' })
    if (-not $useful) { return $false }
    if ($query -and $info.name.IndexOf($query, [StringComparison]::OrdinalIgnoreCase) -lt 0 -and
        $info.automation_id.IndexOf($query, [StringComparison]::OrdinalIgnoreCase) -lt 0) { return $false }
    $nodes.Add($info)
    return ($nodes.Count -ge 600)
  }
  # Actionable, enabled, on-screen elements first; document order is kept inside each group.
  $rank = { param($n) $s = 0; if ($n.offscreen) { $s += 4 }; if (-not $n.enabled) { $s += 2 }
            if (-not ($n.patterns | Where-Object { $_ -in @('Invoke','Value','Toggle','SelectionItem','ExpandCollapse','Text') })) { $s += 1 }; $s }
  $i = 0; $ordered = @($nodes | ForEach-Object { [pscustomobject]@{n=$_; r=(& $rank $_); i=($i++)} } | Sort-Object r, i | ForEach-Object { $_.n })
  return @{nodes=$ordered; visited=$state.visited; complete=$state.complete}
}
function Locate($window, $q) {
  $type = [Windows.Automation.ControlType]::LookupById(0)
  foreach ($t in [Windows.Automation.ControlType].GetFields('Public,Static')) {
    $ct = $t.GetValue($null); if ($ct -is [Windows.Automation.ControlType] -and $ct.ProgrammaticName -ceq $q.type) { $type = $ct; break }
  }
  $conds = @()
  if ($null -ne $type) { $conds += New-Object Windows.Automation.PropertyCondition($AE::ControlTypeProperty, $type) }
  if ($q.automation_id) { $conds += New-Object Windows.Automation.PropertyCondition($AE::AutomationIdProperty, [string]$q.automation_id) }
  else { $conds += New-Object Windows.Automation.PropertyCondition($AE::NameProperty, [string]$q.name) }
  $cond = if ($conds.Count -gt 1) { New-Object Windows.Automation.AndCondition(,[Windows.Automation.Condition[]]$conds) } else { $conds[0] }
  # Provider-side search over the whole tree: no traversal cap, so large windows are not "ambiguous".
  $found = @($window.FindAll([Windows.Automation.TreeScope]::Descendants, $cond) | Where-Object {
    $i = Info $_; $null -ne $i -and $i.name -ceq $q.name -and $i.type -ceq $q.type -and
    (-not $q.control_handle -or $i.control_handle -eq [int64]$q.control_handle) })
  $byRuntime = @($found | Where-Object { ((Prop $_ $AE::RuntimeIdProperty) -join '.') -eq [string]$q.runtime })
  if ($byRuntime.Count -eq 1) { return $byRuntime[0] }
  if ($found.Count -eq 1) { return $found[0] }
  if ($found.Count -eq 0) { throw 'TARGET_MISSING: the element is no longer in the window; inspect again.' }
  throw "TARGET_AMBIGUOUS: $($found.Count) elements named '$($q.name)'; inspect again."
}
function Get-Pattern($e, $pattern) { $p = $null; if ($e.TryGetCurrentPattern($pattern, [ref]$p)) { return $p }; return $null }

try {
  $q = [Console]::In.ReadToEnd() | ConvertFrom-Json
  if ($q.op -eq 'windows') {
    $out = @(); foreach ($e in (TopWindows)) { $out += @{title=[string](Prop $e $AE::NameProperty); pid=[int](Prop $e $AE::ProcessIdProperty)} }
    Emit @{windows=@($out | Select-Object -First 60)}; exit 0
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
    if ($q.window) {
      foreach ($e in (TopWindows)) {
        if ($q.pid -and [int](Prop $e $AE::ProcessIdProperty) -ne [int]$q.pid) { continue }
        if (([string](Prop $e $AE::NameProperty)).Equals([string]$q.window, [StringComparison]::Ordinal)) { $window = $e; break }
      }
    } else {
      $hwnd = [CypherForeground]::GetForegroundWindow().ToInt64()
      foreach ($e in (TopWindows)) { if ([int64](Prop $e $AE::NativeWindowHandleProperty) -eq $hwnd) { $window = $e; break } }
    }
    if ($null -eq $window) { Emit @{found=$false}; exit 0 }
    Emit @{found=$true; title=[string](Prop $window $AE::NameProperty); pid=[int](Prop $window $AE::ProcessIdProperty);
           handle=[int64](Prop $window $AE::NativeWindowHandleProperty); text=(Collect-Text $window)}
    exit 0
  }
  if ($q.op -eq 'inspect') {
    $window = Find-Window ([string]$q.window)
    $procId = [int](Prop $window $AE::ProcessIdProperty)
    $result = Inspect $window ([string]$q.query)
    if ($result.nodes.Count -lt 3 -and -not $q.query) {
      # Chromium/Electron build their accessibility tree only after a client asks for it.
      Start-Sleep -Milliseconds 900; $result = Inspect $window ''
    }
    $nodes = @($result.nodes | Select-Object -First 150)
    Emit @{title=[string](Prop $window $AE::NameProperty); handle=[int64](Prop $window $AE::NativeWindowHandleProperty); pid=$procId;
           class=[string](Prop $window $AE::ClassNameProperty); process=(ProcName $procId); nodes=$nodes;
           truncated=(-not $result.complete -or $result.nodes.Count -gt 150); elevated=($nodes.Count -lt 3 -and (IsElevated $procId))}
    exit 0
  }

  $window = Find-WindowByHandle $q.handle $q.pid
  if (-not (Allowed $window)) { throw 'WINDOW_BLOCKED: this application cannot be controlled.' }
  if ($q.op -ne 'read') { Restore $window }
  $target = Locate $window $q
  if (-not $target.Current.IsEnabled) { throw 'TARGET_DISABLED: the element is disabled.' }
  if ($target.Current.IsPassword) { throw 'TARGET_PASSWORD: password fields are not available.' }
  if ($target.Current.IsOffscreen) { $s = Get-Pattern $target ([Windows.Automation.ScrollItemPattern]::Pattern); if ($s) { try { $s.ScrollIntoView() } catch {} } }
  switch ($q.op) {
    'invoke' {
      $p = Get-Pattern $target ([Windows.Automation.InvokePattern]::Pattern)
      if ($p) { $p.Invoke(); break }
      $p = Get-Pattern $target ([Windows.Automation.TogglePattern]::Pattern)
      if ($p) { $p.Toggle(); break }
      $p = Get-Pattern $target ([Windows.Automation.SelectionItemPattern]::Pattern)
      if ($p) { $p.Select(); break }
      $p = Get-Pattern $target ([Windows.Automation.ExpandCollapsePattern]::Pattern)
      if ($p) { if ($p.Current.ExpandCollapseState -eq [Windows.Automation.ExpandCollapseState]::Expanded) { $p.Collapse() } else { $p.Expand() }; break }
      throw 'NOT_CLICKABLE: the element cannot be pressed through UI Automation.'
    }
    'set_value' {
      $pattern = Get-Pattern $target ([Windows.Automation.ValuePattern]::Pattern)
      if ($pattern -and -not $pattern.Current.IsReadOnly) {
        $pattern.SetValue([string]$q.text)
        Start-Sleep -Milliseconds 100
        $now = [string]$pattern.Current.Value
        # Some editors normalise line endings when storing text.
        if ($now -cne [string]$q.text -and $now.Replace("`r`n", "`n") -cne ([string]$q.text).Replace("`r`n", "`n")) { throw 'VERIFY_FAILED: the field did not keep the new text.' }
      } elseif ($pattern) {
        throw 'READ_ONLY: the field is read-only.'
      } else {
        # Win32 multiline editors often expose TextPattern but no writable ValuePattern.
        # Only a known editor class on the exact UIA-observed HWND is eligible.
        $class = [string]$target.Current.ClassName
        if (-not $q.control_handle -or ($class -notin @('Edit','RICHEDIT50W','RichEdit20W','RichEditD2DPT') -and -not $class.StartsWith('WindowsForms10.EDIT.'))) { throw 'NO_TEXT_INTERFACE: this document does not expose a supported text-editing interface.' }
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
        $result = [UIntPtr]::Zero
        $hwnd = [IntPtr][long]$q.control_handle
        if (([CypherEdit]::Style($hwnd, -16) -band 2080) -ne 0) { throw 'READ_ONLY: read-only and password editors cannot be changed.' }
        if ([CypherEdit]::SetText($hwnd, 12, [IntPtr]::Zero, [string]$q.text, 2, 2000, [ref]$result) -eq [IntPtr]::Zero -or $result -eq [UIntPtr]::Zero) { throw 'VERIFY_FAILED: the editor did not accept text.' }
        $buffer = New-Object Text.StringBuilder 12002
        if ([CypherEdit]::ReadText($hwnd, 13, [IntPtr]12002, $buffer, 2, 2000, [ref]$result) -eq [IntPtr]::Zero -or $buffer.ToString() -cne [string]$q.text) { throw 'VERIFY_FAILED: editor text verification failed.' }
      }
    }
    'select' {
      $p = Get-Pattern $target ([Windows.Automation.SelectionItemPattern]::Pattern)
      if ($p) { $p.Select(); break }
      $p = Get-Pattern $target ([Windows.Automation.ExpandCollapsePattern]::Pattern)
      if ($p) { $p.Expand(); break }
      throw 'NOT_SELECTABLE: the element cannot be selected.'
    }
    'read' {
      $text = $null
      $p = Get-Pattern $target ([Windows.Automation.TextPattern]::Pattern)
      if ($p) { $text = $p.DocumentRange.GetText(12000) }
      if (-not $text) { $p = Get-Pattern $target ([Windows.Automation.ValuePattern]::Pattern); if ($p) { $text = $p.Current.Value } }
      if (-not $text) { $text = $target.Current.Name }
      Emit @{text=([string]$text).Substring(0, [Math]::Min(12000, ([string]$text).Length))}; exit 0
    }
    default { throw 'Unsupported UI operation' }
  }
  Emit @{ok=$true; operation=$q.op; target=$q.name}
} catch {
  $msg = $_.Exception.Message
  if ($_.Exception -is [UnauthorizedAccessException] -or $msg -match 'Access is denied|E_ACCESSDENIED|0x80070005') { $msg = 'ACCESS_DENIED: ' + $msg }
  elseif ($_.Exception -is [Windows.Automation.ElementNotAvailableException]) { $msg = 'TARGET_MISSING: ' + $msg }
  Emit @{error=$msg}; exit 1
}
