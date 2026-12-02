"""从应用包内载入 A-Agent，访达启动时的工作目录可以是任意目录。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from aagent.desktop import main

status = main(sys.argv[1:])
if status:
    sys.exit(status)
