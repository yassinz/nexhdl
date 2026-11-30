from setuptools import setup, find_packages

setup(
    name="nexhdl",
    version="0.1.5",
    packages=find_packages(),
    python_requires=">=3.13",
    install_requires=[
        "circt",
        "llvmlite",
    ],
    extras_require={
        "dev": ["pytest>=7.0"],
    },
)
