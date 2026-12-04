@echo off
rem Fine-tuning Qwen3.5-4B (LoRA) on an NVIDIA GPU - Windows.
rem Creates .venv here, installs PyTorch (CUDA 12.8) and libraries, runs train_lora.py.
rem Running again resumes from the last checkpoint. Extra args go to the script:
rem   run_train.bat --check
rem NOTE: keep this file ASCII-only with CRLF line endings (cmd.exe misparses UTF-8).
setlocal
cd /d "%~dp0"

rem --- find Python 3.10+ : "python" or the "py" launcher (skips the Microsoft Store stub) ---
set "PYEXE="
python -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1 && set "PYEXE=python"
if not defined PYEXE (
  py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1 && set "PYEXE=py -3"
)
if not defined PYEXE (
  echo [ERROR] Python 3.10+ not found.
  echo         Install Python 3.12 from python.org and tick "Add python.exe to PATH"
  echo         in the first installer window, then run this file again.
  pause
  exit /b 1
)
echo Using Python: %PYEXE%

if not exist ".venv\Scripts\python.exe" (
  echo Creating virtual environment .venv ...
  %PYEXE% -m venv .venv
  if errorlevel 1 goto :fail
)
set "VPY=.venv\Scripts\python.exe"

echo.
echo === Installing PyTorch with CUDA 12.8 and libraries (first run: several GB) ===
"%VPY%" -m pip install -U pip
if errorlevel 1 goto :fail
"%VPY%" -m pip install torch --index-url https://download.pytorch.org/whl/cu128
if errorlevel 1 goto :fail
"%VPY%" -m pip install -r requirements.txt
if errorlevel 1 goto :fail
rem optional speed-up kernels for Qwen3.5 linear attention; failure here is OK
"%VPY%" train_lora.py --install-fast

rem --- training with auto-restart: after a crash (e.g. a random CUDA/CUBLAS error)
rem --- it waits 60 s and resumes from the last checkpoint, up to 5 times
set /a TRY=0
:train
set /a TRY+=1
rem after 2 crashes turn the speed-up kernels off (safe slow path, as in iteration 1)
if %TRY% GEQ 3 set "NO_FLA=1"
echo.
echo === Training (attempt %TRY%) ===
"%VPY%" train_lora.py %*
if not errorlevel 1 goto :done
rem exit code 3 = setup problem (message printed above), restarting will not help
if errorlevel 3 goto :setupfail
if %TRY% GEQ 5 goto :trainfail
echo.
echo [WARN] Training crashed. Restarting from the last checkpoint in 60 seconds...
echo        (close this window to stop)
timeout /t 60 /nobreak >nul
goto :train

:done
echo.
echo Finished. Results are in the "output" folder ("output_iter2" for iteration 2).
echo Scroll up to read the log.
pause
exit /b 0

:setupfail
echo.
echo [ERROR] Setup problem - read the message above, fix it and run this file again.
pause
exit /b 1

:trainfail
echo.
echo [ERROR] Training crashed 5 times. Please send a screenshot of the last lines.
pause
exit /b 1

:fail
echo.
echo [ERROR] Installation failed. Please send a screenshot of the lines above.
pause
exit /b 1
