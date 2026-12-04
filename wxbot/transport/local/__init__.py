"""The "local" transport: the official macOS WeChat 4.x client, read from its encrypted databases (source.py,
livedb.py, wxcrypto.py) and sent through a Frida agent in a re-signed copy of it (sender.py, agent.js).
setup/ holds the one-time key capture and the debuggable copy. transport.py ties them into one transport.

Kept import-free: the setup scripts import wxcrypto through this package without loading Frida.
"""
