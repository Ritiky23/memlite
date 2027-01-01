from pathlib import Path
from setuptools import setup, find_packages

README = (Path(__file__).parent / "README.md").read_text(encoding="utf-8")

setup(
    name="memlite-ai",
    version="2.5.6",
    description="MemLite — Local-first, contract-first memory engine for AI coding agents",
    long_description=README,
    long_description_content_type="text/markdown",
    author="Ritik Yadav",
    url="https://github.com/Ritiky23/memlite",
    project_urls={
        "Homepage": "https://memlite.dev",
        "Repository": "https://github.com/Ritiky23/memlite",
        "Benchmarks": "https://github.com/Ritiky23/memlite-bench",
    },
    packages=find_packages(exclude=["tests*", "memlite-extension*"]),
    install_requires=[
        "numpy>=1.20.0",
        "pydantic>=2.0",
    ],
    extras_require={
        "local": [
            "faiss-cpu>=1.7.0",
            "sentence-transformers>=2.2.0",
        ],
        "fastembed": [
            "fastembed>=0.2.0",
        ],
        "openai": [
            "openai>=1.0.0",
        ],
        "all": [
            "faiss-cpu>=1.7.0",
            "sentence-transformers>=2.2.0",
            "fastembed>=0.2.0",
            "openai>=1.0.0",
        ],
    },
    entry_points={
        "console_scripts": [
            "memlite = memlite.cli:main",
        ]
    },
    python_requires=">=3.8",
    classifiers=[
        "Programming Language :: Python :: 3",
        "License :: OSI Approved :: MIT License",
        "Operating System :: OS Independent",
    ],
)

