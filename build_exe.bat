@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo Dang dong goi Moonikent - Check Google One Plan sang file .exe...
python -m PyInstaller --noconfirm --clean --onefile --windowed ^
    --name "Moonikent - Check Google One Plan" ^
    --icon "assets\logo.ico" ^
    --add-data "assets;assets" ^
    --collect-submodules websockets ^
    --exclude-module numpy ^
    --exclude-module pandas ^
    --exclude-module scipy ^
    --exclude-module sklearn ^
    --exclude-module pyarrow ^
    --exclude-module streamlit ^
    --exclude-module altair ^
    --exclude-module playwright ^
    --exclude-module fastapi ^
    --exclude-module Flask ^
    --exclude-module frida ^
    --exclude-module PIL ^
    app.py

if exist "dist\Moonikent - Check Google One Plan.exe" (
    copy /Y "dist\Moonikent - Check Google One Plan.exe" "Moonikent - Check Google One Plan.exe" >nul
    echo.
    echo [OK] Da tao thanh cong: Moonikent - Check Google One Plan.exe
) else (
    echo.
    echo [!] Dong goi that bai!
    exit /b 1
)
