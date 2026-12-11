@echo off
setlocal EnableExtensions
cd /d "%~dp0"

rem Reuse the project virtualenv when it already exists.
if exist ".venv\Scripts\python.exe" goto use_venv

rem Prefer Python versions that have wheels for every dependency
rem (pywebview needs pythonnet on Windows, which lags behind new Pythons).
where py >nul 2>nul
if errorlevel 1 goto try_python
for %%V in (3.12 3.13 3.11 3.10) do (
  py -%%V -c "import sys" >nul 2>nul && (set "PYVER=-%%V" & goto use_py)
)
py -3 -c "import sys; raise SystemExit(sys.version_info < (3, 9))" >nul 2>nul && (set "PYVER=-3" & goto use_py)

:try_python
where python >nul 2>nul
if errorlevel 1 goto not_found
python -c "import sys; raise SystemExit(sys.version_info < (3, 9))" >nul 2>nul
if errorlevel 1 goto not_found
python "%~dp0run.py" %*
exit /b %errorlevel%

:use_py
py %PYVER% "%~dp0run.py" %*
exit /b %errorlevel%

:use_venv
".venv\Scripts\python.exe" "%~dp0run.py" %*
exit /b %errorlevel%

:not_found
echo Python 3.10 a 3.13 nao foi encontrado.
echo Instale o Python 3.12 em https://www.python.org/downloads/windows/
echo (marque "Add python.exe to PATH") e rode este script novamente.
pause
exit /b 1
