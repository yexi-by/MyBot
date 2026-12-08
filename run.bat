@echo off
cd /d "%~dp0"
uv run --locked python -m mybot --config config/mybot.toml
