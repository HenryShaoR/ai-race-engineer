"""Local web GUI: starts and stops the sampler and agent, and shows live and past sessions.

A third process next to the sampler and the app. It runs them only as subprocesses and reads
the shared database through ``racing.app.harness`` (``tests/test_architecture.py``).
"""
