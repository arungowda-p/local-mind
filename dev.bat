@echo off
:: Run backend + UI together (wrapper for dev.ps1)
powershell -ExecutionPolicy Bypass -File "%~dp0dev.ps1" %*
