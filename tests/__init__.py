import logging

# 測試會刻意觸發錯誤，沒有設定 handler 的話那些 log 會印到畫面上
logging.getLogger().addHandler(logging.NullHandler())
