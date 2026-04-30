@echo off
title SmallCrawler API Server

echo ========================================
echo   SmallCrawler API Server
echo ========================================

:: Check Python
python --version >nul 2>&1
if %errorlevel% neq 0 (
    echo [ERROR] Python not found. Please install Python 3.11+
    echo Download: https://www.python.org/downloads/
    pause
    exit /b 1
)

:: Install dependencies (try Tsinghua mirror first for China users)
echo [INFO] Installing dependencies...
pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple -q
if %errorlevel% neq 0 (
    echo [WARN] Mirror failed, trying default PyPI...
    pip install -r requirements.txt -q
    if %errorlevel% neq 0 (
        echo [ERROR] pip install failed. Check network connection.
        pause
        exit /b 1
    )
)

:: Start server
echo [INFO] Starting server at http://localhost:8000
echo.
echo   Swagger UI:  http://localhost:8000/docs
echo   Health:      http://localhost:8000/health
echo   API:         http://localhost:8000/api/crawl
echo.
echo   Press Ctrl+C to stop
echo ========================================

python -m uvicorn main:app --host 0.0.0.0 --port 8000

pause
