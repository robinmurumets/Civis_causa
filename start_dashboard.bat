@echo off
cd /d "%~dp0"
echo Starting the Civis Causa outreach dashboard...
echo (a browser tab will open automatically - keep this window open while you use it)
echo.
pip install -r requirements.txt >nul 2>&1
streamlit run app.py
pause
