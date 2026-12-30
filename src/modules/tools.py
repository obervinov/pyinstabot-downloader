"""This module contains the tools for this python project"""
import functools
import hashlib
import re
import threading
import time
import traceback
from typing import Callable

from logger import log


def get_hash(data: str | dict = None) -> str:
    """
    Get a hash of the input data.

    Args:
        data (str | dict): The data to hash.

    Returns:
        str: A hash of the content.

    Examples:
        >>> get_hash('Hello, world!')
        '2ef7bde608ce5404e97d5f042f95f89f1c232871d3d7'
    """
    hasher = hashlib.sha256()
    if isinstance(data, dict):
        data = str(data)
    hasher.update(data.encode('utf-8'))
    return hasher.hexdigest()


def hide_token(text: str) -> str:
    """
    Mask the Telegram bot token. Network errors carry the request URL, and the token is a part of it.

    Args:
        text (str): The text to clean up before logging.

    Returns:
        str: The text without the token.

    Examples:
        >>> hide_token('Max retries exceeded with url: /bot123:abc/getUpdates')
        'Max retries exceeded with url: /bot***/getUpdates'
    """
    return re.sub(r'bot\d+:[\w-]+', 'bot***', str(text))


def keep_running(delay: int) -> Callable:
    """
    A decorator for the target of a long-lived thread: an unhandled exception is logged and the target
    is started again after the delay, instead of silently ending the thread until the next pod restart.

    Args:
        delay (int): Seconds to wait before starting the target again.

    Examples:
        >>> @keep_running(delay=15)
        ... def worker_thread():
        ...     while True:
        ...         do_work()
    """
    def decorator(target: Callable) -> Callable:
        @functools.wraps(target)
        def wrapper(*args, **kwargs):
            while True:
                try:
                    return target(*args, **kwargs)
                except Exception:  # pylint: disable=broad-exception-caught
                    log.error(
                        '[%s]: thread failed, restarting in %s seconds: %s',
                        threading.current_thread().name, delay, hide_token(traceback.format_exc())
                    )
                    time.sleep(delay)
        return wrapper
    return decorator
