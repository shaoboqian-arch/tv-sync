# Test helper: perform one real right-click in the middle of a window (the pointer is put back afterwards),
# then list the windows that belong to that process afterwards (class + title) and the items of any popup menu.
# Usage: realclick_menu.ps1 -ProcId <pid>
# Kept ASCII-only on purpose: Windows PowerShell 5.1 misreads UTF-8 scripts without a BOM.
param([int]$ProcId)
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8   # the menu text may be Chinese
Add-Type @"
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Text;
public class U5 {
  public delegate bool EnumProc(IntPtr h, IntPtr l);
  [StructLayout(LayoutKind.Sequential)] public struct R { public int L; public int T; public int Rr; public int B; }
  [StructLayout(LayoutKind.Sequential)] public struct PT { public int X; public int Y; }
  [DllImport("user32.dll")] public static extern bool PostMessage(IntPtr h, uint m, IntPtr w, IntPtr l);
  [DllImport("user32.dll")] public static extern bool EnumWindows(EnumProc cb, IntPtr l);
  [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
  [DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetClassName(IntPtr h, StringBuilder s, int n);
  [DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetWindowTextW(IntPtr h, StringBuilder s, int n);
  [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
  [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h, out R r);
  [DllImport("user32.dll")] public static extern bool SetCursorPos(int x, int y);
  [DllImport("user32.dll")] public static extern bool GetCursorPos(out PT p);
  [DllImport("user32.dll")] public static extern void mouse_event(uint flags, int dx, int dy, uint data, UIntPtr extra);
  [DllImport("user32.dll")] public static extern void keybd_event(byte vk, byte scan, uint flags, UIntPtr extra);
  [DllImport("user32.dll")] public static extern IntPtr SendMessage(IntPtr h, uint m, IntPtr w, IntPtr l);
  [DllImport("user32.dll")] public static extern int GetMenuItemCount(IntPtr hmenu);
  [DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetMenuStringW(IntPtr hmenu, uint id, StringBuilder s, int n, uint flags);
  [DllImport("user32.dll")] public static extern IntPtr GetSubMenu(IntPtr hmenu, int pos);
  [DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
  public static List<string> Windows(uint pid) {
    var list = new List<string>();
    EnumWindows((h, l) => {
      uint p; GetWindowThreadProcessId(h, out p);
      if (p == pid && IsWindowVisible(h)) {
        var c = new StringBuilder(64); GetClassName(h, c, 64);
        var t = new StringBuilder(128); GetWindowTextW(h, t, 128);
        R r; GetWindowRect(h, out r);
        list.Add(h.ToString() + "|" + c + "|" + t + "|" + (r.Rr - r.L) + "x" + (r.B - r.T));
      }
      return true;
    }, IntPtr.Zero);
    return list;
  }
  public static List<string> Items(IntPtr menuWnd) {
    var items = new List<string>();
    IntPtr hm = SendMessage(menuWnd, 0x01E1, IntPtr.Zero, IntPtr.Zero);
    int n = GetMenuItemCount(hm);
    for (int i = 0; i < n; i++) {
      var sb = new StringBuilder(128);
      GetMenuStringW(hm, (uint)i, sb, 128, 0x400);
      string text = sb.ToString();
      IntPtr sub = GetSubMenu(hm, i);
      items.Add(text + (sub != IntPtr.Zero ? " >" : ""));
    }
    return items;
  }
}
"@
[void][U5]::SetProcessDPIAware()
$p = Get-Process -Id $ProcId -ErrorAction SilentlyContinue
if (-not $p -or $p.MainWindowHandle -eq [IntPtr]::Zero) { "process $ProcId has no window yet"; exit 1 }
$before = [U5]::Windows([uint32]$ProcId)
$r = New-Object U5+R
[void][U5]::GetWindowRect($p.MainWindowHandle, [ref]$r)
$cx = [int](($r.L + $r.Rr) / 2); $cy = [int](($r.T + $r.B) / 2)
$old = New-Object U5+PT
[void][U5]::GetCursorPos([ref]$old)
[void][U5]::SetCursorPos($cx, $cy)
Start-Sleep -Milliseconds 150
[U5]::mouse_event(0x0008, 0, 0, 0, [UIntPtr]::Zero)   # right button down
[U5]::mouse_event(0x0010, 0, 0, 0, [UIntPtr]::Zero)   # right button up
Start-Sleep -Milliseconds 1200
$after = [U5]::Windows([uint32]$ProcId)
"windows of the process before: $($before.Count), after the real right-click: $($after.Count)"
foreach ($w in $after) { if ($before -notcontains $w) { "   new window: $w" } }
foreach ($w in $after) {
  $parts = $w.Split('|')
  if ($parts[1] -eq '#32768') {
    $h = [IntPtr][long]$parts[0]
    [U5]::Items($h) | ForEach-Object { "      menu item: $_" }
    [void][U5]::PostMessage($h, 0x0100, [IntPtr]0x1B, [IntPtr]0)
  }
}
[U5]::keybd_event(0x1B, 0, 0, [UIntPtr]::Zero); [U5]::keybd_event(0x1B, 0, 2, [UIntPtr]::Zero)   # ESC, to close anything left open
[void][U5]::SetCursorPos($old.X, $old.Y)
"pointer restored"
