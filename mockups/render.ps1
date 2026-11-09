$edge = 'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe'
$here = $PSScriptRoot
$out = 'C:\Dev\pbc-scratch-archive\2026-11-09\ha-tui-mockups'
New-Item -ItemType Directory -Force $out | Out-Null
foreach ($f in Get-ChildItem (Join-Path $here 'html') -Filter *.html) {
    $png = Join-Path $out ($f.BaseName + '.png')
    $size = if ($f.Name -like 'tui*') { '1200,640' } else { '1280,720' }
    $prof = Join-Path $env:TEMP 'edge-mockup-profile'
    Start-Process -FilePath $edge -ArgumentList @('--headless=new', '--disable-gpu', '--hide-scrollbars', "--user-data-dir=$prof", "--window-size=$size", "--screenshot=$png", ("file:///" + $f.FullName.Replace('\', '/'))) -Wait -NoNewWindow
    Start-Sleep -Milliseconds 500
    "{0} {1}" -f $f.BaseName, (Test-Path $png)
}
