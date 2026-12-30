@echo off
setlocal
set "ROOT=%~dp0"
set "FILES=%ROOT%files"

for %%D in (inputs outputs cache quarantine logs runtime models) do (
    if not exist "%FILES%\%%D" mkdir "%FILES%\%%D"
)

if exist "D:\rust\cargo\bin\cargo.exe" (
    set "RUSTUP_HOME=D:\rust\rustup"
    set "CARGO_HOME=D:\rust\cargo"
    set "SELF_CONTAINED=D:\rust\rustup\toolchains\stable-x86_64-pc-windows-gnu\lib\rustlib\x86_64-pc-windows-gnu\bin\self-contained"
    set "PATH=D:\rust\cargo\bin;%SELF_CONTAINED%;%PATH%"
)

if exist "%ROOT%target\release\feathermap.exe" (
    "%ROOT%target\release\feathermap.exe" --workspace-root "%ROOT%" %*
) else (
    cargo run --bin feathermap -- --workspace-root "%ROOT%" %*
)
