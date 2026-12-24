#!/usr/bin/env python3
"""Короткое имя для учеников курса «Я на Google» (Antigravity / Gemini, 22.12.2026):
`python3 google.py setup | login | check-login | new | tz | github | chatplace | google | group …`
— то же, что to-google.py."""
import importlib.util
import os
import sys

spec = importlib.util.spec_from_file_location(
    "to_google", os.path.join(os.path.dirname(os.path.abspath(__file__)), "to-google.py")
)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

if __name__ == "__main__":
    sys.exit(mod.main(sys.argv[1:]))
