# One-time setup on Windows: Python environment, then a desktop shortcut.
# The environment lives in a short path (Windows' 260-character path limit
# breaks pip in deep folders).
$venv = "$env:USERPROFILE\.venvs\pdfa11y"
if (-not (Test-Path "$venv\Scripts\python.exe")) {
    python -m venv $venv
}
& "$venv\Scripts\python.exe" -m pip install --upgrade pip
& "$venv\Scripts\python.exe" -m pip install -r "$PSScriptRoot\requirements.txt"

# Desktop + Start-menu shortcuts that open the app (no console window)
$shell = New-Object -ComObject WScript.Shell
$targets = @([Environment]::GetFolderPath("Desktop"), [Environment]::GetFolderPath("Programs"))
foreach ($dir in $targets) {
    $lnk = $shell.CreateShortcut((Join-Path $dir "OAKTRUST PDF Accessibility.lnk"))
    $lnk.TargetPath = "$venv\Scripts\pythonw.exe"
    $lnk.Arguments = "`"$PSScriptRoot\launch.pyw`""
    $lnk.WorkingDirectory = $PSScriptRoot
    $lnk.IconLocation = "$env:SystemRoot\System32\imageres.dll,111"
    $lnk.Description = "Make PDFs accessible and build OAKTRUST metadata (runs on this computer only)"
    $lnk.Save()
}
Write-Host ""
Write-Host "Done. Open 'OAKTRUST PDF Accessibility' from the desktop or Start menu."
Write-Host ""
Write-Host "For AI alt text (free, runs on this computer): install Ollama from https://ollama.com, then run:"
Write-Host "  ollama pull gemma3:4b"
