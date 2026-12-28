# Started by the Windows workflow through WMI, so it shares no handles with the workflow step: programs the
# installer leaves running (the worker it starts, its helpers) used to inherit the step's output pipe and
# keep the step open past its time limit. Writes the test's output to installer-test.log, then the result
# to installer-test.done.
try {
  & "$PSScriptRoot\test-installer.ps1" *> installer-test.log
  "ok" | Set-Content installer-test.done
} catch {
  "$($_ | Out-String)" | Add-Content installer-test.log
  "failed" | Set-Content installer-test.done
}
