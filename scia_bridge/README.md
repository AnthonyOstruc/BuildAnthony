# SCIA OpenAPI bridge

Small .NET Framework bridge used by the Python/Flask app to push the current
SAF model into SCIA Engineer through `SCIA.OpenAPI.dll`.

## Build

```powershell
$env:SCIA_SYSTEM_DIR = 'C:\Program Files\SCIA\Engineer26.0'
$env:SCIA_OPENAPI_DIR = "$env:SCIA_SYSTEM_DIR\OpenAPI_dll"
dotnet build .\scia_bridge\SciaBridge.csproj -c Release
```

## Commands

```powershell
.\scia_bridge\bin\Release\net48\SciaBridge.exe probe
.\scia_bridge\bin\Release\net48\SciaBridge.exe import --saf .\0591_STE01_DAP001_B.saf.xlsx
.\scia_bridge\bin\Release\net48\SciaBridge.exe update --esa C:\path\project.esa --saf .\0591_STE01_DAP001_B.saf.xlsx
```

SCIA OpenAPI must own the running SCIA instance. Close manually opened SCIA
instances before using `import` or `update`, otherwise OpenAPI can refuse the
operation with `ESAApp isn't opened from this environment`.
