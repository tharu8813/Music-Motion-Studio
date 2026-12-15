param(
    [Parameter(Mandatory = $true)]
    [string]$Executable
)
$ErrorActionPreference = 'Stop'
$path = (Resolve-Path -LiteralPath $Executable).Path
$version = [System.Diagnostics.FileVersionInfo]::GetVersionInfo($path)
if ($version.FileDescription -cne 'Music Motion Render Engine' -or
    $version.ProductName -cne 'Music Motion Studio' -or
    $version.OriginalFilename -cne 'MusicMotionRenderEngine.exe' -or
    $version.InternalName -cne 'MusicMotionRenderEngine') {
    throw "Render engine version resource does not match its branding: $path"
}
if (-not ('RenderEngineResourceCheck' -as [type])) {
Add-Type @'
using System;
using System.Runtime.InteropServices;
public static class RenderEngineResourceCheck {
    [DllImport("kernel32.dll", EntryPoint="LoadLibraryExW", CharSet=CharSet.Unicode, SetLastError=true)]
    public static extern IntPtr LoadLibraryEx(string path, IntPtr file, uint flags);
    [DllImport("kernel32.dll", EntryPoint="FindResourceW", SetLastError=true)]
    public static extern IntPtr FindResource(IntPtr module, IntPtr name, IntPtr type);
    [DllImport("kernel32.dll")]
    public static extern bool FreeLibrary(IntPtr module);
}
'@
}
$module = [RenderEngineResourceCheck]::LoadLibraryEx($path, [IntPtr]::Zero, 2)
if ($module -eq [IntPtr]::Zero) { throw "Cannot inspect PE resources: $path" }
try {
    # RT_GROUP_ICON = 14, resource identifier 1.
    $group = [RenderEngineResourceCheck]::FindResource($module, [IntPtr]1, [IntPtr]14)
    if ($group -eq [IntPtr]::Zero) { throw 'Render engine icon resource missing' }
} finally {
    [void][RenderEngineResourceCheck]::FreeLibrary($module)
}
Write-Host "Render engine icon and Windows version resources verified: $path"
