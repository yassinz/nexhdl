from setuptools import setup, find_packages

setup(
    name="nexhdl",
    version="0.1.10",
    packages=find_packages(),
    python_requires=">=3.13",
    install_requires=[
        "circt",
        "llvmlite",
        "z3-solver>=4.13",
    ],
    extras_require={
        "dev": ["pytest>=7.0"],
    },
)
