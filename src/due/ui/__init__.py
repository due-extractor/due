"""`due ui`: the optional local web UI (ADR-008, extra `due-extractor[ui]`).

A thin editor over the same YAML specs and engine functions the CLI uses. It binds to loopback only,
needs a per-session token, and never stores secrets in the YAML.
"""
