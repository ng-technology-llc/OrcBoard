#!/bin/sh
# 本机提交检查（tools/check-fast.sh）和 CI 检查（tools/check.sh）共用的环境开关（#1797）。
# 两个脚本都 source 这个文件，开关的含义只在这里写一次，两边自动认同一组开关。
# 加新开关时，在这里加判断函数，两个脚本都改用它。

# LEAD_GROUP_SKIP=1：领队测试组（tests/lead）整组这次不跑。
# CI 的 test 任务设它，整组交给 lead-slow 任务（#1472）；本机撞进程号时工人也用它绕开（见 tests/lead/__init__.py）。
# 返回 0 表示跳过。
lead_group_skipped() {
  [ "${LEAD_GROUP_SKIP:-}" = "1" ]
}

# has_py_tests <目录> [不看的子目录]：目录下有没有 test*.py（#2825）。递归找，子目录也算，不含 __pycache__。
# 有没有测试只看磁盘，不看 unittest 的退出码：一条没跑时退出 5，收测试出错也可能表现成没跑。
# 返回 0 表示有。
has_py_tests() {
  [ -d "$1" ] || return 1
  [ -n "$(find "$1" \( -name __pycache__ -o -path "${2:-}" \) -prune -o -name 'test*.py' ! -type d -print)" ]
}
