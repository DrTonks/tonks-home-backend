# Manual launcher. The Python process prompts for the key without echoing it.
[CmdletBinding()]
param(
    [string]$Lab = 'D:\myserver\music\private-audio\lab',
    [string]$Api = 'https://tonks.top/api',
    [string]$FFmpeg,
    [ValidateSet('zh','en','ja')][string]$Language,
    [int]$Poll = 0,
    [int]$IdleSeconds = 0,
    [switch]$Basic,
    [switch]$ReviewAll,
    [switch]$Check
)
$ErrorActionPreference = 'Stop'
$Lab = (Resolve-Path -LiteralPath $Lab).Path
$Launcher = Join-Path $Lab 'audio-python.cmd'
$Worker = Join-Path $PSScriptRoot 'worker.py'
$Isolate = Join-Path $Lab 'experiments\choir-check-1225\isolate.py'
$Work = Join-Path $Lab 'jobs\lyrics-worker'
$Options = @($Worker, '--api', $Api, '--work', $Work, '--isolate', $Isolate,
             '--poll', "$Poll", '--idle-seconds', "$IdleSeconds")
$Required = @($Worker, $Launcher, $Isolate, (Join-Path $Lab 'eclipse\.venv\Scripts\python.exe'),
              (Join-Path $Lab 'experiments\choir-check-1225\vocals.ckpt'),
              (Join-Path $Lab 'experiments\choir-check-1225\karaoke.ckpt'))
$Phones = Join-Path $Lab 'eclipse\models\lyric-phones'
if (!$Basic -and (Test-Path -LiteralPath $Phones -PathType Container)) {
    $Options += @('--phones', $Phones)
    $Required += @('zh.onnx','en.onnx','zh.json','en.json') | ForEach-Object { Join-Path $Phones $_ }
    $Required += @( (Join-Path $Lab 'cache\lyric-phones\cmudict\data\cmudict.dict'),
                    (Join-Path $Lab 'cache\lyric-phones\pypinyin\__init__.py'),
                    (Join-Path $Lab 'cache\lyric-ort\onnxruntime\__init__.py') )
    $Yue = Join-Path $Lab 'cache\lyric-yue\ToJyutping'
    if (Test-Path -LiteralPath $Yue -PathType Container) {
        $Required += @((Join-Path $Yue '__init__.py'), (Join-Path $Yue 'trie.txt'))
        Write-Output 'Cantonese enabled for LRC with [language:yue]'
    }
    if (Test-Path -LiteralPath (Join-Path $Phones 'ja.npz') -PathType Leaf) {
        $Ja = Join-Path $Lab 'cache\lyric-ja'
        $Required += @( (Join-Path $Ja 'aligner\hinase_toki\song\_align.py'),
                        (Join-Path $Ja 'pyopenjtalk\__init__.py'),
                        (Join-Path $Ja 'sudachipy\__init__.py') )
        Write-Output 'Phonetic alignment: English / Mandarin / Japanese (offline)'
    } else {
        Write-Output 'Phonetic alignment: English / Mandarin (offline)'
    }
} else {
    Write-Output 'Basic alignment only'
}
if ($Language) {
    $Model = Join-Path $Lab 'eclipse\models\openai\whisper-small'
    $Required += (Join-Path $Model 'model.safetensors')
    $Options += @('--model', $Model, '--language', $Language)
}
if (!$FFmpeg) {
    $Binary = Get-Command ffmpeg.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($Binary) { $FFmpeg = $Binary.Source }
    else {
        $Local = Join-Path $Lab 'imports\tonks-voice-1226\duetWN\test-codec\imageio_ffmpeg\binaries\ffmpeg-win-x86_64-v7.1.exe'
        if (Test-Path -LiteralPath $Local -PathType Leaf) { $FFmpeg = $Local }
    }
}
if ($FFmpeg) {
    $FFmpeg = (Resolve-Path -LiteralPath $FFmpeg).Path
    $Options += @('--ffmpeg', $FFmpeg)
} else {
    Write-Warning 'M4A/AAC require -FFmpeg or imageio-ffmpeg.'
}
if ($ReviewAll) { $Options += '--review-all' }
foreach ($File in $Required) {
    if (!(Test-Path -LiteralPath $File -PathType Leaf)) { throw "Missing: $File" }
}
# Reject cmd metacharacters before invoking the existing .cmd environment wrapper.
foreach ($Value in @($Launcher) + $Options) {
    if ($Value -match '[&|<>^%!"\r\n]') { throw 'Unsupported shell character in path or API URL.' }
}
if ($Check) {
    Write-Output "Paths OK. No network, credentials or GPU used. Work: $Work"
    return
}
Push-Location
try {
    & $Launcher @Options
    if ($LASTEXITCODE -ne 0) { throw "Worker exited with status $LASTEXITCODE." }
} finally {
    Pop-Location
}
