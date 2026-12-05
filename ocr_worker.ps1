# Persistent Windows WinRT OCR worker for cua-ag-bridge.
# Reads JSON lines from stdin: {"path": "C:\\path\\to\\image.png"}
# Writes JSON lines to stdout: {"ok": true, "ms": 120, "lang": "en-US", "lines": [...]}

$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)

Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Storage.StorageFile, Windows.Foundation, ContentType=WindowsRuntime]

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]

function Await-WinRT($WinRtTask, $ResultType) {
    $netTask = $asTaskGeneric.MakeGenericMethod($ResultType).Invoke($null, @($WinRtTask))
    $netTask.Wait() | Out-Null
    return $netTask.Result
}

$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if ($null -eq $engine) {
    [Console]::Out.WriteLine('{"ok":false,"error":"WinRT OcrEngine unavailable for user profile languages"}')
    [Console]::Out.Flush()
    exit 1
}
$langTag = $engine.RecognizerLanguage.LanguageTag

# Signal ready
[Console]::Out.WriteLine(('{"ready":true,"lang":"' + $langTag + '"}'))
[Console]::Out.Flush()

while ($null -ne ($rawLine = [Console]::In.ReadLine())) {
    if ([string]::IsNullOrWhiteSpace($rawLine)) { continue }
    try {
        $req = $rawLine | ConvertFrom-Json
        $imgPath = [string]$req.path
        if (-not (Test-Path -LiteralPath $imgPath)) {
            $err = @{ ok = $false; error = "File not found: $imgPath" } | ConvertTo-Json -Compress
            [Console]::Out.WriteLine($err)
            [Console]::Out.Flush()
            continue
        }
        $sw = [System.Diagnostics.Stopwatch]::StartNew()
        $file = Await-WinRT ([Windows.Storage.StorageFile]::GetFileFromPathAsync($imgPath)) ([Windows.Storage.StorageFile])
        $stream = Await-WinRT ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
        $decoder = Await-WinRT ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
        $bitmap = Await-WinRT ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
        $result = Await-WinRT ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
        $sw.Stop()
        $stream.Dispose()
        $bitmap.Dispose()

        $linesOut = New-Object System.Collections.ArrayList
        foreach ($line in @($result.Lines)) {
            $words = @($line.Words)
            if ($words.Count -eq 0) { continue }
            $minX = [double]::MaxValue
            $minY = [double]::MaxValue
            $maxX = 0.0
            $maxY = 0.0
            foreach ($w in $words) {
                $r = $w.BoundingRect
                if ($r.X -lt $minX) { $minX = $r.X }
                if ($r.Y -lt $minY) { $minY = $r.Y }
                if (($r.X + $r.Width) -gt $maxX) { $maxX = $r.X + $r.Width }
                if (($r.Y + $r.Height) -gt $maxY) { $maxY = $r.Y + $r.Height }
            }
            $x = [int][Math]::Round($minX)
            $y = [int][Math]::Round($minY)
            $bw = [int][Math]::Round($maxX - $minX)
            $bh = [int][Math]::Round($maxY - $minY)
            $cx = [int][Math]::Round(($minX + $maxX) / 2.0)
            $cy = [int][Math]::Round(($minY + $maxY) / 2.0)
            [void]$linesOut.Add(@{
                text = $line.Text
                x = $x
                y = $y
                w = $bw
                h = $bh
                cx = $cx
                cy = $cy
            })
        }

        $resp = @{
            ok = $true
            ms = [int]$sw.ElapsedMilliseconds
            lang = $langTag
            lines = @($linesOut)
        } | ConvertTo-Json -Compress -Depth 5
        [Console]::Out.WriteLine($resp)
        [Console]::Out.Flush()
    } catch {
        $err = @{ ok = $false; error = $_.Exception.Message } | ConvertTo-Json -Compress
        [Console]::Out.WriteLine($err)
        [Console]::Out.Flush()
    }
}
