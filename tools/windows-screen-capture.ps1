param(
    [Parameter(Mandatory = $true)][string]$Out,
    [string]$Convert
)
# Save a PNG of the whole Windows virtual desktop (every monitor), or with -Convert, of an
# existing image file (the guest's JPEG screenshot). Prints {width, height} as JSON.
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Drawing

if ($Convert) {
    $bitmap = [Drawing.Bitmap]::new($Convert)
} else {
    # Physical pixels on scaled monitors: per-monitor-v2 awareness, else system awareness.
    Add-Type -Namespace VPhoneSim -Name Dpi -MemberDefinition @'
[DllImport("user32.dll")] public static extern bool SetProcessDpiAwarenessContext(IntPtr value);
[DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
'@
    if (-not [VPhoneSim.Dpi]::SetProcessDpiAwarenessContext([IntPtr]::new(-4))) {
        [void][VPhoneSim.Dpi]::SetProcessDPIAware()
    }
    Add-Type -AssemblyName System.Windows.Forms
    $bounds = [Windows.Forms.SystemInformation]::VirtualScreen
    $bitmap = [Drawing.Bitmap]::new($bounds.Width, $bounds.Height)
    $graphics = [Drawing.Graphics]::FromImage($bitmap)
    try {
        $graphics.CopyFromScreen($bounds.Left, $bounds.Top, 0, 0, $bitmap.Size)
    } finally {
        $graphics.Dispose()
    }
}
try {
    $bitmap.Save($Out, [Drawing.Imaging.ImageFormat]::Png)
    @{ width = $bitmap.Width; height = $bitmap.Height } | ConvertTo-Json -Compress
} finally {
    $bitmap.Dispose()
}
