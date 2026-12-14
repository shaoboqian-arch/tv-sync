# Test helper: save a picture of one window (found by its title, or by the process that owns it) to a PNG file.
# Usage: capture_window.ps1 -Out <file.png> -Title <part of the window title> [-Process python|mpv] [-ProcId <pid>]
# The file is kept ASCII-only on purpose: Windows PowerShell 5.1 misreads UTF-8 scripts without a BOM.
param([string]$Out, [string]$Title = '', [string]$Process = '', [int]$ProcId = 0)
Add-Type -AssemblyName System.Drawing
Add-Type @"
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
public class W2 {
  [StructLayout(LayoutKind.Sequential)] public struct R { public int L; public int T; public int Rr; public int B; }
  public delegate bool EnumProc(IntPtr h, IntPtr l);
  [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h, out R r);
  [DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
  [DllImport("user32.dll")] public static extern bool PrintWindow(IntPtr h, IntPtr hdc, uint flags);
  [DllImport("user32.dll")] public static extern bool EnumWindows(EnumProc cb, IntPtr l);
  [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
  [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
  public static IntPtr Biggest(uint pid) {   // frameless windows have no title: find the process's largest window
    IntPtr best = IntPtr.Zero; long bestArea = 0; R r;
    EnumWindows((h, l) => {
      uint p; GetWindowThreadProcessId(h, out p);
      if (p == pid && IsWindowVisible(h) && GetWindowRect(h, out r)) {
        long a = (long)(r.Rr - r.L) * (r.B - r.T);
        if (a > bestArea) { bestArea = a; best = h; }
      }
      return true;
    }, IntPtr.Zero);
    return best;
  }
}
"@
[void][W2]::SetProcessDPIAware()
if ($ProcId -gt 0) {
  $h = [W2]::Biggest([uint32]$ProcId)
  if ($h -eq [IntPtr]::Zero) { "process $ProcId has no visible window"; exit 1 }
  $r = New-Object W2+R
  [void][W2]::GetWindowRect($h, [ref]$r)
  $w = $r.Rr - $r.L; $hh = $r.B - $r.T
  $full = New-Object System.Drawing.Bitmap $w, $hh
  $g = [System.Drawing.Graphics]::FromImage($full)
  $hdc = $g.GetHdc()
  $ok = [W2]::PrintWindow($h, $hdc, 2)
  $g.ReleaseHdc($hdc)
  if (-not $ok) { $g.CopyFromScreen($r.L, $r.T, 0, 0, $full.Size) }
  $full.Save($Out, [System.Drawing.Imaging.ImageFormat]::Png)
  "captured ${w}x${hh} from pid $ProcId (PrintWindow=$ok) -> $Out"
  exit 0
}
$all = Get-Process | Where-Object { $_.MainWindowTitle -and $_.MainWindowTitle.Contains($Title) }
if ($Process) { $all = $all | Where-Object { $_.ProcessName -eq $Process } }
$p = $all | Select-Object -First 1
for ($i = 0; $i -lt 8 -and -not $p; $i++) {  # The window is sometimes not listed right away: retry
  Start-Sleep -Milliseconds 300
  $all = Get-Process | Where-Object { $_.MainWindowTitle -and $_.MainWindowTitle.Contains($Title) }
  if ($Process) { $all = $all | Where-Object { $_.ProcessName -eq $Process } }
  $p = $all | Select-Object -First 1
}
if (-not $p) { "no window with title containing '$Title'"; exit 1 }
$r = New-Object W2+R
[void][W2]::GetWindowRect($p.MainWindowHandle, [ref]$r)
$w = $r.Rr - $r.L
$h = $r.B - $r.T
$bmp = New-Object System.Drawing.Bitmap $w, $h
$g = [System.Drawing.Graphics]::FromImage($bmp)
$hdc = $g.GetHdc()
$ok = [W2]::PrintWindow($p.MainWindowHandle, $hdc, 2)
$g.ReleaseHdc($hdc)
if (-not $ok) { $g.CopyFromScreen($r.L, $r.T, 0, 0, $bmp.Size) }
$bmp.Save($Out, [System.Drawing.Imaging.ImageFormat]::Png)
"captured ${w}x${h} (PrintWindow=$ok) -> $Out"
