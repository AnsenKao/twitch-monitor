#!/bin/bash
cd "$(dirname "$0")" || exit
export PATH="/opt/homebrew/bin:$PATH"
# 上傳前留一份音檔給 vod-search 轉錄，拿掉這行就不留
export KEEP_AUDIO_DIR="/Volumes/t7/project/vod-search/data/recordings"
exec /opt/homebrew/bin/uv run python main.py --monitor dexterityboost
