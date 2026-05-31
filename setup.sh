#!/bin/bash
set -e

echo "=== TikTok 监控工具 - 一键安装 ==="

# 检查 Python
if ! command -v python3 &>/dev/null; then
    echo "错误：未找到 Python3，请先安装 Python（https://www.python.org）"
    exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# 创建虚拟环境
if [ ! -d ".venv" ]; then
    echo "创建虚拟环境..."
    python3 -m venv .venv
fi

# 激活并安装依赖
source .venv/bin/activate
echo "安装依赖..."
pip install -q --upgrade pip
pip install -q -r requirements.txt

echo ""
echo "✅ 安装完成！"
echo ""
echo "下一步："
echo "  1. 编辑 config.json，填入你的 TikHub API Key 和账号列表"
echo "  2. 运行：source .venv/bin/activate && python3 monitor.py"
echo ""
