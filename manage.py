#!/usr/bin/env python
"""Wrapper manage.py allowing execution from the root folder."""
import os
import sys

def main():
    inner_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'shiftswap-VilemHans-vyzualupd')
    if os.path.exists(inner_dir):
        os.chdir(inner_dir)
        sys.path.insert(0, inner_dir)
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'shift_swap.settings')
    try:
        from django.core.management import execute_from_command_line
    except ImportError as exc:
        raise ImportError(
            "Couldn't import Django. Are you sure it's installed and "
            "available on your PYTHONPATH environment variable? Did you "
            "forget to activate a virtual environment?"
        ) from exc
    execute_from_command_line(sys.argv)

if __name__ == '__main__':
    main()
