# -*- coding: utf-8 -*-
"""护栏 #3（架构 27）：前端 caInvoke 的 capability 必须全部落在后端注册表。

运行： python test_cap_registry.py

背景：前端只传 capability id（ai_capabilities.CAPABILITIES 是唯一真值源），
后端 api_ai_invoke 对未知 cap 返回 400，但前端 caInvoke 的 .then 把非 200 静默
吞掉 → 无声回退本地模板，链路断了无人知。本测试在 CI / 启动前锁死：
前端所有 caInvoke('cap', ...) 的 cap 必须 ⊆ 后端注册表（含 C 端导入专用
IMPORT_CAPABILITIES）。
"""
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ai_capabilities  # noqa: E402

_FRONTEND = os.path.normpath(os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "..", "index.html"))


def extract_frontend_caps(path):
    with open(path, "r", encoding="utf-8") as fh:
        src = fh.read()
    # 匹配 caInvoke('cap' 或 caInvoke("cap" 的首个字符串字面量参数（与函数定义区分）
    pat = re.compile(r"caInvoke\(\s*['\"]([A-Za-z_][A-Za-z0-9_]*)['\"]")
    return sorted(set(pat.findall(src)))


class CapRegistryTest(unittest.TestCase):
    def test_frontend_caps_subset_of_registry(self):
        self.assertTrue(os.path.exists(_FRONTEND),
                        "前端 index.html 未找到: " + _FRONTEND)
        caps = extract_frontend_caps(_FRONTEND)
        self.assertTrue(caps, "未在前端提取到任何 caInvoke capability")
        registry = (set(ai_capabilities.CAPABILITIES.keys()) |
                    set(ai_capabilities.IMPORT_CAPABILITIES.keys()))
        unknown = [c for c in caps if c not in registry]
        self.assertEqual(
            unknown, [],
            "前端使用了未注册 capability（后端会 400 并被前端静默吞掉）：%s" % unknown)
        # 反向：已注册但前端未见调用的能力仅作提示（如 companion 暂未接入口）
        unused = [c for c in ai_capabilities.CAPABILITIES.keys() if c not in caps]
        if unused:
            print("[cap-registry] 注：已注册但前端未见 caInvoke 调用的能力：%s"
                  % unused)


if __name__ == "__main__":
    unittest.main()
