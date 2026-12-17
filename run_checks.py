"""Все проверки одной командой: python run_checks.py"""
import subprocess
import sys

codes = [
    subprocess.call([sys.executable, "-m", "unittest", "test_db", "test_api"]),
    subprocess.call([sys.executable, "acceptance.py", *sys.argv[1:]]),
]
sys.exit(1 if any(codes) else 0)
