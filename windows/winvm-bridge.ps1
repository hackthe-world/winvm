#Requires -Version 7.2
$ErrorActionPreference = "Stop"
$ToolPath = Join-Path $PSScriptRoot "agent-desktop.exe"
$TokenPath = Join-Path $PSScriptRoot "bridge-token"
$Token = (Get-Content -Raw $TokenPath).Trim()

if ($Token -cnotmatch '^[a-f0-9]{64}$') { throw 'Invalid bridge token' }
if (!(Test-Path -LiteralPath $ToolPath)) { throw 'Missing agent-desktop.exe' }
$listener = New-Object System.Net.HttpListener
$listener.Prefixes.Add("http://127.0.0.1:18765/")
$listener.Start()

function Write-JsonResponse($ctx, $status, $obj) {
    $ctx.Response.StatusCode = $status
    $ctx.Response.ContentType = "application/json; charset=utf-8"
    $json = $obj | ConvertTo-Json -Depth 10 -Compress
    $bytes = [System.Text.Encoding]::UTF8.GetBytes($json)
    $ctx.Response.ContentLength64 = $bytes.Length
    $ctx.Response.OutputStream.Write($bytes, 0, $bytes.Length)
    $ctx.Response.OutputStream.Close()
}

while ($listener.IsListening) {
    try {
        $tmpPng = $null
        $proc = $null
        $ctx = $listener.GetContext()
        $auth = $ctx.Request.Headers["Authorization"]
        if ($auth -cne "Bearer $Token") {
            Write-JsonResponse $ctx 401 @{ ok = $false; error = "unauthorized" }
            continue
        }
        $path = $ctx.Request.Url.AbsolutePath
        if ($path -eq "/health") {
            $sess = [System.Diagnostics.Process]::GetCurrentProcess().SessionId
            Write-JsonResponse $ctx 200 @{ ok = $true; session = $sess; user = $env:USERNAME; tool = (Test-Path $ToolPath) }
            continue
        }
        if ($path -eq "/run" -and $ctx.Request.HttpMethod -eq "POST") {
            if ($ctx.Request.ContentLength64 -lt 1 -or $ctx.Request.ContentLength64 -gt 1048576) {
                Write-JsonResponse $ctx 413 @{ ok = $false }
                continue
            }
            $reader = New-Object System.IO.StreamReader($ctx.Request.InputStream, [System.Text.Encoding]::UTF8)
            $bodyText = $reader.ReadToEnd()
            $req = $bodyText | ConvertFrom-Json
            $rawArgs = @()
            if ($req.args) {
                foreach ($a in $req.args) { $rawArgs += [string]$a }
            }
            $tmpPng = $null
            $finalArgs = @()
            for ($i = 0; $i -lt $rawArgs.Count; $i++) {
                if ($rawArgs[$i] -eq "__WINVM_PNG__") {
                    $tmpPng = Join-Path ([IO.Path]::GetTempPath()) ("winvm-shot-" + [guid]::NewGuid().ToString("N") + ".png")
                    $finalArgs += $tmpPng
                } else {
                    $finalArgs += $rawArgs[$i]
                }
            }
            $psi = New-Object System.Diagnostics.ProcessStartInfo
            $psi.FileName = $ToolPath
            foreach ($arg in $finalArgs) { $psi.ArgumentList.Add($arg) }
            $psi.UseShellExecute = $false
            $psi.RedirectStandardOutput = $true
            $psi.RedirectStandardError = $true
            $psi.CreateNoWindow = $true
            $proc = [System.Diagnostics.Process]::Start($psi)
            $outTask = $proc.StandardOutput.ReadToEndAsync()
            $errTask = $proc.StandardError.ReadToEndAsync()
            if (!$proc.WaitForExit(60000)) {
                try { $proc.Kill($true) } catch {}
                Write-JsonResponse $ctx 504 @{ ok = $false; error = "timeout" }
                continue
            }
            $stdout = $outTask.GetAwaiter().GetResult()
            $stderr = $errTask.GetAwaiter().GetResult()
            $pngB64 = $null
            if ($tmpPng -and (Test-Path $tmpPng)) {
                $pngB64 = [Convert]::ToBase64String([System.IO.File]::ReadAllBytes($tmpPng))
                Remove-Item -Force $tmpPng -ErrorAction SilentlyContinue
            }
            Write-JsonResponse $ctx 200 @{
                ok = ($proc.ExitCode -eq 0)
                exit_code = $proc.ExitCode
                stdout = $stdout
                stderr = $stderr
                png_b64 = $pngB64
            }
            continue
        }
        Write-JsonResponse $ctx 404 @{ ok = $false; error = "not_found" }
    } catch {
        try { Write-JsonResponse $ctx 500 @{ ok = $false; error = $_.Exception.Message } } catch {}
    } finally {
        if ($proc) { $proc.Dispose() }
        if ($tmpPng) { Remove-Item -LiteralPath $tmpPng -Force -ErrorAction SilentlyContinue }
    }
}
