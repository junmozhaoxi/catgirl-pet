@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo ============================================
    echo   猫猫桌宠 · 首次运行环境初始化引导
    echo ============================================
    echo 未检测到运行环境 .venv。
    where python >nul 2>&1
    if errorlevel 1 (
        echo [错误] 未检测到系统 Python，请先安装 Python 3.10 ~ 3.12（安装时勾选 Add Python to PATH）。
        pause
        exit /b 1
    )
    set /p DO_SETUP=是否现在自动创建 .venv 并安装依赖（使用清华源加速）？[Y/N]: 
    if /i not "%DO_SETUP%"=="Y" (
        echo 已取消自动安装。也可手动运行：
        echo   python -m venv .venv
        echo   .venv\Scripts\pip install -r requirements.txt
        pause
        exit /b 0
    )
    echo [1/3] 正在创建独立虚拟环境 .venv ...
    python -m venv .venv
    if errorlevel 1 (
        echo [错误] 创建虚拟环境失败，请检查 Python 安装。
        pause
        exit /b 1
    )
    echo [2/3] 正在安装依赖（清华镜像源）...
    ".venv\Scripts\pip.exe" install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
    if errorlevel 1 (
        echo [提示] 清华源安装遇到异常，尝试默认源重试...
        ".venv\Scripts\pip.exe" install -r requirements.txt
        if errorlevel 1 (
            echo [错误] 依赖安装失败，请检查网络后重试。
            pause
            exit /b 1
        )
    )
    echo [3/3] 正在生成带猫猫头像的「猫猫桌宠」启动快捷方式（桌面与项目目录）...
    ".venv\Scripts\python.exe" tools\create_shortcut.py
    echo [完成] 环境初始化成功！以后直接双击桌面「猫猫桌宠」图标即可无黑框启动。
) else (
    if not exist "猫猫桌宠.lnk" (
        ".venv\Scripts\python.exe" tools\create_shortcut.py --no-desktop >nul 2>&1
    )
)

if "%~1"=="--console" (
    ".venv\Scripts\python.exe" main.py
) else (
    start "" ".venv\Scripts\pythonw.exe" main.py
)
