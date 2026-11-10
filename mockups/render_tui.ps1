$edge = 'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe'
$dir = 'C:\Dev\pbc-scratch-archive\2026-11-09\tui-shots'
$prof = Join-Path $env:TEMP 'edge-mockup-profile'
foreach ($f in Get-ChildItem $dir -Filter *.html) {
    $png = Join-Path $dir ($f.BaseName + '.png')
    Start-Process -FilePath $edge -ArgumentList @('--headless=new', '--disable-gpu', '--hide-scrollbars', "--user-data-dir=$prof", '--window-size=1290,860', "--screenshot=$png", ("file:///" + $f.FullName.Replace('\', '/'))) -Wait -NoNewWindow
    Start-Sleep -Milliseconds 400
    "{0} {1}" -f $f.BaseName, (Test-Path $png)
}
