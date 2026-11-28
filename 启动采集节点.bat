@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Scope - 采集节点
echo.
echo   采集节点（执行面）。
echo   第一次运行会问三件事：接入地址、接入令牌、节点名；
echo   接入地址填「节点接口」，端口 8779（填成管理页 8777 会自动纠正）。
echo   填对一次就存到 out\node.json，以后双击本文件直接跑。
echo   跑起来后浏览器打开 http://127.0.0.1:8791 可看本机状态与日志。
echo   要改地址或令牌：在本窗口执行  python agent.py --setup
echo.
python agent.py %*
set RC=%errorlevel%
if not "%RC%"=="0" (
  echo.
  echo 已退出（代码 %RC%）。常见原因：
  echo   1^) 地址写错或服务没启动  ^(填节点接口地址，端口 8779^)
  echo   2^) 令牌与页面「节点管理」里显示的不一致
  echo   3^) 缺少依赖：python -m pip install -r requirements.txt
  echo.
  pause
)
