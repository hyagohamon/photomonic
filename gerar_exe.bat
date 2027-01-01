@echo off
cd /d "%~dp0"
python -m pip install -r requirements.txt pyinstaller || goto erro
python -m PyInstaller --noconfirm --clean --noconsole --onefile --name Photomonic --add-data "presets.json;." --add-data "localizador_rosto.onnx;." --collect-submodules imagecodecs --collect-all pillow_heif --collect-all rawpy photomonic.py || goto erro
echo.
echo Pronto: dist\Photomonic.exe
pause
exit /b 0
:erro
echo.
echo O empacotamento falhou. Veja a mensagem acima.
pause
exit /b 1
