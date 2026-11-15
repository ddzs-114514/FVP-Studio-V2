# -*- coding: utf-8 -*-
"""桌面版启动时选图像后端端口（薄封装，不改共享后端模块）。

规则：命令行写了 --assets-port 就一律用它；没写时只在启动时调用一次共享的
fvp_studio.launcher_discovery.find_launcher_instance(R/user_data)，
确认是本机启动器正在运行的那一个（身份核对通过）才用它的端口，否则用发布版默认端口 18826。
R 固定是本目录的上一级，与当前工作目录无关；只为本进程的 import 临时把 R
加到 sys.path 末尾，不改系统环境，不启动/停止任何服务，不写任何文件。
"""
import importlib
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DATA_DIR = os.path.join(ROOT, 'user_data')
FALLBACK_PORT = 18826

SOURCE_TEXT = {'explicit': '命令行指定', 'launcher': '本机启动器', 'default': '默认'}


def _port_ok(p):
    return type(p) is int and 1024 <= p <= 65535


def _finder():
    """取共享的 find_launcher_instance；R 下没有这个模块或导入失败就返回 None。"""
    try:
        if not any(os.path.normcase(os.path.abspath(x or '.')) == os.path.normcase(ROOT) for x in sys.path):
            sys.path.append(ROOT)      # 放在末尾：本目录的模块仍然优先
        mod = importlib.import_module('fvp_studio.launcher_discovery')
        src = os.path.normcase(os.path.abspath(getattr(mod, '__file__', '') or ''))
        if not src.startswith(os.path.normcase(os.path.join(ROOT, 'fvp_studio')) + os.sep):
            return None                # 不是 R 下的那份，不用
        return getattr(mod, 'find_launcher_instance', None)
    except Exception:
        return None


def resolve_port(explicit=None, data_dir=DATA_DIR, find=None, fallback=FALLBACK_PORT):
    """返回 (端口, 来源)；来源是 'explicit' / 'launcher' / 'default'。只调用一次查找。"""
    if explicit is not None:
        return explicit, 'explicit'
    fn = find if find is not None else _finder()
    if fn is not None:
        try:
            row = fn(data_dir)
        except Exception:
            row = None
        if isinstance(row, dict) and _port_ok(row.get('port')):
            return row['port'], 'launcher'
    return fallback, 'default'
