# Unified lifecycle fixture extension; no functions execute on import.
function Assert-EmptyLocalAcceptanceClose([string]$Stage, [string]$Environment, [string]$Account, [string]$Text, [switch]$AfterEmptyShutdown) {
  # Exact semantic scope, whitespace-only normalization; never accept real assets.
  $local=[regex]::Unescape('\u672c\u6a5f\u6a21\u64ec')
  if ($Environment -cne $local -or $Account -cne 'local-stock') { throw 'Close fixture requires its empty LOCAL account' }
  $expected=switch -CaseSensitive ($Stage) {
    'shutdown' { [regex]::Unescape('\u76ee\u524d\u6301\u5009 0 \u7b46\uff0c\u59d4\u8a17 0 \u7b46\u3002\n\u95dc\u9589\u5f15\u64ce\u6703\u4e2d\u6b62\u672c\u6a5f\u884c\u60c5\u76e3\u63a7\u8207\u672c\u6a5f\u4fdd\u8b77\uff1b\u4e0d\u4ee3\u8868\u5df2\u5e73\u5009\u3002\n\u61c9\u7528\u670d\u52d9\u5c07\u5148\u6aa2\u67e5\u672a\u5b8c\u6210\u8cac\u4efb\uff0c\u7121\u6cd5\u5b89\u5168\u95dc\u9589\u6642\u6703\u62d2\u7d55\u3002') }
    'interface' { [regex]::Unescape('\u5f15\u64ce\u76ee\u524d\u70ba \u5df2\u95dc\u9589\uff0c\u4ecd\u8a18\u9304\u6301\u5009 0 \u7b46\u3002\n\u95dc\u9589\u4ecb\u9762\u4e0d\u6703\u5e73\u5009\uff1b\u672c\u6a5f\u76e3\u63a7\u53ca\u4fdd\u8b77\u5df2\u96a8\u5f15\u64ce\u505c\u6b62\u3002\u8acb\u4fdd\u7559\u672a\u5b8c\u6210\u4e8b\u9805\u4e26\u5728\u6062\u5fa9\u5f8c\u5c0d\u5e33\u3002') }
    default { throw 'Unknown close fixture stage' }
  }
  $actual=[regex]::Replace($Text,'\s+',' ').Trim()
  if ($Stage -ceq 'interface' -and $AfterEmptyShutdown) {
    # S4-5 reports unknown counts after the owned process exits. Only the
    # earlier empty shutdown review and CLOSED header prove this fixture's scope.
    $exited=[regex]::Unescape('\u672c\u8996\u7a97\u555f\u52d5\u7684\u5f15\u64ce\u7a0b\u5e8f\u5df2\u7d93\u7d50\u675f\uff0c\u505c\u640d\u3001\u5f37\u5236\u51fa\u5834\u8207\u81ea\u52d5\u4ea4\u6613\u5df2\u505c\u6b62\u3002\n\u4e0d\u6703\u81ea\u52d5\u5e73\u5009\uff0c\u5238\u5546\u7aef\u6c92\u6709\u505c\u640d\u55ae\u3002\n\n\u672c\u6a5f\u6a21\u64ec\uff1a\u90e8\u4f4d \u672a\u77e5\u3001\u672a\u5b8c\u6210\u59d4\u8a17 \u672a\u77e5\uff08\u5f15\u64ce\u7a0b\u5e8f\u5df2\u7d93\u7d50\u675f\uff09\n\n\u8981\u95dc\u9589\u8996\u7a97\u55ce\uff1f')
    if ($actual -ceq [regex]::Replace($exited,'\s+',' ').Trim()) { return }
  }
  if ($actual -cne [regex]::Replace($expected,'\s+',' ').Trim()) {
    throw 'Close fixture scope is not proven empty or already stopped'
  }
}
function Close-OwnedUnifiedAcceptanceWindow($Owned, [Diagnostics.Stopwatch]$Clock) {
  # Fixture-only UI actions, rooted at the creation-proven application HWND.
  # No desktop root, injected keys, PID adoption, modal bypass or force-stop.
  Confirm-AcceptanceWorker $AcceptanceJob
  Assert-OwnedAcceptanceProcess $Owned
  Add-Type -AssemblyName UIAutomationClient
  Add-Type -AssemblyName UIAutomationTypes
  $Owned.Process.Refresh()
  $ownedPid=$Owned.Process.get_Id()
  $hwnd=$Owned.Process.get_MainWindowHandle()
  if ($hwnd -eq [IntPtr]::Zero) { throw 'Owned platform window missing during close' }
  $pidProperty=[Windows.Automation.AutomationElement]::ProcessIdProperty
  $typeProperty=[Windows.Automation.AutomationElement]::ControlTypeProperty
  $idProperty=[Windows.Automation.AutomationElement]::AutomationIdProperty
  $nameProperty=[Windows.Automation.AutomationElement]::NameProperty
  $helpTextProperty=[Windows.Automation.AutomationElement]::HelpTextProperty
  $enabledProperty=[Windows.Automation.AutomationElement]::IsEnabledProperty
  function Confirm-CloseIdentity {
    if ($Clock.ElapsedMilliseconds -ge 15000) { throw 'Window did not close cleanly' }
    Assert-OwnedAcceptanceProcess $Owned
    if ($Owned.Process.get_HasExited()) { throw 'Platform exited before close scope was confirmed' }
  }
  function Get-OwnedCloseElements($Parent) {
    Confirm-CloseIdentity
    if ($Parent.GetCurrentPropertyValue($pidProperty) -ne $ownedPid) { throw 'Close UI ownership changed' }
    # One provider snapshot avoids a separate cross-process call for every
    # property of every descendant. Ownership and the original cap still apply
    # to the entire snapshot; mutation also rechecks the selected live element.
    $cache=New-Object Windows.Automation.CacheRequest
    foreach ($property in @($pidProperty,$typeProperty,$idProperty,$nameProperty,$enabledProperty)) { $cache.Add($property) }
    $activation=$cache.Activate()
    try { $elements=$Parent.FindAll([Windows.Automation.TreeScope]::Descendants,[Windows.Automation.Condition]::TrueCondition) }
    finally { $activation.Dispose() }
    Confirm-CloseIdentity
    if ($elements.Count -gt 512) { throw 'Close UI inventory exceeds bounded scope' }
    foreach ($element in $elements) {
      Confirm-CloseIdentity
      if ($element.GetCachedPropertyValue($pidProperty) -ne $ownedPid) { throw 'Close descendant ownership changed' }
      $element
    }
  }
  function Find-OwnedCloseElement([string]$Suffix, $Control, [string]$Name, [switch]$Enabled) {
    while ($Clock.ElapsedMilliseconds -lt 15000) {
      Confirm-CloseIdentity
      $ui=[Windows.Automation.AutomationElement]::FromHandle($hwnd)
      if (-not $ui.get_Current().get_AutomationId().EndsWith('multi_market_window',[StringComparison]::Ordinal)) {
        throw 'Unified platform identity not proven'
      }
      $closeControls=@(Get-OwnedCloseElements $ui | Where-Object {
        $_.GetCachedPropertyValue($typeProperty) -eq $Control -and
        (-not $Suffix -or $_.GetCachedPropertyValue($idProperty).EndsWith($Suffix,[StringComparison]::Ordinal)) -and
        (-not $Name -or $_.GetCachedPropertyValue($nameProperty) -ceq $Name)
      })
      if ($closeControls.Count -gt 1) { throw 'Ambiguous close fixture control' }
      if ($closeControls.Count -eq 1 -and (-not $Enabled -or $closeControls[0].GetCachedPropertyValue($enabledProperty))) { return $closeControls[0] }
      Start-Sleep -Milliseconds 50
    }
    throw 'Window did not close cleanly'
  }
  function Invoke-OwnedCloseElement($Element) {
    Confirm-CloseIdentity
    if ($Element.GetCurrentPropertyValue($pidProperty) -ne $ownedPid -or -not $Element.get_Current().get_IsEnabled()) {
      throw 'Close control ownership or eligibility changed'
    }
    $Element.GetCurrentPattern([Windows.Automation.InvokePattern]::Pattern).Invoke()
  }
  function Confirm-EmptyCloseDialog([string]$Stage, [switch]$AfterEmptyShutdown) {
    $dialogHandle=[IntPtr]::Zero
    while ($dialogHandle -eq [IntPtr]::Zero) {
      Confirm-CloseIdentity
      $dialogHandle=[MarkAutoAcceptanceJob]::OwnedDialog($AcceptanceJob,$Owned.Handle,$hwnd,[regex]::Unescape('\u6838\u5c0d\u64cd\u4f5c\u7bc4\u570d'))
      if ($dialogHandle -eq [IntPtr]::Zero) { Start-Sleep -Milliseconds 50 }
    }
    if ($Stage -ceq 'shutdown') {
      # A modal Qt dialog keeps polling. Observe a completed read before the one invocation.
      # No retry of the command, and all scope checks below still run on a fresh snapshot.
      $initial=$shutdown.GetCurrentPropertyValue($helpTextProperty,$true)
      while ($true) {
        Confirm-CloseIdentity
        if ($shutdown.GetCurrentPropertyValue($pidProperty) -ne $ownedPid -or
            [MarkAutoAcceptanceJob]::OwnedDialog($AcceptanceJob,$Owned.Handle,$hwnd,[regex]::Unescape('\u6838\u5c0d\u64cd\u4f5c\u7bc4\u570d')) -ne $dialogHandle) {
          throw 'Shutdown review identity changed during refresh'
        }
        $last=$shutdown.GetCurrentPropertyValue($helpTextProperty,$true)
        if ($last -is [string] -and $last -cmatch '^\u6700\u5f8c\u66f4\u65b0 [0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}$' -and $last -cne $initial) { break }
        Start-Sleep -Milliseconds 25
      }
    }
    $dialog=[Windows.Automation.AutomationElement]::FromHandle($dialogHandle)
    $items=@(Get-OwnedCloseElements $dialog)
    $text=@($items | Where-Object { $_.GetCachedPropertyValue($typeProperty) -eq [Windows.Automation.ControlType]::Text -and $_.GetCachedPropertyValue($nameProperty) })
    $confirm=@($items | Where-Object { $_.GetCachedPropertyValue($typeProperty) -eq [Windows.Automation.ControlType]::Button -and $_.GetCachedPropertyValue($nameProperty) -ceq [regex]::Unescape('\u78ba\u8a8d\u6b64\u7bc4\u570d') })
    if ($text.Count -ne 1 -or $confirm.Count -ne 1) { throw 'Close dialog scope is incomplete or ambiguous' }
    $badge=Find-OwnedCloseElement '.header_environment_badge' ([Windows.Automation.ControlType]::Button) ''
    Confirm-CloseIdentity
    if ($badge.GetCurrentPropertyValue($pidProperty) -ne $ownedPid) { throw 'Close scope badge ownership changed' }
    $badgeName=$badge.GetCurrentPropertyValue($nameProperty,$true)
    $badgeHelp=$badge.GetCurrentPropertyValue($helpTextProperty,$true)
    $notSupported=[Windows.Automation.AutomationElement]::NotSupported
    $envPrefix=[regex]::Unescape('\u74b0\u5883\uff1a')
    $expectedBadgeName=$envPrefix+[regex]::Unescape('\u672c\u6a5f\u6a21\u64ec')
    if ([object]::ReferenceEquals($badgeName,$notSupported) -or -not ($badgeName -is [string]) -or $badgeName -cne $expectedBadgeName) {
      throw 'Close scope badge environment is missing or not LOCAL'
    }
    if ([object]::ReferenceEquals($badgeHelp,$notSupported) -or -not ($badgeHelp -is [string]) -or [string]::IsNullOrWhiteSpace($badgeHelp)) {
      throw 'Close scope badge details missing'
    }
    $badgeLines=@($badgeHelp -split "\r?\n")
    if ($badgeLines.Count -ne 2 -or [string]::IsNullOrWhiteSpace($badgeLines[0]) -or [string]::IsNullOrWhiteSpace($badgeLines[1]) -or $badgeLines[0].Contains("`r") -or $badgeLines[1].Contains("`r")) {
      throw 'Close scope badge details malformed'
    }
    $environmentValue=$badgeName.Substring($envPrefix.Length)
    $accountValue=$badgeLines[1]
    Assert-EmptyLocalAcceptanceClose $Stage $environmentValue $accountValue $text[0].GetCachedPropertyValue($nameProperty) -AfterEmptyShutdown:$AfterEmptyShutdown
    if ([MarkAutoAcceptanceJob]::OwnedDialog($AcceptanceJob,$Owned.Handle,$hwnd,[regex]::Unescape('\u6838\u5c0d\u64cd\u4f5c\u7bc4\u570d')) -ne $dialogHandle) {
      throw 'Close dialog identity changed before confirmation'
    }
    Invoke-OwnedCloseElement $confirm[0]
    # Final confirmation intentionally destroys the window. The caller's
    # unchanged zero-exit and owned-descendant-drain checks prove completion.
    if ($Stage -ceq 'interface') { return }
    # Qt accessibility presses are asynchronous (animateClick). Do not invoke
    # a background control while the prior confirmation is still visible.
    while ($true) {
      if ($Clock.ElapsedMilliseconds -ge 15000) { throw 'Window did not close cleanly' }
      Assert-OwnedAcceptanceProcess $Owned
      $Owned.Process.Refresh()
      if ($Owned.Process.get_HasExited()) {
        throw 'Platform exited before interface close was confirmed'
      }
      $currentDialog=[MarkAutoAcceptanceJob]::OwnedDialog($AcceptanceJob,$Owned.Handle,$hwnd,[regex]::Unescape('\u6838\u5c0d\u64cd\u4f5c\u7bc4\u570d'))
      if ($currentDialog -eq [IntPtr]::Zero) { return }
      if ($currentDialog -ne $dialogHandle) { throw 'Unexpected replacement close dialog' }
      Start-Sleep -Milliseconds 25
    }
  }
  $settings=Find-OwnedCloseElement '.trading_navigation' ([Windows.Automation.ControlType]::ListItem) ([regex]::Unescape('\u8a2d\u5b9a')) -Enabled
  Confirm-CloseIdentity
  if ($settings.GetCurrentPropertyValue($pidProperty) -ne $ownedPid -or -not $settings.get_Current().get_IsEnabled()) { throw 'Close navigation ownership or eligibility changed' }
  $settings.GetCurrentPattern([Windows.Automation.SelectionItemPattern]::Pattern).Select()
  $backup=Find-OwnedCloseElement '.settings_tabs.qt_tabwidget_tabbar' ([Windows.Automation.ControlType]::TabItem) ([regex]::Unescape('\u5099\u4efd\u8207\u66f4\u65b0')) -Enabled
  Confirm-CloseIdentity
  if ($backup.GetCurrentPropertyValue($pidProperty) -ne $ownedPid -or -not $backup.get_Current().get_IsEnabled()) { throw 'Close settings tab ownership or eligibility changed' }
  $backupPattern=$backup.GetCurrentPattern([Windows.Automation.SelectionItemPattern]::Pattern)
  if ($null -eq $backupPattern) { throw 'Close settings tab selection pattern unavailable' }
  $backupPattern.Select()
  $shutdown=Find-OwnedCloseElement '.shutdown_button' ([Windows.Automation.ControlType]::Button) '' -Enabled
  Invoke-OwnedCloseElement $shutdown
  Confirm-EmptyCloseDialog 'shutdown'
  # Closing the modal is not evidence that the asynchronous shutdown finished.
  while ($true) {
    Confirm-CloseIdentity
    $status=Find-OwnedCloseElement '.automatic_header_status' ([Windows.Automation.ControlType]::Text) ''
    $label=$status.GetCurrentPropertyValue($nameProperty,$true)
    if ($label -is [string] -and $label.Trim() -ceq [regex]::Unescape('\u5f15\u64ce\uff1a\u5df2\u95dc\u9589')) { break }
    Start-Sleep -Milliseconds 25
  }
  $close=Find-OwnedCloseElement '.close_ui_button' ([Windows.Automation.ControlType]::Button) '' -Enabled
  Invoke-OwnedCloseElement $close
  Confirm-EmptyCloseDialog 'interface' -AfterEmptyShutdown
  return @{status='confirmed'; stages=@('empty-local-engine-shutdown','stopped-engine-interface-close');
    positions=0;orders=0;account='local-stock';total_close_budget_milliseconds=15000;force_stop=$false}
}
