from __future__ import annotations

import os


TARGET = os.getenv("WECHAT_TARGET", "示例联系人").strip()
if not TARGET:
    raise ValueError("WECHAT_TARGET 不能为空")
