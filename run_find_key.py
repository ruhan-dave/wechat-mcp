#!/usr/bin/env python3
"""
Wrapper script to run find_key_memscan.py with proper lldb environment.
"""
import sys
import os
import subprocess

print("Attempting to run find_key_memscan.py...")

# Try the original PYTHONPATH approach first
print("Method 1: Using PYTHONPATH=$(lldb -P)...")
result = subprocess.run(
    "PYTHONPATH=$(lldb -P) python3 find_key_memscan.py",
    shell=True,
    cwd=os.path.dirname(os.path.abspath(__file__)),
    capture_output=True,
    text=True
)
print("STDOUT:", result.stdout)
print("STDERR:", result.stderr)
print("Return code:", result.returncode)

if result.returncode != 0:
    print("\nMethod 1 failed, trying Method 2: lldb --batch...")
    result = subprocess.run(
        ["/opt/homebrew/opt/llvm/bin/lldb", "--batch", "-o", "script exec(open('find_key_memscan.py').read())"],
        cwd=os.path.dirname(os.path.abspath(__file__)),
        capture_output=True,
        text=True
    )
    print("STDOUT:", result.stdout)
    print("STDERR:", result.stderr)
    print("Return code:", result.returncode)

if result.returncode != 0:
    print("\nMethod 2 failed, trying Method 3: lldb -o with file...")
    result = subprocess.run(
        ["/opt/homebrew/opt/llvm/bin/lldb", "-o", "script exec(open('find_key_memscan.py').read())", "-o", "quit"],
        cwd=os.path.dirname(os.path.abspath(__file__)),
        capture_output=True,
        text=True
    )
    print("STDOUT:", result.stdout)
    print("STDERR:", result.stderr)
    print("Return code:", result.returncode)
