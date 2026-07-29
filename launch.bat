@echo off
:: Force the script to change directory to the folder containing this batch file
cd /d "%~dp0"

:: Use the absolute path to your virtual environment's pythonw
"C:\Users\User\Projects\assistant\env\Scripts\pythonw.exe" main.py