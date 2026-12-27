"""Compatibility shim for older setuptools/pip (e.g., Ubuntu 22.04 system pip)."""
from setuptools import find_packages, setup

setup(
    name="codex-relay",
    version="0.4.0",
    description="Real-time desktop relay orchestrator for Codex Desktop.",
    package_dir={"": "src"},
    packages=find_packages(where="src"),
    python_requires=">=3.10",
    install_requires=["PyYAML>=6.0"],
    entry_points={
        "console_scripts": [
            "codex-relay=codex_relay.cli:main",
        ]
    },
)
