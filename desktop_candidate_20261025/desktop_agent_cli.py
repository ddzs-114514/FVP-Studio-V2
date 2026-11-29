"""JSON CLI for any local client of FVP Studio, independent of agent vendor."""
import argparse
import json
from pathlib import Path
import sys
import time

from PySide6.QtCore import QCoreApplication
from PySide6.QtNetwork import QLocalSocket

from desktop_agent import directory, MAX_REQUEST


def call(endpoint, request, timeout=30000):
    data = json.dumps(request, ensure_ascii=True, allow_nan=False).encode('ascii') + b'\n'
    if len(data) > MAX_REQUEST:
        raise ValueError('请求超过 4 MiB')
    s = QLocalSocket()
    try:
        s.connectToServer(endpoint['pipe'])
        if not s.waitForConnected(1000):
            raise ConnectionError(f"窗口 {endpoint['pid']} 未连接")
        if s.write(data) != len(data):
            raise OSError(s.errorString())
        deadline = time.monotonic() + timeout / 1000
        while s.bytesToWrite():
            if not s.waitForBytesWritten(max(1, int((deadline - time.monotonic()) * 1000))):
                raise OSError(s.errorString())
        result = bytearray()
        while True:
            result.extend(bytes(s.readAll()))
            if result.endswith(b'\n'):
                return json.loads(result)
            remain = int((deadline - time.monotonic()) * 1000)
            if remain <= 0 or not s.waitForReadyRead(remain):
                result.extend(bytes(s.readAll()))
                if result.endswith(b'\n'):
                    return json.loads(result)
                raise TimeoutError('未收到完整回执；重试写入前请先读 state')
    finally:
        s.abort()


def main():
    ap = argparse.ArgumentParser(description='操作当前用户的 FVP Studio 桌面窗口，输出 UTF-8 JSON')
    ap.add_argument('operation', nargs='?', help='如 state、scene.read、project.read；省略时从标准输入读 JSON')
    ap.add_argument('--list', action='store_true', help='列出已连接的窗口')
    ap.add_argument('--pid', type=int, help='指定窗口进程，多窗口时必填')
    ap.add_argument('--file', type=Path, help='从 UTF-8 JSON 文件读取完整命令')
    args = ap.parse_args()
    app = QCoreApplication([])
    endpoints = []
    for path in directory().glob('*.json'):
        if args.pid is not None and path.stem != str(args.pid):
            continue
        try:
            endpoint = json.loads(path.read_bytes())
            state = call(endpoint, {'op':'state'}, 3000)
        except (OSError, ValueError, KeyError):
            continue
        if state.get('ok'):
            endpoints.append((endpoint, state['state']))
    if args.list:
        return dict(ok=True, windows=[w for _, w in endpoints])
    if len(endpoints) != 1:
        raise ValueError('没有可用窗口，请启动新版桌面 Studio' if not endpoints else '有多个窗口，请用 --pid 指定')
    if args.file and args.operation:
        ap.error('--file 与 operation 只能选一个')
    if args.file:
        request = json.loads(args.file.read_text(encoding='utf-8-sig'))
    elif args.operation:
        request = {'op':args.operation}
    else:
        request = json.loads(sys.stdin.buffer.read().decode('utf-8-sig'))
    return call(endpoints[0][0], request)


if __name__ == '__main__':
    try:
        answer = main()
    except (OSError, ValueError, KeyError) as exc:
        answer = dict(ok=False, error=str(exc))
    sys.stdout.buffer.write((json.dumps(answer, ensure_ascii=False) + '\n').encode('utf-8'))
    sys.exit(0 if answer['ok'] else 1)
