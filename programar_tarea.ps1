# Crea una tarea de Windows que ejecuta el seguimiento cada 30 minutos.
# Uso (en PowerShell, dentro de esta carpeta):  .\programar_tarea.ps1
# Para quitarla:  Unregister-ScheduledTask -TaskName "Seguimiento solar" -Confirm:$false

$carpeta = $PSScriptRoot
$python = (Get-Command python -ErrorAction Stop).Source
$pythonw = Join-Path (Split-Path $python) "pythonw.exe"
if (Test-Path $pythonw) { $python = $pythonw }   # sin ventana negra

$accion = New-ScheduledTaskAction -Execute $python -Argument "`"$carpeta\seguimiento.py`"" -WorkingDirectory $carpeta
$disparador = New-ScheduledTaskTrigger -Once -At (Get-Date).Date.AddHours(6) `
    -RepetitionInterval (New-TimeSpan -Minutes 30) -RepetitionDuration (New-TimeSpan -Days 3650)
$ajustes = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 10)

Register-ScheduledTask -TaskName "Seguimiento solar" -Action $accion -Trigger $disparador -Settings $ajustes `
    -Description "Consulta FusionSolar, revisa strings, avisa por correo y actualiza panel.html" -Force | Out-Null

Write-Host "Listo: la tarea 'Seguimiento solar' se ejecuta cada 30 minutos." -ForegroundColor Green
