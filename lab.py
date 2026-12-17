"""Время сервера и учебные точки сбоя. Всё, кроме обычного времени, работает только при LAB_MODE=1."""
import os
import time

import config


def now():
    """Секунды UTC. В учебном режиме время можно задать файлом LAB_CLOCK_FILE (для проверки границы срока)."""
    if config.LAB_MODE and config.LAB_CLOCK_FILE:
        try:
            with open(config.LAB_CLOCK_FILE) as f:
                return float(f.read().strip())
        except (OSError, ValueError):
            pass
    return time.time()


def crash_point(name):
    """Принудительная остановка процесса в заданной точке (аналог kill -9)."""
    if config.LAB_MODE and config.FAULT_POINT == name:
        os._exit(77)
