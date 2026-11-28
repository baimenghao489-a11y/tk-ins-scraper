@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Scope - TikTok / Instagram 采集系统
echo.
echo   正在启动 Scope 采集系统...
echo   管理页：http://127.0.0.1:8777   （要登录，首次密码见控制台或 out\初始密码.txt）
echo   节点接口：http://0.0.0.0:8779   （采集机连这个，防火墙只放行它）
echo   注册中心：http://127.0.0.1:8778（没在跑的话会自动拉起）
echo   客户端本机页：http://127.0.0.1:8791（本机采集实况）
echo   关闭本窗口即停止服务
echo.
python serve.py
if errorlevel 1 (
  echo.
  echo 启动失败。若提示缺少 fastapi / uvicorn，先执行：
  echo     python -m pip install -r requirements.txt
  pause
)
