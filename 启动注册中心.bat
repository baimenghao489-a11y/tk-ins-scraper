@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Scope - 注册中心
echo.
echo   注册中心（控制面）。只管节点注册与配置下发，不跑采集。
echo   默认只监听本机 http://127.0.0.1:8778（客户端统一连节点接口 8779）
echo   接入地址 / 令牌 / 出口池在业务端「节点管理」页里配置。
echo.
echo   同一台机器上通常不用单独运行它：启动系统时会自动拉起。
echo   只有把注册中心放到另一台机器时，才需要在这里单独启动（并加 --host 0.0.0.0）。
echo.
python registry_server.py %*
if errorlevel 1 (
  echo.
  echo 启动失败。若提示缺少 fastapi / uvicorn，先执行：
  echo     python -m pip install -r requirements.txt
  pause
)
