@echo off
cd /d "%~dp0"
echo.
echo  ====================================================================
echo   MODO DEMOSTRACION
echo.
echo   El envio real de correo esta BLOQUEADO. Nada puede llegar a una
echo   organizacion de verdad, hagas lo que hagas en la pantalla.
echo  ====================================================================
echo.
echo  (se abrira una pestana del navegador - manten esta ventana abierta)
echo.
rem Esta variable manda sobre el .env: config.py usa setdefault al leerlo,
rem asi que lo que ya este en el entorno gana. Por eso basta con ponerla aqui
rem y no hay que tocar el .env para lanzar la demo.
set DEMO_MODE=true
pip install -r requirements.txt >nul 2>&1
streamlit run app.py
pause
