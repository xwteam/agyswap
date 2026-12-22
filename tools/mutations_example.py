"""变异清单示例文件（配合 tools/mutate.py 使用）。

## 清单格式
本文件必须定义一个顶层列表 `MUTATIONS`，列表里的每一项都是一个字典，描述一处「故意改坏代码」的变异：

- `name`（必填，str）：一句话说明这处变异改坏了什么，便于报告阅读，也可用于 `--only` 按子串筛选。
- `find`（必填，str）：目标文件中要被替换的原文片段（精确子串匹配，不能为空字符串）。
- `replace`（必填，str）：替换成的新片段（用来制造预期的 bug 或破坏某条保护检查）。
- `count`（可选，int，默认 1）：要求 `find` 在目标文件中**恰好**出现这么多次，然后全部替换；
  如果实际出现次数与 `count` 不符（或 `count < 1`、`find` 为空），该项会被标记为「改动点找不到」，
  不会执行测试，且工具会在末尾单独列出并以非 0 退出码结束。

## 运行示例
在项目根目录执行：

    # 运行清单里的全部变异（默认目标 agyswap.py，默认测试 tests/test_agyswap.py，2 并发）
    python3 tools/mutate.py --mutations tools/mutations_example.py

    # 指定并发数并只跑名字里包含「边界」的变异项
    python3 tools/mutate.py --mutations tools/mutations_example.py --jobs 4 --only 边界

    # 对其他目标文件与测试文件运行（支持 --keep-going 显式声明跑完全部并汇总）
    python3 tools/mutate.py --mutations path/to/mutations.py --target calc.py --tests test_calc.py --keep-going
"""

MUTATIONS = [
    {
        "name": "配置项范围校验边界从闭区间改坏成开区间",
        "find": "if not lo <= val <= hi:",
        "replace": "if not lo < val < hi:",
        # 省略 count 时默认为 1
    },
    {
        "name": "跳过重定向环境变量（GEMINI_HOME 等）安全拦截",
        "find": "if hit:\n        raise SwapError(",
        "replace": "if False and hit:\n        raise SwapError(",
        "count": 1,
    },
    {
        "name": "快照读取登录文件时跳过非普通文件（如符号链接）拦截",
        "find": "if not stat.S_ISREG(st.st_mode):",
        "replace": "if False and not stat.S_ISREG(st.st_mode):",
        "count": 1,
    },
]
