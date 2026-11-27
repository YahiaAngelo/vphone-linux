param(
    [Parameter(Mandatory = $true)][string]$Image,
    [string]$Png,
    [switch]$Ocr
)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)

function Read-ImageText($Path) {
    Add-Type -AssemblyName System.Runtime.WindowsRuntime
    $storageFile = [Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]
    $fileAccess = [Windows.Storage.FileAccessMode, Windows.Storage, ContentType = WindowsRuntime]
    $randomAccess = [Windows.Storage.Streams.IRandomAccessStream, Windows.Storage.Streams, ContentType = WindowsRuntime]
    $decoderType = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType = WindowsRuntime]
    $softwareBitmap = [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Graphics.Imaging, ContentType = WindowsRuntime]
    $pixelFormat = [Windows.Graphics.Imaging.BitmapPixelFormat, Windows.Graphics.Imaging, ContentType = WindowsRuntime]
    $alphaMode = [Windows.Graphics.Imaging.BitmapAlphaMode, Windows.Graphics.Imaging, ContentType = WindowsRuntime]
    $ocrEngine = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
    $ocrResult = [Windows.Media.Ocr.OcrResult, Windows.Foundation, ContentType = WindowsRuntime]
    $language = [Windows.Globalization.Language, Windows.Globalization, ContentType = WindowsRuntime]

    $asTask = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
        $_.Name -eq 'AsTask' -and $_.IsGenericMethodDefinition -and
        $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
    }
    function Await-WinRt($Operation, [Type]$ResultType) {
        $task = $asTask.MakeGenericMethod($ResultType).Invoke($null, @($Operation))
        $task.GetAwaiter().GetResult()
    }

    $engine = $ocrEngine::TryCreateFromLanguage($language::new('en-US'))
    if ($null -eq $engine) { $engine = $ocrEngine::TryCreateFromUserProfileLanguages() }
    if ($null -eq $engine) { throw 'Windows.Media.Ocr has no installed recognizer language' }
    $file = Await-WinRt ($storageFile::GetFileFromPathAsync($Path)) $storageFile
    $stream = Await-WinRt ($file.OpenAsync($fileAccess::Read)) $randomAccess
    try {
        $decoder = Await-WinRt ($decoderType::CreateAsync($stream)) $decoderType
        if ([Math]::Max($decoder.PixelWidth, $decoder.PixelHeight) -gt $ocrEngine::MaxImageDimension) {
            throw "Image is larger than the Windows.Media.Ocr maximum of $($ocrEngine::MaxImageDimension) pixels per side"
        }
        $bitmap = Await-WinRt ($decoder.GetSoftwareBitmapAsync($pixelFormat::Bgra8, $alphaMode::Ignore)) $softwareBitmap
        try {
            $result = Await-WinRt ($engine.RecognizeAsync($bitmap)) $ocrResult
            @{ engine = 'Windows.Media.Ocr'; text = $result.Text }
        } finally {
            $bitmap.Dispose()
        }
    } finally {
        $stream.Dispose()
    }
}

function Convert-Screenshot($Path, $Output) {
    Add-Type -AssemblyName System.Drawing
    $bitmap = [Drawing.Bitmap]::new($Path)
    try {
        # Measure RGB variance on a grid, without walking millions of pixels in PowerShell.
        $columns = [Math]::Min(64, $bitmap.Width)
        $rows = [Math]::Min(64, $bitmap.Height)
        $count = $columns * $rows
        $r = $g = $b = $rr = $gg = $bb = 0.0
        for ($row = 0; $row -lt $rows; $row++) {
            $y = [int][Math]::Floor(($row + 0.5) * $bitmap.Height / $rows)
            for ($column = 0; $column -lt $columns; $column++) {
                $x = [int][Math]::Floor(($column + 0.5) * $bitmap.Width / $columns)
                $pixel = $bitmap.GetPixel($x, $y)
                $r += $pixel.R; $g += $pixel.G; $b += $pixel.B
                $rr += [int]$pixel.R * $pixel.R; $gg += [int]$pixel.G * $pixel.G; $bb += [int]$pixel.B * $pixel.B
            }
        }
        $variance = [Math]::Max(($rr / $count - [Math]::Pow($r / $count, 2)),
            [Math]::Max(($gg / $count - [Math]::Pow($g / $count, 2)), ($bb / $count - [Math]::Pow($b / $count, 2))))
        if ($variance -gt 1) { $bitmap.Save($Output, [Drawing.Imaging.ImageFormat]::Png) }
        @{ width = $bitmap.Width; height = $bitmap.Height; variance = $variance }
    } finally {
        $bitmap.Dispose()
    }
}

if ($Ocr) {
    Read-ImageText $Image | ConvertTo-Json -Compress
} else {
    if (-not $Png) { throw '-Png is required unless -Ocr is specified' }
    Convert-Screenshot $Image $Png | ConvertTo-Json -Compress
}
